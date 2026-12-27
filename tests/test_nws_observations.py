import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from weatherstation_nws import NWSClient, Station, StationObservation


def _sample_cwop_payload(
    *,
    station_id: str = "C4887",
    station_name: str = "CW4887 Trout Lake",
    timestamp: str = "2026-12-27T04:30:00+00:00",
    temp_c: float | None = -0.56,
    wind_kmh: float | None = 18.0,
    gust_kmh: float | None = 28.8,
    baro_pa: float | None = 101840.0,
    precip_mm: float | None = 1.5,
) -> dict:
    return {
        "id": f"https://api.weather.gov/stations/{station_id}/observations/{timestamp}",
        "type": "Feature",
        "properties": {
            "@id": f"https://api.weather.gov/stations/{station_id}/observations/{timestamp}",
            "station": f"https://api.weather.gov/stations/{station_id}",
            "stationId": station_id,
            "stationName": station_name,
            "provider": "APRSWXNET",
            "timestamp": timestamp,
            "textDescription": "",
            "elevation": {"unitCode": "wmoUnit:m", "value": 589.61},
            "temperature": {
                "unitCode": "wmoUnit:degC",
                "value": temp_c,
                "qualityControl": "V" if temp_c is not None else "Z",
            },
            "dewpoint": {
                "unitCode": "wmoUnit:degC",
                "value": -1.1 if temp_c is not None else None,
                "qualityControl": "V" if temp_c is not None else "Z",
            },
            "relativeHumidity": {
                "unitCode": "wmoUnit:percent",
                "value": 96.0 if temp_c is not None else None,
                "qualityControl": "V" if temp_c is not None else "Z",
            },
            "windDirection": {
                "unitCode": "wmoUnit:degree_(angle)",
                "value": 112.0 if wind_kmh is not None else None,
                "qualityControl": "V" if wind_kmh is not None else "Z",
            },
            "windSpeed": {
                "unitCode": "wmoUnit:km_h-1",
                "value": wind_kmh,
                "qualityControl": "V" if wind_kmh is not None else "Z",
            },
            "windGust": {
                "unitCode": "wmoUnit:km_h-1",
                "value": gust_kmh,
                "qualityControl": "V" if gust_kmh is not None else "Z",
            },
            "barometricPressure": {
                "unitCode": "wmoUnit:Pa",
                "value": baro_pa,
                "qualityControl": "V" if baro_pa is not None else "Z",
            },
            "seaLevelPressure": {
                "unitCode": "wmoUnit:Pa",
                "value": None,
                "qualityControl": "Z",
            },
            "precipitationLastHour": {
                "unitCode": "wmoUnit:mm",
                "value": precip_mm,
                "qualityControl": "V" if precip_mm is not None else "Z",
            },
        },
    }


def test_station_observation_from_api_parses_metric_units_and_qc() -> None:
    payload = _sample_cwop_payload()
    obs = StationObservation.from_api(payload)

    assert obs.station_id == "C4887"
    assert obs.station_name == "CW4887 Trout Lake"
    assert obs.provider == "APRSWXNET"
    assert obs.timestamp == datetime(2026, 12, 27, 4, 30, tzinfo=timezone.utc)
    assert obs.text_description is None
    assert obs.elevation is not None
    assert obs.elevation.m == pytest.approx(589.61)
    assert obs.temperature is not None
    assert obs.temperature.c == pytest.approx(-0.56)
    assert obs.dewpoint is not None
    assert obs.dewpoint.c == pytest.approx(-1.1)
    assert obs.relative_humidity == pytest.approx(96.0)
    assert obs.wind_direction == pytest.approx(112.0)
    assert obs.wind_speed is not None
    assert obs.wind_speed.mps == pytest.approx(5.0)
    assert obs.wind_gust is not None
    assert obs.wind_gust.mps == pytest.approx(8.0)
    assert obs.barometric_pressure is not None
    assert obs.barometric_pressure.hpa == pytest.approx(1018.4)
    assert obs.sea_level_pressure is None
    assert obs.precip_last_hour is not None
    assert obs.precip_last_hour.mm == pytest.approx(1.5)
    assert obs.quality_control["temperature"] == "V"
    assert obs.quality_control["sea_level_pressure"] == "Z"


def test_station_observation_normalizes_offset_timestamp_to_utc() -> None:
    payload = _sample_cwop_payload(timestamp="2026-07-15T12:00:00-07:00")
    obs = StationObservation.from_api(payload)
    assert obs.timestamp == datetime(2026, 7, 15, 19, 0, tzinfo=timezone.utc)
    assert obs.timestamp.tzinfo == timezone.utc


def test_station_observation_handles_all_null_measurements() -> None:
    payload = _sample_cwop_payload(
        station_id="D9695",
        temp_c=None,
        wind_kmh=None,
        gust_kmh=None,
        baro_pa=None,
        precip_mm=None,
    )
    obs = StationObservation.from_api(payload)
    assert obs.station_id == "D9695"
    assert obs.temperature is None
    assert obs.wind_speed is None
    assert obs.barometric_pressure is None
    assert obs.precip_last_hour is None
    assert obs.quality_control["temperature"] == "Z"


def test_client_get_latest_and_list_station_observations() -> None:
    async def _run() -> None:
        latest_payload = _sample_cwop_payload(station_id="C4887")
        older_payload = _sample_cwop_payload(
            station_id="C4887",
            timestamp="2026-12-27T03:30:00+00:00",
            temp_c=-1.2,
        )
        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            if request.url.path == "/stations/C4887/observations/latest":
                return httpx.Response(200, content=json.dumps(latest_payload).encode("utf-8"))
            if request.url.path == "/stations/C4887/observations":
                return httpx.Response(
                    200,
                    content=json.dumps({"features": [latest_payload, older_payload]}).encode("utf-8"),
                )
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as async_client:
            client = NWSClient("(example.com, dev@example.com)", client=async_client)

            latest = await client.get_latest_station_observation("C4887")
            assert isinstance(latest, StationObservation)
            assert latest.temperature is not None
            assert latest.temperature.c == pytest.approx(-0.56)

            station = Station(id="https://api.weather.gov/stations/C4887", station_identifier="C4887")
            via_station = await station.fetch_latest_observation(client)
            assert isinstance(via_station, StationObservation)
            assert via_station.station_id == "C4887"

            start_dt = datetime(2026, 12, 26, 19, 0, tzinfo=timezone(timedelta(hours=-8)))
            end_dt = datetime(2026, 12, 27, 5, 0, tzinfo=timezone.utc)
            history = await client.get_station_observations("C4887", start=start_dt, end=end_dt, limit=2)
            assert len(history) == 2
            assert history[1].temperature is not None
            assert history[1].temperature.c == pytest.approx(-1.2)

        assert any(
            "start=2026-12-27T03%3A00%3A00Z" in url and "end=2026-12-27T05%3A00%3A00Z" in url and "limit=2" in url
            for url in seen_urls
        )

    asyncio.run(_run())
