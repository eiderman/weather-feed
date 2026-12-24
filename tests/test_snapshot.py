import importlib.util
from pathlib import Path


def _load_snapshot_module():
    script_path = Path(__file__).resolve().parent.parent / "examples" / "write_weather_snapshot.py"
    spec = importlib.util.spec_from_file_location("write_weather_snapshot", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_enrich_point_period_unmatched_includes_zone_keys() -> None:
    snap = _load_snapshot_module()
    base = {
        "name": "Wednesday",
        "start_time": "2026-12-30T06:00:00-08:00",
        "end_time": "2026-12-30T18:00:00-08:00",
        "temperature_f": 28.0,
    }
    enriched = snap._enrich_point_period_with_zone(base, None)
    assert enriched["zone_match_found"] is False
    for key in (
        "zone_snow_level_feet_mentions",
        "zone_snow_accumulation_mentions",
        "zone_wind_sustained_speed_mph_values",
        "zone_wind_gust_speed_mph_values",
        "zone_wind_directions",
        "zone_wind_descriptions",
    ):
        assert enriched[key] == []
    assert enriched["zone_detailed_forecast"] is None
