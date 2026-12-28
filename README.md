# WeatherStation

Async Python weather aggregator and data-source clients for mountain weather, snowpack, border-zone alerts, air quality, and night-sky opportunities (configured via location JSON, with Old Blewett Pass, WA as the reference site).

## Packages

- `weatherstation/` — Unified aggregator (`collect`), synthetic alerts (`alerts`), NWS multi-zone fusion (`nws_fusion`), CWOP helper (`cwop`), versioned Pydantic schema (`schema`), and overlap-safe Git publisher (`publish`).
- `weatherstation_nws/` — Async typed NOAA/NWS (`api.weather.gov`) client.
- `open_meteo/` — Async Open-Meteo Forecast (with optional elevation override) and Air Quality client.
- `snotel/` — Async USDA NRCS AWDB / Report Generator client and local SQLite historical sync/summary helpers.
- `astronomy/` — NOAA SWPC aurora client, local twilight/moon windows (`astral`), and meteor shower catalog.
- `weatherstation_units/` — Zero-dependency canonical metric typed units (`°C`, `m`, `mm`, `m/s`, `hPa`).

## Installation

Requires **Python 3.10+**.

### Using `deploy/install.sh` (recommended on Linux / Raspberry Pi)

Builds `.venv` using your system Python (3.10+, including Raspberry Pi OS Python 3.13) via `uv` or `python3 -m venv`, generates `deploy/.env` for `$USER`, and optionally installs/enables the hourly `systemd` timer:

```bash
git clone https://github.com/eiderman/weatherstation.git ~/weatherstation
cd ~/weatherstation
./deploy/install.sh --user-agent "(old-blewett-weatherstation, you@example.com)"
# Use `--help` to see all options (--systemd system|user|none, --cadence, --bootstrap-snotel, --dev, --dry-run)
```

### Manual install with `uv`

```bash
git clone https://github.com/eiderman/weatherstation.git ~/weatherstation
cd ~/weatherstation
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"
```

### Manual install with `pip` + `venv`

```bash
git clone https://github.com/eiderman/weatherstation.git ~/weatherstation
cd ~/weatherstation
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

*(Omit `[dev]` if you only need runtime dependencies without `pytest`.)*

## Configuration & Usage

1. Copy the example environment file and set your required NWS `User-Agent` contact string:

   ```bash
   cp deploy/.env.example deploy/.env
   # Edit deploy/.env: set NWS_USER_AGENT="(your-app-name, you@example.com)" and expand $USER paths
   ```

2. Collect a deterministic static JSON snapshot locally:

   ```bash
   set -a && source deploy/.env && set +a
   .venv/bin/python -m weatherstation.collect \
     --config sites/old_blewett_pass.json \
     --out data/weather.json
   ```

3. Run the overlap-safe publisher (atomic write + optional Git commit/push to a dedicated public GitHub Pages repo):

   ```bash
   # Dry run (collects live data without writing files or touching Git)
   .venv/bin/python -m weatherstation.publish --dry-run

   # Write atomically, commit only weather.json, and push
   .venv/bin/python -m weatherstation.publish --push
   ```

## Raspberry Pi Deployment

For Raspberry Pi Zero 2 W setup (64-bit OS, lean `DAILY` SNOTEL SQLite history bootstrap, SSH deploy key for a dedicated public GitHub Pages repo, and hourly `systemd` timer or `cron`), see [deploy/RASPBERRY_PI.md](deploy/RASPBERRY_PI.md).

## Running Tests

All unit tests run offline against mocked transports and temporary SQLite/Git directories:

```bash
uv run --offline --isolated --with-editable . --with pytest pytest -v
# or inside an activated venv:
pytest -v
```

## NWS Client Example

```python
import asyncio

from weatherstation_nws import NWSClient


async def main() -> None:
    async with NWSClient("(myapp.example, weather-team@myapp.example)") as client:
        point = await client.get_point(39.7456, -97.0892)
        forecast = await point.fetch_forecast(client)
        print(forecast.periods[0].name)

        alerts = await client.get_active_alerts(zone="WAZ523")
        print(len(alerts))


asyncio.run(main())
```

## Examples & Verification

- Standalone API scripts live in `examples/` (`fetch_open_meteo.py`, `fetch_cwop.py`, `fetch_aurora_astro.py`, `fetch_zone_forecast.py`, `fetch_point_forecast.py`, `populate_snotel_history.py`, `query_snotel_sql.py`).
- End-to-end verification checks live in [VERIFICATION.md](VERIFICATION.md).
- Pi-local forecast verification SQLite schema and analysis guide live in [deploy/VERIFICATION_LOG.md](deploy/VERIFICATION_LOG.md).
- NWS API docs: https://www.weather.gov/documentation/services-web-api
