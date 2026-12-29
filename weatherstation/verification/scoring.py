"""Forecast verification accuracy scoring (bias, MAE) and ASCII table formatting."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from ..formatting import parse_utc
from .store import VerificationLogStore

LEAD_BUCKET_ORDER: tuple[str, ...] = ("0-24h", "24-48h", "48-72h", "72h+")

DAILY_METRICS: frozenset[str] = frozenset(
    {
        "temperature_max",
        "temperature_min",
        "precipitation_daily",
        "snowfall_daily",
        "wind_speed_max",
    }
)

_OBS_SOURCE_PRIORITY: dict[str, int] = {
    "cwop": 0,
    "snotel": 1,
}


@dataclass(frozen=True, slots=True)
class VerificationScore:
    """Aggregate forecast accuracy statistics for a (metric, source, lead_bucket) slice."""

    metric: str
    source: str
    lead_bucket: str
    unit: str
    sample_count: int
    bias: float
    mae: float


def lead_bucket_for_hours(lead_hours: float) -> str:
    """Classify forecast lead time (hours) into standard verification buckets."""
    if lead_hours <= 24.0:
        return "0-24h"
    if lead_hours <= 48.0:
        return "24-48h"
    if lead_hours <= 72.0:
        return "48-72h"
    return "72h+"


def compute_scores(
    store: VerificationLogStore,
    *,
    days: int | None = 90,
    now: datetime | None = None,
    metric: str | None = None,
    source: str | None = None,
    obs_source: str | None = None,
    site_id: str | None = None,
    match_tolerance_minutes: int = 30,
) -> list[VerificationScore]:
    """Join archived forecasts against ground-truth observations and compute bias & MAE."""
    forecast_rows, obs_rows = store.fetch_rows(
        days=days,
        now=now,
        metric=metric,
        source=source,
        obs_source=obs_source,
        site_id=site_id,
        match_tolerance_minutes=match_tolerance_minutes,
    )
    if not forecast_rows or not obs_rows:
        return []

    dedup_obs: dict[tuple[str, str, str], float] = {}
    for obs_iso, o_src, o_metric, o_val, _o_unit in obs_rows:
        dedup_obs[(str(obs_iso), str(o_src), str(o_metric))] = float(o_val)  # type: ignore[arg-type]

    obs_exact: dict[tuple[str, str], list[tuple[str, float]]] = defaultdict(list)
    obs_by_metric: dict[str, list[tuple[datetime, str, float]]] = defaultdict(list)
    for (obs_iso, o_src, o_metric), o_val in dedup_obs.items():
        obs_exact[(o_metric, obs_iso)].append((o_src, o_val))
        obs_dt = parse_utc(obs_iso)
        if obs_dt is not None:
            obs_by_metric[o_metric].append((obs_dt, o_src, o_val))

    dedup_forecasts: dict[tuple[str, str, str, str], tuple[float, float, str]] = {}
    for issued_iso, valid_iso, lead_hours, f_source, f_metric, f_val, f_unit in forecast_rows:
        dedup_forecasts[(str(issued_iso), str(valid_iso), str(f_source), str(f_metric))] = (
            float(lead_hours),  # type: ignore[arg-type]
            float(f_val),  # type: ignore[arg-type]
            str(f_unit),
        )

    tolerance_seconds = max(0, match_tolerance_minutes) * 60

    def _find_observation(f_metric: str, valid_iso: str) -> float | None:
        exact_candidates = obs_exact.get((f_metric, valid_iso))
        if exact_candidates:
            exact_candidates_sorted = sorted(
                exact_candidates,
                key=lambda item: (_OBS_SOURCE_PRIORITY.get(item[0], 99), item[0]),
            )
            return exact_candidates_sorted[0][1]

        if f_metric in DAILY_METRICS or tolerance_seconds <= 0:
            return None

        valid_dt = parse_utc(valid_iso)
        if valid_dt is None:
            return None

        best_key: tuple[float, int, str] | None = None
        best_val: float | None = None
        for obs_dt, o_src, o_val in obs_by_metric.get(f_metric, ()):
            delta = abs((obs_dt - valid_dt).total_seconds())
            if delta <= tolerance_seconds:
                candidate_key = (delta, _OBS_SOURCE_PRIORITY.get(o_src, 99), o_src)
                if best_key is None or candidate_key < best_key:
                    best_key = candidate_key
                    best_val = o_val
        return best_val

    errors_by_key: dict[tuple[str, str, str], list[float]] = defaultdict(list)
    units_by_key: dict[tuple[str, str, str], str] = {}

    for (_issued, valid_iso, f_source, f_metric), (lead_hours, f_val, f_unit) in dedup_forecasts.items():
        obs_val = _find_observation(f_metric, valid_iso)
        if obs_val is None:
            continue
        bucket = lead_bucket_for_hours(lead_hours)
        key = (f_metric, f_source, bucket)
        errors_by_key[key].append(f_val - obs_val)
        units_by_key[key] = f_unit

    bucket_rank = {name: idx for idx, name in enumerate(LEAD_BUCKET_ORDER)}
    scores: list[VerificationScore] = []
    for (s_metric, s_source, s_bucket), errs in sorted(
        errors_by_key.items(),
        key=lambda item: (item[0][0], item[0][1], bucket_rank.get(item[0][2], 99)),
    ):
        n = len(errs)
        bias = sum(errs) / n
        mae = sum(abs(e) for e in errs) / n
        scores.append(
            VerificationScore(
                metric=s_metric,
                source=s_source,
                lead_bucket=s_bucket,
                unit=units_by_key[(s_metric, s_source, s_bucket)],
                sample_count=n,
                bias=round(bias, 3),
                mae=round(mae, 3),
            )
        )
    return scores


def format_score_report(
    scores: Sequence[VerificationScore],
    *,
    days: int | None = None,
) -> str:
    """Format verification scores as a concise, human-readable ASCII table."""
    window_label = f"last {days} days" if days is not None and days > 0 else "all time"
    if not scores:
        return f"No paired forecast/observation records found ({window_label})."

    headers = ("Metric", "Source", "Lead", "Unit", "N", "Bias", "MAE")
    rows = [
        (
            s.metric,
            s.source,
            s.lead_bucket,
            s.unit,
            str(s.sample_count),
            f"{s.bias:+.3f}",
            f"{s.mae:.3f}",
        )
        for s in scores
    ]
    widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(len(headers))]
    right_align = {4, 5, 6}

    def _fmt_row(cols: tuple[str, ...]) -> str:
        return "  ".join(
            cols[i].rjust(widths[i]) if i in right_align else cols[i].ljust(widths[i])
            for i in range(len(cols))
        )

    return "\n".join(
        [
            f"Forecast Verification Report ({window_label})",
            _fmt_row(headers),
            "  ".join("-" * w for w in widths),
            *(_fmt_row(row) for row in rows),
        ]
    )
