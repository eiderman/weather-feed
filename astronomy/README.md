# `astronomy` Package

Async NOAA SWPC aurora/space-weather client (`swpc.py`), local darkness/moon calculations via `astral` (`celestial.py`), and an offline IMO / IAU MDC major Northern Hemisphere meteor shower catalog (`events.py`).

All timestamps exposed by this package are native UTC-aware `datetime` objects (and `date` for calendar dates). JSON serialization is owned by `weatherstation/`.

## Current Limitations & Future Improvements

The following simplifications are intentional for Phase 4 and tagged here so they can be refined later:

- **Solar-longitude peak dates with monthly cached catalog refresh:** `METEOR_SHOWER_CATALOG` computes each year's peak date from the shower's solar longitude (`solar_longitude_to_utc`) rather than a fixed month/day. When `meteor_cache_path` is supplied to `load_meteor_shower_catalog` / `fetch_astronomy_snapshot`, the catalog refreshes from `https://meteorshowercal.com/api/v1/showers` (CC BY 4.0) at most once every 30 days (configurable via `meteor_cache_max_age_days`) and falls back seamlessly to stale cache or the embedded catalog on any error.
- **No per-hour radiant altitude or local terrain masking:** Active showers assume Northern Hemisphere visibility during local dark hours at ~47.35°N without computing hourly radiant elevation or Blewett Pass ridge/horizon obstructions. Each `MeteorShowerEvent` includes an external `details_url` so UIs can link out for deeper observing details.
- **No rare outbursts, comets, satellites, or eclipses:** Rare meteor outbursts, bright comets, ISS/satellite passes, and solar/lunar eclipses (well-publicized years ahead) are intentionally excluded.
- **Best-effort large SWPC JSON payloads (Pi Zero 2 W budget):**
  - `ovation_aurora_latest.json` is ~0.9–1.5 MB (`65,160` grid cells) and is parsed in a single linear pass without allocating a grid lookup dict.
  - `rtsw_mag_1m.json` (~1.7 MB) and `rtsw_wind_1m.json` (~3.0 MB) contain 24h of 1-minute cadence data.
  - All three are best-effort sub-feeds: failures are never silently swallowed and are surfaced in `AuroraSnapshot.feed_errors` for UI display. If collection cadence is later increased from hourly to 15 minutes on the Raspberry Pi Zero 2 W, consider caching or skipping OVATION/RTSW on intermediate runs to reduce bandwidth and peak RAM.
- **Moon illumination approximation:** `moon_illumination_from_phase` approximates illuminated percentage from `astral.moon.phase` (28-day cycle) via a cosine phase curve, which is accurate within a few percent for night-sky glare scoring.
