# Verification Instructions

Use this checklist in a clean session to verify the WeatherStation aggregator, multi-site publisher, synthetic alerts engine, and standalone NWS client.

## 1. Unit Tests & JSON Schema Drift Check (Offline)

```bash
uv run --offline --isolated --with-editable . --with pytest pytest -v
```

Expected:
- All tests pass (including `tests/test_alerts.py`, `tests/test_aggregator.py::test_checked_in_json_schema_matches_model`, `tests/test_publish.py`, and `tests/test_deploy_install.py`).

## 2. Single-Site Live Collection

Set your NWS contact header first:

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

## 3. Multi-Site Local-Only Publish & NWS Lat/Lon Auto-Discovery

```bash
uv run --isolated --with-editable . weatherstation publish \
  --config-dir sites \
  --output-dir /tmp/weather_multi_verify \
  --no-git
```

Expected:
- Writes `/tmp/weather_multi_verify/example.json`, `old_blewett_pass.json`, `seattle.json`, and `index.json`.
- `seattle.json` auto-discovers its NWS forecast zone from lat/lon (e.g. `WAZ315`) and populates `forecast.nws_zones`.
- `index.json` lists all 3 sites sorted by `id`.

## 4. SNOTEL SQLite Sync (Optional)

```bash
uv run --isolated --with-editable . weatherstation snotel-sync \
  --config sites/old_blewett_pass.json \
  --db /tmp/snotel_verify.sqlite \
  --mode replace \
  --clean-outliers
```

Expected:
- Backfills `DAILY` observations for `352:WA:SNTL` and prints outlier counts.

## 5. Standalone `weatherstation_nws` Examples (Optional)

```bash
uv run --isolated --with-editable . python examples/fetch_zone_forecast.py
uv run --isolated --with-editable . python examples/fetch_point_forecast.py
uv run --isolated --with-editable . python examples/fetch_fire_zone_forecast.py
```

Expected:
- Zone and point examples print live periods and active alert counts.
- Fire zone `WAZ696` handles HTTP 404 on `/zones/fire/WAZ696/forecast` gracefully.
