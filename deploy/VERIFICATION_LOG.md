# Forecast Verification Archive & Analysis Guide

Weather forecasts love to sound confident; ground-truth sensors keep them honest. When `WEATHERSTATION_PUBLISH__VERIFICATION_DB_PATH` (or `publish.verification_db_path`) is set, every `weatherstation publish` run appends issued forecasts and real sensor readings to a Pi-local SQLite WAL database (`forecast_verification.sqlite`, excluded from Git).

## Append-Only Pi Design

On a Raspberry Pi Zero 2 W, the database is deliberately **append-only with zero indexes** (`sqlite_master` holds no primary-key or secondary B-tree indexes):

- Every insert is a cheap sequential `rowid` append, keeping SD wear and memory use tiny.
- Hourly runs will naturally repeat unchanged daily sensor readings. The scoring CLI deduplicates at read time so repeated rows never pad sample counts or skew bias.
- Once the file grows large, copy it to a workstation before running heavy ad-hoc SQL.

---

## SQLite Schema

Every number is stored in canonical metric (`°C`, `m`, `mm`, `m/s`) and every timestamp is UTC ISO-8601 (`...Z`). Older databases without `site_id` are migrated in place on first write.

### `forecast_records`

```sql
CREATE TABLE forecast_records (
    issued_at_utc  TEXT NOT NULL, -- Snapshot time (Open-Meteo) or zone updated_at_utc (NWS)
    valid_time_utc TEXT NOT NULL, -- Target valid time (hourly: exact hour; daily: YYYY-MM-DDT00:00:00Z)
    lead_hours     REAL NOT NULL, -- Hours from issue to valid time (daily uses 24h steps: 0, 24, 48, ...)
    source         TEXT NOT NULL, -- 'open_meteo', 'nws:WAZ522', 'nws:WAZ048', ...
    metric         TEXT NOT NULL, -- Canonical metric name (see table below)
    value          REAL NOT NULL, -- Forecast value in canonical metric units
    unit           TEXT NOT NULL, -- '°C', 'm', 'mm', or 'm/s'
    site_id        TEXT NOT NULL DEFAULT '' -- Site slug (e.g. 'old_blewett_pass', 'seattle')
);
```

### `observation_records`

Only physical sensors (`cwop` and `snotel`) land here—never modeled Open-Meteo fallbacks.

```sql
CREATE TABLE observation_records (
    observed_at_utc TEXT NOT NULL, -- Sensor observation time (daily SNOTEL extremes: YYYY-MM-DDT00:00:00Z)
    source          TEXT NOT NULL, -- 'cwop' or 'snotel'
    metric          TEXT NOT NULL, -- Canonical metric name (see table below)
    value           REAL NOT NULL, -- Observed value in canonical metric units
    unit            TEXT NOT NULL, -- '°C', 'm', 'mm', or 'm/s'
    site_id         TEXT NOT NULL DEFAULT '' -- Site slug
);
```

### Metrics & Sources

| Metric | Unit | Granularity | Forecast Sources | Observation Sources |
| --- | --- | --- | --- | --- |
| `temperature` | `°C` | Hourly / instant | `open_meteo` | `cwop`, `snotel` |
| `temperature_max` | `°C` | Daily (`T00:00:00Z`) | `open_meteo`, `nws:<zone>` | `snotel` (yesterday) |
| `temperature_min` | `°C` | Daily (`T00:00:00Z`) | `open_meteo`, `nws:<zone>` | `snotel` (yesterday) |
| `precipitation` | `mm` | Hourly / instant | `open_meteo` | `cwop` |
| `precipitation_daily` | `mm` | Daily (`T00:00:00Z`) | `open_meteo` | `snotel` (yesterday) |
| `snowfall` | `mm` | Hourly / period | `open_meteo`, `nws:<zone>` | — *(compare vs. SNOTEL SWE/depth deltas)* |
| `snowfall_daily` | `mm` | Daily (`T00:00:00Z`) | `open_meteo` | — |
| `snow_depth` | `m` | Hourly / instant | `open_meteo` | `snotel` |
| `swe` | `mm` | Instant | — | `snotel` |
| `freezing_level_height` | `m` | Hourly | `open_meteo` | — |
| `snow_level_min` | `m` | NWS period (`T00:00:00Z` day / `T12:00:00Z` night) | `nws:<zone>` | — |
| `wind_speed` | `m/s` | Hourly / instant | `open_meteo` | `cwop` |
| `wind_gusts` | `m/s` | Hourly / instant | `open_meteo` | `cwop` |
| `wind_speed_max` | `m/s` | Daily (`T00:00:00Z`) | `open_meteo`, `nws:<zone>` | — |
| `precip_accum`, `water_year_precip`, `precip_today` | `mm` | Instant | — | `snotel` |

---

## Step 1: Export a Clean Copy from the Pi

WAL mode means `cp` can catch a database mid-sentence. Use `sqlite3 .backup` instead:

```bash
# On the Pi
sqlite3 "$HOME/weatherstation-data/forecast_verification.sqlite" \
  ".backup /tmp/forecast_verification_export.sqlite"

# From your workstation
scp "$USER@<pi-host>:/tmp/forecast_verification_export.sqlite" ./forecast_verification.sqlite
```

---

## Step 2: Score with the CLI

```bash
# 90-day scorecard across all metrics, sources, and lead buckets (0-24h, 24-48h, 48-72h, 72h+)
weatherstation verify --db forecast_verification.sqlite --days 90

# Filter to one site in a multi-site DB
weatherstation verify --db forecast_verification.sqlite --days 90 --site old_blewett_pass

# Compare Open-Meteo vs. NWS zones on daily highs
weatherstation verify --db forecast_verification.sqlite --days 90 --metric temperature_max

# Score hourly temperature against SNOTEL specifically (default prefers CWOP when both report)
weatherstation verify \
  --db forecast_verification.sqlite \
  --days 90 \
  --metric temperature \
  --obs-source snotel

# All-time JSON export for plotting
weatherstation verify --db forecast_verification.sqlite --days 0 --json > scores.json
```

### Reading the Numbers

- **Bias (`mean(forecast - observed)`)**: Systematic lean. `+1.5 °C` means the model ran 1.5 °C warm; `-1.5 °C` means it ran cold.
- **MAE (`mean(|forecast - observed|)`)**: Typical miss regardless of direction. Rank sources by MAE first, then inspect Bias for elevation or downscaling drift.
- **N**: Paired `(forecast, observation)` count. Give it **30–60 days** across a few storms before demoting a forecast source.
- **Matching**: Daily metrics require exact `valid_time_utc == observed_at_utc`. Sub-daily metrics pair with the nearest reading inside `--tolerance-minutes` (default `30`), favoring `cwop` over `snotel` when both exist.

---

## Step 3: Ad-Hoc SQL on a Workstation

The CLI scans in one pass and needs no indexes. If you plan to run repeated custom SQL joins on an exported copy (never on the Pi), temporary indexes help:

```sql
CREATE INDEX IF NOT EXISTS idx_forecast_site_metric_source_valid
    ON forecast_records (site_id, metric, source, valid_time_utc);

CREATE INDEX IF NOT EXISTS idx_observation_site_metric_time
    ON observation_records (site_id, metric, observed_at_utc);
```

### Example: Daily High Accuracy by Source & Lead Bucket

```sql
WITH dedup_f AS (
    SELECT site_id, issued_at_utc, valid_time_utc, lead_hours, source, metric, value
    FROM forecast_records
    WHERE metric = 'temperature_max'
    GROUP BY site_id, issued_at_utc, valid_time_utc, source, metric
),
dedup_o AS (
    SELECT site_id, observed_at_utc, source, metric, value
    FROM observation_records
    WHERE metric = 'temperature_max' AND source = 'snotel'
    GROUP BY site_id, observed_at_utc, source, metric
)
SELECT
    f.site_id,
    f.source,
    CASE
        WHEN f.lead_hours <= 24 THEN '0-24h'
        WHEN f.lead_hours <= 48 THEN '24-48h'
        WHEN f.lead_hours <= 72 THEN '48-72h'
        ELSE '72h+'
    END AS lead_bucket,
    COUNT(*) AS n,
    ROUND(AVG(f.value - o.value), 2) AS bias_c,
    ROUND(AVG(ABS(f.value - o.value)), 2) AS mae_c
FROM dedup_f f
JOIN dedup_o o
  ON o.site_id = f.site_id AND o.observed_at_utc = f.valid_time_utc
GROUP BY f.site_id, f.source, lead_bucket
ORDER BY f.site_id, lead_bucket, mae_c ASC;
```
