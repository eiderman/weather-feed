"""Source adapter for Open-Meteo elevation-adjusted forecasts and air quality."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ...formatting import SourceStatus, StatusLevel, parse_utc, to_utc_iso
from ...http import per_attempt_timeout
from ...schema import AirQualitySection, DailyForecastItem, HourlyForecastItem
from ..base import OpenMeteoConditionsInput, SourceContext, SourceContribution, SourceResult
from .client import OpenMeteoClient
from .models import OpenMeteoForecast


def _floor_hour_utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def _slice_hourly(
    forecast: OpenMeteoForecast,
    *,
    start_utc: datetime,
    max_hours: int,
) -> list[HourlyForecastItem]:
    items: list[HourlyForecastItem] = []
    for pt in forecast.hourly:
        pt_dt = parse_utc(pt.time_utc)
        if pt_dt is None or pt_dt < start_utc:
            continue
        items.append(pt)
        if len(items) >= max_hours:
            break
    return items


def _slice_daily(
    forecast: OpenMeteoForecast,
    *,
    today_local: date,
    max_days: int,
) -> list[DailyForecastItem]:
    today_iso = today_local.isoformat()
    return [pt for pt in forecast.daily if pt.date >= today_iso][:max_days]


def _slice_air_quality(
    aq: AirQualitySection,
    *,
    start_utc: datetime,
    max_hours: int,
) -> AirQualitySection:
    filtered = []
    for pt in aq.hourly:
        pt_dt = parse_utc(pt.time_utc)
        if pt_dt is None or pt_dt < start_utc:
            continue
        filtered.append(pt)
        if len(filtered) >= max_hours:
            break
    return aq.model_copy(update={"hourly": filtered})


def _enrich_conditions(
    forecast: OpenMeteoForecast,
    *,
    today_local: date,
    site_tz: ZoneInfo,
    now_utc: datetime,
) -> OpenMeteoConditionsInput:
    yesterday_local = today_local - timedelta(days=1)
    yesterday_iso = yesterday_local.isoformat()
    om_yesterday = next((pt for pt in forecast.daily if pt.date == yesterday_iso), None)

    today_hourly_mm = [
        pt.precipitation
        for pt in forecast.hourly
        if pt.precipitation is not None
        and (pt_dt := parse_utc(pt.time_utc)) is not None
        and pt_dt <= now_utc
        and pt_dt.astimezone(site_tz).date() == today_local
    ]
    base = forecast.current or OpenMeteoConditionsInput()
    return replace(
        base,
        yesterday_temp_min_c=om_yesterday.temperature_min if om_yesterday is not None else None,
        yesterday_temp_max_c=om_yesterday.temperature_max if om_yesterday is not None else None,
        yesterday_precip_mm=om_yesterday.precipitation_sum if om_yesterday is not None else None,
        yesterday_date_utc=to_utc_iso(yesterday_local) if om_yesterday is not None else None,
        today_precip_mm=sum(today_hourly_mm) if today_hourly_mm else None,
    )


class OpenMeteoSourceAdapter:
    """Adapter fetching Open-Meteo elevation-adjusted forecasts and optional air quality."""

    name = "open_meteo"

    def is_enabled(self, ctx: SourceContext) -> bool:
        return ctx.config.sources.open_meteo.enabled

    async def fetch(self, ctx: SourceContext) -> SourceResult:
        site = ctx.config.site
        om_cfg = ctx.config.sources.open_meteo
        timeout = ctx.config.sources.timeout_seconds

        fetch_days = (
            min(om_cfg.forecast_days + 1, 16)
            if 1 <= om_cfg.forecast_days <= 16
            else om_cfg.forecast_days
        )

        async def _run(
            client: OpenMeteoClient,
        ) -> tuple[OpenMeteoForecast | BaseException, AirQualitySection | BaseException | None]:
            forecast_task = asyncio.wait_for(
                client.get_forecast(
                    site.latitude,
                    site.longitude,
                    elevation=site.elevation,
                    timezone=site.timezone,
                    forecast_days=fetch_days,
                    past_days=om_cfg.past_days,
                ),
                timeout=timeout,
            )
            if not om_cfg.air_quality:
                try:
                    return await forecast_task, None
                except BaseException as exc:
                    return exc, None

            aq_task = asyncio.wait_for(
                client.get_air_quality(
                    site.latitude,
                    site.longitude,
                    timezone=site.timezone,
                    forecast_days=3,
                ),
                timeout=timeout,
            )
            res_f, res_aq = await asyncio.gather(forecast_task, aq_task, return_exceptions=True)
            return res_f, res_aq

        if ctx.clients.open_meteo is not None:
            forecast_raw, aq_raw = await _run(ctx.clients.open_meteo)
        else:
            async with OpenMeteoClient(timeout=per_attempt_timeout(timeout)) as owned:
                forecast_raw, aq_raw = await _run(owned)

        now_hour_utc = _floor_hour_utc(ctx.now_utc)
        site_tz = ZoneInfo(site.timezone)
        today_local = ctx.now_utc.astimezone(site_tz).date()
        prev = ctx.previous_snapshot

        sub: dict[str, SourceStatus] = {}
        errors: list[str] = []
        om_forecast: OpenMeteoForecast | None = None
        om_aq: AirQualitySection | None = None

        if isinstance(forecast_raw, BaseException):
            msg = str(forecast_raw) or type(forecast_raw).__name__
            errors.append(f"forecast: {msg}")
            sub["forecast"] = SourceStatus(status="offline", fetched_at_utc=ctx.generated_at_utc, error=msg)
        else:
            om_forecast = forecast_raw
            om_ts = om_forecast.current.observed_at_utc if om_forecast.current is not None else None
            sub["forecast"] = SourceStatus(
                status="ok",
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=om_ts,
            )

        if not om_cfg.air_quality:
            sub["air_quality"] = SourceStatus(status="disabled", fetched_at_utc=ctx.generated_at_utc)
        elif isinstance(aq_raw, BaseException):
            msg = str(aq_raw) or type(aq_raw).__name__
            errors.append(f"air_quality: {msg}")
            sub["air_quality"] = SourceStatus(status="offline", fetched_at_utc=ctx.generated_at_utc, error=msg)
        elif aq_raw is not None:
            om_aq = aq_raw
            sub["air_quality"] = SourceStatus(
                status="ok",
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=om_aq.observed_at_utc,
            )

        hourly: list[HourlyForecastItem]
        daily: list[DailyForecastItem]
        if om_forecast is not None:
            hourly = _slice_hourly(om_forecast, start_utc=now_hour_utc, max_hours=om_cfg.hourly_hours)
            daily = _slice_daily(om_forecast, today_local=today_local, max_days=om_cfg.forecast_days)
        elif prev is not None and (prev.forecast.open_meteo_hourly or prev.forecast.open_meteo_daily):
            hourly = list(prev.forecast.open_meteo_hourly)
            daily = list(prev.forecast.open_meteo_daily)
            prev_om = prev.source_status.get(self.name)
            sub["forecast"] = SourceStatus(
                status="stale",
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=prev_om.data_timestamp_utc if prev_om else None,
                error=sub["forecast"].error,
            )
        else:
            hourly = []
            daily = []

        aq_section: AirQualitySection | None
        if om_aq is not None:
            aq_section = _slice_air_quality(om_aq, start_utc=now_hour_utc, max_hours=om_cfg.air_quality_hours)
        elif prev is not None and prev.air_quality is not None and om_cfg.air_quality:
            aq_section = prev.air_quality
            sub["air_quality"] = SourceStatus(
                status="stale",
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=prev.air_quality.observed_at_utc,
                error=sub["air_quality"].error,
            )
        else:
            aq_section = None

        statuses = {item.status for item in sub.values()}
        if om_forecast is None and om_aq is None:
            level: StatusLevel = "stale" if "stale" in statuses else "offline"
        elif errors or "degraded" in statuses or "offline" in statuses or "stale" in statuses:
            level = "degraded"
        else:
            level = "ok"

        ts_candidates = [ts for item in sub.values() if (ts := item.data_timestamp_utc) is not None]

        return SourceResult(
            name=self.name,
            status=SourceStatus(
                status=level,
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=max(ts_candidates) if ts_candidates else None,
                error="; ".join(errors) if errors else None,
                sub_sources=dict(sorted(sub.items())),
            ),
            contribution=SourceContribution(
                open_meteo_hourly=hourly,
                open_meteo_daily=daily,
                air_quality=aq_section,
                resolved_elevation_m=om_forecast.elevation_m if om_forecast is not None else None,
                open_meteo_conditions=(
                    _enrich_conditions(
                        om_forecast,
                        today_local=today_local,
                        site_tz=site_tz,
                        now_utc=ctx.now_utc,
                    )
                    if om_forecast is not None
                    else None
                ),
            ),
        )

    def carryover(self, ctx: SourceContext, error: str) -> SourceResult | None:
        prev = ctx.previous_snapshot
        if prev is None:
            return None
        has_forecast = bool(prev.forecast.open_meteo_hourly or prev.forecast.open_meteo_daily)
        has_aq = prev.air_quality is not None and ctx.config.sources.open_meteo.air_quality
        if not has_forecast and not has_aq:
            return None
        prev_status = prev.source_status.get(self.name)
        return SourceResult(
            name=self.name,
            status=SourceStatus(
                status="stale",
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=prev_status.data_timestamp_utc if prev_status else None,
                error=error,
            ),
            contribution=SourceContribution(
                open_meteo_hourly=list(prev.forecast.open_meteo_hourly),
                open_meteo_daily=list(prev.forecast.open_meteo_daily),
                air_quality=prev.air_quality if has_aq else None,
            ),
        )
