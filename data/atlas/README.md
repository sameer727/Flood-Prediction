# Atlas artifacts are built locally, not redistributed

The files in this directory are **derived from GADM 4.1**, whose licence says:

> The data are freely available for academic use and other non-commercial use. Redistribution,
> or commercial use, is not allowed without prior permission.
> — <https://gadm.org/license.html>

So they are gitignored. Nothing GADM-derived ships in this repository; you rebuild it on your own
machine:

```bash
python fetch_admin_boundaries.py     # downloads the India GADM 4.1 layers (~70 MB)
python build_district_atlas.py       # -> data/atlas/india_admin_hierarchy.json.gz
python build_admin_registry.py       # -> data/atlas/admin_registry.json.gz + lgd_mapping_report.json
```

Optional, if you have an LGD export of your own:

```bash
python import_lgd.py --file <lgd_export.csv>   # then rebuild the registry
```

Any derivative you produce is subject to the GADM terms above. Ask GADM for written permission
before publishing a packaged build or hosting an instance that serves these files.

Without the artifacts the application still runs: `atlas_service.load()` returns
`available: false` with the exact command to build them, the atlas page shows an explicit empty
state, and the atlas/registry tests skip rather than fail.
