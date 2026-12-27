import asyncio
import json
import math
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from weatherstation import (
    SiteConfig,
    SourceStatus,
    load_site_config,
    round_opt,
    to_deterministic_json,
    to_utc_iso,
)
from weatherstation_nws import NWSAPIError, NWSClient


def test_site_config_defaults() -> None:
    cfg = SiteConfig()
    assert cfg.site_name == "Old Blewett Pass"
    assert cfg.latitude == 47.3482
    assert cfg.longitude == -120.6734
    assert cfg.elevation_m == 1308
    assert cfg.elevation.m == 1308.0
    assert cfg.timezone == "America/Los_Angeles"
    assert cfg.nws_alert_zones == ("WAZ523", "WAZ048")
    assert cfg.nws_snow_zones == ("WAZ523", "WAZ048")
    assert cfg.snow_level_threshold_m == 1524
    assert cfg.snow_level_threshold.m == 1524.0
    assert cfg.snotel_triplet == "352:WA:SNTL"
    assert cfg.cwop_station_id == "GW3895"
    assert cfg.madis_station_id == "G3895"
    assert cfg.cadence_minutes == 60


def test_site_config_file_and_env_precedence(tmp_path: Path) -> None:
    config_file = tmp_path / "site.json"
    config_file.write_text(
        json.dumps(
            {
                "site_name": "Custom Pass",
                "elevation_m": 1350,
                "nws_alert_zones": ["waz523", "waz048"],
                "cadence_minutes": 30,
            }
        ),
        encoding="utf-8",
    )

    cfg = load_site_config(
        config_path=config_file,
        env={
            "WEATHERSTATION_ELEVATION_M": "1400",
            "WEATHERSTATION_NWS_SNOW_ZONES": "WAZ523",
            "WEATHERSTATION_CADENCE_MINUTES": "15",
        },
    )
    assert cfg.site_name == "Custom Pass"
    assert cfg.elevation_m == 1400
    assert cfg.elevation.m == 1400.0
    assert cfg.nws_alert_zones == ("WAZ523", "WAZ048")
    assert cfg.nws_snow_zones == ("WAZ523",)
    assert cfg.cadence_minutes == 15


def test_to_utc_iso_handles_dst_and_formats() -> None:
    la_tz = ZoneInfo("America/Los_Angeles")
    # Winter (PST = UTC-8)
    assert to_utc_iso(datetime(2026, 1, 15, 8, 30, tzinfo=la_tz)) == "2026-01-15T16:30:00Z"
    # Summer (PDT = UTC-7)
    assert to_utc_iso(datetime(2026, 7, 15, 8, 30, tzinfo=la_tz)) == "2026-07-15T15:30:00Z"
    # ISO string with offset and microseconds
    assert to_utc_iso("2026-07-15T08:30:00.123456-07:00") == "2026-07-15T15:30:00Z"
    # ISO Z string
    assert to_utc_iso("2026-12-26T20:00:00Z") == "2026-12-26T20:00:00Z"
    # Space-separated naive with explicit default_tz
    assert to_utc_iso("2026-07-15 08:30", default_tz=la_tz) == "2026-07-15T15:30:00Z"
    # Date-only
    assert to_utc_iso(date(2026, 2, 21)) == "2026-02-21T00:00:00Z"
    assert to_utc_iso(None) is None
    assert to_utc_iso("   ") is None


def test_round_opt_and_deterministic_json() -> None:
    assert round_opt(None) is None
    assert round_opt(float("nan")) is None
    assert round_opt(float("inf")) is None
    assert round_opt(-0.001, 1) == 0.0
    assert round_opt(32.46, 1) == 32.5

    status = SourceStatus(
        status="degraded",
        fetched_at_utc="2026-12-26T20:00:00Z",
        error="ovation unavailable",
        sub_sources={
            "ovation": SourceStatus(status="offline", error="HTTP 503"),
            "kp": SourceStatus(status="ok", data_timestamp_utc="2026-12-26T19:55:00Z"),
        },
    )

    payload_a = {"z": 1, "a": {"b": "47°20'", "a": status}}
    payload_b = {"a": {"a": status, "b": "47°20'"}, "z": 1}

    out_a = to_deterministic_json(payload_a)
    out_b = to_deterministic_json(payload_b)
    assert out_a == out_b
    assert out_a.endswith("\n")
    assert "47°20'" in out_a  # ensure_ascii=False
    assert "\n  " in out_a  # indent=2 multi-line


def test_nws_client_retries_on_429_503_and_transport_error() -> None:
    async def _run() -> None:
        attempts = 0
        sleeps: list[float] = []

        async def _fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(429, headers={"Retry-After": "1"}, json={"detail": "rate limited"})
            if attempts == 2:
                return httpx.Response(503, json={"detail": "upstream busy"})
            return httpx.Response(
                200,
                json={"properties": {"periods": []}},
            )

        async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = NWSClient(
            "(example.com, dev@example.com)",
            client=async_client,
            max_retries=2,
            retry_backoff_seconds=0.25,
            sleep=_fake_sleep,
        )
        forecast = await client.get_zone_forecast("forecast", "WAZ523")
        assert forecast.periods == []
        assert attempts == 3
        assert sleeps == [1.0, 0.5]
        await async_client.aclose()

    asyncio.run(_run())


def test_nws_client_retries_transport_error_and_stops_on_404() -> None:
    async def _run() -> None:
        transport_calls = 0

        async def _no_sleep(_: float) -> None:
            return None

        def transport_handler(request: httpx.Request) -> httpx.Response:
            nonlocal transport_calls
            transport_calls += 1
            if transport_calls == 1:
                raise httpx.ConnectTimeout("timed out")
            return httpx.Response(200, json={"features": []})

        async_client = httpx.AsyncClient(transport=httpx.MockTransport(transport_handler))
        client = NWSClient(
            "(example.com, dev@example.com)",
            client=async_client,
            max_retries=2,
            retry_backoff_seconds=0.0,
            sleep=_no_sleep,
        )
        alerts = await client.get_active_alerts(zone="WAZ523")
        assert alerts == []
        assert transport_calls == 2
        await async_client.aclose()

        # Non-retryable 404 must fail immediately without retries.
        not_found_calls = 0

        def not_found_handler(request: httpx.Request) -> httpx.Response:
            nonlocal not_found_calls
            not_found_calls += 1
            return httpx.Response(404, json={"detail": "not found"})

        async_client_404 = httpx.AsyncClient(transport=httpx.MockTransport(not_found_handler))
        client_404 = NWSClient(
            "(example.com, dev@example.com)",
            client=async_client_404,
            max_retries=2,
            retry_backoff_seconds=0.0,
            sleep=_no_sleep,
        )
        with pytest.raises(NWSAPIError) as exc_info:
            await client_404.get_zone_forecast("fire", "WAZ696")
        assert exc_info.value.status_code == 404
        assert not_found_calls == 1
        await async_client_404.aclose()

    asyncio.run(_run())
