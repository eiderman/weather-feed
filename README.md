# WeatherStation

Configurable async Python weather aggregator and static JSON publisher for mountain weather, snowpack, border-zone alerts, air quality, and night-sky opportunities.

## Packages

- `weatherstation/` — Unified config (`config`), `SourceAdapter` plugins (`sources/`), current-conditions priority resolver (`resolve`), synthetic alerts (`alerts`), thin aggregator (`aggregator`), versioned Pydantic schema (`schema`), overlap-safe Git publisher (`publish`), forecast verification (`verification`), config migrator (`migrate`), and CLI (`cli`).
- `weatherstation_nws/` — Standalone async typed NOAA/NWS (`api.weather.gov`) client (wrapped by `NWSSourceAdapter` and `CWOPSourceAdapter` in `weatherstation.sources.nws`).
- `weatherstation_units/` — Standalone zero-dependency canonical metric typed units (`°C`, `m`, `mm`, `m/s`, `hPa`).

## Installation

Requires **Python 3.10+**.

### Using `deploy/install.sh` (Linux / Raspberry Pi)

Builds `.venv` via `uv` or `python3 -m venv`, generates `deploy/.env`, and optionally installs/enables the hourly `systemd` timer:

```bash
git clone https://github.com/eiderman/weatherstation.git ~/weatherstation
cd ~/weatherstation

# GitHub Pages publisher (single site)
./deploy/install.sh \
  --config sites/old_blewett_pass.json \
  --user-agent "(my-weatherstation, you@example.com)"

# Local-only / Inky Pi (no Git) fetching multiple sites into ~/weather-data/weather/
./deploy/install.sh \
  --local-only \
  --config-dir sites \
  --output-dir ~/weather-data/weather \
  --user-agent "(my-weatherstation, you@example.com)"
# Run `./deploy/install.sh --help` for all options (--systemd system|user|none, --cadence, --bootstrap-snotel, --dry-run)
```

### Manual install

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"
# or: python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

## Configuration

Every site is configured via a strict JSON file (`WeatherStationConfig`) with optional `WEATHERSTATION_*` nested environment overrides (using `__` as the nesting delimiter).

A minimal worldwide site needs only `site` coordinates and timezone (see [sites/example.json](sites/example.json)):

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

A full mountain-pass configuration enabling NWS border zones, CWOP, SNOTEL, air quality, aurora, and astronomy is in [sites/old_blewett_pass.json](sites/old_blewett_pass.json). A city example using lat/lon NWS zone auto-discovery (`"sources": {"nws": {"enabled": true}}`) is in [sites/seattle.json](sites/seattle.json). Keep personal contact info out of committed JSON via environment variables:

```bash
export WEATHERSTATION_CONFIG_PATH=sites/old_blewett_pass.json
export WEATHERSTATION_SOURCES__NWS__USER_AGENT="(my-weatherstation, you@example.com)"
```

Any nested setting—including alert thresholds (`WEATHERSTATION_ALERTS__AURORA_KP_MIN=4.5`) or publish destinations (`WEATHERSTATION_PUBLISH__OUTPUT_PATH=...`)—can be overridden via `WEATHERSTATION_<SECTION>__<FIELD>`.

### Migrating Legacy Configs (`0.1.x` -> `0.2.0`)

Translate a legacy flat `SiteConfig` JSON and `deploy/.env` into the unified schema:

```bash
weatherstation migrate-config \
  --old-config path/to/old_site.json \
  --old-env path/to/old.env \
  --out sites/my_site.json \
  --out-env deploy/.env
```

## CLI Usage

```bash
# Collect a single deterministic static JSON snapshot
weatherstation collect --config sites/old_blewett_pass.json --out data/weather.json

# Collect multiple sites into a directory (<slug>.json + index.json manifest)
weatherstation collect --config-dir sites --output-dir data/weather

# Overlap-safe publish (atomic write + optional Git commit/push; add --no-git for local-only)
weatherstation publish --config sites/old_blewett_pass.json --dry-run
weatherstation publish --config-dir sites --output-dir ~/weather-pages/weather --push
weatherstation publish --config-dir sites --output-dir ~/weather-data/weather --no-git

# Backfill or incrementally update a local SNOTEL SQLite DB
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
        point = await client.get_point(39.7456, -97.0892)
        forecast = await point.fetch_forecast(client)
        print(forecast.periods[0].name)

        alerts = await client.get_active_alerts(zone="WAZ522")
        print(len(alerts))


asyncio.run(main())
```

## Running Tests

All unit tests run offline against mocked transports and temporary SQLite/Git directories:

```bash
uv run --offline --isolated --with-editable . --with pytest pytest -v
```

## Deployment & Verification Docs

- Raspberry Pi Zero 2 W deployment guide: [deploy/RASPBERRY_PI.md](deploy/RASPBERRY_PI.md)
- Live-API verification checklist: [VERIFICATION.md](VERIFICATION.md)
- Forecast verification SQLite schema: [deploy/VERIFICATION_LOG.md](deploy/VERIFICATION_LOG.md)
