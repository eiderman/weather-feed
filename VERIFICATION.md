# Verification Checklist

A short, repeatable pass to confirm WeatherStation's offline suite, live API adapters, multi-site publisher, and standalone NWS client still behave.

## 1. Offline Unit Tests & Schema Drift

```bash
uv run --offline --isolated --with-editable . --with pytest pytest -v
```

Every test should pass, including `tests/test_aggregator.py::test_checked_in_json_schema_matches_model`.

## 2. Single-Site Live Collection

NWS insists on a contact `User-Agent` (and responds with HTTP 403 if you forget):

```bash
export WEATHERSTATION_SOURCES__NWS__USER_AGENT="(WeatherStation-Verify, you@example.com)"

uv run --isolated --with-editable . weatherstation collect \
  --config sites/old_blewett_pass.json \
  --out /tmp/weather_verify.json
```

### Validate Snapshot & Schema

```bash
uv run --offline --isolated --with-editable . python - <<'PY'
import json
from pathlib import Path
from weatherstation.schema import WeatherSnapshot, build_json_schema

raw = json.loads(Path("/tmp/weather_verify.json").read_text(encoding="utf-8"))
snap = WeatherSnapshot.model_validate(raw)

assert snap.schema_version == "1.0"
assert snap.meta.generated_at_utc.endswith("Z")
assert snap.units["temperature"] == "°C"
assert snap.units["snow_depth"] == "m"
assert snap.units["precipitation"] == "mm"
assert snap.units["wind_speed"] == "m/s"

for source in ("open_meteo", "nws", "snotel", "cwop", "astronomy"):
    assert source in snap.source_status, f"Missing source_status[{source}]"

rank = {"prime": 0, "warning": 1, "watch": 2, "advisory": 3, "info": 4}
keys = [(rank[a.severity], a.category, a.id) for a in snap.alerts.synthetic]
assert keys == sorted(keys), f"Synthetic alerts not deterministically sorted: {keys}"

checked_in_schema = json.loads(Path("schema/weather_snapshot.schema.json").read_text(encoding="utf-8"))
assert checked_in_schema == build_json_schema(), "schema/weather_snapshot.schema.json drifted from model"

print(
    f"Single-site OK: generated_at={snap.meta.generated_at_utc}, "
    f"nws_alerts={len(snap.alerts.nws)}, synthetic_alerts={len(snap.alerts.synthetic)}"
)
PY
```

## 3. Multi-Site Local-Only Publish & NWS Lat/Lon Lookup

```bash
uv run --isolated --with-editable . weatherstation publish \
  --config-dir sites \
  --output-dir /tmp/weather_multi_verify \
  --no-git
```

Confirm:
- `/tmp/weather_multi_verify/` contains `example.json`, `old_blewett_pass.json`, `seattle.json`, and `index.json`.
- `seattle.json` auto-resolved its NWS forecast zone from lat/lon (e.g. `WAZ315`) and populated `forecast.nws_zones`.
- `index.json` lists all three sites sorted by `id`.

## 4. SNOTEL SQLite Sync (Optional)

```bash
uv run --isolated --with-editable . weatherstation snotel-sync \
  --config sites/old_blewett_pass.json \
  --db /tmp/snotel_verify.sqlite \
  --mode replace \
  --clean-outliers
```

Should backfill `DAILY` history for `352:WA:SNTL` and print outlier counts without choking on unsupported NRCS columns.

## 5. Standalone `weatherstation_nws` Examples (Optional)

```bash
uv run --isolated --with-editable . python examples/fetch_zone_forecast.py
uv run --isolated --with-editable . python examples/fetch_point_forecast.py
uv run --isolated --with-editable . python examples/fetch_fire_zone_forecast.py
```

Zone and point scripts should print live periods and alert counts; fire zone `WAZ696` often returns HTTP 404 on `/forecast` and should fail gracefully.
