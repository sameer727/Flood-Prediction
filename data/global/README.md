# Global flood data

`gfd_events.csv` is the publisher's Global Flood Database event-statistics
table, downloaded on 2026-12-11 from:
https://storage.googleapis.com/event_stats/gfd_event_stats_20215_13_error_fixed_2.csv

Publisher: https://global-flood-database.cloudtostreet.ai/
Documentation: https://storage.googleapis.com/gfd_metadata/README_GFD.pdf
Catalog and licensing: https://developers.google.com/earth-engine/datasets/catalog/GLOBAL_FLOOD_DB_MODIS_EVENTS_V1
Study: Tellman et al. (2021), https://doi.org/10.1038/s41586-021-03695-w

This dataset describes 913 mapped flood events during 2000–2018. It is a
global event inventory, not a complete time series of flood/non-flood observations.
Keep its original columns and source attribution. Consult the publisher's
documentation before redistributing or interpreting its exposure estimates.

## Training compatibility

This file is deliberately excluded from the existing ten-feature classifier.
It contains flood events, locations, dates, and impacts, but does not supply
the model's ten meteorological/hydrological measurements or non-flood controls.
Deaths, displacement, flood extent, and event-end information must not become
predictors of an advance warning: they are known only after an event.

To build a globally evaluated forecast model, define a forecast horizon and
geographic unit; assemble weather and river observations available before that
horizon; match observed flood extents and documented non-flood periods; then
hold out entire regions/events and later time periods. Event centroids alone
are not reliable flood footprints. Do not label every unlisted day as a confirmed
non-flood day or fabricate unavailable reservoir/drainage measurements.

The legacy million-row CSV lacks dates, coordinates, source attribution, and
documented units. Neither it nor the accompanying 15,000-row Excel file can
be joined to this inventory reliably. More rows alone do not demonstrate global
generalization.
