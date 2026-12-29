# WeatherStation Implementation Plan

Living multiphase implementation plan for the **Old Blewett Pass Weather Aggregator** (see [project.md](project.md)).

Each phase is scoped as **one standalone commit on a feature branch** executable by a fresh agent with no prior conversation context, ready for review and merge into `main` before the next phase starts. Update the **Phase Tracker** and **Decision Log** in this file with what was built at the end of every phase.

---

## Target Site Profile

> **Location-Driven Config:** Sites are configured via JSON config files (e.g. `sites/old_blewett_pass.json` via `--config` or `WEATHERSTATION_CONFIG_PATH`) rather than hardcoded to Old Blewett Pass. Only **Open-Meteo** is required worldwide; worldwide/derivable sources (air quality, astronomy, aurora) are enabled by default with optional opt-out flags, and US/local sources (NWS zones, SNOTEL, CWOP/MADIS, and `elevation_m` override) are all optional per site.

| Parameter | Value (Old Blewett Pass) | Notes |
| --- | --- | --- |
| Site | Old Blewett Pass, WA | Reference config in `sites/old_blewett_pass.json` |
| Coordinates | `47.3482, -120.6734` | `47°20'53"N 120°40'24"W` |
| Elevation | `4290 ft` (`1308 m`) | Used for Open-Meteo `elevation` override and snow-level focus (`4500–5000 ft`) |
| Timezone | `America/Los_Angeles` (display) / **UTC** (internal & JSON) | All internal data and JSON timestamps are ISO-8601 UTC (`Z`); clients convert for display |
| NWS Zones *(optional, US)* | `WAZ523`, `WAZ048` | Optional (omit for non-US sites); Old Blewett Pass uses exact border zones from `project.md` (PDT + OTX offices; legacy `WAZ522`/`WAZ696` retired) |
| Primary Current Weather | Priority chain per metric (see **Source Priority Orders**) | Measured sensors (`CWOP` / `SNOTEL`) preferred when configured; `[Open-Meteo]` (`elevation=1308`) is last-ditch fallback for configured sensors (or primary when no local sensors are configured) and primary starting point for forecasts |
| SNOTEL Station *(optional)* | `352:WA:SNTL` (Blewett Pass) | Elev ~4,240 ft; stateless 3-day cleaned `HOURLY` fetch for live snow depth (`SNWD`), `TOBS`, `WTEQ`, `PREC`, and 24h/48h/72h deltas + `DAILY` SQLite DB for yesterday `TMIN`/`TMAX` & historical trends |
| Local CWOP Station *(optional)* | `GW3895` (CWOP) / `G3895` (MADIS) | Local wind/temp when active; currently offline — degrades cleanly to Open-Meteo |
| Target Hardware | **Raspberry Pi Zero 2 W** | 64-bit ARM64 Raspberry Pi OS, **512 MB RAM** — keep memory footprint & SD writes lean |
| Initial Update Cadence | **Hourly** | Start hourly (~24 commits/day); revisit toward 15-min cadence later via timer config |
| Publishing Target | **`eiderman/blewett_weather`** (GitHub Pages, local clone `~/blewett_weather`) | Dedicated public repo hosting both `weather.json` and the static web client together (same-origin, zero CORS issues, clean code history) |

---

## Source Priority Orders by Metric

Brackets (`[Open-Meteo]`) denote a **last-ditch modeled fallback**: falling back that far for observed current conditions MUST log an error and surface degraded status in `source_status` rather than failing silently.

| Metric / Domain | Priority Order | Notes & Caveats |
| --- | --- | --- |
| **Current Temperature** | `CWOP` → `SNOTEL` → `[Open-Meteo]` | Local `GW3895` when active/fresh (`<= 60 min`); then Blewett SNOTEL `TOBS` when fresh (`<= 60 min`); `[Open-Meteo]` last-ditch with error log |
| **Snow Depth** | `SNOTEL (cleaned hourly for active snowing)` → `[Open-Meteo]` | Use cleaned SNOTEL ultrasonic sensor (`SNWD`); `[Open-Meteo]` modeled depth is last-ditch with error log |
| **Rain / Liquid Precip** | `CWOP` → `SNOTEL` → `[Open-Meteo]` | **Winter caveat:** CWOP rain gauge is inaccurate after snowfall (trapped snow melts when it next warms up) — ignore CWOP rain during winter / snowpack conditions and use SNOTEL first |
| **Wind** | `CWOP` → `[Open-Meteo]` | Local `GW3895` when active/fresh; `[Open-Meteo]` last-ditch with error log |
| **Yesterday Min/Max Temp** | `SNOTEL` → `[Open-Meteo]` | Prefer SNOTEL `TMAX`/`TMIN` ahead of modeled fallbacks |
| **Today / Yesterday / Water-Year Precip** | `SNOTEL` → `[Open-Meteo]` | `precip_today` (hourly SNOTEL since `00:00 PST` → Open-Meteo hourly sum today), `precip_yesterday` (daily SNOTEL → Open-Meteo yesterday sum), `water_year_precip` (SNOTEL) |
| **Forecasts** | `Open-Meteo` (preferred to start), benchmarked vs. `NWS Zones (WAZ523 / WAZ048)` | Log forecasts from **each** source on the Raspberry Pi so after a few months we can evaluate accuracy per metric against ground truth and choose the best forecast source per kind |
| **Alerts** | **Union** of `NWS (WAZ523 ∪ WAZ048)` + `Synthetic Alerts` | Never single-source priority; combine all active border-zone and synthetic alerts |

---

## Fresh Agent Execution Protocol

Every agent executing a phase MUST follow this workflow:

1. Read `AGENTS.md`, `project.md`, and this `implementation.md` (especially the **Phase Tracker** and **Decision Log**).
2. Confirm you are starting from a clean `main` checkout and create a dedicated feature branch for the phase (e.g., `phase-<N>-<short-slug>`). Never commit phase work directly to `main`. Identify the next `pending` phase (or the specific phase requested by the user) and do not start later phases in the same branch.
3. Follow repository conventions & hard invariants:
   - Async-first HTTP with `httpx.AsyncClient` (injectable for `httpx.MockTransport` testing).
   - **JSON ownership & typed Python boundaries:** Source packages (`weatherstation_nws/`, `snotel/`, `open_meteo/`, `astronomy/`, `mountain_conditions/`) own downloading and parsing upstream APIs into **typed Python objects** (frozen dataclasses or frozen Pydantic v2 models with native UTC `datetime` / `date` fields — never passing raw JSON dicts or pre-serialized JSON timestamp strings across library boundaries). **`weatherstation/` (the aggregator, plus its lightweight `weatherstation/cwop.py` helper) exclusively owns JSON serialization** (`to_utc_iso`, `to_deterministic_json`, `WeatherSnapshot`, and exported JSON Schema).
   - Register any new top-level package in `pyproject.toml` under `[tool.setuptools.packages.find]`.
   - **Package boundaries (strict one-way dependency):** `weatherstation_units/` is the zero-dependency shared unit library (`Temperature`, `Length`, `Speed`, `Pressure`, `CANONICAL_METRIC_UNITS`) that any package may import. Standalone source packages (`weatherstation_nws/`, `snotel/`, `open_meteo/`, `astronomy/`, `mountain_conditions/`) MUST remain self-contained otherwise and MUST NOT import `weatherstation/` (only `weatherstation/` imports the source packages).
   - **Canonical metric & explicit input units everywhere:** All internal models and the published `weather.json` standardize on **pure metric** (`°C`, `m` for elevation/height/snow depth, `mm` for precip/snowfall/SWE, `m/s` for wind speed, `hPa` for pressure, `W/m²`, `µg/m³`). Every source package MUST parse upstream values with explicit input units via `weatherstation_units` (`Temperature.from_unit`, `Length.from_unit`, `Speed.from_unit`, `Pressure.from_unit` / `from_optional`) and expose typed unsuffixed fields (no `_f`, `_mph`, `_in`, `_m` suffix propagation on typed quantities). `weather.json` publishes canonical metric numbers alongside an explicit `units` metadata map (`CANONICAL_METRIC_UNITS`) so clients know the exact units without mixed-unit conversions.
   - **UTC everywhere (use stdlib `zoneinfo`, never hand-roll DST):** Every source package MUST parse upstream timestamps once at its download/parse boundary into UTC-aware `datetime` objects; `weatherstation/` serializes them to ISO-8601 UTC (`...Z`) when writing `weather.json`. Use Python stdlib `zoneinfo.ZoneInfo("America/Los_Angeles")` (and `datetime.timezone.utc`) for Pacific/DST conversions, and native `Intl.DateTimeFormat(..., { timeZone: "America/Los_Angeles" })` in the web client. **Critical SNOTEL gotcha:** NRCS Report Generator timestamps omit timezone offsets and stay in fixed **PST (no DST) year-round** — attach `datetime.timezone(timedelta(hours=-8))` and call `.astimezone(timezone.utc)`, never `ZoneInfo("America/Los_Angeles")`.
   - **Never fail the whole run on partial failure:** No single failed API, NWS zone, or sub-feed may abort snapshot generation or publishing. Isolate every source/sub-feed and propagate structured error details in `SourceStatus` / `sub_sources` so UIs render them visibly.
   - **Pi Zero 2 W budget (512 MB RAM):** Keep memory usage lean (prefer `DAILY` SNOTEL history on the Pi, avoid duplicate large buffers when parsing `ovation_aurora_latest.json`).
   - **Privacy:** Never commit personal contact emails or API keys (`NWS_USER_AGENT`, `APRS_FI_API_KEY`, `WSDOT_ACCESS_CODE` come from env vars only and must never be written into public `weather.json`).
   - Keep all unit tests offline and deterministic (`uv run --isolated --with . --with pytest pytest -v`).
4. Before committing:
   - Run the full test suite (`pytest -v`) and verify zero regressions.
   - Run live API smoke checks if network access is available (note in Decision Log if skipped offline or if upstream behavior differed from expectations).
   - Update this `implementation.md`: mark the phase `done`, summarize what was implemented in the **Phase Tracker**, and log any schema/API/design decisions or deviations in the **Decision Log**.
   - Confirm no local runtime artifacts (`*.sqlite*`, `weather_snapshot.json`, etc.) are staged.
5. Create a single clean commit on the phase feature branch (and push the feature branch if pushing is authorized in the current session) so it can be reviewed and merged into `main` before the next phase begins.

---

## Output Contract Sketch (Scoped as We Go)

> **Format Decision:** Use **Pydantic v2** models as the source of truth and auto-export standard **JSON Schema** (`model_json_schema()`) in Phase 5 rather than Protobuf/Thrift. This avoids codegen toolchains on the Raspberry Pi while keeping the published output human-readable, multi-line, statically ordered, diff-friendly JSON for thin web clients.

High-level shape to refine as Phases 2–4 land concrete models:

```jsonc
{
  "schema_version": "1.0",
  "units": { "temperature": "°C", "elevation": "m", "height": "m", "snow_depth": "m", "precipitation": "mm", "snowfall": "mm", "wind_speed": "m/s", "pressure": "hPa" },
  "meta": { "generated_at_utc": "...", "cadence_minutes": 60 },
  "location": { "name": "Old Blewett Pass", "latitude": 47.3482, "longitude": -120.6734, "elevation": 1308 },
  "source_status": { "open_meteo": {}, "nws": {}, "snotel": {}, "cwop": {}, "astronomy": {} },
  "alerts": { "nws": [], "synthetic": [] },
  "current": {
    "temperature": { "value": 0, "source": "cwop", "is_fallback": false },
    "apparent_temperature": { "value": 0, "source": "open_meteo", "is_fallback": false },
    "snow_depth": { "value": 0, "source": "snotel", "is_fallback": false },
    "rain": { "value": 0, "source": "snotel", "is_fallback": false },
    "precip_today": { "value": 0, "source": "snotel", "is_fallback": false },
    "precip_yesterday": { "value": 0, "source": "snotel", "is_fallback": false },
    "water_year_precip": { "value": 0, "source": "snotel", "is_fallback": false },
    "wind": { "speed": 0, "gusts": 0, "direction": 0, "source": "cwop", "is_fallback": false },
    "yesterday_temperature": { "min": 0, "max": 0, "source": "snotel", "is_fallback": false },
    "uv_index": 0
  },
  "forecast": { "nws_zones": {}, "open_meteo_hourly": [], "open_meteo_daily": [] },
  "snowpack": { "snotel_current": {}, "deltas": {}, "historical_comparison": {} },
  "air_quality": {},
  "aurora": {},
  "astronomy": { "sun_moon": {}, "upcoming_darkness_windows": [], "meteor_showers": [] },
  "mountain_pass": null
}
```

---

## API & Data Source Inventory

### Core Sources

| Domain | Package | API / Library | Auth / Cost | Key Endpoints & Notes |
| --- | --- | --- | --- | --- |
| NWS Alerts & Zone Forecasts | `weatherstation_nws/` (existing) | NOAA/NWS `api.weather.gov` | Free; `User-Agent` header required | `/alerts/active?zone=WAZ523,WAZ048`, `/zones/forecast/{id}/forecast`, `/stations/{id}/observations/latest` |
| Snowpack, Precip & Historical Trends | `snotel/` (existing) | USDA NRCS AWDB REST + Report Generator CSV + local SQLite (`blewett_snotel.sqlite`) | Free; no key | Live recent window + optional SQLite historical day-of-year comparison (median/percentile vs. prior years) |
| Elevation-Adjusted Forecast, UV & Air Quality | `open_meteo/` (Phase 2) | Open-Meteo Forecast (`api.open-meteo.com`) + Air Quality (`air-quality-api.open-meteo.com`) | Free (non-commercial); no key | `/v1/forecast` with `elevation=1308`, `models=best_match`, raw `apparent_temperature` (includes shortwave solar radiation), `uv_index`, `uv_index_clear_sky`, `shortwave_radiation`, `freezing_level_height`, `cloud_cover*`, `snowfall`, `snow_depth`; `/v1/air-quality` for US AQI & `pm2_5` |
| CWOP Local Wind & Temp | `weatherstation/cwop.py` + `weatherstation_nws/` (Phase 3) | NWS MADIS `/stations/{id}/observations/latest` (with `/observations?limit=1` fallback) | Free (`User-Agent`) | Uses standard NWS APIs directly (`G3895`); `aprs.fi` deferred to TODO until `GW3895` is back online |
| Aurora & Space Weather | `astronomy/` (Phase 4) | NOAA SWPC JSON (`services.swpc.noaa.gov`) | Free; no key | Upstream source behind UAF GI (UAF has no public JSON API). Core: `noaa-planetary-k-index.json`, `planetary_k_index_1m.json`, `noaa-planetary-k-index-forecast.json`, `noaa-scales.json`, `alerts.json`. Best-effort with error reporting: `ovation_aurora_latest.json` and RTSW solar wind `Bz`/speed |
| Darkness, Moon & Meteor Showers | `astronomy/` (Phase 4) | Local `astral` library + embedded IMO / IAU MDC catalog + optional 30-day cached `meteorshowercal.com/api/v1/showers` refresh | Free; offline + monthly cache | Sunrise/sunset, twilight, tonight's darkness window, moon phase/illumination + active/upcoming major showers with exact solar-longitude `peak_utc`, `peak_overlaps_darkness`, and external link-out URLs (CC BY 4.0 attribution; no per-run third-party fetches; eclipses skipped) |

### Final Enhancement Sources (Phase 10)

| Domain | Package | API | Auth / Cost | Why It Helps |
| --- | --- | --- | --- | --- |
| Blewett Pass Road & Restriction Alerts | `mountain_conditions/` (Phase 10) | WSDOT Traveler API (`api.wsdot.wa.gov/traveler/api/mountainpasses/{AccessCode}`) | Free key (`WSDOT_ACCESS_CODE`) | US-97 Blewett Pass (`MountainPassID: 11`) road surface, closures, and traction/chain restrictions to drive a pass travel alert (not used as primary weather) |
| Avalanche Danger | `mountain_conditions/` (Phase 10) | NWAC / Avalanche.org Public API (`api.avalanche.org/v2/public/products/map-layer`) | Free; no key | *East Slopes Central Cascades* zone Alpine/Treeline/Below-Treeline danger ratings and bottom-line summary |

---

## Phase Tracker

| Phase | Title | Status | Notes / What Was Done |
| --- | --- | --- | --- |
| 0 | Baseline `weatherstation_nws`, `snotel`, and prototype NWS snapshot | `done` | Existing repo baseline (`weatherstation_nws/`, `snotel/`, `examples/`, `tests/`) |
| 1 | Core Foundation (`SiteConfig`, Deterministic JSON, NWS Retries, SNOTEL Summary & Historical Stats) | `done` | Added `weatherstation/` (`SiteConfig`, `SourceStatus`, `to_utc_iso`, `round_opt`, `to_deterministic_json`), bounded `NWSClient` retries, single fixed-PST-to-UTC parser in `snotel/client.py`, earliest-watermark fix + `DAILY`-default `replace_history`/`update_history` + `S`/`R` QC flag filtering + typed dataclass `SnotelSummary` (`snwd`, `wteq`, `tobs`, `tmax`, `tmin`, `prec`, deltas, midnight-preferring historical stats) in `snotel/sync.py`; verified live `DAILY` DB backfill (16,629 rows, 14.2 MB, 16s) |
| 2 | Open-Meteo Client (Elevation Override, UV/Radiation & Air Quality) + Shared Metric Units | `done` | Added zero-dependency `weatherstation_units/` (`Temperature`, `Length`, `Speed`, `Pressure`, `CANONICAL_METRIC_UNITS`) and refactored `open_meteo/`, `weatherstation/config.py`, `weatherstation_nws/models.py`, and `snotel/sync.py` to canonical metric typed quantities; added `open_meteo/` (`OpenMeteoClient`, `OpenMeteoAPIError`, frozen dataclasses with UTC `datetime`/`date`, bounded retries), `examples/fetch_open_meteo.py`, `tests/test_units.py`, and `tests/test_open_meteo.py` |
| 3 | CWOP Local Surface Observation Helper (`G3895`) & Typed NWS Observations | `done` | Added frozen typed `StationObservation` (UTC `datetime`, `weatherstation_units` metric quantities, `quality_control` flags) and `get_station_observations` to `weatherstation_nws/`; added `CARDINAL_DIRECTIONS`/`degrees_to_cardinal` to `weatherstation_units/`; added lightweight NWS/MADIS helper `weatherstation/cwop.py` (`SurfaceObservation`, `fetch_cwop_observation`, `derive_madis_station_id`), `examples/fetch_cwop.py`, `tests/test_nws_observations.py`, and `tests/test_cwop.py` (trimmed standalone `cwop/` package & `aprs.fi` provider; recorded `aprs.fi` in TODO) |
| 4 | Aurora (NOAA SWPC) & Simplified Meteor Showers (`astronomy/`) | `done` | Added `astronomy/` (`SWPCClient`, `SWPCAPIError`, `AuroraSnapshot`, `OvationSummary`, `SolarWindSummary`, `KpForecastPoint`, `GeomagneticAlert`, `SunMoonWindow`, `DarknessWindow`, `MeteorShowerEvent`, `AstronomySnapshot`, `compute_sun_moon`, `get_meteor_showers`, `fetch_astronomy_snapshot`), `astronomy/README.md` limitations doc, `examples/fetch_aurora_astro.py`, and `tests/test_astronomy.py`; registered `astral>=3.2` and `astronomy*` in `pyproject.toml` |
| 5 | Unified Aggregator, `WeatherSnapshot` Schema + JSON Schema, Multi-Zone NWS & SNOTEL Fusion | `done` | Added `weatherstation/schema.py` (`WeatherSnapshot` v1.0, `build_json_schema`, `export_json_schema`) + checked-in `schema/weather_snapshot.schema.json`, `sites/old_blewett_pass.json` (location-driven config; only Open-Meteo required, NWS/SNOTEL/CWOP/`elevation_m` optional), `weatherstation/nws_fusion.py` (per-zone failure-isolated `WAZ523`/`WAZ048` alert deduplication and PDT/OTX snow-level/accumulation extraction), `weatherstation/aggregator.py` (concurrent resilient aggregation with 3-day cleaned hourly + daily SNOTEL split, 60-min SNOTEL temp freshness, today/yesterday/water-year precip totals, winter CWOP rain override, primary-source error logging, `--previous` stale carryover), `weatherstation/collect.py` CLI, `tests/test_nws_fusion.py`, and `tests/test_aggregator.py` |
| 6 | Synthetic Alerts Engine (`weatherstation/alerts.py`) | `done` | Added pure, deterministic `weatherstation/alerts.py` (`AlertThresholds`, `DEFAULT_ALERT_THRESHOLDS`, 5 rules with 2-night cloud-gated aurora/meteor lookahead), wired into `weatherstation/aggregator.py` and `weatherstation/__init__.py`, added dark-hour forecast annotations (`upcoming_darkness_windows`, `KpForecastItem.in_darkness`, `peak_darkness_window`/`peak_occurs_in_darkness`) + regenerated `schema/weather_snapshot.schema.json`, added 49 table-driven tests in `tests/test_alerts.py`, and updated `VERIFICATION.md` |
| 7 | Raspberry Pi Hourly Runner, Diff-Friendly Git Publisher & `systemd` | `done` | Added `weatherstation/publish.py` (exclusive `fcntl.flock` lock, atomic temp+`os.replace` writes, optional `--skip-if-unchanged` with `--heartbeat-minutes`, isolated target-file `git commit --only`, `git pull --rebase` push retry with clean abort on conflict, `--dry-run`, env defaults), `deploy/` (`weatherstation-collect.service`, `weatherstation-collect.timer`, `crontab.example`, `.env.example`, `RASPBERRY_PI.md`), and 10 temp-repo tests in `tests/test_publish.py` |
| 8 | Pi-Local Forecast & Observation Verification Logging (`weatherstation/verification_log.py`) | `done` | Added append-only WAL-mode SQLite archive (`forecast_records`, `observation_records`, no indexes on Pi) and scoring CLI in `weatherstation/verification_log.py` (Open-Meteo hourly/daily + NWS border-zone snow-level/prose extraction, CWOP/SNOTEL ground-truth archiving, read-time deduplication, `0-24h`/`24-48h`/`48-72h`/`72h+` lead buckets, bias & MAE scoring), wired best-effort `--verification-db` / `VERIFICATION_DB_PATH` hook into `weatherstation/publish.py` + `deploy/.env.example` + `deploy/RASPBERRY_PI.md`, and added 14 unit tests in `tests/test_verification_log.py` |
| 9 | Thin Static Web Client (GitHub Pages Dashboard) | `done` | Built zero-build dashboard in `eiderman/blewett_weather` (`index.html`, `styles.css`, `app.js`, `icons.html`, `assets/icons/`) with header error-count drawer, Imperial/Metric toggle, expanded opportunity/hazard alerts, current conditions + dynamic moon-phase icon, 48h interactive SVG meteogram (temp/feels, dedicated snow/rain/precip% sub-panel, sunrise/sunset/moonrise/moonset markers, colored alert bands), 7-day vertical Day/Night stacked visual tiles (with green/red aurora & meteor overlays), SNOTEL snowpack card, and tabbed daily/hourly/NWS-zone/night-sky tables; updated backend schema with `SyntheticAlert.tone` and `astronomy.upcoming_lunar_times` (and removed `snow_level` synthetic alert) |
| 10 | Blewett Pass Alerts (WSDOT) & NWAC Avalanche Conditions | `pending` | Final enhancement wired into aggregator, alerts & dashboard |

---

## Detailed Phase Specifications

### Phase 1 — Core Foundation (`SiteConfig`, Deterministic JSON, NWS Retries & SNOTEL Summary/History)

**Goal:** Create the minimal `weatherstation/` core utilities (without prematurely locking the full snapshot schema), add bounded retries to `NWSClient`, and add SNOTEL summary + historical-comparison helpers to `snotel/`.

**Deliverables:**
- `pyproject.toml`: register `weatherstation*` package.
- `weatherstation/__init__.py`
- `weatherstation/config.py`:
  - `SiteConfig` Pydantic model with Old Blewett Pass defaults (`47.3482`, `-120.6734`, `elevation_ft=4290`, `elevation_m=1308`, `timezone="America/Los_Angeles"`, `nws_alert_zones=("WAZ523", "WAZ048")`, `nws_snow_zones=("WAZ523", "WAZ048")`, `snow_level_threshold_ft=5000`, `snotel_triplet="352:WA:SNTL"`, `cwop_station_id="GW3895"`, `madis_station_id="G3895"`).
  - Support loading overrides from environment variables or an optional JSON config file.
- `weatherstation/formatting.py`:
  - `SourceStatus` Pydantic model (`status: Literal["ok", "stale", "degraded", "offline", "disabled"]`, `fetched_at_utc`, `data_timestamp_utc`, `error: str | None = None`, `sub_sources: dict[str, SourceStatus] = {}`) so both top-level source failures and best-effort sub-feed errors (e.g., OVATION, RTSW, single NWS zone) propagate cleanly to the JSON and UIs.
  - Shared UTC timestamp normalization helper (`to_utc_iso(dt_or_str)`) for `weatherstation/` callers so snapshot timestamps are uniform ISO-8601 UTC (`Z`).
  - Deterministic, multi-line, diff-friendly JSON serializer (`indent=2`, trailing `\n`, `ensure_ascii=False`, stable key ordering, explicit rounding helper `round_opt(val, ndigits)`).
- `weatherstation_nws/client.py`:
  - Add bounded exponential retry/backoff on transient HTTP 429, 5xx, and `httpx.TransportError` in `_request_json` (configurable `max_retries=2`, injectable sleep/zero-delay in tests).
- `snotel/` *(must remain self-contained — do NOT import `weatherstation/`; returns typed Python `datetime`/dataclasses, no JSON)*:
  - Single fixed-PST (`UTC-8`, no DST) to UTC `datetime` parsing boundary (`parse_snotel_timestamp`) in `snotel/client.py` so `SnotelObservation`, SQLite storage, watermarks, and summaries all share one parsed representation.
  - Fix `update_hourly_history` / `update_history` watermark calculation in `snotel/sync.py` to use the earliest latest-timestamp across `selected_elements` (filtered by `duration`).
  - Support **`DAILY` or `HOURLY` sync & summary optionally**, defaulting to **`DAILY`** (`replace_history` / `update_history` / `clean_outliers` in `snotel/sync.py`).
  - Filter NRCS `S` (suspect) and `R` (rejected) QC flags by default in both `null_outliers` and summary aggregation, and prefer scrubbed `00:00 PST` midnight readings in `HOURLY` historical comparisons.
  - Typed dataclass `SnotelSummary` (in `snotel/sync.py`, no separate `summary.py`): `observed_at: datetime | None`, latest `snwd`, `wteq`, `tobs`, `tmax`, `tmin`, `prec`, 24h / 48h / 72h deltas, water-year accum precip, and optional `HistoricalComparison` (day-of-year ±3 day historical median, min, max, percent-of-median, percentile, sample years), supporting both **SQLite mode** (`SnotelSQLiteStore.get_summary`) and **stateless live mode** (`summarize_snotel_live`).

**Verification:**
- Unit tests in `tests/test_foundation.py` (config defaults/overrides, UTC normalization, deterministic JSON output stability, `NWSClient` retry on 429/503) and `tests/test_snotel_summary.py` (`DAILY` and `HOURLY` modes, fixed-PST-to-UTC conversion across summer DST dates, deltas, outlier-safe handling, SQLite historical median/percentile calculation, watermark fix).

**Exit Criteria:** All existing + new tests pass; `implementation.md` updated; single commit on feature branch ready for review.

---

### Phase 2 — Open-Meteo Client (Elevation Override, UV/Radiation & Air Quality)

**Goal:** Build the `open_meteo/` async client serving as the primary current-weather and elevation-adjusted forecast source (`1308 m`), exposing Open-Meteo's raw `apparent_temperature` (which incorporates shortwave solar radiation) alongside `uv_index`, `shortwave_radiation`, cloud cover layers, and wildfire smoke / air quality data.

**Deliverables:**
- `pyproject.toml`: add `open_meteo*` to `[tool.setuptools.packages.find]`.
- `open_meteo/__init__.py`, `open_meteo/exceptions.py`, `open_meteo/models.py`, `open_meteo/client.py`:
  - `OpenMeteoClient(timeout=15.0, client=None, ...)` with `async with` lifecycle and bounded retry on 429/5xx.
  - All parsed models expose native UTC-aware `datetime` (and `date` for daily buckets) — no pre-serialized JSON strings or raw dicts passed out of the library.
  - `get_forecast(latitude, longitude, *, elevation_m=None, timezone="auto", models="best_match", forecast_days=7)`:
    - Requests Fahrenheit, mph, inches (`temperature_unit=fahrenheit`, `wind_speed_unit=mph`, `precipitation_unit=inch`).
    - Current & Hourly variables: `temperature_2m`, `apparent_temperature`, `relative_humidity_2m`, `dew_point_2m`, `wind_speed_10m`, `wind_gusts_10m`, `wind_direction_10m`, `precipitation`, `precipitation_probability`, `snowfall`, `snow_depth`, `freezing_level_height` (converted m -> ft in model helper), `cloud_cover`, `cloud_cover_low`, `cloud_cover_mid`, `cloud_cover_high`, `shortwave_radiation`, `direct_radiation`, `direct_normal_irradiance`, `uv_index`, `uv_index_clear_sky`, `wet_bulb_temperature_2m`, `weather_code`.
    - Daily variables: `temperature_2m_max`, `temperature_2m_min`, `apparent_temperature_max`, `apparent_temperature_min`, `precipitation_sum`, `snowfall_sum`, `precipitation_probability_max`, `wind_speed_10m_max`, `wind_gusts_10m_max`, `uv_index_max`, `uv_index_clear_sky_max`, `sunrise`, `sunset`, `weather_code`.
  - No custom feels-like formula yet — site sits in a full-sun clearing, so start with Open-Meteo's raw `apparent_temperature` and capture all solar/heat inputs (`uv_index`, `uv_index_clear_sky`, `shortwave_radiation`, `direct_radiation`, `direct_normal_irradiance`, `wet_bulb_temperature_2m`) for summer analysis (see Decision Log D5).
  - `get_air_quality(latitude, longitude, *, timezone="auto", forecast_days=3)`:
    - Calls `https://air-quality-api.open-meteo.com/v1/air-quality` for `us_aqi`, `pm2_5`, `pm10`, `ozone`, `dust` (current + hourly).
- `examples/fetch_open_meteo.py`: CLI script printing elevation-adjusted current/forecast summary, raw `apparent_temperature` vs. `temperature_2m`, UV index, freezing level (ft), and current AQI for Old Blewett Pass.

**Verification:**
- Mocked unit tests in `tests/test_open_meteo.py` covering `elevation` query param, freezing-level m -> ft conversion, hourly/daily parsing, air quality parsing, and HTTP error handling.
- If online: run `examples/fetch_open_meteo.py` and note in Decision Log which fields Open-Meteo's `elevation=1308` adjusts vs. leaves at MSL/model native (e.g., `freezing_level_height`, `uv_index`).

**Exit Criteria:** All tests pass; `implementation.md` updated; single commit on feature branch ready for review.

---

### Phase 3 — CWOP Local Surface Observation Client (`GW3895`) & Typed NWS Observations

**Goal:** Add typed `StationObservation` support to `weatherstation_nws/` and build a lean `cwop/` client for `GW3895` / `G3895` that checks live availability, reports clean `active`/`stale`/`offline` status, and degrades cleanly to Open-Meteo when offline.

**Deliverables:**
- `weatherstation_nws/`:
  - Add frozen `StationObservation` model with native UTC `datetime` timestamp, typed metric quantities from `weatherstation_units` (`temperature: Temperature`, `dewpoint: Temperature`, `wind_speed: Speed`, `wind_gust: Speed`, `barometric_pressure: Pressure`, `precip_last_hour: Length`), relative humidity, wind direction, text description, and QC flags (parsed explicitly via `from_optional(val, unitCode)`).
  - Return typed `StationObservation` from `get_latest_station_observation` / `get_station_observations(station_id, *, start=None, end=None, limit=None)` on `NWSClient` (do not leak raw JSON `dict`s out of the client API; update any callers/tests cleanly).
- `pyproject.toml`: add `cwop*` to `[tool.setuptools.packages.find]`.
- `cwop/__init__.py`, `cwop/exceptions.py`, `cwop/models.py`, `cwop/client.py`:
  - Normalized `SurfaceObservation` model using `weatherstation_units` (no unit suffixes): `station_id`, `provider` (`"nws_madis" | "aprs_fi"`), `status` (`"active" | "stale" | "offline"`), `observed_at: datetime | None` (UTC), `age_minutes`, `temperature: Temperature | None`, `dewpoint: Temperature | None`, `relative_humidity: float | None`, `wind_speed: Speed | None`, `wind_gust: Speed | None`, `wind_direction: float | None`, `wind_direction_cardinal: str | None`, `pressure: Pressure | None`, `precip_1h: Length | None`.
  - Providers:
    1. `NWSMadisProvider`: queries `api.weather.gov/stations/{station_id}/observations/latest` (and falls back to `/observations?limit=1` to check if a stale/historical reading exists when `/latest` is empty).
    2. `AprsFiProvider`: queries `https://api.aprs.fi/api/get?name={station_id}&what=wx&apikey={key}&format=json` when `APRS_FI_API_KEY` is set (parses explicit `aprs.fi` units via `Temperature.from_c`, `Speed.from_mps`, `Pressure.from_hpa`, `Length.from_mm`).
  - Staleness threshold (`stale_after_minutes=60`): returns structured `active`, `stale`, or `offline` result without raising on 404/empty station data.
- `examples/fetch_cwop.py`: CLI tool accepting `--station` (default `GW3895` / `G3895`) so it can also be tested live against any arbitrary active CWOP station.

**Live Discovery Check (Important for Phase 3 Agent):**
- First probe live whether `G3895` or `GW3895` returns a recent/stale observation on `api.weather.gov` (or `aprs.fi` if key present). Record the exact result in the Decision Log.
- If `GW3895` returns 404/empty, test the real wire format against a currently active WA CWOP station (or one supplied by the user) before finalizing mocked fixtures so parser assumptions are verified against real upstream payloads.

**Verification:**
- Mocked unit tests in `tests/test_nws_observations.py` and `tests/test_cwop.py` covering active NWS/MADIS, active `aprs.fi` + unit conversions, stale (>60 min), offline (404/empty), and NWS-to-`aprs.fi` provider fallback.

**Exit Criteria:** All tests pass; `implementation.md` updated; single commit on feature branch ready for review.

---

### Phase 4 — Aurora (NOAA SWPC) & Simplified Meteor Showers (`astronomy/`)

**Goal:** Build the `astronomy/` package focused on poorly publicized / short-notice night-sky opportunities: real-time & 3-day aurora conditions from NOAA SWPC, local darkness/moon windows via `astral`, and simplified major meteor showers — with clear documentation of known limitations. *(Eclipses intentionally excluded.)*

**Deliverables:**
- `pyproject.toml`:
  - Add `astral>=3.2` to `dependencies`.
  - Add `astronomy*` to `[tool.setuptools.packages.find]`.
- `astronomy/__init__.py`, `astronomy/exceptions.py`, `astronomy/models.py`, `astronomy/README.md`:
  - Typed frozen models with native UTC `datetime` / `date` fields (no JSON strings): `AuroraSnapshot`, `SolarWindSummary`, `KpForecastPoint`, `SunMoonWindow`, `MeteorShowerEvent`, `AstronomySnapshot`.
- `astronomy/swpc.py` (`SWPCClient`, async `httpx`):
  - Core free NOAA SWPC JSON endpoints (note: UAF Geophysical Institute has no public JSON API and itself builds on SWPC + OVATION):
    - `https://services.swpc.noaa.gov/json/planetary_k_index_1m.json` / `products/noaa-planetary-k-index.json`: latest observed Kp.
    - `https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json`: next 72h 3-hour Kp forecast + peak predicted Kp/G-scale.
    - `https://services.swpc.noaa.gov/products/noaa-scales.json` & `/products/alerts.json`: current/forecast NOAA G-scale and active geomagnetic watches/warnings.
  - **Best-effort sub-feeds with explicit error propagation** (must NOT silently swallow errors — record structured per-feed error details on `AuroraSnapshot.feed_errors` / `SourceStatus.sub_sources` so UIs render them visibly):
    - `https://services.swpc.noaa.gov/json/ovation_aurora_latest.json`: converts longitude `-120.68 -> 239` (`lon % 360`), extracts **overhead probability** (`lat=47, lon=239`) and **northern-horizon max probability** (`lat=48..52, lon=237..241`).
    - Real-time solar wind IMF `Bz` (nT) & speed (km/s) from SWPC RTSW JSON (`/json/rtsw/rtsw_mag_1m.json` & `rtsw_wind_1m.json`).
- `astronomy/celestial.py`:
  - Uses `astral` for Old Blewett Pass (`47.3482, -120.6734`, `1308 m`, `America/Los_Angeles`): sunrise, sunset, civil/nautical/astronomical dusk & dawn (explicit tonight `darkness_window`), moonrise, moonset, moon phase name, and moon illumination % (0–100%).
- `astronomy/events.py`:
  - Simplified embedded IMO / IAU MDC annual catalog of major Northern Hemisphere meteor showers (Quadrantids, Lyrids, Eta Aquariids, Southern Delta Aquariids, Perseids, Draconids, Orionids, Taurids, Leonids, Geminids, Ursids — IAU 3-letter code, active date range, peak month/day, nominal ZHR, best viewing note, and external reference link `details_url` e.g. IMO / MeteorShowerCal page so clients can link out without making automated API calls to small third-party sites).
  - Returns active and upcoming (next 14 days) showers with moon-interference rating (cloud-cover fusion happens in Phase 6).
- `astronomy/README.md`:
  - Explicitly tag current limitations so they can be improved later:
    - Meteor showers use fixed annual calendar dates rather than exact solar-longitude peak hours.
    - No per-hour radiant altitude / local horizon terrain masking yet (assumes major Northern Hemisphere showers are observable during dark hours at 47.35°N); UIs can link out via `details_url` for deeper detail.
    - No rare meteor outburst feeds, comets, or bright satellite/ISS pass predictions yet.
    - OVATION JSON (~1.5 MB) is best-effort; note bandwidth/caching tradeoff if cadence increases later.
- `examples/fetch_aurora_astro.py`: CLI script printing tonight's darkness window, moon phase, aurora metrics (plus any sub-feed errors), and active/upcoming meteor showers.

**Verification:**
- Mocked SWPC tests + date-pinned deterministic tests in `tests/test_astronomy.py`:
  - `lon % 360` grid indexing (`-120.68 -> 239`) and northern-horizon max aggregation.
  - Explicit error propagation when `ovation_aurora_latest.json` or RTSW solar wind endpoints fail (core Kp/G-scale still succeeds AND structured errors are returned for UI rendering).
  - Perseids (Aug 12) and Geminids (Dec 13) active/peak detection, `details_url` generation, and moon interference scoring.
  - Summer vs. winter twilight/darkness calculations at 47.35°N.

**Exit Criteria:** All tests pass; `astronomy/README.md` limitations documented; `implementation.md` updated; single commit on feature branch ready for review.

---

### Phase 5 — Unified Aggregator, `WeatherSnapshot` Schema + JSON Schema, Multi-Zone NWS & SNOTEL Fusion

**Goal:** Now that all core upstream modules exist with real models, define the concrete `WeatherSnapshot` Pydantic schema (+ exported JSON Schema), wire concurrent resilient aggregation across Open-Meteo, NWS (`WAZ523`/`WAZ048`), SNOTEL (with optional SQLite historical trends), CWOP, and Astronomy, and emit the deterministic static JSON file.

**Deliverables:**
- `weatherstation/schema.py`:
  - Concrete, versioned `WeatherSnapshot` (`schema_version = "1.0"`) built directly from the real outputs of Phases 1–4, with an explicit top-level `units` map (`CANONICAL_METRIC_UNITS`), an empty/typed `alerts.synthetic: list[SyntheticAlert]` hook ready for Phase 6, and `mountain_pass: MountainPassSection | None = None` ready for Phase 10.
  - **Pre-interpreted for lean clients:** `weather.json` MUST emit the already-resolved winning value + source attribution (`source`, `is_fallback`) for every prioritized metric (`current.temperature`, `current.snow_depth`, `current.rain`, `current.wind`, yesterday's min/max temp, primary forecast) so thin clients render directly without implementing priority or fallback logic.
  - Export script/helper generating `schema/weather_snapshot.schema.json` via `WeatherSnapshot.model_json_schema()` and test verifying the checked-in schema matches the models.
- `weatherstation/nws_fusion.py`:
  - Multi-zone NWS fusion strictly for `WAZ523` (PDT) and `WAZ048` (OTX):
    - Fetches alerts and zone forecasts per zone with **per-zone failure isolation** (if one zone returns 404/5xx on `/zones/forecast/{id}/forecast` or `/alerts/active`, record that zone's error in `source_status["nws"].sub_sources` and continue processing the other zone cleanly).
    - Deduplicates active alerts across both zones while preserving `zones: [...]` attribution.
    - Extracts snow-level (`<= 5000 ft`, highlighting `4500–5000 ft`) and snow-accumulation mentions from each zone independently (do not assume matching period names across PDT and OTX). **Important:** check live wording from *both* `WAZ523` (PDT) and `WAZ048` (OTX) so regexes handle phrasing differences across WFOs (e.g., `"snow level around 4500 to 5000 feet"`, `"above 4500 feet"`).
- `weatherstation/aggregator.py`:
  - Concurrently fetches Open-Meteo (+ Air Quality), NWS (`WAZ523` & `WAZ048`), SNOTEL (`352:WA:SNTL`), CWOP (`GW3895`), and Aurora/Astronomy via `asyncio.gather(..., return_exceptions=True)` with per-source timeouts.
  - **Source priority orders (see table above):** Apply per-metric priority chains for observed conditions — Current temp `CWOP → SNOTEL → [Open-Meteo]`, Snow depth `SNOTEL (cleaned hourly for active snowing) → [Open-Meteo]`, Rain `CWOP → SNOTEL → [Open-Meteo]` (ignoring CWOP rain in winter/snowpack due to delayed snowmelt in the gauge), Wind `CWOP → [Open-Meteo]`, Yesterday min/max temp `SNOTEL → [Open-Meteo]`. Falling back to `[Open-Meteo]` for observed metrics logs an error and records degraded status. Forecasts prefer `Open-Meteo` to start while preserving both `WAZ523`/`WAZ048` NWS forecasts for comparison; alerts are always the union of NWS (`WAZ523 ∪ WAZ048`) + synthetic alerts.
  - **SNOTEL integration:** supports `--snotel-duration daily|hourly` (default **`daily`** for lean Pi Zero 2 W performance). When `--snotel-db` is supplied, updates recent rows in SQLite and computes current snowpack (`snwd`, `wteq`, `tobs`, `tmax`, `tmin`, `prec`) + 24h/48h/72h deltas + **historical day-of-year comparison** (median/min/max/percentile); when omitted, runs statelessly over the recent window.
  - **JSON serialization boundary:** `weatherstation/` is the sole layer that converts native UTC `datetime` objects from all source packages into ISO-8601 UTC (`Z`) strings and emits deterministic static JSON.
  - **Partial-failure resilience (hard invariant):** **no partial failure may fail the overall snapshot build.** Any failing source or sub-feed records structured error details in `source_status[name]` / `sub_sources` (and optionally carries forward the last-known-good section from `--previous` marked `stale`) while all healthy sections publish normally. All timestamps in output are normalized to ISO-8601 UTC (`Z`).
- `weatherstation/collect.py` (CLI `python -m weatherstation.collect --out data/weather.json [--snotel-db blewett_snotel.sqlite] [--previous data/weather.json]`):
  - Emits deterministic, multi-line, statically ordered JSON via `weatherstation/formatting.py`.
  - Keep existing `examples/write_weather_snapshot.py` & `tests/test_snapshot.py` green.

**Verification:**
- Unit tests in `tests/test_nws_fusion.py` (PDT + OTX snow-level phrasing variants, border-zone alert deduplication) and `tests/test_aggregator.py` (full mocked aggregation, partial source outage, `--previous` stale carryover, SQLite historical comparison, byte-for-byte diff stability, JSON Schema drift check).

**Exit Criteria:** All tests pass; checked-in `schema/weather_snapshot.schema.json` matches models; `implementation.md` updated; single commit on feature branch ready for review.

---

### Phase 6 — Synthetic Alerts Engine (`weatherstation/alerts.py`)

**Goal:** Implement a pure, deterministic, thoroughly tested synthetic alert engine over `WeatherSnapshot` data and wire it into `weatherstation/aggregator.py`.

**Deliverables:**
- `weatherstation/alerts.py`:
  - Pure evaluation functions taking snapshot sections + `SiteConfig` and returning deterministically sorted `SyntheticAlert` objects (`id`, `category`, `severity: "info" | "advisory" | "watch" | "prime"`, `title`, `summary`, `valid_from_utc`, `valid_until_utc`, `metrics`):
    1. **Aurora Viewing Opportunity**: evaluates the next **2 nights** (`upcoming_darkness_windows[:2]`); fires when (real-time Kp >= 5 / OVATION local >= 15% / OVATION north-horizon >= 35% / G1+ storm / Bz <= -7 nT *during* darkness, OR forecasted `kp_forecast`/SWPC alerts overlap that night's darkness window) AND Open-Meteo hourly nighttime `cloud_cover <= 40%`. Escalates to `prime` on clear skies (`<= 20%`) + strong activity + manageable moon glare (`<= 50%`).
    2. **Meteor Shower Viewing Opportunity**: evaluates the next **2 nights** (`upcoming_darkness_windows[:2]`); fires during active peak window (peak overlaps that night's darkness window when `peak_utc` is available, otherwise ±2 days of peak; ZHR >= 20) when that night's Open-Meteo hourly cloud cover `<= 35%` and moon illumination `<= 50%` (skipping sharp peaks like Quadrantids that occur in daylight).
    3. **High-Elevation Solar / Heat Stress**: fires when Open-Meteo `apparent_temperature >= 32.2°C` (90°F) OR (`temperature >= 25.6°C` (78°F) AND `uv_index >= 8`). *(Remember `WeatherSnapshot` fields are pure metric: `°C`, `m`, `mm`.)*
    4. **Blewett Pass Snow Level / Accumulation**: fires when configured NWS zone forecast mentions snow level `<= config.snow_level_threshold_m` (`1524 m` / `5000 ft`) OR Open-Meteo `freezing_level_height <= config.snow_level_threshold_m` with measurable snowfall (`>= 25.4 mm` / `1 in` over 24h), enriched with SNOTEL 24h snow delta when SNOTEL is enabled.
    5. **Wildfire Smoke / Air Quality**: fires when Open-Meteo US AQI `>= 101` (or `pm2_5 >= 35.5 µg/m³`).
  - **Dark-hour forecast annotations** (kept separate from cloud cover, which is handled in the UI for forecasts): expose `upcoming_darkness_windows` (4 nights) on `AstronomySnapshot`/`AstronomySection`, `in_darkness` on `KpForecastItem`, and `peak_darkness_window` / `peak_occurs_in_darkness` on `MeteorShowerEvent`/`MeteorShowerItem` so multi-day planning filters out daytime peaks.
  - Wire `evaluate_synthetic_alerts(...)` into `weatherstation/aggregator.py`.
  - Document all alert thresholds in a single clear config/constants block so they are easy to tune from real-world pass experience.

**Verification:**
- Focused table-driven unit tests in `tests/test_alerts.py` testing every rule's trigger, escalation (`advisory` -> `prime`), non-trigger boundaries (e.g., high Kp but 90% cloud cover -> no viewing alert; daylight hours -> no viewing alert; missing/degraded source -> safe no-op), and deterministic sorting.
- Update `VERIFICATION.md` with full end-to-end snapshot validation checks.

**Exit Criteria:** All tests pass; `implementation.md` updated; single commit on feature branch ready for review.

---

### Phase 7 — Raspberry Pi Hourly Runner, Diff-Friendly Git Publisher & Automation

**Goal:** Build the overlap-safe Raspberry Pi collection & GitHub publishing workflow, starting at an **hourly** cadence so diffs and Git history stay clean while guaranteeing clear liveness.

**Deliverables:**
- `weatherstation/publish.py` (CLI `python -m weatherstation.publish`):
  - Exclusive non-blocking file lock (`fcntl.flock`) to prevent overlapping runs.
  - Runs `collect` (with optional `--snotel-db` for historical comparisons) and performs an **atomic file write** (temp file in target directory -> `os.replace`).
  - **Hourly commit strategy:** publishes on every hourly run (with clean multi-line deterministic JSON diffs; optional `--skip-if-unchanged` flag available if cadence is later increased to 15 min with an hourly heartbeat).
  - **Clean Git publishing** (`--git-repo-dir`, `--branch`, `--remote`, `--push`, `--dry-run`):
    - Stages only the target static JSON file (e.g., `weather.json`) inside the **dedicated public site+data GitHub repo** (which also hosts the static web client on GitHub Pages so `weather.json` is fetched same-origin with zero CORS issues).
    - Commits with concise timestamp/summary message and pushes with safe `git pull --rebase` retry on non-fast-forward.
    - Partial upstream API failures MUST NOT block writing/publishing the snapshot — degraded sources publish with their `source_status` errors intact.
- `deploy/`:
  - `deploy/weatherstation-collect.service` & `deploy/weatherstation-collect.timer` (`systemd` **hourly** timer with `RandomizedDelaySec=20`, `Persistent=true`, plus commented 15-min override line).
  - `deploy/crontab.example` (hourly cron alternative).
  - `deploy/.env.example` (documents `NWS_USER_AGENT`, `WEATHERSTATION_CONFIG_PATH=sites/old_blewett_pass.json`, `SNOTEL_DB_PATH`, `SNOTEL_DURATION=daily`, `WEATHER_OUTPUT_PATH`, `WEATHER_GIT_REPO_DIR`).
  - `deploy/RASPBERRY_PI.md`: concise setup guide tailored for **Raspberry Pi Zero 2 W** (64-bit Raspberry Pi OS for `pydantic-core` wheels, 512 MB RAM notes, Python/uv install, daily SNOTEL SQLite DB bootstrap, dedicated public GitHub repo + deploy key SSH config, systemd enablement, `journalctl` logs).

**Verification:**
- Unit tests in `tests/test_publish.py` using temporary git repos (`tmp_path` + bare remote): atomic write, minimal multi-line diff commit & push, optional `--skip-if-unchanged` behavior, lockfile contention, dry-run mode.

**Exit Criteria:** All tests pass; `implementation.md` updated; single commit on feature branch ready for review.

---

### Phase 8 — Pi-Local Forecast & Observation Verification Logging

**Goal:** Continuously archive issued forecasts from each source (`Open-Meteo`, NWS `WAZ523`, NWS `WAZ048`) alongside ground-truth observations (`CWOP`, `SNOTEL`) in a compact Pi-local SQLite database so after a few months we can quantitatively score accuracy per metric and choose the best forecast source for each kind.

**Deliverables:**
- `weatherstation/verification_log.py`:
  - Compact SQLite store (`forecast_verification.sqlite`, WAL mode, excluded from the public Git repo and `.gitignore`d) with two tables:
    1. `forecast_records`: `(issued_at_utc, valid_time_utc, lead_hours, source, metric, value, unit)` — records hourly/daily predictions from `open_meteo`, `nws:WAZ523`, and `nws:WAZ048` (temperatures, precip, snowfall, snow level, wind) in canonical metric units.
    2. `observation_records`: `(observed_at_utc, source, metric, value, unit)` — records ground-truth readings from `cwop` and `snotel` (temp, snow depth, SWE, precip, wind).
  - Best-effort hook in `weatherstation/publish.py` (`--verification-db` / `VERIFICATION_DB_PATH` in `deploy/.env.example`): appends forecast + observation records on each hourly run; any logging failure logs an error and never blocks publishing `weather.json`.
  - CLI scoring report (`python -m weatherstation.verification_log --db forecast_verification.sqlite [--days 90]`): joins forecasts against observations by `valid_time_utc` and prints bias, MAE, and sample count per `(metric, source, lead_bucket)` (e.g., 24h / 48h / 72h).

**Verification:**
- Unit tests in `tests/test_verification_log.py` using `tmp_path` SQLite DB: recording Open-Meteo + NWS forecasts and SNOTEL/CWOP observations, deduplication/idempotency, lead-time bucketing, bias/MAE scoring accuracy, and publish-resilience when logging fails.

**Exit Criteria:** All tests pass; `implementation.md` updated; single commit on feature branch ready for review.

---

### Phase 9 — Thin Static Web Client (GitHub Pages Dashboard)

**Goal:** Deliver a fast, zero-build static webpage that reads the pre-interpreted, pure-metric published static JSON file directly and presents Old Blewett Pass weather, snowpack (+ historical comparison), border alerts, and night-sky opportunities cleanly on desktop and mobile.

**Deliverables:**
- `web/index.html`, `web/styles.css`, `web/app.js`:
  - Pure HTML5 + CSS + vanilla ES module JS (no Node/npm build step; copied/deployed directly into the **dedicated public site+data GitHub Pages repo** alongside `weather.json` so fetching `./weather.json` is same-origin with zero CORS issues).
  - Defaults to relative `./weather.json` with optional `?src=...` query param override (e.g., `?src=./sample_weather.json` for local dev).
  - Converts all ISO-8601 UTC (`Z`) timestamps from `weather.json` to `America/Los_Angeles` (or local browser timezone) via native `Intl.DateTimeFormat` for display.
  - Sections:
    1. **Active Alerts Banner**: Border NWS alerts (`WAZ523`/`WAZ048` chips) + **Synthetic Alerts** (Aurora, Meteor Showers, Solar/UV Heat, Snow Level, Smoke).
    2. **Current Conditions Card**: Renders the pre-interpreted `current.*` fields (temperature, apparent temperature, snow depth, rain, wind, yesterday min/max) with `source` / `is_fallback` badges and UV index, CWOP `cwop_status` badge (`active`/`stale`/`offline`, hidden if disabled), SNOTEL snow depth / SWE / 24h delta / water-year precip + **"vs. Historical" indicator** when present, and AQI/smoke badge when enabled.
    3. **Mountain Forecast & Snow Level**: NWS `WAZ523`/`WAZ048` snow-level (`4500–5000 ft` highlight) periods + Open-Meteo 48h hourly / 7-day elevation-adjusted breakdown (including freezing level in ft).
    4. **Aurora & Night Sky Panel**: Current Kp, 3-day dark-hour Kp forecast (filtering/de-emphasizing daytime bins via `in_darkness` and `upcoming_darkness_windows`), OVATION local & northern-horizon % (showing inline degraded/error notice if OVATION or `Bz` failed), optional IMF `Bz`, tonight's darkness window, moon phase/illumination, active/upcoming meteor showers (highlighting `peak_occurs_in_darkness` / `peak_darkness_window` and external link-outs `details_url`), with cloud cover overlaid from the forecast UI.
    5. **Source Health Footer**: Last updated timestamp (relative age + local time, flagging stale if >75 min old on hourly cadence) and per-source + sub-feed status/error details.
- `web/sample_weather.json`: realistic sample snapshot validated against `WeatherSnapshot`.
- `tests/test_web_fixture.py`: validates `web/sample_weather.json` against `weatherstation.schema.WeatherSnapshot`.

**Verification:**
- `pytest -v` passes including `tests/test_web_fixture.py`.
- Serve `web/` locally and verify clean rendering with zero console errors against `web/sample_weather.json`.
- Update `README.md` and `VERIFICATION.md` with end-to-end architecture and client instructions.

**Exit Criteria:** All tests pass; core goals from `project.md` satisfied end-to-end; `implementation.md` updated; single commit on feature branch ready for review.

---

### Phase 10 — Blewett Pass Alerts (WSDOT) & NWAC Avalanche Conditions *(Final Enhancement)*

**Goal:** Add Blewett Pass road/traction/closure alerts (WSDOT) and regional avalanche danger (NWAC) on top of the working end-to-end system without duplicating primary weather sources, wiring them into the aggregator, synthetic alerts, schema, and static web dashboard.

**Deliverables:**
- `pyproject.toml`: add `mountain_conditions*` to `[tool.setuptools.packages.find]`.
- `mountain_conditions/__init__.py`, `mountain_conditions/models.py`:
  - `PassCondition` (pass name, elevation ft, road surface condition, northbound/southbound restriction text, normalized restriction severity `none | traction_advised | traction_required | chains_required | closed`, `updated_at: datetime | None` UTC — drives pass travel alerts, **not** primary weather).
  - `AvalancheForecast` (zone name, `published_at` / `expires_at` UTC `datetime`, danger ratings for `alpine`, `treeline`, `below_treeline`, `travel_advice`, `bottom_line`, `off_season` flag, link).
- `mountain_conditions/wsdot.py`:
  - Queries `https://api.wsdot.wa.gov/traveler/api/mountainpasses/{AccessCode}?format=json` when `WSDOT_ACCESS_CODE` is configured, selects Blewett Pass US-97 (`MountainPassID == 11` or name match `"Blewett"`). Returns `disabled` cleanly if unconfigured.
- `mountain_conditions/nwac.py`:
  - Queries `https://api.avalanche.org/v2/public/products/map-layer` (free, no key), selects NWAC *East Slopes Central Cascades* zone, handles summer off-season cleanly.
- End-to-end wiring:
  - Integrate into `weatherstation/aggregator.py` (`mountain_pass` section), regenerate `schema/weather_snapshot.schema.json`, add `WSDOT_ACCESS_CODE` to `deploy/.env.example`.
  - Add **Blewett Pass Road / Travel Restriction Alert** rule to `weatherstation/alerts.py`.
  - Add Blewett Pass restriction pill & optional avalanche card to `web/app.js` and `web/sample_weather.json`.
- `examples/fetch_mountain_conditions.py`.

**Verification:**
- Mocked unit tests in `tests/test_mountain_conditions.py` (winter NWAC, summer off-season NWAC, WSDOT Blewett Pass parsing, missing-key disabled state, Blewett Pass synthetic alert rule) + `tests/test_web_fixture.py` + JSON Schema check.

**Exit Criteria:** All tests pass; `implementation.md` marked complete; single commit on feature branch ready for review.

---

## Decision Log & Open Questions

Record architectural choices, API discoveries, and requirement changes here as phases progress.

| ID | Date | Topic | Decision / Current Status |
| --- | --- | --- | --- |
| D1 | 2026-12-26 | NWS Zone List & Coordinates | **Locked:** Stay strictly within `project.md` — coordinates `47.3482, -120.6734` (`4290 ft` / `1308 m`) and NWS zones **`WAZ523` (PDT) and `WAZ048` (OTX)** only. Legacy zone IDs in `examples/write_weather_snapshot.py` (`WAZ522`, `WAZ696`) are retired/superseded. |
| D2 | 2026-12-26 | Schema Definition Format | **Locked:** Use **Pydantic v2** models + auto-exported **JSON Schema** (`schema/weather_snapshot.schema.json`) rather than Protobuf or Thrift. Scope concrete `WeatherSnapshot` fields in Phase 5 after Phases 2–4 confirm real upstream payloads. |
| D3 | 2026-12-26 | Update Cadence & Git Publishing | **Locked:** Start at **hourly** runs/commits (~24 commits/day) and revisit 15-minute cadence later if needed. Publish `weather.json` to **`eiderman/blewett_weather`** (`git@github.com:eiderman/blewett_weather.git`, local clone `~/blewett_weather`), which also hosts the static web client on GitHub Pages — keeps hourly commits out of the source repo and makes `./weather.json` same-origin (no CORS issues). |
| D4 | 2026-12-26 | Diff-Friendly Static Format, JSON Ownership & UTC Convention | **Locked:** Pretty-printed JSON (`indent=2`, deterministic key order, sorted arrays, rounded floats, trailing newline) is **owned exclusively by `weatherstation/`**. Source libraries parse upstream payloads once into typed Python objects with native UTC-aware `datetime` / `date` fields (never returning raw JSON dicts or pre-serialized JSON timestamp strings); `weatherstation/` serializes timestamps to ISO-8601 UTC (`...Z`) when emitting `weather.json`. Use stdlib `zoneinfo.ZoneInfo("America/Los_Angeles")` for DST-aware Pacific conversions (and native `Intl.DateTimeFormat` in the web client); never hand-roll timezone/DST math. SNOTEL timestamps (no offset, fixed PST year-round with no DST) attach `datetime.timezone(timedelta(hours=-8))` and convert to UTC in `snotel/client.py`. |
| D5 | 2026-12-26 | Solar/Heat Telemetry & CWOP | **Updated by D12:** Per-metric current-weather priority is now governed by D12 (`CWOP → SNOTEL → [Open-Meteo]`, etc.). Because the site sits in a full-sun clearing, retain Open-Meteo's raw `apparent_temperature` (includes shortwave solar radiation) and full solar/heat telemetry (`uv_index`, `uv_index_clear_sky`, `shortwave_radiation`, `direct_radiation`, `direct_normal_irradiance`, `wet_bulb_temperature_2m`) for future summer analysis rather than writing a custom formula now. `cwop/` (`GW3895`/`G3895`) probes for any recent/stale point first; if offline, test live wire format against an active WA CWOP station before finalizing mocks. |
| D6 | 2026-12-26 | Aurora & Astronomical Scope | **Updated by D14:** Skip eclipses (well-publicized years ahead). Focus on short-notice **NOAA SWPC aurora** (core: `Kp`, `noaa-scales`, `alerts`; best-effort with explicit error propagation into `SourceStatus.sub_sources` for `ovation_aurora_latest.json` and RTSW `Bz`/speed so UIs render any sub-feed errors visibly) + IMO/IAU MDC **meteor showers** with optional 30-day cached refresh from `meteorshowercal.com/api/v1/showers` (no per-run live fetches) and external link-out URLs + `astral` twilight/moon windows. Tag all simplifications explicitly in `astronomy/README.md`. |
| D7 | 2026-12-26 | SNOTEL SQLite, Daily Default & Pi Zero 2 W | **Locked:** Target hardware is **Raspberry Pi Zero 2 W** (64-bit OS, 512 MB RAM). Support both **`DAILY` and `HOURLY`** SNOTEL storage/summaries optionally, defaulting to **`DAILY`** for this project so the historical SQLite DB stays tiny and fast while still providing day-of-year historical medians/percentiles (and stateless mode works when no DB is attached). |
| D8 | 2026-12-26 | Partial-Failure Invariant & Pass Alerts | **Locked:** **Partial failures must never abort the overall collection or publishing process** — every source, NWS zone (`WAZ523`/`WAZ048`), and sub-feed is isolated with structured error propagation for UIs. Defer WSDOT Blewett Pass road/traction/closure alerts (not primary weather) and NWAC avalanche danger to **Phase 10 (final enhancement)**. |
| D9 | 2026-12-26 | Phase 1 Architecture & Live SNOTEL Verification | **Source libraries own parsing into typed Python objects (`datetime` in UTC, plain dataclasses) — JSON serialization is owned exclusively by `weatherstation/`.** `snotel/client.py` is the single parsing boundary for NRCS fixed-PST (`UTC-8`, no DST) timestamps (`parse_snotel_timestamp`), so `SnotelObservation`, SQLite storage, watermarks, and `SnotelSummary` (`SnotelSQLiteStore.get_summary` / `summarize_observations` / `summarize_snotel_live` in `snotel/sync.py`, no separate `summary.py`) all share one UTC timestamp pipeline. `SnotelSummary` includes `tmax_f`/`tmin_f` (for yesterday's min/max temp with SNOTEL high in priority order), filters NRCS `S`/`R` QC flags by default in both `null_outliers` and summaries, and prefers scrubbed midnight (`00:00 PST`) readings in `HOURLY` historical comparisons. `NWSClient` retries HTTP 429 (honoring numeric `Retry-After` capped at 10s), 5xx, and `httpx.TransportError`. Verified: `32 passed` offline + live `DAILY` backfill for `352:WA:SNTL` (`16,629` rows, `1980-09-23`..`2026-12-26`, `14.2 MB`, `16s`; only 18 temp outliers across 46 years, 0 snow/SWE outliers). |
| D10 | 2026-12-26 | Phase 2 Live Open-Meteo Units & Elevation Override Findings | Live verification against `api.open-meteo.com/v1/forecast` and `air-quality-api.open-meteo.com/v1/air-quality` confirmed all 23 current/hourly variables, 14 daily variables, and 5 air quality variables are accepted. **Critical unit quirk:** when `precipitation_unit=inch` is requested, Open-Meteo returns `snowfall`/`snowfall_sum` in `inch` AND switches both `freezing_level_height` and `snow_depth` to **`ft`** (not `m`). **Elevation override (`elevation=1308` vs. default DEM `1300 m` and `2000 m`):** adjusts `temperature_2m`, `apparent_temperature`, `dew_point_2m`, `wet_bulb_temperature_2m`, `relative_humidity_2m`, `wind_speed_10m`, `snow_depth`, and `freezing_level_height` (via downscaling/grid selection), while leaving `uv_index`, `uv_index_clear_sky`, and `daily.uv_index_max` unadjusted at model-native values. |
| D11 | 2026-12-26 | Central Metric Typed Unit Library (`weatherstation_units`) | **Locked:** Standardize all internal models and published `weather.json` on **pure metric** (`°C`, `m`, `mm`, `m/s`, `hPa`, `W/m²`, `µg/m³`), with an explicit `units` metadata map (`CANONICAL_METRIC_UNITS`) published in `weather.json` so clients know exact units without mixed-unit conversions. Added zero-dependency `weatherstation_units/` (`Temperature`, `Length`, `Speed`, `Pressure`) enforcing explicit input units at every API boundary (`from_unit`/`from_optional`) and eliminating unit-suffixed field names (`_f`, `_in`, `_mph`, etc.) across `open_meteo/`, `snotel/sync.py`, `weatherstation/config.py`, and `weatherstation_nws/models.py`. `open_meteo/` now requests native metric (`celsius`, `ms`, `mm`) directly while still parsing `*_units` defensively. |
| D12 | 2026-12-26 | Source Priority Orders, Pre-Interpreted JSON & Pi Forecast Logging | **Locked:** Documented explicit per-metric source priority chains (`Current Temp: CWOP → SNOTEL → [Open-Meteo]`, `Snow Depth: SNOTEL cleaned hourly → [Open-Meteo]`, `Rain: CWOP (skip in winter/snowpack due to melt-out) → SNOTEL → [Open-Meteo]`, `Wind: CWOP → [Open-Meteo]`, `Forecasts: Open-Meteo to start, compared vs. NWS zones`, `Alerts: union`). Bracketed `[Open-Meteo]` fallbacks for observed current metrics must log an error/degraded status. Published `weather.json` is **pre-interpreted for priority** (emitting the resolved winning value + `source` / `is_fallback` per metric) so thin clients stay lean. Added `past_days` (`0..92`) support to `OpenMeteoClient.get_forecast(...)` and split Pi-local forecast & observation verification logging into its own dedicated **Phase 8** (bumping Web Client to Phase 9 and WSDOT/NWAC to Phase 10). |
| D13 | 2026-12-26 | Phase 3 Live NWS/MADIS CWOP Discovery (`G3895`, `C4887`, `D9695`) & Trimming Standalone `cwop/` | Live probe against `api.weather.gov` confirmed: `/stations/G3895` returns HTTP 200 (`GW3895 LIBERTY`), `/stations/G3895/observations/latest` returns HTTP 404, and `/stations/G3895/observations?limit=1` returns HTTP 200 with `features: []`. Active nearby WA CWOP stations (`provider: "APRSWXNET"`) are served directly by NWS/MADIS using `wmoUnit:degC`, `wmoUnit:km_h-1`, `wmoUnit:Pa`, `wmoUnit:m`, `wmoUnit:mm`, and `wmoUnit:percent` (e.g., `C4887` / `CW4887 Trout Lake`). Some CWOP stations (e.g., `D9695`) return HTTP 200 with all-`null` values (`qualityControl: "Z"`), which `fetch_cwop_observation` treats as `offline`. Because NWS/MADIS already serves CWOP stations natively, trimmed the standalone `cwop/` top-level package and `aprs.fi` provider in favor of a lightweight helper in `weatherstation/cwop.py`; recorded `aprs.fi` under TODO to revisit once `GW3895` is back online. |
| D14 | 2026-12-27 | Phase 4 Live NOAA SWPC, `astral` & Monthly Meteor Cache Findings (`astronomy/`) | Live probe against `services.swpc.noaa.gov` confirmed `noaa-planetary-k-index.json` and `noaa-planetary-k-index-forecast.json` now return lists of JSON objects (not header-row arrays); `SWPCClient` supports both formats defensively. RTSW feeds (`rtsw_mag_1m.json` ~1.7 MB, `rtsw_wind_1m.json` ~3.0 MB) are sorted newest-first and include both `active: true` (primary spacecraft, e.g. `SOLAR1`) and `active: false` (`ACE`) rows; `parse_solar_wind` prefers the newest `active: true` row. `ovation_aurora_latest.json` (~0.9 MB, 65,160 points) is scanned in a single pass without building a grid dict. Any sub-feed failure (`ovation`, `rtsw_mag`, `rtsw_wind`, etc.) is surfaced in `AuroraSnapshot.feed_errors` rather than swallowed. Near the summer solstice at 47.35°N, `astral.sun.dusk(..., depression=18)` wraps past midnight; `compute_sun_moon` resolves tonight's continuous `DarknessWindow` across midnight (`start < end`) with fallback from astronomical → nautical → civil twilight. For meteor showers, `load_meteor_shower_catalog` supports an optional local disk cache refreshed at most once every 30 days from `meteorshowercal.com/api/v1/showers` (CC BY 4.0, polite monthly cadence, no per-run fetches) with automatic fallback to stale cache or the embedded catalog. `MeteorShowerEvent` exposes exact `peak_utc` (via `solar_longitude_to_utc`), `peak_duration_hours` (e.g. `6h` for Quadrantids, `24h` for Perseids/Geminids), and `peak_overlaps_darkness` so Phase 6 alerts can skip sharp peaks that occur in daylight. |
| D15 | 2026-12-27 | Phase 5 Live Multi-Zone NWS (`WAZ523`/`WAZ048`) & Unified Aggregator Verification | Live smoke check of `python -m weatherstation.collect` against Open-Meteo (forecast + AQ), NWS (`WAZ523` PDT + `WAZ048` OTX + `G3895`), SNOTEL (`352:WA:SNTL`), and NOAA SWPC confirmed all healthy endpoints parse cleanly into `WeatherSnapshot` v1.0. **NWS zone forecast discoveries:** `/zones/forecast/{id}/forecast` emits `properties.updated` rather than `properties.updateTime` (updated `Forecast.from_api` to accept either); PDT (`WAZ523`) and OTX (`WAZ048`) use different period names (`"Today"` vs. `"Rest Of Today"`) and qualitative accumulation phrasing (`"Light snow accumulations."`), both handled in `weatherstation/nws_fusion.py`. **SNOTEL hourly/daily split & freshness:** `_fetch_snotel_bundle` fetches a stateless 3-day `HOURLY` window with in-memory ultrasonic spike rejection + 3-hour trailing median smoothing (`clean_hourly_series` in `snotel/sync.py`) for live current snow depth, temp (`tobs`, gated on `<= 60 min` freshness), `precip_today`, and 24h/48h/72h deltas, while keeping `DAILY` (SQLite DB or live) for yesterday's `TMIN`/`TMAX`, `precip_yesterday`, `water_year_precip`, historical day-of-year stats, and fallback for snow depth/daily totals if hourly fails. When a configured primary sensor (e.g., CWOP `G3895`) is unavailable, an `ERROR` is logged about the unavailable primary sensor and healthy `source_status["open_meteo"]` remains `ok`. Local `sun_moon` and `meteor_showers` are preserved even if all NOAA SWPC feeds are unreachable. Verified `86 passed` offline including `schema/weather_snapshot.schema.json` drift check. |
| D16 | 2026-12-27 | Location-Driven Config File & Optional Sources | **Locked:** Collection is driven by a location config JSON file (e.g. `sites/old_blewett_pass.json` via `--config` / `WEATHERSTATION_CONFIG_PATH`) so the aggregator works for any location worldwide without hardcoding Old Blewett Pass. Only **Open-Meteo** is required; `elevation_m` override is optional (when `None`, Open-Meteo uses its default DEM elevation for the coordinates); worldwide/derivable sources (air quality, astronomy, aurora) are enabled by default (with opt-out flags `enable_air_quality`, `enable_astronomy`, `enable_aurora`), while US/local station sources (NWS zones `nws_alert_zones`/`nws_snow_zones`, `snotel_triplet`, `cwop_station_id`/`madis_station_id`) are optional and skipped cleanly (`status="disabled"`) when unset. When no higher-priority local sensor is configured for a metric, Open-Meteo is treated as the primary configured source (`is_fallback=False`, no error log). Verified `86 passed` offline. |
| D17 | 2026-12-27 | Phase 6 Synthetic Alerts Engine (`weatherstation/alerts.py`) & Dark-Hour Forecast Filtering | Implemented 5 pure, deterministic alert rules with centralized `AlertThresholds` (canonical metric units) and deterministic severity/category/id sorting (`prime` → `watch` → `advisory` → `info`): (1) **Aurora** checks the next 2 nights (`upcoming_darkness_windows[:2]`), requiring real-time activity (`Kp >= 5`, OVATION overhead `>= 15%` / north `>= 35%`, `G1+`, or `Bz <= -7 nT`) *during* darkness OR forecasted `kp_forecast`/SWPC alerts overlapping that night's darkness window, gated on Open-Meteo hourly nighttime cloud cover `<= 40%` (escalates to `prime` on `<= 20%` clouds + strong activity + moon `<= 50%`); (2) **Meteor Showers** check the next 2 nights, requiring `ZHR >= 20`, nighttime clouds `<= 35%`, moon `<= 50%`, and peak overlap with that night's darkness window (skipping sharp daylight peaks like Quadrantids; `±2 days` fallback when `peak_utc` absent; escalates to `prime` on `ZHR >= 60`, clouds `<= 20%`, moon `<= 25%`); (3) **High-Elevation Solar/Heat** fires on `apparent_temperature >= 32.2°C` or (`temperature >= 25.6°C` and `uv_index >= 8`), escalating to `watch`; (4) **Snow Level/Accumulation** fires on near-term (first 4 periods) NWS zone snow level `<= config.snow_level_threshold_m` or Open-Meteo 24h snowfall `>= 25.4 mm` with freezing level `<= threshold`, enriched with SNOTEL 24h snow-depth delta and site name; (5) **Wildfire Smoke / AQ** fires on `us_aqi >= 101` or `pm2_5 >= 35.5 µg/m³`, escalating to `watch`. For multi-day forecast planning without cloud-cover coupling, added `upcoming_darkness_windows` (4 nights) to `AstronomySnapshot`/`AstronomySection`, `in_darkness` on `KpForecastItem`, and `peak_darkness_window`/`peak_occurs_in_darkness` on `MeteorShowerEvent`/`MeteorShowerItem` (plus updated `schema/weather_snapshot.schema.json`). Verified `135 passed` offline; live API smoke check skipped offline in sandbox. |
| D18 | 2026-12-27 | Phase 7 Raspberry Pi Runner, Git Publisher & Deployment Artifacts | Implemented `weatherstation/publish.py` as an overlap-safe CLI (`python -m weatherstation.publish`, kept out of `weatherstation/__init__.py` like `collect.py` to avoid `runpy` import warnings). Uses non-blocking `fcntl.flock` (CLI exits `75` / `EX_TEMPFAIL` on lock contention, configured as `SuccessExitStatus=75` in `systemd`), atomic temp-file + `fsync` + `0o644` + `os.replace` writes, and defaults `--previous` to existing `--out` for automatic stale carryover. Hourly runs publish every run; `--skip-if-unchanged` compares snapshots ignoring volatile `generated_at_utc`/`fetched_at_utc` fields while respecting `--heartbeat-minutes` (default `60`). Git publishing stages and commits only the target JSON file (`git commit --only -- <relpath>`) and retries non-fast-forward pushes once via `git pull --rebase --autostash` (aborting cleanly on conflict). Added `deploy/.env` to `.gitignore`. Verified `145 passed` offline (`tests/test_publish.py` uses temp bare remotes & clones); live push/API smoke check skipped offline in sandbox. |
| D19 | 2026-12-27 | Phase 8 Pi-Local Forecast & Observation Verification Logging (`weatherstation/verification_log.py`) | Implemented append-only WAL-mode SQLite store (`forecast_records`, `observation_records`) with zero primary-key or secondary indexes on the Pi to minimize SD write amplification and storage overhead (indexes can be added offline after exporting the DB to a faster machine); kept out of `weatherstation/__init__.py` to avoid `runpy` warnings. Logs Open-Meteo hourly/daily and NWS zone (`nws:WAZ523`, `nws:WAZ048`) forecasts in canonical metric units alongside CWOP and SNOTEL ground-truth observations (never modeled Open-Meteo fallbacks). Scoring deduplicates forecasts and observations at read time so repeated writes never skew bias, MAE, or sample count. Daily metrics (`temperature_max`, `temperature_min`, `precipitation_daily`, `snowfall_daily`, `wind_speed_max`) anchor to `YYYY-MM-DDT00:00:00Z` with exact-timestamp matching and 24h-stepped lead times; sub-daily metrics match within a configurable tolerance (default `30 min`), preferring `cwop` over `snotel` when both sensors report at the same valid time. Wired best-effort `--verification-db` / `VERIFICATION_DB_PATH` hook into `weatherstation/publish.py` (skipped on `--dry-run`, catches and logs all errors without blocking `weather.json` publish). Verified `159 passed` offline. |
| D20 | 2026-12-27 | Remove Snow Level Synthetic Alert | Removed `evaluate_snow_level_alert` from `weatherstation/alerts.py` (and dead `snowpack`/`config` params from `evaluate_synthetic_alerts`). Snow levels and snowfall accumulation remain forecast items (`forecast.nws_zones.*.periods` and `forecast.open_meteo_hourly`/`daily`) rather than synthetic alerts. |
| D21 | 2026-12-27 | Phase 9 Static Dashboard (`eiderman/blewett_weather`) & Schema Refinements | Added `SyntheticAlert.tone` (`"hazard" | "opportunity"`, tagging aurora/meteor alerts as `"opportunity"` for green/blue styling) and `astronomy.upcoming_lunar_times` (3 local days of UTC moonrise/moonset via `astral` so the 48h meteogram renders all moonrise/moonset markers). Built the zero-build dashboard directly in `~/blewett_weather` (`eiderman/blewett_weather`) with 9 simplified antique-engraved weather tiles (`480×360` JPEGs) + SVG fallbacks for the remaining 10 tiles (deferred due to temporary image-generation 429 quota limit). Verified `151 passed` offline. |
| D22 | 2026-12-28 | Module Reuse Boundaries & Architecture Simplification | Clarified which modules justify separate domain models vs. speaking canonical `WeatherSnapshot` types directly: **`weatherstation_nws`** (standalone NWS client, keeps its own models/retry loop), **`weatherstation_units`** (shared zero-dep unit library), **`sources/snotel`** (maintains a shared SQLite archive for other consumers; `sources.snotel.update_db` defaults to `false` for read-only collection and is enabled explicitly in `sites/old_blewett_pass.json` to keep the DB incrementally updated without overwhelming NRCS), and **`sources/astronomy`** (reusable `swpc.py` NOAA SWPC client + `events.py` solar-longitude meteor peak solver). **`sources/open_meteo`** hardcodes this app's exact variable set and has no standalone justification, so its parallel model/converter layer is collapsed directly into canonical schema + observation inputs. |

---

## TODO / Future Revisit

- **`aprs.fi` CWOP fallback (`GW3895`):** Revisit adding an `aprs.fi` fallback provider (`APRS_FI_API_KEY`) once local CWOP station `GW3895` / `G3895` comes back online, if NWS/MADIS lags, drops packets, or emits all-`null` (`qualityControl: "Z"`) observations for it.
- **NWS structured snowfall:** NWS `/gridpoints` does not work for this location (which is why we aggregate from `WAZ523`/`WAZ048` zone prose). Revisit whether any additional NWS snowfall parsing/source is needed after evaluating Open-Meteo snowfall accuracy via Phase 8 verification logs.
