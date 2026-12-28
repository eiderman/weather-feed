from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from typing import Any

import httpx
import pytest

from weatherstation.sources.open_meteo import (
    CURRENT_AND_HOURLY_VARIABLES,
    DAILY_VARIABLES,
    OpenMeteoAPIError,
    OpenMeteoClient,
)
from weatherstation_units import Length


def _sample_metric_forecast_payload() -> dict[str, Any]:
    return {
        "latitude": 47.3482,
        "longitude": -120.6734,
        "elevation": 1308.0,
        "timezone": "America/Los_Angeles",
        "timezone_abbreviation": "PST",
        "utc_offset_seconds": -28800,
        "current_units": {
            "time": "iso8601",
            "interval": "seconds",
            "temperature_2m": "°C",
            "apparent_temperature": "°C",
            "dew_point_2m": "°C",
            "wet_bulb_temperature_2m": "°C",
            "wind_speed_10m": "m/s",
            "wind_gusts_10m": "m/s",
            "precipitation": "mm",
            "snowfall": "cm",
            "snow_depth": "m",
            "freezing_level_height": "m",
        },
        "current": {
            "time": "2026-12-26T12:15",
            "interval": 900,
            "temperature_2m": -0.5,
            "apparent_temperature": -4.0,
            "relative_humidity_2m": 78,
            "dew_point_2m": -3.8,
            "wind_speed_10m": 5.0,
            "wind_gusts_10m": 10.0,
            "wind_direction_10m": 275,
            "precipitation": 1.2,
            "precipitation_probability": 65,
            "snowfall": 1.5,
            "snow_depth": 0.85,
            "freezing_level_height": 1400.0,
            "cloud_cover": 82,
            "cloud_cover_low": 60,
            "cloud_cover_mid": 45,
            "cloud_cover_high": 20,
            "shortwave_radiation": 145.0,
            "direct_radiation": 52.0,
            "direct_normal_irradiance": 110.0,
            "uv_index": 1.4,
            "uv_index_clear_sky": 2.1,
            "wet_bulb_temperature_2m": -1.7,
            "weather_code": 73,
        },
        "hourly_units": {
            "time": "iso8601",
            "temperature_2m": "°C",
            "apparent_temperature": "°C",
            "dew_point_2m": "°C",
            "wet_bulb_temperature_2m": "°C",
            "wind_speed_10m": "m/s",
            "wind_gusts_10m": "m/s",
            "precipitation": "mm",
            "snowfall": "cm",
            "snow_depth": "m",
            "freezing_level_height": "m",
        },
        "hourly": {
            "time": ["2026-12-26T12:00", "2026-07-15T13:00"],
            "temperature_2m": [-0.6, 28.0],
            "apparent_temperature": [-4.4, 33.0],
            "relative_humidity_2m": [80, 28],
            "dew_point_2m": [-3.9, 7.8],
            "wind_speed_10m": [4.5, 2.9],
            "wind_gusts_10m": [9.0, 6.2],
            "wind_direction_10m": [270, 310],
            "precipitation": [1.3, 0.0],
            "precipitation_probability": [70, 5],
            "snowfall": [1.0, 0.0],
            "snow_depth": [0.85, 0.0],
            "freezing_level_height": [1350.0, 4200.0],
            "cloud_cover": [85, 10],
            "cloud_cover_low": [65, 0],
            "cloud_cover_mid": [40, 5],
            "cloud_cover_high": [15, 10],
            "shortwave_radiation": [130.0, 890.0],
            "direct_radiation": [45.0, 780.0],
            "direct_normal_irradiance": [100.0, 940.0],
            "uv_index": [1.2, 9.3],
            "uv_index_clear_sky": [2.0, 9.6],
            "wet_bulb_temperature_2m": [-1.9, 16.2],
            "weather_code": [73, 0],
        },
        "daily_units": {
            "time": "iso8601",
            "temperature_2m_max": "°C",
            "temperature_2m_min": "°C",
            "apparent_temperature_max": "°C",
            "apparent_temperature_min": "°C",
            "precipitation_sum": "mm",
            "snowfall_sum": "cm",
            "wind_speed_10m_max": "m/s",
            "wind_gusts_10m_max": "m/s",
        },
        "daily": {
            "time": ["2026-12-26", "2026-12-27"],
            "temperature_2m_max": [0.8, -1.7],
            "temperature_2m_min": [-6.0, -7.5],
            "apparent_temperature_max": [-2.8, -5.5],
            "apparent_temperature_min": [-10.3, -12.2],
            "precipitation_sum": [8.9, 3.0],
            "snowfall_sum": [8.5, 3.0],
            "precipitation_probability_max": [85, 50],
            "wind_speed_10m_max": [7.2, 5.4],
            "wind_gusts_10m_max": [13.9, 10.7],
            "uv_index_max": [1.8, 2.0],
            "uv_index_clear_sky_max": [2.2, 2.3],
            "sunrise": ["2026-12-26T07:53", "2026-12-27T07:53"],
            "sunset": ["2026-12-26T16:17", "2026-12-27T16:18"],
            "weather_code": [73, 71],
        },
    }


def _sample_air_quality_payload() -> dict[str, Any]:
    return {
        "latitude": 47.3482,
        "longitude": -120.6734,
        "elevation": 1308.0,
        "timezone": "America/Los_Angeles",
        "timezone_abbreviation": "PDT",
        "utc_offset_seconds": -25200,
        "current": {
            "time": "2026-08-15T14:00",
            "interval": 3600,
            "us_aqi": 132,
            "pm2_5": 48.2,
            "pm10": 62.5,
            "ozone": 94.0,
            "dust": 1.5,
        },
        "hourly": {
            "time": ["2026-08-15T14:00", "2026-08-15T15:00"],
            "us_aqi": [132, 118],
            "pm2_5": [48.2, 41.0],
            "pm10": [62.5, 54.0],
            "ozone": [94.0, 98.0],
            "dust": [1.5, 1.2],
        },
    }


def test_get_forecast_elevation_override_and_metric_parsing() -> None:
    captured_params: dict[str, str] = {}

    async def _run() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/forecast"
            captured_params.update(dict(request.url.params))
            return httpx.Response(200, json=_sample_metric_forecast_payload())

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as http_client:
            async with OpenMeteoClient(client=http_client) as client:
                forecast = await client.get_forecast(
                    47.3482,
                    -120.6734,
                    elevation=Length.from_m(1308),
                    forecast_days=7,
                )

        assert captured_params["elevation"] == "1308"
        assert captured_params["models"] == "best_match"
        assert captured_params["temperature_unit"] == "celsius"
        assert captured_params["wind_speed_unit"] == "ms"
        assert captured_params["precipitation_unit"] == "mm"
        assert captured_params["current"] == ",".join(CURRENT_AND_HOURLY_VARIABLES)
        assert captured_params["hourly"] == ",".join(CURRENT_AND_HOURLY_VARIABLES)
        assert captured_params["daily"] == ",".join(DAILY_VARIABLES)

        assert forecast.elevation is not None
        assert forecast.elevation.m == pytest.approx(1308.0)
        assert forecast.current is not None
        assert forecast.current.time == datetime(2026, 12, 26, 20, 15, tzinfo=timezone.utc)
        assert forecast.current.temperature is not None
        assert forecast.current.temperature.c == pytest.approx(-0.5)
        assert forecast.current.apparent_temperature is not None
        assert forecast.current.apparent_temperature.c == pytest.approx(-4.0)
        assert forecast.current.wind_speed is not None
        assert forecast.current.wind_speed.mps == pytest.approx(5.0)
        assert forecast.current.precipitation is not None
        assert forecast.current.precipitation.mm == pytest.approx(1.2)
        assert forecast.current.snowfall is not None
        assert forecast.current.snowfall.mm == pytest.approx(15.0)  # 1.5 cm -> 15 mm
        assert forecast.current.snow_depth is not None
        assert forecast.current.snow_depth.m == pytest.approx(0.85)
        assert forecast.current.freezing_level_height is not None
        assert forecast.current.freezing_level_height.m == pytest.approx(1400.0)
        assert forecast.current.uv_index == 1.4
        assert forecast.current.shortwave_radiation == 145.0
        assert forecast.current.weather_description == "Moderate snow fall"

        # Hourly: winter PST (-08:00) and summer PDT (-07:00) both converted to UTC via ZoneInfo
        assert len(forecast.hourly) == 2
        assert forecast.hourly[0].time == datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc)
        assert forecast.hourly[1].time == datetime(2026, 7, 15, 20, 0, tzinfo=timezone.utc)
        assert forecast.hourly[1].apparent_temperature is not None
        assert forecast.hourly[1].apparent_temperature.c == pytest.approx(33.0)
        assert forecast.hourly[1].uv_index == 9.3

        # Daily: native date + UTC sunrise/sunset
        assert len(forecast.daily) == 2
        assert forecast.daily[0].date == date(2026, 12, 26)
        assert forecast.daily[0].sunrise == datetime(2026, 12, 26, 15, 53, tzinfo=timezone.utc)
        assert forecast.daily[0].sunset == datetime(2026, 12, 27, 0, 17, tzinfo=timezone.utc)
        assert forecast.daily[0].snowfall_sum is not None
        assert forecast.daily[0].snowfall_sum.mm == pytest.approx(85.0)  # 8.5 cm -> 85 mm

    asyncio.run(_run())


def test_get_forecast_converts_mixed_or_imperial_payload_units_safely() -> None:
    payload = _sample_metric_forecast_payload()
    payload["current_units"].update(
        {
            "temperature_2m": "°F",
            "wind_speed_10m": "mp/h",
            "snow_depth": "ft",
            "freezing_level_height": "ft",
            "snowfall": "inch",
        }
    )
    payload["current"]["temperature_2m"] = 32.0
    payload["current"]["wind_speed_10m"] = 10.0
    payload["current"]["snow_depth"] = 2.0
    payload["current"]["freezing_level_height"] = 5000.0
    payload["current"]["snowfall"] = 1.0

    captured_params: dict[str, str] = {}

    async def _run() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            captured_params.update(dict(request.url.params))
            return httpx.Response(200, json=payload)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            async with OpenMeteoClient(client=http_client) as client:
                forecast = await client.get_forecast(47.3482, -120.6734)

        assert "elevation" not in captured_params
        assert "past_days" not in captured_params
        assert forecast.current is not None
        assert forecast.current.temperature is not None
        assert forecast.current.temperature.c == pytest.approx(0.0)
        assert forecast.current.wind_speed is not None
        assert forecast.current.wind_speed.mps == pytest.approx(4.4704)
        assert forecast.current.snow_depth is not None
        assert forecast.current.snow_depth.m == pytest.approx(0.6096)
        assert forecast.current.freezing_level_height is not None
        assert forecast.current.freezing_level_height.m == pytest.approx(1524.0)
        assert forecast.current.snowfall is not None
        assert forecast.current.snowfall.mm == pytest.approx(25.4)

    asyncio.run(_run())


def test_get_forecast_past_days_param_and_validation() -> None:
    captured_params: dict[str, str] = {}

    async def _run() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            captured_params.update(dict(request.url.params))
            return httpx.Response(200, json=_sample_metric_forecast_payload())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            async with OpenMeteoClient(client=http_client) as client:
                await client.get_forecast(47.3482, -120.6734, elevation=1308, past_days=14)
                with pytest.raises(ValueError):
                    await client.get_forecast(47.3482, -120.6734, past_days=-1)
                with pytest.raises(ValueError):
                    await client.get_forecast(47.3482, -120.6734, past_days=93)

        assert captured_params["past_days"] == "14"

    asyncio.run(_run())


def test_get_air_quality_parsing() -> None:
    captured_params: dict[str, str] = {}

    async def _run() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/air-quality"
            captured_params.update(dict(request.url.params))
            return httpx.Response(200, json=_sample_air_quality_payload())

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as http_client:
            async with OpenMeteoClient(client=http_client) as client:
                aq = await client.get_air_quality(47.3482, -120.6734, forecast_days=3)

        assert captured_params["forecast_days"] == "3"
        assert aq.elevation is not None
        assert aq.elevation.m == pytest.approx(1308.0)
        assert aq.current is not None
        # PDT = UTC-7 -> 14:00 local = 21:00 UTC
        assert aq.current.time == datetime(2026, 8, 15, 21, 0, tzinfo=timezone.utc)
        assert aq.current.us_aqi == 132.0
        assert aq.current.pm2_5 == 48.2
        assert aq.current.pm10 == 62.5
        assert aq.current.ozone == 94.0
        assert aq.current.dust == 1.5
        assert len(aq.hourly) == 2
        assert aq.hourly[1].time == datetime(2026, 8, 15, 22, 0, tzinfo=timezone.utc)
        assert aq.hourly[1].us_aqi == 118.0

    asyncio.run(_run())


def test_open_meteo_retries_on_429_503_and_transport_error() -> None:
    async def _run() -> None:
        attempts = 0
        sleeps: list[float] = []

        async def _fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ConnectError("transient network failure", request=request)
            if attempts == 2:
                return httpx.Response(429, headers={"Retry-After": "1.5"}, json={"reason": "rate limited"})
            if attempts == 3:
                return httpx.Response(503, text="upstream unavailable")
            return httpx.Response(200, json=_sample_air_quality_payload())

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as http_client:
            async with OpenMeteoClient(
                client=http_client,
                max_retries=3,
                retry_backoff_seconds=0.5,
                sleep=_fake_sleep,
            ) as client:
                aq = await client.get_air_quality(47.3482, -120.6734)

        assert attempts == 4
        assert sleeps == [0.5, 1.5, 2.0]
        assert aq.current is not None
        assert aq.current.us_aqi == 132.0

    asyncio.run(_run())


def test_open_meteo_http_error_and_api_error_payload() -> None:
    async def _run() -> None:
        def handler_400(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": True, "reason": "Invalid elevation value"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_400)) as http_client:
            async with OpenMeteoClient(client=http_client, max_retries=0) as client:
                with pytest.raises(OpenMeteoAPIError) as exc_info:
                    await client.get_forecast(47.3482, -120.6734, elevation=1308)

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "Invalid elevation value"

        def handler_bad_json(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>not json</html>")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_bad_json)) as http_client:
            async with OpenMeteoClient(client=http_client, max_retries=0) as client:
                with pytest.raises(OpenMeteoAPIError):
                    await client.get_air_quality(47.3482, -120.6734)

    asyncio.run(_run())
