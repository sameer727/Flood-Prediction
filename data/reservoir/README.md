# Reservoir levels

Drop a `reservoir_levels.csv` here to give the app dam context. Reserves are the
strongest short-term flood driver on regulated rivers and are invisible to the
model without this file.

Columns: `date,reservoir,latitude,longitude,level_pct,storage_bcm`

`level_pct` is percent of full reservoir level. Only the latest row per reservoir
is used. Bands: below 60% normal, 60-85% watch, 85%+ warn (documented heuristic).

`GET /api/reservoir-status?lat=&lon=` returns the nearest reservoir within 200 km.
Until the file exists the endpoint says so instead of guessing.
