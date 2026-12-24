# AGENTS.md

Async Python clients and scripts for fetching U.S. National Weather Service (`api.weather.gov`) reports/forecasts and USDA NRCS SNOTEL/AWDB station data.

## Repository Layout

- `weatherstation_nws/` — Async typed NWS API client (`httpx` + `pydantic` v2 + in-memory `TTLCache`).
- `snotel/` — Async NRCS AWDB / Report Generator client (`client.py`) and SQLite timeseries sync/outlier helpers (`sync.py`).
- `examples/` — Runnable scripts against live APIs and local SQLite:
  - `fetch_zone_forecast.py`, `fetch_point_forecast.py`, `fetch_fire_zone_forecast.py`
  - `write_weather_snapshot.py` — Consolidated NWS snapshot JSON (alerts + point forecast enriched with `WAZ522` snow/wind context).
  - `populate_snotel_history.py`, `query_snotel_sql.py` — SNOTEL hourly backfill/update and ad-hoc SQL queries.
- `tests/` — Mocked unit tests (`httpx.MockTransport` + temp SQLite DBs; no network required).
- `VERIFICATION.md` — End-to-end live-API verification checklist and snapshot schema checks.

Local runtime artifacts (`*.sqlite*`, `weather_snapshot.json`, `*.egg-info/`, `.pytest_cache/`) are gitignored; do not commit them (`blewett_snotel.sqlite` is ~420 MB).

## Common Commands

Requires Python `>=3.10`. Use `uv` (or an active venv with `pip install -e ".[dev]"`):

```bash
# Run unit tests (builds both packages from pyproject.toml)
uv run --isolated --with . --with pytest pytest -v

# Offline re-run once dependencies are cached
uv run --offline --isolated --with . --with pytest pytest -v

# Run live NWS examples
uv run --isolated --with . python examples/fetch_zone_forecast.py
uv run --isolated --with . python examples/fetch_point_forecast.py
uv run --isolated --with . python examples/fetch_fire_zone_forecast.py
uv run --isolated --with . python examples/write_weather_snapshot.py --out weather_snapshot.json

# Populate/update local SNOTEL hourly SQLite DB and query it
uv run --isolated --with . python examples/populate_snotel_history.py --mode update --triplet 352:WA:SNTL --db blewett_snotel.sqlite
uv run --isolated --with . python examples/query_snotel_sql.py --db blewett_snotel.sqlite --sql "SELECT end_date, wteq, snwd, tobs FROM snotel_observations ORDER BY end_date DESC LIMIT 10"
```

## Non-Obvious Behavior & External API Quirks

### Packaging & Git
- Both `weatherstation_nws` and `snotel` are top-level packages declared in `pyproject.toml` under `[tool.setuptools.packages.find]`.
- This repository uses Git's `sha256` object format (64-char commit hashes).

### NWS (`weatherstation_nws/`)
- `api.weather.gov` requires a contact `User-Agent` header (e.g. `(myapp, you@example.com)`); missing/empty values fail with HTTP 403.
- Fire zones (e.g. `WAZ696`) support metadata and active alerts, but `/zones/fire/{id}/forecast` often returns HTTP 404.
- `/products` filters by `location` (WFO/CWA code), not `office` (`office` returns HTTP 400).
- `NWSClient` caches GET JSON responses per-instance in an in-memory `TTLCache` (it does not negotiate `ETag`/`Cache-Control`).

### SNOTEL / AWDB (`snotel/`)
- `AWDBClient` uses **two different NRCS endpoints**: AWDB REST JSON (`/awdbRestApi/services/v1/stations`) for station discovery/metadata, and the legacy Report Generator CSV endpoint (`/reportGenerator/view_csv/customSingleStationReport/...`) for observation time series.
- Report Generator column specifiers are case-sensitive (`{CODE}::value`, `{CODE}::qcFlag`, `{CODE}::qaFlag`); invalid specifiers silently return an empty CSV with HTTP 200. Hourly exports occasionally emit date-only `YYYY-MM-DD` timestamps, which `_parse_report_csv` normalizes to `YYYY-MM-DD 00:00`.
- `SnotelSQLiteStore` stores 8 common elements (`WTEQ`, `SNWD`, `TMAX`, `TMIN`, `TAVG`, `TOBS`, `PRCP`, `PREC`) as typed columns and all other element codes in `extras_json`, merging chunks by `(station_triplet, duration, start_date, end_date)`. `_write_lock` serializes writes within a single `SnotelSQLiteStore` instance (not across processes).
- `replace_hourly_history` skips any calendar year that already has at least one `HOURLY` row for the station. `update_hourly_history` determines its starting timestamp from `selected_elements[0]`.
