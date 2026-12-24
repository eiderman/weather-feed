# Verification Instructions

Use this checklist in a clean session to verify the current WeatherStation NWS client and examples.

## 1. Environment

- Open a terminal at the repo root:
  - `c:\Users\iamei\Projects\WeatherStation`
- Use this Python interpreter:
  - `C:/Users/iamei/anaconda3/python.exe`

## 2. Install Package (Editable)

```powershell
& 'C:/Users/iamei/anaconda3/python.exe' -m pip install -e .
```

Expected:
- Installation completes without errors.

## 3. Run Unit Tests

```powershell
& 'C:/Users/iamei/anaconda3/python.exe' -m pytest
```

Expected:
- All tests pass.
- Current baseline: `8 passed`.

## 4. Run Real-API Examples

### Zone forecast + alerts

```powershell
& 'C:/Users/iamei/anaconda3/python.exe' examples/fetch_zone_forecast.py
```

Expected:
- Prints zone `WAZ522`.
- Prints office URL ending with `/PDT`.
- Prints forecast periods.
- Prints active alert count for `WAZ522`.

### Point forecast + alerts

```powershell
& 'C:/Users/iamei/anaconda3/python.exe' examples/fetch_point_forecast.py
```

Expected:
- Prints point for `lat=47.35563332176082`, `lon=-120.68000793457033`.
- Prints grid, location, forecast, hourly forecast.
- Prints active alert count near point.

### Fire zone behavior

```powershell
& 'C:/Users/iamei/anaconda3/python.exe' examples/fetch_fire_zone_forecast.py
```

Expected:
- Prints zone `WAZ696` with type `fire`.
- Forecast may be unavailable (NWS currently returns 404 for `/zones/fire/WAZ696/forecast`), and script should handle this gracefully.
- Prints active alert count for `WAZ696`.

## 5. Generate Snapshot JSON

```powershell
& 'C:/Users/iamei/anaconda3/python.exe' examples/write_weather_snapshot.py --out weather_snapshot.json
```

Expected:
- Prints: `Wrote weather_snapshot.json`
- File `weather_snapshot.json` exists and includes keys:
  - `generated_at_utc`
  - `alerts_by_zone`
  - `point_forecast`

## 5a. Machine-Check Snapshot Structure

Run this exact validation command:

```powershell
@'
import json
from pathlib import Path

p = Path("weather_snapshot.json")
assert p.exists(), "weather_snapshot.json was not created"

data = json.loads(p.read_text(encoding="utf-8"))

# Top-level keys
for k in ["generated_at_utc", "alerts_by_zone", "point_forecast"]:
    assert k in data, f"Missing top-level key: {k}"

# Alerts zone coverage
for z in ["WAZ696", "WAZ522", "WAZ048"]:
    assert z in data["alerts_by_zone"], f"Missing alerts zone: {z}"
    assert isinstance(data["alerts_by_zone"][z], list), f"alerts_by_zone[{z}] must be list"

pf = data["point_forecast"]
for k in ["latitude", "longitude", "grid_id", "forecast_periods", "hourly_periods", "zone_context"]:
    assert k in pf, f"Missing point_forecast key: {k}"
assert isinstance(pf["forecast_periods"], list) and pf["forecast_periods"], "forecast_periods must be non-empty list"
assert isinstance(pf["hourly_periods"], list), "hourly_periods must be list"

required_period_keys = {
    "name",
    "start_time",
    "end_time",
    "temperature_f",
    "zone_match_found",
    "zone_snow_level_feet_mentions",
    "zone_snow_accumulation_mentions",
    "zone_wind_sustained_speed_mph_values",
    "zone_wind_gust_speed_mph_values",
    "zone_wind_directions",
    "zone_wind_descriptions",
    "zone_detailed_forecast",
    "alert_events",
}
for i, period in enumerate(pf["forecast_periods"]):
    missing = required_period_keys - set(period.keys())
    assert not missing, f"forecast_periods[{i}] missing keys: {sorted(missing)}"
    assert isinstance(period["temperature_f"], (int, float)) or period["temperature_f"] is None
    assert isinstance(period["zone_wind_directions"], list)
    assert isinstance(period["zone_wind_descriptions"], list)
    assert isinstance(period["alert_events"], list)

print("Snapshot structure checks passed.")
'@ | & 'C:/Users/iamei/anaconda3/python.exe' -
```

Expected:
- Prints: `Snapshot structure checks passed.`

## 5b. Machine-Check Parsing Rules

Run this command to verify core parsing logic (independent of changing live weather values):

```powershell
@'
import json
from pathlib import Path

data = json.loads(Path("weather_snapshot.json").read_text(encoding="utf-8"))
periods = data["point_forecast"]["forecast_periods"]

# 1) Temperatures are normalized to Fahrenheit key only.
for i, p in enumerate(periods):
    assert "temperature_f" in p, f"temperature_f missing in period {i}"
    assert "temperature" not in p and "temperature_unit" not in p, f"old temp keys found in period {i}"

# 2) Wind directions use short compass forms when present.
allowed = {"N","NNE","NE","ENE","E","ESE","SE","SSE","S","SSW","SW","WSW","W","WNW","NW","NNW"}
for i, p in enumerate(periods):
    for d in p["zone_wind_directions"]:
        assert d in allowed, f"Invalid direction '{d}' in period {i}"

# 3) alert_events is deduped.
for i, p in enumerate(periods):
    events = p["alert_events"]
    assert len(events) == len(set(events)), f"Duplicate alert_events in period {i}"

print("Snapshot parsing-rule checks passed.")
'@ | & 'C:/Users/iamei/anaconda3/python.exe' -
```

Expected:
- Prints: `Snapshot parsing-rule checks passed.`

## 6. Quick Cache Sanity Check (Optional)

Re-run either example command twice:

```powershell
& 'C:/Users/iamei/anaconda3/python.exe' examples/fetch_point_forecast.py
& 'C:/Users/iamei/anaconda3/python.exe' examples/fetch_point_forecast.py
```

Expected:
- Both runs succeed.
- No behavioral regression from cached GET responses.

## Notes

- Live NWS data changes over time, so forecast text and alert counts can differ between runs.
- If any command fails, capture:
  - Full command
  - Full traceback/output
  - Timestamp and local timezone
