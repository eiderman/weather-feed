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


def test_build_snapshot_does_not_fallback_by_index(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    snap = _load_snapshot_module()

    zone_forecast = SimpleNamespace(
        periods=[
            SimpleNamespace(
                name="Sunday",
                start_time="2026-12-27T06:00:00-08:00",
                end_time="2026-12-27T18:00:00-08:00",
                temperature=30,
                temperature_unit="F",
                wind_speed="10 mph",
                wind_direction="W",
                short_forecast="Snow",
                detailed_forecast="Snow level 4000 feet. New snow accumulation of 2 inches.",
            )
        ]
    )
    point_forecast = SimpleNamespace(
        periods=[
            SimpleNamespace(
                name="Saturday",
                start_time="2026-12-26T06:00:00-08:00",
                end_time="2026-12-26T18:00:00-08:00",
                temperature=35,
                temperature_unit="F",
                wind_speed="5 mph",
                wind_direction="N",
                short_forecast="Sunny",
                detailed_forecast="Sunny.",
            ),
            SimpleNamespace(
                name="Sunday",
                start_time="2026-12-27T06:00:00-08:00",
                end_time="2026-12-27T18:00:00-08:00",
                temperature=30,
                temperature_unit="F",
                wind_speed="10 mph",
                wind_direction="W",
                short_forecast="Snow",
                detailed_forecast="Snow.",
            ),
        ]
    )

    class _FakeZone:
        id = "WAZ522"
        forecast_offices = ["https://api.weather.gov/offices/PDT"]

        async def fetch_forecast(self, client):
            return zone_forecast

    class _FakePoint:
        city = "Cashmere"
        state = "WA"
        grid_id = "OTX"
        grid_x = 34
        grid_y = 94

        async def fetch_forecast(self, client):
            return point_forecast

        async def fetch_hourly_forecast(self, client):
            return SimpleNamespace(periods=[])

    class _FakeClient:
        def __init__(self, user_agent: str) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get_active_alerts(self, *, zone: str):
            return []

        async def get_zone(self, zone_type: str, zone_id: str):
            return _FakeZone()

        async def get_point(self, lat: float, lon: float):
            return _FakePoint()

    monkeypatch.setattr(snap, "NWSClient", _FakeClient)
    result = asyncio.run(snap.build_snapshot("(test, test@example.com)"))
    sat, sun = result["point_forecast"]["forecast_periods"]
    assert sat["name"] == "Saturday"
    assert sat["zone_match_found"] is False
    assert sat["zone_snow_level_feet_mentions"] == []
    assert sun["name"] == "Sunday"
    assert sun["zone_match_found"] is True
    assert sun["zone_snow_level_feet_mentions"] == [4000]
