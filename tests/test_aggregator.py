"""Unit tests for unified WeatherSnapshot aggregation, priority chains, resilience, and JSON Schema."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from weatherstation.aggregator import build_weather_snapshot
from weatherstation.config import (
    AstronomySourceConfig,
    CWOPSourceConfig,
    NWSSourceConfig,
    OpenMeteoSourceConfig,
    SiteConfig,
    SnotelSourceConfig,
    SourcesConfig,
    WeatherStationConfig,
)
from weatherstation.formatting import SourceStatus, to_deterministic_json
from weatherstation.schema import WeatherSnapshot, build_json_schema
from weatherstation.sources import SourceClients, SourceContext, SourceContribution, SourceResult
from weatherstation.sources.astronomy import SWPCClient
from weatherstation.sources.open_meteo import OpenMeteoClient
from weatherstation.sources.snotel import AWDBClient, Duration, SnotelObservation, SnotelSQLiteStore
from weatherstation_nws import NWSClient

FIXED_NOW = datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc)
REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "schema" / "weather_snapshot.schema.json"


def _blewett_config(
    *,
    snotel_db: Path | None = None,
    snotel_update_db: bool = True,
) -> WeatherStationConfig:
    base = WeatherStationConfig.load(REPO_ROOT / "sites" / "old_blewett_pass.json", env={})
    if snotel_db is None and snotel_update_db is True:
        return base
    return base.model_copy(
        update={
            "sources": base.sources.model_copy(
                update={
                    "snotel": base.sources.snotel.model_copy(
                        update={"db_path": snotel_db, "update_db": snotel_update_db}
                    )
                }
            )
        }
    )


def _mock_open_meteo_handler(
    *,
    fail_forecast: bool = False,
    fail_aq: bool = False,
    snow_depth_m: float = 0.45,
    temp_c: float = -2.0,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/forecast":
            if fail_forecast:
                return httpx.Response(503, json={"reason": "forecast backend down"})
            return httpx.Response(
                200,
                json={
                    "latitude": 47.35,
                    "longitude": -120.68,
                    "elevation": 1308.0,
                    "timezone": "America/Los_Angeles",
                    "timezone_abbreviation": "PST",
                    "utc_offset_seconds": -28800,
                    "current_units": {
                        "temperature_2m": "°C",
                        "apparent_temperature": "°C",
                        "wind_speed_10m": "m/s",
                        "wind_gusts_10m": "m/s",
                        "precipitation": "mm",
                        "snowfall": "cm",
                        "snow_depth": "m",
                        "freezing_level_height": "m",
                    },
                    "current": {
                        "time": "2026-12-27T10:00",
                        "interval": 900,
                        "temperature_2m": temp_c,
                        "apparent_temperature": temp_c - 3.5,
                        "relative_humidity_2m": 82.0,
                        "dew_point_2m": temp_c - 2.5,
                        "wind_speed_10m": 5.2,
                        "wind_gusts_10m": 9.8,
                        "wind_direction_10m": 270.0,
                        "precipitation": 1.4,
                        "precipitation_probability": 70.0,
                        "snowfall": 1.2,
                        "snow_depth": snow_depth_m,
                        "freezing_level_height": 1400.0,
                        "cloud_cover": 85.0,
                        "cloud_cover_low": 60.0,
                        "cloud_cover_mid": 40.0,
                        "cloud_cover_high": 20.0,
                        "shortwave_radiation": 120.0,
                        "direct_radiation": 40.0,
                        "direct_normal_irradiance": 150.0,
                        "uv_index": 1.1,
                        "uv_index_clear_sky": 2.4,
                        "wet_bulb_temperature_2m": temp_c - 1.0,
                        "weather_code": 73,
                    },
                    "hourly_units": {
                        "temperature_2m": "°C",
                        "wind_speed_10m": "m/s",
                        "precipitation": "mm",
                        "snowfall": "cm",
                        "snow_depth": "m",
                        "freezing_level_height": "m",
                    },
                    "hourly": {
                        "time": ["2026-12-27T09:00", "2026-12-27T10:00", "2026-12-27T11:00"],
                        "temperature_2m": [-2.5, temp_c, -1.5],
                        "apparent_temperature": [-6.0, temp_c - 3.5, -5.0],
                        "wind_speed_10m": [4.5, 5.2, 6.0],
                        "wind_direction_10m": [260.0, 270.0, 280.0],
                        "precipitation": [0.5, 1.4, 0.8],
                        "snowfall": [0.5, 1.2, 0.7],
                        "snow_depth": [snow_depth_m, snow_depth_m, snow_depth_m + 0.01],
                        "freezing_level_height": [1350.0, 1400.0, 1450.0],
                        "cloud_cover": [80.0, 85.0, 90.0],
                        "uv_index": [0.8, 1.1, 1.3],
                        "weather_code": [71, 73, 71],
                    },
                    "daily_units": {
                        "temperature_2m_max": "°C",
                        "temperature_2m_min": "°C",
                        "precipitation_sum": "mm",
                        "snowfall_sum": "cm",
                        "wind_speed_10m_max": "m/s",
                    },
                    "daily": {
                        "time": ["2026-12-26", "2026-12-27", "2026-12-28"],
                        "temperature_2m_max": [0.5, -0.5, -1.0],
                        "temperature_2m_min": [-6.0, -5.0, -7.5],
                        "precipitation_sum": [8.0, 12.0, 4.0],
                        "snowfall_sum": [6.0, 10.0, 3.5],
                        "precipitation_probability_max": [80.0, 90.0, 60.0],
                        "wind_speed_10m_max": [7.5, 8.2, 6.0],
                        "uv_index_max": [1.8, 1.6, 2.0],
                        "sunrise": ["2026-12-26T07:50", "2026-12-27T07:50", "2026-12-28T07:50"],
                        "sunset": ["2026-12-26T16:22", "2026-12-27T16:23", "2026-12-28T16:24"],
                        "weather_code": [73, 73, 71],
                    },
                },
            )
        if request.url.path == "/v1/air-quality":
            if fail_aq:
                return httpx.Response(503, json={"reason": "aq backend down"})
            return httpx.Response(
                200,
                json={
                    "latitude": 47.35,
                    "longitude": -120.68,
                    "elevation": 1308.0,
                    "timezone": "America/Los_Angeles",
                    "utc_offset_seconds": -28800,
                    "current": {
                        "time": "2026-12-27T10:00",
                        "us_aqi": 22.0,
                        "pm2_5": 4.2,
                        "pm10": 6.1,
                        "ozone": 48.0,
                        "dust": 0.5,
                    },
                    "hourly": {
                        "time": ["2026-12-27T10:00", "2026-12-27T11:00"],
                        "us_aqi": [22.0, 24.0],
                        "pm2_5": [4.2, 4.5],
                    },
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _mock_nws_handler(*, cwop_active: bool = False, cwop_temp_c: float = 15.0) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/alerts/active":
            zone = request.url.params.get("zone")
            if zone in {"WAZ522", "WAZ048"}:
                return httpx.Response(
                    200,
                    json={
                        "features": [
                            {
                                "id": "urn:nws:alert:winter-1",
                                "properties": {
                                    "event": "Winter Weather Advisory",
                                    "severity": "Moderate",
                                    "headline": "Winter Weather Advisory for Blewett Pass",
                                    "sent": "2026-12-27T15:00:00Z",
                                },
                            }
                        ]
                    },
                )
        if request.url.path == "/zones/forecast/WAZ522/forecast":
            return httpx.Response(
                200,
                json={
                    "properties": {
                        "updated": "2026-12-27T16:00:00Z",
                        "periods": [
                            {
                                "number": 1,
                                "name": "Tonight",
                                "detailedForecast": "Snow likely. Snow level around 4500 feet. New snow accumulation of 2 to 4 inches.",
                            }
                        ],
                    }
                },
            )
        if request.url.path == "/zones/forecast/WAZ048/forecast":
            return httpx.Response(
                200,
                json={
                    "properties": {
                        "updated": "2026-12-27T16:05:00Z",
                        "periods": [
                            {
                                "number": 1,
                                "name": "Tonight",
                                "detailedForecast": "Snow above 4800 feet. Snow accumulation of 1 to 3 inches.",
                            }
                        ],
                    }
                },
            )
        if request.url.path == "/stations/G3895/observations/latest":
            if not cwop_active:
                return httpx.Response(404, json={"detail": "Not found"})
            return httpx.Response(
                200,
                json={
                    "id": "https://api.weather.gov/stations/G3895/observations/latest",
                    "properties": {
                        "stationId": "G3895",
                        "timestamp": "2026-12-27T17:45:00+00:00",
                        "temperature": {"value": cwop_temp_c, "unitCode": "wmoUnit:degC"},
                        "dewpoint": {"value": cwop_temp_c - 4.0, "unitCode": "wmoUnit:degC"},
                        "relativeHumidity": {"value": 65.0, "unitCode": "wmoUnit:percent"},
                        "windSpeed": {"value": 18.0, "unitCode": "wmoUnit:km_h-1"},
                        "windGust": {"value": 28.8, "unitCode": "wmoUnit:km_h-1"},
                        "windDirection": {"value": 315.0, "unitCode": "wmoUnit:degree_(angle)"},
                        "barometricPressure": {"value": 87200.0, "unitCode": "wmoUnit:Pa"},
                        "precipitationLastHour": {"value": 2.5, "unitCode": "wmoUnit:mm"},
                    },
                },
            )
        if request.url.path == "/stations/G3895/observations":
            return httpx.Response(200, json={"features": []})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _mock_snotel_handler(
    *,
    fail: bool = False,
    fail_hourly: bool = False,
    snwd_in: float = 20.0,
    tobs_f: float = 28.4,
) -> httpx.MockTransport:
    # Daily columns follow sorted DEFAULT_SUMMARY_ELEMENTS: PREC, SNWD, TMAX, TMIN, TOBS, WTEQ
    daily_csv = "\n".join(
        [
            "# Comment line",
            (
                "Date,"
                "PREC::value,PREC::qcFlag,PREC::qaFlag,"
                "SNWD::value,SNWD::qcFlag,SNWD::qaFlag,"
                "TMAX::value,TMAX::qcFlag,TMAX::qaFlag,"
                "TMIN::value,TMIN::qcFlag,TMIN::qaFlag,"
                "TOBS::value,TOBS::qcFlag,TOBS::qaFlag,"
                "WTEQ::value,WTEQ::qcFlag,WTEQ::qaFlag"
            ),
            f"2026-12-26,10.0,V,A,{max(0.0, snwd_in - 2.0)},V,A,33.8,V,A,21.2,V,A,26.6,V,A,5.0,V,A",
            f"2026-12-27,10.4,V,A,{snwd_in},V,A,32.0,V,A,23.0,V,A,{tobs_f},V,A,5.5,V,A",
        ]
    )
    # Hourly columns follow sorted DEFAULT_HOURLY_SUMMARY_ELEMENTS: PREC, SNWD, TOBS, WTEQ
    # Include a single-hour ultrasonic spike (+18 in) at 09:00 PST that must be rejected.
    hourly_csv = "\n".join(
        [
            "# Comment line",
            (
                "Date,"
                "PREC::value,PREC::qcFlag,PREC::qaFlag,"
                "SNWD::value,SNWD::qcFlag,SNWD::qaFlag,"
                "TOBS::value,TOBS::qcFlag,TOBS::qaFlag,"
                "WTEQ::value,WTEQ::qcFlag,WTEQ::qaFlag"
            ),
            f"2026-12-26 10:00,10.0,V,A,{max(0.0, snwd_in - 2.0)},V,A,26.6,V,A,5.0,V,A",
            f"2026-12-27 00:00,10.2,V,A,{snwd_in},V,A,{tobs_f - 1.5},V,A,5.4,V,A",
            f"2026-12-27 07:00,10.3,V,A,{snwd_in},V,A,{tobs_f - 1.0},V,A,5.5,V,A",
            f"2026-12-27 08:00,10.4,V,A,{snwd_in},V,A,{tobs_f},V,A,5.5,V,A",
            f"2026-12-27 09:00,10.4,V,A,{snwd_in + 18.0},V,A,{tobs_f},V,A,5.5,V,A",
            f"2026-12-27 10:00,10.4,V,A,{snwd_in},V,A,{tobs_f},V,A,5.5,V,A",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if fail:
            return httpx.Response(503, text="NRCS unavailable")
        if "/hourly/" in request.url.path:
            if fail_hourly:
                return httpx.Response(503, text="NRCS hourly unavailable")
            return httpx.Response(200, text=hourly_csv)
        return httpx.Response(200, text=daily_csv)

    return httpx.MockTransport(handler)


def _mock_swpc_handler(*, fail_ovation: bool = False) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/json/planetary_k_index_1m.json":
            return httpx.Response(
                200,
                json=[{"time_tag": "2026-12-27T17:55:00", "kp_index": 3, "estimated_kp": 3.33}],
            )
        if path == "/products/noaa-planetary-k-index.json":
            return httpx.Response(
                200,
                json=[{"time_tag": "2026-12-27 15:00:00.000", "Kp": "3.33"}],
            )
        if path == "/products/noaa-planetary-k-index-forecast.json":
            return httpx.Response(
                200,
                json=[
                    {"time_tag": "2026-12-27 18:00:00", "kp": "4.00", "observed": "predicted", "noaa_scale": None},
                    {"time_tag": "2026-12-28 03:00:00", "kp": "5.33", "observed": "predicted", "noaa_scale": "G1"},
                ],
            )
        if path == "/products/noaa-scales.json":
            return httpx.Response(
                200,
                json={
                    "0": {"G": {"Scale": "0", "Text": "none"}},
                    "1": {"G": {"Scale": "1", "Text": "minor"}},
                },
            )
        if path == "/products/alerts.json":
            return httpx.Response(200, json=[])
        if path == "/json/ovation_aurora_latest.json":
            if fail_ovation:
                return httpx.Response(503, text="OVATION down")
            return httpx.Response(
                200,
                json={
                    "Observation Time": "2026-12-27T17:50:00Z",
                    "Forecast Time": "2026-12-27T18:20:00Z",
                    "coordinates": [[239, 47, 12], [239, 50, 38]],
                },
            )
        if path == "/json/rtsw/rtsw_mag_1m.json":
            return httpx.Response(
                200,
                json=[{"time_tag": "2026-12-27T17:58:00", "active": True, "bz_gsm": -4.5, "bt": 7.2, "source": "DSCOVR"}],
            )
        if path == "/json/rtsw/rtsw_wind_1m.json":
            return httpx.Response(
                200,
                json=[{"time_tag": "2026-12-27T17:58:00", "active": True, "proton_speed": 480.0, "proton_density": 6.1}],
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_full_mocked_aggregation_and_byte_stability(caplog: pytest.LogCaptureFixture) -> None:
    async def _run() -> WeatherSnapshot:
        async with (
            httpx.AsyncClient(transport=_mock_open_meteo_handler()) as om_http,
            httpx.AsyncClient(base_url="https://api.weather.gov", transport=_mock_nws_handler(cwop_active=False)) as nws_http,
            httpx.AsyncClient(transport=_mock_snotel_handler()) as snotel_http,
            httpx.AsyncClient(transport=_mock_swpc_handler()) as swpc_http,
        ):
            return await build_weather_snapshot(
                _blewett_config(),
                clients=SourceClients(
                    open_meteo=OpenMeteoClient(client=om_http, max_retries=0),
                    nws=NWSClient("(test, test@example.com)", client=nws_http, max_retries=0),
                    awdb=AWDBClient("weatherstation-test", client=snotel_http),
                    swpc=SWPCClient(client=swpc_http, max_retries=0),
                ),
                now=FIXED_NOW,
            )

    with caplog.at_level(logging.ERROR):
        snap1 = asyncio.run(_run())
        snap2 = asyncio.run(_run())

    assert to_deterministic_json(snap1) == to_deterministic_json(snap2)
    assert snap1.schema_version == "1.0"
    assert snap1.meta.generated_at_utc == "2026-12-27T18:00:00Z"

    # Priority chain checks when CWOP is offline:
    # Temp: CWOP (offline) -> SNOTEL (28.4°F = -2.0°C)
    assert snap1.current.temperature.source == "snotel"
    assert snap1.current.temperature.value == -2.0
    assert snap1.current.temperature.is_fallback is False

    # Snow depth: cleaned hourly SNOTEL (20 in = 0.508 m; +18 in spike rejected, 10:00 PST = 18:00Z)
    assert snap1.current.snow_depth.source == "snotel"
    assert snap1.current.snow_depth.value == 0.508
    assert snap1.current.snow_depth.observed_at_utc == "2026-12-27T18:00:00Z"
    assert snap1.current.snow_depth.is_fallback is False
    assert snap1.snowpack is not None and snap1.snowpack.snotel_current is not None
    assert snap1.snowpack.snotel_current.duration == "hourly"
    assert snap1.source_status["snotel"].sub_sources["hourly"].status == "ok"
    assert snap1.source_status["snotel"].sub_sources["daily"].status == "ok"

    # Rain: winter snowpack override active -> SNOTEL 24h delta (0.4 in = 10.2 mm)
    assert snap1.current.winter_rain_override_active is True
    assert snap1.current.rain.source == "snotel"
    assert snap1.current.rain.value == 10.2
    assert snap1.current.rain.is_fallback is False

    # Wind: CWOP offline -> [Open-Meteo] fallback; error logged about primary CWOP unavailability,
    # while healthy Open-Meteo itself stays status="ok".
    assert snap1.current.wind.source == "open_meteo"
    assert snap1.current.wind.is_fallback is True
    assert snap1.current.wind.speed == 5.2
    assert snap1.current.wind.direction_cardinal == "W"
    assert snap1.source_status["cwop"].status == "offline"
    assert snap1.source_status["open_meteo"].status == "ok"
    assert any("Primary wind source unavailable: cwop (offline)" in rec.message for rec in caplog.records)

    # Yesterday min/max: SNOTEL (23°F = -5.0°C, 32°F = 0.0°C)
    assert snap1.current.yesterday_temperature.source == "snotel"
    assert snap1.current.yesterday_temperature.min == -5.0
    assert snap1.current.yesterday_temperature.max == 0.0

    # Today, yesterday, and water-year accumulated precipitation from SNOTEL
    assert snap1.current.precip_today.source == "snotel"
    assert snap1.current.precip_today.value == 5.1  # 10.4 - 10.2 = 0.2 in -> 5.1 mm
    assert snap1.current.precip_yesterday.source == "snotel"
    assert snap1.current.precip_yesterday.value == 10.2  # 10.4 - 10.0 = 0.4 in -> 10.2 mm
    assert snap1.current.water_year_precip.source == "snotel"
    assert snap1.current.water_year_precip.value == 264.2  # 10.4 in -> 264.2 mm

    # NWS border-zone fusion deduplicated alert across both zones
    assert len(snap1.alerts.nws) == 1
    assert snap1.alerts.nws[0].zones == ["WAZ048", "WAZ522"]
    assert set(snap1.forecast.nws_zones.keys()) == {"WAZ048", "WAZ522"}
    assert snap1.forecast.nws_zones["WAZ522"].periods[0].snow_level_in_focus is True

    # Synthetic alerts engine wired end-to-end: tonight's forecast Kp 5.33 meets Blewett's
    # latitude-derived Kp 5 minimum (hourly clouds don't reach tonight, so advisory only), and
    # the overlapping NWS Winter Weather Advisory suppresses the synthetic wind-gusts hazard alert.
    assert [(a.id, a.severity) for a in snap1.alerts.synthetic] == [("aurora-viewing-2026-12-27", "advisory")]
    assert snap1.alerts.synthetic[0].metrics["cloud_forecast_available"] is False
    assert snap1.aurora is not None and snap1.aurora.visibility_thresholds is not None
    assert snap1.aurora.visibility_thresholds.kp_min == 5.0

    # Open-Meteo hourly filtered from current hour (18:00Z = 10:00 PST), daily filtered from today
    assert [pt.time_utc for pt in snap1.forecast.open_meteo_hourly] == [
        "2026-12-27T18:00:00Z",
        "2026-12-27T19:00:00Z",
    ]
    assert [pt.date for pt in snap1.forecast.open_meteo_daily] == ["2026-12-27", "2026-12-28"]

    # Air quality + Aurora + Astronomy populated
    assert snap1.air_quality is not None and snap1.air_quality.us_aqi == 22.0
    assert snap1.aurora is not None and snap1.aurora.ovation is not None
    assert snap1.aurora.ovation.north_horizon_max_probability == 38
    assert snap1.aurora.kp_forecast[0].in_darkness is False  # 18:00Z = 10:00 AM PST (daytime)
    assert snap1.astronomy is not None and snap1.astronomy.sun_moon is not None
    assert len(snap1.astronomy.upcoming_darkness_windows) == 8
    assert snap1.source_status["astronomy"].status == "ok"


def test_cwop_active_summer_priority_and_winter_rain_override() -> None:
    async def _run(snwd_in: float, temp_c: float) -> WeatherSnapshot:
        async with (
            httpx.AsyncClient(transport=_mock_open_meteo_handler(snow_depth_m=0.0, temp_c=temp_c)) as om_http,
            httpx.AsyncClient(
                base_url="https://api.weather.gov",
                transport=_mock_nws_handler(cwop_active=True, cwop_temp_c=temp_c),
            ) as nws_http,
            httpx.AsyncClient(transport=_mock_snotel_handler(snwd_in=snwd_in, tobs_f=50.0)) as snotel_http,
            httpx.AsyncClient(transport=_mock_swpc_handler()) as swpc_http,
        ):
            return await build_weather_snapshot(
                _blewett_config(),
                clients=SourceClients(
                    open_meteo=OpenMeteoClient(client=om_http, max_retries=0),
                    nws=NWSClient("(test, test@example.com)", client=nws_http, max_retries=0),
                    awdb=AWDBClient("weatherstation-test", client=snotel_http),
                    swpc=SWPCClient(client=swpc_http, max_retries=0),
                ),
                now=FIXED_NOW,
            )

    # Summer / no snowpack: CWOP wins temp, wind, AND rain
    summer = asyncio.run(_run(snwd_in=0.0, temp_c=15.0))
    assert summer.current.winter_rain_override_active is False
    assert summer.current.temperature.source == "cwop"
    assert summer.current.temperature.value == 15.0
    assert summer.current.wind.source == "cwop"
    assert summer.current.wind.speed == 5.0  # 18 km/h -> 5.0 m/s
    assert summer.current.wind.direction_cardinal == "NW"
    assert summer.current.rain.source == "cwop"
    assert summer.current.rain.value == 2.5
    assert summer.source_status["cwop"].status == "ok"
    assert summer.source_status["open_meteo"].status == "ok"

    # Active CWOP with snowpack on the ground: CWOP wins temp & wind, but SNOTEL wins rain
    winter = asyncio.run(_run(snwd_in=12.0, temp_c=5.0))
    assert winter.current.winter_rain_override_active is True
    assert winter.current.temperature.source == "cwop"
    assert winter.current.wind.source == "cwop"
    assert winter.current.rain.source == "snotel"


def test_partial_outage_and_previous_stale_carryover() -> None:
    async def _run() -> tuple[WeatherSnapshot, WeatherSnapshot]:
        # First build a healthy snapshot
        async with (
            httpx.AsyncClient(transport=_mock_open_meteo_handler()) as om_http,
            httpx.AsyncClient(base_url="https://api.weather.gov", transport=_mock_nws_handler()) as nws_http,
            httpx.AsyncClient(transport=_mock_snotel_handler()) as snotel_http,
            httpx.AsyncClient(transport=_mock_swpc_handler()) as swpc_http,
        ):
            previous = await build_weather_snapshot(
                _blewett_config(),
                clients=SourceClients(
                    open_meteo=OpenMeteoClient(client=om_http, max_retries=0),
                    nws=NWSClient("(test, test@example.com)", client=nws_http, max_retries=0),
                    awdb=AWDBClient("weatherstation-test", client=snotel_http),
                    swpc=SWPCClient(client=swpc_http, max_retries=0),
                ),
                now=FIXED_NOW,
            )

        # Next run: SNOTEL is down, Open-Meteo AQ is down, OVATION is down
        async with (
            httpx.AsyncClient(transport=_mock_open_meteo_handler(fail_aq=True)) as om_http,
            httpx.AsyncClient(base_url="https://api.weather.gov", transport=_mock_nws_handler()) as nws_http,
            httpx.AsyncClient(transport=_mock_snotel_handler(fail=True)) as snotel_http,
            httpx.AsyncClient(transport=_mock_swpc_handler(fail_ovation=True)) as swpc_http,
        ):
            degraded = await build_weather_snapshot(
                _blewett_config(),
                previous_snapshot=previous,
                clients=SourceClients(
                    open_meteo=OpenMeteoClient(client=om_http, max_retries=0),
                    nws=NWSClient("(test, test@example.com)", client=nws_http, max_retries=0),
                    awdb=AWDBClient("weatherstation-test", client=snotel_http),
                    swpc=SWPCClient(client=swpc_http, max_retries=0),
                ),
                now=datetime(2026, 12, 27, 19, 0, tzinfo=timezone.utc),
            )
        return previous, degraded

    previous, degraded = asyncio.run(_run())

    # SNOTEL carried forward from previous and marked stale
    assert degraded.source_status["snotel"].status == "stale"
    assert degraded.snowpack == previous.snowpack

    # Air quality carried forward from previous and marked stale under open_meteo sub_sources
    assert degraded.air_quality == previous.air_quality
    assert degraded.source_status["open_meteo"].sub_sources["air_quality"].status == "stale"

    # OVATION failure propagated into astronomy sub_sources without failing astronomy
    assert degraded.source_status["astronomy"].status == "degraded"
    assert "ovation" in degraded.source_status["astronomy"].sub_sources
    assert degraded.aurora is not None and "ovation" in degraded.aurora.feed_errors


def test_sqlite_historical_comparison_integration(tmp_path: Path) -> None:
    db_path = tmp_path / "blewett.sqlite"

    async def _run() -> WeatherSnapshot:
        store = SnotelSQLiteStore(db_path)
        await store.initialize()
        obs = [
            # Historical prior years around Dec 27
            SnotelObservation("352:WA:SNTL", "SNWD", 1, Duration.DAILY, "2023-12-27", "2023-12-27", 15.0),
            SnotelObservation("352:WA:SNTL", "SNWD", 1, Duration.DAILY, "2024-12-27", "2024-12-27", 25.0),
            SnotelObservation("352:WA:SNTL", "SNWD", 1, Duration.DAILY, "2025-12-27", "2025-12-27", 20.0),
            # Current year
            SnotelObservation("352:WA:SNTL", "SNWD", 1, Duration.DAILY, "2026-12-26", "2026-12-26", 18.0),
            SnotelObservation("352:WA:SNTL", "SNWD", 1, Duration.DAILY, "2026-12-27", "2026-12-27", 20.0),
            SnotelObservation("352:WA:SNTL", "WTEQ", 1, Duration.DAILY, "2026-12-27", "2026-12-27", 5.5),
            SnotelObservation("352:WA:SNTL", "TOBS", 1, Duration.DAILY, "2026-12-27", "2026-12-27", 28.4),
        ]
        await store.upsert_observations(obs)

        async with (
            httpx.AsyncClient(transport=_mock_open_meteo_handler()) as om_http,
            httpx.AsyncClient(base_url="https://api.weather.gov", transport=_mock_nws_handler()) as nws_http,
            httpx.AsyncClient(transport=_mock_snotel_handler()) as snotel_http,
            httpx.AsyncClient(transport=_mock_swpc_handler()) as swpc_http,
        ):
            return await build_weather_snapshot(
                _blewett_config(snotel_db=db_path, snotel_update_db=False),
                clients=SourceClients(
                    open_meteo=OpenMeteoClient(client=om_http, max_retries=0),
                    nws=NWSClient("(test, test@example.com)", client=nws_http, max_retries=0),
                    awdb=AWDBClient("weatherstation-test", client=snotel_http),
                    swpc=SWPCClient(client=swpc_http, max_retries=0),
                ),
                now=FIXED_NOW,
            )

    snap = asyncio.run(_run())
    assert snap.snowpack is not None
    assert snap.snowpack.historical_comparison is not None
    assert snap.snowpack.historical_comparison.target_month_day == "12-27"
    assert snap.snowpack.historical_comparison.snow_depth is not None
    assert snap.snowpack.historical_comparison.snow_depth.sample_years == 3
    assert snap.snowpack.historical_comparison.snow_depth.percent_of_median == 100.0


def test_snotel_hourly_failure_degrades_cleanly_to_daily(caplog: pytest.LogCaptureFixture) -> None:
    async def _run() -> WeatherSnapshot:
        async with (
            httpx.AsyncClient(transport=_mock_open_meteo_handler(temp_c=-1.5)) as om_http,
            httpx.AsyncClient(base_url="https://api.weather.gov", transport=_mock_nws_handler()) as nws_http,
            httpx.AsyncClient(transport=_mock_snotel_handler(fail_hourly=True)) as snotel_http,
            httpx.AsyncClient(transport=_mock_swpc_handler()) as swpc_http,
        ):
            return await build_weather_snapshot(
                _blewett_config(),
                clients=SourceClients(
                    open_meteo=OpenMeteoClient(client=om_http, max_retries=0),
                    nws=NWSClient("(test, test@example.com)", client=nws_http, max_retries=0),
                    awdb=AWDBClient("weatherstation-test", client=snotel_http),
                    swpc=SWPCClient(client=swpc_http, max_retries=0),
                ),
                now=FIXED_NOW,
            )

    with caplog.at_level(logging.ERROR):
        snap = asyncio.run(_run())
    assert snap.source_status["snotel"].status == "degraded"
    assert snap.source_status["snotel"].sub_sources["hourly"].status == "offline"
    assert snap.source_status["snotel"].sub_sources["daily"].status == "ok"
    # Snow depth still uses daily SNOTEL, but stale daily SNOTEL temp (08:00Z = 10h old) falls through to Open-Meteo
    assert snap.current.snow_depth.source == "snotel"
    assert snap.current.snow_depth.value == 0.508
    assert snap.current.temperature.source == "open_meteo"
    assert snap.current.temperature.value == -1.5
    assert snap.current.temperature.is_fallback is True
    # Today's precip falls back to Open-Meteo hourly sum (0.5 + 1.4 = 1.9 mm), yesterday stays daily SNOTEL
    assert snap.current.precip_today.source == "open_meteo"
    assert snap.current.precip_today.value == 1.9
    assert snap.current.precip_today.is_fallback is True
    assert snap.current.precip_yesterday.source == "snotel"
    assert snap.current.precip_yesterday.value == 10.2
    assert any("snotel (stale" in rec.message for rec in caplog.records)
    assert snap.snowpack is not None and snap.snowpack.snotel_current is not None
    assert snap.snowpack.snotel_current.duration == "daily"


def test_minimal_location_config_with_optional_sources_disabled() -> None:
    # Minimal config for a different location: Open-Meteo (default DEM elevation) + 1 NWS zone only.
    seattle_cfg = WeatherStationConfig(
        site=SiteConfig(
            name="Seattle Test",
            latitude=47.6062,
            longitude=-122.3321,
            elevation_m=None,
            timezone="America/Los_Angeles",
        ),
        sources=SourcesConfig(
            open_meteo=OpenMeteoSourceConfig(air_quality=False),
            nws=NWSSourceConfig(alert_zones=("WAZ558",), snow_zones=()),
            cwop=CWOPSourceConfig(),
            snotel=SnotelSourceConfig(),
            astronomy=AstronomySourceConfig(enabled=False, aurora=False),
        ),
    )

    seen_om_params: list[dict[str, str]] = []
    base_om = _mock_open_meteo_handler(snow_depth_m=0.0, temp_c=10.0)

    def om_checking_handler(request: httpx.Request) -> httpx.Response:
        seen_om_params.append(dict(request.url.params))
        return base_om.handle_request(request)

    def nws_single_zone(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/alerts/active" and request.url.params.get("zone") == "WAZ558":
            return httpx.Response(200, json={"features": []})
        raise AssertionError(f"Unexpected NWS request: {request.url}")

    def forbidden_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Disabled source should not be called: {request.url}")

    async def _run() -> WeatherSnapshot:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(om_checking_handler)) as om_http,
            httpx.AsyncClient(
                base_url="https://api.weather.gov",
                transport=httpx.MockTransport(nws_single_zone),
            ) as nws_http,
            httpx.AsyncClient(transport=httpx.MockTransport(forbidden_handler)) as snotel_http,
            httpx.AsyncClient(transport=httpx.MockTransport(forbidden_handler)) as swpc_http,
        ):
            return await build_weather_snapshot(
                seattle_cfg,
                clients=SourceClients(
                    open_meteo=OpenMeteoClient(client=om_http, max_retries=0),
                    nws=NWSClient("(test, test@example.com)", client=nws_http, max_retries=0),
                    awdb=AWDBClient("weatherstation-test", client=snotel_http),
                    swpc=SWPCClient(client=swpc_http, max_retries=0),
                ),
                now=FIXED_NOW,
            )

    snap = asyncio.run(_run())
    assert len(seen_om_params) == 1
    assert "elevation" not in seen_om_params[0]
    assert snap.location.name == "Seattle Test"
    assert snap.location.elevation == 1308  # falls back to Open-Meteo response DEM elevation
    assert snap.location.snotel_triplet is None
    assert snap.location.cwop_station_id is None
    assert snap.source_status["snotel"].status == "disabled"
    assert snap.source_status["cwop"].status == "disabled"
    assert snap.source_status["astronomy"].status == "disabled"
    assert snap.source_status["open_meteo"].status == "ok"
    assert snap.source_status["open_meteo"].sub_sources["air_quality"].status == "disabled"
    assert snap.source_status["nws"].status == "ok"
    assert snap.snowpack is None
    assert snap.air_quality is None
    assert snap.aurora is None
    assert snap.astronomy is None
    # Open-Meteo is primary (not a fallback) when no higher-priority sensors are configured
    assert snap.current.temperature.source == "open_meteo"
    assert snap.current.temperature.is_fallback is False
    assert snap.current.wind.source == "open_meteo"
    assert snap.current.wind.is_fallback is False


def test_site_config_loads_blewett_file_and_supports_non_us_without_nws() -> None:
    blewett = WeatherStationConfig.load(REPO_ROOT / "sites" / "old_blewett_pass.json", env={})
    assert blewett.site.name == "Old Blewett Pass"
    assert blewett.sources.nws.alert_zones == ("WAZ522", "WAZ048")
    assert blewett.sources.snotel.triplet == "352:WA:SNTL"

    # Non-US location: minimal config with no NWS zones, SNOTEL, CWOP, elevation override, or UA
    chamonix = WeatherStationConfig(
        site=SiteConfig(
            name="Chamonix",
            latitude=45.9237,
            longitude=6.8694,
            timezone="Europe/Paris",
        ),
        sources=SourcesConfig(
            open_meteo=OpenMeteoSourceConfig(air_quality=False),
            astronomy=AstronomySourceConfig(enabled=False, aurora=False),
        ),
    )

    async def _run() -> WeatherSnapshot:
        async with httpx.AsyncClient(transport=_mock_open_meteo_handler(snow_depth_m=0.0, temp_c=3.0)) as om_http:
            return await build_weather_snapshot(
                chamonix,
                clients=SourceClients(open_meteo=OpenMeteoClient(client=om_http, max_retries=0)),
                now=FIXED_NOW,
            )

    snap = asyncio.run(_run())
    assert snap.location.name == "Chamonix"
    assert snap.source_status["nws"].status == "disabled"
    assert snap.source_status["nws"].error is None
    assert snap.source_status["cwop"].status == "disabled"
    assert snap.source_status["snotel"].status == "disabled"
    assert snap.source_status["open_meteo"].status == "ok"
    assert snap.current.temperature.source == "open_meteo"
    assert snap.current.temperature.is_fallback is False


def test_checked_in_json_schema_matches_model() -> None:
    assert SCHEMA_PATH.exists(), f"Missing checked-in schema: {SCHEMA_PATH}"
    checked_in = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert checked_in == build_json_schema()


def test_snotel_db_update_passes_user_agent(tmp_path: Path) -> None:
    db_path = tmp_path / "blewett_update.sqlite"

    def _snotel_with_metadata() -> httpx.MockTransport:
        base_handler = _mock_snotel_handler()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/services/v1/stations"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "stationTriplet": "352:WA:SNTL",
                            "stationElements": [
                                {"elementCode": "SNWD", "durationName": "DAILY", "beginDate": "2026-12-25"},
                                {"elementCode": "WTEQ", "durationName": "DAILY", "beginDate": "2026-12-25"},
                            ],
                        }
                    ],
                )
            return base_handler.handle_request(request)

        return httpx.MockTransport(handler)

    async def _run() -> WeatherSnapshot:
        store = SnotelSQLiteStore(db_path)
        await store.initialize()
        await store.upsert_observations(
            [
                SnotelObservation("352:WA:SNTL", "SNWD", 1, Duration.DAILY, "2026-12-26", "2026-12-26", 18.0),
                SnotelObservation("352:WA:SNTL", "WTEQ", 1, Duration.DAILY, "2026-12-26", "2026-12-26", 5.0),
            ]
        )
        async with (
            httpx.AsyncClient(transport=_mock_open_meteo_handler()) as om_http,
            httpx.AsyncClient(base_url="https://api.weather.gov", transport=_mock_nws_handler()) as nws_http,
            httpx.AsyncClient(transport=_snotel_with_metadata()) as snotel_http,
            httpx.AsyncClient(transport=_mock_swpc_handler()) as swpc_http,
        ):
            return await build_weather_snapshot(
                _blewett_config(snotel_db=db_path, snotel_update_db=True),
                clients=SourceClients(
                    open_meteo=OpenMeteoClient(client=om_http, max_retries=0),
                    nws=NWSClient("(test, test@example.com)", client=nws_http, max_retries=0),
                    awdb=AWDBClient("weatherstation-test", client=snotel_http),
                    swpc=SWPCClient(client=swpc_http, max_retries=0),
                ),
                now=FIXED_NOW,
            )

    snap = asyncio.run(_run())
    assert snap.source_status["snotel"].status == "ok"
    assert snap.source_status["snotel"].sub_sources["daily"].status == "ok"
    assert snap.source_status["snotel"].sub_sources["daily"].error is None


def test_per_attempt_timeout_leaves_retry_headroom_and_open_meteo_retries_timeout() -> None:
    from weatherstation.http import per_attempt_timeout

    assert per_attempt_timeout(45.0) == 15.0
    assert per_attempt_timeout(20.0) == 8.0
    assert per_attempt_timeout(3.0) == 3.0

    attempts = {"forecast": 0}
    base_om = _mock_open_meteo_handler()

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/forecast":
            attempts["forecast"] += 1
            if attempts["forecast"] == 1:
                raise httpx.ReadTimeout("simulated timeout", request=request)
        return base_om.handle_request(request)

    async def _sleep(_: float) -> None:
        return None

    async def _run() -> WeatherSnapshot:
        cfg = WeatherStationConfig(
            site=SiteConfig(name="Test", latitude=47.35, longitude=-120.68, timezone="America/Los_Angeles"),
            sources=SourcesConfig(
                open_meteo=OpenMeteoSourceConfig(air_quality=False),
                astronomy=AstronomySourceConfig(enabled=False, aurora=False),
            ),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(flaky_handler)) as om_http:
            return await build_weather_snapshot(
                cfg,
                clients=SourceClients(open_meteo=OpenMeteoClient(client=om_http, max_retries=2, sleep=_sleep)),
                now=FIXED_NOW,
            )

    snap = asyncio.run(_run())
    assert attempts["forecast"] == 2
    assert snap.source_status["open_meteo"].status == "ok"


def test_custom_source_adapter_composition_and_isolation() -> None:
    class _FailingAdapter:
        name = "custom_sensor"

        def is_enabled(self, ctx: SourceContext) -> bool:
            return True

        async def fetch(self, ctx: SourceContext) -> SourceResult:
            raise RuntimeError("sensor disconnected")

        def carryover(self, ctx: SourceContext, error: str) -> SourceResult | None:
            return None

    class _HealthyAdapter:
        name = "custom_ok"

        def is_enabled(self, ctx: SourceContext) -> bool:
            return True

        async def fetch(self, ctx: SourceContext) -> SourceResult:
            return SourceResult(
                name=self.name,
                status=SourceStatus(status="ok", fetched_at_utc=ctx.generated_at_utc),
                contribution=SourceContribution(),
            )

        def carryover(self, ctx: SourceContext, error: str) -> SourceResult | None:
            return None

    cfg = WeatherStationConfig(
        site=SiteConfig(name="Adapter Test", latitude=47.0, longitude=-120.0, timezone="UTC")
    )
    snap = asyncio.run(
        build_weather_snapshot(
            cfg,
            adapters=[_FailingAdapter(), _HealthyAdapter()],
            now=FIXED_NOW,
        )
    )
    assert snap.source_status["custom_sensor"].status == "offline"
    assert snap.source_status["custom_sensor"].error == "sensor disconnected"
    assert snap.source_status["custom_ok"].status == "ok"


def test_nws_lat_lon_auto_discovery_and_explicit_disable() -> None:
    seattle_cfg = WeatherStationConfig.load(REPO_ROOT / "sites" / "seattle.json", env={})
    assert seattle_cfg.site.slug == "seattle"
    assert seattle_cfg.sources.nws.is_enabled is True
    assert seattle_cfg.sources.nws.alert_zones == ()
    assert seattle_cfg.sources.nws.snow_zones == ()

    seen_paths: list[str] = []

    def nws_auto_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path.startswith("/points/"):
            return httpx.Response(
                200,
                json={
                    "geometry": {"coordinates": [-122.3321, 47.6062]},
                    "properties": {
                        "gridId": "SEW",
                        "gridX": 124,
                        "gridY": 67,
                        "forecast": "https://api.weather.gov/gridpoints/SEW/124,67/forecast",
                        "forecastHourly": "https://api.weather.gov/gridpoints/SEW/124,67/forecast/hourly",
                        "forecastGridData": "https://api.weather.gov/gridpoints/SEW/124,67",
                        "forecastZone": "https://api.weather.gov/zones/forecast/WAZ558",
                    },
                },
            )
        if request.url.path == "/alerts/active" and request.url.params.get("zone") == "WAZ558":
            return httpx.Response(200, json={"features": []})
        if request.url.path == "/zones/forecast/WAZ558":
            return httpx.Response(
                200,
                json={"properties": {"id": "WAZ558", "name": "Seattle and Vicinity", "forecastOffices": ["https://api.weather.gov/offices/SEW"]}},
            )
        if request.url.path == "/zones/forecast/WAZ558/forecast":
            return httpx.Response(
                200,
                json={
                    "properties": {
                        "updated": "2026-12-27T17:00:00+00:00",
                        "periods": [{"number": 1, "name": "Today", "detailedForecast": "Rain likely."}],
                    }
                },
            )
        raise AssertionError(f"Unexpected NWS path: {request.url}")

    async def _run() -> WeatherSnapshot:
        async with (
            httpx.AsyncClient(transport=_mock_open_meteo_handler(snow_depth_m=0.0, temp_c=8.0)) as om_http,
            httpx.AsyncClient(base_url="https://api.weather.gov", transport=httpx.MockTransport(nws_auto_handler)) as nws_http,
            httpx.AsyncClient(transport=_mock_swpc_handler()) as swpc_http,
        ):
            return await build_weather_snapshot(
                seattle_cfg,
                clients=SourceClients(
                    open_meteo=OpenMeteoClient(client=om_http, max_retries=0),
                    nws=NWSClient("(test, test@example.com)", client=nws_http, max_retries=0),
                    swpc=SWPCClient(client=swpc_http, max_retries=0),
                ),
                now=FIXED_NOW,
            )

    snap = asyncio.run(_run())
    assert any(p.startswith("/points/") for p in seen_paths)
    assert snap.source_status["nws"].status == "ok"
    assert snap.location.nws_alert_zones == ["WAZ558"]
    assert snap.location.nws_snow_zones == ["WAZ558"]
    assert "WAZ558" in snap.forecast.nws_zones

    # Explicit enabled=False overrides configured zones
    disabled_nws = seattle_cfg.model_copy(
        update={
            "sources": seattle_cfg.sources.model_copy(
                update={"nws": NWSSourceConfig(enabled=False, alert_zones=("WAZ558",))}
            )
        }
    )
    assert disabled_nws.sources.nws.is_enabled is False


def test_open_meteo_adapter_fetches_extra_day_for_overnight_low() -> None:
    requested_days: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_days.append(request.url.params["forecast_days"])
        return httpx.Response(
            200,
            json={
                "latitude": 47.35,
                "longitude": -120.68,
                "elevation": 1308.0,
                "timezone": "America/Los_Angeles",
                "utc_offset_seconds": -28800,
                "hourly_units": {"temperature_2m": "°C"},
                "hourly": {
                    "time": [
                        "2026-12-27T13:00",
                        "2026-12-27T21:00",
                        "2026-12-28T05:00",
                        "2026-12-28T13:00",
                        "2026-12-28T22:00",
                        "2026-12-29T04:00",
                    ],
                    "temperature_2m": [1.0, -2.0, -5.0, 2.0, -1.0, -6.5],
                },
                "daily_units": {"temperature_2m_max": "°C", "temperature_2m_min": "°C"},
                "daily": {
                    "time": ["2026-12-27", "2026-12-28", "2026-12-29"],
                    "temperature_2m_max": [1.0, 2.0, 3.0],
                    "temperature_2m_min": [-2.0, -5.0, -6.5],
                },
            },
        )

    async def _run(forecast_days: int) -> WeatherSnapshot:
        cfg = WeatherStationConfig(
            site=SiteConfig(
                name="Test Pass",
                latitude=47.35,
                longitude=-120.68,
                elevation_m=1308,
                timezone="America/Los_Angeles",
            ),
            sources=SourcesConfig(
                open_meteo=OpenMeteoSourceConfig(
                    enabled=True,
                    air_quality=False,
                    forecast_days=forecast_days,
                    past_days=0,
                ),
                astronomy=AstronomySourceConfig(enabled=False),
            ),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as om_http:
            return await build_weather_snapshot(
                cfg,
                clients=SourceClients(open_meteo=OpenMeteoClient(client=om_http, max_retries=0)),
                now=FIXED_NOW,
            )

    snap = asyncio.run(_run(2))
    assert requested_days == ["3"]
    assert [pt.date for pt in snap.forecast.open_meteo_daily] == ["2026-12-27", "2026-12-28"]
    assert snap.forecast.open_meteo_daily[0].daytime_temperature_max == 1.0
    assert snap.forecast.open_meteo_daily[0].overnight_temperature_min == -5.0
    assert snap.forecast.open_meteo_daily[1].daytime_temperature_max == 2.0
    assert snap.forecast.open_meteo_daily[1].overnight_temperature_min == -6.5

    asyncio.run(_run(16))
    assert requested_days == ["3", "16"]
