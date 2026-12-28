"""SNOTEL series cleaning, deltas, water-year totals, and day-of-year historical statistics."""

from __future__ import annotations

import asyncio
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any

from weatherstation_units import Length, Temperature

from ...formatting import round_opt, utc_now
from .client import (
    SNOTEL_FIXED_PST,
    AWDBClient,
    Duration,
    SnotelObservation,
    _normalize_duration,
    format_utc_timestamp,
    parse_snotel_timestamp,
)
from .store import (
    HARD_OUTLIER_BOUNDS,
    HARD_OUTLIER_SENTINELS,
    REJECTED_QC_FLAGS,
    SnotelSQLiteStore,
    aggregate_observations,
    load_json_dict,
)

DEFAULT_SUMMARY_ELEMENTS: tuple[str, ...] = ("SNWD", "WTEQ", "TOBS", "TMAX", "TMIN", "PREC")
DEFAULT_HOURLY_SUMMARY_ELEMENTS: tuple[str, ...] = ("SNWD", "WTEQ", "TOBS", "PREC")


@dataclass(slots=True, frozen=True)
class SnotelDeltas:
    """24h / 48h / 72h deltas for snow depth, SWE, and accumulated precipitation."""

    snwd_24h: Length | None = None
    snwd_48h: Length | None = None
    snwd_72h: Length | None = None
    wteq_24h: Length | None = None
    wteq_48h: Length | None = None
    wteq_72h: Length | None = None
    prec_24h: Length | None = None
    prec_48h: Length | None = None
    prec_72h: Length | None = None


@dataclass(slots=True, frozen=True)
class HistoricalMetricStats:
    """Historical day-of-year comparison statistics across prior years."""

    current: Length | None = None
    median: Length | None = None
    min: Length | None = None
    max: Length | None = None
    percent_of_median: float | None = None
    percentile: float | None = None
    sample_years: int = 0


@dataclass(slots=True, frozen=True)
class HistoricalComparison:
    """Day-of-year (±window_days) comparison against prior years in SQLite."""

    target_month_day: str
    window_days: int = 3
    snwd: HistoricalMetricStats | None = None
    wteq: HistoricalMetricStats | None = None
    prec: HistoricalMetricStats | None = None


@dataclass(slots=True, frozen=True)
class SnotelSummary:
    """Typed summary of current SNOTEL conditions, recent deltas, and historical context (metric)."""

    station_triplet: str
    duration: Duration = Duration.DAILY
    observed_at: datetime | None = None
    snwd: Length | None = None
    wteq: Length | None = None
    tobs: Temperature | None = None
    tmax: Temperature | None = None
    tmin: Temperature | None = None
    prec: Length | None = None
    water_year_precip: Length | None = None
    precip_today: Length | None = None
    precip_yesterday: Length | None = None
    deltas: SnotelDeltas = field(default_factory=SnotelDeltas)
    historical_comparison: HistoricalComparison | None = None


def _is_valid_value(column: str, value: float | None, qc_flag: str | None = None) -> bool:
    if value is None:
        return False
    if isinstance(qc_flag, str) and qc_flag.strip().upper() in REJECTED_QC_FLAGS:
        return False
    numeric = float(value)
    if math.isnan(numeric) or math.isinf(numeric) or numeric in HARD_OUTLIER_SENTINELS:
        return False
    bounds = HARD_OUTLIER_BOUNDS.get(column)
    return bounds is None or (bounds[0] <= numeric <= bounds[1])


def clean_hourly_series(
    series: list[tuple[datetime, float]],
    *,
    max_step_diff: float,
    mad_scale: float = 6.0,
    neighbor_span: int = 3,
    smooth_window: int = 0,
) -> list[tuple[datetime, float]]:
    """Reject ultrasonic/sensor spikes in an hourly series and optionally apply a trailing median."""
    if len(series) < 3:
        return list(series)

    cleaned: list[tuple[datetime, float]] = []
    n = len(series)
    for idx, (dt_utc, val) in enumerate(series):
        left = [series[j][1] for j in range(max(0, idx - neighbor_span), idx)]
        right = [series[j][1] for j in range(idx + 1, min(n, idx + neighbor_span + 1))]
        neighbors = left + right
        if len(neighbors) >= 2:
            local_med = float(median(neighbors))
            local_mad = float(median([abs(x - local_med) for x in neighbors]))
            threshold = max(max_step_diff, mad_scale * 1.4826 * local_mad)
            if abs(val - local_med) > threshold:
                continue
        cleaned.append((dt_utc, val))

    if smooth_window > 1 and len(cleaned) >= 2:
        smoothed: list[tuple[datetime, float]] = []
        for idx, (dt_utc, _) in enumerate(cleaned):
            window_vals = [cleaned[j][1] for j in range(max(0, idx - smooth_window + 1), idx + 1)]
            smoothed.append((dt_utc, float(median(window_vals))))
        return smoothed

    return cleaned


def _compute_delta(
    series: list[tuple[datetime, float]],
    *,
    hours: int,
    tolerance: timedelta,
    non_negative: bool = False,
) -> Length | None:
    if len(series) < 2:
        return None
    latest_dt, latest_val = series[-1]
    target_dt = latest_dt - timedelta(hours=hours)
    best_diff: timedelta | None = None
    best_val: float | None = None
    for dt_utc, val in series[:-1]:
        diff = abs(dt_utc - target_dt)
        if diff <= tolerance and (best_diff is None or diff < best_diff):
            best_diff = diff
            best_val = val
    if best_val is None:
        return None
    delta_in = latest_val - best_val
    if non_negative and delta_in < 0:
        return None
    return Length.from_in(delta_in)


def _doy_leap(month: int, day: int) -> int:
    return date(2000, month, day).timetuple().tm_yday


def _circular_day_distance(doy_a: int, doy_b: int) -> int:
    diff = abs(doy_a - doy_b)
    return min(diff, 366 - diff)


def _cohort_year(obs_date: date, target_date: date, window_days: int) -> int | None:
    target_doy = _doy_leap(target_date.month, target_date.day)
    obs_doy = _doy_leap(obs_date.month, obs_date.day)
    if _circular_day_distance(obs_doy, target_doy) > window_days:
        return None
    cohort = obs_date.year
    if target_doy <= window_days and obs_doy >= 366 - window_days:
        cohort += 1
    elif target_doy >= 366 - window_days and obs_doy <= window_days:
        cohort -= 1
    return cohort


def _build_metric_stats(
    current: Length | None,
    per_year_values_in: list[float],
) -> HistoricalMetricStats | None:
    if not per_year_values_in:
        return None
    per_year_lengths = [Length.from_in(val) for val in per_year_values_in]
    med_m = float(median(item.m for item in per_year_lengths))
    med = Length.from_m(med_m)
    pct_of_median = round_opt((current.m / med.m) * 100.0, 1) if (current is not None and med.m > 0) else None
    percentile: float | None = None
    if current is not None:
        below = sum(1 for item in per_year_lengths if item < current)
        equal = sum(1 for item in per_year_lengths if item == current)
        percentile = round_opt(((below + 0.5 * equal) / len(per_year_lengths)) * 100.0, 1)
    return HistoricalMetricStats(
        current=current,
        median=med,
        min=min(per_year_lengths),
        max=max(per_year_lengths),
        percent_of_median=pct_of_median,
        percentile=percentile,
        sample_years=len(per_year_lengths),
    )


def _summarize_rows(
    *,
    station_triplet: str,
    duration: Duration,
    rows: list[
        tuple[
            datetime,
            float | None,
            float | None,
            float | None,
            float | None,
            float | None,
            float | None,
            float | None,
            dict[str, Any],
        ]
    ],
    historical_comparison: HistoricalComparison | None = None,
) -> SnotelSummary:
    if not rows:
        return SnotelSummary(
            station_triplet=station_triplet,
            duration=duration,
            historical_comparison=historical_comparison,
        )

    snwd_series: list[tuple[datetime, float]] = []
    wteq_series: list[tuple[datetime, float]] = []
    tobs_series: list[tuple[datetime, float]] = []
    tmax_series: list[tuple[datetime, float]] = []
    tmin_series: list[tuple[datetime, float]] = []
    prec_series: list[tuple[datetime, float]] = []
    prcp_series: list[tuple[datetime, float]] = []
    latest_dt_utc: datetime | None = None

    for dt_utc, snwd, wteq, tobs, tmax, tmin, prec, prcp, qc_flags in rows:
        has_valid = False
        if _is_valid_value("snwd", snwd, qc_flags.get("SNWD")):
            snwd_series.append((dt_utc, float(snwd)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("wteq", wteq, qc_flags.get("WTEQ")):
            wteq_series.append((dt_utc, float(wteq)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("tobs", tobs, qc_flags.get("TOBS")):
            tobs_series.append((dt_utc, float(tobs)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("tmax", tmax, qc_flags.get("TMAX")):
            tmax_series.append((dt_utc, float(tmax)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("tmin", tmin, qc_flags.get("TMIN")):
            tmin_series.append((dt_utc, float(tmin)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("prec", prec, qc_flags.get("PREC")):
            prec_series.append((dt_utc, float(prec)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("prcp", prcp, qc_flags.get("PRCP")):
            prcp_series.append((dt_utc, float(prcp)))  # type: ignore[arg-type]
            has_valid = True
        if has_valid and (latest_dt_utc is None or dt_utc > latest_dt_utc):
            latest_dt_utc = dt_utc

    for series in (snwd_series, wteq_series, tobs_series, tmax_series, tmin_series, prec_series, prcp_series):
        series.sort(key=lambda item: item[0])

    if duration is Duration.HOURLY:
        snwd_series = clean_hourly_series(snwd_series, max_step_diff=4.0, smooth_window=3)
        wteq_series = clean_hourly_series(wteq_series, max_step_diff=2.0, smooth_window=0)
        tobs_series = clean_hourly_series(tobs_series, max_step_diff=15.0, smooth_window=0)
        cleaned_latest = [
            s[-1][0]
            for s in (snwd_series, wteq_series, tobs_series, tmax_series, tmin_series, prec_series, prcp_series)
            if s
        ]
        latest_dt_utc = max(cleaned_latest) if cleaned_latest else None

    tolerance = timedelta(hours=12) if duration is Duration.DAILY else timedelta(hours=3)
    latest_snwd = snwd_series[-1] if snwd_series else None
    latest_wteq = wteq_series[-1] if wteq_series else None
    latest_tobs = tobs_series[-1] if tobs_series else None
    latest_tmax = tmax_series[-1] if tmax_series else None
    latest_tmin = tmin_series[-1] if tmin_series else None
    latest_prec = prec_series[-1] if prec_series else None

    water_year_precip: Length | None = None
    if latest_prec is not None:
        water_year_precip = Length.from_in(latest_prec[1])
    elif prcp_series and latest_dt_utc is not None:
        latest_pst_date = latest_dt_utc.astimezone(SNOTEL_FIXED_PST).date()
        wy_start_year = latest_pst_date.year if latest_pst_date.month >= 10 else latest_pst_date.year - 1
        wy_start = date(wy_start_year, 10, 1)
        wy_sum = sum(
            val
            for dt_utc, val in prcp_series
            if wy_start <= dt_utc.astimezone(SNOTEL_FIXED_PST).date() <= latest_pst_date
        )
        water_year_precip = Length.from_in(wy_sum)

    precip_today: Length | None = None
    precip_yesterday: Length | None = None
    if prec_series and latest_dt_utc is not None:
        latest_pst_date = latest_dt_utc.astimezone(SNOTEL_FIXED_PST).date()
        yesterday_pst_date = latest_pst_date - timedelta(days=1)
        midnight_prec_by_date: dict[date, float] = {}
        for dt_utc, val in prec_series:
            pst_dt = dt_utc.astimezone(SNOTEL_FIXED_PST)
            if pst_dt.hour == 0 and pst_dt.minute == 0:
                midnight_prec_by_date[pst_dt.date()] = val
        start_today_val = midnight_prec_by_date.get(latest_pst_date)
        start_yesterday_val = midnight_prec_by_date.get(yesterday_pst_date)
        if duration is Duration.HOURLY and latest_prec is not None and start_today_val is not None:
            if latest_prec[0].astimezone(SNOTEL_FIXED_PST).date() == latest_pst_date:
                diff_today = latest_prec[1] - start_today_val
                if diff_today >= 0:
                    precip_today = Length.from_in(diff_today)
        if start_today_val is not None and start_yesterday_val is not None:
            diff_yesterday = start_today_val - start_yesterday_val
            if diff_yesterday >= 0:
                precip_yesterday = Length.from_in(diff_yesterday)

    return SnotelSummary(
        station_triplet=station_triplet,
        duration=duration,
        observed_at=latest_dt_utc,
        snwd=Length.from_in(latest_snwd[1]) if latest_snwd is not None else None,
        wteq=Length.from_in(latest_wteq[1]) if latest_wteq is not None else None,
        tobs=Temperature.from_f(latest_tobs[1]) if latest_tobs is not None else None,
        tmax=Temperature.from_f(latest_tmax[1]) if latest_tmax is not None else None,
        tmin=Temperature.from_f(latest_tmin[1]) if latest_tmin is not None else None,
        prec=Length.from_in(latest_prec[1]) if latest_prec is not None else None,
        water_year_precip=water_year_precip,
        precip_today=precip_today,
        precip_yesterday=precip_yesterday,
        deltas=SnotelDeltas(
            snwd_24h=_compute_delta(snwd_series, hours=24, tolerance=tolerance),
            snwd_48h=_compute_delta(snwd_series, hours=48, tolerance=tolerance),
            snwd_72h=_compute_delta(snwd_series, hours=72, tolerance=tolerance),
            wteq_24h=_compute_delta(wteq_series, hours=24, tolerance=tolerance),
            wteq_48h=_compute_delta(wteq_series, hours=48, tolerance=tolerance),
            wteq_72h=_compute_delta(wteq_series, hours=72, tolerance=tolerance),
            prec_24h=_compute_delta(prec_series, hours=24, tolerance=tolerance, non_negative=True),
            prec_48h=_compute_delta(prec_series, hours=48, tolerance=tolerance, non_negative=True),
            prec_72h=_compute_delta(prec_series, hours=72, tolerance=tolerance, non_negative=True),
        ),
        historical_comparison=historical_comparison,
    )


def summarize_observations(
    station_triplet: str,
    observations: Iterable[SnotelObservation],
    *,
    duration: Duration | str = Duration.DAILY,
) -> SnotelSummary:
    """Compute a stateless `SnotelSummary` from parsed `SnotelObservation` records."""
    duration_enum = _normalize_duration(duration)
    aggregated = aggregate_observations(
        obs for obs in observations if obs.station_triplet == station_triplet and obs.duration is duration_enum
    )
    rows = [
        (
            parse_snotel_timestamp(row["end_date"]),
            row["snwd"],
            row["wteq"],
            row["tobs"],
            row["tmax"],
            row["tmin"],
            row["prec"],
            row["prcp"],
            row["qc_flags_json"],
        )
        for row in aggregated
    ]
    return _summarize_rows(station_triplet=station_triplet, duration=duration_enum, rows=rows)


def _select_year_values(samples: list[tuple[bool, float]]) -> list[float]:
    """Prefer scrubbed midnight (00:00 PST) readings when present for a cohort year."""
    midnight = [val for is_midnight, val in samples if is_midnight]
    return midnight if midnight else [val for _, val in samples]


def _summarize_store_sync(
    store: SnotelSQLiteStore,
    station_triplet: str,
    duration: Duration,
    window_days: int,
) -> SnotelSummary:
    latest_end_date = store.query_latest_end_date_sync(station_triplet, duration)
    if latest_end_date is None:
        return SnotelSummary(station_triplet=station_triplet, duration=duration)

    latest_dt_utc = parse_snotel_timestamp(latest_end_date)
    latest_pst_date = latest_dt_utc.astimezone(SNOTEL_FIXED_PST).date()
    recent_cutoff_iso = format_utc_timestamp(latest_dt_utc - timedelta(days=5))
    recent_cutoff_date = (latest_pst_date - timedelta(days=5)).isoformat()
    cutoff = min(recent_cutoff_iso, recent_cutoff_date)

    raw_recent = store.query_recent_rows_sync(station_triplet, duration, cutoff)
    recent_rows = [
        (
            parse_snotel_timestamp(end_date),
            snwd,
            wteq,
            tobs,
            tmax,
            tmin,
            prec,
            prcp,
            load_json_dict(qc_flags_json),
        )
        for end_date, snwd, wteq, tobs, tmax, tmin, prec, prcp, qc_flags_json in raw_recent
    ]
    summary = _summarize_rows(station_triplet=station_triplet, duration=duration, rows=recent_rows)

    water_year_precip = summary.water_year_precip
    if summary.prec is None:
        wy_start_year = latest_pst_date.year if latest_pst_date.month >= 10 else latest_pst_date.year - 1
        wy_start = f"{wy_start_year:04d}-10-01"
        prcp_rows = store.query_water_year_prcp_sync(station_triplet, duration, wy_start)
        valid_prcp = [
            float(val)
            for end_date, val, qc_flags_json in prcp_rows
            if _is_valid_value("prcp", val, load_json_dict(qc_flags_json).get("PRCP"))
            and date(wy_start_year, 10, 1)
            <= parse_snotel_timestamp(end_date).astimezone(SNOTEL_FIXED_PST).date()
            <= latest_pst_date
        ]
        if valid_prcp:
            water_year_precip = Length.from_in(sum(valid_prcp))

    target_doy = _doy_leap(latest_pst_date.month, latest_pst_date.day)
    matching_mm_dd = sorted(
        {
            (date(2000, 1, 1) + timedelta(days=offset)).strftime("%m-%d")
            for offset in range(366)
            if _circular_day_distance(offset + 1, target_doy) <= window_days + 1
        }
    )
    hist_rows = store.query_historical_window_sync(station_triplet, duration, matching_mm_dd)

    snwd_by_year: dict[int, list[tuple[bool, float]]] = defaultdict(list)
    wteq_by_year: dict[int, list[tuple[bool, float]]] = defaultdict(list)
    prec_by_year: dict[int, list[tuple[bool, float]]] = defaultdict(list)

    for end_date, snwd, wteq, prec, qc_flags_json in hist_rows:
        try:
            obs_pst = parse_snotel_timestamp(end_date).astimezone(SNOTEL_FIXED_PST)
        except ValueError:
            continue
        cohort = _cohort_year(obs_pst.date(), latest_pst_date, window_days)
        if cohort is None or cohort == latest_pst_date.year:
            continue
        qc_flags = load_json_dict(qc_flags_json)
        is_midnight = obs_pst.hour == 0 and obs_pst.minute == 0
        if _is_valid_value("snwd", snwd, qc_flags.get("SNWD")):
            snwd_by_year[cohort].append((is_midnight, float(snwd)))
        if _is_valid_value("wteq", wteq, qc_flags.get("WTEQ")):
            wteq_by_year[cohort].append((is_midnight, float(wteq)))
        if _is_valid_value("prec", prec, qc_flags.get("PREC")):
            prec_by_year[cohort].append((is_midnight, float(prec)))

    snwd_stats = _build_metric_stats(
        summary.snwd,
        [float(median(_select_year_values(vals))) for vals in snwd_by_year.values() if vals],
    )
    wteq_stats = _build_metric_stats(
        summary.wteq,
        [float(median(_select_year_values(vals))) for vals in wteq_by_year.values() if vals],
    )
    prec_stats = _build_metric_stats(
        summary.prec,
        [float(median(_select_year_values(vals))) for vals in prec_by_year.values() if vals],
    )

    historical: HistoricalComparison | None = None
    if snwd_stats is not None or wteq_stats is not None or prec_stats is not None:
        historical = HistoricalComparison(
            target_month_day=latest_pst_date.strftime("%m-%d"),
            window_days=window_days,
            snwd=snwd_stats,
            wteq=wteq_stats,
            prec=prec_stats,
        )

    return SnotelSummary(
        station_triplet=summary.station_triplet,
        duration=summary.duration,
        observed_at=summary.observed_at,
        snwd=summary.snwd,
        wteq=summary.wteq,
        tobs=summary.tobs,
        tmax=summary.tmax,
        tmin=summary.tmin,
        prec=summary.prec,
        water_year_precip=water_year_precip,
        precip_today=summary.precip_today,
        precip_yesterday=summary.precip_yesterday,
        deltas=summary.deltas,
        historical_comparison=historical,
    )


async def summarize_snotel_store(
    store: SnotelSQLiteStore,
    station_triplet: str,
    *,
    duration: Duration | str = Duration.DAILY,
    window_days: int = 3,
) -> SnotelSummary:
    """Build a `SnotelSummary` with day-of-year historical comparison from `store`."""
    duration_enum = _normalize_duration(duration)
    return await asyncio.to_thread(_summarize_store_sync, store, station_triplet, duration_enum, window_days)


async def summarize_snotel_live(
    awdb_client: AWDBClient,
    station_triplet: str,
    *,
    duration: Duration | str = Duration.DAILY,
    lookback_days: int = 5,
    elements: Sequence[str] | None = None,
    now_utc: datetime | None = None,
) -> SnotelSummary:
    """Build a stateless `SnotelSummary` (no historical comparison) from a live recent-window fetch."""
    duration_enum = _normalize_duration(duration)
    selected_elements = (
        list(elements)
        if elements is not None
        else list(
            DEFAULT_HOURLY_SUMMARY_ELEMENTS
            if duration_enum is Duration.HOURLY
            else DEFAULT_SUMMARY_ELEMENTS
        )
    )
    reference_utc = utc_now(now_utc)
    end_pst_date = reference_utc.astimezone(SNOTEL_FIXED_PST).date()
    begin_pst_date = end_pst_date - timedelta(days=max(1, lookback_days))

    observations = await awdb_client.get_data_for_elements(
        station_triplet,
        elements=selected_elements,
        begin_date=begin_pst_date.isoformat(),
        end_date=end_pst_date.isoformat(),
        duration=duration_enum,
    )
    return summarize_observations(station_triplet, observations, duration=duration_enum)
