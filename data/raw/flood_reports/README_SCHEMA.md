# Real flood report drop zones

Drop source files here, then run:

```bash
python ingest_flood_reports.py --min-year 2019
```

Output: `data/processed/flood_events_canonical.csv` plus
`data/processed/flood_events_ingestion_report.json`. Rejected rows are listed in the
report; add `--quarantine-invalid` to also write them to
`data/processed/quarantined_events.csv` with the exact reason per row.

Nothing is ever imputed. A row with an unmappable state, an impossible date range or a
negative fatality count is rejected and reported, never repaired silently.

---

## `emdat/` - EM-DAT Public Table

Put the exported file (`.xlsx` or `.csv`) here. Supported columns:

`DisNo.`, `ISO`, `Disaster Type`, `Disaster Subtype`, `Location`, `River Basin`,
`Admin Units`, `GADM Admin Units`, `Start Year`, `Start Month`, `Start Day`,
`End Year`, `End Month`, `End Day`, `Total Deaths`, `Total Affected`, `External IDs`

Rules applied:

- keeps only `ISO == IND` and `Disaster Type == Flood`
- state extraction tries `GADM Admin Units` / `Admin Units` JSON first, then splits the
  free-text `Location` on `,` `;` `(` `)` ` and `
- a multi-state event becomes one row per state
- `Start Day` missing and only a month known -> `date_precision = month_only` with the
  month's first/last day as bounds (never a fake daily label)
- `Total Deaths >= 50` or `Total Affected >= 100000` -> `severity = severe_flood`

## `indofloods/` - INDOFLOODS station events

Put the events table here with `event` in the filename (e.g. `indofloods_events.csv`),
and optionally a station metadata table with `station` in the filename (e.g.
`indofloods_stations.csv`) to supply `state` / `basin` per gauge.

Headers are matched case-insensitively, so `EventID`/`event_id`, `GaugeID`/`station_id`,
`Start Date`/`start_date`, `Peak Flood Level (m)` and `Peak Discharge` all work.
Missing basins (e.g. no Ganga/Brahmaputra coverage) are logged as coverage stats, not
errors.

## `sdma_ndma/` - compiled SDMA / NDMA situation reports

One CSV per bulletin set, on the template in `sdma_ndma_template.csv`:

| column | required | rule |
|---|---|---|
| `report_id` | yes | unique per bulletin, becomes the `native_id` |
| `state` | yes | canonical state name or a documented alias |
| `districts` | no | pipe-separated, e.g. `Dhemaji\|Lakhimpur` |
| `river_basin` | no | river or basin name |
| `station_id` | no | gauge id when the bulletin is station-specific |
| `start_date` | yes | `YYYY-MM-DD`, on or after 2015-01-01 |
| `end_date` | yes | `YYYY-MM-DD`, not before `start_date` |
| `severity` | no | `watch` / `flood` / `severe_flood` / `unknown` |
| `peak_level_m` | no | metres, `>= 0` |
| `peak_discharge_cumecs` | no | cumecs, `>= 0` |
| `fatalities` | no | integer, `>= 0` |
| `affected` | no | integer, `>= 0` |
| `source_ref` | yes | bulletin URL or official code |
| `date_precision` | no | `exact` (default) / `month_only` / `year_only` |
| `notes` | no | free text, truncated to 400 characters |

Unknown states are reported in `unmatched_state_rows` rather than dropped silently.
States that exist but are not modelled (Puducherry, Chandigarh, Ladakh, ...) are called
out separately in the rejection reason, because the fix is to add a state profile.

## Deduplication

Records are merged when they share a state and either both have no `station_id` or the
same one, and their date ranges overlap within +/-2 days. Two different `station_id`s
are never merged.

Precedence for the winning fields: `indofloods` > `sdma_ndma` > `curated` > `emdat`.
`exact` date precision beats `month_only`; two `exact` records union their dates. The
provenance of every merge is kept in `merged_sources`, e.g.
`sdma_ndma:AS-2023-06-18:assam|emdat:2023-0412-IND:assam`.
