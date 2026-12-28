"""Source adapter for Open-Meteo elevation-adjusted forecasts and air quality."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from weatherstation_units import degrees_to_cardinal

from ...formatting import SourceStatus, StatusLevel, round_opt, to_utc_iso
from ...http import per_attempt_timeout
from ...schema import AirQualityPointItem, AirQualitySection, DailyForecastItem, HourlyForecastItem
from ..base import SourceContext, SourceContribution, SourceResult
from .client import OpenMeteoClient
from .models import AirQualityResponse, ForecastResponse


def _floor_hour_utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def convert_open_meteo_hourly(
    forecast: ForecastResponse,
    *,
    start_utc: datetime,
    max_hours: int,
) -> list[HourlyForecastItem]:
    items: list[HourlyForecastItem] = []
    for pt in forecast.hourly:
        if pt.time < start_utc:
            continue
        items.append(
            HourlyForecastItem(
                time_utc=to_utc_iso(pt.time) or "",
                temperature=round_opt(pt.temperature.c, 1) if pt.temperature is not None else None,
                apparent_temperature=(
                    round_opt(pt.apparent_temperature.c, 1) if pt.apparent_temperature is not None else None
                ),
                relative_humidity=round_opt(pt.relative_humidity, 1),
                dew_point=round_opt(pt.dew_point.c, 1) if pt.dew_point is not None else None,
                wind_speed=round_opt(pt.wind_speed.mps, 1) if pt.wind_speed is not None else None,
                wind_gusts=round_opt(pt.wind_gusts.mps, 1) if pt.wind_gusts is not None else None,
                wind_direction=round_opt(pt.wind_direction, 0),
                wind_direction_cardinal=degrees_to_cardinal(pt.wind_direction),
                precipitation=round_opt(pt.precipitation.mm, 1) if pt.precipitation is not None else None,
                precipitation_probability=round_opt(pt.precipitation_probability, 0),
                snowfall=round_opt(pt.snowfall.mm, 1) if pt.snowfall is not None else None,
                snow_depth=round_opt(pt.snow_depth.m, 3) if pt.snow_depth is not None else None,
                freezing_level_height=(
                    round_opt(pt.freezing_level_height.m, 1) if pt.freezing_level_height is not None else None
                ),
                cloud_cover=round_opt(pt.cloud_cover, 0),
                cloud_cover_low=round_opt(pt.cloud_cover_low, 0),
                cloud_cover_mid=round_opt(pt.cloud_cover_mid, 0),
                cloud_cover_high=round_opt(pt.cloud_cover_high, 0),
                shortwave_radiation=round_opt(pt.shortwave_radiation, 1),
                direct_radiation=round_opt(pt.direct_radiation, 1),
                direct_normal_irradiance=round_opt(pt.direct_normal_irradiance, 1),
                uv_index=round_opt(pt.uv_index, 1),
                uv_index_clear_sky=round_opt(pt.uv_index_clear_sky, 1),
                wet_bulb_temperature=(
                    round_opt(pt.wet_bulb_temperature.c, 1) if pt.wet_bulb_temperature is not None else None
                ),
                weather_code=pt.weather_code,
                weather_description=pt.weather_description,
            )
        )
        if len(items) >= max_hours:
            break
    return items


def convert_open_meteo_daily(
    forecast: ForecastResponse,
    *,
    today_local: date,
) -> list[DailyForecastItem]:
    items: list[DailyForecastItem] = []
    for pt in forecast.daily:
        if pt.date < today_local:
            continue
        items.append(
            DailyForecastItem(
                date=pt.date.isoformat(),
                temperature_max=round_opt(pt.temperature_max.c, 1) if pt.temperature_max is not None else None,
                temperature_min=round_opt(pt.temperature_min.c, 1) if pt.temperature_min is not None else None,
                apparent_temperature_max=(
                    round_opt(pt.apparent_temperature_max.c, 1) if pt.apparent_temperature_max is not None else None
                ),
                apparent_temperature_min=(
                    round_opt(pt.apparent_temperature_min.c, 1) if pt.apparent_temperature_min is not None else None
                ),
                precipitation_sum=round_opt(pt.precipitation_sum.mm, 1) if pt.precipitation_sum is not None else None,
                snowfall_sum=round_opt(pt.snowfall_sum.mm, 1) if pt.snowfall_sum is not None else None,
                precipitation_probability_max=round_opt(pt.precipitation_probability_max, 0),
                wind_speed_max=round_opt(pt.wind_speed_max.mps, 1) if pt.wind_speed_max is not None else None,
                wind_gusts_max=round_opt(pt.wind_gusts_max.mps, 1) if pt.wind_gusts_max is not None else None,
                uv_index_max=round_opt(pt.uv_index_max, 1),
                uv_index_clear_sky_max=round_opt(pt.uv_index_clear_sky_max, 1),
                sunrise_utc=to_utc_iso(pt.sunrise),
                sunset_utc=to_utc_iso(pt.sunset),
                weather_code=pt.weather_code,
                weather_description=pt.weather_description,
            )
        )
    return items


def convert_air_quality(
    aq: AirQualityResponse,
    *,
    start_utc: datetime,
    max_hours: int,
) -> AirQualitySection:
    hourly_items: list[AirQualityPointItem] = []
    for pt in aq.hourly:
        if pt.time < start_utc:
            continue
        hourly_items.append(
            AirQualityPointItem(
                time_utc=to_utc_iso(pt.time) or "",
                us_aqi=round_opt(pt.us_aqi, 0),
                pm2_5=round_opt(pt.pm2_5, 1),
                pm10=round_opt(pt.pm10, 1),
                ozone=round_opt(pt.ozone, 1),
                dust=round_opt(pt.dust, 1),
            )
        )
        if len(hourly_items) >= max_hours:
            break

    cur = aq.current
    return AirQualitySection(
        observed_at_utc=to_utc_iso(cur.time) if cur is not None else None,
        us_aqi=round_opt(cur.us_aqi, 0) if cur is not None else None,
        pm2_5=round_opt(cur.pm2_5, 1) if cur is not None else None,
        pm10=round_opt(cur.pm10, 1) if cur is not None else None,
        ozone=round_opt(cur.ozone, 1) if cur is not None else None,
        dust=round_opt(cur.dust, 1) if cur is not None else None,
        hourly=hourly_items,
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

        async def _run(
            client: OpenMeteoClient,
        ) -> tuple[ForecastResponse | BaseException, AirQualityResponse | BaseException | None]:
            forecast_task = asyncio.wait_for(
                client.get_forecast(
                    site.latitude,
                    site.longitude,
                    elevation=site.elevation,
                    timezone=site.timezone,
                    forecast_days=om_cfg.forecast_days,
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
        today_local = ctx.now_utc.astimezone(ZoneInfo(site.timezone)).date()
        prev = ctx.previous_snapshot

        sub: dict[str, SourceStatus] = {}
        errors: list[str] = []
        om_forecast: ForecastResponse | None = None
        om_aq: AirQualityResponse | None = None

        if isinstance(forecast_raw, BaseException):
            msg = str(forecast_raw) or type(forecast_raw).__name__
            errors.append(f"forecast: {msg}")
            sub["forecast"] = SourceStatus(status="offline", fetched_at_utc=ctx.generated_at_utc, error=msg)
        else:
            om_forecast = forecast_raw
            om_ts = to_utc_iso(om_forecast.current.time) if om_forecast.current is not None else None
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
            aq_ts = to_utc_iso(om_aq.current.time) if om_aq.current is not None else None
            sub["air_quality"] = SourceStatus(
                status="ok",
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=aq_ts,
            )

        hourly: list[HourlyForecastItem]
        daily: list[DailyForecastItem]
        if om_forecast is not None:
            hourly = convert_open_meteo_hourly(
                om_forecast, start_utc=now_hour_utc, max_hours=om_cfg.hourly_hours
            )
            daily = convert_open_meteo_daily(om_forecast, today_local=today_local)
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
            aq_section = convert_air_quality(om_aq, start_utc=now_hour_utc, max_hours=om_cfg.air_quality_hours)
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
        resolved_elev = (
            round(om_forecast.elevation.m)
            if om_forecast is not None and om_forecast.elevation is not None
            else None
        )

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
                resolved_elevation_m=resolved_elev,
                raw_open_meteo=om_forecast,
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
