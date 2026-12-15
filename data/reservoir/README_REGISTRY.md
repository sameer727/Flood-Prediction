"""Static registry of major Indian reservoirs (public facts, not telemetry).

This is deliberately separate from telemetry. Coordinates, state and published live
capacity are stable public facts; daily levels and releases are not, and no free verifiable
feed for them exists today (see DATA_SOURCES.md). Keeping the two apart means the linkage
and features can be built and tested without inventing a single water level.

``capacity_provenance`` marks the capacity as an approximate published value to be verified
against CWC before it is used for anything safety critical.

Columns: reservoir_name,state,river_basin,lat,lon,live_capacity_bcm,frl_m,capacity_provenance
"""
