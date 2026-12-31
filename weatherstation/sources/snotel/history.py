"""SNOTEL water-year snowpack history, season boundaries, and ESP trajectory engine."""

from __future__ import annotations

import asyncio
import math
import sqlite3
import statistics
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from weatherstation_units import Length, Temperature

from ...formatting import round_opt, to_utc_iso, utc_now
from ...schema import (
    DailyForecastItem,
    DateQuantiles,
    MeltoutDateForecast,
    SnowDepthChartSeries,
    SnowpackCalibration,
    SnowpackFan,
    SnowpackHistoryMeta,
    SnowpackHistorySnapshot,
    SnowpackOutlook,
    SnowpackSeasonStats,
    SnowpackTrajectory,
    SnowpackTrajectoryMode,
    SweChartSeries,
    ValueQuantiles,
)
from .client import SNOTEL_FIXED_PST, Duration, parse_snotel_timestamp
from .store import SnotelSQLiteStore, load_json_dict
from .summary import _is_valid_value

# Fixed 366-slot water-year calendar anchored to leap WY 2020 (Oct 1 2019 .. Sep 30 2020).
_REF_WY_START = date(2019, 10, 1)
WATER_YEAR_DAYS: tuple[str, ...] = tuple(
    (_REF_WY_START + timedelta(days=i)).strftime("%m-%d") for i in range(366)
)
MM_DD_TO_SLOT: dict[str, int] = {mm_dd: idx for idx, mm_dd in enumerate(WATER_YEAR_DAYS)}

SLOT_OCT_15 = MM_DD_TO_SLOT["10-15"]
SLOT_DEC_01 = MM_DD_TO_SLOT["12-01"]
SLOT_DEC_15 = MM_DD_TO_SLOT["12-15"]
SLOT_DEC_31 = MM_DD_TO_SLOT["12-31"]
SLOT_JAN_31 = MM_DD_TO_SLOT["01-31"]
SLOT_FEB_28 = MM_DD_TO_SLOT["02-28"]
SLOT_MAR_01 = MM_DD_TO_SLOT["03-01"]
SLOT_APR_01 = MM_DD_TO_SLOT["04-01"]
SLOT_MAY_15 = MM_DD_TO_SLOT["05-15"]

# Metric thresholds matching physical snowpack definitions.
SPELL_SWE_MM = 5.0           # ~0.2 in — sustained snowpack floor
SIG_SPELL_MIN_DAYS = 5       # significant spell minimum duration
SIG_SPELL_MIN_PEAK_MM = 12.7 # ~0.5 in — ignores brief spring dustings
FALL_LOCKIN_SWE_MM = 101.6   # ~4.0 in — above this in fall, treated as established pack
MELTOUT_SWE_MM = 2.5         # ~0.1 in — snow-free threshold for simulations
CURRENT_ONSET_PEAK_MM = 50.8 # ~2.0 in — confirms current-WY sustained onset
CURRENT_ONSET_DAYS = 14
MIN_COMPLETE_DAYS = 250
MIN_SUMMER_SLOT = 300        # late July+
MIN_POR_YEARS = 5
MIN_WEATHER_YEARS = 10
MIN_SLOT_SAMPLES = 3
MAX_FORECAST_DAYS = 7
TEMP_REGIME_DAMPING = 0.4
TEMP_REGIME_MAX_SHIFT_C = 2.5
FORECAST_JITTER_CYCLE_C: tuple[float, ...] = (-0.75, 0.0, 0.75)
CALIBRATION_CACHE_VERSION = "v1"


@dataclass(slots=True)
class DailyMetricRecord:
    """Single day of cleaned SNOTEL observations in canonical metric units."""

    obs_date: date
    slot: int
    swe_mm: float | None = None
    snwd_m: float | None = None
    tavg_c: float | None = None
    prcp_mm: float | None = None


@dataclass(slots=True, frozen=True)
class SeasonBoundaries:
    """Extracted water-year snowpack season boundaries (slot indices 0..365)."""

    water_year: int
    onset_slot: int
    peak_slot: int
    peak_swe_mm: float
    meltout_slot: int
    snwd_complete: bool = False


def water_year_for_date(d: date) -> int:
    """Return the water year (Oct 1–Sep 30) containing `d`."""
    return d.year + 1 if d.month >= 10 else d.year


def date_to_wy_slot(d: date) -> int:
    """Map calendar date `d` to fixed 366-slot index (`0` = Oct 1, `151` = Feb 29, `365` = Sep 30)."""
    return MM_DD_TO_SLOT[d.strftime("%m-%d")]


def wy_slot_to_mm_dd(slot: int) -> str:
    """Map a fixed water-year slot (clamped to 0..365) to `MM-DD`."""
    return WATER_YEAR_DAYS[max(0, min(365, int(round(slot))))]


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    """Linear-interpolated quantile over a non-empty sorted sequence."""
    n = len(sorted_vals)
    if n == 1:
        return float(sorted_vals[0])
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return float(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]))


def _theil_sen_days_per_decade(points: Sequence[tuple[int, int]]) -> float | None:
    """Compute robust Theil-Sen slope in days per decade."""
    n = len(points)
    if n < 5:
        return None
    slopes: list[float] = []
    for i in range(n):
        x1, y1 = points[i]
        for j in range(i + 1, n):
            x2, y2 = points[j]
            if x2 != x1:
                slopes.append((y2 - y1) / (x2 - x1))
    if not slopes:
        return None
    return round_opt(statistics.median(slopes) * 10.0, 2)


def _date_quantiles_from_slots(slots: Sequence[int]) -> DateQuantiles:
    if not slots:
        return DateQuantiles(sample_years=0)
    ordered = sorted(float(s) for s in slots)
    return DateQuantiles(
        earliest=wy_slot_to_mm_dd(int(round(ordered[0]))),
        p25=wy_slot_to_mm_dd(int(round(_quantile(ordered, 0.25)))),
        median=wy_slot_to_mm_dd(int(round(_quantile(ordered, 0.50)))),
        p75=wy_slot_to_mm_dd(int(round(_quantile(ordered, 0.75)))),
        latest=wy_slot_to_mm_dd(int(round(ordered[-1]))),
        sample_years=len(ordered),
    )


def _value_quantiles(vals: Sequence[float], *, ndigits: int = 1) -> ValueQuantiles:
    if not vals:
        return ValueQuantiles(sample_years=0)
    ordered = sorted(float(v) for v in vals)
    return ValueQuantiles(
        min=round_opt(ordered[0], ndigits),
        p25=round_opt(_quantile(ordered, 0.25), ndigits),
        median=round_opt(_quantile(ordered, 0.50), ndigits),
        p75=round_opt(_quantile(ordered, 0.75), ndigits),
        max=round_opt(ordered[-1], ndigits),
        sample_years=len(ordered),
    )


def _rows_to_water_years(
    rows: Sequence[tuple[Any, ...]],
) -> tuple[dict[int, dict[int, DailyMetricRecord]], date | None]:
    """Convert raw SQLite rows into `{wy: {slot: DailyMetricRecord}}` and latest PST date."""
    by_wy: dict[int, dict[int, DailyMetricRecord]] = defaultdict(dict)
    latest_date: date | None = None

    for end_date, wteq, snwd, tavg, prcp, qc_flags_json in rows:
        try:
            obs_date = parse_snotel_timestamp(end_date).astimezone(SNOTEL_FIXED_PST).date()
        except ValueError:
            continue
        qc_flags = load_json_dict(qc_flags_json)

        swe_mm = (
            Length.from_in(float(wteq)).mm
            if _is_valid_value("wteq", wteq, qc_flags.get("WTEQ"))
            else None
        )
        snwd_m = (
            Length.from_in(float(snwd)).m
            if _is_valid_value("snwd", snwd, qc_flags.get("SNWD"))
            else None
        )
        tavg_c = (
            Temperature.from_f(float(tavg)).c
            if _is_valid_value("tavg", tavg, qc_flags.get("TAVG"))
            else None
        )
        prcp_mm = (
            max(0.0, Length.from_in(float(prcp)).mm)
            if _is_valid_value("prcp", prcp, qc_flags.get("PRCP"))
            else None
        )

        if swe_mm is None and snwd_m is None and tavg_c is None and prcp_mm is None:
            continue

        wy = water_year_for_date(obs_date)
        slot = date_to_wy_slot(obs_date)
        by_wy[wy][slot] = DailyMetricRecord(
            obs_date=obs_date,
            slot=slot,
            swe_mm=swe_mm,
            snwd_m=snwd_m,
            tavg_c=tavg_c,
            prcp_mm=prcp_mm,
        )
        if latest_date is None or obs_date > latest_date:
            latest_date = obs_date

    return dict(by_wy), latest_date


def _find_snow_spells(
    wy_records: dict[int, DailyMetricRecord],
    *,
    min_swe_mm: float = SPELL_SWE_MM,
) -> list[tuple[int, int, float]]:
    """Return continuous `(start_slot, end_slot, peak_swe_mm)` spells with `swe_mm >= min_swe_mm`."""
    if not wy_records:
        return []
    spells: list[tuple[int, int, float]] = []
    in_spell = False
    s_start = 0
    s_peak = 0.0
    last_pos = -1

    for slot in sorted(wy_records):
        rec = wy_records[slot]
        val = rec.swe_mm
        if val is None:
            continue
        if val >= min_swe_mm:
            if not in_spell:
                in_spell = True
                s_start = slot
                s_peak = val
            else:
                if val > s_peak:
                    s_peak = val
            last_pos = slot
        else:
            if in_spell:
                spells.append((s_start, last_pos, s_peak))
                in_spell = False

    if in_spell:
        spells.append((s_start, last_pos, s_peak))
    return spells


def extract_season_boundaries(
    wy: int,
    wy_records: dict[int, DailyMetricRecord],
) -> SeasonBoundaries | None:
    """Extract sustained onset, peak SWE, and final melt-out for a complete water year."""
    swe_pts = [
        (slot, rec.swe_mm)
        for slot, rec in sorted(wy_records.items())
        if rec.swe_mm is not None
    ]
    if len(swe_pts) < MIN_COMPLETE_DAYS or swe_pts[-1][0] < MIN_SUMMER_SLOT:
        return None

    peak_swe = max(val for _, val in swe_pts)
    if peak_swe < SPELL_SWE_MM:
        return None
    peak_slot = next(slot for slot, val in swe_pts if val == peak_swe)

    spells = _find_snow_spells(wy_records, min_swe_mm=SPELL_SWE_MM)
    main_spell = next((sp for sp in spells if sp[0] <= peak_slot <= sp[1]), None)
    if main_spell is None:
        return None
    onset_slot = main_spell[0]

    sig_spells = [
        sp
        for sp in spells
        if (sp[1] - sp[0] + 1) >= SIG_SPELL_MIN_DAYS and sp[2] >= SIG_SPELL_MIN_PEAK_MM
    ]
    if not sig_spells:
        meltout_slot = min(365, main_spell[1] + 1)
    else:
        meltout_slot = min(365, sig_spells[-1][1] + 1)

    snwd_count = sum(1 for rec in wy_records.values() if rec.snwd_m is not None)
    return SeasonBoundaries(
        water_year=wy,
        onset_slot=onset_slot,
        peak_slot=peak_slot,
        peak_swe_mm=peak_swe,
        meltout_slot=meltout_slot,
        snwd_complete=snwd_count >= MIN_COMPLETE_DAYS,
    )


def _current_wy_onset(wy_records: dict[int, DailyMetricRecord]) -> str | None:
    """Return `YYYY-MM-DD` if current WY has a confirmed sustained pack, else `None`."""
    spells = _find_snow_spells(wy_records, min_swe_mm=SPELL_SWE_MM)
    for start_slot, end_slot, peak_swe in spells:
        length = end_slot - start_slot + 1
        if peak_swe >= CURRENT_ONSET_PEAK_MM or length >= CURRENT_ONSET_DAYS:
            rec = wy_records.get(start_slot)
            if rec is not None:
                return rec.obs_date.isoformat()
    return None


def _current_wy_peak(wy_records: dict[int, DailyMetricRecord]) -> tuple[float | None, str | None]:
    swe_pts = [
        (rec.obs_date, rec.swe_mm)
        for _, rec in sorted(wy_records.items())
        if rec.swe_mm is not None
    ]
    if not swe_pts:
        return None, None
    peak_val = max(val for _, val in swe_pts)
    if peak_val <= 0.0:
        return 0.0, None
    peak_date = next(d for d, val in swe_pts if val == peak_val)
    return round_opt(peak_val, 1), peak_date.isoformat()


def _daily_step_swe(
    swe_mm: float,
    tavg_c: float,
    prcp_mm: float,
    mf_mm_per_c: float,
    ros_factor: float,
    t0_c: float,
    tsnow_c: float,
) -> float:
    if tavg_c <= tsnow_c - 1.0:
        snow_frac = 1.0
    elif tavg_c >= tsnow_c + 1.0:
        snow_frac = 0.0
    else:
        snow_frac = (tsnow_c + 1.0 - tavg_c) * 0.5

    snow_acc = prcp_mm * snow_frac
    rain_mm = prcp_mm * (1.0 - snow_frac)
    melt = mf_mm_per_c * max(0.0, tavg_c - t0_c) + ros_factor * rain_mm * max(0.0, tavg_c)
    updated = swe_mm + snow_acc - melt
    return updated if updated > 0.0 else 0.0


def _spring_mf(slot: int, mf_mar: float, mf_may: float) -> float:
    if slot <= SLOT_MAR_01:
        return mf_mar
    if slot >= SLOT_MAY_15:
        return mf_may
    frac = (slot - SLOT_MAR_01) / (SLOT_MAY_15 - SLOT_MAR_01)
    return mf_mar + (mf_may - mf_mar) * frac


def _build_weather_arrays(
    by_wy: dict[int, dict[int, DailyMetricRecord]],
    wys: Sequence[int],
) -> dict[int, tuple[list[float | None], list[float]]]:
    """Build dense 366-slot `(tavg_c, prcp_mm)` arrays per water year for fast simulation."""
    out: dict[int, tuple[list[float | None], list[float]]] = {}
    for wy in wys:
        recs = by_wy[wy]
        t_arr: list[float | None] = [None] * 366
        p_arr: list[float] = [0.0] * 366
        for slot, rec in recs.items():
            t_arr[slot] = rec.tavg_c
            p_arr[slot] = rec.prcp_mm if rec.prcp_mm is not None else 0.0
        # Fill Feb 29 from Feb 28 for non-leap years to avoid artificial gaps.
        if t_arr[151] is None and t_arr[SLOT_FEB_28] is not None:
            t_arr[151] = t_arr[SLOT_FEB_28]
            p_arr[151] = p_arr[SLOT_FEB_28]
        out[wy] = (t_arr, p_arr)
    return out


def _simulate_spring_slots(
    start_slot: int,
    start_swe: float,
    t_arr: Sequence[float | None],
    p_arr: Sequence[float],
    mf_mar: float,
    mf_may: float,
    ros_factor: float,
    t0_c: float,
    tsnow_c: float,
    end_slot: int = 320,
) -> int:
    swe = start_swe
    if swe <= MELTOUT_SWE_MM:
        return start_slot
    for slot in range(start_slot, min(366, end_slot)):
        tc = t_arr[slot]
        if tc is None:
            continue
        swe = _daily_step_swe(
            swe,
            tc,
            p_arr[slot],
            _spring_mf(slot, mf_mar, mf_may),
            ros_factor,
            t0_c,
            tsnow_c,
        )
        if swe <= MELTOUT_SWE_MM:
            return slot + 1
    return min(365, end_slot)


def _simulate_fall_clears(
    start_slot: int,
    start_swe: float,
    t_arr: Sequence[float | None],
    p_arr: Sequence[float],
    mf_fall: float,
    ros_factor: float,
    t0_c: float,
    tsnow_c: float,
    horizon_slot: int = SLOT_JAN_31,
) -> bool:
    swe = start_swe
    if swe <= MELTOUT_SWE_MM:
        return True
    for slot in range(start_slot, min(366, horizon_slot)):
        tc = t_arr[slot]
        if tc is None:
            continue
        swe = _daily_step_swe(swe, tc, p_arr[slot], mf_fall, ros_factor, t0_c, tsnow_c)
        if swe <= MELTOUT_SWE_MM:
            return True
    return False


def calibrate_snowpack_model(
    by_wy: dict[int, dict[int, DailyMetricRecord]],
    boundaries_by_wy: dict[int, SeasonBoundaries],
    weather_wys: Sequence[int],
) -> SnowpackCalibration:
    """Self-calibrate spring melt-out and fall melt-off degree-day + rain-on-snow parameters."""
    weather_arrays = _build_weather_arrays(by_wy, weather_wys)

    # Precompute spring calibration cases: (start_slot, start_swe, t_arr, p_arr, actual_meltout_slot)
    spring_cases: list[tuple[int, float, list[float | None], list[float], int]] = []
    for wy in weather_wys:
        b = boundaries_by_wy.get(wy)
        if b is None:
            continue
        recs = by_wy[wy]
        t_arr, p_arr = weather_arrays[wy]
        for ck in (SLOT_MAR_01, SLOT_APR_01):
            rec = recs.get(ck)
            if rec is not None and rec.swe_mm is not None and rec.swe_mm > 12.7:
                spring_cases.append((ck, rec.swe_mm, t_arr, p_arr, b.meltout_slot))

    best_err = float("inf")
    best_params = (1.5, 4.0, 0.015, -1.0, 1.5)
    if spring_cases:
        for t0_c in (-1.0, 0.0):
            for tsnow_c in (1.0, 1.5):
                for mf_mar in (1.0, 1.5, 2.0):
                    for mf_may in (3.0, 4.0, 5.0):
                        for ros_factor in (0.0, 0.015, 0.03):
                            err = 0.0
                            for ck, swe0, t_arr, p_arr, actual_mo in spring_cases:
                                pred = _simulate_spring_slots(
                                    ck, swe0, t_arr, p_arr, mf_mar, mf_may, ros_factor, t0_c, tsnow_c
                                )
                                err += abs(pred - actual_mo)
                            if err < best_err:
                                best_err = err
                                best_params = (mf_mar, mf_may, ros_factor, t0_c, tsnow_c)

    mf_mar, mf_may, ros_factor, t0_c, tsnow_c = best_params

    # Precompute fall melt-off cases: (slot, swe_mm, t_arr, p_arr, actually_melted_off)
    fall_cases: list[tuple[int, float, list[float | None], list[float], float]] = []
    for wy in weather_wys:
        recs = by_wy[wy]
        t_arr, p_arr = weather_arrays[wy]
        for slot in range(SLOT_OCT_15, SLOT_DEC_15 + 1, 3):
            rec = recs.get(slot)
            if rec is None or rec.swe_mm is None or not (SPELL_SWE_MM <= rec.swe_mm <= FALL_LOCKIN_SWE_MM):
                continue
            cleared = any(
                (r := recs.get(s)) is not None and r.swe_mm is not None and r.swe_mm <= MELTOUT_SWE_MM
                for s in range(slot + 1, SLOT_JAN_31 + 1)
            )
            fall_cases.append((slot, rec.swe_mm, t_arr, p_arr, 1.0 if cleared else 0.0))

    best_mf_fall = max(1.0, mf_mar)
    if fall_cases:
        best_brier = float("inf")
        for mf_fall in (0.8, 1.2, 1.6, 2.0, 2.5, 3.0):
            # Evaluate single-year Brier score against actual melt-off outcome.
            brier = 0.0
            for slot, swe0, t_arr, p_arr, y_true in fall_cases:
                pred = 1.0 if _simulate_fall_clears(
                    slot, swe0, t_arr, p_arr, mf_fall, ros_factor, t0_c, tsnow_c
                ) else 0.0
                brier += (pred - y_true) ** 2
            if brier < best_brier:
                best_brier = brier
                best_mf_fall = mf_fall

    return SnowpackCalibration(
        mf_fall_mm_per_c=round(best_mf_fall, 3),
        mf_mar_mm_per_c=round(mf_mar, 3),
        mf_may_mm_per_c=round(mf_may, 3),
        ros_factor=round(ros_factor, 4),
        t0_c=round(t0_c, 2),
        tsnow_c=round(tsnow_c, 2),
    )


def _extract_forecast_steps(
    as_of_date: date,
    daily_forecast: Sequence[DailyForecastItem] | None,
) -> dict[date, tuple[float, float]]:
    """Extract up to `MAX_FORECAST_DAYS` daily `(tavg_c, prcp_mm)` after `as_of_date`."""
    if not daily_forecast:
        return {}
    out: dict[date, tuple[float, float]] = {}
    for item in daily_forecast:
        try:
            fdate = date.fromisoformat(item.date[:10])
        except ValueError:
            continue
        if fdate < as_of_date or fdate >= as_of_date + timedelta(days=MAX_FORECAST_DAYS):
            continue
        if item.temperature_max is None or item.temperature_min is None:
            continue
        tavg_c = 0.5 * (float(item.temperature_max) + float(item.temperature_min))
        prcp_mm = max(0.0, float(item.precipitation_sum)) if item.precipitation_sum is not None else 0.0
        out[fdate] = (tavg_c, prcp_mm)
    return out


def _compute_temp_regime_shift_c(
    by_wy: dict[int, dict[int, DailyMetricRecord]],
    current_wy: int,
    as_of_slot: int,
    ensemble_wys: Sequence[int],
) -> float | None:
    """Compute damped winter (Dec 1..as_of) temperature anomaly shift in °C."""
    if as_of_slot < SLOT_DEC_01 + 15:
        return None

    def _window_mean(wy: int) -> float | None:
        recs = by_wy.get(wy, {})
        vals = [
            rec.tavg_c
            for slot, rec in recs.items()
            if SLOT_DEC_01 <= slot <= as_of_slot and rec.tavg_c is not None
        ]
        return statistics.mean(vals) if len(vals) >= 20 else None

    cur_mean = _window_mean(current_wy)
    if cur_mean is None:
        return None
    hist_means = [m for wy in ensemble_wys if (m := _window_mean(wy)) is not None]
    if len(hist_means) < 5:
        return None
    anom = cur_mean - statistics.mean(hist_means)
    shift = max(-TEMP_REGIME_MAX_SHIFT_C, min(TEMP_REGIME_MAX_SHIFT_C, TEMP_REGIME_DAMPING * anom))
    return round_opt(shift, 2)


def run_snowpack_esp(
    *,
    by_wy: dict[int, dict[int, DailyMetricRecord]],
    current_wy: int,
    as_of_date: date,
    current_swe_mm: float | None,
    ensemble_wys: Sequence[int],
    calibration: SnowpackCalibration,
    daily_forecast: Sequence[DailyForecastItem] | None = None,
) -> SnowpackTrajectory:
    """Run forward ESP simulation in `snow_free`, `fall_persistence`, or `spring_meltout` mode."""
    as_of_slot = date_to_wy_slot(as_of_date)
    as_of_iso = as_of_date.isoformat()
    forecast_map = _extract_forecast_steps(as_of_date, daily_forecast)
    forecast_days_used = len(forecast_map)
    ens_years = list(ensemble_wys)

    if current_swe_mm is None or current_swe_mm < SPELL_SWE_MM:
        return SnowpackTrajectory(
            outlook=SnowpackOutlook(
                mode="snow_free",
                as_of_date=as_of_iso,
                current_swe_mm=round_opt(current_swe_mm, 1) if current_swe_mm is not None else None,
                forecast_days_used=forecast_days_used,
                ensemble_years=ens_years,
            ),
            swe_fan_mm=None,
            calibration=calibration,
        )

    weather_arrays = _build_weather_arrays(by_wy, ensemble_wys)

    # Mode selection: Oct 1–Dec 31 with < 4.0" SWE -> fall persistence probability.
    if as_of_slot <= SLOT_DEC_31 and current_swe_mm < FALL_LOCKIN_SWE_MM:
        mode: SnowpackTrajectoryMode = "fall_persistence"
        jan31 = date(current_wy, 1, 31)
        clearing_dates: list[date] = []
        cleared_count = 0

        for idx, wy in enumerate(ensemble_wys):
            t_arr, p_arr = weather_arrays[wy]
            jitter = FORECAST_JITTER_CYCLE_C[idx % len(FORECAST_JITTER_CYCLE_C)]
            swe = current_swe_mm
            d = as_of_date
            cleared_on: date | None = None
            while d <= jan31:
                if d in forecast_map:
                    tc, prcp_mm = forecast_map[d]
                    tc += jitter
                else:
                    slot = date_to_wy_slot(d)
                    raw_t = t_arr[slot]
                    if raw_t is None:
                        d += timedelta(days=1)
                        continue
                    tc = raw_t
                    prcp_mm = p_arr[slot]
                swe = _daily_step_swe(
                    swe,
                    tc,
                    prcp_mm,
                    calibration.mf_fall_mm_per_c,
                    calibration.ros_factor,
                    calibration.t0_c,
                    calibration.tsnow_c,
                )
                if swe <= MELTOUT_SWE_MM:
                    cleared_on = d + timedelta(days=1)
                    break
                d += timedelta(days=1)
            if cleared_on is not None:
                cleared_count += 1
                clearing_dates.append(cleared_on)

        prob = round_opt(cleared_count / len(ensemble_wys), 3) if ensemble_wys else None
        expected_clear: str | None = None
        if clearing_dates:
            clearing_dates.sort()
            mid_idx = len(clearing_dates) // 2
            expected_clear = clearing_dates[mid_idx].isoformat()

        return SnowpackTrajectory(
            outlook=SnowpackOutlook(
                mode=mode,
                as_of_date=as_of_iso,
                current_swe_mm=round_opt(current_swe_mm, 1),
                forecast_days_used=forecast_days_used,
                ensemble_years=ens_years,
                melt_off_probability=prob,
                expected_melt_off_date=expected_clear,
            ),
            swe_fan_mm=None,
            calibration=calibration,
        )

    # Established winter/spring snowpack -> spring melt-out date + forward SWE fan.
    mode = "spring_meltout"
    temp_shift = _compute_temp_regime_shift_c(by_wy, current_wy, as_of_slot, ensemble_wys)
    shift_c = temp_shift or 0.0
    sim_end = date(current_wy, 8, 15)
    max_days = max(1, (sim_end - as_of_date).days + 1)

    meltout_offsets: list[int] = []
    member_curves: list[list[float]] = []

    for idx, wy in enumerate(ensemble_wys):
        t_arr, p_arr = weather_arrays[wy]
        jitter = FORECAST_JITTER_CYCLE_C[idx % len(FORECAST_JITTER_CYCLE_C)]
        swe = current_swe_mm
        curve: list[float] = [swe]
        melt_offset = max_days
        melted = False

        for offset in range(max_days - 1):
            d = as_of_date + timedelta(days=offset)
            slot = date_to_wy_slot(d)
            if not melted:
                if d in forecast_map:
                    tc, prcp_mm = forecast_map[d]
                    tc += jitter
                else:
                    raw_t = t_arr[slot]
                    if raw_t is None:
                        curve.append(swe)
                        continue
                    tc = raw_t + shift_c
                    prcp_mm = p_arr[slot]
                swe = _daily_step_swe(
                    swe,
                    tc,
                    prcp_mm,
                    _spring_mf(slot, calibration.mf_mar_mm_per_c, calibration.mf_may_mm_per_c),
                    calibration.ros_factor,
                    calibration.t0_c,
                    calibration.tsnow_c,
                )
                if swe <= MELTOUT_SWE_MM:
                    swe = 0.0
                    melt_offset = offset + 1
                    melted = True
            curve.append(swe)

        meltout_offsets.append(melt_offset)
        member_curves.append(curve)

    meltout_offsets.sort()
    def _offset_iso(q: float) -> str:
        off = int(round(_quantile([float(x) for x in meltout_offsets], q)))
        return (as_of_date + timedelta(days=off)).isoformat()

    p90_offset = int(round(_quantile([float(x) for x in meltout_offsets], 0.90)))
    fan_len = max(1, min(max_days, p90_offset + 1))

    fan_p25: list[float] = []
    fan_med: list[float] = []
    fan_p75: list[float] = []
    for step in range(fan_len):
        vals = sorted(curve[step] for curve in member_curves if step < len(curve))
        fan_p25.append(round(_quantile(vals, 0.25), 1))
        fan_med.append(round(_quantile(vals, 0.50), 1))
        fan_p75.append(round(_quantile(vals, 0.75), 1))

    return SnowpackTrajectory(
        outlook=SnowpackOutlook(
            mode=mode,
            as_of_date=as_of_iso,
            current_swe_mm=round_opt(current_swe_mm, 1),
            forecast_days_used=forecast_days_used,
            ensemble_years=ens_years,
            temp_regime_shift_c=temp_shift,
            predicted_meltout_date=MeltoutDateForecast(
                p10=_offset_iso(0.10),
                p25=_offset_iso(0.25),
                median=_offset_iso(0.50),
                p75=_offset_iso(0.75),
                p90=_offset_iso(0.90),
            ),
        ),
        swe_fan_mm=SnowpackFan(
            start_date=as_of_iso,
            p25=fan_p25,
            median=fan_med,
            p75=fan_p75,
        ),
        calibration=calibration,
    )


def _compute_slot_series(
    by_wy: dict[int, dict[int, DailyMetricRecord]],
    por_wys: Sequence[int],
    baseline_wys: Sequence[int],
    current_wy: int,
    previous_wy: int,
) -> tuple[SweChartSeries, SnowDepthChartSeries | None]:
    por_min: list[float | None] = []
    por_max: list[float | None] = []
    p10: list[float | None] = []
    p30: list[float | None] = []
    med: list[float | None] = []
    mean: list[float | None] = []
    p70: list[float | None] = []
    p90: list[float | None] = []
    cur_swe: list[float | None] = []
    prev_swe: list[float | None] = []

    cur_recs = by_wy.get(current_wy, {})
    prev_recs = by_wy.get(previous_wy, {})

    for slot in range(366):
        por_vals = sorted(
            rec.swe_mm
            for wy in por_wys
            if (rec := by_wy[wy].get(slot)) is not None and rec.swe_mm is not None
        )
        base_vals = sorted(
            rec.swe_mm
            for wy in baseline_wys
            if (rec := by_wy[wy].get(slot)) is not None and rec.swe_mm is not None
        )
        if len(por_vals) >= MIN_SLOT_SAMPLES:
            por_min.append(round(por_vals[0], 1))
            por_max.append(round(por_vals[-1], 1))
        else:
            por_min.append(None)
            por_max.append(None)

        if len(base_vals) >= MIN_SLOT_SAMPLES:
            p10.append(round(_quantile(base_vals, 0.10), 1))
            p30.append(round(_quantile(base_vals, 0.30), 1))
            med.append(round(_quantile(base_vals, 0.50), 1))
            mean.append(round(statistics.mean(base_vals), 1))
            p70.append(round(_quantile(base_vals, 0.70), 1))
            p90.append(round(_quantile(base_vals, 0.90), 1))
        else:
            p10.append(None)
            p30.append(None)
            med.append(None)
            mean.append(None)
            p70.append(None)
            p90.append(None)

        c_rec = cur_recs.get(slot)
        p_rec = prev_recs.get(slot)
        cur_swe.append(round(c_rec.swe_mm, 1) if (c_rec is not None and c_rec.swe_mm is not None) else None)
        prev_swe.append(round(p_rec.swe_mm, 1) if (p_rec is not None and p_rec.swe_mm is not None) else None)

    swe_series = SweChartSeries(
        por_min=por_min,
        por_max=por_max,
        p10=p10,
        p30=p30,
        median=med,
        mean=mean,
        p70=p70,
        p90=p90,
        current_wy=cur_swe,
        previous_wy=prev_swe,
    )

    snwd_wys = [
        wy
        for wy in por_wys
        if sum(1 for rec in by_wy[wy].values() if rec.snwd_m is not None) >= MIN_COMPLETE_DAYS
    ]
    snow_depth_series: SnowDepthChartSeries | None = None
    if len(snwd_wys) >= MIN_POR_YEARS:
        snwd_base = snwd_wys[-len(baseline_wys) :]
        sd_med: list[float | None] = []
        sd_cur: list[float | None] = []
        sd_prev: list[float | None] = []
        for slot in range(366):
            vals = sorted(
                rec.snwd_m
                for wy in snwd_base
                if (rec := by_wy[wy].get(slot)) is not None and rec.snwd_m is not None
            )
            sd_med.append(round(_quantile(vals, 0.50), 2) if len(vals) >= MIN_SLOT_SAMPLES else None)
            c_rec = cur_recs.get(slot)
            p_rec = prev_recs.get(slot)
            sd_cur.append(round(c_rec.snwd_m, 2) if (c_rec is not None and c_rec.snwd_m is not None) else None)
            sd_prev.append(round(p_rec.snwd_m, 2) if (p_rec is not None and p_rec.snwd_m is not None) else None)
        snow_depth_series = SnowDepthChartSeries(
            median=sd_med,
            current_wy=sd_cur,
            previous_wy=sd_prev,
        )

    return swe_series, snow_depth_series


def _build_snowpack_history_sync(
    db_path: str | Path,
    station_triplet: str,
    *,
    duration: Duration = Duration.DAILY,
    baseline_years: int = 20,
    daily_forecast: Sequence[DailyForecastItem] | None = None,
    generated_at_utc: str | None = None,
) -> SnowpackHistorySnapshot | None:
    store = SnotelSQLiteStore(db_path)
    raw_rows = store.query_daily_history_sync(station_triplet, duration=duration)
    if not raw_rows:
        return None

    by_wy, latest_date = _rows_to_water_years(raw_rows)
    if latest_date is None:
        return None

    current_wy = water_year_for_date(latest_date)
    previous_wy = current_wy - 1

    boundaries_by_wy: dict[int, SeasonBoundaries] = {}
    for wy in sorted(by_wy):
        # Exclude the in-progress current water year from historical climatology.
        if wy == current_wy:
            continue
        b = extract_season_boundaries(wy, by_wy[wy])
        if b is not None:
            boundaries_by_wy[wy] = b

    por_wys = sorted(boundaries_by_wy)
    if len(por_wys) < MIN_POR_YEARS:
        return None

    baseline_wys = por_wys[-min(baseline_years, len(por_wys)) :]

    swe_series, snow_depth_series = _compute_slot_series(
        by_wy, por_wys, baseline_wys, current_wy, previous_wy
    )

    cur_recs = by_wy.get(current_wy, {})
    cur_peak_mm, cur_peak_date = _current_wy_peak(cur_recs)
    cur_onset = _current_wy_onset(cur_recs)

    base_bounds = [boundaries_by_wy[wy] for wy in baseline_wys]
    season_stats = SnowpackSeasonStats(
        baseline_window_years=[baseline_wys[0], baseline_wys[-1]],
        sustained_onset=_date_quantiles_from_slots([b.onset_slot for b in base_bounds]),
        current_wy_onset=cur_onset,
        peak_swe_date=_date_quantiles_from_slots([b.peak_slot for b in base_bounds]),
        peak_swe_mm=_value_quantiles([b.peak_swe_mm for b in base_bounds], ndigits=1),
        current_wy_peak_swe_mm=cur_peak_mm,
        current_wy_peak_date=cur_peak_date,
        melt_out=_date_quantiles_from_slots([b.meltout_slot for b in base_bounds]),
        melt_out_trend_days_per_decade=_theil_sen_days_per_decade(
            [(wy, boundaries_by_wy[wy].meltout_slot) for wy in por_wys]
        ),
        onset_trend_days_per_decade=_theil_sen_days_per_decade(
            [(wy, boundaries_by_wy[wy].onset_slot) for wy in por_wys]
        ),
    )

    # Identify weather years with sufficient TAVG + PRCP for ESP calibration & ensemble.
    weather_wys = [
        wy
        for wy in por_wys
        if sum(
            1 for rec in by_wy[wy].values() if rec.tavg_c is not None and rec.prcp_mm is not None
        )
        >= MIN_COMPLETE_DAYS
    ]
    trajectory: SnowpackTrajectory | None = None
    if len(weather_wys) >= MIN_WEATHER_YEARS:
        ensemble_wys = weather_wys[-min(baseline_years, len(weather_wys)) :]
        cal_key = f"{weather_wys[0]}-{weather_wys[-1]}:{len(weather_wys)}:{CALIBRATION_CACHE_VERSION}"
        calibration: SnowpackCalibration | None = None
        cached = store.get_cached_calibration_sync(station_triplet, duration, cal_key)
        if cached is not None:
            try:
                calibration = SnowpackCalibration.model_validate(cached)
            except Exception:
                calibration = None
        if calibration is None:
            calibration = calibrate_snowpack_model(by_wy, boundaries_by_wy, weather_wys)
            try:
                store.set_cached_calibration_sync(
                    station_triplet,
                    duration,
                    cal_key,
                    calibration.model_dump(mode="json"),
                )
            except sqlite3.Error:
                pass
        latest_rec = cur_recs.get(date_to_wy_slot(latest_date))
        cur_swe_mm = latest_rec.swe_mm if latest_rec is not None else None
        if cur_swe_mm is None:
            # Fall back to most recent valid SWE in current WY.
            valid_cur = [
                rec.swe_mm
                for _, rec in sorted(cur_recs.items())
                if rec.swe_mm is not None
            ]
            if valid_cur:
                cur_swe_mm = valid_cur[-1]
        trajectory = run_snowpack_esp(
            by_wy=by_wy,
            current_wy=current_wy,
            as_of_date=latest_date,
            current_swe_mm=cur_swe_mm,
            ensemble_wys=ensemble_wys,
            calibration=calibration,
            daily_forecast=daily_forecast,
        )

    gen_utc = generated_at_utc or to_utc_iso(utc_now()) or ""
    meta = SnowpackHistoryMeta(
        generated_at_utc=gen_utc,
        as_of_date=latest_date.isoformat(),
        station_triplet=station_triplet,
        water_year=current_wy,
        por_start_year=por_wys[0],
        por_end_year=por_wys[-1],
        por_year_count=len(por_wys),
        baseline_start_year=baseline_wys[0],
        baseline_end_year=baseline_wys[-1],
        baseline_year_count=len(baseline_wys),
    )

    return SnowpackHistorySnapshot(
        meta=meta,
        water_year_days=list(WATER_YEAR_DAYS),
        swe_mm=swe_series,
        snow_depth_m=snow_depth_series,
        season_stats=season_stats,
        trajectory=trajectory,
    )


async def build_snowpack_history(
    db_path: str | Path,
    station_triplet: str,
    *,
    duration: Duration = Duration.DAILY,
    baseline_years: int = 20,
    daily_forecast: Sequence[DailyForecastItem] | None = None,
    generated_at_utc: str | None = None,
) -> SnowpackHistorySnapshot | None:
    """Build a `SnowpackHistorySnapshot` asynchronously from a local SNOTEL SQLite DB."""
    return await asyncio.to_thread(
        _build_snowpack_history_sync,
        db_path,
        station_triplet,
        duration=duration,
        baseline_years=baseline_years,
        daily_forecast=daily_forecast,
        generated_at_utc=generated_at_utc,
    )
