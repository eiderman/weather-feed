# WeatherStation

Configurable async Python weather aggregator and static JSON publisher for mountain weather, snowpack, border-zone alerts, air quality, and night-sky opportunities.

## Packages

- `weatherstation/` — Unified strict config (`config`), `SourceAdapter` plugins (`sources/`), current-conditions priority resolver (`resolve`), composable synthetic alerts (`alerts`), thin aggregator (`aggregator`), versioned Pydantic schema (`schema`), overlap-safe local/Git publisher (`publish`), forecast verification (`verification`), config migrator (`migrate`), and CLI (`cli`).
- `weatherstation_nws/` — Standalone async typed NOAA/NWS (`api.weather.gov`) client (wrapped by `NWSSourceAdapter` and `CWOPSourceAdapter` in `weatherstation.sources.nws`).
- `weatherstation_units/` — Standalone zero-dependency canonical metric typed units (`°C`, `m`, `mm`, `m/s`, `hPa`).

## Installation

Requires **Python 3.10+**.

### Manual install

```bash
git clone https://github.com/eiderman/weatherstation.git ~/weatherstation
cd ~/weatherstation
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"
# or: python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

### Automated Linux / Raspberry Pi install (`deploy/install.sh`)

`deploy/install.sh` builds `.venv`, generates `deploy/.env`, and installs/enables an hourly (or 15-minute) `systemd` timer. It supports two deployment modes:

#### Option 1: Local-only (Inky Pi / local renderer — no Git)

Writes deterministic JSON atomically to local disk without creating or pushing to any Git repository—ideal when the same Raspberry Pi both fetches weather data and renders it to an e-paper display (e.g. Pimoroni Inky) or serves it locally:

```bash
# Single site -> ~/weather-data/weather.json
./deploy/install.sh \
  --local-only \
  --config sites/seattle.json \
  --user-agent "(my-inky-pi, you@example.com)"

# Multi-site -> ~/weather-data/weather/<slug>.json + index.json
./deploy/install.sh \
  --local-only \
  --config-dir ~/my-sites \
  --output-dir ~/weather-data/weather \
  --user-agent "(my-inky-pi, you@example.com)"
```

`--local-only` omits all `WEATHERSTATION_PUBLISH__GIT__*` settings from `deploy/.env` and configures `ExecStart` with `weatherstation publish --no-git`.

#### Option 2: Publish to Git (GitHub Pages / static web clients)

Writes snapshots into a dedicated public Git repository (keeping hourly data commits out of the source code repo), commits only the updated JSON file(s), and pushes with automatic `git pull --rebase` retry on non-fast-forward updates:

```bash
# Single site -> ~/weather-pages/weather.json
./deploy/install.sh \
  --config sites/old_blewett_pass.json \
  --git-repo-dir ~/weather-pages \
  --user-agent "(my-weatherstation, you@example.com)"

# Multi-site -> ~/weather-pages/weather/<slug>.json + index.json (committed together)
./deploy/install.sh \
  --config-dir ~/my-sites \
  --git-repo-dir ~/weather-pages \
  --output-dir ~/weather-pages/weather \
  --user-agent "(my-weatherstation, you@example.com)"
```

Git publish options:
- `--no-push` — commit locally without running `git push`.
- `--cadence 15min` — runs every 15 minutes with `--skip-if-unchanged --heartbeat-minutes 60`, skipping commits when weather data hasn't changed while still guaranteeing an hourly heartbeat.
- `--systemd system|user|none` — install system units (default), rootless user units, or skip `systemd`.
- `--bootstrap-snotel` — run a one-time `DAILY` SNOTEL SQLite backfill + outlier cleanup for configured SNOTEL stations.

See [deploy/RASPBERRY_PI.md](deploy/RASPBERRY_PI.md) for SSH deploy keys, SD-card tuning, and full Raspberry Pi setup.

## Configuration

Every site is configured via a strict JSON file (`WeatherStationConfig`, `extra="forbid"`) with optional `WEATHERSTATION_*` nested environment overrides (using `__` as the nesting delimiter).

### Minimal worldwide site (Open-Meteo + Astronomy)

Only `site` coordinates and timezone are required (see [sites/example.json](sites/example.json)):

```json
{
  "site": {
    "name": "Example Mountain Site",
    "latitude": 45.9237,
    "longitude": 6.8694,
    "timezone": "Europe/Paris"
  }
}
```

### US site with automatic NWS zone lookup (lat/lon)

Set `"sources": {"nws": {"enabled": true}}` with no zone IDs to auto-discover the NWS forecast zone from `/points/{lat},{lon}` (see [sites/seattle.json](sites/seattle.json)):

```json
{
  "site": {
    "id": "seattle",
    "name": "Downtown Seattle",
    "latitude": 47.6062,
    "longitude": -122.3321,
    "timezone": "America/Los_Angeles"
  },
  "sources": {
    "nws": { "enabled": true }
  }
}
```

### Full mountain site (explicit border zones + CWOP + SNOTEL)

See [sites/old_blewett_pass.json](sites/old_blewett_pass.json) for an explicit multi-zone NWS + CWOP + SNOTEL configuration.

### Multi-site directory (`--config-dir`)

Point `--config-dir` (or `WEATHERSTATION_CONFIG_DIR`) at a directory of `*.json` site configs. Each site writes `<output_dir>/<slug>.json` (where `<slug>` is `site.id` or the config filename stem), plus `<output_dir>/index.json` listing all sites, coordinates, timestamps, and degraded sources. To publish a subset of sites from `sites/` without including `example.json`, symlink only the files you want into a separate directory (e.g. `~/weatherstation-data/sites/`).

### Environment overrides

Keep personal contact info out of committed JSON via environment variables:

```bash
export WEATHERSTATION_CONFIG_PATH=sites/old_blewett_pass.json
export WEATHERSTATION_SOURCES__NWS__USER_AGENT="(my-weatherstation, you@example.com)"
```

Any nested field—including alert thresholds (`WEATHERSTATION_ALERTS__AURORA_KP_MIN=4.5`) or publish targets (`WEATHERSTATION_PUBLISH__OUTPUT_DIR=...`)—can be overridden via `WEATHERSTATION_<SECTION>__<FIELD>`.

### Migrating legacy configs (`0.1.x` -> `0.2.0`)

```bash
weatherstation migrate-config \
  --old-config path/to/old_site.json \
  --old-env path/to/old.env \
  --out sites/my_site.json \
  --out-env deploy/.env
```

## CLI Usage

```bash
# Single-site collect
weatherstation collect --config sites/old_blewett_pass.json --out data/weather.json

# Multi-site collect (<slug>.json + index.json)
weatherstation collect --config-dir ~/my-sites --output-dir data/weather

# Local-only publish (overlap-safe lock, atomic writes, optional verification DB, no Git)
weatherstation publish --config-dir ~/my-sites --output-dir ~/weather-data/weather --no-git

# Git publish (atomic write, commit updated files, push with rebase retry)
weatherstation publish --config sites/old_blewett_pass.json --dry-run
weatherstation publish --config-dir ~/my-sites --output-dir ~/weather-pages/weather --push

# Backfill or incrementally update local SNOTEL SQLite history
weatherstation snotel-sync --config sites/old_blewett_pass.json --mode replace --clean-outliers

# Score archived forecast accuracy (bias & MAE)
weatherstation verify --db ~/weatherstation-data/forecast_verification.sqlite --days 90

# Export JSON Schema
weatherstation schema --out schema/weather_snapshot.schema.json
```

*(You can also invoke via `python -m weatherstation <command>`.)*

## Standalone NWS Client Example

`weatherstation_nws` stays standalone and depends only on `httpx`, `pydantic`, `cachetools`, and `weatherstation_units`:

```python
import asyncio
from weatherstation_nws import NWSClient


async def main() -> None:
    async with NWSClient("(myapp.example, weather-team@myapp.example)") as client:
        point = await client.get_point(47.6062, -122.3321)
        print("Zone:", point.forecast_zone_id)
        forecast = await point.fetch_forecast(client)
        print(forecast.periods[0].name)

        alerts = await client.get_active_alerts(zone=point.forecast_zone_id)
        print(len(alerts))


asyncio.run(main())
```

## Running Tests

All unit tests run offline against mocked transports and temporary SQLite/Git directories:

```bash
uv run --offline --isolated --with-editable . --with pytest pytest -v
```

## Deployment & Verification Docs

- Raspberry Pi deployment guide (local-only & Git publishing): [deploy/RASPBERRY_PI.md](deploy/RASPBERRY_PI.md)
- Live-API verification checklist: [VERIFICATION.md](VERIFICATION.md)
- Forecast verification SQLite schema: [deploy/VERIFICATION_LOG.md](deploy/VERIFICATION_LOG.md)
