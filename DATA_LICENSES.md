# Data licences

Every external dataset this project touches, what its licence actually says, and what we
therefore do with it. "Bundled" means the file ships in this repository; "build locally" means we
ship the downloader/builder and the user produces the artifact on their own machine.

Status column: **verified** = the licence page was read and quoted; **unverified** = the
terms must be checked before any redistribution decision.

| Dataset | Owner | Licence (as published) | Redistribution | Bundled? |
|---|---|---|---|---|
| GADM 4.1 administrative boundaries | GADM (UC Davis) | "The data are freely available for academic use and other non-commercial use. **Redistribution, or commercial use, is not allowed without prior permission.**" ([gadm.org/license.html](https://gadm.org/license.html), read 2026-12-15) | Forbidden without permission | **No** — `fetch_admin_boundaries.py` downloads it; derivatives are gitignored |
| Local Government Directory (LGD) codes | Ministry of Panchayati Raj, GoI | Government of India publication; bulk download requires an interactive session. No explicit open licence was found in the portal's published pages. | Unverified — do not redistribute | **No** — `import_lgd.py` consumes a user-supplied export |
| Open-Meteo (rainfall / forecast archive) | Open-Meteo | Free tier for non-commercial use; data under CC BY 4.0; attribution required | Derived values only, with attribution | No raw data; cached features only |
| GloFAS river discharge | Copernicus EMS (JRC) | Copernicus licence: free, attribution required | With attribution | No raw data; derived features |
| HydroBASINS / HydroRIVERS | HydroSHEDS (WWF) | Free for scientific/non-commercial use with attribution; redistribution of the vector layers is restricted | Vector layers not redistributed | No — `fetch_hydrobasins.py` builds them locally |
| Gauge association report (`data/atlas/gauge_association_report.json`) | Generated here from HydroBASINS topology | No geometry, but it names GADM districts, so it is treated as a GADM derivative | Local use only | No — gitignored, rebuilt by `build_gauge_association_report.py` |
| India-WRIS gauge observations | Central Water Commission / NWIC | Government publication; no explicit open licence located | Unverified — not redistributed | No raw dumps; derived daily series are gitignored |
| Global Flood Database (2018 reference) | Cloud to Street / GFDL | CC BY 4.0 per the GFD data descriptor | With attribution | No — evaluation labels only |
| Canonical flood events 2019–2024 (15) | Assembled here from public reporting | Facts (date, state, event) with source URLs recorded per row | Yes, with the recorded source URLs | Yes (`data/processed/flood_events_canonical.csv`) |
| Reservoir registry (13 dams) | Assembled here from public dam records | Facts (name, coordinates, capacity) with provenance per row | Yes, with provenance | Yes (`data/reservoir/reservoir_registry.csv`) |
| PIN code / India Post village directory | Department of Posts | Not used: no accessible bulk licence | — | No |

## What this means for the repository

* **Nothing derived from GADM is committed.** `data/atlas/*.json.gz` and the atlas/registry
  reports are gitignored. `fetch_admin_boundaries.py` + `build_district_atlas.py` +
  `build_admin_registry.py` reproduce them locally in about three minutes.
* **LGD codes are not committed.** They appear only when a user runs `import_lgd.py` against an
  export they obtained themselves.
* **HydroBASINS vectors are not committed** (`.zip/.shp/.dbf/.shx/.prj` are gitignored); only the
  derived per-gauge mapping (`data/hydrobasins/reservoir_gauge_links.json`) is.
* **No source of gauge telemetry is mirrored.** Daily observation series stay out of git via
  `data/dated/flood_dated.csv` and `parts*/` ignore rules.

## Attribution shown in the product

The atlas page and README state that administrative boundaries are from GADM and that the
application is not an official government flood warning service.

## Open questions for a redistribution decision

1. Ask GADM for written permission before publishing any packaged build that contains atlas
   artifacts (an installable wheel or a hosted instance serving the GADM-derived JSON counts as
   redistribution).
2. LGD: request the bulk download permission and record the response.
3. HydroSHEDS: the derived per-gauge basin mapping is arguably a derivative; confirm with WWF
   before mirroring it publicly.
