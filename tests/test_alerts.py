"""Table-driven unit tests for the synthetic alerts engine (weatherstation/alerts.py)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from weatherstation.alerts import (
    DEFAULT_ALERT_THRESHOLDS,
    evaluate_air_quality_alert,
    evaluate_aurora_alert,
    evaluate_heat_solar_alert,
    evaluate_meteor_shower_alerts,
    evaluate_snapshot_alerts,
    evaluate_synthetic_alerts,
    evaluate_wind_gust_alert,
)
from weatherstation.schema import (
    AirQualitySection,
    AstronomySection,
    AuroraSection,
    CurrentConditions,
    DarknessWindowItem,
    ForecastSection,
    GeomagneticAlertItem,
    HourlyForecastItem,
    KpForecastItem,
    LocationInfo,
    MeteorShowerItem,
    NWSAlertItem,
    OvationSummaryItem,
    ResolvedMetric,
    ResolvedWind,
    SnapshotMeta,
    SolarWindItem,
    SunMoonItem,
    WeatherSnapshot,
)

DARK_START = "2026-12-28T02:00:00Z"
DARK_END = "2026-12-28T13:00:00Z"
NIGHT_NOW = datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc)
DAY_NOW = datetime(2026, 12, 27, 20, 0, tzinfo=timezone.utc)
AFTER_DARK_NOW = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)


def _make_astronomy(
    *,
    darkness: DarknessWindowItem | None = DarknessWindowItem(
        start_utc=DARK_START,
        end_utc=DARK_END,
        kind="astronomical",
    ),
    moon_pct: float = 20.0,
    showers: list[MeteorShowerItem] | None = None,
) -> AstronomySection:
    return AstronomySection(
        sun_moon=SunMoonItem(
            local_date="2026-12-27",
            timezone_name="America/Los_Angeles",
            darkness_window=darkness,
            moon_phase_days=4.5,
            moon_phase_name="Waxing Crescent",
            moon_illumination_pct=moon_pct,
        ),
        meteor_showers=showers or [],
    )


def _make_night_forecast(cloud_cover: float | None = 15.0) -> ForecastSection:
    hourly = [
        HourlyForecastItem(time_utc="2026-12-28T03:00:00Z", cloud_cover=cloud_cover),
        HourlyForecastItem(time_utc="2026-12-28T05:00:00Z", cloud_cover=cloud_cover),
        HourlyForecastItem(time_utc="2026-12-28T07:00:00Z", cloud_cover=cloud_cover),
    ]
    return ForecastSection(open_meteo_hourly=hourly)


def _make_aurora(
    *,
    observed_kp: float | None = None,
    current_g_scale: int | None = None,
    overhead_prob: int | None = None,
    north_prob: int | None = None,
    bz_nt: float | None = None,
    kp_forecast: list[KpForecastItem] | None = None,
    active_alerts: list[GeomagneticAlertItem] | None = None,
) -> AuroraSection:
    ovation = (
        OvationSummaryItem(
            site_lon_360=239,
            site_lat=47,
            overhead_probability=overhead_prob,
            north_horizon_max_probability=north_prob,
        )
        if overhead_prob is not None or north_prob is not None
        else None
    )
    solar_wind = SolarWindItem(bz_gsm_nt=bz_nt) if bz_nt is not None else None
    return AuroraSection(
        fetched_at_utc="2026-12-28T04:00:00Z",
        observed_kp=observed_kp,
        current_g_scale=current_g_scale,
        kp_forecast=kp_forecast or [],
        active_alerts=active_alerts or [],
        ovation=ovation,
        solar_wind=solar_wind,
    )


# ---------------------------------------------------------------------------
# 1. Aurora Viewing Opportunity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "aurora", "cloud_cover", "moon_pct", "now_utc", "expected_severity"),
    [
        (
            "kp_5_advisory_during_darkness",
            _make_aurora(observed_kp=5.0),
            30.0,
            20.0,
            NIGHT_NOW,
            "advisory",
        ),
        (
            "ovation_overhead_15_advisory",
            _make_aurora(overhead_prob=15),
            25.0,
            20.0,
            NIGHT_NOW,
            "advisory",
        ),
        (
            "ovation_north_35_advisory",
            _make_aurora(north_prob=35),
            40.0,
            20.0,
            NIGHT_NOW,
            "advisory",
        ),
        (
            "g1_storm_advisory",
            _make_aurora(current_g_scale=1),
            15.0,
            20.0,
            NIGHT_NOW,
            "advisory",
        ),
        (
            "southward_bz_minus7_advisory",
            _make_aurora(bz_nt=-7.0),
            15.0,
            20.0,
            NIGHT_NOW,
            "advisory",
        ),
        (
            "prime_escalation_strong_kp_clear_low_moon",
            _make_aurora(observed_kp=6.33),
            15.0,
            25.0,
            NIGHT_NOW,
            "prime",
        ),
        (
            "strong_kp_but_bright_moon_stays_advisory",
            _make_aurora(observed_kp=6.5),
            10.0,
            75.0,
            NIGHT_NOW,
            "advisory",
        ),
        (
            "strong_kp_but_partly_cloudy_stays_advisory",
            _make_aurora(observed_kp=6.5),
            30.0,
            10.0,
            NIGHT_NOW,
            "advisory",
        ),
        (
            "forecast_kp_overlapping_darkness_fires_before_sunset",
            _make_aurora(
                kp_forecast=[KpForecastItem(time_utc="2026-12-28T03:00:00Z", kp=5.33, status="predicted")]
            ),
            20.0,
            20.0,
            DAY_NOW,
            "advisory",
        ),
        (
            "swpc_g2_watch_overlapping_darkness_escalates_prime",
            _make_aurora(
                active_alerts=[
                    GeomagneticAlertItem(
                        product_id="WATA30",
                        issue_time_utc="2026-12-27T18:00:00Z",
                        headline="Geomagnetic Storm Watch G2",
                        message="G2 Moderate geomagnetic storm watch in effect.",
                        valid_from_utc="2026-12-28T00:00:00Z",
                        valid_to_utc="2026-12-28T12:00:00Z",
                    )
                ]
            ),
            10.0,
            15.0,
            DAY_NOW,
            "prime",
        ),
        # Non-trigger boundaries
        (
            "swpc_k_index_4_warning_too_weak_for_latitude",
            _make_aurora(
                active_alerts=[
                    GeomagneticAlertItem(
                        product_id="WARK04",
                        issue_time_utc="2026-12-27T18:00:00Z",
                        headline="Geomagnetic K-index of 4 expected",
                        message="WARNING: Geomagnetic K-index of 4 expected.",
                        valid_from_utc="2026-12-28T00:00:00Z",
                        valid_to_utc="2026-12-28T12:00:00Z",
                    )
                ]
            ),
            10.0,
            15.0,
            DAY_NOW,
            None,
        ),
        (
            "high_kp_during_daylight_no_forecast_overlap",
            _make_aurora(observed_kp=7.0, overhead_prob=50, north_prob=80, bz_nt=-15.0, current_g_scale=3),
            0.0,
            5.0,
            DAY_NOW,
            None,
        ),
        (
            "high_kp_but_overcast_90pct",
            _make_aurora(observed_kp=7.0),
            90.0,
            10.0,
            NIGHT_NOW,
            None,
        ),
        (
            "high_kp_just_above_cloud_threshold_41pct",
            _make_aurora(observed_kp=6.0),
            41.0,
            10.0,
            NIGHT_NOW,
            None,
        ),
        (
            "below_all_activity_thresholds",
            _make_aurora(observed_kp=4.67, overhead_prob=14, north_prob=34, bz_nt=-6.9, current_g_scale=0),
            0.0,
            5.0,
            NIGHT_NOW,
            None,
        ),
        (
            "darkness_already_ended",
            _make_aurora(observed_kp=7.0),
            0.0,
            5.0,
            AFTER_DARK_NOW,
            None,
        ),
        (
            "missing_cloud_cover_safe_noop",
            _make_aurora(observed_kp=6.5),
            None,
            10.0,
            NIGHT_NOW,
            None,
        ),
    ],
)
def test_aurora_alert_rules(
    name: str,
    aurora: AuroraSection,
    cloud_cover: float | None,
    moon_pct: float,
    now_utc: datetime,
    expected_severity: str | None,
) -> None:
    alert = evaluate_aurora_alert(
        aurora=aurora,
        astronomy=_make_astronomy(moon_pct=moon_pct),
        forecast=_make_night_forecast(cloud_cover=cloud_cover),
        current=CurrentConditions(),
        now_utc=now_utc,
    )
    if expected_severity is None:
        assert alert is None, f"Expected no alert for {name}, got {alert}"
    else:
        assert alert is not None, f"Expected {expected_severity} alert for {name}"
        assert alert.id == "aurora-viewing"
        assert alert.category == "aurora"
        assert alert.severity == expected_severity
        assert alert.valid_from_utc == DARK_START
        assert alert.valid_until_utc == DARK_END


def test_aurora_missing_sources_safe_noop() -> None:
    assert (
        evaluate_aurora_alert(
            aurora=None,
            astronomy=_make_astronomy(),
            forecast=_make_night_forecast(10.0),
            current=CurrentConditions(),
            now_utc=NIGHT_NOW,
        )
        is None
    )
    assert (
        evaluate_aurora_alert(
            aurora=_make_aurora(observed_kp=7.0),
            astronomy=_make_astronomy(darkness=None),
            forecast=_make_night_forecast(10.0),
            current=CurrentConditions(),
            now_utc=NIGHT_NOW,
        )
        is None
    )


# ---------------------------------------------------------------------------
# 2. Meteor Shower Viewing Opportunity
# ---------------------------------------------------------------------------


def _make_shower(
    *,
    code: str = "GEM",
    name: str = "Geminids",
    zhr: int = 120,
    days_to_peak: int = 0,
    peak_utc: str | None = "2026-12-28T06:00:00Z",
    peak_overlaps_darkness: bool | None = True,
    moon_pct: float = 15.0,
) -> MeteorShowerItem:
    return MeteorShowerItem(
        code=code,
        name=name,
        active_start="2026-12-04",
        active_end="2026-12-17",
        peak_date="2026-12-28",
        peak_utc=peak_utc,
        peak_duration_hours=24.0,
        peak_overlaps_darkness=peak_overlaps_darkness,
        zhr=zhr,
        status="peak" if days_to_peak == 0 else "active",
        days_to_peak=days_to_peak,
        moon_illumination_pct=moon_pct,
        moon_interference="low" if moon_pct <= 30 else "high",
        viewing_note="Best after midnight.",
        details_url=f"https://www.imo.net/resources/calendar/#{code.lower()}",
    )


@pytest.mark.parametrize(
    ("name", "shower", "cloud_cover", "moon_pct", "expected_severity"),
    [
        (
            "prime_geminids_clear_dark_moon",
            _make_shower(code="GEM", name="Geminids", zhr=120, peak_overlaps_darkness=True),
            15.0,
            20.0,
            "prime",
        ),
        (
            "advisory_moderate_zhr_or_moon",
            _make_shower(code="ORI", name="Orionids", zhr=20, peak_overlaps_darkness=True),
            35.0,
            45.0,
            "advisory",
        ),
        (
            "fallback_days_to_peak_without_peak_utc",
            _make_shower(
                code="PER",
                name="Perseids",
                zhr=100,
                days_to_peak=-2,
                peak_utc=None,
                peak_overlaps_darkness=None,
            ),
            25.0,
            30.0,
            "advisory",
        ),
        # Non-trigger boundaries
        (
            "sharp_quadrantids_daylight_peak_skipped",
            _make_shower(
                code="QUA",
                name="Quadrantids",
                zhr=120,
                days_to_peak=0,
                peak_utc="2026-12-27T20:00:00Z",
                peak_overlaps_darkness=False,
            ),
            0.0,
            5.0,
            None,
        ),
        (
            "fallback_outside_2day_window",
            _make_shower(
                code="PER",
                name="Perseids",
                zhr=100,
                days_to_peak=3,
                peak_utc=None,
                peak_overlaps_darkness=None,
            ),
            0.0,
            5.0,
            None,
        ),
        (
            "low_zhr_below_20",
            _make_shower(code="LYR", name="Lyrids", zhr=18, peak_overlaps_darkness=True),
            0.0,
            5.0,
            None,
        ),
        (
            "clouds_above_35pct",
            _make_shower(code="GEM", name="Geminids", zhr=120, peak_overlaps_darkness=True),
            36.0,
            10.0,
            None,
        ),
        (
            "bright_moon_above_50pct",
            _make_shower(code="GEM", name="Geminids", zhr=120, peak_overlaps_darkness=True),
            5.0,
            51.0,
            None,
        ),
    ],
)
def test_meteor_shower_alert_rules(
    name: str,
    shower: MeteorShowerItem,
    cloud_cover: float,
    moon_pct: float,
    expected_severity: str | None,
) -> None:
    alerts = evaluate_meteor_shower_alerts(
        astronomy=_make_astronomy(moon_pct=moon_pct, showers=[shower]),
        forecast=_make_night_forecast(cloud_cover=cloud_cover),
        current=CurrentConditions(),
        now_utc=NIGHT_NOW,
    )
    if expected_severity is None:
        assert alerts == [], f"Expected no alert for {name}, got {alerts}"
    else:
        assert len(alerts) == 1, f"Expected 1 alert for {name}"
        assert alerts[0].id == f"meteor-shower-{shower.code.lower()}"
        assert alerts[0].category == "meteor_shower"
        assert alerts[0].severity == expected_severity


# ---------------------------------------------------------------------------
# 3. High-Elevation Solar / Heat Stress
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "apparent_c", "temp_c", "uv_index", "expected_severity"),
    [
        ("apparent_90f_advisory", 32.2, 28.0, 5.0, "advisory"),
        ("temp_78f_and_uv_8_advisory", 29.0, 25.6, 8.0, "advisory"),
        ("apparent_100f_watch", 37.8, 34.0, 7.0, "watch"),
        ("temp_90f_and_uv_10_watch", 35.0, 32.2, 10.0, "watch"),
        # Non-trigger boundaries
        ("just_below_apparent_threshold", 32.1, 28.0, 7.9, None),
        ("temp_below_threshold_high_uv", 27.0, 25.5, 11.0, None),
        ("missing_all_fields", None, None, None, None),
    ],
)
def test_heat_solar_alert_rules(
    name: str,
    apparent_c: float | None,
    temp_c: float | None,
    uv_index: float | None,
    expected_severity: str | None,
) -> None:
    current = CurrentConditions(
        apparent_temperature=ResolvedMetric(value=apparent_c, source="open_meteo"),
        temperature=ResolvedMetric(value=temp_c, source="open_meteo"),
        uv_index=uv_index,
        shortwave_radiation=850.0,
    )
    alert = evaluate_heat_solar_alert(
        current=current,
        generated_at_utc="2026-07-15T21:00:00Z",
    )
    if expected_severity is None:
        assert alert is None, f"Expected no alert for {name}, got {alert}"
    else:
        assert alert is not None
        assert alert.id == "high-elevation-heat-solar"
        assert alert.category == "heat_solar"
        assert alert.severity == expected_severity
        assert alert.valid_from_utc == "2026-07-15T21:00:00Z"
        assert alert.valid_until_utc == "2026-07-15T22:00:00Z"


def test_heat_solar_closed_open_until_first_safe_hour() -> None:
    current = CurrentConditions(
        apparent_temperature=ResolvedMetric(value=34.0, source="open_meteo"),
        temperature=ResolvedMetric(value=29.0, source="open_meteo"),
        uv_index=8.5,
    )
    forecast = ForecastSection(
        open_meteo_hourly=[
            HourlyForecastItem(time_utc="2026-07-15T21:00:00Z", apparent_temperature=34.0, temperature=29.0, uv_index=8.5),
            HourlyForecastItem(time_utc="2026-07-15T22:00:00Z", apparent_temperature=33.0, temperature=28.0, uv_index=7.0),
            HourlyForecastItem(time_utc="2026-07-15T23:00:00Z", apparent_temperature=30.0, temperature=26.0, uv_index=5.0),
        ]
    )
    alert = evaluate_heat_solar_alert(
        current=current,
        generated_at_utc="2026-07-15T21:00:00Z",
        forecast=forecast,
    )
    assert alert is not None
    assert alert.valid_from_utc == "2026-07-15T21:00:00Z"
    assert alert.valid_until_utc == "2026-07-15T23:00:00Z"


def test_heat_solar_never_produces_zero_length_interval() -> None:
    current = CurrentConditions(
        apparent_temperature=ResolvedMetric(value=34.0, source="open_meteo"),
        temperature=ResolvedMetric(value=29.0, source="open_meteo"),
        uv_index=8.5,
    )
    forecast = ForecastSection(
        open_meteo_hourly=[
            HourlyForecastItem(time_utc="2026-07-15T21:00:00Z"),
        ]
    )
    alert = evaluate_heat_solar_alert(
        current=current,
        generated_at_utc="2026-07-15T21:00:00Z",
        forecast=forecast,
    )
    assert alert is not None
    assert alert.valid_from_utc == "2026-07-15T21:00:00Z"
    assert alert.valid_until_utc == "2026-07-15T22:00:00Z"


# ---------------------------------------------------------------------------
# 4. Wildfire Smoke / Air Quality
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "us_aqi", "pm2_5", "expected_severity"),
    [
        ("aqi_101_advisory", 101.0, 20.0, "advisory"),
        ("pm25_35_5_advisory", 85.0, 35.5, "advisory"),
        ("aqi_151_watch", 151.0, 40.0, "watch"),
        ("pm25_55_5_watch", 120.0, 55.5, "watch"),
        # Non-trigger boundaries
        ("below_both_thresholds", 100.0, 35.4, None),
        ("missing_values", None, None, None),
    ],
)
def test_air_quality_alert_rules(
    name: str,
    us_aqi: float | None,
    pm2_5: float | None,
    expected_severity: str | None,
) -> None:
    aq = AirQualitySection(observed_at_utc="2026-08-20T20:00:00Z", us_aqi=us_aqi, pm2_5=pm2_5)
    alert = evaluate_air_quality_alert(air_quality=aq, generated_at_utc="2026-08-20T20:00:00Z")
    if expected_severity is None:
        assert alert is None, f"Expected no alert for {name}, got {alert}"
    else:
        assert alert is not None
        assert alert.id == "wildfire-smoke-air-quality"
        assert alert.category == "air_quality"
        assert alert.severity == expected_severity
        assert alert.valid_from_utc == "2026-08-20T20:00:00Z"
        assert alert.valid_until_utc == "2026-08-20T21:00:00Z"


def test_air_quality_none_safe_noop() -> None:
    assert evaluate_air_quality_alert(air_quality=None, generated_at_utc="2026-08-20T20:00:00Z") is None


# ---------------------------------------------------------------------------
# 5. Wind Gusts (20+ mph info -> 25+ mph advisory -> 35+ mph warning)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "current_gust_mps", "hourly_gust_mps", "nws_events", "expected_severity"),
    [
        ("below_20mph_no_alert", 8.0, 8.5, [], None),
        ("gust_20mph_info", 9.0, 8.0, [], "info"),
        ("hourly_gust_26mph_advisory", 5.0, 11.6, [], "advisory"),
        ("hourly_gust_36mph_warning", 5.0, 16.1, [], "warning"),
        ("suppressed_by_nws_wind_advisory", 16.5, 17.0, ["Wind Advisory"], None),
        ("suppressed_by_nws_weather_warning", 16.5, 17.0, ["Winter Storm Warning"], None),
        ("suppressed_by_nws_winter_storm_watch", 16.5, 17.0, ["Winter Storm Watch"], None),
    ],
)
def test_wind_gust_alert_rules(
    name: str,
    current_gust_mps: float,
    hourly_gust_mps: float,
    nws_events: list[str],
    expected_severity: str | None,
) -> None:
    now = datetime(2026, 12, 27, 20, 0, tzinfo=timezone.utc)
    current = CurrentConditions(
        temperature=ResolvedMetric(value=-1.0, source="snotel"),
        wind=ResolvedWind(speed=5.0, gusts=current_gust_mps, source="open_meteo"),
    )
    forecast = ForecastSection(
        open_meteo_hourly=[
            HourlyForecastItem(time_utc="2026-12-27T21:00:00Z", wind_gusts=hourly_gust_mps, temperature=-1.0),
        ]
    )
    nws_alerts = [NWSAlertItem(id=f"nws-{i}", event=ev) for i, ev in enumerate(nws_events)]
    alert = evaluate_wind_gust_alert(
        current=current,
        forecast=forecast,
        nws_alerts=nws_alerts,
        now_utc=now,
        generated_at_utc="2026-12-27T20:00:00Z",
    )
    if expected_severity is None:
        assert alert is None, f"Expected no wind alert for {name}, got {alert}"
    else:
        assert alert is not None
        assert alert.id == "wind-gusts"
        assert alert.category == "wind"
        assert alert.tone == "hazard"
        assert alert.severity == expected_severity
        assert alert.metrics["peak_gust_mph"] >= 20
        assert alert.valid_from_utc is not None
        assert alert.valid_until_utc is not None
        assert alert.valid_until_utc > alert.valid_from_utc
        if name == "gust_20mph_info":
            assert (alert.valid_from_utc, alert.valid_until_utc) == (
                "2026-12-27T20:00:00Z",
                "2026-12-27T21:00:00Z",
            )
        elif name in {"hourly_gust_26mph_advisory", "hourly_gust_36mph_warning"}:
            # Single triggering hour 21:00Z -> closed-open [21:00Z, 22:00Z)
            assert (alert.valid_from_utc, alert.valid_until_utc) == (
                "2026-12-27T21:00:00Z",
                "2026-12-27T22:00:00Z",
            )


# ---------------------------------------------------------------------------
# 6. Deterministic Sorting & Snapshot Helper
# ---------------------------------------------------------------------------


def test_deterministic_sorting_and_snapshot_helper() -> None:
    assert DEFAULT_ALERT_THRESHOLDS.aurora_kp_min == 5.0

    snapshot = WeatherSnapshot(
        meta=SnapshotMeta(generated_at_utc="2026-12-28T04:00:00Z"),
        location=LocationInfo(
            name="Old Blewett Pass",
            latitude=47.3482,
            longitude=-120.6734,
            elevation=1308,
            timezone="America/Los_Angeles",
        ),
        current=CurrentConditions(
            apparent_temperature=ResolvedMetric(value=33.0, source="open_meteo"),
            temperature=ResolvedMetric(value=28.0, source="open_meteo"),
            uv_index=8.5,
        ),
        forecast=ForecastSection(
            open_meteo_hourly=[
                HourlyForecastItem(time_utc="2026-12-28T04:00:00Z", cloud_cover=10.0),
                HourlyForecastItem(time_utc="2026-12-28T05:00:00Z", cloud_cover=10.0),
            ],
        ),
        air_quality=AirQualitySection(observed_at_utc="2026-12-28T04:00:00Z", us_aqi=160.0, pm2_5=65.0),
        aurora=_make_aurora(observed_kp=6.5),
        astronomy=_make_astronomy(
            moon_pct=15.0,
            showers=[
                _make_shower(code="GEM", name="Geminids", zhr=120, peak_overlaps_darkness=True),
                _make_shower(code="ORI", name="Orionids", zhr=25, peak_overlaps_darkness=True),
            ],
        ),
    )

    alerts = evaluate_snapshot_alerts(snapshot)
    assert [(a.severity, a.tone, a.category, a.id) for a in alerts] == [
        ("prime", "opportunity", "aurora", "aurora-viewing"),
        ("prime", "opportunity", "meteor_shower", "meteor-shower-gem"),
        ("watch", "hazard", "air_quality", "wildfire-smoke-air-quality"),
        ("advisory", "hazard", "heat_solar", "high-elevation-heat-solar"),
        ("advisory", "opportunity", "meteor_shower", "meteor-shower-ori"),
    ]
    # Re-evaluating directly yields identical list
    direct = evaluate_synthetic_alerts(
        current=snapshot.current,
        forecast=snapshot.forecast,
        air_quality=snapshot.air_quality,
        aurora=snapshot.aurora,
        astronomy=snapshot.astronomy,
        generated_at_utc=snapshot.meta.generated_at_utc,
        now_utc=NIGHT_NOW,
    )
    assert alerts == direct


def test_nws_overlap_suppresses_weather_hazards_but_keeps_astronomy() -> None:
    nws_alerts = [
        NWSAlertItem(
            id="nws-winter-watch",
            event="Winter Storm Watch",
            onset_utc="2026-12-28T04:30:00Z",
            ends_utc="2026-12-28T10:00:00Z",
        )
    ]
    alerts = evaluate_synthetic_alerts(
        current=CurrentConditions(
            apparent_temperature=ResolvedMetric(value=33.0, source="open_meteo"),
            temperature=ResolvedMetric(value=28.0, source="open_meteo"),
            uv_index=8.5,
            wind=ResolvedWind(speed=5.0, gusts=16.5, source="open_meteo"),
        ),
        forecast=ForecastSection(
            open_meteo_hourly=[
                HourlyForecastItem(
                    time_utc="2026-12-28T04:00:00Z",
                    cloud_cover=10.0,
                    wind_gusts=16.5,
                    apparent_temperature=33.0,
                    temperature=28.0,
                    uv_index=8.5,
                ),
                HourlyForecastItem(
                    time_utc="2026-12-28T05:00:00Z",
                    cloud_cover=10.0,
                    wind_gusts=16.5,
                    apparent_temperature=33.0,
                    temperature=28.0,
                    uv_index=8.5,
                ),
            ],
        ),
        nws_alerts=nws_alerts,
        air_quality=AirQualitySection(observed_at_utc="2026-12-28T04:00:00Z", us_aqi=160.0, pm2_5=65.0),
        aurora=_make_aurora(observed_kp=6.5),
        astronomy=_make_astronomy(
            moon_pct=15.0,
            showers=[_make_shower(code="GEM", name="Geminids", zhr=120, peak_overlaps_darkness=True)],
        ),
        generated_at_utc="2026-12-28T04:00:00Z",
        now_utc=NIGHT_NOW,
    )
    assert [a.id for a in alerts] == ["aurora-viewing", "meteor-shower-gem"]


def test_non_overlapping_nws_alert_does_not_suppress_wind() -> None:
    now = datetime(2026, 12, 27, 20, 0, tzinfo=timezone.utc)
    current = CurrentConditions(
        temperature=ResolvedMetric(value=-1.0, source="snotel"),
        wind=ResolvedWind(speed=5.0, gusts=4.0, source="open_meteo"),
    )
    # Gust window is [21:00Z, 22:00Z)
    forecast = ForecastSection(
        open_meteo_hourly=[
            HourlyForecastItem(time_utc="2026-12-27T21:00:00Z", wind_gusts=16.5, temperature=-1.0),
        ]
    )
    # Adjacent NWS alert starting right when gust window ends does not overlap.
    nws_after = [
        NWSAlertItem(
            id="nws-after",
            event="Winter Storm Warning",
            onset_utc="2026-12-27T22:00:00Z",
            ends_utc="2026-12-28T06:00:00Z",
        )
    ]
    alert = evaluate_wind_gust_alert(
        current=current,
        forecast=forecast,
        nws_alerts=nws_after,
        now_utc=now,
        generated_at_utc="2026-12-27T20:00:00Z",
    )
    assert alert is not None
    assert alert.severity == "warning"

    # NWS alert overlapping by 30 minutes suppresses.
    nws_overlap = [
        NWSAlertItem(
            id="nws-overlap",
            event="Winter Storm Watch",
            onset_utc="2026-12-27T21:30:00Z",
            ends_utc="2026-12-28T06:00:00Z",
        )
    ]
    assert (
        evaluate_wind_gust_alert(
            current=current,
            forecast=forecast,
            nws_alerts=nws_overlap,
            now_utc=now,
            generated_at_utc="2026-12-27T20:00:00Z",
        )
        is None
    )


def test_two_night_alert_lookahead_uses_cloud_cover() -> None:
    night1 = DarknessWindowItem(start_utc="2026-12-28T02:00:00Z", end_utc="2026-12-28T13:00:00Z", kind="astronomical")
    night2 = DarknessWindowItem(start_utc="2026-12-29T02:00:00Z", end_utc="2026-12-29T13:00:00Z", kind="astronomical")
    night3 = DarknessWindowItem(start_utc="2026-12-30T02:00:00Z", end_utc="2026-12-30T13:00:00Z", kind="astronomical")

    astronomy = AstronomySection(
        sun_moon=SunMoonItem(
            local_date="2026-12-27",
            timezone_name="America/Los_Angeles",
            darkness_window=night1,
            moon_phase_days=4.5,
            moon_phase_name="Waxing Crescent",
            moon_illumination_pct=15.0,
        ),
        upcoming_darkness_windows=[night1, night2, night3],
        meteor_showers=[
            _make_shower(
                code="GEM",
                name="Geminids",
                zhr=120,
                days_to_peak=1,
                peak_utc="2026-12-29T06:00:00Z",
                peak_overlaps_darkness=False,
            )
        ],
    )
    # Night 1 is overcast (90%), Night 2 is clear (15%), Night 3 is beyond 2-night alert horizon.
    forecast = ForecastSection(
        open_meteo_hourly=[
            HourlyForecastItem(time_utc="2026-12-28T05:00:00Z", cloud_cover=90.0),
            HourlyForecastItem(time_utc="2026-12-29T05:00:00Z", cloud_cover=15.0),
            HourlyForecastItem(time_utc="2026-12-30T05:00:00Z", cloud_cover=5.0),
        ]
    )
    aurora = _make_aurora(
        kp_forecast=[
            KpForecastItem(time_utc="2026-12-28T06:00:00Z", kp=6.0, status="predicted"),
            KpForecastItem(time_utc="2026-12-29T06:00:00Z", kp=6.33, status="predicted"),
        ]
    )

    aurora_alert = evaluate_aurora_alert(
        aurora=aurora,
        astronomy=astronomy,
        forecast=forecast,
        current=CurrentConditions(),
        now_utc=DAY_NOW,
    )
    assert aurora_alert is not None
    assert aurora_alert.severity == "prime"
    assert aurora_alert.valid_from_utc == night2.start_utc
    assert aurora_alert.valid_until_utc == night2.end_utc

    meteor_alerts = evaluate_meteor_shower_alerts(
        astronomy=astronomy,
        forecast=forecast,
        current=CurrentConditions(),
        now_utc=DAY_NOW,
    )
    assert len(meteor_alerts) == 1
    assert meteor_alerts[0].id == "meteor-shower-gem"
    assert meteor_alerts[0].severity == "prime"
    assert meteor_alerts[0].valid_from_utc == night2.start_utc

    # If Night 2 is also cloudy (80%), neither aurora nor meteor alert fires.
    cloudy_forecast = ForecastSection(
        open_meteo_hourly=[
            HourlyForecastItem(time_utc="2026-12-28T05:00:00Z", cloud_cover=90.0),
            HourlyForecastItem(time_utc="2026-12-29T05:00:00Z", cloud_cover=80.0),
        ]
    )
    assert (
        evaluate_aurora_alert(
            aurora=aurora,
            astronomy=astronomy,
            forecast=cloudy_forecast,
            current=CurrentConditions(),
            now_utc=DAY_NOW,
        )
        is None
    )
    assert (
        evaluate_meteor_shower_alerts(
            astronomy=astronomy,
            forecast=cloudy_forecast,
            current=CurrentConditions(),
            now_utc=DAY_NOW,
        )
        == []
    )


@pytest.mark.parametrize(
    ("latitude", "kp_min"),
    [(47.35, 5.0), (45.0, 6.0), (40.0, 8.5), (60.0, 1.0), (30.0, 9.0), (-47.35, 5.0)],
)
def test_aurora_kp_min_scales_with_latitude(latitude, kp_min):
    from weatherstation.alerts import aurora_kp_min_for_latitude

    assert aurora_kp_min_for_latitude(latitude) == kp_min


def test_for_latitude_derives_unset_and_preserves_explicit():
    from weatherstation.alerts import AlertThresholds

    derived = AlertThresholds().for_latitude(40.0)
    assert (derived.aurora_kp_min, derived.aurora_prime_kp_min) == (8.5, 9.0)
    assert derived.aurora_g_scale_min == 4

    explicit = AlertThresholds(aurora_kp_min=4.0).for_latitude(40.0)
    assert explicit.aurora_kp_min == 4.0
    assert explicit.aurora_prime_kp_min == 9.0


def test_quiet_ovation_overrides_current_indices_but_not_ovation_or_unknown() -> None:
    def alert(aurora: AuroraSection):
        return evaluate_aurora_alert(
            aurora=aurora,
            astronomy=_make_astronomy(),
            forecast=_make_night_forecast(cloud_cover=10.0),
            current=CurrentConditions(),
            now_utc=NIGHT_NOW,
        )

    quiet = _make_aurora(observed_kp=6.0, current_g_scale=2, bz_nt=-12.0, overhead_prob=0, north_prob=3)
    loud = _make_aurora(observed_kp=6.0, overhead_prob=0, north_prob=40)
    unknown = _make_aurora(observed_kp=6.0)
    assert alert(quiet) is None
    assert alert(loud) is not None
    assert alert(unknown) is not None


def test_quiet_ovation_still_counts_forecast_block_extending_past_its_range() -> None:
    def alert(block_start: str):
        return evaluate_aurora_alert(
            aurora=_make_aurora(
                overhead_prob=0,
                north_prob=2,
                kp_forecast=[KpForecastItem(time_utc=block_start, kp=6.0, status="predicted")],
            ),
            astronomy=_make_astronomy(),
            forecast=_make_night_forecast(cloud_cover=10.0),
            current=CurrentConditions(),
            now_utc=NIGHT_NOW,  # 04:00Z
        )

    assert alert("2026-12-28T03:00:00Z") is not None  # 03-06Z runs well past now+30min
    assert alert("2026-12-28T00:00:00Z") is None  # 00-03Z ended before now
    assert alert("2026-12-28T01:30:00Z") is None  # 01:30-04:30Z ends within OVATION's range
