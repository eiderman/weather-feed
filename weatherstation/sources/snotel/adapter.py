"""Source adapter for USDA NRCS SNOTEL live hourly + daily/SQLite historical snowpack."""

from __future__ import annotations

import asyncio
import logging

from ...formatting import SourceStatus, round_opt, to_utc_iso
from ...schema import (
    HistoricalComparisonItem,
    HistoricalMetricItem,
    SnotelCurrentMetrics,
    SnotelDeltasItem,
    SnotelDurationName,
    SnowpackSection,
)
from ..base import SnotelConditionsInput, SourceContext, SourceContribution, SourceResult
from .client import AWDBClient, Duration
from .store import SnotelSQLiteStore
from .summary import (
    DEFAULT_SUMMARY_ELEMENTS,
    HistoricalComparison,
    HistoricalMetricStats,
    SnotelDeltas,
    SnotelSummary,
    summarize_snotel_live,
)
from .sync import update_history

logger = logging.getLogger(__name__)


def _convert_historical_metric(
    stats: HistoricalMetricStats | None,
    *,
    as_mm: bool,
    ndigits: int,
) -> HistoricalMetricItem | None:
    if stats is None:
        return None
    if as_mm:
        return HistoricalMetricItem(
            current=round_opt(stats.current.mm, ndigits) if stats.current is not None else None,
            median=round_opt(stats.median.mm, ndigits) if stats.median is not None else None,
            min=round_opt(stats.min.mm, ndigits) if stats.min is not None else None,
            max=round_opt(stats.max.mm, ndigits) if stats.max is not None else None,
            percent_of_median=round_opt(stats.percent_of_median, 1),
            percentile=round_opt(stats.percentile, 1),
            sample_years=stats.sample_years,
        )
    return HistoricalMetricItem(
        current=round_opt(stats.current.m, ndigits) if stats.current is not None else None,
        median=round_opt(stats.median.m, ndigits) if stats.median is not None else None,
        min=round_opt(stats.min.m, ndigits) if stats.min is not None else None,
        max=round_opt(stats.max.m, ndigits) if stats.max is not None else None,
        percent_of_median=round_opt(stats.percent_of_median, 1),
        percentile=round_opt(stats.percentile, 1),
        sample_years=stats.sample_years,
    )


def _convert_historical_comparison(
    comparison: HistoricalComparison | None,
) -> HistoricalComparisonItem | None:
    if comparison is None:
        return None
    return HistoricalComparisonItem(
        target_month_day=comparison.target_month_day,
        window_days=comparison.window_days,
        snow_depth=_convert_historical_metric(comparison.snwd, as_mm=False, ndigits=3),
        swe=_convert_historical_metric(comparison.wteq, as_mm=True, ndigits=1),
        precip=_convert_historical_metric(comparison.prec, as_mm=True, ndigits=1),
    )


def convert_snowpack(summary: SnotelSummary) -> SnowpackSection:
    duration_name: SnotelDurationName = "hourly" if summary.duration is Duration.HOURLY else "daily"
    return SnowpackSection(
        snotel_current=SnotelCurrentMetrics(
            station_triplet=summary.station_triplet,
            duration=duration_name,
            observed_at_utc=to_utc_iso(summary.observed_at),
            snow_depth=round_opt(summary.snwd.m, 3) if summary.snwd is not None else None,
            swe=round_opt(summary.wteq.mm, 1) if summary.wteq is not None else None,
            temperature_obs=round_opt(summary.tobs.c, 1) if summary.tobs is not None else None,
            temperature_max=round_opt(summary.tmax.c, 1) if summary.tmax is not None else None,
            temperature_min=round_opt(summary.tmin.c, 1) if summary.tmin is not None else None,
            precip_accum=round_opt(summary.prec.mm, 1) if summary.prec is not None else None,
            water_year_precip=(
                round_opt(summary.water_year_precip.mm, 1) if summary.water_year_precip is not None else None
            ),
            precip_today=round_opt(summary.precip_today.mm, 1) if summary.precip_today is not None else None,
            precip_yesterday=(
                round_opt(summary.precip_yesterday.mm, 1) if summary.precip_yesterday is not None else None
            ),
        ),
        deltas=SnotelDeltasItem(
            snow_depth_24h=round_opt(summary.deltas.snwd_24h.m, 3) if summary.deltas.snwd_24h is not None else None,
            snow_depth_48h=round_opt(summary.deltas.snwd_48h.m, 3) if summary.deltas.snwd_48h is not None else None,
            snow_depth_72h=round_opt(summary.deltas.snwd_72h.m, 3) if summary.deltas.snwd_72h is not None else None,
            swe_24h=round_opt(summary.deltas.wteq_24h.mm, 1) if summary.deltas.wteq_24h is not None else None,
            swe_48h=round_opt(summary.deltas.wteq_48h.mm, 1) if summary.deltas.wteq_48h is not None else None,
            swe_72h=round_opt(summary.deltas.wteq_72h.mm, 1) if summary.deltas.wteq_72h is not None else None,
            precip_24h=round_opt(summary.deltas.prec_24h.mm, 1) if summary.deltas.prec_24h is not None else None,
            precip_48h=round_opt(summary.deltas.prec_48h.mm, 1) if summary.deltas.prec_48h is not None else None,
            precip_72h=round_opt(summary.deltas.prec_72h.mm, 1) if summary.deltas.prec_72h is not None else None,
        ),
        historical_comparison=_convert_historical_comparison(summary.historical_comparison),
    )


def merge_snotel_summaries(
    *,
    hourly: SnotelSummary | None,
    daily: SnotelSummary | None,
) -> SnotelSummary | None:
    """Prefer cleaned live HOURLY for current readings/deltas; DAILY for TMAX/TMIN & history."""
    hourly_valid = hourly is not None and hourly.observed_at is not None
    daily_valid = daily is not None and daily.observed_at is not None

    if not hourly_valid and not daily_valid:
        return None
    if hourly_valid and not daily_valid:
        return hourly
    if daily_valid and not hourly_valid:
        return daily

    assert hourly is not None and daily is not None
    return SnotelSummary(
        station_triplet=hourly.station_triplet,
        duration=Duration.HOURLY,
        observed_at=hourly.observed_at,
        snwd=hourly.snwd if hourly.snwd is not None else daily.snwd,
        wteq=hourly.wteq if hourly.wteq is not None else daily.wteq,
        tobs=hourly.tobs if hourly.tobs is not None else daily.tobs,
        tmax=daily.tmax if daily.tmax is not None else hourly.tmax,
        tmin=daily.tmin if daily.tmin is not None else hourly.tmin,
        prec=hourly.prec if hourly.prec is not None else daily.prec,
        water_year_precip=(
            hourly.water_year_precip if hourly.water_year_precip is not None else daily.water_year_precip
        ),
        precip_today=hourly.precip_today if hourly.precip_today is not None else daily.precip_today,
        precip_yesterday=(
            daily.precip_yesterday if daily.precip_yesterday is not None else hourly.precip_yesterday
        ),
        deltas=SnotelDeltas(
            snwd_24h=hourly.deltas.snwd_24h if hourly.deltas.snwd_24h is not None else daily.deltas.snwd_24h,
            snwd_48h=hourly.deltas.snwd_48h if hourly.deltas.snwd_48h is not None else daily.deltas.snwd_48h,
            snwd_72h=hourly.deltas.snwd_72h if hourly.deltas.snwd_72h is not None else daily.deltas.snwd_72h,
            wteq_24h=hourly.deltas.wteq_24h if hourly.deltas.wteq_24h is not None else daily.deltas.wteq_24h,
            wteq_48h=hourly.deltas.wteq_48h if hourly.deltas.wteq_48h is not None else daily.deltas.wteq_48h,
            wteq_72h=hourly.deltas.wteq_72h if hourly.deltas.wteq_72h is not None else daily.deltas.wteq_72h,
            prec_24h=hourly.deltas.prec_24h if hourly.deltas.prec_24h is not None else daily.deltas.prec_24h,
            prec_48h=hourly.deltas.prec_48h if hourly.deltas.prec_48h is not None else daily.deltas.prec_48h,
            prec_72h=hourly.deltas.prec_72h if hourly.deltas.prec_72h is not None else daily.deltas.prec_72h,
        ),
        historical_comparison=daily.historical_comparison or hourly.historical_comparison,
    )


def _to_snotel_conditions(summary: SnotelSummary) -> SnotelConditionsInput:
    return SnotelConditionsInput(
        observed_at=summary.observed_at,
        observed_at_utc=to_utc_iso(summary.observed_at),
        temperature_c=summary.tobs.c if summary.tobs is not None else None,
        snow_depth_m=summary.snwd.m if summary.snwd is not None else None,
        precip_24h_mm=summary.deltas.prec_24h.mm if summary.deltas.prec_24h is not None else None,
        temp_min_c=summary.tmin.c if summary.tmin is not None else None,
        temp_max_c=summary.tmax.c if summary.tmax is not None else None,
        precip_today_mm=summary.precip_today.mm if summary.precip_today is not None else None,
        precip_yesterday_mm=summary.precip_yesterday.mm if summary.precip_yesterday is not None else None,
        water_year_precip_mm=summary.water_year_precip.mm if summary.water_year_precip is not None else None,
    )


class SnotelSourceAdapter:
    """Adapter fetching cleaned live hourly SNOTEL + daily/SQLite historical context."""

    name = "snotel"

    def is_enabled(self, ctx: SourceContext) -> bool:
        return ctx.config.sources.snotel.enabled

    async def fetch(self, ctx: SourceContext) -> SourceResult:
        snotel_cfg = ctx.config.sources.snotel
        station_triplet = snotel_cfg.triplet
        assert station_triplet is not None

        timeout = ctx.config.sources.timeout_seconds
        user_agent = (ctx.config.sources.effective_user_agent or "weatherstation-snotel").strip()
        db_duration_enum = Duration.HOURLY if snotel_cfg.duration == "hourly" else Duration.DAILY

        async def _fetch_live_hourly(client: AWDBClient) -> SnotelSummary:
            return await asyncio.wait_for(
                summarize_snotel_live(
                    client,
                    station_triplet,
                    duration=Duration.HOURLY,
                    lookback_days=3,
                    now_utc=ctx.now_utc,
                ),
                timeout=timeout,
            )

        async def _fetch_daily_or_db(client: AWDBClient) -> tuple[SnotelSummary | None, str | None]:
            if snotel_cfg.db_path is not None:
                update_warning: str | None = None
                if snotel_cfg.update_db:
                    try:
                        await asyncio.wait_for(
                            update_history(
                                db_path=snotel_cfg.db_path,
                                station_triplet=station_triplet,
                                user_agent=user_agent,
                                duration=db_duration_enum,
                                elements=list(DEFAULT_SUMMARY_ELEMENTS),
                                awdb_client=client,
                            ),
                            timeout=timeout,
                        )
                    except BaseException as exc:
                        update_warning = f"SNOTEL DB update failed (using cached SQLite): {exc}"
                        logger.warning("%s", update_warning)
                store = SnotelSQLiteStore(snotel_cfg.db_path)
                await store.initialize()
                summary = await store.get_summary(station_triplet, duration=db_duration_enum)
                return summary, update_warning

            summary = await asyncio.wait_for(
                summarize_snotel_live(
                    client,
                    station_triplet,
                    duration=Duration.DAILY,
                    lookback_days=5,
                    now_utc=ctx.now_utc,
                ),
                timeout=timeout,
            )
            return summary, None

        async def _run(client: AWDBClient) -> SourceResult:
            hourly_res, daily_res = await asyncio.gather(
                _fetch_live_hourly(client),
                _fetch_daily_or_db(client),
                return_exceptions=True,
            )

            sub_sources: dict[str, SourceStatus] = {}
            errors: list[str] = []

            hourly_summary: SnotelSummary | None = None
            if isinstance(hourly_res, BaseException):
                msg = str(hourly_res) or type(hourly_res).__name__
                errors.append(f"hourly: {msg}")
                sub_sources["hourly"] = SourceStatus(
                    status="offline",
                    fetched_at_utc=ctx.generated_at_utc,
                    error=msg,
                )
            elif hourly_res.observed_at is None:
                msg = "No valid hourly SNOTEL observations returned"
                errors.append(f"hourly: {msg}")
                sub_sources["hourly"] = SourceStatus(
                    status="offline",
                    fetched_at_utc=ctx.generated_at_utc,
                    error=msg,
                )
            else:
                hourly_summary = hourly_res
                sub_sources["hourly"] = SourceStatus(
                    status="ok",
                    fetched_at_utc=ctx.generated_at_utc,
                    data_timestamp_utc=to_utc_iso(hourly_res.observed_at),
                )

            daily_summary: SnotelSummary | None = None
            if isinstance(daily_res, BaseException):
                msg = str(daily_res) or type(daily_res).__name__
                errors.append(f"daily: {msg}")
                sub_sources["daily"] = SourceStatus(
                    status="offline",
                    fetched_at_utc=ctx.generated_at_utc,
                    error=msg,
                )
            else:
                d_sum, d_warn = daily_res
                if d_sum is not None and d_sum.observed_at is not None:
                    daily_summary = d_sum
                    if d_warn:
                        errors.append(f"daily: {d_warn}")
                    sub_sources["daily"] = SourceStatus(
                        status="degraded" if d_warn else "ok",
                        fetched_at_utc=ctx.generated_at_utc,
                        data_timestamp_utc=to_utc_iso(d_sum.observed_at),
                        error=d_warn,
                    )
                else:
                    msg = d_warn or "No valid daily SNOTEL observations returned"
                    errors.append(f"daily: {msg}")
                    sub_sources["daily"] = SourceStatus(
                        status="offline",
                        fetched_at_utc=ctx.generated_at_utc,
                        error=msg,
                    )

            merged = merge_snotel_summaries(hourly=hourly_summary, daily=daily_summary)
            sorted_sub = dict(sorted(sub_sources.items()))
            if merged is not None and merged.observed_at is not None:
                return SourceResult(
                    name=self.name,
                    status=SourceStatus(
                        status="degraded" if errors else "ok",
                        fetched_at_utc=ctx.generated_at_utc,
                        data_timestamp_utc=to_utc_iso(merged.observed_at),
                        error="; ".join(errors) if errors else None,
                        sub_sources=sorted_sub,
                    ),
                    contribution=SourceContribution(
                        snowpack=convert_snowpack(merged),
                        snotel_conditions=_to_snotel_conditions(merged),
                    ),
                )

            err_msg = "; ".join(errors) if errors else "No valid SNOTEL observations returned"
            stale = self.carryover(ctx, err_msg, sub_sources=sorted_sub)
            if stale is not None:
                return stale
            return SourceResult(
                name=self.name,
                status=SourceStatus(
                    status="offline",
                    fetched_at_utc=ctx.generated_at_utc,
                    error=err_msg,
                    sub_sources=sorted_sub,
                ),
            )

        if ctx.clients.awdb is not None:
            return await _run(ctx.clients.awdb)
        async with AWDBClient(user_agent, timeout=timeout) as owned:
            return await _run(owned)

    def carryover(
        self,
        ctx: SourceContext,
        error: str,
        *,
        sub_sources: dict[str, SourceStatus] | None = None,
    ) -> SourceResult | None:
        prev = ctx.previous_snapshot
        if prev is None or prev.snowpack is None:
            return None
        prev_status = prev.source_status.get(self.name)
        return SourceResult(
            name=self.name,
            status=SourceStatus(
                status="stale",
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=prev_status.data_timestamp_utc if prev_status else None,
                error=error,
                sub_sources=sub_sources or {},
            ),
            contribution=SourceContribution(snowpack=prev.snowpack),
        )
