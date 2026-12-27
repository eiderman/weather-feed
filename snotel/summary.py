"""SNOTEL snowpack/precipitation summary and historical day-of-year comparison helpers.

Self-contained within `snotel/` (does not import `weatherstation/`).
NRCS Report Generator timestamps omit timezone offsets and remain in fixed PST (UTC-8, no DST)
year-round; all output timestamps are normalized to ISO-8601 UTC (`...Z`).
"""

from __future__ import annotations

import asyncio
import math
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median

from pydantic import BaseModel, ConfigDict, Field

from .client import AWDBClient, Duration, SnotelObservation, _normalize_duration
from .sync import HARD_OUTLIER_BOUNDS, HARD_OUTLIER_SENTINELS, SnotelSQLiteStore

SNOTEL_FIXED_PST = timezone(timedelta(hours=-8))
DEFAULT_SUMMARY_ELEMENTS: tuple[str, ...] = ("SNWD", "WTEQ", "TOBS", "PREC")


class _SnotelModel(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)


class SnotelDeltas(_SnotelModel):
    """24h / 48h / 72h deltas for snow depth, SWE, and accumulated precipitation."""

    snwd_24h_in: float | None = None
    snwd_48h_in: float | None = None
    snwd_72h_in: float | None = None
    wteq_24h_in: float | None = None
    wteq_48h_in: float | None = None
    wteq_72h_in: float | None = None
    prec_24h_in: float | None = None
    prec_48h_in: float | None = None
    prec_72h_in: float | None = None


class HistoricalMetricStats(_SnotelModel):
    """Historical day-of-year comparison statistics across prior years."""

    current: float | None = None
    median: float | None = None
    min: float | None = None
    max: float | None = None
    percent_of_median: float | None = None
    percentile: float | None = None
    sample_years: int = 0


class HistoricalComparison(_SnotelModel):
    """Day-of-year (±window_days) comparison against prior years in SQLite."""

    target_month_day: str
    window_days: int = 3
    snwd: HistoricalMetricStats | None = None
    wteq: HistoricalMetricStats | None = None
    prec: HistoricalMetricStats | None = None


class SnotelSummary(_SnotelModel):
    """Normalized summary of current SNOTEL conditions, recent deltas, and historical context."""

    station_triplet: str
    duration: str = "DAILY"
    observed_at_utc: str | None = None
    snwd_in: float | None = None
    wteq_in: float | None = None
    tobs_f: float | None = None
    prec_in: float | None = None
    water_year_precip_in: float | None = None
    deltas: SnotelDeltas = Field(default_factory=SnotelDeltas)
    historical_comparison: HistoricalComparison | None = None


def parse_snotel_timestamp(raw: str) -> datetime:
    """Parse an NRCS SNOTEL timestamp (fixed PST UTC-8 when naive) into a UTC-aware datetime."""
    text = raw.strip()
    if not text:
        raise ValueError("SNOTEL timestamp cannot be empty")
    normalized = text
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    if "T" not in normalized and " " in normalized:
        normalized = normalized.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        parsed_date = date.fromisoformat(text)
        dt = datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=SNOTEL_FIXED_PST)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SNOTEL_FIXED_PST)
    return dt.astimezone(timezone.utc)


def snotel_timestamp_to_utc_iso(raw: str | None) -> str | None:
    """Convert an NRCS fixed-PST timestamp string to ISO-8601 UTC (`YYYY-MM-DDTHH:MM:SSZ`)."""
    if raw is None or not raw.strip():
        return None
    utc_dt = parse_snotel_timestamp(raw).replace(microsecond=0)
    return utc_dt.isoformat().replace("+00:00", "Z")


def _round_clean(value: float | None, ndigits: int = 2) -> float | None:
    if value is None:
        return None
    numeric = float(value)
    if math.isnan(numeric) or math.isinf(numeric):
        return None
    rounded = round(numeric, ndigits)
    return 0.0 if rounded == 0.0 else rounded


def _is_valid_value(column: str, value: float | None) -> bool:
    if value is None:
        return False
    numeric = float(value)
    if math.isnan(numeric) or math.isinf(numeric):
        return False
    if numeric in HARD_OUTLIER_SENTINELS:
        return False
    bounds = HARD_OUTLIER_BOUNDS.get(column)
    if bounds is not None and (numeric < bounds[0] or numeric > bounds[1]):
        return False
    return True


def _latest_valid(series: list[tuple[datetime, float]]) -> tuple[datetime, float] | None:
    if not series:
        return None
    return series[-1]


def _compute_delta(
    series: list[tuple[datetime, float]],
    *,
    hours: int,
    tolerance: timedelta,
    non_negative: bool = False,
) -> float | None:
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
    delta = latest_val - best_val
    if non_negative and delta < 0:
        return None
    return _round_clean(delta, 2)


def _doy_leap(month: int, day: int) -> int:
    return date(2000, month, day).timetuple().tm_yday


def _circular_day_distance(doy_a: int, doy_b: int) -> int:
    diff = abs(doy_a - doy_b)
    return min(diff, 366 - diff)


def _cohort_year(obs_date: date, target_date: date, window_days: int) -> int | None:
    """Return the historical cohort year if `obs_date` falls within ±window_days of `target_date`."""
    target_doy = _doy_leap(target_date.month, target_date.day)
    obs_doy = _doy_leap(obs_date.month, obs_date.day)
    if _circular_day_distance(obs_doy, target_doy) > window_days:
        return None
    cohort = obs_date.year
    # Align wrap-around samples (e.g., Dec 30 compared to Jan 2) to the target's year cohort.
    if target_doy <= window_days and obs_doy >= 366 - window_days:
        cohort += 1
    elif target_doy >= 366 - window_days and obs_doy <= window_days:
        cohort -= 1
    return cohort


def _build_metric_stats(current: float | None, per_year_values: list[float]) -> HistoricalMetricStats | None:
    if not per_year_values:
        return None
    med = float(median(per_year_values))
    pct_of_median: float | None = None
    if current is not None and med > 0:
        pct_of_median = _round_clean((current / med) * 100.0, 1)

    percentile: float | None = None
    if current is not None:
        below = sum(1 for val in per_year_values if val < current)
        equal = sum(1 for val in per_year_values if val == current)
        percentile = _round_clean(((below + 0.5 * equal) / len(per_year_values)) * 100.0, 1)

    return HistoricalMetricStats(
        current=_round_clean(current, 2),
        median=_round_clean(med, 2),
        min=_round_clean(min(per_year_values), 2),
        max=_round_clean(max(per_year_values), 2),
        percent_of_median=pct_of_median,
        percentile=percentile,
        sample_years=len(per_year_values),
    )


def _summarize_rows(
    *,
    station_triplet: str,
    duration: Duration,
    rows: list[tuple[str, float | None, float | None, float | None, float | None, float | None]],
    historical_comparison: HistoricalComparison | None = None,
) -> SnotelSummary:
    """Summarize `(end_date, snwd, wteq, tobs, prec, prcp)` rows ordered chronologically."""
    if not rows:
        return SnotelSummary(
            station_triplet=station_triplet,
            duration=duration.value,
            historical_comparison=historical_comparison,
        )

    snwd_series: list[tuple[datetime, float]] = []
    wteq_series: list[tuple[datetime, float]] = []
    tobs_series: list[tuple[datetime, float]] = []
    prec_series: list[tuple[datetime, float]] = []
    prcp_series: list[tuple[datetime, float]] = []
    latest_dt_utc: datetime | None = None

    for end_date, snwd, wteq, tobs, prec, prcp in rows:
        try:
            dt_utc = parse_snotel_timestamp(end_date)
        except ValueError:
            continue
        has_valid = False
        if _is_valid_value("snwd", snwd):
            snwd_series.append((dt_utc, float(snwd)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("wteq", wteq):
            wteq_series.append((dt_utc, float(wteq)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("tobs", tobs):
            tobs_series.append((dt_utc, float(tobs)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("prec", prec):
            prec_series.append((dt_utc, float(prec)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("prcp", prcp):
            prcp_series.append((dt_utc, float(prcp)))  # type: ignore[arg-type]
            has_valid = True
        if has_valid and (latest_dt_utc is None or dt_utc > latest_dt_utc):
            latest_dt_utc = dt_utc

    snwd_series.sort(key=lambda item: item[0])
    wteq_series.sort(key=lambda item: item[0])
    tobs_series.sort(key=lambda item: item[0])
    prec_series.sort(key=lambda item: item[0])
    prcp_series.sort(key=lambda item: item[0])

    tolerance = timedelta(hours=12) if duration is Duration.DAILY else timedelta(hours=3)
    latest_snwd = _latest_valid(snwd_series)
    latest_wteq = _latest_valid(wteq_series)
    latest_tobs = _latest_valid(tobs_series)
    latest_prec = _latest_valid(prec_series)

    water_year_precip: float | None = None
    if latest_prec is not None:
        water_year_precip = _round_clean(latest_prec[1], 2)
    elif prcp_series and latest_dt_utc is not None:
        latest_pst_date = latest_dt_utc.astimezone(SNOTEL_FIXED_PST).date()
        wy_start_year = latest_pst_date.year if latest_pst_date.month >= 10 else latest_pst_date.year - 1
        wy_start = date(wy_start_year, 10, 1)
        wy_sum = sum(
            val
            for dt_utc, val in prcp_series
            if wy_start <= dt_utc.astimezone(SNOTEL_FIXED_PST).date() <= latest_pst_date
        )
        water_year_precip = _round_clean(wy_sum, 2)

    deltas = SnotelDeltas(
        snwd_24h_in=_compute_delta(snwd_series, hours=24, tolerance=tolerance),
        snwd_48h_in=_compute_delta(snwd_series, hours=48, tolerance=tolerance),
        snwd_72h_in=_compute_delta(snwd_series, hours=72, tolerance=tolerance),
        wteq_24h_in=_compute_delta(wteq_series, hours=24, tolerance=tolerance),
        wteq_48h_in=_compute_delta(wteq_series, hours=48, tolerance=tolerance),
        wteq_72h_in=_compute_delta(wteq_series, hours=72, tolerance=tolerance),
        prec_24h_in=_compute_delta(prec_series, hours=24, tolerance=tolerance, non_negative=True),
        prec_48h_in=_compute_delta(prec_series, hours=48, tolerance=tolerance, non_negative=True),
        prec_72h_in=_compute_delta(prec_series, hours=72, tolerance=tolerance, non_negative=True),
    )

    observed_at_utc = (
        latest_dt_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        if latest_dt_utc is not None
        else None
    )

    return SnotelSummary(
        station_triplet=station_triplet,
        duration=duration.value,
        observed_at_utc=observed_at_utc,
        snwd_in=_round_clean(latest_snwd[1], 2) if latest_snwd is not None else None,
        wteq_in=_round_clean(latest_wteq[1], 2) if latest_wteq is not None else None,
        tobs_f=_round_clean(latest_tobs[1], 1) if latest_tobs is not None else None,
        prec_in=_round_clean(latest_prec[1], 2) if latest_prec is not None else None,
        water_year_precip_in=water_year_precip,
        deltas=deltas,
        historical_comparison=historical_comparison,
    )


def summarize_observations(
    station_triplet: str,
    observations: Iterable[SnotelObservation],
    *,
    duration: Duration | str = Duration.DAILY,
) -> SnotelSummary:
    """Compute a stateless `SnotelSummary` from in-memory `SnotelObservation` records."""
    duration_enum = _normalize_duration(duration)
    grouped: dict[str, dict[str, float | None]] = {}
    for obs in observations:
        obs_dur = obs.duration.value if isinstance(obs.duration, Duration) else str(obs.duration).upper()
        if obs.station_triplet != station_triplet or obs_dur != duration_enum.value:
            continue
        bucket = grouped.setdefault(
            obs.end_date,
            {"snwd": None, "wteq": None, "tobs": None, "prec": None, "prcp": None},
        )
        code = obs.element_code.upper()
        if code == "SNWD":
            bucket["snwd"] = obs.value
        elif code == "WTEQ":
            bucket["wteq"] = obs.value
        elif code == "TOBS":
            bucket["tobs"] = obs.value
        elif code == "PREC":
            bucket["prec"] = obs.value
        elif code == "PRCP":
            bucket["prcp"] = obs.value

    ordered_rows = [
        (end_date, vals["snwd"], vals["wteq"], vals["tobs"], vals["prec"], vals["prcp"])
        for end_date, vals in sorted(grouped.items(), key=lambda item: item[0])
    ]
    return _summarize_rows(
        station_triplet=station_triplet,
        duration=duration_enum,
        rows=ordered_rows,
        historical_comparison=None,
    )


def _summarize_sqlite_sync(
    db_path: str,
    station_triplet: str,
    duration: Duration,
    window_days: int,
) -> SnotelSummary:
    with sqlite3.connect(db_path) as conn:
        latest_row = conn.execute(
            """
            SELECT MAX(end_date)
            FROM snotel_observations
            WHERE station_triplet = ? AND duration = ?
              AND (snwd IS NOT NULL OR wteq IS NOT NULL OR tobs IS NOT NULL OR prec IS NOT NULL OR prcp IS NOT NULL)
            """,
            (station_triplet, duration.value),
        ).fetchone()
        if not latest_row or not isinstance(latest_row[0], str):
            return SnotelSummary(station_triplet=station_triplet, duration=duration.value)

        latest_end_date = latest_row[0]
        latest_dt_utc = parse_snotel_timestamp(latest_end_date)
        latest_pst_date = latest_dt_utc.astimezone(SNOTEL_FIXED_PST).date()
        recent_cutoff = (latest_pst_date - timedelta(days=5)).isoformat()

        recent_rows = conn.execute(
            """
            SELECT end_date, snwd, wteq, tobs, prec, prcp
            FROM snotel_observations
            WHERE station_triplet = ? AND duration = ? AND end_date >= ?
            ORDER BY end_date ASC
            """,
            (station_triplet, duration.value, recent_cutoff),
        ).fetchall()

        summary = _summarize_rows(
            station_triplet=station_triplet,
            duration=duration,
            rows=recent_rows,
            historical_comparison=None,
        )

        # If PREC wasn't available, fall back to summing water-year PRCP from SQLite.
        water_year_precip = summary.water_year_precip_in
        if summary.prec_in is None:
            wy_start_year = latest_pst_date.year if latest_pst_date.month >= 10 else latest_pst_date.year - 1
            wy_start = f"{wy_start_year:04d}-10-01"
            prcp_rows = conn.execute(
                """
                SELECT prcp
                FROM snotel_observations
                WHERE station_triplet = ? AND duration = ? AND end_date >= ? AND end_date <= ? AND prcp IS NOT NULL
                """,
                (station_triplet, duration.value, wy_start, latest_end_date),
            ).fetchall()
            valid_prcp = [float(r[0]) for r in prcp_rows if _is_valid_value("prcp", r[0])]
            if valid_prcp:
                water_year_precip = _round_clean(sum(valid_prcp), 2)

        # Compute historical day-of-year (±window_days) comparison across prior years.
        target_doy = _doy_leap(latest_pst_date.month, latest_pst_date.day)
        matching_mm_dd = sorted(
            {
                (date(2000, 1, 1) + timedelta(days=offset)).strftime("%m-%d")
                for offset in range(366)
                if _circular_day_distance(offset + 1, target_doy) <= window_days
            }
        )
        placeholders = ",".join("?" for _ in matching_mm_dd)
        hist_rows = conn.execute(
            f"""
            SELECT end_date, snwd, wteq, prec
            FROM snotel_observations
            WHERE station_triplet = ?
              AND duration = ?
              AND SUBSTR(end_date, 6, 5) IN ({placeholders})
            """,
            (station_triplet, duration.value, *matching_mm_dd),
        ).fetchall()

    snwd_by_year: dict[int, list[float]] = defaultdict(list)
    wteq_by_year: dict[int, list[float]] = defaultdict(list)
    prec_by_year: dict[int, list[float]] = defaultdict(list)

    for end_date, snwd, wteq, prec in hist_rows:
        try:
            obs_date = date.fromisoformat(str(end_date)[:10])
        except ValueError:
            continue
        cohort = _cohort_year(obs_date, latest_pst_date, window_days)
        if cohort is None or cohort == latest_pst_date.year:
            continue
        if _is_valid_value("snwd", snwd):
            snwd_by_year[cohort].append(float(snwd))
        if _is_valid_value("wteq", wteq):
            wteq_by_year[cohort].append(float(wteq))
        if _is_valid_value("prec", prec):
            prec_by_year[cohort].append(float(prec))

    snwd_stats = _build_metric_stats(
        summary.snwd_in,
        [float(median(vals)) for vals in snwd_by_year.values() if vals],
    )
    wteq_stats = _build_metric_stats(
        summary.wteq_in,
        [float(median(vals)) for vals in wteq_by_year.values() if vals],
    )
    prec_stats = _build_metric_stats(
        summary.prec_in,
        [float(median(vals)) for vals in prec_by_year.values() if vals],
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

    return summary.model_copy(
        update={
            "water_year_precip_in": water_year_precip,
            "historical_comparison": historical,
        }
    )


async def summarize_snotel_sqlite(
    db_path_or_store: str | Path | SnotelSQLiteStore,
    station_triplet: str,
    *,
    duration: Duration | str = Duration.DAILY,
    window_days: int = 3,
) -> SnotelSummary:
    """Build a `SnotelSummary` with historical day-of-year comparison from a local SQLite DB."""
    duration_enum = _normalize_duration(duration)
    db_path = db_path_or_store.db_path if isinstance(db_path_or_store, SnotelSQLiteStore) else str(db_path_or_store)
    return await asyncio.to_thread(
        _summarize_sqlite_sync,
        db_path,
        station_triplet,
        duration_enum,
        window_days,
    )


async def summarize_snotel_live(
    awdb_client: AWDBClient,
    station_triplet: str,
    *,
    duration: Duration | str = Duration.DAILY,
    lookback_days: int = 5,
    elements: Sequence[str] = DEFAULT_SUMMARY_ELEMENTS,
    now_utc: datetime | None = None,
) -> SnotelSummary:
    """Build a stateless `SnotelSummary` (no historical comparison) from a live recent-window fetch."""
    duration_enum = _normalize_duration(duration)
    reference_utc = now_utc or datetime.now(timezone.utc)
    if reference_utc.tzinfo is None:
        reference_utc = reference_utc.replace(tzinfo=timezone.utc)
    end_pst_date = reference_utc.astimezone(SNOTEL_FIXED_PST).date()
    begin_pst_date = end_pst_date - timedelta(days=max(1, lookback_days))

    observations = await awdb_client.get_data_for_elements(
        station_triplet,
        elements=list(elements),
        begin_date=begin_pst_date.isoformat(),
        end_date=end_pst_date.isoformat(),
        duration=duration_enum,
    )
    return summarize_observations(station_triplet, observations, duration=duration_enum)
