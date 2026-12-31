"""Offline deterministic unit tests for the astronomy package (SWPC, astral, meteor showers)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from weatherstation.sources.astronomy import (
    METEOR_SHOWER_CATALOG,
    SWPCAPIError,
    SWPCClient,
    classify_moon_interference,
    compute_sun_moon,
    fetch_astronomy_snapshot,
    get_meteor_showers,
    load_meteor_shower_catalog,
    lon_to_ovation_grid,
    moon_illumination_from_phase,
    moon_phase_name,
    parse_ovation_aurora,
    parse_solar_wind,
    solar_longitude_to_utc,
)
from weatherstation.sources.astronomy.swpc import (
    ALERTS_PATH,
    KP_1M_PATH,
    KP_3H_PATH,
    KP_FORECAST_PATH,
    NOAA_SCALES_PATH,
    OVATION_PATH,
    RTSW_MAG_PATH,
    RTSW_WIND_PATH,
)
from weatherstation_units import Length

BLEWETT_LAT = 47.3482
BLEWETT_LON = -120.6734
BLEWETT_ELEV = Length.from_m(1308)
FIXED_NOW = datetime(2026, 12, 27, 18, 0, 0, tzinfo=timezone.utc)


def _base_swpc_fixtures() -> dict[str, Any]:
    return {
        KP_1M_PATH: [
            {"time_tag": "2026-12-27T17:37:00", "kp_index": 4, "estimated_kp": 4.33, "kp": "4P"},
            {"time_tag": "2026-12-27T17:38:00", "kp_index": 5, "estimated_kp": 5.33, "kp": "5P"},
        ],
        KP_3H_PATH: [
            {"time_tag": "2026-12-27T15:00:00", "Kp": 4.67, "a_running": 32, "station_count": 8},
        ],
        KP_FORECAST_PATH: [
            {"time_tag": "2026-12-27T15:00:00", "kp": 4.67, "observed": "observed", "noaa_scale": None},
            {"time_tag": "2026-12-27T21:00:00", "kp": 5.67, "observed": "estimated", "noaa_scale": "G1"},
            {"time_tag": "2026-12-28T03:00:00", "kp": 6.33, "observed": "predicted", "noaa_scale": "G2"},
            {"time_tag": "2026-12-31T12:00:00", "kp": 8.0, "observed": "predicted", "noaa_scale": "G4"},
        ],
        NOAA_SCALES_PATH: {
            "0": {"DateStamp": "2026-12-27", "TimeStamp": "17:38:00", "G": {"Scale": "1", "Text": "minor"}},
            "1": {"DateStamp": "2026-12-27", "TimeStamp": "17:38:00", "G": {"Scale": "1", "Text": "minor"}},
            "2": {"DateStamp": "2026-12-28", "TimeStamp": "00:00:00", "G": {"Scale": "2", "Text": "moderate"}},
            "3": {"DateStamp": "2026-12-29", "TimeStamp": "00:00:00", "G": {"Scale": "0", "Text": "none"}},
        },
        ALERTS_PATH: [
            {
                "product_id": "EF3A",
                "issue_datetime": "2026-12-27 17:00:00.000",
                "message": "CONTINUED ALERT: Electron 2MeV Integral Flux exceeded 1,000pfu",
            },
            {
                "product_id": "K05W",
                "issue_datetime": "2026-12-27 16:30:00.000",
                "message": (
                    "Space Weather Message Code: WARK05\r\n"
                    "WARNING: Geomagnetic K-index of 5 expected\r\n"
                    "Valid From: 2026 Dec 27 1630 UTC\r\n"
                    "Valid To: 2026 Dec 28 0600 UTC\r\n"
                ),
            },
            {
                "product_id": "K04W",
                "issue_datetime": "2026-12-20 01:00:00.000",
                "message": (
                    "WARNING: Geomagnetic K-index of 4 expected\r\n"
                    "Valid From: 2026 Dec 20 0100 UTC\r\n"
                    "Valid To: 2026 Dec 20 1200 UTC\r\n"
                ),
            },
        ],
        OVATION_PATH: {
            "Observation Time": "2026-12-27T17:32:00Z",
            "Forecast Time": "2026-12-27T18:41:00Z",
            "Data Format": "[Longitude, Latitude, Aurora]",
            "coordinates": [
                [239, 47, 18],
                [237, 48, 22],
                [239, 50, 44],
                [241, 52, 61],
                [242, 52, 95],  # outside lon 237..241
                [239, 53, 99],  # outside lat 48..52
            ],
        },
        RTSW_MAG_PATH: [
            {
                "time_tag": "2026-12-27T17:37:00",
                "active": False,
                "source": "ACE",
                "bt": 9.0,
                "bz_gsm": -3.0,
            },
            {
                "time_tag": "2026-12-27T17:37:00",
                "active": True,
                "source": "SOLAR1",
                "bt": 11.4,
                "bz_gsm": -8.6,
            },
        ],
        RTSW_WIND_PATH: [
            {
                "time_tag": "2026-12-27T17:35:00",
                "active": True,
                "source": "SOLAR1",
                "proton_speed": 612.5,
                "proton_density": 7.4,
            },
        ],
    }


def _make_mock_client(
    responses: dict[str, Any],
    *,
    error_status: dict[str, int] | None = None,
) -> SWPCClient:
    error_status = error_status or {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in error_status:
            return httpx.Response(error_status[path], text="upstream failure")
        if path in responses:
            return httpx.Response(200, json=responses[path])
        return httpx.Response(404, text="not found")

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SWPCClient(client=async_client, max_retries=0, retry_backoff_seconds=0.0)


def test_ovation_lon_conversion_and_north_horizon_aggregation() -> None:
    assert lon_to_ovation_grid(BLEWETT_LON) == 239
    assert lon_to_ovation_grid(-0.2) == 0
    assert lon_to_ovation_grid(-1.0) == 359

    ovation = parse_ovation_aurora(_base_swpc_fixtures()[OVATION_PATH], BLEWETT_LAT, BLEWETT_LON)
    assert ovation.site_lon_360 == 239
    assert ovation.site_lat == 47
    assert ovation.overhead_probability == 18
    assert ovation.north_horizon_max_probability == 61
    assert ovation.observation_time == datetime(2026, 12, 27, 17, 32, tzinfo=timezone.utc)
    assert ovation.forecast_time == datetime(2026, 12, 27, 18, 41, tzinfo=timezone.utc)


def test_ovation_wraparound_across_prime_meridian() -> None:
    payload = {
        "coordinates": [
            [0, 60, 12],
            [358, 63, 77],
            [2, 65, 55],
        ],
    }
    ovation = parse_ovation_aurora(payload, 60.0, 0.0)
    assert ovation.site_lon_360 == 0
    assert ovation.overhead_probability == 12
    assert ovation.north_horizon_max_probability == 77


def test_swpc_full_snapshot_and_alert_filtering() -> None:
    async def _run() -> None:
        client = _make_mock_client(_base_swpc_fixtures())
        snap = await client.get_aurora_snapshot(BLEWETT_LAT, BLEWETT_LON, now=FIXED_NOW)
        await client.client.aclose()

        assert snap.observed_kp == 5.33
        assert snap.observed_kp_time == datetime(2026, 12, 27, 17, 38, tzinfo=timezone.utc)
        assert snap.current_g_scale == 1
        assert snap.current_g_text == "minor"
        assert snap.forecast_g_scale_max == 2
        # Point on Dec 31 (beyond +72h window) must be excluded.
        assert snap.forecast_kp_max == 6.33
        assert len(snap.kp_forecast) == 3

        # Only active geomagnetic alert K05W should survive (EF3A is non-geomagnetic, K04W expired).
        assert len(snap.active_alerts) == 1
        alert = snap.active_alerts[0]
        assert alert.product_id == "K05W"
        assert "Geomagnetic K-index of 5" in alert.headline
        assert alert.valid_to == datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)
        assert alert.kind == "warning"
        assert alert.g_scale == 1

        assert snap.ovation is not None
        assert snap.ovation.overhead_probability == 18
        assert snap.ovation.north_horizon_max_probability == 61

        assert snap.solar_wind is not None
        assert snap.solar_wind.source == "SOLAR1"
        assert snap.solar_wind.bz_gsm_nt == -8.6
        assert snap.solar_wind.bt_nt == 11.4
        assert snap.solar_wind.speed_kms == 612.5
        assert snap.solar_wind.density_p_cm3 == 7.4
        assert snap.feed_errors == {}

    asyncio.run(_run())


def test_swpc_best_effort_subfeed_errors_are_propagated() -> None:
    async def _run() -> None:
        client = _make_mock_client(
            _base_swpc_fixtures(),
            error_status={
                OVATION_PATH: 503,
                RTSW_MAG_PATH: 500,
                RTSW_WIND_PATH: 502,
            },
        )
        snap = await client.get_aurora_snapshot(BLEWETT_LAT, BLEWETT_LON, now=FIXED_NOW)
        await client.client.aclose()

        # Core Kp/G-scale/alerts still succeed.
        assert snap.observed_kp == 5.33
        assert snap.current_g_scale == 1
        assert len(snap.active_alerts) == 1

        # Best-effort sub-feed failures are explicitly surfaced for UI rendering.
        assert snap.ovation is None
        assert snap.solar_wind is None
        assert set(snap.feed_errors.keys()) == {"ovation", "rtsw_mag", "rtsw_wind"}
        assert "503" in snap.feed_errors["ovation"]
        assert "500" in snap.feed_errors["rtsw_mag"]
        assert "502" in snap.feed_errors["rtsw_wind"]

    asyncio.run(_run())


def test_swpc_kp_3h_fallback_and_legacy_tabular_format() -> None:
    fixtures = _base_swpc_fixtures()
    fixtures[KP_3H_PATH] = [
        ["time_tag", "Kp", "a_running", "station_count"],
        ["2026-12-27 12:00:00.000", "3.67", "18", "8"],
    ]
    fixtures[KP_FORECAST_PATH] = [
        ["time_tag", "kp", "observed", "noaa_scale"],
        ["2026-12-27 21:00:00", "5.00", "predicted", "G1"],
    ]

    async def _run() -> None:
        client = _make_mock_client(fixtures, error_status={KP_1M_PATH: 503})
        snap = await client.get_aurora_snapshot(BLEWETT_LAT, BLEWETT_LON, now=FIXED_NOW)
        await client.client.aclose()

        assert snap.observed_kp == 3.67
        assert snap.forecast_kp_max == 5.0
        assert "kp_1m" in snap.feed_errors

    asyncio.run(_run())


def test_swpc_raises_when_all_core_feeds_fail() -> None:
    async def _run() -> None:
        client = _make_mock_client(
            _base_swpc_fixtures(),
            error_status={
                KP_1M_PATH: 503,
                KP_3H_PATH: 503,
                KP_FORECAST_PATH: 503,
                NOAA_SCALES_PATH: 503,
                ALERTS_PATH: 503,
            },
        )
        with pytest.raises(SWPCAPIError, match="All core NOAA SWPC feeds failed"):
            await client.get_aurora_snapshot(BLEWETT_LAT, BLEWETT_LON, now=FIXED_NOW)
        await client.client.aclose()

    asyncio.run(_run())


def test_swpc_retries_transient_http_503() -> None:
    attempts = 0
    fixtures = _base_swpc_fixtures()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.url.path == KP_1M_PATH:
            attempts += 1
            if attempts == 1:
                return httpx.Response(503, text="temporarily unavailable")
        return httpx.Response(200, json=fixtures[request.url.path])

    async def _run() -> None:
        async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = SWPCClient(client=async_client, max_retries=2, retry_backoff_seconds=0.0)
        snap = await client.get_aurora_snapshot(
            BLEWETT_LAT,
            BLEWETT_LON,
            now=FIXED_NOW,
            include_ovation=False,
            include_solar_wind=False,
        )
        await async_client.aclose()
        assert attempts == 2
        assert snap.observed_kp == 5.33

    asyncio.run(_run())


def test_parse_solar_wind_partial_feed() -> None:
    mag_only = parse_solar_wind(_base_swpc_fixtures()[RTSW_MAG_PATH], None)
    assert mag_only is not None
    assert mag_only.bz_gsm_nt == -8.6
    assert mag_only.speed_kms is None


def test_celestial_winter_vs_summer_at_blewett_pass() -> None:
    winter = compute_sun_moon(
        BLEWETT_LAT,
        BLEWETT_LON,
        elevation=BLEWETT_ELEV,
        tz_name="America/Los_Angeles",
        target_date=date(2026, 12, 21),
    )
    summer = compute_sun_moon(
        BLEWETT_LAT,
        BLEWETT_LON,
        elevation=BLEWETT_ELEV,
        tz_name="America/Los_Angeles",
        target_date=date(2026, 6, 21),
    )

    assert winter.sunrise is not None and winter.sunrise.tzinfo == timezone.utc
    assert winter.sunset is not None and winter.sunset.tzinfo == timezone.utc
    assert winter.darkness_window is not None
    assert winter.darkness_window.kind == "astronomical"
    assert winter.darkness_window.start < winter.darkness_window.end

    assert summer.sunrise is not None and summer.sunset is not None
    assert summer.darkness_window is not None
    assert summer.darkness_window.start < summer.darkness_window.end
    assert summer.darkness_window.start >= summer.sunset

    winter_dark_hours = (winter.darkness_window.end - winter.darkness_window.start).total_seconds() / 3600.0
    summer_dark_hours = (summer.darkness_window.end - summer.darkness_window.start).total_seconds() / 3600.0
    assert winter_dark_hours > 10.0
    assert summer_dark_hours < winter_dark_hours


def test_moon_phase_helpers() -> None:
    assert moon_illumination_from_phase(0.0) == 0.0
    assert moon_illumination_from_phase(7.0) == 50.0
    assert moon_illumination_from_phase(14.0) == 100.0
    assert moon_phase_name(0.2) == "New Moon"
    assert moon_phase_name(7.0) == "First Quarter"
    assert moon_phase_name(14.0) == "Full Moon"
    assert moon_phase_name(21.0) == "Last Quarter"
    assert classify_moon_interference(15.0) == "low"
    assert classify_moon_interference(50.0) == "moderate"
    assert classify_moon_interference(85.0) == "high"


def test_meteor_showers_perseids_geminids_and_quadrantids_year_wrap() -> None:
    aug_showers = get_meteor_showers(date(2026, 8, 13))
    per = next(s for s in aug_showers if s.code == "PER")
    assert per.name == "Perseids"
    assert per.status == "peak"
    assert per.days_to_peak == 0
    assert per.zhr == 100
    assert per.details_url.startswith("https://")
    assert per.moon_interference in {"low", "moderate", "high"}

    dec_showers = get_meteor_showers(date(2026, 12, 13))
    gem = next(s for s in dec_showers if s.code == "GEM")
    assert gem.name == "Geminids"
    assert gem.status == "peak"
    assert abs(gem.days_to_peak) <= 1
    assert gem.zhr == 120
    # Ursids start Dec 17 -> upcoming within 14 days.
    assert any(s.code == "URS" and s.status == "upcoming" for s in dec_showers)

    # Quadrantids cross Dec 28 -> Jan 12; the 2027 peak falls on Jan 4 UTC (Jan 3 evening PST).
    late_dec = get_meteor_showers(date(2026, 12, 30))
    qua_dec = next(s for s in late_dec if s.code == "QUA")
    assert qua_dec.status == "active"
    assert qua_dec.peak_date == date(2027, 1, 4)
    assert qua_dec.days_to_peak == 5

    early_jan = get_meteor_showers(date(2027, 1, 4))
    qua_jan = next(s for s in early_jan if s.code == "QUA")
    assert qua_jan.status == "peak"
    assert qua_jan.active_start == date(2026, 12, 28)
    assert qua_jan.days_to_peak == 0


def test_fetch_astronomy_snapshot_end_to_end() -> None:
    async def _run() -> None:
        client = _make_mock_client(_base_swpc_fixtures())
        snap = await fetch_astronomy_snapshot(
            BLEWETT_LAT,
            BLEWETT_LON,
            elevation=BLEWETT_ELEV,
            now=FIXED_NOW,
            swpc_client=client,
        )
        await client.client.aclose()

        assert snap.fetched_at == FIXED_NOW
        assert snap.sun_moon.local_date == date(2026, 12, 27)
        # Yesterday's window has ended by 18:00Z, so the list starts with tonight.
        assert len(snap.upcoming_darkness_windows) == 8
        assert snap.upcoming_darkness_windows[0].local_date == date(2026, 12, 27)
        assert all(w.moon_illumination_pct is not None for w in snap.upcoming_darkness_windows)
        assert len(snap.upcoming_lunar_times) == 3
        assert [lt.local_date for lt in snap.upcoming_lunar_times] == [
            date(2026, 12, 27),
            date(2026, 12, 28),
            date(2026, 12, 29),
        ]
        assert all(lt.moonrise is not None and lt.moonrise.tzinfo == timezone.utc for lt in snap.upcoming_lunar_times)
        assert all(lt.moonset is not None and lt.moonset.tzinfo == timezone.utc for lt in snap.upcoming_lunar_times)
        assert snap.aurora is not None
        assert snap.aurora.observed_kp == 5.33
        qua = next(s for s in snap.meteor_showers if s.code == "QUA")
        assert qua.peak_darkness_window is not None
        # 2027 Quadrantids peak at ~19:40 PST on Jan 3, inside that night's darkness.
        assert qua.peak_occurs_in_darkness is True

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("solar_longitude", "year", "imo_peak"),
    [
        # IMO calendar maxima (J2000.0 solar longitude).
        (283.15, 2026, datetime(2026, 1, 3, 21, tzinfo=timezone.utc)),  # Quadrantids
        (262.2, 2025, datetime(2025, 12, 14, 8, tzinfo=timezone.utc)),  # Geminids
        (262.2, 2026, datetime(2026, 12, 14, 14, tzinfo=timezone.utc)),  # Geminids
    ],
)
def test_solar_longitude_to_utc_matches_imo_peaks(solar_longitude: float, year: int, imo_peak: datetime) -> None:
    assert abs(solar_longitude_to_utc(solar_longitude, year) - imo_peak) <= timedelta(hours=1)


def test_meteor_peak_darkness_overlap_sharp_vs_broad() -> None:
    # 2026 Quadrantids peak at 2026-01-03 ~21:30 UTC (13:30 PST) with a sharp 6h window (±3h),
    # so the core peak occurs in daylight at Blewett Pass and misses the evening's darkness.
    jan3_sun = compute_sun_moon(
        BLEWETT_LAT,
        BLEWETT_LON,
        elevation=BLEWETT_ELEV,
        tz_name="America/Los_Angeles",
        target_date=date(2026, 1, 3),
    )
    jan3_showers = get_meteor_showers(date(2026, 1, 3), darkness_window=jan3_sun.darkness_window)
    qua = next(s for s in jan3_showers if s.code == "QUA")
    assert qua.peak_utc is not None
    assert qua.peak_duration_hours == 6.0
    assert qua.peak_overlaps_darkness is False

    # 2026 Perseids peak at 2026-08-13 ~02:00 UTC (19:00 PDT Aug 12) with a 24h window (±12h),
    # which overlaps the dark window on the night of Aug 12-13 at Blewett Pass.
    aug11_sun = compute_sun_moon(
        BLEWETT_LAT,
        BLEWETT_LON,
        elevation=BLEWETT_ELEV,
        tz_name="America/Los_Angeles",
        target_date=date(2026, 8, 12),
    )
    aug11_showers = get_meteor_showers(date(2026, 8, 12), darkness_window=aug11_sun.darkness_window)
    per = next(s for s in aug11_showers if s.code == "PER")
    assert per.peak_utc is not None
    assert per.peak_duration_hours == 24.0
    assert per.peak_overlaps_darkness is True

    # 2026 Geminids peak at 2026-12-14 ~13:40 UTC (05:40 PST) — inside Dec 13-14 darkness.
    dec13_sun = compute_sun_moon(
        BLEWETT_LAT,
        BLEWETT_LON,
        elevation=BLEWETT_ELEV,
        tz_name="America/Los_Angeles",
        target_date=date(2026, 12, 13),
    )
    dec13_showers = get_meteor_showers(date(2026, 12, 13), darkness_window=dec13_sun.darkness_window)
    gem = next(s for s in dec13_showers if s.code == "GEM")
    assert gem.peak_overlaps_darkness is True


def test_meteor_catalog_monthly_cache_and_fallback(tmp_path) -> None:
    remote_payload = {
        "showers": [
            {
                "code": "PER",
                "name": "Perseids",
                "zhr": 105,
                "url": "https://meteorshowercal.com/showers/perseids/",
                "solLongPeak": 140.0,
                "active": {"start": "07-17", "end": "08-24"},
            }
        ]
    }
    cache_file = tmp_path / "meteor_showers.json"

    async def _run() -> None:
        calls = 0

        def ok_handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200, json=remote_payload)

        # 1. Cache miss -> fetches once and writes cache.
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as http:
            entries, err = await load_meteor_shower_catalog(cache_file, max_age_days=30, client=http)
        assert err is None
        assert calls == 1
        assert cache_file.exists()
        assert len(entries) == 1
        assert entries[0].code == "PER"
        assert entries[0].zhr == 105
        assert entries[0].details_url == "https://meteorshowercal.com/showers/perseids/"

        # 2. Fresh cache (< 30 days) -> zero HTTP requests.
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as http:
            entries2, err2 = await load_meteor_shower_catalog(cache_file, max_age_days=30, client=http)
        assert err2 is None
        assert calls == 1
        assert entries2 == entries

        # 3. Stale cache (>= 30 days) + remote 503 -> falls back to stale cache and reports error.
        def fail_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="unavailable")

        future_now = datetime.now(timezone.utc) + timedelta(days=31)
        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as http:
            entries3, err3 = await load_meteor_shower_catalog(
                cache_file, max_age_days=30, client=http, now=future_now
            )
        assert err3 is not None and "503" in err3
        assert entries3 == entries

        # 4. Missing cache + remote 503 -> falls back to embedded METEOR_SHOWER_CATALOG.
        missing_cache = tmp_path / "missing.json"
        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as http:
            entries4, err4 = await load_meteor_shower_catalog(missing_cache, max_age_days=30, client=http)
        assert err4 is not None
        assert entries4 == METEOR_SHOWER_CATALOG

    asyncio.run(_run())


def test_swpc_watch_daily_g_scale_and_potential_impacts() -> None:
    from weatherstation.sources.astronomy.swpc import _parse_geomagnetic_alerts

    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    payload = [
        {
            "product_id": "A20F",
            "issue_datetime": "2026-12-30 10:00:00.000",
            "message": (
                "Space Weather Message Code: WATA30\r\n"
                "WATCH: Geomagnetic Storm Category G2 Predicted\r\n"
                "Highest Storm Level Predicted by Day:\r\n"
                "Dec 31:  G2 (Moderate)\r\n"
                "Jan 01:  G1 (Minor)\r\n"
                "Jan 02:  None (Below G1)\r\n"
                "Potential Impacts: Area of impact primarily poleward of 55 degrees.\r\n"
            ),
        },
        {
            "product_id": "K04W",
            "issue_datetime": "2026-12-30 11:00:00.000",
            "message": (
                "WARNING: Geomagnetic K-index of 4 expected\r\n"
                "Valid From: 2026 Dec 30 1100 UTC\r\n"
                "Valid To: 2026 Dec 31 0000 UTC\r\n"
                "Potential Impacts: G1 or higher mentions here must not inflate g_scale.\r\n"
            ),
        },
    ]
    alerts = _parse_geomagnetic_alerts(payload, now=now)
    by_id = {a.product_id: a for a in alerts}

    watch = by_id["A20F"]
    assert watch.kind == "watch"
    assert watch.g_scale == 2
    assert watch.daily_g_scale == (
        (date(2026, 12, 31), 2),
        (date(2027, 1, 1), 1),
        (date(2027, 1, 2), 0),
    )
    assert watch.valid_from == datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc)
    assert watch.valid_to == datetime(2027, 1, 3, 0, 0, tzinfo=timezone.utc)

    warn = by_id["K04W"]
    assert warn.kind == "warning"
    assert warn.g_scale == 0
