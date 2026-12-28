# AGENTS.md

Configurable async Python weather aggregator and standalone NOAA/NWS client.

## Repository Layout

- `weatherstation/` — Main aggregator package:
  - `config.py` — Strict (`extra="forbid"`) `WeatherStationConfig` (`site`, `sources`, `conditions`, `alerts`, `publish`) loaded from JSON + `WEATHERSTATION_*` nested (`__`) env overrides. No site-specific defaults in code.
  - `sources/` — Uniform `SourceAdapter` protocol (`base.py`) and built-in adapters:
    - `open_meteo/` — Open-Meteo elevation-adjusted forecast + air quality client, models, adapter.
    - `nws/` — `NWSSourceAdapter`, `CWOPSourceAdapter`, border-zone fusion (`fusion.py`), and CWOP helper (`cwop.py`) wrapping standalone `weatherstation_nws`.
    - `snotel/` — NRCS AWDB/Report Generator client (`client.py`), SQLite persistence (`store.py`), concurrent sync (`sync.py`), cleaning/deltas/historical stats (`summary.py`), and adapter (`adapter.py`).
    - `astronomy/` — Local sun/moon (`celestial.py`), meteor showers (`events.py`), NOAA SWPC aurora (`swpc.py`), and adapter (`adapter.py`).
  - `http.py` — Shared async HTTP retry/backoff/`Retry-After`/timeout helper.
  - `formatting.py` — `SourceStatus`, UTC parsing/formatting, `round_opt`, `atomic_write_text`, deterministic JSON.
  - `resolve.py` — Pure current-conditions source priority engine.
  - `alerts.py` — Pure composable synthetic alerts engine + `AlertThresholds`.
  - `aggregator.py` — Thin concurrent coordinator over `SourceAdapter`s.
  - `schema.py` — Versioned Pydantic v2 `WeatherSnapshot` (`schema_version: "1.0"`).
  - `publish.py` — Overlap-safe `flock` runner, atomic writes, and Git publisher.
  - `verification/` — Append-only SQLite forecast/observation archive (`store.py`) and bias/MAE scorer (`scoring.py`).
  - `migrate.py` — Legacy flat `SiteConfig` + `.env` translator.
  - `cli.py` — Unified `weatherstation` CLI (`collect`, `publish`, `snotel-sync`, `verify`, `migrate-config`, `schema`).
- `weatherstation_nws/` — Standalone async typed NOAA/NWS (`api.weather.gov`) client.
- `weatherstation_units/` — Standalone zero-dependency canonical metric units (`°C`, `m`, `mm`, `m/s`, `hPa`).
- `sites/` — Reference configs (`example.json`, `old_blewett_pass.json`).
- `deploy/` — `install.sh`, `.env.example`, systemd templates, and Pi deployment docs.
- `examples/` — Standalone live-API scripts.
- `tests/` — Offline mocked unit tests (`httpx.MockTransport` + temp SQLite/Git).

Local runtime artifacts (`*.sqlite*`, `weather_snapshot.json`, `*.egg-info/`, `.pytest_cache/`) are gitignored; do not commit them.

## Common Commands

Requires Python `>=3.10`:

```bash
# Run unit tests (offline once deps are cached)
uv run --offline --isolated --with-editable . --with pytest pytest -v

# Unified CLI
weatherstation collect --config sites/old_blewett_pass.json --out data/weather.json
weatherstation publish --config sites/old_blewett_pass.json --dry-run
weatherstation snotel-sync --config sites/old_blewett_pass.json --mode update
weatherstation verify --db forecast_verification.sqlite --days 90
weatherstation migrate-config --old-config old.json --old-env old.env --out site.json --out-env deploy/.env
weatherstation schema --out schema/weather_snapshot.schema.json
```

## External API Quirks

- **Git:** This repository uses Git's `sha256` object format (64-char commit hashes).
- **NWS (`weatherstation_nws/`):** `api.weather.gov` requires a contact `User-Agent` header; missing/empty values fail with HTTP 403. Fire zones often return HTTP 404 on `/zones/fire/{id}/forecast`. `/products` filters by `location`, not `office`.
- **SNOTEL (`weatherstation/sources/snotel/`):** Uses AWDB REST JSON for station metadata and legacy Report Generator CSV for observations. Column specifiers are case-sensitive (`{CODE}::value`, `{CODE}::qcFlag`, `{CODE}::qaFlag`); invalid codes silently return empty HTTP 200 (handled via recursive bisection in `sync.py`). Timestamps stay in fixed PST (UTC-8, no DST) year-round. `replace_history` skips calendar years already present; `update_history` resumes from the earliest element watermark across selected elements.
