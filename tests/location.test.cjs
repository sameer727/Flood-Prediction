const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// Exercise the location-resolution section of the actual browser entry point.
const main = fs.readFileSync('static/js/main.js', 'utf8');
const start = main.indexOf('const getClimateData = async');
const end = main.indexOf('// 1. Fetch current weather', start);
const resolution = main.slice(start, end) + '\nreturn resolvedState; } finally {} }; getClimateData';

async function resolve(data, lat = 37.9407, lon = 79.7621) {
  const context = {
    statusEl: {}, console, AbortSignal,
    normalizeStateName: name => name === 'Himachal Pradesh' ? name : null,
    findClosestState: () => 'Himachal Pradesh',
    fetch: async () => {
      if (data === null) throw new Error('Offline');
      return { ok: true, json: async () => data };
    },
    climateRequestSequence: 0,
  };
  if (fs.existsSync('static/js/location.js')) {
    vm.runInNewContext(fs.readFileSync('static/js/location.js', 'utf8'), context);
  }
  return vm.runInNewContext(resolution, context)(lat, lon);
}

test('screenshot coordinates retain the international subdivision and country', async () => {
  assert.equal(await resolve({ principalSubdivision: 'Xinjiang', countryName: 'China', countryCode: 'CN' }), 'Xinjiang, China');
});
test('offline coordinates do not become an Indian state', async () => {
  assert.equal(await resolve(null), '37.9407°N, 79.7621°E');
});
test('southern and western coordinates use correct hemispheres', async () => {
  assert.equal(await resolve(null, -23.55, -46.63), '23.5500°S, 46.6300°W');
});
test('an Indian location keeps the supported state value', async () => {
  assert.equal(await resolve({ principalSubdivision: 'Himachal Pradesh', countryName: 'India', countryCode: 'IN' }), 'Himachal Pradesh');
});
