"""Table-driven unit tests for the synthetic alerts engine (weatherstation/alerts.py)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from weatherstation.alerts import (
    DEFAULT_ALERT_THRESHOLDS,
    evaluate_air_quality_alert,
    evaluate_aurora_alerts,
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
FIRST_NIGHT = datetime(2026, 12, 28, 2, 0, tzinfo=timezone.utc)  # Night of 2026-12-27 (PST)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _night(index: int, *, moon_pct: float | None = None, moon_up: float | None = None) -> DarknessWindowItem:
    """Darkness window for the night of 2026-12-27 + index (02:00Z-13:00Z)."""
    start = FIRST_NIGHT + timedelta(days=index)
    return DarknessWindowItem(
        start_utc=_iso(start),
        end_utc=_iso(start + timedelta(hours=11)),
        kind="astronomical",
        local_date=(date(2026, 12, 27) + timedelta(days=index)).isoformat(),
        moon_illumination_pct=moon_pct,
        moon_up_fraction=moon_up,
    )


def _make_astronomy(
    *,
    darkness: DarknessWindowItem | None = DarknessWindowItem(
        start_utc=DARK_START,
        end_utc=DARK_END,
        kind="astronomical",
    ),
    windows: list[DarknessWindowItem] | None = None,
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
        upcoming_darkness_windows=windows or [],
        meteor_showers=showers or [],
    )


def _make_night_forecast(cloud_cover: float | None = 15.0, *, nights: int = 1) -> ForecastSection:
    """Hourly cloud cover for every dark hour of the first ``nights`` nights."""
    hourly = [
        HourlyForecastItem(
            time_utc=_iso(FIRST_NIGHT + timedelta(days=n, hours=h)),
            cloud_cover=cloud_cover,
        )
        for n in range(nights)
        for h in range(11)
    ]
    return ForecastSection(open_meteo_hourly=hourly)


def _make_aurora(
    *,
    observed_kp: float | None = None,
    observed_kp_time: str | None = None,
    current_g_scale: int | None = None,
    overhead_prob: int | None = None,
    north_prob: int | None = None,
    bz_nt: float | None = None,
    kp_forecast: list[KpForecastItem] | None = None,
    active_alerts: list[GeomagneticAlertItem] | None = None,
    fetched_at: str = "2026-12-28T04:00:00Z",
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
        fetched_at_utc=fetched_at,
        observed_kp=observed_kp,
        observed_kp_time_utc=observed_kp_time,
        current_g_scale=current_g_scale,
        kp_forecast=kp_forecast or [],
        active_alerts=active_alerts or [],
        ovation=ovation,
        solar_wind=solar_wind,
    )


def _kp(time_utc: str, kp: float) -> KpForecastItem:
    return KpForecastItem(time_utc=time_utc, kp=kp, status="predicted")


def _swpc(
    kind: str,
    *,
    g_scale: int | None = None,
    daily: dict[str, int] | None = None,
    issued: str = "2026-12-27T18:00:00Z",
    valid_from: str | None = None,
    valid_to: str | None = None,
) -> GeomagneticAlertItem:
    return GeomagneticAlertItem(
        product_id=f"TEST-{kind}",
        issue_time_utc=issued,
        headline=f"{kind.upper()}: test",
        message="test",
        valid_from_utc=valid_from,
        valid_to_utc=valid_to,
        kind=kind,
        g_scale=g_scale if g_scale is not None else (max(daily.values()) if daily else None),
        daily_g_scale=daily or {},
    )


def _aurora_alerts(
    aurora: AuroraSection,
    *,
    now_utc: datetime = NIGHT_NOW,
    astronomy: AstronomySection | None = None,
    forecast: ForecastSection | None = None,
):
    return evaluate_aurora_alerts(
        aurora=aurora,
        astronomy=astronomy or _make_astronomy(),
        forecast=forecast or _make_night_forecast(15.0),
        current=CurrentConditions(),
        now_utc=now_utc,
    )


# ---------------------------------------------------------------------------
# 1. Aurora Viewing Opportunity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "aurora", "cloud_cover", "moon_pct", "now_utc", "expected_severity"),
    [
        ("kp_5_advisory_during_darkness", _make_aurora(observed_kp=5.0), 30.0, 20.0, NIGHT_NOW, "advisory"),
        ("kp_6_5_prime_clear_dark", _make_aurora(observed_kp=6.5), 10.0, 20.0, NIGHT_NOW, "prime"),
        ("strong_but_bright_moon_is_advisory", _make_aurora(observed_kp=6.5), 10.0, 80.0, NIGHT_NOW, "advisory"),
        ("ovation_north_horizon_alone", _make_aurora(north_prob=40), 10.0, 20.0, NIGHT_NOW, "advisory"),
        ("southward_bz_alone", _make_aurora(bz_nt=-8.0), 10.0, 20.0, NIGHT_NOW, "advisory"),
        (
            "forecast_kp_tonight_fires_before_sunset",
            _make_aurora(kp_forecast=[_kp("2026-12-28T03:00:00Z", 5.33)]),
            20.0,
            20.0,
            DAY_NOW,
            "advisory",
        ),
        (
            "swpc_g2_watch_for_tonight_is_prime",
            _make_aurora(active_alerts=[_swpc("watch", daily={"2026-12-28": 2})]),
            10.0,
            15.0,
            DAY_NOW,
            "prime",
        ),
        # Non-trigger boundaries
        ("kp_just_below_min", _make_aurora(observed_kp=4.9), 10.0, 20.0, NIGHT_NOW, None),
        (
            "realtime_signals_ignored_in_daylight",
            _make_aurora(observed_kp=7.0, overhead_prob=50, north_prob=80, bz_nt=-15.0, current_g_scale=3),
            0.0,
            5.0,
            DAY_NOW,
            None,
        ),
        (
            "stale_observed_kp_ignored",
            _make_aurora(observed_kp=7.0, observed_kp_time="2026-12-28T01:00:00Z"),
            10.0,
            20.0,
            NIGHT_NOW,
            None,
        ),
        (
            "stale_carried_over_snapshot_ignored",
            _make_aurora(observed_kp=7.0, fetched_at="2026-12-27T23:00:00Z"),
            10.0,
            20.0,
            NIGHT_NOW,
            None,
        ),
        ("overcast", _make_aurora(observed_kp=7.0), 90.0, 10.0, NIGHT_NOW, None),
        ("just_above_cloud_threshold", _make_aurora(observed_kp=6.0), 41.0, 10.0, NIGHT_NOW, None),
        (
            "forecast_block_already_ended_tonight",
            _make_aurora(kp_forecast=[_kp("2026-12-28T00:00:00Z", 7.0)]),
            10.0,
            10.0,
            NIGHT_NOW,
            None,
        ),
        (
            "k4_warning_below_g1",
            _make_aurora(
                active_alerts=[
                    _swpc("warning", g_scale=0, valid_from="2026-12-28T00:00:00Z", valid_to="2026-12-28T12:00:00Z")
                ]
            ),
            10.0,
            15.0,
            DAY_NOW,
            None,
        ),
        (
            "g1_warning_expires_before_dark",
            _make_aurora(
                active_alerts=[
                    _swpc("warning", g_scale=1, valid_from="2026-12-27T15:00:00Z", valid_to="2026-12-28T01:00:00Z")
                ]
            ),
            10.0,
            15.0,
            DAY_NOW,
            None,
        ),
        ("after_darkness_ends", _make_aurora(observed_kp=7.0), 10.0, 10.0, AFTER_DARK_NOW, None),
    ],
)
def test_aurora_alert_rules(
    name: str,
    aurora: AuroraSection,
    cloud_cover: float,
    moon_pct: float,
    now_utc: datetime,
    expected_severity: str | None,
) -> None:
    alerts = _aurora_alerts(
        aurora,
        now_utc=now_utc,
        astronomy=_make_astronomy(moon_pct=moon_pct),
        forecast=_make_night_forecast(cloud_cover),
    )
    if expected_severity is None:
        assert alerts == [], f"Expected no alert for {name}, got {alerts}"
    else:
        assert [a.severity for a in alerts] == [expected_severity], name
        assert alerts[0].id == "aurora-viewing-2026-12-28"
        assert alerts[0].category == "aurora"
        assert (alerts[0].valid_from_utc, alerts[0].valid_until_utc) == (DARK_START, DARK_END)


def test_aurora_missing_sources_safe_noop() -> None:
    assert _aurora_alerts(_make_aurora(observed_kp=7.0), astronomy=_make_astronomy(darkness=None)) == []
    assert (
        evaluate_aurora_alerts(
            aurora=None,
            astronomy=_make_astronomy(),
            forecast=_make_night_forecast(10.0),
            current=CurrentConditions(),
            now_utc=NIGHT_NOW,
        )
        == []
    )


def test_aurora_moon_set_for_most_of_night_allows_prime() -> None:
    def severity(moon_up: float) -> list[str]:
        astro = _make_astronomy(windows=[_night(0, moon_pct=80.0, moon_up=moon_up)])
        return [a.severity for a in _aurora_alerts(_make_aurora(observed_kp=6.5), astronomy=astro)]

    assert severity(1.0) == ["advisory"]  # 80% effective
    assert severity(0.25) == ["prime"]  # 20% effective


def test_quiet_ovation_overrides_current_indices_but_not_ovation_or_unknown() -> None:
    quiet = _make_aurora(observed_kp=6.0, current_g_scale=2, bz_nt=-12.0, overhead_prob=0, north_prob=3)
    loud = _make_aurora(observed_kp=6.0, overhead_prob=0, north_prob=40)
    unknown = _make_aurora(observed_kp=6.0)
    assert _aurora_alerts(quiet) == []
    assert len(_aurora_alerts(loud)) == 1
    assert len(_aurora_alerts(unknown)) == 1


def test_stale_ovation_does_not_gate() -> None:
    aurora = _make_aurora(observed_kp=6.0, overhead_prob=0, north_prob=3).model_copy(
        update={
            "ovation": OvationSummaryItem(
                site_lon_360=239,
                site_lat=47,
                observation_time_utc="2026-12-28T00:00:00Z",
                overhead_probability=0,
                north_horizon_max_probability=3,
            )
        }
    )
    assert len(_aurora_alerts(aurora)) == 1


@pytest.mark.parametrize(
    ("block_start", "fires"),
    [
        ("2026-12-28T03:00:00Z", True),  # 03-06Z runs well past now+30min
        ("2026-12-28T00:00:00Z", False),  # 00-03Z ended before now
        ("2026-12-28T01:30:00Z", False),  # 01:30-04:30Z ends within OVATION's range
    ],
)
def test_quiet_ovation_vs_forecast_block(block_start: str, fires: bool) -> None:
    aurora = _make_aurora(overhead_prob=0, north_prob=2, kp_forecast=[_kp(block_start, 6.0)])
    assert bool(_aurora_alerts(aurora)) is fires


def test_swpc_observed_alert_counts_only_while_recent_and_not_contradicted() -> None:
    def fires(issued: str, **ovation: int) -> bool:
        aurora = _make_aurora(active_alerts=[_swpc("alert", g_scale=1, issued=issued)], **ovation)
        return bool(_aurora_alerts(aurora))

    assert fires("2026-12-28T03:00:00Z")
    assert not fires("2026-12-27T23:00:00Z")  # 5h old
    assert not fires("2026-12-28T03:00:00Z", overhead_prob=0, north_prob=2)


def test_newer_watch_supersedes_older_for_same_day() -> None:
    older = _swpc("watch", daily={"2026-12-28": 3}, issued="2026-12-26T12:00:00Z")
    newer = _swpc("watch", daily={"2026-12-28": 0}, issued="2026-12-27T12:00:00Z")
    assert _aurora_alerts(_make_aurora(active_alerts=[older, newer]), now_utc=DAY_NOW) == []
    assert len(_aurora_alerts(_make_aurora(active_alerts=[older]), now_utc=DAY_NOW)) == 1


def test_aurora_alerts_per_night_within_lookahead() -> None:
    windows = [_night(i) for i in range(5)]
    aurora = _make_aurora(
        fetched_at="2026-12-27T20:00:00Z",
        kp_forecast=[_kp(_iso(FIRST_NIGHT + timedelta(days=i, hours=4)), 6.0) for i in range(5)],
    )
    alerts = _aurora_alerts(
        aurora,
        now_utc=DAY_NOW,
        astronomy=_make_astronomy(windows=windows),
        forecast=_make_night_forecast(10.0, nights=2),
    )
    # Lookahead is 3 nights; night 3 has no hourly clouds yet, so it is advisory only.
    assert [(a.id, a.severity) for a in alerts] == [
        ("aurora-viewing-2026-12-27", "prime"),
        ("aurora-viewing-2026-12-28", "prime"),
        ("aurora-viewing-2026-12-29", "advisory"),
    ]
    assert alerts[2].metrics["cloud_forecast_available"] is False
    assert alerts[2].metrics["night_cloud_cover_pct"] is None


def test_aurora_cloud_cover_uses_remaining_hours_of_current_night() -> None:
    hourly = [
        HourlyForecastItem(time_utc=_iso(FIRST_NIGHT + timedelta(hours=h)), cloud_cover=0.0 if h < 2 else 90.0)
        for h in range(11)
    ]
    forecast = ForecastSection(open_meteo_hourly=hourly)
    # Clear 02-04Z has passed at 04:00Z; the rest of the night is overcast.
    assert _aurora_alerts(_make_aurora(observed_kp=7.0), forecast=forecast) == []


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
    peak_date: str = "2026-12-28",
    peak_duration_hours: float = 24.0,
    active_start: str = "2026-12-01",
    active_end: str = "2027-01-15",
    moon_pct: float = 15.0,
) -> MeteorShowerItem:
    return MeteorShowerItem(
        code=code,
        name=name,
        active_start=active_start,
        active_end=active_end,
        peak_date=peak_date,
        peak_utc=peak_utc,
        peak_duration_hours=peak_duration_hours,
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
        ("prime_peak_in_window", _make_shower(), 15.0, 20.0, "prime"),
        ("moderate_zhr_is_advisory", _make_shower(code="ORI", name="Orionids", zhr=25), 15.0, 20.0, "advisory"),
        # 120 * 0.5^(24/12) = 30
        ("peak_a_day_after_window", _make_shower(peak_utc="2026-12-29T13:00:00Z"), 15.0, 20.0, "advisory"),
        ("date_only_peak_assumes_noon_utc", _make_shower(peak_utc=None), 15.0, 20.0, "prime"),
        # Quadrantids-like sharp peak 3h before dusk: 120 * 0.5^(3/3) = 60.
        (
            "sharp_peak_just_before_dusk",
            _make_shower(code="QUA", name="Quadrantids", peak_utc="2026-12-27T23:00:00Z", peak_duration_hours=6.0),
            15.0,
            20.0,
            "prime",
        ),
        # Non-trigger boundaries
        (
            "sharp_peak_in_daylight",
            _make_shower(code="QUA", name="Quadrantids", peak_utc="2026-12-27T16:00:00Z", peak_duration_hours=6.0),
            0.0,
            5.0,
            None,
        ),
        ("peak_too_far_away", _make_shower(peak_utc="2026-12-30T03:00:00Z"), 0.0, 5.0, None),
        ("low_zhr_below_20", _make_shower(code="LYR", name="Lyrids", zhr=18), 0.0, 5.0, None),
        ("outside_active_dates", _make_shower(active_start="2026-12-04", active_end="2026-12-17"), 0.0, 5.0, None),
        ("clouds_above_35pct", _make_shower(), 36.0, 10.0, None),
        ("bright_moon_above_50pct", _make_shower(), 5.0, 51.0, None),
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
        now_utc=DAY_NOW,
    )
    if expected_severity is None:
        assert alerts == [], f"Expected no alert for {name}, got {alerts}"
    else:
        assert [a.severity for a in alerts] == [expected_severity], name
        assert alerts[0].id == f"meteor-shower-{shower.code.lower()}-2026-12-28"
        assert alerts[0].category == "meteor_shower"


def test_meteor_alerts_per_night_with_moon_per_window() -> None:
    # Peak between nights 0 and 1; night 1 has a bright moon that sets early.
    windows = [_night(0, moon_pct=20.0), _night(1, moon_pct=90.0, moon_up=0.25), _night(2, moon_pct=95.0)]
    shower = _make_shower(peak_utc="2026-12-28T20:00:00Z")
    alerts = evaluate_meteor_shower_alerts(
        astronomy=_make_astronomy(windows=windows, showers=[shower]),
        forecast=_make_night_forecast(10.0, nights=3),
        current=CurrentConditions(),
        now_utc=DAY_NOW,
    )
    assert [(a.id, a.severity) for a in alerts] == [
        ("meteor-shower-gem-2026-12-27", "prime"),  # 7h after window: ~80/h, 20% moon
        ("meteor-shower-gem-2026-12-28", "prime"),  # 7h before window: ~80/h, 22.5% effective moon
    ]
    assert alerts[1].metrics["effective_moon_pct"] == 22.5
    # Night 2: full moon up all night -> no alert.
    assert all(a.metrics["night_of"] != "2026-12-29" for a in alerts)


def test_meteor_lookahead_reaches_a_week_without_cloud_forecast() -> None:
    windows = [_night(i) for i in range(8)]
    shower = _make_shower(peak_utc=_iso(FIRST_NIGHT + timedelta(days=6, hours=5)), peak_duration_hours=12.0)
    far = _make_shower(
        code="PER",
        name="Perseids",
        peak_utc=_iso(FIRST_NIGHT + timedelta(days=10, hours=5)),
        peak_duration_hours=12.0,
    )
    alerts = evaluate_meteor_shower_alerts(
        astronomy=_make_astronomy(windows=windows, showers=[shower, far]),
        forecast=_make_night_forecast(10.0, nights=2),
        current=CurrentConditions(),
        now_utc=DAY_NOW,
    )
    assert [(a.id, a.severity) for a in alerts] == [("meteor-shower-gem-2027-01-02", "advisory")]
    assert alerts[0].metrics["cloud_forecast_available"] is False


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
                _make_shower(code="GEM", name="Geminids", zhr=120),
                _make_shower(code="ORI", name="Orionids", zhr=25),
            ],
        ),
    )

    alerts = evaluate_snapshot_alerts(snapshot)
    assert [(a.severity, a.tone, a.category, a.id) for a in alerts] == [
        ("prime", "opportunity", "aurora", "aurora-viewing-2026-12-28"),
        ("prime", "opportunity", "meteor_shower", "meteor-shower-gem-2026-12-28"),
        ("watch", "hazard", "air_quality", "wildfire-smoke-air-quality"),
        ("advisory", "hazard", "heat_solar", "high-elevation-heat-solar"),
        ("advisory", "opportunity", "meteor_shower", "meteor-shower-ori-2026-12-28"),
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
            showers=[_make_shower(code="GEM", name="Geminids", zhr=120)],
        ),
        generated_at_utc="2026-12-28T04:00:00Z",
        now_utc=NIGHT_NOW,
    )
    assert [a.id for a in alerts] == ["aurora-viewing-2026-12-28", "meteor-shower-gem-2026-12-28"]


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

