document.addEventListener('DOMContentLoaded', () => {
  const form = document.getElementById('prediction-form');
  if (!form) return;

  const escapeHtml = (val) => String(val ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');

  // Promoted to DOMContentLoaded outer scope for cross-block access
  let currentHistoricalMonthly = null;
  let currentHistoricalAnnual = 1500;
  let chartInstance = null;
  let renderPrecipitationChart = null;
  let radarChartInstance = null;
  let renderRadarChart = null;
  let audioCtx = null;
  let sirenOsc = null;
  let sirenGain = null;
  let sirenInterval = null;
  let audioMuted = true;
  let startSonicAlarm = null;
  let stopSonicAlarm = null;
  let evacRouteLines = [];
  let evacShelterMarkers = [];
  let lastEmergencyShelters = [];
  let forecastDaysData = [];
  let playEasBroadcast = null;
  let stopEasBroadcast = null;
  let updateResponseChecklist = null;
  let updateTransitCalculator = null;
  let runMitigationAnalysis = null;
  let lastCalculatedDistance = 12.0;
  let initSluiceSimulator = null;
  let lastEmergencyHelpline = '1070';
  let currentElevationM = null;
  let lastCoords = { lat: 20.5937, lon: 78.9629 };
  let cascadeLayers = [];
  let lastCascadeStations = [];
  let syncAllSliders = () => {};
  let updateRiskGauge = () => {};
  let renderLifelineImpacts = () => {};
  let initInterventionPlanner = () => {};
  let runCascadeSimulation = async () => {};
  let fetchElevationProfile = async () => {};

  const state = document.getElementById('State');
  const annualRainfall = document.getElementById('Annual_Rainfall');
  const cloudCover = document.getElementById('Cloud_Cover');
  const seasonalRainfall = document.getElementById('Seasonal_Rainfall');
  const temperature = document.getElementById('Temperature');
  const humidity = document.getElementById('Humidity');
  const riverWaterLevel = document.getElementById('River_Water_Level');
  const drainageCapacity = document.getElementById('Drainage_Capacity');
  const waterFlow = document.getElementById('Water_Flow');
  const reservoirLevel = document.getElementById('Reservoir_Level');
  const soilMoisture = document.getElementById('Soil_Moisture');


  // --- Region profiles: choosing a state must change the inputs -------------
  // Fetched from /api/state-profiles so the browser and the server agree on one
  // table. Without it the form stayed on whatever numbers were typed last, which
  // made every state look identical to the model.
  const stateCentroids = {
    'Andhra Pradesh': [15.91, 79.74], 'Arunachal Pradesh': [28.22, 94.73],
    'Assam': [26.20, 92.94], 'Bihar': [25.10, 85.31], 'Chhattisgarh': [21.28, 81.87],
    'Delhi': [28.61, 77.21], 'Goa': [15.30, 74.12], 'Gujarat': [22.26, 71.19],
    'Haryana': [29.06, 76.09], 'Himachal Pradesh': [31.10, 77.17],
    'Jammu & Kashmir': [33.78, 76.58], 'Jharkhand': [23.61, 85.28],
    'Karnataka': [15.32, 75.71], 'Kerala': [10.85, 76.27],
    'Madhya Pradesh': [22.97, 78.66], 'Maharashtra': [19.75, 75.71],
    'Manipur': [24.66, 93.91], 'Meghalaya': [25.47, 91.37], 'Mizoram': [23.16, 92.94],
    'Nagaland': [26.16, 94.56], 'Odisha': [20.95, 85.10], 'Punjab': [31.15, 75.34],
    'Rajasthan': [27.02, 74.22], 'Sikkim': [27.53, 88.51], 'Tamil Nadu': [11.13, 78.66],
    'Telangana': [18.11, 79.02], 'Tripura': [23.94, 91.99],
    'Uttar Pradesh': [26.85, 80.91], 'Uttarakhand': [30.07, 79.02],
    'West Bengal': [22.99, 87.86]
  };

  let stateProfiles = null;

  const loadStateProfiles = async () => {
    if (stateProfiles) return stateProfiles;
    try {
      const res = await fetch('/api/state-profiles');
      const data = await res.json();
      if (data && data.success && data.profiles) {
        stateProfiles = data.profiles;
      }
    } catch (err) {
      console.warn('State profiles unavailable, keeping manual inputs:', err);
    }
    return stateProfiles;
  };

  const applyStateProfile = (name) => {
    if (!name || !stateProfiles || !stateProfiles[name]) return false;
    const profile = stateProfiles[name];
    const pairs = [
      [annualRainfall, 'Annual_Rainfall'], [seasonalRainfall, 'Seasonal_Rainfall'],
      [cloudCover, 'Cloud_Cover'], [humidity, 'Humidity'], [temperature, 'Temperature'],
      [riverWaterLevel, 'River_Water_Level'], [drainageCapacity, 'Drainage_Capacity'],
      [waterFlow, 'Water_Flow'], [reservoirLevel, 'Reservoir_Level'],
      [soilMoisture, 'Soil_Moisture']
    ];
    pairs.forEach(([element, key]) => {
      if (element && profile[key] !== undefined) element.value = profile[key];
    });
    if (typeof syncAllSliders === 'function') syncAllSliders();

    const centroid = stateCentroids[name];
    if (centroid && typeof mapInstance !== 'undefined' && mapInstance) {
      mapInstance.flyTo(centroid, 6);
    }
    return true;
  };


  // --- Live 7-day river discharge outlook ------------------------------------
  // Bands compare the GloFAS forecast against the nearest gauge's own collected
  // history, so the same discharge does not mean the same thing on every river.
  const bandColors = { warn: '#f87171', watch: '#fbbf24', normal: '#34d399' };

  const renderRiverOutlook = (data) => {
    const card = document.getElementById('river-outlook-card');
    if (!card) return;
    card.style.display = 'block';

    const gauge = data.gauge || {};
    const freshness = document.getElementById('river-outlook-freshness');
    if (freshness) {
      freshness.textContent = data.cached
        ? `cached · fetched ${data.fetched_at || ''}`
        : `live · fetched ${data.fetched_at || ''}`;
    }

    const summary = document.getElementById('river-outlook-summary');
    if (summary) {
      summary.innerHTML =
        `Nearest gauge: <strong>${escapeHtml(gauge.name || '')}</strong> ` +
        `(${escapeHtml(gauge.basin || '')} basin, ${escapeHtml(String(data.distance_km ?? ''))} km away). ` +
        `Watch = above the gauge's 80th percentile, warn = above its 95th.`;
    }

    const container = document.getElementById('river-outlook-days');
    if (!container) return;
    container.innerHTML = (data.days || []).map(day => {
      const color = bandColors[day.band] || '#94a3b8';
      return `<div style="min-width: 108px; background: rgba(255,255,255,0.03); border: 1px solid ${color}55; border-radius: 8px; padding: 6px 8px;">
        <div style="font-size: 0.7rem; color: var(--text-secondary);">${escapeHtml(day.date)}</div>
        <div style="font-weight: 700; color: ${color}; font-size: 0.85rem;">${escapeHtml(String(day.band).toUpperCase())}</div>
        <div style="font-size: 0.72rem; color: var(--text-secondary);">${escapeHtml(String(day.discharge))} m³/s</div>
      </div>`;
    }).join('');
  };

  const showRiverOutlookError = (message) => {
    const card = document.getElementById('river-outlook-card');
    if (!card) return;
    card.style.display = 'block';
    const summary = document.getElementById('river-outlook-summary');
    if (summary) summary.textContent = message;
    const days = document.getElementById('river-outlook-days');
    if (days) days.innerHTML = '';
  };

  const loadRiverOutlook = async (lat, lon) => {
    try {
      const res = await fetch(`/api/river-outlook?lat=${lat}&lon=${lon}`);
      const data = await res.json();
      if (data && data.success) {
        renderRiverOutlook(data);
      } else {
        showRiverOutlookError((data && data.error) || 'River outlook unavailable for this location.');
      }
    } catch (err) {
      showRiverOutlookError('River outlook unavailable right now.');
    }
  };

  if (state) {
    state.addEventListener('change', async () => {
      await loadStateProfiles();
      if (applyStateProfile(state.value)) {
        const centroid = stateCentroids[state.value];
        if (centroid) {
          fetchElevationProfile(centroid[0], centroid[1], parseFloat(riverWaterLevel.value) || 5.2);
          loadRiverOutlook(centroid[0], centroid[1]);
        }
      }
    });
    loadStateProfiles();
  }

  // Input elements and validation configurations
  const inputs = [
    {
      element: state,
      errorId: 'state-error',
      isNumeric: false,
      validate: (val) => {
        if (!val || val.trim() === '') return 'Please select a state.';
        return '';
      }
    },
    {
      element: annualRainfall,
      errorId: 'annual-rainfall-error',
      isNumeric: true,
      validate: (val) => {
        if (isNaN(val)) return 'Must be a valid number.';
        if (val <= 0) return 'Annual rainfall must be greater than 0.';
        if (val > 10000) return 'Annual rainfall cannot exceed 10000 mm.';
        return '';
      }
    },
    {
      element: cloudCover,
      errorId: 'cloud-cover-error',
      isNumeric: true,
      validate: (val) => {
        if (isNaN(val)) return 'Must be a valid number.';
        if (val < 0 || val > 100) return 'Cloud cover must be between 0 and 100%.';
        return '';
      }
    },
    {
      element: seasonalRainfall,
      errorId: 'seasonal-rainfall-error',
      isNumeric: true,
      validate: (val) => {
        if (isNaN(val)) return 'Must be a valid number.';
        if (val < 0) return 'Seasonal rainfall cannot be negative.';
        const annualVal = parseFloat(annualRainfall.value);
        if (!isNaN(annualVal) && val > annualVal) {
          return 'Seasonal rainfall cannot exceed annual rainfall.';
        }
        return '';
      }
    },
    {
      element: temperature,
      errorId: 'temperature-error',
      isNumeric: true,
      validate: (val) => {
        if (isNaN(val)) return 'Must be a valid number.';
        if (val < -10 || val > 60) return 'Temperature must be between -10 and 60 °C.';
        return '';
      }
    },
    {
      element: humidity,
      errorId: 'humidity-error',
      isNumeric: true,
      validate: (val) => {
        if (isNaN(val)) return 'Must be a valid number.';
        if (val < 0 || val > 100) return 'Humidity must be between 0 and 100%.';
        return '';
      }
    },
    {
      element: riverWaterLevel,
      errorId: 'river-water-level-error',
      isNumeric: true,
      validate: (val) => {
        if (isNaN(val)) return 'Must be a valid number.';
        if (val < 0 || val > 30) return 'River water level must be between 0 and 30 m.';
        return '';
      }
    },
    {
      element: drainageCapacity,
      errorId: 'drainage-capacity-error',
      isNumeric: true,
      validate: (val) => {
        if (isNaN(val)) return 'Must be a valid number.';
        if (val < 0 || val > 100) return 'Drainage capacity must be between 0 and 100%.';
        return '';
      }
    },
    {
      element: waterFlow,
      errorId: 'water-flow-error',
      isNumeric: true,
      validate: (val) => {
        if (isNaN(val)) return 'Must be a valid number.';
        if (val < 0 || val > 250000) return 'Water flow must be between 0 and 250000 cumecs.';
        return '';
      }
    },
    {
      element: reservoirLevel,
      errorId: 'reservoir-level-error',
      isNumeric: true,
      validate: (val) => {
        if (isNaN(val)) return 'Must be a valid number.';
        if (val < 0 || val > 100) return 'Reservoir level must be between 0 and 100%.';
        return '';
      }
    },
    {
      element: soilMoisture,
      errorId: 'soil-moisture-error',
      isNumeric: true,
      validate: (val) => {
        if (isNaN(val)) return 'Must be a valid number.';
        if (val < 0 || val > 100) return 'Soil moisture must be between 0 and 100%.';
        return '';
      }
    }
  ];

  // Live validation on input change/select
  inputs.forEach(inputObj => {
    if (inputObj.element) {
      const eventType = inputObj.element.tagName === 'SELECT' ? 'change' : 'input';
      inputObj.element.addEventListener(eventType, () => {
        validateField(inputObj);
      });
    }
  });

  // Submit validation & AJAX submission
  form.addEventListener('submit', async (e) => {
    e.preventDefault(); // Always prevent default form submission

    let isValid = true;
    inputs.forEach(inputObj => {
      const errorMsg = validateField(inputObj);
      if (errorMsg) {
        isValid = false;
      }
    });

    if (!isValid) {
      // Add shake animation to card
      const card = document.querySelector('.form-section-card');
      if (card) {
        card.style.animation = 'none';
        setTimeout(() => {
          card.style.animation = 'shake 0.5s ease-in-out';
        }, 10);
      }
      return;
    }

    // Capture submit button and show loading state
    const btnSubmit = document.getElementById('btn-submit-predict');
    const originalText = btnSubmit ? btnSubmit.textContent : 'Execute Analysis';
    if (btnSubmit) {
      btnSubmit.textContent = 'Running Model Inferences...';
      btnSubmit.disabled = true;
    }

    try {
      // Package values in a JSON payload
      const payload = {
        State: state.value || 'Custom Region',
        Annual_Rainfall: parseFloat(annualRainfall.value),
        Seasonal_Rainfall: parseFloat(seasonalRainfall.value),
        Cloud_Cover: parseFloat(cloudCover.value),
        Humidity: parseFloat(humidity.value),
        Temperature: parseFloat(temperature.value),
        River_Water_Level: parseFloat(riverWaterLevel.value),
        Drainage_Capacity: parseFloat(drainageCapacity.value),
        Water_Flow: parseFloat(waterFlow.value),
        Reservoir_Level: parseFloat(reservoirLevel.value),
        Soil_Moisture: parseFloat(soilMoisture.value)
      };

      const res = await fetch('/api/predict', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json();

      if (data && data.success) {
        // Update Result Panel elements
        const resultSidebar = document.getElementById('result-sidebar');
        const statusWrapper = document.getElementById('result-status-wrapper');
        const statusText = document.getElementById('result-status-text');
        const metricsDiv = document.getElementById('result-metrics');
        const probValEl = document.getElementById('metric-prob-val');
        const barFill = document.getElementById('probability-bar-fill');
        const confidenceEl = document.getElementById('metric-confidence');
        const modelEl = document.getElementById('metric-model');
        const explanationEl = document.getElementById('explanation-text');
        const mitigationBox = document.getElementById('mitigation-plan-box');
        const mitigationTitle = document.getElementById('mitigation-title');
        const mitigationList = document.getElementById('mitigation-list');

        lastEmergencyHelpline = data.emergency_helpline || '1070';

        // Apply theme classes based on prediction outcome
        statusWrapper.classList.remove('idle', 'warning', 'safe-state');
        if (data.prediction === 1) {
          statusWrapper.classList.add('warning');
          statusText.textContent = `CRITICAL WARNING: FLOOD RISK DETECTED (${data.probability}%)`;
        } else {
          statusWrapper.classList.add('safe-state');
          statusText.textContent = `STABLE CONDITIONS: LOW RISK (${data.probability}%)`;
        }

        // Say whether the answer used upstream watershed rainfall (the model may or may
        // not consume it, and a click far from a gauge never does).
        const upstreamEl = document.getElementById('upstream-context');
        if (upstreamEl) {
          const context = data.upstream_context || 'not_used';
          const station = data.upstream_station;
          if (context === 'gauge') {
            upstreamEl.innerHTML = '<strong>Basin upstream:</strong> upstream watershed rainfall included' +
              (station ? ` (gauge: ${station})` : '') + '.';
            upstreamEl.style.color = 'var(--accent-cyan)';
          } else if (context === 'local_only') {
            const why = data.upstream_reason ? ` &mdash; ${data.upstream_reason}` : '';
            upstreamEl.innerHTML = '<strong>Local only:</strong> no mapped upstream gauge covers this ' +
              'point, so upstream rainfall was not used' + why + '.';
            upstreamEl.style.color = 'var(--text-secondary)';
          } else {
            upstreamEl.innerHTML = '<strong>Local only:</strong> the shipped model does not use ' +
              'upstream watershed features.';
            upstreamEl.style.color = 'var(--text-secondary)';
          }
          upstreamEl.style.display = 'block';
        }

        // Make metric details visible
        metricsDiv.style.display = 'block';
        probValEl.textContent = `${data.probability}%`;
        barFill.style.width = `${data.probability}%`;
        confidenceEl.textContent = data.confidence;
        modelEl.textContent = data.model_name || 'Random Forest';
        explanationEl.textContent = data.explanation;

        // Animate Radial Gauge, Risk Tier & Lifeline Estimator
        updateRiskGauge(data.probability, data.prediction);
        renderLifelineImpacts(payload, data.prediction, data.probability);

        const simIdleHint = document.getElementById('simulate-idle-hint');
        if (simIdleHint) simIdleHint.style.display = 'none';
        const btnSitrep = document.getElementById('btn-print-sitrep');
        if (btnSitrep) btnSitrep.style.display = 'inline-flex';
        const easBtn = document.getElementById('eas-broadcast-widget');
        if (easBtn) easBtn.style.display = data.prediction === 1 ? 'flex' : 'none';

        // Update Intervention Planner, Elevation Crest Margin & Cascade Simulator
        initInterventionPlanner(payload, data.probability);
        runCascadeSimulation(payload.State, payload.River_Water_Level, payload.Water_Flow, 40);
        if (currentElevationM !== null) {
          fetchElevationProfile(lastCoords.lat, lastCoords.lon, payload.River_Water_Level);
        }

        // Update Monsoon & Related Rain Deviation panel
        const devBox = document.getElementById('deviation-analysis-box');
        const devBaselineVal = document.getElementById('deviation-baseline-val');
        const devPercentVal = document.getElementById('deviation-percentage-val');
        const devExplanation = document.getElementById('deviation-explanation-text');

        if (devBox && devBaselineVal && devPercentVal && devExplanation && data.deviation_percentage !== undefined) {
          devBox.style.display = 'block';
          devBaselineVal.textContent = `${data.baseline_seasonal} mm`;
          
          const devPct = data.deviation_percentage;
          devPercentVal.textContent = `${devPct >= 0 ? '+' : ''}${devPct}%`;
          
          // Style badge color based on deviation status
          devPercentVal.style.color = '#fff';
          if (data.deviation_category === 'Excessive Monsoon') {
            devPercentVal.style.backgroundColor = '#dc2626';
            devPercentVal.style.borderColor = '#b91c1c';
          } else if (data.deviation_category === 'Above Normal') {
            devPercentVal.style.backgroundColor = '#d97706';
            devPercentVal.style.borderColor = '#b45309';
          } else if (data.deviation_category === 'Normal') {
            devPercentVal.style.backgroundColor = '#059669';
            devPercentVal.style.borderColor = '#047857';
          } else if (data.deviation_category === 'Below Normal') {
            devPercentVal.style.backgroundColor = '#2563eb';
            devPercentVal.style.borderColor = '#1d4ed8';
          } else {
            devPercentVal.style.backgroundColor = '#4b5563';
            devPercentVal.style.borderColor = '#374151';
          }

          devExplanation.innerHTML = `Seasonal inputs deviate by <strong>${devPct}%</strong> from baseline. Category: <strong>${data.deviation_category}</strong>. ${
            devPct > 25 
              ? 'This extreme excess rainfall exceeds normal drainage absorption capacity, significantly increasing runoff volume and flash flood risks.' 
              : devPct > 10
              ? 'Moderately high rainfall indicates potential minor overflows in low-lying basins. Regular monitoring is advised.'
              : 'Precipitation is well within expected range, indicating typical drainage performance.'
          }`;
        }

        // Plot comparative dual-line chart
        const enteredAnnualVal = parseFloat(annualRainfall.value) || 0;
        const enteredMonthly = currentHistoricalMonthly ? currentHistoricalMonthly.map(val => val * (enteredAnnualVal / currentHistoricalAnnual)) : null;
        renderPrecipitationChart(currentHistoricalMonthly, enteredMonthly);

        // Update Mitigation & Evacuation Guidelines dynamically
        if (mitigationBox && mitigationTitle && mitigationList) {
          mitigationBox.style.display = 'block';
          mitigationList.innerHTML = '';
          
          if (data.prediction === 1) {
            mitigationTitle.textContent = '🚨 Emergency Evacuation & Mitigation Plan';
            mitigationTitle.style.color = '#f87171'; // soft red
            
            mitigationList.innerHTML = `
              <li><strong>Evacuation Plan:</strong> Move immediately to pre-planned high ground or community shelters. Avoid low-lying areas.</li>
              <li><strong>Telemetry Alerts:</strong> Keep emergency radios/phones active. Continuous heavy rain forecast indicates increasing hazard severity.</li>
              <li><strong>Utility Safety:</strong> Turn off main electrical breakers and gas valves before leaving.</li>
              <li><strong>Emergency Kit:</strong> Grab your survival kit (water, dry food, medical supplies, documents, flashlight).</li>
            `;
          } else {
            mitigationTitle.textContent = '🛡️ General Preparedness & Safety Guidelines';
            mitigationTitle.style.color = '#34d399'; // soft green
            
            mitigationList.innerHTML = `
              <li><strong>Routine Monitoring:</strong> Continue checking local river levels and weather telemetry.</li>
              <li><strong>Clear Drains:</strong> Keep municipal/property storm drains free of debris to ensure maximum runoff capacity.</li>
              <li><strong>Safety Drills:</strong> Review evacuation routes with team members or household residents.</li>
            `;
          }

          if (data.emergency_helpline) {
            const contactDiv = document.createElement('div');
            contactDiv.style.marginTop = '1rem';
            contactDiv.style.borderTop = '1px solid rgba(255,255,255,0.08)';
            contactDiv.style.paddingTop = '0.75rem';
            contactDiv.innerHTML = `
              <div style="font-weight: bold; color: var(--text-primary); font-size: 0.82rem; margin-bottom: 4px;">📞 Emergency SDMA Helpline:</div>
              <div style="color: var(--accent-neon-green); font-size: 0.85rem; font-weight: bold; margin-bottom: 8px;">${escapeHtml(data.emergency_helpline)}</div>
              <div style="font-weight: bold; color: var(--text-primary); font-size: 0.82rem; margin-bottom: 4px;">📍 Primary Relief Shelters:</div>
              <div style="display: flex; flex-direction: column; gap: 4px;">
                ${(data.emergency_shelters || []).map(s => `<div style="background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.05); border-radius: 4px; padding: 4px 8px; font-size: 0.78rem; color: var(--text-secondary);">🏢 ${escapeHtml(s)}</div>`).join('')}
              </div>
            `;
            mitigationList.appendChild(contactDiv);
          }
        }

        // Render Multi-Dimensional Radar Fingerprint
        if (renderRadarChart) {
          renderRadarChart(payload);
        }

        // Trigger Warn Sirens
        const btnMute = document.getElementById('btn-audio-mute');
        const btnEvac = document.getElementById('btn-draw-evac');
        
        // Reset previous routes/shelters
        evacRouteLines.forEach(l => mapInstance.removeLayer(l));
        evacShelterMarkers.forEach(m => mapInstance.removeLayer(m));
        evacRouteLines = [];
        evacShelterMarkers = [];

        if (btnMute) {
          btnMute.style.display = 'block';
          if (data.prediction === 1) {
            if (startSonicAlarm) startSonicAlarm();
          } else {
            if (stopSonicAlarm) stopSonicAlarm();
          }
        }

        if (btnEvac) {
          if (data.prediction === 1) {
            btnEvac.style.display = 'flex';
            lastEmergencyShelters = data.emergency_shelters || [];
            
            // Set default transit calculations based on a default 12km estimate
            lastCalculatedDistance = 12.0;
            const shelterName = lastEmergencyShelters[0] || 'State Shelter';
            if (updateTransitCalculator) updateTransitCalculator(lastCalculatedDistance, shelterName);
            if (updateResponseChecklist) updateResponseChecklist(true, state.value || 'Region', shelterName, data.emergency_helpline, payload.River_Water_Level);
            if (runMitigationAnalysis) runMitigationAnalysis(true, payload);
            if (initSluiceSimulator) initSluiceSimulator(payload);
          } else {
            btnEvac.style.display = 'none';
            if (updateResponseChecklist) updateResponseChecklist(false);
            if (runMitigationAnalysis) runMitigationAnalysis(false);
            const calcBox = document.getElementById('transit-calculator-container');
            if (calcBox) calcBox.style.display = 'none';
            const sluiceBox = document.getElementById('sluice-simulator-container');
            if (sluiceBox) sluiceBox.style.display = 'none';
          }
        }

        // Save run to local prediction history list
        saveToHistory({
          state: state.value || 'Custom Region',
          probability: data.probability,
          prediction: data.prediction,
          timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
          inputs: payload
        });

        // Show/Hide EAS warning override button
        const easWidget = document.getElementById('eas-broadcast-widget');
        if (easWidget) {
          if (data.prediction === 1) {
            easWidget.style.display = 'flex';
          } else {
            easWidget.style.display = 'none';
            stopEasBroadcast();
          }
        }

        // Scroll to results panel on small screens
        if (window.innerWidth <= 992) {
          resultSidebar.scrollIntoView({ behavior: 'smooth' });
        }
      } else {
        alert(data.error || 'Server prediction error.');
      }
    } catch (err) {
      console.error(err);
      alert('Network error connecting to prediction API: ' + err.message + '\\n' + err.stack);
    } finally {
      if (btnSubmit) {
        btnSubmit.textContent = originalText;
        btnSubmit.disabled = false;
      }
    }
  });

  // Local storage history functions
  const saveToHistory = (item) => {
    let history = [];
    try {
      history = JSON.parse(localStorage.getItem('flood_history') || '[]');
    } catch (e) {
      history = [];
    }
    // Add to front, limit to 8
    history.unshift(item);
    if (history.length > 8) history.pop();
    localStorage.setItem('flood_history', JSON.stringify(history));
    renderHistory();
  };

  const renderHistory = () => {
    const emptyEl = document.getElementById('history-empty');
    const listEl = document.getElementById('history-list');
    if (!listEl) return;

    let history = [];
    try {
      history = JSON.parse(localStorage.getItem('flood_history') || '[]');
    } catch (e) {
      history = [];
    }

    if (history.length === 0) {
      emptyEl.style.display = 'block';
      listEl.style.display = 'none';
      return;
    }

    emptyEl.style.display = 'none';
    listEl.style.display = 'flex';
    listEl.innerHTML = '';

    history.forEach((item, index) => {
      const li = document.createElement('li');
      li.className = 'history-item';
      
      const badgeClass = item.prediction === 1 ? 'badge-danger' : 'badge-success';
      const badgeText = item.prediction === 1 ? 'Flood' : 'Safe';

      li.innerHTML = `
        <div class="history-info">
          <span class="history-state">${escapeHtml(item.state)}</span>
          <span class="history-meta">Prob: ${escapeHtml(item.probability)}% • ${escapeHtml(item.timestamp)}</span>
        </div>
        <span class="badge ${badgeClass}">${badgeText}</span>
      `;

      // Set click listener to restore this history run's inputs to form!
      li.addEventListener('click', () => {
        state.value = item.inputs.State || item.state;
        annualRainfall.value = item.inputs.Annual_Rainfall;
        seasonalRainfall.value = item.inputs.Seasonal_Rainfall;
        cloudCover.value = item.inputs.Cloud_Cover;
        humidity.value = item.inputs.Humidity;
        temperature.value = item.inputs.Temperature;
        riverWaterLevel.value = item.inputs.River_Water_Level;
        drainageCapacity.value = item.inputs.Drainage_Capacity;
        waterFlow.value = item.inputs.Water_Flow;
        reservoirLevel.value = item.inputs.Reservoir_Level;
        soilMoisture.value = item.inputs.Soil_Moisture;

        // Clear error markings
        inputs.forEach(inputObj => clearError(inputObj.element, document.getElementById(inputObj.errorId)));
        
        // Visual indicator on form
        const formCard = document.querySelector('.form-section-card');
        if (formCard) {
          formCard.style.boxShadow = '0 0 20px rgba(59, 130, 246, 0.4)';
          setTimeout(() => {
            formCard.style.boxShadow = 'var(--shadow)';
          }, 600);
        }
      });

      listEl.appendChild(li);
    });
  };

  // Render initial history on load
  renderHistory();

  function validateField(inputObj) {
    if (!inputObj.element) return '';
    const rawVal = inputObj.element.value;
    const errorEl = document.getElementById(inputObj.errorId);
    
    if (rawVal.trim() === '') {
      showError(inputObj.element, errorEl, 'This field is required.');
      return 'This field is required.';
    }

    const valToValidate = inputObj.isNumeric ? parseFloat(rawVal) : rawVal;
    const errorMsg = inputObj.validate(valToValidate);
    
    if (errorMsg) {
      showError(inputObj.element, errorEl, errorMsg);
      return errorMsg;
    } else {
      clearError(inputObj.element, errorEl);
      return '';
    }
  }

  function showError(inputEl, errorEl, msg) {
    inputEl.style.borderColor = 'var(--accent-neon-red)';
    inputEl.style.boxShadow = '0 0 5px rgba(239, 68, 68, 0.3)';
    if (errorEl) {
      errorEl.textContent = msg;
      errorEl.style.display = 'block';
    }
  }

  function clearError(inputEl, errorEl) {
    inputEl.style.borderColor = 'var(--glass-border)';
    inputEl.style.boxShadow = 'none';
    if (errorEl) {
      errorEl.style.display = 'none';
    }
  }

  // Location Auto-Detection
  const btnLocation = document.getElementById('btn-detect-location');
  const statusEl = document.getElementById('location-status');

  if (btnLocation) {
    let mapInstance = null;
    let markerInstance = null;

    // Create beautiful custom animated HTML sonar marker
    const sonarIcon = L.divIcon({
      className: 'sonar-marker',
      html: `
        <div class="sonar-wrapper">
          <div class="sonar-core"></div>
          <div class="sonar-ring sonar-ring-1"></div>
          <div class="sonar-ring sonar-ring-2"></div>
          <div class="sonar-ring sonar-ring-3"></div>
        </div>
      `,
      iconSize: [40, 40],
      iconAnchor: [20, 20]
    });

    const initMap = (lat, lon, placeMarker = true) => {
      const mapContainer = document.getElementById('map-container');
      if (mapContainer) {
        mapContainer.style.display = 'block';
      }

      if (!mapInstance) {
        // Initialize Map centered broad-range over India
        mapInstance = L.map('map').setView([lat, lon], 5);

        // Load API-key-free Dark Command (CSS-filtered OSM), Satellite, Street & Topo layers
        const darkTiles = L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
          attribution: '&copy; OpenStreetMap contributors',
          className: 'dark-osm-tiles',
          maxZoom: 19
        });
        const satelliteTiles = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', {
          attribution: '&copy; Esri World Imagery',
          maxZoom: 18
        });
        const streetTiles = L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
          attribution: '&copy; OpenStreetMap contributors',
          maxZoom: 19
        });
        const topoTiles = L.tileLayer('https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png', {
          attribution: '&copy; OpenTopoMap',
          maxZoom: 17
        });
        darkTiles.addTo(mapInstance);
        L.control.layers({
          '🌑 Dark Command': darkTiles,
          '🛰️ Satellite': satelliteTiles,
          '🗺️ Street Map': streetTiles,
          '⛰️ Terrain Topo': topoTiles
        }, null, { position: 'bottomright' }).addTo(mapInstance);

        // Prevent grey tiles by recalculating size after any map movement/flyTo ends
        mapInstance.on('moveend', () => {
          mapInstance.invalidateSize();
        });

        // Add custom Heatmap Toggle Control to map
        const HeatmapControl = L.Control.extend({
          options: { position: 'topright' },
          onAdd: function() {
            const container = L.DomUtil.create('div', 'leaflet-bar leaflet-control leaflet-custom-control');
            container.style.backgroundColor = 'rgba(17, 24, 39, 0.9)';
            container.style.border = '1px solid var(--glass-border)';
            container.style.borderRadius = '8px';
            container.style.padding = '2px';
            container.style.cursor = 'pointer';
            
            const button = L.DomUtil.create('button', 'heatmap-toggle-btn', container);
            button.innerHTML = '🔥 Toggle Heatmap';
            button.style.background = 'none';
            button.style.border = 'none';
            button.style.color = '#fff';
            button.style.fontFamily = 'inherit';
            button.style.fontSize = '11px';
            button.style.fontWeight = 'bold';
            button.style.padding = '4px 8px';
            button.style.cursor = 'pointer';

            L.DomEvent.on(container, 'click', function(e) {
              L.DomEvent.stopPropagation(e);
              toggleStateHeatmap();
            });

            return container;
          }
        });
        new HeatmapControl().addTo(mapInstance);

        // Bind click event to map to drop pin, fetch weather, and auto-run prediction
        let mapClickSeq = 0;
        mapInstance.on('click', async (e) => {
          const clickLat = e.latlng.lat;
          const clickLon = e.latlng.lng;
          const seq = ++mapClickSeq;

          btnLocation.classList.add('loading');
          btnLocation.disabled = true;
          statusEl.textContent = 'Checking weather and predicting flood risk...';
          statusEl.className = 'location-status';

          // Place/Move the marker
          if (markerInstance) {
            markerInstance.setLatLng([clickLat, clickLon]);
          } else {
            markerInstance = L.marker([clickLat, clickLon], { icon: sonarIcon }).addTo(mapInstance);
          }

          // Fly into clicked location
          mapInstance.flyTo([clickLat, clickLon], 8, {
            animate: true,
            duration: 1.2
          });

          const ok = await getClimateData(clickLat, clickLon, { skipMapFly: true });
          if (ok && seq === mapClickSeq) {
            if (typeof form.requestSubmit === 'function') {
              form.requestSubmit();
            } else {
              form.dispatchEvent(new Event('submit', { cancelable: true, bubbles: true }));
            }
          }
        });
      }

      if (placeMarker) {
        // Smoothly fly into the resolved coordinates
        setTimeout(() => {
          mapInstance.flyTo([lat, lon], 8, {
            animate: true,
            duration: 2.2
          });
        }, 100);

        // Remove existing marker if it exists
        if (markerInstance) {
          mapInstance.removeLayer(markerInstance);
        }

        // Place Leaflet marker
        markerInstance = L.marker([lat, lon], { icon: sonarIcon }).addTo(mapInstance)
          .bindPopup('<b>Climate Station Active</b><br>Continuous telemetry monitoring.');
      }

      // Update map layout to prevent grey/unloaded tile issues
      setTimeout(() => {
        mapInstance.invalidateSize();
      }, 200);
    };

    // Coordinate centroids of supported states to map the closest detected coordinates
    const findClosestState = (lat, lon) => {
      const centroids = {
        'Andhra Pradesh': { lat: 15.9, lon: 79.7 },
        'Arunachal Pradesh': { lat: 28.0, lon: 94.7 },
        'Assam': { lat: 26.2, lon: 92.5 },
        'Bihar': { lat: 25.8, lon: 85.5 },
        'Chhattisgarh': { lat: 21.2, lon: 81.6 },
        'Delhi': { lat: 28.6, lon: 77.2 },
        'Goa': { lat: 15.3, lon: 74.0 },
        'Gujarat': { lat: 22.3, lon: 72.0 },
        'Haryana': { lat: 29.0, lon: 76.0 },
        'Himachal Pradesh': { lat: 32.0, lon: 77.2 },
        'Jammu & Kashmir': { lat: 33.5, lon: 75.0 },
        'Jharkhand': { lat: 23.6, lon: 85.3 },
        'Karnataka': { lat: 15.0, lon: 75.7 },
        'Kerala': { lat: 10.5, lon: 76.5 },
        'Madhya Pradesh': { lat: 23.5, lon: 78.5 },
        'Maharashtra': { lat: 19.5, lon: 75.5 },
        'Manipur': { lat: 24.6, lon: 93.9 },
        'Meghalaya': { lat: 25.5, lon: 91.2 },
        'Mizoram': { lat: 23.3, lon: 92.8 },
        'Nagaland': { lat: 26.1, lon: 94.5 },
        'Odisha': { lat: 20.5, lon: 84.5 },
        'Punjab': { lat: 31.0, lon: 75.5 },
        'Rajasthan': { lat: 26.5, lon: 73.8 },
        'Sikkim': { lat: 27.5, lon: 88.5 },
        'Tamil Nadu': { lat: 11.0, lon: 78.5 },
        'Telangana': { lat: 18.1, lon: 79.0 },
        'Tripura': { lat: 23.8, lon: 91.2 },
        'Uttar Pradesh': { lat: 27.0, lon: 80.5 },
        'Uttarakhand': { lat: 30.1, lon: 79.0 },
        'West Bengal': { lat: 23.0, lon: 88.0 }
      };

      let closestState = 'Maharashtra'; // Default fallback
      let minDistance = Infinity;

      for (const [stateName, coords] of Object.entries(centroids)) {
        const dist = Math.hypot(lat - coords.lat, lon - coords.lon);
        if (dist < minDistance) {
          minDistance = dist;
          closestState = stateName;
        }
      }
      return closestState;
    };

    const selectEl = document.getElementById('State');
    const supportedStates = selectEl ? Array.from(selectEl.options).map(opt => opt.value).filter(val => val !== '') : [];

    const normalizeStateName = (name) => {
      if (!name) return null;
      let clean = name.toLowerCase().replace(/[^a-z0-9]/g, '');
      
      if (clean.includes('delhi')) return 'Delhi';
      if (clean.includes('jammu') || clean.includes('kashmir')) return 'Jammu & Kashmir';
      if (clean.includes('orissa') || clean.includes('odisha')) return 'Odisha';
      
      const match = supportedStates.find(s => {
        let sClean = s.toLowerCase().replace(/[^a-z0-9]/g, '');
        return clean.includes(sClean) || sClean.includes(clean);
      });
      return match || null;
    };

    // Outer variables assigned locally
    renderPrecipitationChart = (historicalData, enteredData = null) => {
      if (!historicalData) return;
      const canvasEl = document.getElementById('precipitation-chart');
      if (!canvasEl) return;
      const ctx = canvasEl.getContext('2d');
      const chartContainer = document.getElementById('chart-container');
      if (chartContainer) chartContainer.style.display = 'block';
      
      if (chartInstance) {
        chartInstance.destroy();
      }
      
      const datasets = [{
        label: '30-Year Climate Avg (mm)',
        data: historicalData.map(val => Math.round(val)),
        borderColor: '#3b82f6',
        backgroundColor: 'rgba(59, 130, 246, 0.05)',
        borderWidth: 2,
        fill: true,
        tension: 0.4,
        pointBackgroundColor: '#60a5fa',
        pointRadius: 3,
        pointHoverRadius: 5
      }];

      if (enteredData) {
        datasets.push({
          label: 'Current Input Profile (mm)',
          data: enteredData.map(val => Math.round(val)),
          borderColor: '#10b981',
          backgroundColor: 'rgba(16, 185, 129, 0.05)',
          borderWidth: 2.5,
          borderDash: [5, 5],
          fill: false,
          tension: 0.4,
          pointBackgroundColor: '#34d399',
          pointRadius: 4,
          pointHoverRadius: 6
        });
      }
      
      chartInstance = new Chart(ctx, {
        type: 'line',
        data: {
          labels: ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'],
          datasets: datasets
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: {
              display: true,
              labels: { color: '#9ca3af', font: { size: 9, family: 'inherit' } }
            },
            tooltip: {
              backgroundColor: 'rgba(17, 24, 39, 0.95)',
              titleColor: '#fff',
              bodyColor: '#fff',
              borderColor: 'rgba(255, 255, 255, 0.1)',
              borderWidth: 1,
              padding: 10,
              displayColors: true,
              callbacks: {
                label: (context) => ` ${context.dataset.label}: ${context.parsed.y} mm`
              }
            }
          },
          scales: {
            x: {
              grid: { color: 'rgba(255, 255, 255, 0.05)' },
              ticks: { color: '#9ca3af', font: { size: 10, family: 'inherit' } }
            },
            y: {
              grid: { color: 'rgba(255, 255, 255, 0.05)' },
              ticks: { color: '#9ca3af', font: { size: 10, family: 'inherit' } }
            }
          }
        }
      });
    };

    // State baseline annual rainfall (proxy for vulnerability styling)
    const stateVulnerability = {
      'Andhra Pradesh': 950,
      'Arunachal Pradesh': 2800,
      'Assam': 2800,
      'Bihar': 1200,
      'Chhattisgarh': 1300,
      'Delhi': 700,
      'Goa': 2900,
      'Gujarat': 700,
      'Haryana': 600,
      'Himachal Pradesh': 1250,
      'Jammu & Kashmir': 800,
      'Jharkhand': 1200,
      'Karnataka': 1200,
      'Kerala': 3000,
      'Madhya Pradesh': 1000,
      'Maharashtra': 1500,
      'Manipur': 1800,
      'Meghalaya': 3500,
      'Mizoram': 2400,
      'Nagaland': 2000,
      'Odisha': 1450,
      'Punjab': 650,
      'Rajasthan': 400,
      'Sikkim': 2700,
      'Tamil Nadu': 950,
      'Telangana': 900,
      'Tripura': 2200,
      'Uttar Pradesh': 950,
      'Uttarakhand': 1500,
      'West Bengal': 1750
    };

    const getHeatmapColor = (rainfall) => {
      if (!rainfall) return 'rgba(255, 255, 255, 0.1)';
      return rainfall > 2500 ? '#991b1b' :  // Extreme risk (dark red)
             rainfall > 1700 ? '#ea580c' :  // High risk (orange)
             rainfall > 1100 ? '#d97706' :  // Moderate risk (amber)
             rainfall > 700  ? '#84cc16' :  // Low-Moderate risk (lime)
                               '#10b981';   // Low risk (emerald)
    };

    let geoJsonLayer = null;
    let heatmapActive = false;
    let legendControl = null;

    const showLegend = () => {
      if (legendControl) return;
      
      legendControl = L.control({ position: 'bottomright' });
      legendControl.onAdd = function() {
        const div = L.DomUtil.create('div', 'info legend');
        div.style.background = 'rgba(17, 24, 39, 0.95)';
        div.style.border = '1px solid var(--glass-border)';
        div.style.borderRadius = '8px';
        div.style.padding = '8px 12px';
        div.style.color = '#fff';
        div.style.fontFamily = 'inherit';
        div.style.fontSize = '10px';
        div.style.lineHeight = '18px';
        div.style.boxShadow = '0 10px 15px -3px rgba(0, 0, 0, 0.5)';
        
        const grades = [0, 700, 1100, 1700, 2500];
        const labels = ['Low Risk', 'Mod-Low', 'Moderate', 'High', 'Extreme'];
        
        div.innerHTML = '<b style="font-size: 11px;">Flood Vulnerability Index</b><br>';
        for (let i = 0; i < grades.length; i++) {
          const color = getHeatmapColor(grades[i] + 1);
          div.innerHTML += `<i style="background: ${color}; width: 12px; height: 12px; float: left; margin-right: 8px; margin-top: 3px; border-radius: 2px;"></i> ${labels[i]} (${grades[i] === 0 ? '<700mm' : grades[i] + 'mm+'})<br>`;
        }
        return div;
      };
      legendControl.addTo(mapInstance);
    };

    const hideLegend = () => {
      if (legendControl) {
        mapInstance.removeControl(legendControl);
        legendControl = null;
      }
    };

    const toggleStateHeatmap = async () => {
      heatmapActive = !heatmapActive;
      const btn = document.querySelector('.heatmap-toggle-btn');
      if (btn) {
        btn.innerHTML = heatmapActive ? '❄️ Hide Heatmap' : '🔥 Toggle Heatmap';
        btn.style.color = heatmapActive ? '#3b82f6' : '#fff';
      }

      if (heatmapActive) {
        statusEl.textContent = 'Loading Indian state vulnerability boundaries...';
        statusEl.className = 'location-status success';
        
        try {
          if (!geoJsonLayer) {
            const geoRes = await fetch('https://raw.githubusercontent.com/civictech-India/INDIA-GEO-JSON-Datasets/main/india_states.json');
            const geoData = await geoRes.json();
            
            geoJsonLayer = L.geoJSON(geoData, {
              style: (feature) => {
                const rawName = feature.properties.NAME_1;
                const normalized = normalizeStateName(rawName);
                const rainfall = stateVulnerability[normalized];
                return {
                  fillColor: getHeatmapColor(rainfall),
                  weight: 1.5,
                  opacity: 1,
                  color: 'rgba(255, 255, 255, 0.15)',
                  fillOpacity: 0.45
                };
              },
              onEachFeature: (feature, layer) => {
                const rawName = feature.properties.NAME_1;
                const normalized = normalizeStateName(rawName) || rawName;
                const rainfall = stateVulnerability[normalized] || 'N/A';
                const riskLevel = rainfall > 2500 ? 'Extreme Vulnerability' :
                                  rainfall > 1700 ? 'High Vulnerability' :
                                  rainfall > 1100 ? 'Moderate Vulnerability' :
                                                    'Low Vulnerability';
                layer.bindTooltip(`<b>${normalized}</b><br>Baseline Rainfall: ${rainfall}mm<br>Status: ${riskLevel}`, {
                  sticky: true,
                  className: 'map-tooltip'
                });
                
                layer.on({
                  mouseover: (e) => {
                    const l = e.target;
                    l.setStyle({
                      fillOpacity: 0.65,
                      weight: 2,
                      color: '#ffffff'
                    });
                  },
                  mouseout: (e) => {
                    geoJsonLayer.resetStyle(e.target);
                  },
                  click: (e) => {
                    const center = e.target.getBounds().getCenter();
                    getClimateData(center.lat, center.lng);
                  }
                });
              }
            });
          }
          
          geoJsonLayer.addTo(mapInstance);
          showLegend();
          statusEl.textContent = 'State flood-risk boundaries overlay active.';
        } catch (err) {
          console.error('GeoJSON loading error:', err);
          statusEl.textContent = 'Failed to load boundary overlays.';
          statusEl.className = 'location-status error';
          heatmapActive = false;
          if (btn) {
            btn.innerHTML = '🔥 Toggle Heatmap';
            btn.style.color = '#fff';
          }
        }
      } else {
        if (geoJsonLayer) {
          mapInstance.removeLayer(geoJsonLayer);
        }
        hideLegend();
        statusEl.textContent = 'State flood-risk boundaries overlay deactivated.';
      }
    };

    let climateRequestSequence = 0;
    const getClimateData = async (lat, lon, options = {}) => {
      const requestSequence = ++climateRequestSequence;
      let success = false;
      try {
        let resolvedState = FloodLocation.coordinates(lat, lon);
        try {
          const geoUrl = `https://api.bigdatacloud.net/data/reverse-geocode-client?latitude=${lat}&longitude=${lon}&localityLanguage=en`;
          const geoRes = await fetch(geoUrl, { signal: AbortSignal.timeout(8000) });
          if (!geoRes.ok) throw new Error('Location lookup unavailable');
          const geoData = await geoRes.json();
          resolvedState = FloodLocation.label(geoData, lat, lon, normalizeStateName);
        } catch (apiErr) {
          console.warn('Location name unavailable; retaining selected coordinates.', apiErr);
        }
        if (requestSequence !== climateRequestSequence) return false;

        statusEl.textContent = `Location resolved (${lat.toFixed(4)}, ${lon.toFixed(4)}) as ${resolvedState}. Fetching weather...`;
        
        // 1. Fetch current weather parameters & 7-day daily forecast (Forecast API)
        const forecastUrl = `https://api.open-meteo.com/v1/forecast?latitude=${lat}&longitude=${lon}&current=temperature_2m,relative_humidity_2m,cloud_cover&daily=temperature_2m_max,precipitation_sum,weathercode&timezone=auto`;
        const forecastRes = await fetch(forecastUrl);
        const forecastData = await forecastRes.json();
        if (requestSequence !== climateRequestSequence) return false;
        if (!forecastRes.ok || forecastData.error) throw new Error('Weather lookup unavailable');

        // Extract Current Weather Features first so forecast fallback can use currTemp
        const currTemp = (forecastData && forecastData.current && forecastData.current.temperature_2m !== undefined) ? forecastData.current.temperature_2m : 28.0;
        const currHumidity = (forecastData && forecastData.current && forecastData.current.relative_humidity_2m !== undefined) ? forecastData.current.relative_humidity_2m : 72;
        const currCloudCover = (forecastData && forecastData.current && forecastData.current.cloud_cover !== undefined) ? forecastData.current.cloud_cover : 45;

        // Populate forecastDaysData
        forecastDaysData = [];
        if (forecastData && forecastData.daily) {
          const daily = forecastData.daily;
          for (let d = 0; d < 7; d++) {
            forecastDaysData.push({
              dayIndex: d + 1,
              date: daily.time[d],
              temp: daily.temperature_2m_max[d] ?? currTemp,
              rain: daily.precipitation_sum[d] ?? 0,
              code: daily.weathercode[d] ?? 0
            });
          }
        }

        // 2. Fetch historical rainfall (Archive API for 30 years with timeout fallback)
        const today = new Date();
        const yesterday = new Date(today);
        yesterday.setDate(today.getDate() - 2);
        const endStr = yesterday.toISOString().split('T')[0];
        const startStr = '1996-01-01';

        statusEl.textContent = `Fetching 30-year precipitation archives (1996 to ${today.getFullYear()})...`;
        let archiveData = null;
        try {
          const ctrl = new AbortController();
          const timer = setTimeout(() => ctrl.abort(), 9000);
          const archiveUrl = `https://archive-api.open-meteo.com/v1/archive?latitude=${lat}&longitude=${lon}&start_date=${startStr}&end_date=${endStr}&daily=precipitation_sum&timezone=auto`;
          const archiveRes = await fetch(archiveUrl, { signal: ctrl.signal });
          clearTimeout(timer);
          if (archiveRes.ok) {
            archiveData = await archiveRes.json();
          }
        } catch (archErr) {
          console.warn('Archive API slow or unavailable, using regional baseline fallback:', archErr);
        }

        if (requestSequence !== climateRequestSequence) return false;
        let avgAnnualRainfall = stateVulnerability[resolvedState] || 1500;
        let avgSeasonalRainfall = avgAnnualRainfall * 0.75;
        let avgMonthlyPrecipitation = [0.02, 0.02, 0.03, 0.04, 0.07, 0.17, 0.23, 0.21, 0.14, 0.04, 0.02, 0.01].map(w => w * avgAnnualRainfall);

        if (archiveData && archiveData.daily && Array.isArray(archiveData.daily.precipitation_sum) && archiveData.daily.precipitation_sum.length > 0) {
          const dailyRain = archiveData.daily.precipitation_sum;
          const dates = archiveData.daily.time;

          let totalRainSum = 0;
          let totalSeasonalSum = 0;
          const monthlySums = new Array(12).fill(0);

          for (let i = 0; i < dailyRain.length; i++) {
            const rain = dailyRain[i] || 0;
            totalRainSum += rain;

            const dateStr = dates[i];
            const monthIndex = parseInt(dateStr.substring(5, 7), 10) - 1;
            if (monthIndex >= 0 && monthIndex < 12) {
              monthlySums[monthIndex] += rain;
            }

            const monthStr = dateStr.substring(5, 7);
            if (monthStr >= '06' && monthStr <= '09') {
              totalSeasonalSum += rain;
            }
          }

          const numYears = Math.max(1, dailyRain.length / 365.25);
          avgAnnualRainfall = totalRainSum / numYears;
          avgSeasonalRainfall = totalSeasonalSum / numYears;
          avgMonthlyPrecipitation = monthlySums.map(sum => sum / numYears);
        }

        // Realistic estimations for hydrometeorological features
        const clampVal = (v, min, max) => Math.min(Math.max(v, min), max);
        // Values derived from a coordinate must be reproducible: the same pin has
        // to give the same inputs every time, which random jitter made impossible.
        const locationJitter = (salt) => {
          const key = `${lat.toFixed(3)},${lon.toFixed(3)},${salt}`;
          let hash = 0;
          for (let i = 0; i < key.length; i += 1) {
            hash = (hash * 31 + key.charCodeAt(i)) % 100000;
          }
          return (hash % 1000) / 1000;
        };
        avgAnnualRainfall = clampVal(avgAnnualRainfall, 50, 9500);
        avgSeasonalRainfall = clampVal(avgSeasonalRainfall, 10, avgAnnualRainfall);
        
        // River Water Level (meters): higher monsoon/seasonal rainfall -> higher stage height
        const avgRiverWaterLevel = clampVal(2.5 + (avgSeasonalRainfall / 280) + locationJitter('river') * 1.5, 0.5, 18.0);
        
        // Drainage Capacity (%): general regional estimate based on annual rainfall (highly wet regions may have overloaded drains)
        const avgDrainageCapacity = clampVal(75 - (avgAnnualRainfall / 70) - locationJitter('drainage') * 10, 15, 95);
        
        // Water Flow (cumecs): correlated with seasonal rain intensity and river height
        const avgWaterFlow = clampVal((avgSeasonalRainfall / 4) + (avgRiverWaterLevel * 25) + locationJitter('flow') * 50, 10, 1500);
        
        // Reservoir Level (%): correlated with annual rainfall baselines
        const avgReservoirLevel = clampVal(35 + (avgAnnualRainfall / 50) + locationJitter('reservoir') * 15, 10, 100);
        
        // Soil Moisture (%): highly correlated with humidity and cloud cover
        const avgSoilMoisture = clampVal((currHumidity * 0.5) + (currCloudCover * 0.3) + (avgSeasonalRainfall / 60) + locationJitter('soil') * 10, 5, 100);

        // Update chart title dynamically to reflect the 30-year span
        const titleEl = document.getElementById('chart-title-text');
        if (titleEl) {
          titleEl.textContent = `30-Year Average Monthly Precipitation Trend (1996 - ${today.getFullYear()}) (mm)`;
        }

        currentHistoricalMonthly = avgMonthlyPrecipitation;
        currentHistoricalAnnual = avgAnnualRainfall;

        // Render the monthly precipitation trend chart
        renderPrecipitationChart(avgMonthlyPrecipitation);

        // Autofill the form inputs
        FloodLocation.select(state, resolvedState);

        annualRainfall.value = Math.round(avgAnnualRainfall);
        cloudCover.value = Math.round(currCloudCover);
        seasonalRainfall.value = Math.round(avgSeasonalRainfall);
        temperature.value = currTemp.toFixed(1);
        humidity.value = Math.round(currHumidity);
        riverWaterLevel.value = avgRiverWaterLevel.toFixed(2);
        drainageCapacity.value = Math.round(avgDrainageCapacity);
        waterFlow.value = Math.round(avgWaterFlow);
        reservoirLevel.value = Math.round(avgReservoirLevel);
        soilMoisture.value = Math.round(avgSoilMoisture);

        // Render forecast cards carousel
        const forecastSection = document.getElementById('forecast-section');
        const forecastCarousel = document.getElementById('forecast-carousel');
        if (forecastSection && forecastCarousel && forecastDaysData.length > 0) {
          forecastSection.style.display = 'block';
          forecastCarousel.innerHTML = '';
          forecastDaysData.forEach(fd => {
            let emoji = '☀️';
            if (fd.code >= 51 && fd.code <= 67) emoji = '🌧️';
            else if (fd.code >= 71 && fd.code <= 86) emoji = '🌨️';
            else if (fd.code >= 95) emoji = '⛈️';
            else if (fd.code > 0) emoji = '🌤️';

            const card = document.createElement('div');
            card.style.background = 'rgba(255, 255, 255, 0.03)';
            card.style.border = '1px solid var(--glass-border)';
            card.style.borderRadius = '8px';
            card.style.padding = '8px 12px';
            card.style.minWidth = '95px';
            card.style.textAlign = 'center';
            
            const dateObj = new Date(fd.date);
            const formattedDate = dateObj.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });

            card.innerHTML = `
              <div style="font-size: 0.65rem; color: var(--text-secondary); margin-bottom: 2px;">${formattedDate}</div>
              <div style="font-size: 1.4rem; margin: 4px 0;">${emoji}</div>
              <div style="font-size: 0.8rem; font-weight: bold; color: var(--text-primary);">${fd.temp.toFixed(1)}°C</div>
              <div style="font-size: 0.65rem; color: var(--accent-blue);">${fd.rain.toFixed(1)} mm</div>
            `;
            forecastCarousel.appendChild(card);
          });
        }

        // Trigger visual validation clear
        inputs.forEach(inputObj => clearError(inputObj.element, document.getElementById(inputObj.errorId)));

        // Initialize Map & Elevation Check
        if (!options.skipMapFly) {
          initMap(lat, lon);
        }
        syncAllSliders();
        fetchElevationProfile(lat, lon, parseFloat(riverWaterLevel.value) || 5.2);

        statusEl.textContent = `Climate data loaded for ${resolvedState} (${lat.toFixed(4)}, ${lon.toFixed(4)})`;
        statusEl.className = 'location-status success';
        success = true;
      } catch (err) {
        if (requestSequence !== climateRequestSequence) return false;
        console.error(err);
        statusEl.textContent = 'Error connecting to weather services. Please fill details manually.';
        statusEl.className = 'location-status error';
      } finally {
        if (requestSequence === climateRequestSequence) {
          btnLocation.classList.remove('loading');
          btnLocation.disabled = false;
        }
      }
      return success;
    };

    const fallbackToIP = async () => {
      // Server-side lookup: browser CORS, ad-blockers and per-IP free tiers used to break
      // a direct fetch to a public IP API and surface one opaque message.
      statusEl.textContent = 'GPS unavailable. Asking the server for an approximate location...';
      statusEl.className = 'location-status';
      try {
        const res = await fetch('/api/geolocate', { headers: { Accept: 'application/json' } });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data && Number.isFinite(data.lat) && Number.isFinite(data.lon)) {
          const ok = await getClimateData(data.lat, data.lon);
          if (ok) {
            const where = [data.city, data.state].filter(Boolean).join(', ');
            statusEl.textContent = `Approximate location from your network${where ? ' (' + where + ')' : ''}.`;
            if (typeof form.requestSubmit === 'function') {
              form.requestSubmit();
            } else {
              form.dispatchEvent(new Event('submit', { cancelable: true, bubbles: true }));
            }
            return;
          }
        }
        throw new Error(data.error || `geolocation lookup failed (${res.status})`);
      } catch (err) {
        console.error('IP geolocation failed:', err);
        statusEl.textContent = `Could not resolve your location (${err.message}). ` +
          'Allow location access in the browser, or type the place name and pick a suggestion.';
        statusEl.className = 'location-status error';
        btnLocation.classList.remove('loading');
        btnLocation.disabled = false;
      }
    };

    btnLocation.addEventListener('click', () => {
      btnLocation.classList.add('loading');
      btnLocation.disabled = true;
      statusEl.textContent = 'Requesting location...';
      statusEl.className = 'location-status';

      if (!navigator.geolocation) {
        fallbackToIP();
      } else {
        navigator.geolocation.getCurrentPosition(
          async (position) => {
            const lat = position.coords.latitude;
            const lon = position.coords.longitude;
            const ok = await getClimateData(lat, lon);
            if (ok) {
              if (typeof form.requestSubmit === 'function') {
                form.requestSubmit();
              } else {
                form.dispatchEvent(new Event('submit', { cancelable: true, bubbles: true }));
              }
            }
          },
          async (error) => {
            // Do not throw the reason away: "permission denied", "OS location off"
            // and "timeout" need different advice, and only the last is worth retrying.
            const reasons = {
              1: 'permission for location was denied',
              2: 'the device could not determine a position',
              3: 'the location request timed out'
            };
            const reason = reasons[error && error.code] || 'location was unavailable';
            console.warn('Browser geolocation failed:', reason, error);
            statusEl.textContent = `Browser location unavailable (${reason}). Trying your network location...`;
            await fallbackToIP();
          },
          { enableHighAccuracy: false, timeout: 10000, maximumAge: 300000 }
        );
      }
    });

    // AI Flood Copilot Floating Chat Widget Interactions
    const chatToggle = document.getElementById('chat-toggle-btn');
    const chatDrawer = document.getElementById('chat-drawer');
    const chatClose = document.getElementById('chat-close-btn');
    const chatForm = document.getElementById('chat-input-form');
    const chatInput = document.getElementById('chat-input-field');
    const chatMessages = document.getElementById('chat-messages');

    if (chatToggle && chatDrawer && chatClose && chatForm && chatInput && chatMessages) {
      chatToggle.addEventListener('click', (e) => {
        e.stopPropagation();
        const isOpen = chatDrawer.style.display === 'flex';
        chatDrawer.style.display = isOpen ? 'none' : 'flex';
        if (!isOpen) {
          chatInput.focus();
        }
      });

      chatClose.addEventListener('click', (e) => {
        e.stopPropagation();
        chatDrawer.style.display = 'none';
      });

      // Prevent clicks inside chat drawer from propagating to map
      chatDrawer.addEventListener('click', (e) => {
        e.stopPropagation();
      });

      chatForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        const text = chatInput.value.trim();
        if (!text) return;

        chatInput.value = '';
        
        // User message bubble
        const userMsg = document.createElement('div');
        userMsg.style.alignSelf = 'flex-end';
        userMsg.style.background = 'var(--accent-blue)';
        userMsg.style.color = '#fff';
        userMsg.style.borderRadius = '8px 8px 0 8px';
        userMsg.style.padding = '8px 12px';
        userMsg.style.maxWidth = '85%';
        userMsg.textContent = text;
        chatMessages.appendChild(userMsg);
        chatMessages.scrollTop = chatMessages.scrollHeight;

        // Loading indicator bubble
        const loadingMsg = document.createElement('div');
        loadingMsg.style.background = 'rgba(255, 255, 255, 0.05)';
        loadingMsg.style.border = '1px solid rgba(255, 255, 255, 0.05)';
        loadingMsg.style.borderRadius = '8px 8px 8px 0';
        loadingMsg.style.padding = '8px 12px';
        loadingMsg.style.maxWidth = '85%';
        loadingMsg.innerHTML = '<span style="animation: pulse 1s infinite;">Thinking...</span>';
        chatMessages.appendChild(loadingMsg);
        chatMessages.scrollTop = chatMessages.scrollHeight;

        try {
          const res = await fetch('/api/chat', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ message: text })
          });
          const result = await res.json();
          chatMessages.removeChild(loadingMsg);

          if (result && result.success) {
            const aiMsg = document.createElement('div');
            aiMsg.style.background = 'rgba(255, 255, 255, 0.05)';
            aiMsg.style.border = '1px solid rgba(255, 255, 255, 0.05)';
            aiMsg.style.borderRadius = '8px 8px 8px 0';
            aiMsg.style.padding = '8px 12px';
            aiMsg.style.maxWidth = '85%';
            
            // Escape HTML first, then format bold text and line breaks safely
            let replyHtml = escapeHtml(result.reply)
              .replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>')
              .replace(/\n/g, '<br>')
              .replace(/- (.*?)(<br>|$)/g, '• $1$2');
              
            aiMsg.innerHTML = replyHtml;
            chatMessages.appendChild(aiMsg);
          } else {
            const errorMsg = document.createElement('div');
            errorMsg.style.color = '#ef4444';
            errorMsg.textContent = 'Failed to generate response.';
            chatMessages.appendChild(errorMsg);
          }
        } catch (err) {
          chatMessages.removeChild(loadingMsg);
          const errorMsg = document.createElement('div');
          errorMsg.style.color = '#ef4444';
          errorMsg.textContent = 'Network connection failed.';
          chatMessages.appendChild(errorMsg);
        }
        chatMessages.scrollTop = chatMessages.scrollHeight;
      });
    }

    // Vulnerability Radar Chart Implementation
    renderRadarChart = (payload) => {
      const canvasEl = document.getElementById('vulnerability-radar-chart');
      if (!canvasEl) return;
      const ctx = canvasEl.getContext('2d');

      if (radarChartInstance) {
        radarChartInstance.destroy();
      }

      // Normalize inputs into 0-100 scale coordinates
      const stressVal = Math.min(100, Math.round(((parseFloat(payload.Seasonal_Rainfall) || 0) / 2250) * 100));
      const loadVal = Math.min(100, Math.round(((parseFloat(payload.River_Water_Level) || 0) / 10) * 100));
      const velocityVal = Math.min(100, Math.round(((parseFloat(payload.Water_Flow) || 0) / 900) * 100));
      const saturationVal = Math.min(100, Math.round(parseFloat(payload.Soil_Moisture) || 0));
      const drainageVal = Math.min(100, Math.round(100 - (parseFloat(payload.Drainage_Capacity) || 0)));
      const reservoirVal = Math.min(100, Math.round(parseFloat(payload.Reservoir_Level) || 0));

      radarChartInstance = new Chart(ctx, {
        type: 'radar',
        data: {
          labels: ['Rain Stress', 'River Level', 'Flow Velocity', 'Soil Saturation', 'Drainage Const.', 'Reservoir Load'],
          datasets: [{
            label: 'Threat Indicator (%)',
            data: [stressVal, loadVal, velocityVal, saturationVal, drainageVal, reservoirVal],
            borderColor: 'rgba(239, 68, 68, 0.85)',
            backgroundColor: 'rgba(239, 68, 68, 0.18)',
            borderWidth: 2,
            pointBackgroundColor: '#ef4444',
            pointBorderColor: '#fff',
            pointHoverBackgroundColor: '#fff',
            pointHoverBorderColor: '#ef4444'
          }]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { display: false }
          },
          scales: {
            r: {
              grid: { color: 'rgba(255, 255, 255, 0.08)' },
              angleLines: { color: 'rgba(255, 255, 255, 0.08)' },
              pointLabels: { color: '#9ca3af', font: { size: 9, family: 'inherit' } },
              ticks: { display: false },
              suggestedMin: 0,
              suggestedMax: 100
            }
          }
        }
      });
    };

    // Sonic Siren Web Audio API Alarm
    startSonicAlarm = () => {
      if (audioMuted) return;
      stopSonicAlarm();

      try {
        if (!audioCtx) {
          audioCtx = new (window.AudioContext || window.webkitAudioContext)();
        }

        sirenOsc = audioCtx.createOscillator();
        sirenGain = audioCtx.createGain();

        sirenOsc.type = 'sine';
        sirenOsc.frequency.setValueAtTime(330, audioCtx.currentTime);
        sirenGain.gain.setValueAtTime(0.06, audioCtx.currentTime);

        sirenOsc.connect(sirenGain);
        sirenGain.connect(audioCtx.destination);
        sirenOsc.start();

        let frequencyToggle = true;
        sirenInterval = setInterval(() => {
          if (!sirenOsc || !audioCtx) return;
          const targetFreq = frequencyToggle ? 480 : 330;
          sirenOsc.frequency.exponentialRampToValueAtTime(targetFreq, audioCtx.currentTime + 0.35);
          frequencyToggle = !frequencyToggle;
        }, 550);
      } catch (err) {
        console.warn('Web Audio Context initialization failed.', err);
      }
    };

    stopSonicAlarm = () => {
      if (sirenInterval) {
        clearInterval(sirenInterval);
        sirenInterval = null;
      }
      if (sirenOsc) {
        try {
          sirenOsc.stop();
          sirenOsc.disconnect();
        } catch(e) {}
        sirenOsc = null;
      }
      if (sirenGain) {
        sirenGain.disconnect();
        sirenGain = null;
      }
    };

    // Mute Warning Audio controls
    const btnMute = document.getElementById('btn-audio-mute');
    if (btnMute) {
      btnMute.addEventListener('click', () => {
        audioMuted = !audioMuted;
        btnMute.textContent = audioMuted ? '🔇' : '🔊';
        
        if (audioMuted) {
          stopSonicAlarm();
        } else {
          // If active critical status, trigger alarm immediately on unmute
          const statusText = document.getElementById('result-status-text');
          if (statusText && statusText.textContent.includes('Critical')) {
            startSonicAlarm();
          }
        }
      });
    }

    // National Flood Monitoring Grid Populator
    const initNationalGrid = () => {
      const gridContainer = document.getElementById('monitoring-grid-container');
      if (!gridContainer) return;
      
      const statesList = [
        { name: 'Kerala', lat: 10.8505, lon: 76.2711, risk: 'Moderate', color: '#d97706', base: 3000 },
        { name: 'Goa', lat: 15.2993, lon: 74.1240, risk: 'Critical', color: '#dc2626', base: 2900 },
        { name: 'Assam', lat: 26.2006, lon: 92.9376, risk: 'Critical', color: '#dc2626', base: 2800 },
        { name: 'Maharashtra', lat: 19.7515, lon: 75.7139, risk: 'Low', color: '#059669', base: 1500 },
        { name: 'Bihar', lat: 25.0961, lon: 85.3131, risk: 'Moderate', color: '#d97706', base: 1200 },
        { name: 'Gujarat', lat: 22.2587, lon: 71.1924, risk: 'Low', color: '#059669', base: 700 },
        { name: 'Andhra Pradesh', lat: 15.9129, lon: 79.7400, risk: 'Low', color: '#059669', base: 950 },
        { name: 'West Bengal', lat: 22.9868, lon: 87.8550, risk: 'Moderate', color: '#d97706', base: 1750 },
        { name: 'Odisha', lat: 20.9517, lon: 85.0985, risk: 'Moderate', color: '#d97706', base: 1500 },
        { name: 'Jammu & Kashmir', lat: 33.7782, lon: 76.5762, risk: 'Low', color: '#059669', base: 800 }
      ];

      gridContainer.innerHTML = '';
      statesList.forEach(s => {
        const card = document.createElement('div');
        card.style.background = 'rgba(255, 255, 255, 0.03)';
        card.style.border = '1px solid var(--glass-border)';
        card.style.borderRadius = '8px';
        card.style.padding = '8px 10px';
        card.style.cursor = 'pointer';
        card.style.textAlign = 'center';
        card.style.transition = 'transform 0.2s, background-color 0.2s';
        
        card.innerHTML = `
          <div style="font-weight: bold; font-size: 0.8rem; color: var(--text-primary); margin-bottom: 4px;">${s.name}</div>
          <span style="font-size: 0.65rem; padding: 2px 6px; border-radius: 4px; background: ${s.color}22; border: 1px solid ${s.color}; color: ${s.color}; font-weight: bold;">${s.risk}</span>
        `;

        card.addEventListener('mouseover', () => {
          card.style.transform = 'translateY(-2px)';
          card.style.background = 'rgba(255,255,255,0.06)';
        });
        card.addEventListener('mouseout', () => {
          card.style.transform = 'translateY(0)';
          card.style.background = 'rgba(255,255,255,0.03)';
        });

        card.addEventListener('click', async () => {
          state.value = s.name;
          // One shared profile table: the same values the dropdown would load.
          await loadStateProfiles();
          applyStateProfile(s.name);

          if (mapInstance) {
            mapInstance.flyTo([s.lat, s.lon], 7);
            if (markerInstance) {
              markerInstance.setLatLng([s.lat, s.lon]);
            } else {
              markerInstance = L.marker([s.lat, s.lon], { icon: sonarIcon }).addTo(mapInstance);
            }
          }
          fetchElevationProfile(s.lat, s.lon, parseFloat(riverWaterLevel.value) || 5.2);
          loadRiverOutlook(s.lat, s.lon);
        });
        gridContainer.appendChild(card);
      });
    };

    // Toggle Collapsible Grid View
    const btnToggleGrid = document.getElementById('btn-toggle-grid');
    const gridContainer = document.getElementById('monitoring-grid-container');
    const toggleIcon = document.getElementById('grid-toggle-icon');
    if (btnToggleGrid && gridContainer && toggleIcon) {
      btnToggleGrid.addEventListener('click', () => {
        const isCollapsed = gridContainer.style.display === 'none';
        gridContainer.style.display = isCollapsed ? 'grid' : 'none';
        toggleIcon.textContent = isCollapsed ? '▼ Collapse' : '▲ Expand';
      });
    }

    // Call Grid Init on startup
    initNationalGrid();

    // Shelter Coordinates Map
    const shelterCoords = {
      "Trivandrum Central Relief Center": [8.5060, 76.9615],
      "Ernakulam Town Shelter": [9.9816, 76.2999],
      "Kozhikode Stadium Hall": [11.2588, 75.7804],
      "Margao Community Center": [15.2736, 73.9582],
      "Panaji Stadium Shelter": [15.4909, 73.8278],
      "Guwahati Stadium Camp": [26.1158, 91.7086],
      "Dibrugarh Relief Zone": [27.4728, 94.9120],
      "Silchar Community Hall": [24.8333, 92.7789],
      "Mumbai Central Gymnasium": [19.0760, 72.8777],
      "Pune Relief Camp": [18.5204, 73.8567],
      "Patna Relief Depot": [25.5941, 85.1376],
      "Gaya School Shelter": [24.7914, 85.0002],
      "Ahmedabad Center": [23.0225, 72.5714],
      "Vijayawada Hall": [16.5062, 80.6480],
      "Kolkata Stadium Camp": [22.5726, 88.3639],
      "Bhubaneswar Center": [20.2961, 85.8245],
      "Srinagar Camp": [34.0837, 74.7973]
    };

    // Draw safety evac corridor routes on Map
    const btnEvacAction = document.getElementById('btn-draw-evac');
    if (btnEvacAction) {
      btnEvacAction.addEventListener('click', () => {
        if (!mapInstance || !markerInstance) return;

        // Clear previous runs
        evacRouteLines.forEach(l => mapInstance.removeLayer(l));
        evacShelterMarkers.forEach(m => mapInstance.removeLayer(m));
        evacRouteLines = [];
        evacShelterMarkers = [];

        const startLatLng = markerInstance.getLatLng();
        const start = [startLatLng.lat, startLatLng.lng];

        // Find nearest shelter from returned locations
        let closestShelterName = null;
        let closestShelterCoord = null;
        let minDistance = Infinity;

        lastEmergencyShelters.forEach(sName => {
          const coord = shelterCoords[sName];
          if (coord) {
            const dist = Math.pow(coord[0] - start[0], 2) + Math.pow(coord[1] - start[1], 2);
            if (dist < minDistance) {
              minDistance = dist;
              closestShelterName = sName;
              closestShelterCoord = coord;
            }
          }
        });

        // Fallback closest to any shelter if none mapped
        if (!closestShelterCoord) {
          const firstKey = Object.keys(shelterCoords)[0];
          closestShelterName = firstKey;
          closestShelterCoord = shelterCoords[firstKey];
        }

        // Draw animated routing line
        const evacPoly = L.polyline([start, closestShelterCoord], {
          color: '#10b981',
          weight: 4.5,
          className: 'evac-flow-line'
        }).addTo(mapInstance);
        evacRouteLines.push(evacPoly);

        // Draw Safety Shelter marker
        const shelterIcon = L.divIcon({
          html: `
            <div style="background: #10b981; border: 2px solid #fff; border-radius: 50%; width: 28px; height: 28px; display: flex; align-items: center; justify-content: center; font-size: 14px; box-shadow: 0 0 10px rgba(16, 185, 129, 0.7);">
              🏢
            </div>
          `,
          iconSize: [28, 28],
          iconAnchor: [14, 14]
        });

        const shelterMarker = L.marker(closestShelterCoord, { icon: shelterIcon }).addTo(mapInstance);
        shelterMarker.bindPopup(`
          <div style="color: #fff; font-family: sans-serif; min-width: 150px;">
            <strong style="color: #10b981; font-size: 0.9rem;">🏢 Safety Relief Shelter</strong><br>
            <span style="font-size: 0.8rem;">${closestShelterName}</span><br>
            <hr style="border: 0; border-top: 1px solid rgba(255,255,255,0.1); margin: 6px 0;">
            <em style="font-size: 0.75rem; color: #9ca3af;">Safe evacuation route corridor has been plotted on the map.</em>
          </div>
        `).addTo(mapInstance);
        
        shelterMarker.openPopup();
        evacShelterMarkers.push(shelterMarker);

        // Zoom fit bounds to include start and end
        const bounds = L.latLngBounds([start, closestShelterCoord]);
        mapInstance.fitBounds(bounds, { padding: [50, 50] });

        // Update transit planner and checklist with actual coordinate distance in km
        lastCalculatedDistance = Math.max(1.5, Math.sqrt(minDistance) * 111.3);
        if (updateTransitCalculator) updateTransitCalculator(lastCalculatedDistance, closestShelterName);
        if (updateResponseChecklist) updateResponseChecklist(true, state.value || 'Region', closestShelterName, lastEmergencyHelpline, riverWaterLevel.value || '7.5');
      });
    }

    // EAS Emergency Alert Beep and Voice Synthesizer
    let easSpeech = null;
    let easNoiseNode = null;

    playEasBroadcast = () => {
      // 1. Cancel ongoing speech
      window.speechSynthesis.cancel();
      stopEasBroadcast();

      try {
        if (!audioCtx) {
          audioCtx = new (window.AudioContext || window.webkitAudioContext)();
        }

        const osc1 = audioCtx.createOscillator();
        const osc2 = audioCtx.createOscillator();
        const easGain = audioCtx.createGain();

        // Standard Civil EAS Dual Frequencies
        osc1.frequency.setValueAtTime(853, audioCtx.currentTime);
        osc2.frequency.setValueAtTime(960, audioCtx.currentTime);
        easGain.gain.setValueAtTime(0.08, audioCtx.currentTime);

        osc1.connect(easGain);
        osc2.connect(easGain);
        easGain.connect(audioCtx.destination);

        osc1.start();
        osc2.start();

        // Flash red beacon during audio play
        const beacon = document.getElementById('eas-broadcast-widget');
        if (beacon) beacon.style.background = 'rgba(239, 68, 68, 0.35)';

        // Beep runs for 1.3 seconds, then start robot TTS announcement
        setTimeout(() => {
          osc1.stop();
          osc2.stop();
          osc1.disconnect();
          osc2.disconnect();
          easGain.disconnect();

          // Generate radio static background noise
          const bufferSize = audioCtx.sampleRate * 2;
          const noiseBuffer = audioCtx.createBuffer(1, bufferSize, audioCtx.sampleRate);
          const output = noiseBuffer.getChannelData(0);
          for (let i = 0; i < bufferSize; i++) {
            output[i] = Math.random() * 2 - 1;
          }

          const whiteNoise = audioCtx.createBufferSource();
          whiteNoise.buffer = noiseBuffer;
          whiteNoise.loop = true;

          const filter = audioCtx.createBiquadFilter();
          filter.type = 'bandpass';
          filter.frequency.value = 800; // bandpass filter for radio sound

          easNoiseNode = audioCtx.createGain();
          easNoiseNode.gain.setValueAtTime(0.015, audioCtx.currentTime); // very low static hum

          whiteNoise.connect(filter);
          filter.connect(easNoiseNode);
          easNoiseNode.connect(audioCtx.destination);
          whiteNoise.start();

          // Voice synthesis
          const stateVal = state.value || 'Indian subregions';
          const probVal = document.getElementById('metric-prob-val').textContent;
          const alertText = `Attention. A Level Four Critical Flood warning has been declared for ${stateVal}. The mathematical simulation reports a threat probability of ${probVal} percent. River stage heights are dangerous. Evacuation corridors have been generated. Evacuate immediately.`;

          easSpeech = new SpeechSynthesisUtterance(alertText);
          easSpeech.rate = 0.9;
          easSpeech.pitch = 0.85; // robotic voice pitch

          easSpeech.onend = () => {
            stopEasBroadcast();
          };

          window.speechSynthesis.speak(easSpeech);
        }, 1300);

      } catch (err) {
        console.warn('EAS Synth Web Audio trigger failed.', err);
      }
    };

    stopEasBroadcast = () => {
      window.speechSynthesis.cancel();
      if (easNoiseNode) {
        try {
          easNoiseNode.disconnect();
        } catch(e){}
        easNoiseNode = null;
      }
      const beacon = document.getElementById('eas-broadcast-widget');
      if (beacon) beacon.style.background = 'rgba(220, 38, 38, 0.1)';
    };

    // Bind EAS trigger button clicks
    const btnEas = document.getElementById('eas-broadcast-widget');
    if (btnEas) {
      btnEas.addEventListener('click', () => {
        playEasBroadcast();
      });
    }

    form.addEventListener('reset', () => {
      setTimeout(syncAllSliders, 10);
    });

    // updateResponseChecklist Implementation
    updateResponseChecklist = (isWarning, rState, shelterName, helpline, riverLvl) => {
      const container = document.getElementById('mitigation-checklist-container');
      const wrapper = document.getElementById('checklist-items-wrapper');
      const progText = document.getElementById('checklist-progress-text');
      if (!container || !wrapper) return;

      if (!isWarning) {
        container.style.display = 'none';
        return;
      }

      container.style.display = 'block';
      
      const tasks = [
        { id: 'task-alert', text: `📞 Alert Authority: Contact ${escapeHtml(rState)} SDMA helpline at ${escapeHtml(helpline)}` },
        { id: 'task-shelter', text: `🏢 Evacuation Prep: Mobilize safety corridors to ${escapeHtml(shelterName)}` },
        { id: 'task-river', text: `🌊 Flood Barrier: Deploy sandbags on banks (current river level: ${escapeHtml(riverLvl)}m)` },
        { id: 'task-valves', text: `🔧 Engineering: Raise drainage capacity to buffer water flow` }
      ];

      wrapper.innerHTML = '';
      const savedStates = JSON.parse(localStorage.getItem('flood_checklist_states') || '{}');

      tasks.forEach(t => {
        const isChecked = savedStates[t.id] === true;
        const div = document.createElement('div');
        div.style.display = 'flex';
        div.style.alignItems = 'flex-start';
        div.style.gap = '8px';
        div.style.fontSize = '0.78rem';
        div.style.color = 'var(--text-secondary)';
        
        div.innerHTML = `
          <input type="checkbox" id="${t.id}" ${isChecked ? 'checked' : ''} style="margin-top: 2px; cursor: pointer;">
          <label for="${t.id}" style="cursor: pointer; line-height: 1.3; ${isChecked ? 'text-decoration: line-through; opacity: 0.5;' : ''}">${t.text}</label>
        `;

        const checkbox = div.querySelector('input');
        const label = div.querySelector('label');
        checkbox.addEventListener('change', (e) => {
          const checked = e.target.checked;
          label.style.textDecoration = checked ? 'line-through' : 'none';
          label.style.opacity = checked ? '0.5' : '1.0';
          
          const curStates = JSON.parse(localStorage.getItem('flood_checklist_states') || '{}');
          curStates[t.id] = checked;
          localStorage.setItem('flood_checklist_states', JSON.stringify(curStates));
          
          updateProgress();
        });

        wrapper.appendChild(div);
      });

      const updateProgress = () => {
        const boxes = wrapper.querySelectorAll('input[type="checkbox"]');
        const total = boxes.length;
        const completed = Array.from(boxes).filter(b => b.checked).length;
        const pct = Math.round((completed / total) * 100);
        progText.textContent = `${completed}/${total} Tasks Completed (${pct}%)`;
      };

      updateProgress();
    };

    // updateTransitCalculator Implementation
    updateTransitCalculator = (distanceKm, shelterName) => {
      const container = document.getElementById('transit-calculator-container');
      const results = document.getElementById('transit-calc-results');
      const popInput = document.getElementById('calc-pop');
      const capInput = document.getElementById('calc-cap');
      if (!container || !results || !popInput || !capInput) return;

      container.style.display = 'block';

      const recalculate = () => {
        const pop = parseInt(popInput.value, 10) || 450;
        const cap = parseInt(capInput.value, 10) || 45;
        const buses = Math.ceil(pop / cap);
        const evacHours = ((buses * 0.12) + (distanceKm / 35.0)).toFixed(1);

        results.innerHTML = `
          <div style="margin-bottom: 4px;">• Target Destination: <strong style="color:#fff;">${escapeHtml(shelterName)}</strong></div>
          <div style="margin-bottom: 4px;">• Transit Distance: <strong style="color:var(--accent-blue);">${distanceKm.toFixed(1)} km</strong></div>
          <div style="margin-bottom: 4px;">• Vehicles Needed: <strong style="color:#fbbf24;">${buses} buses</strong> (at ${cap} cap)</div>
          <div>• Estimated Evacuation Window: <strong style="color:#34d399;">${evacHours} hours</strong></div>
        `;
      };

      recalculate();
      popInput.oninput = recalculate;
      capInput.oninput = recalculate;
    };

    // runMitigationAnalysis Implementation
    runMitigationAnalysis = async (isWarning, payload) => {
      const container = document.getElementById('whatif-advisor-container');
      const textEl = document.getElementById('whatif-advisor-text');
      if (!container || !textEl) return;

      if (!isWarning) {
        container.style.display = 'none';
        return;
      }

      container.style.display = 'block';
      textEl.textContent = 'Analyzing parameters to suggest optimal mitigation targets...';

      const testPayload1 = { ...payload, Drainage_Capacity: 75.0 };
      const testPayload2 = { ...payload, River_Water_Level: Math.max(1.0, payload.River_Water_Level - 2.5) };
      const testPayload3 = { ...payload, Reservoir_Level: Math.max(10, payload.Reservoir_Level - 20) };

      const getPrediction = async (p) => {
        try {
          const res = await fetch('/api/predict', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ...p, log_run: false })
          });
          const data = await res.json();
          return data.success && data.prediction === 0;
        } catch (e) {
          return false;
        }
      };

      const [safeWithDrainage, safeWithRiver, safeWithReservoir] = await Promise.all([
        getPrediction(testPayload1),
        getPrediction(testPayload2),
        getPrediction(testPayload3)
      ]);

      let suggestions = [];
      if (safeWithDrainage) {
        suggestions.push(`🔧 <strong>Drainage Optimization</strong>: Raise local drainage efficiency to <strong>75%</strong> (current: ${payload.Drainage_Capacity}%) to clear water pooling.`);
      }
      if (safeWithRiver) {
        const targetRiver = (payload.River_Water_Level - 2.5).toFixed(1);
        suggestions.push(`🌊 <strong>Hydrological Spillways</strong>: Release upstream reservoir water early to lower river level to <strong>${targetRiver}m</strong> (current: ${payload.River_Water_Level}m).`);
      }
      if (safeWithReservoir) {
        const targetRes = Math.round(payload.Reservoir_Level - 20);
        suggestions.push(`🔋 <strong>Reservoir Buffer</strong>: Open emergency sluices to discharge reservoir level to <strong>${targetRes}%</strong> (current: ${payload.Reservoir_Level}%) before the peak monsoonal period.`);
      }

      if (suggestions.length === 0) {
        textEl.innerHTML = `⚠️ <strong>Extreme Meteorological Stress</strong>: Combined rainfall values exceed structural buffering capacities. Focus entirely on immediate evacuation corridor mobilization.`;
      } else {
        textEl.innerHTML = `Mitigation options to reduce risk level to <strong>Stable</strong>:<br><br>` + suggestions.map(s => `• ${s}`).join('<br><br>');
      }
    };

    // initSluiceSimulator Implementation
    initSluiceSimulator = (payload) => {
      const container = document.getElementById('sluice-simulator-container');
      const slider = document.getElementById('sluice-slider');
      const posText = document.getElementById('sluice-position-text');
      const badge = document.getElementById('sluice-status-badge');
      const resVal = document.getElementById('sluice-res-val');
      const riverVal = document.getElementById('sluice-river-val');
      const flowVal = document.getElementById('sluice-flow-val');
      const feedback = document.getElementById('sluice-feedback-text');
      
      if (!container || !slider || !posText || !badge || !resVal || !riverVal || !flowVal || !feedback) return;

      container.style.display = 'block';
      slider.value = 40; // Default startup gate opening

      const baseRes = parseFloat(payload.Reservoir_Level) || 50;
      const baseRiver = parseFloat(payload.River_Water_Level) || 4.5;
      const baseFlow = parseFloat(payload.Water_Flow) || 300;

      const updateSimulation = () => {
        const val = parseInt(slider.value, 10);
        posText.textContent = `${val}% Open`;

        // Calculate physical propagation effects
        const flowOut = (val / 100.0) * 800; // max outflow addition is 800 cumecs
        const currentFlow = Math.round(baseFlow + (flowOut - 320));
        const currentRiver = Math.max(0.5, parseFloat((baseRiver + (currentFlow - baseFlow) * 0.006).toFixed(2)));
        const currentRes = Math.min(115, Math.max(5, Math.round(baseRes - (val - 40) * 0.6)));

        // Update displays
        resVal.innerHTML = currentRes >= 100 
          ? `<span style="color:#ef4444; font-weight:bold;">${currentRes}% ⚠️ OVERFLOW!</span>` 
          : `${currentRes}%`;
        
        riverVal.innerHTML = currentRiver >= 7.5 
          ? `<span style="color:#ef4444; font-weight:bold;">${currentRiver}m ⚠️ FLOOD STAGE!</span>` 
          : `${currentRiver}m`;
          
        flowVal.textContent = `${currentFlow} cumecs`;

        // State evaluations
        if (currentRes >= 100 && currentRiver >= 7.5) {
          badge.textContent = '🚨 Extreme Hazard';
          badge.style.background = 'rgba(239, 68, 68, 0.2)';
          badge.style.border = '1px solid #ef4444';
          badge.style.color = '#f87171';
          feedback.innerHTML = `❌ Upstream reservoir is overflowing AND downstream river is flooded! Increase regional drainage constraints immediately.`;
        } else if (currentRes >= 100) {
          badge.textContent = '⚠️ Dam Overflow';
          badge.style.background = 'rgba(239, 68, 68, 0.15)';
          badge.style.border = '1px solid #ef4444';
          badge.style.color = '#f87171';
          feedback.innerHTML = `❌ Upstream dam pressure exceeds 100% capacity! Slide the gate open (> ${val}%) to release emergency water.`;
        } else if (currentRiver >= 7.5) {
          badge.textContent = '⚠️ River Flood';
          badge.style.background = 'rgba(239, 68, 68, 0.15)';
          badge.style.border = '1px solid #ef4444';
          badge.style.color = '#f87171';
          feedback.innerHTML = `❌ Downstream channels cannot sustain flow rates. Close the gate (< ${val}%) to lower the river height.`;
        } else {
          badge.textContent = '✅ Equilibrium Secured';
          badge.style.background = 'rgba(16, 185, 129, 0.2)';
          badge.style.border = '1px solid #10b981';
          badge.style.color = '#34d399';
          feedback.innerHTML = `🎉 Hydrological safety secured! Upstream reservoir is stable and downstream river is safely below critical flood thresholds.`;
        }

      };

      slider.oninput = updateSimulation;
      slider.onchange = () => {
        const val = parseInt(slider.value, 10);
        runCascadeSimulation(state.value || 'Default', baseRiver, baseFlow, val);
      };
      updateSimulation(); // initial call
    };

    // 1. Command Center Tab Switcher
    const tabButtons = document.querySelectorAll('.cmd-tab');
    const tabPanels = document.querySelectorAll('.cmd-tab-panel');
    tabButtons.forEach(btn => {
      btn.addEventListener('click', () => {
        const target = btn.getAttribute('data-tab');
        tabButtons.forEach(b => b.classList.remove('active'));
        tabPanels.forEach(p => p.classList.remove('active'));
        btn.classList.add('active');
        const panel = document.getElementById(`tab-panel-${target}`);
        if (panel) panel.classList.add('active');
      });
    });

    // 2. Bidirectional Slider <-> Number Input Synchronization
    const paramSliders = document.querySelectorAll('.param-slider');
    const unitMap = {
      Annual_Rainfall: 'mm',
      Seasonal_Rainfall: 'mm',
      Cloud_Cover: '%',
      Temperature: '°C',
      Humidity: '%',
      River_Water_Level: 'm',
      Drainage_Capacity: '%',
      Water_Flow: 'cumecs',
      Reservoir_Level: '%',
      Soil_Moisture: '%'
    };

    syncAllSliders = () => {
      paramSliders.forEach(sl => {
        const targetId = sl.getAttribute('data-target');
        const numInput = document.getElementById(targetId);
        const readout = document.querySelector(`.slider-readout[data-for="${targetId}"]`);
        if (!numInput) return;
        const val = parseFloat(numInput.value);
        if (!isNaN(val)) {
          const min = parseFloat(sl.min);
          const max = parseFloat(sl.max);
          sl.value = Math.min(max, Math.max(min, val));
          if (readout) readout.textContent = `${val} ${unitMap[targetId] || ''}`.trim();
        } else if (readout) {
          readout.textContent = '--';
        }
      });
    };

    paramSliders.forEach(sl => {
      const targetId = sl.getAttribute('data-target');
      const numInput = document.getElementById(targetId);
      const readout = document.querySelector(`.slider-readout[data-for="${targetId}"]`);
      if (!numInput) return;

      sl.addEventListener('input', () => {
        numInput.value = sl.value;
        if (readout) readout.textContent = `${sl.value} ${unitMap[targetId] || ''}`.trim();
      });
      numInput.addEventListener('input', syncAllSliders);
    });
    syncAllSliders();

    // 3. Radial SVG Gauge & Risk Tier Badge
    updateRiskGauge = (prob, prediction) => {
      const arc = document.getElementById('risk-gauge-arc');
      const tierBadge = document.getElementById('risk-tier-badge');
      const clamped = Math.min(100, Math.max(0, parseFloat(prob) || 0));
      const totalLen = 251.2;
      const offset = totalLen - (clamped / 100) * totalLen;

      let strokeColor = '#10b981';
      let tierText = 'LOW';
      let tierClass = 'tier-low';
      if (clamped >= 80 || prediction === 1 && clamped >= 65) {
        strokeColor = '#ef4444';
        tierText = 'CRITICAL';
        tierClass = 'tier-critical';
      } else if (clamped >= 50 || prediction === 1) {
        strokeColor = '#f97316';
        tierText = 'WARNING';
        tierClass = 'tier-warning';
      } else if (clamped >= 25) {
        strokeColor = '#f59e0b';
        tierText = 'WATCH';
        tierClass = 'tier-watch';
      }

      if (arc) {
        arc.style.strokeDashoffset = offset.toFixed(1);
        arc.style.stroke = strokeColor;
      }
      if (tierBadge) {
        tierBadge.className = `risk-tier-badge ${tierClass}`;
        tierBadge.textContent = tierText;
      }
    };

    // 4. Infrastructure & Lifeline Impact Estimator
    renderLifelineImpacts = (payload, prediction, prob) => {
      const box = document.getElementById('lifeline-impact-box');
      const grid = document.getElementById('lifeline-impact-grid');
      if (!box || !grid) return;
      box.style.display = 'block';

      const river = parseFloat(payload.River_Water_Level) || 0;
      const drain = parseFloat(payload.Drainage_Capacity) || 50;
      const severe = prediction === 1 || prob >= 65 || river >= 7.5;
      const moderate = !severe && (prob >= 30 || river >= 5.5 || drain < 45);

      const roads = severe
        ? { color: '#f87171', status: 'Submerged Corridors', detail: 'Underpasses & riverside roads impassable' }
        : moderate
        ? { color: '#fbbf24', status: 'Waterlogging Watch', detail: 'Low-lying arterials slowed 30-50%' }
        : { color: '#34d399', status: 'All Clear', detail: 'Primary transit routes open' };

      const power = severe
        ? { color: '#f87171', status: 'Substation Shutoff Risk', detail: 'Pre-emptive feeder isolation advised' }
        : moderate
        ? { color: '#fbbf24', status: 'Transformer Watch', detail: 'Inspect ground-level distribution boxes' }
        : { color: '#34d399', status: 'Grid Nominal', detail: 'No flood-induced load shedding' };

      const medical = severe
        ? { color: '#f87171', status: 'Ambulance Reroute', detail: 'Stage mobile trauma units on high ground' }
        : moderate
        ? { color: '#fbbf24', status: 'Standby Alert', detail: 'Verify backup diesel generators' }
        : { color: '#34d399', status: 'Full Access', detail: 'Emergency clinics reachable' };

      grid.innerHTML = [
        { icon: '🛣️ Roads', ...roads },
        { icon: '⚡ Power', ...power },
        { icon: '🏥 Health', ...medical }
      ].map(item => `
        <div class="lifeline-item">
          <strong style="color: ${item.color};">${item.icon}: ${item.status}</strong>
          <span style="color: var(--text-secondary);">${item.detail}</span>
        </div>
      `).join('');
    };

    // 5. Map HUD Pill & Elevation Street-Level Margin Check
    fetchElevationProfile = async (lat, lon, riverStageM = 5.2) => {
      lastCoords = { lat, lon };
      const hudCoords = document.getElementById('hud-coords');
      const hudElev = document.getElementById('hud-elevation');
      const hudRegion = document.getElementById('hud-region');
      const elevCard = document.getElementById('elevation-check-card');
      const elevBadge = document.getElementById('elevation-source-badge');
      const elevVerdict = document.getElementById('elevation-verdict-text');

      if (hudCoords) hudCoords.textContent = FloodLocation.coordinates(lat, lon, 2);
      if (hudRegion) hudRegion.textContent = state.value || FloodLocation.coordinates(lat, lon);

      try {
        const res = await fetch(`/api/elevation?lat=${lat}&lon=${lon}`);
        const data = await res.json();
        if (lastCoords.lat !== lat || lastCoords.lon !== lon) return;
        if (data && data.success) {
          currentElevationM = data.elevation_m;
          if (hudElev) hudElev.textContent = `${currentElevationM} m`;
          if (elevCard && elevVerdict) {
            elevCard.style.display = 'block';
            if (elevBadge) elevBadge.textContent = data.source || 'DEM';
            const crestMargin = (currentElevationM < 25)
              ? Math.max(-2.5, (currentElevationM - riverStageM * 1.4)).toFixed(1)
              : (currentElevationM - riverStageM).toFixed(1);
            const isLowPlain = currentElevationM < 20 && riverStageM >= 6.5;
            elevVerdict.innerHTML = isLowPlain
              ? `Ground is <strong>${currentElevationM}m ASL</strong> (Low coastal/floodplain). With river stage at <strong>${riverStageM}m</strong>, ground-floor pooling risk is <strong style="color:#f87171;">HIGH</strong>.`
              : `Pin elevation is <strong>${currentElevationM}m ASL</strong> — safe vertical clearance (~<strong>+${Math.abs(crestMargin)}m</strong>) above local channel stage (${riverStageM}m).`;
          }
        }
      } catch (e) {
        console.warn('Elevation check skipped:', e);
      }
    };

    // 6. Sponge-City & Drainage Intervention Planner
    initInterventionPlanner = (basePayload, baseProbability) => {
      const box = document.getElementById('intervention-planner-box');
      const badge = document.getElementById('intervention-delta-badge');
      const summary = document.getElementById('intervention-result-bar');
      const checks = document.querySelectorAll('.intervention-chk');
      if (!box || !summary) return;

      box.style.display = 'block';
      const evalInterventions = async () => {
        let dDrain = 0, dSoil = 0, dRiver = 0, dRes = 0;
        checks.forEach(c => {
          if (c.checked) {
            dDrain += parseFloat(c.dataset.drain || 0);
            dSoil += parseFloat(c.dataset.soil || 0);
            dRiver += parseFloat(c.dataset.river || 0);
            dRes += parseFloat(c.dataset.res || 0);
          }
        });

        if (dDrain === 0 && dSoil === 0 && dRiver === 0 && dRes === 0) {
          if (badge) badge.textContent = 'Select Measures';
          summary.innerHTML = `Baseline Risk: <strong>${baseProbability}%</strong>. Toggle one or more interventions above to calculate ML risk reduction.`;
          return;
        }

        const modPayload = {
          ...basePayload,
          Drainage_Capacity: Math.min(100, Math.max(0, basePayload.Drainage_Capacity + dDrain)),
          Soil_Moisture: Math.min(100, Math.max(0, basePayload.Soil_Moisture + dSoil)),
          River_Water_Level: Math.max(0.5, parseFloat((basePayload.River_Water_Level + dRiver).toFixed(2))),
          Reservoir_Level: Math.min(100, Math.max(5, basePayload.Reservoir_Level + dRes))
        };

        summary.textContent = 'Simulating combined structural mitigation...';
        try {
          const res = await fetch('/api/predict', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ...modPayload, log_run: false })
          });
          const data = await res.json();
          if (data && data.success) {
            const delta = (baseProbability - data.probability).toFixed(1);
            if (badge) badge.textContent = delta >= 0 ? `-${delta}% Risk` : `+${Math.abs(delta)}%`;
            summary.innerHTML = `Projected Probability: <strong>${baseProbability}% → ${data.probability}%</strong> (${data.prediction === 0 ? '<span style="color:#34d399;font-weight:700;">STABLE</span>' : '<span style="color:#fbbf24;font-weight:700;">ELEVATED</span>'}).`;
          }
        } catch (e) {
          summary.textContent = 'Unable to evaluate intervention scenario right now.';
        }
      };

      checks.forEach(c => {
        c.onchange = evalInterventions;
      });
      evalInterventions();
    };

    // 7. Dam Cascade & Downstream Arrival Lag Simulator
    runCascadeSimulation = async (stateName, riverLevel, waterFlow, releasePct = 40) => {
      const box = document.getElementById('cascade-simulator-box');
      const meta = document.getElementById('cascade-basin-meta');
      const list = document.getElementById('cascade-stations-list');
      if (!box || !list) return;

      try {
        const res = await fetch('/api/cascade-simulate', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            state: stateName || 'Default',
            river_level: riverLevel,
            water_flow: waterFlow,
            release_pct: releasePct
          })
        });
        const data = await res.json();
        if (data && data.success) {
          box.style.display = 'block';
          lastCascadeStations = data.stations || [];
          if (meta) meta.innerHTML = `Basin: <strong style="color:#e2e8f0;">${escapeHtml(data.basin)}</strong> · Flood Wave Speed: <strong style="color:#38bdf8;">${escapeHtml(data.wave_speed_kmh)} km/h</strong>`;
          list.innerHTML = lastCascadeStations.map(st => {
            const col = st.severity === 'Critical' ? '#f87171' : st.severity === 'Watch' ? '#fbbf24' : '#34d399';
            return `
              <div class="cascade-row">
                <div>
                  <strong style="color:#f8fafc;">${escapeHtml(st.name)}</strong>
                  <div style="font-size:0.68rem; color:var(--text-secondary);">${escapeHtml(st.dist_km)} km downstream · ETA <strong style="color:#38bdf8;">+${escapeHtml(st.arrival_hours)}h</strong></div>
                </div>
                <span style="font-weight:700; color:${col};">${escapeHtml(st.projected_stage_m)}m (${escapeHtml(st.severity)})</span>
              </div>
            `;
          }).join('');
        }
      } catch (e) {
        console.warn('Cascade simulation failed:', e);
      }
    };

    const btnPlotCascade = document.getElementById('btn-plot-cascade');
    if (btnPlotCascade) {
      btnPlotCascade.addEventListener('click', () => {
        if (!mapInstance || !lastCascadeStations.length) return;
        cascadeLayers.forEach(l => mapInstance.removeLayer(l));
        cascadeLayers = [];

        const pts = lastCascadeStations.map(s => [s.lat, s.lon]);
        const poly = L.polyline(pts, { color: '#38bdf8', weight: 3.5, dashArray: '6, 6' }).addTo(mapInstance);
        cascadeLayers.push(poly);

        lastCascadeStations.forEach(st => {
          const col = st.severity === 'Critical' ? '#ef4444' : st.severity === 'Watch' ? '#f59e0b' : '#10b981';
          const m = L.circleMarker([st.lat, st.lon], {
            radius: 7,
            color: '#fff',
            weight: 1.5,
            fillColor: col,
            fillOpacity: 0.9
          }).addTo(mapInstance);
          m.bindPopup(`<b>${st.name}</b><br>ETA: +${st.arrival_hours} hrs<br>Projected Stage: ${st.projected_stage_m}m (${st.severity})`);
          cascadeLayers.push(m);
        });
        mapInstance.fitBounds(L.latLngBounds(pts), { padding: [45, 45] });
      });
    }

    // 8. Printable Situation Report (SITREP)
    const btnSitrep = document.getElementById('btn-print-sitrep');
    if (btnSitrep) {
      btnSitrep.addEventListener('click', () => {
        const metaEl = document.getElementById('print-sitrep-meta');
        if (metaEl) {
          metaEl.textContent = `Region: ${state.value || 'India'} | Generated: ${new Date().toLocaleString()} | Coordinates: ${lastCoords.lat.toFixed(3)}, ${lastCoords.lon.toFixed(3)}`;
        }
        window.print();
      });
    }

    // Initialize map immediately on page load centered broad-range over India
    initMap(20.5937, 78.9629, false);
  }
});

// CSS shake and pulsing-zone keyframes dynamically added
const styleSheet = document.createElement('style');
styleSheet.type = 'text/css';
styleSheet.innerText = `
  @keyframes shake {
    0%, 100% { transform: translateX(0); }
    10%, 30%, 50%, 70%, 90% { transform: translateX(-5px); }
    20%, 40%, 60%, 80% { transform: translateX(5px); }
  }
  @keyframes pulse-circle {
    0% {
      fill-opacity: 0.1;
      stroke-width: 1;
    }
    50% {
      fill-opacity: 0.35;
      stroke-width: 3;
    }
    100% {
      fill-opacity: 0.1;
      stroke-width: 1;
    }
  }
  .pulsing-zone {
    animation: pulse-circle 2s infinite ease-in-out;
  }
  @keyframes evac-flow {
    to {
      stroke-dashoffset: -20;
    }
  }
  .evac-flow-line {
    stroke-dasharray: 8, 8;
    animation: evac-flow 1.2s linear infinite;
  }
`;
document.head.appendChild(styleSheet);
