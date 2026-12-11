/* Shared formatting for geocoder responses, map labels and coordinate fallbacks. */
var FloodLocation = {
  coordinates(lat, lon, digits = 4) {
    return `${Math.abs(lat).toFixed(digits)}°${lat < 0 ? 'S' : 'N'}, ${Math.abs(lon).toFixed(digits)}°${lon < 0 ? 'W' : 'E'}`;
  },
  label(data, lat, lon, normalizeIndianState) {
    if (!data || data.error) return this.coordinates(lat, lon);
    const region = data.principalSubdivision || data.locality || data.city;
    const country = data.countryName;
    if (data.countryCode === 'IN' && region) {
      return normalizeIndianState(region) || [region, country].filter(Boolean).join(', ');
    }
    return [...new Set([region, country].filter(Boolean))].join(', ') || this.coordinates(lat, lon);
  },
  select(selectElement, label) {
    selectElement.querySelectorAll('option[data-detected-location]').forEach(option => option.remove());
    if (!Array.from(selectElement.options).some(option => option.value === label)) {
      const option = document.createElement('option');
      option.value = label;
      option.textContent = label;
      option.dataset.detectedLocation = 'true';
      selectElement.appendChild(option);
    }
    selectElement.value = label;
  }
};
