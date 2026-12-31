# WeatherStation

WeatherStation is a headless weather data producer. It pulls weather, alerts, air quality, snowpack, and night-sky forecasts from five stubbornly different APIs, settles their disagreements, and writes one versioned, pure-metric JSON contract ([schema](schema/weather_snapshot.schema.json)) for thin clients to render—whether a static webpage, an e-paper screen, or anything else that can read JSON from disk or HTTPS. It works anywhere Open-Meteo reaches, and earns its keep in rural or mountain spots where elevation overrides, NWS border zones, and SNOTEL stations matter.

## Packages

- `weatherstation/` — Strict configuration (`config`), uniform `SourceAdapter` plugins (`sources/`), current-conditions priority rules (`resolve`), composable synthetic alerts (`alerts`), a thin aggregator (`aggregator`), the versioned Pydantic snapshot schema (`schema`), local/Git publishing (`publish`), forecast verification (`verification`), config migration (`migrate`), and the `weatherstation` CLI (`cli`).
- `weatherstation_nws/` — Standalone async NOAA/NWS (`api.weather.gov`) client. It knows nothing about the rest of WeatherStation; `weatherstation.sources.nws` wraps it in adapters.
- `weatherstation_units/` — Zero-dependency canonical metric units (`°C`, `m`, `mm`, `m/s`, `hPa`).

## Installation

Requires **Python 3.10+**.

### Manual install

```bash
git clone https://github.com/eiderman/weather-feed.git ~/weather-feed
cd ~/weather-feed
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"
# or: python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

### Linux / Raspberry Pi install (`deploy/install.sh`)

`deploy/install.sh` builds `.venv`, writes `deploy/.env`, and installs a `systemd` timer. Pick the mode that matches where your display lives.

#### Option 1: Local-only (Inky Pi or local renderer, no Git)

When the same Pi fetches the weather and drives an e-paper screen (like a Pimoroni Inky) or a local dashboard, Git is dead weight. Pass `--local-only` to skip repository setup altogether. Snapshots land atomically on disk via `tempfile` + `os.replace`, so a renderer mid-refresh never sees half a file.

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

`--local-only` leaves `WEATHERSTATION_PUBLISH__GIT__*` out of `deploy/.env` and sets `ExecStart` to `weatherstation publish --no-git`.

#### Option 2: Publish to Git (GitHub Pages / static clients)

To serve thin web or mobile clients with zero backend, point WeatherStation at a dedicated public GitHub Pages repo. Keeping data commits in their own repo keeps the source tree clean, serves `./weather.json` same-origin with no CORS ceremony, and recovers cleanly via `git pull --rebase` if someone else pushed a frontend edit in the meantime.

```bash
# Single site -> ~/weather-pages/weather.json
./deploy/install.sh \
  --config sites/seattle.json \
  --git-repo-dir ~/weather-pages \
  --user-agent "(my-weatherstation, you@example.com)"

# Multi-site -> ~/weather-pages/weather/<slug>.json + index.json (one commit per run)
./deploy/install.sh \
  --config-dir ~/my-sites \
  --git-repo-dir ~/weather-pages \
  --output-dir ~/weather-pages/weather \
  --user-agent "(my-weatherstation, you@example.com)"
```

Useful publish flags:
- `--no-push` — commit locally without pushing.
- `--cadence 15min` — poll every 15 minutes with `--skip-if-unchanged --heartbeat-minutes 60`, staying quiet when nothing moved while still proving the Pi is alive once an hour.
- `--systemd system|user|none` — install system units (default), rootless user units, or skip `systemd`.
- `--web-ui` — also install the web configuration UI (`127.0.0.1:8082`) and register `/feed/` in the shared `nginx` portal (`/etc/nginx/weather-portal.d/`, coexisting cleanly with `weather_inky` at `/inky/`). Or run `./deploy/install-web-ui.sh` standalone.
- `--bootstrap-snotel` — run a one-time `DAILY` SNOTEL backfill and outlier pass for any configured SNOTEL station.

See [deploy/RASPBERRY_PI.md](deploy/RASPBERRY_PI.md) for SSH deploy keys, SD-card survival tips, and full Pi setup.

## Configuration

Every site lives in a strict JSON file (`WeatherStationConfig`, `extra="forbid"`—typos fail loud instead of vanishing quietly). Environment variables override any field via `WEATHERSTATION_<SECTION>__<FIELD>`.

### Minimal worldwide site (Open-Meteo + Astronomy)

Outside the US, four fields are enough (see [sites/example.json](sites/example.json)):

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

### US site with automatic NWS zone lookup

If you want NWS forecasts and alerts without hunting down zone codes, turn NWS on with an empty zone list (see [sites/seattle.json](sites/seattle.json)). WeatherStation asks `/points/{lat},{lon}` which forecast zone owns those coordinates and uses it for alerts and zone forecasts alike:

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

### Full mountain site (border zones + CWOP + SNOTEL)

Sites perched on an NWS zone seam—like Old Blewett Pass, WA—can list multiple zones explicitly alongside a local CWOP station and SNOTEL triplet. See [sites/old_blewett_pass.json](sites/old_blewett_pass.json).

### Multi-site directory (`--config-dir`)

Give `--config-dir` (or `WEATHERSTATION_CONFIG_DIR`) a folder of `*.json` site configs and one install handles them all. Each site writes `<output_dir>/<slug>.json` (using `site.id` or the filename stem), plus an `<output_dir>/index.json` manifest listing every site's coordinates, timestamp, and degraded sources. To publish a hand-picked subset from `sites/` without dragging `example.json` along, symlink only the configs you want into a small directory like `~/weatherstation-data/sites/`.

### Environment overrides

Keep contact strings out of committed JSON by passing them in the environment:

```bash
export WEATHERSTATION_CONFIG_PATH=sites/seattle.json
export WEATHERSTATION_SOURCES__NWS__USER_AGENT="(my-weatherstation, you@example.com)"
```

The same nested syntax reaches every setting in the schema, from aurora thresholds (`WEATHERSTATION_ALERTS__AURORA_KP_MIN=4.5`) to publish targets (`WEATHERSTATION_PUBLISH__OUTPUT_DIR=...`).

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
weatherstation collect --config sites/seattle.json --out data/weather.json

# Multi-site collect (<slug>.json + index.json)
weatherstation collect --config-dir ~/my-sites --output-dir data/weather

# Local-only publish (flock lock, atomic writes, optional verification DB, no Git)
weatherstation publish --config-dir ~/my-sites --output-dir ~/weather-data/weather --no-git

# Git publish (atomic write, commit updated files, push with rebase retry)
weatherstation publish --config sites/seattle.json --dry-run
weatherstation publish --config-dir ~/my-sites --output-dir ~/weather-pages/weather --push

# Backfill or incrementally update local SNOTEL SQLite history
weatherstation snotel-sync --config sites/old_blewett_pass.json --mode replace --clean-outliers

# Score archived forecast accuracy (bias & MAE)
weatherstation verify --db ~/weatherstation-data/forecast_verification.sqlite --days 90

# Export JSON Schema
weatherstation schema --out schema/weather_snapshot.schema.json
```

*(Every command also runs via `python -m weatherstation <command>`.)*

## Standalone NWS Client

`weatherstation_nws` travels light—just `httpx`, `pydantic`, `cachetools`, and `weatherstation_units`:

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

The test suite runs offline against mocked transports and temporary SQLite/Git directories:

```bash
uv run --offline --isolated --with-editable . --with pytest pytest -v
```

## Related Projects

WeatherStation does no rendering itself; these thin clients consume its versioned JSON output ([schema/weather_snapshot.schema.json](schema/weather_snapshot.schema.json)):

- [blewett_weather](https://github.com/eiderman/blewett_weather) — Static web dashboard reading published snapshots over HTTPS on GitHub Pages.
- [weather_inky](https://github.com/eiderman/weather_inky) — Pimoroni Inky e-paper display rendering snapshots on a Raspberry Pi.

## Further Reading

- Extending WeatherStation (source plugins & alert rules): [docs/EXTENDING.md](docs/EXTENDING.md)
- Raspberry Pi deployment (local-only & Git publishing): [deploy/RASPBERRY_PI.md](deploy/RASPBERRY_PI.md)
- Live-API verification checklist: [VERIFICATION.md](VERIFICATION.md)
- Forecast verification SQLite schema: [deploy/VERIFICATION_LOG.md](deploy/VERIFICATION_LOG.md)

## License

Licensed under the [GNU General Public License v3.0](LICENSE).
