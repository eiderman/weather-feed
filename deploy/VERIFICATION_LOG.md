# Forecast Verification Archive & Analysis Guide

When `VERIFICATION_DB_PATH` (or `--verification-db`) is configured on `weatherstation.publish`, each run appends issued forecasts and ground-truth observations to a Pi-local SQLite database (`forecast_verification.sqlite`, WAL mode, excluded from Git).

## Append-Only Pi Design

On the Raspberry Pi Zero 2 W, the database is intentionally **append-only with zero indexes** (`sqlite_master` contains no primary-key or secondary B-tree indexes):

- Every write is a sequential `rowid` append with minimal SD card write amplification and disk overhead.
- Because the tables are append-only, consecutive hourly runs will append repeated observation rows when a sensor (such as daily SNOTEL) has not changed yet. The built-in scoring CLI deduplicates at read time so repeated rows never skew bias, MAE, or sample counts.
- Never run heavy ad-hoc SQL queries directly on the Pi if the file grows large; export a consistent copy to a workstation and add indexes there.

---

## SQLite Schema

All numeric values are stored in canonical metric units (`°C`, `m`, `mm`, `m/s`) and all timestamps are ISO-8601 UTC (`...Z`).

### `forecast_records`

```sql
CREATE TABLE forecast_records (
    issued_at_utc  TEXT NOT NULL, -- Snapshot generation time (Open-Meteo) or zone updated_at_utc (NWS)
    valid_time_utc TEXT NOT NULL, -- Target valid timestamp (hourly: exact hour; daily: YYYY-MM-DDT00:00:00Z)
    lead_hours     REAL NOT NULL, -- Hours from issue to valid time (daily metrics use 24h steps: 0, 24, 48, ...)
    source         TEXT NOT NULL, -- 'open_meteo', 'nws:WAZ523', 'nws:WAZ048', ...
    metric         TEXT NOT NULL, -- Canonical metric name (see table below)
    value          REAL NOT NULL, -- Forecast value in canonical metric units
    unit           TEXT NOT NULL  -- '°C', 'm', 'mm', or 'm/s'
);
```

### `observation_records`

Only actual ground-truth sensor readings (`cwop` and `snotel`) are recorded—never modeled `[Open-Meteo]` fallbacks.

```sql
CREATE TABLE observation_records (
    observed_at_utc TEXT NOT NULL, -- Sensor observation time (daily SNOTEL extremes: YYYY-MM-DDT00:00:00Z)
    source          TEXT NOT NULL, -- 'cwop' or 'snotel'
    metric          TEXT NOT NULL, -- Canonical metric name (see table below)
    value           REAL NOT NULL, -- Observed value in canonical metric units
    unit            TEXT NOT NULL  -- '°C', 'm', 'mm', or 'm/s'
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

## Step 1: Export a Consistent Copy from the Pi

Because the Pi uses WAL mode, take a safe online backup with `sqlite3` rather than copying raw files while a run might be writing:

```bash
# On the Pi
sqlite3 "$HOME/weatherstation-data/forecast_verification.sqlite" \
  ".backup /tmp/forecast_verification_export.sqlite"

# From your workstation
scp "$USER@<pi-host>:/tmp/forecast_verification_export.sqlite" ./forecast_verification.sqlite
```

---

## Step 2: Run the Built-In Scoring CLI

```bash
# 90-day summary across all metrics, sources, and lead buckets (0-24h, 24-48h, 48-72h, 72h+)
python -m weatherstation.verification_log --db forecast_verification.sqlite --days 90

# Compare Open-Meteo vs. NWS WAZ523 / WAZ048 on daily high temperature
python -m weatherstation.verification_log \
  --db forecast_verification.sqlite \
  --days 90 \
  --metric temperature_max

# Score hourly temperature specifically against SNOTEL (default prefers CWOP when both exist)
python -m weatherstation.verification_log \
  --db forecast_verification.sqlite \
  --days 90 \
  --metric temperature \
  --obs-source snotel

# All-time JSON export for notebooks / plotting
python -m weatherstation.verification_log \
  --db forecast_verification.sqlite \
  --days 0 \
  --json > scores.json
```

### Interpreting the Metrics

- **Bias (`mean(forecast - observed)`)**: Systematic error. `+1.5 °C` means the forecast ran 1.5 °C warmer than the sensor; `-1.5 °C` means it ran colder.
- **MAE (`mean(|forecast - observed|)`)**: Typical error magnitude regardless of sign. Use MAE as the primary ranking metric when choosing the best source per metric/lead bucket, and Bias to spot elevation or downscaling offsets.
- **N (sample count)**: Number of paired `(forecast, observation)` points. Wait for at least **30–60 days** (ideally across multiple weather regimes/storms) before switching primary forecast sources.
- **Timestamp matching**: Daily metrics require an exact `valid_time_utc == observed_at_utc` match. Sub-daily metrics match the closest observation within `--tolerance-minutes` (default `30`), preferring `cwop` over `snotel` if both sensors report for the same hour.

---

## Step 3: Ad-Hoc SQL & Optional Temporary Indexes on Your Workstation

Adding secondary indexes is **not required**—the built-in scoring CLI scans in a single pass, and unindexed SQLite queries over a few months of data are already fast on a workstation. If you are running many iterative ad-hoc SQL joins on an exported copy (never on the Pi), adding temporary secondary indexes can speed them up:

```sql
-- Optional: speeds up repeated ad-hoc joins on an exported copy; safe to drop afterward
CREATE INDEX IF NOT EXISTS idx_forecast_metric_source_valid
    ON forecast_records (metric, source, valid_time_utc);

CREATE INDEX IF NOT EXISTS idx_observation_metric_time
    ON observation_records (metric, observed_at_utc);
```

### Example: Compare Daily High Temperature Accuracy by Source & Lead Bucket

```sql
WITH dedup_f AS (
    SELECT issued_at_utc, valid_time_utc, lead_hours, source, metric, value
    FROM forecast_records
    WHERE metric = 'temperature_max'
    GROUP BY issued_at_utc, valid_time_utc, source, metric
),
dedup_o AS (
    SELECT observed_at_utc, source, metric, value
    FROM observation_records
    WHERE metric = 'temperature_max' AND source = 'snotel'
    GROUP BY observed_at_utc, source, metric
)
SELECT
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
  ON o.observed_at_utc = f.valid_time_utc
GROUP BY f.source, lead_bucket
ORDER BY lead_bucket, mae_c ASC;
```

### Example: Check Data Coverage & Date Span

```sql
SELECT 'forecasts' AS tbl, source, COUNT(*) AS raw_rows,
       MIN(valid_time_utc) AS first_valid, MAX(valid_time_utc) AS last_valid
FROM forecast_records
GROUP BY source
UNION ALL
SELECT 'observations' AS tbl, source, COUNT(*) AS raw_rows,
       MIN(observed_at_utc), MAX(observed_at_utc)
FROM observation_records
GROUP BY source;
```
