# PROJECT.md

## Goal

Provide async, typed Python clients and local workflows for fetching U.S. weather and snowpack data from two public sources:

- **NWS (`weatherstation_nws/`)** — zone reports, point/grid/hourly forecasts, active and historical alerts, observation stations, and text products from `api.weather.gov`.
- **NRCS SNOTEL / AWDB (`snotel/`)** — station discovery, observation time series (with QC/QA flags), SQLite persistence, and outlier cleanup.

Both packages live in a single repository for now. `weatherstation_nws` is structured so it can be extracted and open-sourced later if its remaining API gaps are closed.

## Architectural Direction

- **Async-first transport (`httpx.AsyncClient`)** — non-blocking I/O with injectable `httpx.AsyncClient` instances for connection reuse and `MockTransport` testing.
- **Typed Pydantic v2 models** — frozen models with `extra="allow"` so callers get typed, ergonomic access while remaining resilient to upstream schema additions (a lean, hand-written alternative to raw-dict clients like `pynws` or verbose OpenAPI-generated SDKs).
- **Ergonomic navigation helpers** — lightweight methods on domain models (e.g., `PointReference.fetch_forecast(client)`, `Zone.fetch_forecast(client)`, `Station.fetch_latest_observation(client)`) rather than forcing callers to thread URLs manually.
- **Built-in caching** — GET response caching directly inside `NWSClient` to reduce redundant calls to `api.weather.gov`.
- **Explicit ownership boundaries** — wire formatting/parsing stays in the API clients (`NWSClient`, `AWDBClient`), SQLite schema/write serialization stays in `SnotelSQLiteStore`, and batch/window concurrency stays in shared sync helpers (`snotel/sync.py`).

## Known Gaps in `weatherstation_nws`

These are the main gaps to close before treating `weatherstation_nws` as a complete standalone library:

1. **Untyped station observations & missing observation history**
   - `get_latest_station_observation` and `Station.fetch_latest_observation` return raw `dict[str, Any]` instead of a typed Pydantic model.
   - No support for `/stations/{station_id}/observations` (time-range observation history).
2. **Missing raw gridpoint data endpoint**
   - `PointReference.forecast_grid_data` URL is parsed, but there is no `get_gridpoint_data` / `PointReference.fetch_gridpoint_data` method or typed model for `/gridpoints/{office}/{x},{y}` numerical series (snowfall amount, wind gust, sky cover, etc.).
3. **Cache does not follow HTTP cache headers**
   - `NWSClient` uses a fixed per-instance in-memory `TTLCache` (`cache_ttl_seconds=300.0`) and ignores `ETag` / `If-None-Match` and `Cache-Control` / `Expires` headers from `api.weather.gov`.
4. **No retry or rate-limit handling**
   - Transient HTTP 5xx, HTTP 429, or network errors raise `NWSAPIError` immediately; there is no bounded retry/backoff policy.
5. **Partial pagination and endpoint coverage**
   - Only `iter_alerts` follows pagination links; `get_stations` accepts `cursor` without an iterator, and `get_products` / `get_zones` do not paginate.
   - `Zone.fetch_stations` only fetches `observation_stations[0]`.
   - No endpoints/models yet for NWS offices (`/offices/{id}`) or aviation/radar metadata.
6. **Narrow error-path test coverage**
   - Unit tests cover happy-path point, forecast, alert pagination, caching, and products, but do not yet test `NWSAPIError` handling (4xx/5xx/non-JSON/transport errors), `get_zone_forecast`, `get_stations`, `get_latest_station_observation`, or `get_product`.

## Known Minor Gaps in `snotel`

- `update_hourly_history` computes its starting watermark from `selected_elements[0]` only.
- `replace_hourly_history` skips any calendar year that already contains at least one `HOURLY` row for the station (partial years are not backfilled by `replace`).
- `SnotelSQLiteStore._write_lock` serializes writes per store instance, not across separate `SnotelSQLiteStore` instances or processes.
