# Reservoir levels

Drop a `reservoir_levels.csv` here to give the app dam context. Reserves are the
strongest short-term flood driver on regulated rivers and are invisible to the
model without this file.

Columns: `date,reservoir,latitude,longitude,level_pct,storage_bcm`

`level_pct` is percent of full reservoir level. Only the latest row per reservoir
is used. Bands: below 60% normal, 60-85% watch, 85%+ warn (documented heuristic).

`GET /api/reservoir-status?lat=&lon=` returns the nearest reservoir within 200 km.
Until the file exists the endpoint says so instead of guessing.

## Registry vs telemetry (Task #2)

`reservoir_registry.csv` holds *static* facts about 13 major dams (state, basin,
coordinates, published live capacity). It is not telemetry and contains no water levels.

Telemetry - daily level, storage, inflow and outflow - has no free verifiable public feed
for India (see `DATA_SOURCES.md` for the probe log). `reservoir_telemetry.py` therefore
ingests only this manual drop-zone plus fixture-verified adapters, keeps missing values as
NaN, and raises `SchemaDriftError` if a source changes shape instead of writing an empty
file. Run `python reservoir_telemetry.py --probe` to see current source status.

Catchment linkage and derived features:

    python reservoir_basin_link.py        # HydroBASINS dam -> gauge links (committed)
    python reservoir_features.py          # causal upstream-reservoir features
