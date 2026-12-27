import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest

from weatherstation.cwop import (
    degrees_to_cardinal,
    derive_madis_station_id,
    fetch_cwop_observation,
)
from weatherstation_nws import NWSAPIError, NWSClient


def _nws_obs_payload(
    *,
    station_id: str = "G3895",
    timestamp: str = "2026-12-27T04:30:00+00:00",
    temp_c: float | None = -2.5,
    dew_c: float | None = -4.0,
    rh: float | None = 89.0,
    wind_kmh: float | None = 14.4,
    gust_kmh: float | None = 25.2,
    wind_dir: float | None = 290.0,
    baro_pa: float | None = 101500.0,
    precip_mm: float | None = 0.8,
) -> dict:
    return {
        "id": f"https://api.weather.gov/stations/{station_id}/observations/{timestamp}",
        "properties": {
            "stationId": station_id,
            "stationName": "GW3895 LIBERTY",
            "provider": "APRSWXNET",
            "timestamp": timestamp,
            "temperature": {"unitCode": "wmoUnit:degC", "value": temp_c, "qualityControl": "V"},
            "dewpoint": {"unitCode": "wmoUnit:degC", "value": dew_c, "qualityControl": "V"},
            "relativeHumidity": {"unitCode": "wmoUnit:percent", "value": rh, "qualityControl": "V"},
            "windDirection": {"unitCode": "wmoUnit:degree_(angle)", "value": wind_dir, "qualityControl": "V"},
            "windSpeed": {"unitCode": "wmoUnit:km_h-1", "value": wind_kmh, "qualityControl": "V"},
            "windGust": {"unitCode": "wmoUnit:km_h-1", "value": gust_kmh, "qualityControl": "V"},
            "barometricPressure": {"unitCode": "wmoUnit:Pa", "value": baro_pa, "qualityControl": "V"},
            "precipitationLastHour": {"unitCode": "wmoUnit:mm", "value": precip_mm, "qualityControl": "V"},
        },
    }


def test_helpers_cardinal_and_madis_id() -> None:
    assert degrees_to_cardinal(None) is None
    assert degrees_to_cardinal(0) == "N"
    assert degrees_to_cardinal(359) == "N"
    assert degrees_to_cardinal(90) == "E"
    assert degrees_to_cardinal(112) == "ESE"
    assert degrees_to_cardinal(245) == "WSW"
    assert degrees_to_cardinal(290) == "WNW"

    assert derive_madis_station_id("GW3895") == "G3895"
    assert derive_madis_station_id("cw4887") == "C4887"
    assert derive_madis_station_id("G3895") == "G3895"
    assert derive_madis_station_id("KELN") == "KELN"


def test_fetch_cwop_observation_active() -> None:
    async def _run() -> None:
        now = datetime(2026, 12, 27, 4, 45, tzinfo=timezone.utc)
        payload = _nws_obs_payload(station_id="G3895", timestamp="2026-12-27T04:30:00+00:00")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/stations/G3895/observations/latest":
                return httpx.Response(200, content=json.dumps(payload).encode("utf-8"))
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as async_client:
            nws = NWSClient("(example.com, dev@example.com)", client=async_client, retry_backoff_seconds=0)
            obs = await fetch_cwop_observation(nws, "GW3895", stale_after_minutes=60.0, now=now)

        assert obs.status == "active"
        assert obs.station_id == "G3895"
        assert obs.observed_at == datetime(2026, 12, 27, 4, 30, tzinfo=timezone.utc)
        assert obs.age_minutes == pytest.approx(15.0)
        assert obs.temperature is not None
        assert obs.temperature.c == pytest.approx(-2.5)
        assert obs.dewpoint is not None
        assert obs.dewpoint.c == pytest.approx(-4.0)
        assert obs.relative_humidity == pytest.approx(89.0)
        assert obs.wind_speed is not None
        assert obs.wind_speed.mps == pytest.approx(4.0)
        assert obs.wind_gust is not None
        assert obs.wind_gust.mps == pytest.approx(7.0)
        assert obs.wind_direction == pytest.approx(290.0)
        assert obs.wind_direction_cardinal == "WNW"
        assert obs.pressure is not None
        assert obs.pressure.hpa == pytest.approx(1015.0)
        assert obs.precip_1h is not None
        assert obs.precip_1h.mm == pytest.approx(0.8)

    asyncio.run(_run())


def test_fetch_cwop_observation_stale_fallback_when_latest_404() -> None:
    async def _run() -> None:
        now = datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc)
        older = _nws_obs_payload(station_id="G3895", timestamp="2026-12-27T04:00:00+00:00")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/stations/G3895/observations/latest":
                return httpx.Response(404, content=json.dumps({"detail": "Not Found"}).encode("utf-8"))
            if request.url.path == "/stations/G3895/observations" and request.url.params.get("limit") == "1":
                return httpx.Response(200, content=json.dumps({"features": [older]}).encode("utf-8"))
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as async_client:
            nws = NWSClient("(example.com, dev@example.com)", client=async_client, retry_backoff_seconds=0)
            obs = await fetch_cwop_observation(nws, "G3895", stale_after_minutes=60.0, now=now)

        assert obs.status == "stale"
        assert obs.age_minutes == pytest.approx(120.0)
        assert obs.temperature is not None
        assert obs.temperature.c == pytest.approx(-2.5)
        assert obs.detail is not None and "120.0 min old" in obs.detail

    asyncio.run(_run())


def test_fetch_cwop_observation_offline_on_404_and_empty_history() -> None:
    async def _run() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/stations/G3895/observations/latest":
                return httpx.Response(404, content=json.dumps({"detail": "Not Found"}).encode("utf-8"))
            if request.url.path == "/stations/G3895/observations":
                return httpx.Response(200, content=json.dumps({"features": []}).encode("utf-8"))
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as async_client:
            nws = NWSClient("(example.com, dev@example.com)", client=async_client, retry_backoff_seconds=0)
            obs = await fetch_cwop_observation(nws, "G3895")

        assert obs.status == "offline"
        assert obs.observed_at is None
        assert obs.temperature is None
        assert not obs.has_measurements

    asyncio.run(_run())


def test_fetch_cwop_observation_offline_when_measurements_all_null() -> None:
    async def _run() -> None:
        now = datetime(2026, 12, 27, 4, 45, tzinfo=timezone.utc)
        empty_obs = _nws_obs_payload(
            station_id="D9695",
            timestamp="2026-12-27T04:30:00+00:00",
            temp_c=None,
            dew_c=None,
            rh=None,
            wind_kmh=None,
            gust_kmh=None,
            wind_dir=None,
            baro_pa=None,
            precip_mm=None,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/stations/D9695/observations/latest":
                return httpx.Response(200, content=json.dumps(empty_obs).encode("utf-8"))
            if request.url.path == "/stations/D9695/observations":
                return httpx.Response(200, content=json.dumps({"features": [empty_obs]}).encode("utf-8"))
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as async_client:
            nws = NWSClient("(example.com, dev@example.com)", client=async_client, retry_backoff_seconds=0)
            obs = await fetch_cwop_observation(nws, "D9695", now=now)

        assert obs.status == "offline"
        assert not obs.has_measurements
        assert obs.detail is not None and "no valid measurements" in obs.detail.lower()

    asyncio.run(_run())


def test_fetch_cwop_observation_raises_on_server_error() -> None:
    async def _run() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, content=json.dumps({"detail": "Service Unavailable"}).encode("utf-8"))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as async_client:
            nws = NWSClient(
                "(example.com, dev@example.com)",
                client=async_client,
                max_retries=0,
                retry_backoff_seconds=0,
            )
            with pytest.raises(NWSAPIError):
                await fetch_cwop_observation(nws, "G3895")

    asyncio.run(_run())
