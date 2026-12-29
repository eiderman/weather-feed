import asyncio
import json
import math
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from pydantic import ValidationError

from weatherstation import (
    SiteConfig,
    SourceStatus,
    WeatherStationConfig,
    load_config,
    round_opt,
    to_deterministic_json,
    to_utc_iso,
)
from weatherstation.migrate import parse_dotenv_file, translate_legacy_config
from weatherstation_nws import NWSAPIError, NWSClient


def test_config_requires_explicit_site_and_rejects_typos() -> None:
    # No hardcoded Old Blewett Pass defaults in library code
    with pytest.raises(ValidationError):
        WeatherStationConfig()  # type: ignore[call-arg]

    # Minimal worldwide Open-Meteo-only config
    cfg = WeatherStationConfig(
        site=SiteConfig(name="Chamonix", latitude=45.9237, longitude=6.8694, timezone="Europe/Paris")
    )
    assert cfg.site.name == "Chamonix"
    assert cfg.site.elevation is None
    assert cfg.sources.open_meteo.enabled is True
    assert cfg.sources.nws.is_enabled is False
    assert cfg.sources.cwop.enabled is False
    assert cfg.sources.snotel.enabled is False
    assert cfg.publish.cadence_minutes == 60

    # Strict extra="forbid" catches config typos
    with pytest.raises(ValidationError):
        WeatherStationConfig.model_validate(
            {
                "site": {
                    "name": "Typo Pass",
                    "latitude": 47.0,
                    "longitude": -120.0,
                    "timezone": "UTC",
                    "elevaton_m": 1200,
                }
            }
        )


def test_config_file_and_nested_env_precedence(tmp_path: Path) -> None:
    config_file = tmp_path / "site.json"
    config_file.write_text(
        json.dumps(
            {
                "site": {
                    "name": "Custom Pass",
                    "latitude": 47.35,
                    "longitude": -120.68,
                    "elevation_m": 1350,
                    "timezone": "America/Los_Angeles",
                },
                "sources": {
                    "nws": {
                        "alert_zones": ["waz522", "waz048"],
                    }
                },
                "publish": {
                    "cadence_minutes": 30,
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(
        config_path=config_file,
        env={
            "WEATHERSTATION_SITE__ELEVATION_M": "1400",
            "WEATHERSTATION_SOURCES__NWS__USER_AGENT": "(custom-app, me@example.com)",
            "WEATHERSTATION_SOURCES__NWS__SNOW_ZONES": "WAZ522",
            "WEATHERSTATION_ALERTS__AURORA_KP_MIN": "4.2",
            "WEATHERSTATION_PUBLISH__CADENCE_MINUTES": "15",
            "WEATHERSTATION_PUBLISH__GIT__PUSH": "true",
        },
    )
    assert cfg.site.name == "Custom Pass"
    assert cfg.site.elevation_m == 1400
    assert cfg.site.elevation is not None and cfg.site.elevation.m == 1400.0
    assert cfg.sources.nws.user_agent == "(custom-app, me@example.com)"
    assert cfg.sources.nws.alert_zones == ("WAZ522", "WAZ048")
    assert cfg.sources.nws.snow_zones == ("WAZ522",)
    assert cfg.alerts.aurora_kp_min == 4.2
    assert cfg.publish.cadence_minutes == 15
    assert cfg.publish.git.push is True


def test_legacy_config_and_env_migration(tmp_path: Path) -> None:
    legacy_site = {
        "site_name": "Old Blewett Pass",
        "latitude": 47.3482,
        "longitude": -120.6734,
        "elevation_m": 1308,
        "timezone": "America/Los_Angeles",
        "nws_alert_zones": ["WAZ522", "WAZ048"],
        "nws_snow_zones": ["WAZ522", "WAZ048"],
        "snow_level_threshold_m": 1524,
        "snotel_triplet": "352:WA:SNTL",
        "cwop_station_id": "GW3895",
        "madis_station_id": "G3895",
        "enable_air_quality": True,
        "enable_astronomy": True,
        "enable_aurora": True,
        "cadence_minutes": 60,
    }
    env_file = tmp_path / "legacy.env"
    env_file.write_text(
        "\n".join(
            [
                'NWS_USER_AGENT="(old-blewett, me@example.com)"',
                "SNOTEL_DB_PATH=/data/snotel.sqlite",
                "SNOTEL_DURATION=daily",
                "METEOR_CACHE_PATH=/data/meteors.json",
                "VERIFICATION_DB_PATH=/data/verify.sqlite",
                "WEATHER_GIT_REPO_DIR=/srv/pages",
                "WEATHER_OUTPUT_PATH=/srv/pages/weather.json",
                "WEATHER_SOURCE_TIMEOUT=30",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cfg, rec_env = translate_legacy_config(legacy_site, parse_dotenv_file(env_file))
    assert cfg.site.name == "Old Blewett Pass"
    assert cfg.sources.timeout_seconds == 30.0
    assert cfg.sources.nws.user_agent is None  # kept out of JSON by default
    assert rec_env == {"WEATHERSTATION_SOURCES__NWS__USER_AGENT": "(old-blewett, me@example.com)"}
    assert cfg.sources.snotel.triplet == "352:WA:SNTL"
    assert cfg.sources.snotel.db_path == Path("/data/snotel.sqlite")
    assert cfg.sources.astronomy.meteor_cache_path == Path("/data/meteors.json")
    assert cfg.publish.output_path == Path("/srv/pages/weather.json")
    assert cfg.publish.git.repo_dir == Path("/srv/pages")
    assert cfg.publish.verification_db_path == Path("/data/verify.sqlite")

    # End-to-end CLI migration produces a loadable config + minimal .env
    from weatherstation.cli import main as cli_main

    old_cfg_path = tmp_path / "old_site.json"
    old_cfg_path.write_text(json.dumps(legacy_site), encoding="utf-8")
    new_cfg_path = tmp_path / "new_site.json"
    new_env_path = tmp_path / "new.env"

    rc = cli_main(
        [
            "migrate-config",
            "--old-config",
            str(old_cfg_path),
            "--old-env",
            str(env_file),
            "--out",
            str(new_cfg_path),
            "--out-env",
            str(new_env_path),
        ]
    )
    assert rc == 0
    reloaded = load_config(new_cfg_path, env=parse_dotenv_file(new_env_path))
    assert reloaded.site.name == "Old Blewett Pass"
    assert reloaded.sources.nws.user_agent == "(old-blewett, me@example.com)"
    assert reloaded.sources.snotel.db_path == Path("/data/snotel.sqlite")


def test_load_configs_from_dir_applies_shared_env_and_rejects_duplicate_slugs(tmp_path: Path) -> None:
    from weatherstation import load_configs_from_dir

    (tmp_path / "alpha.json").write_text(
        json.dumps({"site": {"name": "Alpha Peak", "latitude": 47.0, "longitude": -120.0, "timezone": "UTC"}}),
        encoding="utf-8",
    )
    (tmp_path / "beta.json").write_text(
        json.dumps({"site": {"id": "custom_beta", "name": "Beta", "latitude": 46.0, "longitude": -121.0, "timezone": "UTC"}}),
        encoding="utf-8",
    )
    (tmp_path / "index.json").write_text('{"ignored": true}\n', encoding="utf-8")
    (tmp_path / ".hidden.json").write_text('{"ignored": true}\n', encoding="utf-8")

    configs = load_configs_from_dir(
        tmp_path,
        env={"WEATHERSTATION_SOURCES__NWS__USER_AGENT": "(shared-app, dev@example.com)"},
    )
    assert [c.site.slug for c in configs] == ["alpha", "custom_beta"]
    assert all(c.sources.nws.user_agent == "(shared-app, dev@example.com)" for c in configs)

    # Duplicate slug fails cleanly
    (tmp_path / "dup.json").write_text(
        json.dumps({"site": {"id": "alpha", "name": "Dup", "latitude": 45.0, "longitude": -122.0, "timezone": "UTC"}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate site id"):
        load_configs_from_dir(tmp_path, env={})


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
