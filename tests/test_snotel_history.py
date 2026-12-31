"""Offline unit tests for SNOTEL water-year snowpack history and ESP trajectory engine."""

from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from weatherstation.formatting import to_compact_json
from weatherstation.schema import DailyForecastItem, SnowpackHistorySnapshot
from weatherstation.sources.snotel import (
    WATER_YEAR_DAYS,
    Duration,
    SnotelObservation,
    SnotelSQLiteStore,
    build_snowpack_history,
    date_to_wy_slot,
    extract_season_boundaries,
    parse_snotel_timestamp,
    water_year_for_date,
)
from weatherstation.sources.snotel.history import (
    DailyMetricRecord,
    _rows_to_water_years,
    calibrate_snowpack_model,
    run_snowpack_esp,
)

TRIPLET = "352:WA:SNTL"


def _obs(code: str, obs_date: date, value: float) -> SnotelObservation:
    stamp = parse_snotel_timestamp(obs_date.isoformat())
    return SnotelObservation(
        station_triplet=TRIPLET,
        element_code=code,
        ordinal=1,
        duration=Duration.DAILY,
        start_date=stamp,
        end_date=stamp,
        value=value,
    )


def _synth_wy_observations(
    wy: int,
    *,
    peak_in: float = 15.0,
    onset_doy_offset: int = 45,  # Nov 15
    peak_doy_offset: int = 165,  # Mar 15
    melt_doy_offset: int = 215,  # May 4
    temp_offset_f: float = 0.0,
    include_temp: bool = True,
    include_snwd: bool = True,
    early_dusting: bool = False,
    late_dusting: bool = False,
    multi_spell: bool = False,
    end_date_limit: date | None = None,
) -> list[SnotelObservation]:
    """Generate deterministic daily SNOTEL observations for water year `wy`."""
    start = date(wy - 1, 10, 1)
    end = date(wy, 9, 30)
    if end_date_limit is not None and end_date_limit < end:
        end = end_date_limit

    out: list[SnotelObservation] = []
    d = start
    while d <= end:
        idx = (d - start).days
        if multi_spell:
            # Drought year with 3 separate snow spells ending Apr 10 (idx ~192)
            if 55 <= idx <= 115:
                swe = 3.0 * (1.0 - abs(idx - 85) / 31.0)
            elif 125 <= idx <= 160:
                swe = 1.5 * (1.0 - abs(idx - 142) / 18.0)
            elif 175 <= idx <= 192:
                swe = 2.0 * (1.0 - abs(idx - 183) / 10.0)
            else:
                swe = 0.0
        elif idx < onset_doy_offset:
            swe = 0.0
        elif idx <= peak_doy_offset:
            frac = (idx - onset_doy_offset) / max(1, peak_doy_offset - onset_doy_offset)
            swe = max(0.2, peak_in * frac)
        elif idx < melt_doy_offset:
            frac = (idx - peak_doy_offset) / max(1, melt_doy_offset - peak_doy_offset)
            swe = max(0.2, peak_in * (1.0 - frac))
        else:
            swe = 0.0

        if early_dusting and 20 <= idx <= 24:
            swe = 0.6
        if late_dusting and idx == melt_doy_offset + 15:
            swe = 0.3

        swe = max(0.0, swe)
        out.append(_obs("WTEQ", d, round(swe, 2)))
        if include_snwd:
            out.append(_obs("SNWD", d, round(swe * 3.0, 1)))
        if include_temp:
            # Simple seasonal temperature curve in °F: cold in Jan (~24°F), warm in Jul (~62°F).
            import math

            tavg = 43.0 - 19.0 * math.cos(2.0 * math.pi * (idx - 105) / 365.0) + temp_offset_f
            prcp = 0.3 if (idx % 5 == 0 and idx < 180) else 0.05 if idx % 7 == 0 else 0.0
            out.append(_obs("TAVG", d, round(tavg, 1)))
            out.append(_obs("PRCP", d, round(prcp, 2)))
        d += timedelta(days=1)
    return out


async def _populate_db(
    db_path: Path,
    wys: list[int],
    *,
    include_temp: bool = True,
    include_snwd: bool = True,
    current_wy_end: date | None = None,
    current_wy_peak_in: float = 14.0,
) -> SnotelSQLiteStore:
    store = SnotelSQLiteStore(db_path)
    await store.initialize()
    all_obs: list[SnotelObservation] = []
    for i, wy in enumerate(wys):
        peak = 12.0 + (i % 5) * 2.0
        melt = 205 + (i % 4) * 5
        temp_off = -2.0 + (i % 5) * 1.0
        all_obs.extend(
            _synth_wy_observations(
                wy,
                peak_in=peak,
                melt_doy_offset=melt,
                temp_offset_f=temp_off,
                include_temp=include_temp,
                include_snwd=include_snwd,
            )
        )
    if current_wy_end is not None:
        cur_wy = water_year_for_date(current_wy_end)
        all_obs.extend(
            _synth_wy_observations(
                cur_wy,
                peak_in=current_wy_peak_in,
                include_temp=include_temp,
                include_snwd=include_snwd,
                end_date_limit=current_wy_end,
            )
        )
    await store.upsert_observations(all_obs, source="test")
    return store


def test_water_year_calendar_and_leap_alignment() -> None:
    assert len(WATER_YEAR_DAYS) == 366
    assert WATER_YEAR_DAYS[0] == "10-01"
    assert WATER_YEAR_DAYS[150] == "02-28"
    assert WATER_YEAR_DAYS[151] == "02-29"
    assert WATER_YEAR_DAYS[152] == "03-01"
    assert WATER_YEAR_DAYS[365] == "09-30"

    assert water_year_for_date(date(2026, 10, 1)) == 2027
    assert water_year_for_date(date(2026, 9, 30)) == 2026
    # Mar 1 always lands on slot 152 in both leap and non-leap years.
    assert date_to_wy_slot(date(2024, 3, 1)) == 152
    assert date_to_wy_slot(date(2025, 3, 1)) == 152
    assert date_to_wy_slot(date(2024, 2, 29)) == 151


def test_season_boundaries_filter_dustings_and_multi_spell_drought() -> None:
    # Early dusting in Oct and 1-day late dusting in May must be ignored.
    obs_dust = _synth_wy_observations(
        2022,
        onset_doy_offset=45,
        peak_doy_offset=165,
        melt_doy_offset=215,
        early_dusting=True,
        late_dusting=True,
    )
    rows = [
        (
            o.end_date.isoformat().replace("+00:00", "Z"),
            o.value if o.element_code == "WTEQ" else None,
            None,
            None,
            None,
            "{}",
        )
        for o in obs_dust
        if o.element_code == "WTEQ"
    ]
    by_wy, _ = _rows_to_water_years(rows)
    b = extract_season_boundaries(2022, by_wy[2022])
    assert b is not None
    # Onset is Nov 15 (slot 45), NOT Oct 21 (slot 20).
    assert b.onset_slot == 45
    # Melt-out is slot 215 (non-leap offset shifted by fixed Feb 29 slot = 216), NOT +15d later.
    assert b.meltout_slot == date_to_wy_slot(date(2021, 10, 1) + timedelta(days=215))

    # Multi-spell drought year picks the end of the LAST significant spell (Apr 10+).
    obs_multi = _synth_wy_observations(2005, multi_spell=True)
    rows_m = [
        (
            o.end_date.isoformat().replace("+00:00", "Z"),
            o.value if o.element_code == "WTEQ" else None,
            None,
            None,
            None,
            "{}",
        )
        for o in obs_multi
        if o.element_code == "WTEQ"
    ]
    by_wy_m, _ = _rows_to_water_years(rows_m)
    bm = extract_season_boundaries(2005, by_wy_m[2005])
    assert bm is not None
    expected_last_spell_end = date_to_wy_slot(date(2004, 10, 1) + timedelta(days=192)) + 1
    assert bm.meltout_slot == expected_last_spell_end


def test_insufficient_history_returns_none_or_omits_trajectory(tmp_path: Path) -> None:
    # Only 3 complete water years -> returns None.
    db_short = tmp_path / "short.sqlite"
    asyncio.run(_populate_db(db_short, [2023, 2024, 2025], current_wy_end=date(2025, 12, 15)))
    assert asyncio.run(build_snowpack_history(db_short, TRIPLET)) is None

    # 6 complete water years without temperature -> chart + stats present, trajectory=None.
    db_notemp = tmp_path / "notemp.sqlite"
    asyncio.run(
        _populate_db(
            db_notemp,
            list(range(2020, 2026)),
            include_temp=False,
            include_snwd=False,
            current_wy_end=date(2025, 12, 15),
        )
    )
    snap = asyncio.run(build_snowpack_history(db_notemp, TRIPLET))
    assert snap is not None
    assert snap.meta.por_year_count == 6
    assert snap.snow_depth_m is None
    assert snap.trajectory is None
    assert len(snap.swe_mm.median) == 366


def test_fall_persistence_warm_ros_vs_cold_freeze(tmp_path: Path) -> None:
    db_path = tmp_path / "fall.sqlite"
    wys = list(range(2014, 2026))
    asyncio.run(_populate_db(db_path, wys, current_wy_end=date(2025, 12, 1)))
    store = SnotelSQLiteStore(db_path)
    raw = store.query_daily_history_sync(TRIPLET, Duration.DAILY)
    by_wy, _ = _rows_to_water_years(raw)
    boundaries = {
        wy: b for wy in wys if (b := extract_season_boundaries(wy, by_wy[wy])) is not None
    }
    cal = calibrate_snowpack_model(by_wy, boundaries, wys)

    warm_ros_forecast = [
        DailyForecastItem(
            date=(date(2025, 12, 1) + timedelta(days=i)).isoformat(),
            temperature_max=10.0,
            temperature_min=5.0,
            precipitation_sum=35.0,
        )
        for i in range(7)
    ]
    cold_forecast = [
        DailyForecastItem(
            date=(date(2025, 12, 1) + timedelta(days=i)).isoformat(),
            temperature_max=-2.0,
            temperature_min=-8.0,
            precipitation_sum=5.0,
        )
        for i in range(7)
    ]

    warm_traj = run_snowpack_esp(
        by_wy=by_wy,
        current_wy=2026,
        as_of_date=date(2025, 12, 1),
        current_swe_mm=30.0,  # ~1.2"
        ensemble_wys=wys,
        calibration=cal,
        daily_forecast=warm_ros_forecast,
    )
    cold_traj = run_snowpack_esp(
        by_wy=by_wy,
        current_wy=2026,
        as_of_date=date(2025, 12, 1),
        current_swe_mm=30.0,
        ensemble_wys=wys,
        calibration=cal,
        daily_forecast=cold_forecast,
    )

    assert warm_traj.outlook.mode == "fall_persistence"
    assert cold_traj.outlook.mode == "fall_persistence"
    assert warm_traj.outlook.melt_off_probability == 1.0
    assert warm_traj.outlook.expected_melt_off_date is not None
    assert cold_traj.outlook.melt_off_probability is not None
    assert cold_traj.outlook.melt_off_probability < warm_traj.outlook.melt_off_probability


def test_spring_meltout_esp_ordering_fan_and_schema_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "spring.sqlite"
    wys = list(range(2014, 2026))
    asyncio.run(_populate_db(db_path, wys, current_wy_end=date(2026, 3, 20)))

    warm_fcst = [
        DailyForecastItem(
            date=(date(2026, 3, 20) + timedelta(days=i)).isoformat(),
            temperature_max=14.0,
            temperature_min=6.0,
            precipitation_sum=0.0,
        )
        for i in range(7)
    ]
    cold_fcst = [
        DailyForecastItem(
            date=(date(2026, 3, 20) + timedelta(days=i)).isoformat(),
            temperature_max=0.0,
            temperature_min=-6.0,
            precipitation_sum=10.0,
        )
        for i in range(7)
    ]

    warm = asyncio.run(
        build_snowpack_history(db_path, TRIPLET, baseline_years=12, daily_forecast=warm_fcst)
    )
    cold = asyncio.run(
        build_snowpack_history(db_path, TRIPLET, baseline_years=12, daily_forecast=cold_fcst)
    )
    assert warm is not None and cold is not None
    assert warm.trajectory is not None and cold.trajectory is not None
    assert warm.snow_depth_m is not None
    assert warm.trajectory.outlook.mode == "spring_meltout"

    wm = warm.trajectory.outlook.predicted_meltout_date
    cm = cold.trajectory.outlook.predicted_meltout_date
    assert wm is not None and cm is not None
    assert wm.p10 is not None and wm.p25 is not None and wm.median is not None
    assert wm.p75 is not None and wm.p90 is not None
    assert wm.p10 <= wm.p25 <= wm.median <= wm.p75 <= wm.p90
    assert wm.median < cm.median  # type: ignore[operator]

    fan = warm.trajectory.swe_fan_mm
    assert fan is not None
    assert fan.start_date == "2026-03-20"
    assert fan.median[0] == pytest.approx(warm.trajectory.outlook.current_swe_mm, abs=0.1)
    assert len(fan.p25) == len(fan.median) == len(fan.p75)
    assert fan.median[7] < fan.median[0]

    # Compact JSON round-trip validation
    compact = to_compact_json(warm)
    reparsed = SnowpackHistorySnapshot.model_validate(json.loads(compact))
    assert reparsed.meta.station_triplet == TRIPLET
    assert len(compact.encode("utf-8")) < 40_000


def test_calibration_cache_hits_and_invalidates_on_new_water_year(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import weatherstation.sources.snotel.history as history_mod

    db_path = tmp_path / "cache.sqlite"
    wys = list(range(2014, 2025))
    store = asyncio.run(_populate_db(db_path, wys, current_wy_end=date(2026, 3, 20)))

    # 1. Cold run computes and caches calibration.
    first = asyncio.run(build_snowpack_history(db_path, TRIPLET, baseline_years=12))
    assert first is not None and first.trajectory is not None
    assert first.trajectory.calibration is not None

    # 2. Warm run hits cache and never invokes calibrate_snowpack_model.
    def _fail_if_called(*_args, **_kwargs):
        raise AssertionError("calibrate_snowpack_model should not be called on cache hit")

    monkeypatch.setattr(history_mod, "calibrate_snowpack_model", _fail_if_called)
    second = asyncio.run(build_snowpack_history(db_path, TRIPLET, baseline_years=12))
    assert second is not None and second.trajectory is not None
    assert second.trajectory.calibration == first.trajectory.calibration

    # 3. Adding a new complete water year invalidates the cache key and recalibrates once.
    calls = 0
    real_calibrate = calibrate_snowpack_model

    def _counting_calibrate(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_calibrate(*args, **kwargs)

    monkeypatch.setattr(history_mod, "calibrate_snowpack_model", _counting_calibrate)
    extra_obs = _synth_wy_observations(2025, peak_in=16.0, melt_doy_offset=210)
    asyncio.run(store.upsert_observations(extra_obs, source="test"))

    third = asyncio.run(build_snowpack_history(db_path, TRIPLET, baseline_years=12))
    assert third is not None and third.trajectory is not None
    assert calls == 1
    assert third.meta.por_year_count == len(wys) + 1
