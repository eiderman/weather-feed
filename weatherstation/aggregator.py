"""Concurrent, partial-failure-resilient weather aggregator for Old Blewett Pass."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from astronomy import (
    AstronomySnapshot,
    DarknessWindow,
    SWPCClient,
    compute_darkness_window_for_date,
    compute_darkness_windows,
    compute_lunar_times,
    compute_sun_moon,
    fetch_astronomy_snapshot,
    get_meteor_showers,
)
from open_meteo import AirQualityResponse, ForecastResponse, OpenMeteoClient
from snotel import AWDBClient, Duration, SnotelSQLiteStore, SnotelSummary, summarize_snotel_live, update_history
from snotel.sync import (
    DEFAULT_SUMMARY_ELEMENTS,
    HistoricalComparison,
    HistoricalMetricStats,
    SnotelDeltas,
)
from weatherstation_nws import NWSClient
from weatherstation_units import CANONICAL_METRIC_UNITS, degrees_to_cardinal

from .alerts import evaluate_synthetic_alerts
from .config import SiteConfig
from .cwop import SurfaceObservation, fetch_cwop_observation
from .formatting import SourceStatus, StatusLevel, round_opt, to_utc_iso
from .nws_fusion import NWSFusionResult, fetch_nws_fusion
from .schema import (
    AirQualityPointItem,
    AirQualitySection,
    AlertsSection,
    AstronomySection,
    AuroraSection,
    CurrentConditions,
    DailyForecastItem,
    DarknessWindowItem,
    ForecastSection,
    GeomagneticAlertItem,
    HistoricalComparisonItem,
    HistoricalMetricItem,
    HourlyForecastItem,
    KpForecastItem,
    LocationInfo,
    LunarTimesItem,
    MeteorShowerItem,
    OvationSummaryItem,
    ResolvedMetric,
    ResolvedTempRange,
    ResolvedWind,
    SnapshotMeta,
    SnotelCurrentMetrics,
    SnotelDeltasItem,
    SnotelDurationName,
    SnowpackSection,
    SolarWindItem,
    SunMoonItem,
    WeatherSnapshot,
)

logger = logging.getLogger(__name__)


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _floor_hour_utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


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


def _convert_snowpack(summary: SnotelSummary) -> SnowpackSection:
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
                round_opt(summary.water_year_precip.mm, 1)
                if summary.water_year_precip is not None
                else None
            ),
            precip_today=(
                round_opt(summary.precip_today.mm, 1)
                if summary.precip_today is not None
                else None
            ),
            precip_yesterday=(
                round_opt(summary.precip_yesterday.mm, 1)
                if summary.precip_yesterday is not None
                else None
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


def _convert_open_meteo_hourly(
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


def _convert_open_meteo_daily(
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


def _convert_air_quality(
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


def _kp_point_in_darkness(
    pt_time: datetime,
    windows: tuple[DarknessWindow, ...],
) -> bool | None:
    if not windows:
        return None
    pt_end = pt_time + timedelta(hours=3)
    return any(pt_time < win.end and pt_end > win.start for win in windows)


def _convert_darkness_window(win: DarknessWindow | None) -> DarknessWindowItem | None:
    if win is None:
        return None
    return DarknessWindowItem(
        start_utc=to_utc_iso(win.start) or "",
        end_utc=to_utc_iso(win.end) or "",
        kind=win.kind,
    )


def _convert_astronomy(
    snapshot: AstronomySnapshot,
) -> tuple[AuroraSection | None, AstronomySection]:
    darkness_windows = snapshot.upcoming_darkness_windows
    if not darkness_windows and snapshot.sun_moon.darkness_window is not None:
        darkness_windows = (snapshot.sun_moon.darkness_window,)

    aurora_section: AuroraSection | None = None
    if snapshot.aurora is not None:
        au = snapshot.aurora
        aurora_section = AuroraSection(
            fetched_at_utc=to_utc_iso(au.fetched_at) or "",
            observed_kp=round_opt(au.observed_kp, 2),
            observed_kp_time_utc=to_utc_iso(au.observed_kp_time),
            current_g_scale=au.current_g_scale,
            current_g_text=au.current_g_text,
            forecast_g_scale_max=au.forecast_g_scale_max,
            forecast_kp_max=round_opt(au.forecast_kp_max, 2),
            kp_forecast=[
                KpForecastItem(
                    time_utc=to_utc_iso(pt.time) or "",
                    kp=round_opt(pt.kp, 2) or 0.0,
                    status=pt.status,
                    noaa_scale=pt.noaa_scale,
                    in_darkness=_kp_point_in_darkness(pt.time, darkness_windows),
                )
                for pt in au.kp_forecast
            ],
            active_alerts=[
                GeomagneticAlertItem(
                    product_id=alert.product_id,
                    issue_time_utc=to_utc_iso(alert.issue_time) or "",
                    headline=alert.headline,
                    message=alert.message,
                    valid_from_utc=to_utc_iso(alert.valid_from),
                    valid_to_utc=to_utc_iso(alert.valid_to),
                )
                for alert in au.active_alerts
            ],
            ovation=(
                OvationSummaryItem(
                    site_lon_360=au.ovation.site_lon_360,
                    site_lat=au.ovation.site_lat,
                    observation_time_utc=to_utc_iso(au.ovation.observation_time),
                    forecast_time_utc=to_utc_iso(au.ovation.forecast_time),
                    overhead_probability=au.ovation.overhead_probability,
                    north_horizon_max_probability=au.ovation.north_horizon_max_probability,
                )
                if au.ovation is not None
                else None
            ),
            solar_wind=(
                SolarWindItem(
                    observed_at_utc=to_utc_iso(au.solar_wind.observed_at),
                    bz_gsm_nt=round_opt(au.solar_wind.bz_gsm_nt, 2),
                    bt_nt=round_opt(au.solar_wind.bt_nt, 2),
                    speed_kms=round_opt(au.solar_wind.speed_kms, 1),
                    density_p_cm3=round_opt(au.solar_wind.density_p_cm3, 2),
                    source=au.solar_wind.source,
                )
                if au.solar_wind is not None
                else None
            ),
            feed_errors=dict(sorted(au.feed_errors.items())),
        )

    sm = snapshot.sun_moon
    sun_moon_item = SunMoonItem(
        local_date=sm.local_date.isoformat(),
        timezone_name=sm.timezone_name,
        sunrise_utc=to_utc_iso(sm.sunrise),
        sunset_utc=to_utc_iso(sm.sunset),
        civil_dawn_utc=to_utc_iso(sm.civil_dawn),
        civil_dusk_utc=to_utc_iso(sm.civil_dusk),
        nautical_dawn_utc=to_utc_iso(sm.nautical_dawn),
        nautical_dusk_utc=to_utc_iso(sm.nautical_dusk),
        astronomical_dawn_utc=to_utc_iso(sm.astronomical_dawn),
        astronomical_dusk_utc=to_utc_iso(sm.astronomical_dusk),
        darkness_window=(
            DarknessWindowItem(
                start_utc=to_utc_iso(sm.darkness_window.start) or "",
                end_utc=to_utc_iso(sm.darkness_window.end) or "",
                kind=sm.darkness_window.kind,
            )
            if sm.darkness_window is not None
            else None
        ),
        moonrise_utc=to_utc_iso(sm.moonrise),
        moonset_utc=to_utc_iso(sm.moonset),
        moon_phase_days=round_opt(sm.moon_phase_days, 2) or 0.0,
        moon_phase_name=sm.moon_phase_name,
        moon_illumination_pct=round_opt(sm.moon_illumination_pct, 1) or 0.0,
    )

    showers = [
        MeteorShowerItem(
            code=s.code,
            name=s.name,
            active_start=s.active_start.isoformat(),
            active_end=s.active_end.isoformat(),
            peak_date=s.peak_date.isoformat(),
            peak_utc=to_utc_iso(s.peak_utc),
            peak_duration_hours=round_opt(s.peak_duration_hours, 1) or 24.0,
            peak_overlaps_darkness=s.peak_overlaps_darkness,
            peak_darkness_window=_convert_darkness_window(s.peak_darkness_window),
            peak_occurs_in_darkness=s.peak_occurs_in_darkness,
            zhr=s.zhr,
            status=s.status,
            days_to_peak=s.days_to_peak,
            moon_illumination_pct=round_opt(s.moon_illumination_pct, 1) or 0.0,
            moon_interference=s.moon_interference,
            viewing_note=s.viewing_note,
            details_url=s.details_url,
        )
        for s in snapshot.meteor_showers
    ]

    upcoming_darkness_items = [
        item for win in darkness_windows if (item := _convert_darkness_window(win)) is not None
    ]
    upcoming_lunar_items = [
        LunarTimesItem(
            local_date=lt.local_date.isoformat(),
            moonrise_utc=to_utc_iso(lt.moonrise),
            moonset_utc=to_utc_iso(lt.moonset),
        )
        for lt in snapshot.upcoming_lunar_times
    ]

    return aurora_section, AstronomySection(
        sun_moon=sun_moon_item,
        upcoming_darkness_windows=upcoming_darkness_items,
        upcoming_lunar_times=upcoming_lunar_items,
        meteor_showers=showers,
    )


def _resolve_current_conditions(
    *,
    cwop: SurfaceObservation | None,
    snotel: SnotelSummary | None,
    open_meteo: ForecastResponse | None,
    today_local: date,
    yesterday_local: date,
    site_tz: ZoneInfo,
    now_utc: datetime,
    cwop_enabled: bool = True,
    snotel_enabled: bool = True,
    snotel_temp_max_age_minutes: float = 60.0,
) -> CurrentConditions:
    """Apply source priority rules to emit pre-interpreted current conditions."""
    om_cur = open_meteo.current if open_meteo is not None else None
    om_time = to_utc_iso(om_cur.time) if om_cur is not None else None
    cwop_active = cwop_enabled and cwop is not None and cwop.status == "active"
    cwop_state = cwop.status if cwop is not None else "unavailable"
    snotel_state = "unavailable" if snotel is None or snotel.observed_at is None else "missing reading"
    snotel_age_minutes = (
        max(0.0, (now_utc - snotel.observed_at).total_seconds() / 60.0)
        if snotel is not None and snotel.observed_at is not None
        else None
    )
    snotel_temp_fresh = (
        snotel_enabled
        and snotel is not None
        and snotel.tobs is not None
        and snotel_age_minutes is not None
        and snotel_age_minutes <= snotel_temp_max_age_minutes
    )
    if snotel is not None and snotel.tobs is not None and not snotel_temp_fresh and snotel_age_minutes is not None:
        snotel_temp_state = f"stale ({snotel_age_minutes:.0f} min old)"
    else:
        snotel_temp_state = snotel_state
    cwop_time = to_utc_iso(cwop.observed_at) if cwop is not None else None
    snotel_time = to_utc_iso(snotel.observed_at) if snotel is not None else None

    # 1. Current Temperature: CWOP -> SNOTEL (fresh <= 60 min) -> [Open-Meteo]
    if cwop_active and cwop is not None and cwop.temperature is not None:
        temperature = ResolvedMetric(
            value=round_opt(cwop.temperature.c, 1),
            source="cwop",
            is_fallback=False,
            observed_at_utc=cwop_time,
        )
    elif snotel_temp_fresh and snotel is not None and snotel.tobs is not None:
        temperature = ResolvedMetric(
            value=round_opt(snotel.tobs.c, 1),
            source="snotel",
            is_fallback=False,
            observed_at_utc=snotel_time,
        )
    elif om_cur is not None and om_cur.temperature is not None:
        is_fb = cwop_enabled or snotel_enabled
        if is_fb:
            missing = []
            if cwop_enabled:
                missing.append(f"cwop ({cwop_state})")
            if snotel_enabled:
                missing.append(f"snotel ({snotel_temp_state})")
            logger.error("Primary temperature source unavailable: %s", ", ".join(missing))
        temperature = ResolvedMetric(
            value=round_opt(om_cur.temperature.c, 1),
            source="open_meteo",
            is_fallback=is_fb,
            observed_at_utc=om_time,
        )
    else:
        temperature = ResolvedMetric()

    # 2. Apparent Temperature: Open-Meteo primary (includes shortwave solar radiation)
    if om_cur is not None and om_cur.apparent_temperature is not None:
        apparent_temperature = ResolvedMetric(
            value=round_opt(om_cur.apparent_temperature.c, 1),
            source="open_meteo",
            is_fallback=False,
            observed_at_utc=om_time,
        )
    else:
        apparent_temperature = ResolvedMetric()

    # 3. Snow Depth: SNOTEL -> [Open-Meteo]
    if snotel_enabled and snotel is not None and snotel.snwd is not None:
        snow_depth = ResolvedMetric(
            value=round_opt(snotel.snwd.m, 3),
            source="snotel",
            is_fallback=False,
            observed_at_utc=snotel_time,
        )
    elif om_cur is not None and om_cur.snow_depth is not None:
        is_fb = snotel_enabled
        if is_fb:
            logger.error("Primary snow_depth source unavailable: snotel (%s)", snotel_state)
        snow_depth = ResolvedMetric(
            value=round_opt(om_cur.snow_depth.m, 3),
            source="open_meteo",
            is_fallback=is_fb,
            observed_at_utc=om_time,
        )
    else:
        snow_depth = ResolvedMetric()

    # 4. Rain / Liquid Precip: CWOP (skipped in winter/snowpack) -> SNOTEL -> [Open-Meteo]
    has_snowpack = (
        (snotel_enabled and snotel is not None and snotel.snwd is not None and snotel.snwd.m > 0.0)
        or (om_cur is not None and om_cur.snow_depth is not None and om_cur.snow_depth.m > 0.0)
    )
    near_freezing = temperature.value is not None and temperature.value <= 2.0
    winter_rain_override = has_snowpack or near_freezing

    if not winter_rain_override and cwop_active and cwop is not None and cwop.precip_1h is not None:
        rain = ResolvedMetric(
            value=round_opt(cwop.precip_1h.mm, 1),
            source="cwop",
            is_fallback=False,
            observed_at_utc=cwop_time,
        )
    elif snotel_enabled and snotel is not None and snotel.deltas.prec_24h is not None:
        rain = ResolvedMetric(
            value=round_opt(snotel.deltas.prec_24h.mm, 1),
            source="snotel",
            is_fallback=False,
            observed_at_utc=snotel_time,
        )
    elif om_cur is not None and om_cur.precipitation is not None:
        is_fb = snotel_enabled or (cwop_enabled and not winter_rain_override)
        if is_fb:
            missing = []
            if cwop_enabled and not winter_rain_override:
                missing.append(f"cwop ({cwop_state})")
            if snotel_enabled:
                missing.append(f"snotel ({snotel_state})")
            logger.error("Primary precipitation source unavailable: %s", ", ".join(missing))
        rain = ResolvedMetric(
            value=round_opt(om_cur.precipitation.mm, 1),
            source="open_meteo",
            is_fallback=is_fb,
            observed_at_utc=om_time,
        )
    else:
        rain = ResolvedMetric()

    # 5. Wind: CWOP -> [Open-Meteo]
    if cwop_active and cwop is not None and cwop.wind_speed is not None:
        wind = ResolvedWind(
            speed=round_opt(cwop.wind_speed.mps, 1),
            gusts=round_opt(cwop.wind_gust.mps, 1) if cwop.wind_gust is not None else None,
            direction=round_opt(cwop.wind_direction, 0),
            direction_cardinal=cwop.wind_direction_cardinal,
            source="cwop",
            is_fallback=False,
            observed_at_utc=cwop_time,
        )
    elif om_cur is not None and om_cur.wind_speed is not None:
        is_fb = cwop_enabled
        if is_fb:
            logger.error("Primary wind source unavailable: cwop (%s)", cwop_state)
        wind = ResolvedWind(
            speed=round_opt(om_cur.wind_speed.mps, 1),
            gusts=round_opt(om_cur.wind_gusts.mps, 1) if om_cur.wind_gusts is not None else None,
            direction=round_opt(om_cur.wind_direction, 0),
            direction_cardinal=degrees_to_cardinal(om_cur.wind_direction),
            source="open_meteo",
            is_fallback=is_fb,
            observed_at_utc=om_time,
        )
    else:
        wind = ResolvedWind()

    # 6. Yesterday Min/Max Temp: SNOTEL -> [Open-Meteo]
    om_yesterday = (
        next((pt for pt in open_meteo.daily if pt.date == yesterday_local), None)
        if open_meteo is not None
        else None
    )
    if snotel_enabled and snotel is not None and (snotel.tmin is not None or snotel.tmax is not None):
        yesterday_temp = ResolvedTempRange(
            min=round_opt(snotel.tmin.c, 1) if snotel.tmin is not None else None,
            max=round_opt(snotel.tmax.c, 1) if snotel.tmax is not None else None,
            source="snotel",
            is_fallback=False,
            observed_at_utc=snotel_time,
        )
    elif om_yesterday is not None and (
        om_yesterday.temperature_min is not None or om_yesterday.temperature_max is not None
    ):
        is_fb = snotel_enabled
        if is_fb:
            logger.error("Primary yesterday_temperature source unavailable: snotel (%s)", snotel_state)
        yesterday_temp = ResolvedTempRange(
            min=round_opt(om_yesterday.temperature_min.c, 1) if om_yesterday.temperature_min is not None else None,
            max=round_opt(om_yesterday.temperature_max.c, 1) if om_yesterday.temperature_max is not None else None,
            source="open_meteo",
            is_fallback=is_fb,
            observed_at_utc=to_utc_iso(om_yesterday.date),
        )
    else:
        yesterday_temp = ResolvedTempRange()

    # 7. Today Accumulated Precip: SNOTEL (hourly since 00:00 PST) -> [Open-Meteo hourly sum today]
    if snotel_enabled and snotel is not None and snotel.precip_today is not None:
        precip_today = ResolvedMetric(
            value=round_opt(snotel.precip_today.mm, 1),
            source="snotel",
            is_fallback=False,
            observed_at_utc=snotel_time,
        )
    elif open_meteo is not None:
        today_hourly_mm = [
            pt.precipitation.mm
            for pt in open_meteo.hourly
            if pt.precipitation is not None
            and pt.time <= now_utc
            and pt.time.astimezone(site_tz).date() == today_local
        ]
        if today_hourly_mm:
            precip_today = ResolvedMetric(
                value=round_opt(sum(today_hourly_mm), 1),
                source="open_meteo",
                is_fallback=snotel_enabled,
                observed_at_utc=om_time,
            )
        else:
            precip_today = ResolvedMetric()
    else:
        precip_today = ResolvedMetric()

    # 8. Yesterday Total Precip: SNOTEL (daily) -> [Open-Meteo yesterday daily sum]
    if snotel_enabled and snotel is not None and snotel.precip_yesterday is not None:
        precip_yesterday = ResolvedMetric(
            value=round_opt(snotel.precip_yesterday.mm, 1),
            source="snotel",
            is_fallback=False,
            observed_at_utc=snotel_time,
        )
    elif om_yesterday is not None and om_yesterday.precipitation_sum is not None:
        precip_yesterday = ResolvedMetric(
            value=round_opt(om_yesterday.precipitation_sum.mm, 1),
            source="open_meteo",
            is_fallback=snotel_enabled,
            observed_at_utc=to_utc_iso(om_yesterday.date),
        )
    else:
        precip_yesterday = ResolvedMetric()

    # 9. Water-Year Accumulated Precip: SNOTEL
    if snotel_enabled and snotel is not None and snotel.water_year_precip is not None:
        water_year_precip = ResolvedMetric(
            value=round_opt(snotel.water_year_precip.mm, 1),
            source="snotel",
            is_fallback=False,
            observed_at_utc=snotel_time,
        )
    else:
        water_year_precip = ResolvedMetric()

    # Supplementary current telemetry (prefer active CWOP for humidity/dewpoint/pressure, else Open-Meteo)
    relative_humidity = (
        round_opt(cwop.relative_humidity, 1)
        if cwop_active and cwop is not None and cwop.relative_humidity is not None
        else (round_opt(om_cur.relative_humidity, 1) if om_cur is not None else None)
    )
    dew_point = (
        round_opt(cwop.dewpoint.c, 1)
        if cwop_active and cwop is not None and cwop.dewpoint is not None
        else (round_opt(om_cur.dew_point.c, 1) if om_cur is not None and om_cur.dew_point is not None else None)
    )
    pressure = (
        round_opt(cwop.pressure.hpa, 1)
        if cwop_active and cwop is not None and cwop.pressure is not None
        else None
    )

    conditions = CurrentConditions(
        temperature=temperature,
        apparent_temperature=apparent_temperature,
        snow_depth=snow_depth,
        rain=rain,
        precip_today=precip_today,
        precip_yesterday=precip_yesterday,
        water_year_precip=water_year_precip,
        wind=wind,
        yesterday_temperature=yesterday_temp,
        relative_humidity=relative_humidity,
        dew_point=dew_point,
        wet_bulb_temperature=(
            round_opt(om_cur.wet_bulb_temperature.c, 1)
            if om_cur is not None and om_cur.wet_bulb_temperature is not None
            else None
        ),
        pressure=pressure,
        freezing_level_height=(
            round_opt(om_cur.freezing_level_height.m, 1)
            if om_cur is not None and om_cur.freezing_level_height is not None
            else None
        ),
        cloud_cover=round_opt(om_cur.cloud_cover, 0) if om_cur is not None else None,
        cloud_cover_low=round_opt(om_cur.cloud_cover_low, 0) if om_cur is not None else None,
        cloud_cover_mid=round_opt(om_cur.cloud_cover_mid, 0) if om_cur is not None else None,
        cloud_cover_high=round_opt(om_cur.cloud_cover_high, 0) if om_cur is not None else None,
        shortwave_radiation=round_opt(om_cur.shortwave_radiation, 1) if om_cur is not None else None,
        direct_radiation=round_opt(om_cur.direct_radiation, 1) if om_cur is not None else None,
        direct_normal_irradiance=round_opt(om_cur.direct_normal_irradiance, 1) if om_cur is not None else None,
        uv_index=round_opt(om_cur.uv_index, 1) if om_cur is not None else None,
        uv_index_clear_sky=round_opt(om_cur.uv_index_clear_sky, 1) if om_cur is not None else None,
        weather_code=om_cur.weather_code if om_cur is not None else None,
        weather_description=om_cur.weather_description if om_cur is not None else None,
        cwop_status=cwop.status if cwop is not None else None,
        winter_rain_override_active=winter_rain_override,
    )
    return conditions


def _per_attempt_timeout(outer_timeout: float) -> float:
    """Choose a per-request HTTP timeout shorter than `outer_timeout` so retries can run."""
    if outer_timeout <= 5.0:
        return outer_timeout
    return min(15.0, max(5.0, outer_timeout / 2.5))


async def _fetch_open_meteo_bundle(
    config: SiteConfig,
    *,
    client: OpenMeteoClient | None,
    timeout: float,
) -> tuple[ForecastResponse | BaseException, AirQualityResponse | BaseException | None]:
    async def _run(
        active_client: OpenMeteoClient,
    ) -> tuple[ForecastResponse | BaseException, AirQualityResponse | BaseException | None]:
        forecast_task = asyncio.wait_for(
            active_client.get_forecast(
                config.latitude,
                config.longitude,
                elevation=config.elevation,
                timezone=config.timezone,
                forecast_days=7,
                past_days=1,
            ),
            timeout=timeout,
        )
        if not config.enable_air_quality:
            try:
                return await forecast_task, None
            except BaseException as exc:
                return exc, None

        aq_task = asyncio.wait_for(
            active_client.get_air_quality(
                config.latitude,
                config.longitude,
                timezone=config.timezone,
                forecast_days=3,
            ),
            timeout=timeout,
        )
        res_f, res_aq = await asyncio.gather(forecast_task, aq_task, return_exceptions=True)
        return res_f, res_aq

    if client is not None:
        return await _run(client)
    async with OpenMeteoClient(timeout=_per_attempt_timeout(timeout)) as owned:
        return await _run(owned)


def _merge_snotel_summaries(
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


async def _fetch_snotel_bundle(
    config: SiteConfig,
    *,
    awdb_client: AWDBClient | None,
    user_agent: str,
    snotel_db: str | Path | None,
    snotel_duration: SnotelDurationName,
    snotel_update_db: bool,
    now_utc: datetime,
    timeout: float,
) -> tuple[SnotelSummary | None, dict[str, SourceStatus], list[str]]:
    """Fetch cleaned live HOURLY SNOTEL alongside DAILY (DB or live) for TMIN/TMAX & historical stats."""
    if not config.snotel_triplet:
        return None, {}, []

    station_triplet = config.snotel_triplet
    db_duration_enum = Duration.HOURLY if snotel_duration == "hourly" else Duration.DAILY
    fetched_at_utc = to_utc_iso(now_utc)

    async def _fetch_live_hourly(active_client: AWDBClient) -> SnotelSummary:
        return await asyncio.wait_for(
            summarize_snotel_live(
                active_client,
                station_triplet,
                duration=Duration.HOURLY,
                lookback_days=3,
                now_utc=now_utc,
            ),
            timeout=timeout,
        )

    async def _fetch_daily_or_db(active_client: AWDBClient) -> tuple[SnotelSummary | None, str | None]:
        if snotel_db is not None:
            update_warning: str | None = None
            if snotel_update_db:
                try:
                    await asyncio.wait_for(
                        update_history(
                            db_path=snotel_db,
                            station_triplet=station_triplet,
                            user_agent=user_agent,
                            duration=db_duration_enum,
                            elements=list(DEFAULT_SUMMARY_ELEMENTS),
                            awdb_client=active_client,
                        ),
                        timeout=timeout,
                    )
                except BaseException as exc:
                    update_warning = f"SNOTEL DB update failed (using cached SQLite): {exc}"
                    logger.warning("%s", update_warning)
            store = SnotelSQLiteStore(snotel_db)
            await store.initialize()
            summary = await store.get_summary(station_triplet, duration=db_duration_enum)
            return summary, update_warning

        summary = await asyncio.wait_for(
            summarize_snotel_live(
                active_client,
                station_triplet,
                duration=Duration.DAILY,
                lookback_days=5,
                now_utc=now_utc,
            ),
            timeout=timeout,
        )
        return summary, None

    async def _run(active_client: AWDBClient) -> tuple[SnotelSummary | None, dict[str, SourceStatus], list[str]]:
        hourly_res, daily_res = await asyncio.gather(
            _fetch_live_hourly(active_client),
            _fetch_daily_or_db(active_client),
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
                fetched_at_utc=fetched_at_utc,
                error=msg,
            )
        elif hourly_res.observed_at is None:
            msg = "No valid hourly SNOTEL observations returned"
            errors.append(f"hourly: {msg}")
            sub_sources["hourly"] = SourceStatus(
                status="offline",
                fetched_at_utc=fetched_at_utc,
                error=msg,
            )
        else:
            hourly_summary = hourly_res
            sub_sources["hourly"] = SourceStatus(
                status="ok",
                fetched_at_utc=fetched_at_utc,
                data_timestamp_utc=to_utc_iso(hourly_res.observed_at),
            )

        daily_summary: SnotelSummary | None = None
        if isinstance(daily_res, BaseException):
            msg = str(daily_res) or type(daily_res).__name__
            errors.append(f"daily: {msg}")
            sub_sources["daily"] = SourceStatus(
                status="offline",
                fetched_at_utc=fetched_at_utc,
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
                    fetched_at_utc=fetched_at_utc,
                    data_timestamp_utc=to_utc_iso(d_sum.observed_at),
                    error=d_warn,
                )
            else:
                msg = d_warn or "No valid daily SNOTEL observations returned"
                errors.append(f"daily: {msg}")
                sub_sources["daily"] = SourceStatus(
                    status="offline",
                    fetched_at_utc=fetched_at_utc,
                    error=msg,
                )

        merged = _merge_snotel_summaries(hourly=hourly_summary, daily=daily_summary)
        return merged, dict(sorted(sub_sources.items())), errors

    if awdb_client is not None:
        return await _run(awdb_client)
    async with AWDBClient(user_agent, timeout=timeout) as owned:
        return await _run(owned)


async def _fetch_nws_and_cwop_bundle(
    config: SiteConfig,
    *,
    nws_client: NWSClient | None,
    nws_user_agent: str | None,
    now_utc: datetime,
    timeout: float,
) -> tuple[NWSFusionResult | BaseException | None, SurfaceObservation | BaseException | None]:
    """Fetch optional NWS zone fusion and optional CWOP observation sharing one NWSClient."""
    nws_enabled = bool(config.nws_alert_zones or config.nws_snow_zones)
    cwop_station = config.effective_cwop_station_id
    if not nws_enabled and not cwop_station:
        return None, None

    async def _run(
        active_client: NWSClient,
    ) -> tuple[NWSFusionResult | BaseException | None, SurfaceObservation | BaseException | None]:
        nws_task = (
            asyncio.wait_for(
                fetch_nws_fusion(
                    active_client,
                    alert_zones=config.nws_alert_zones,
                    snow_zones=config.nws_snow_zones,
                    snow_level_threshold_m=float(config.snow_level_threshold_m),
                    now=now_utc,
                ),
                timeout=timeout,
            )
            if nws_enabled
            else None
        )
        cwop_task = (
            asyncio.wait_for(
                fetch_cwop_observation(
                    active_client,
                    cwop_station,
                    now=now_utc,
                ),
                timeout=timeout,
            )
            if cwop_station
            else None
        )

        if nws_task is not None and cwop_task is not None:
            nws_res, cwop_res = await asyncio.gather(nws_task, cwop_task, return_exceptions=True)
            return nws_res, cwop_res
        if nws_task is not None:
            try:
                return await nws_task, None
            except BaseException as exc:
                return exc, None
        assert cwop_task is not None
        try:
            return None, await cwop_task
        except BaseException as exc:
            return None, exc

    if nws_client is not None:
        return await _run(nws_client)

    resolved_ua = (nws_user_agent or os.environ.get("NWS_USER_AGENT") or "").strip()
    if not resolved_ua:
        return None, None

    async with NWSClient(resolved_ua, timeout=_per_attempt_timeout(timeout)) as owned:
        return await _run(owned)


async def _fetch_astronomy_bundle(
    config: SiteConfig,
    *,
    swpc_client: SWPCClient | None,
    now_utc: datetime,
    include_ovation: bool,
    include_solar_wind: bool,
    meteor_cache_path: str | Path | None,
    timeout: float,
) -> tuple[AstronomySnapshot | None, str | None]:
    """Return (snapshot, swpc_fatal_error). Respects enable_astronomy/enable_aurora flags."""
    if not config.enable_astronomy:
        return None, None

    astro_elevation = config.elevation if config.elevation is not None else 0.0
    def _local_astronomy_only() -> AstronomySnapshot:
        sun_moon = compute_sun_moon(
            config.latitude,
            config.longitude,
            elevation=astro_elevation,
            tz_name=config.timezone,
            now=now_utc,
        )
        upcoming_darkness = compute_darkness_windows(
            config.latitude,
            config.longitude,
            sun_moon.local_date,
            days=4,
            elevation=astro_elevation,
            tz_name=config.timezone,
        )
        upcoming_lunar = compute_lunar_times(
            config.latitude,
            config.longitude,
            sun_moon.local_date,
            days=3,
            elevation=astro_elevation,
            tz_name=config.timezone,
        )
        showers = get_meteor_showers(
            sun_moon.local_date,
            darkness_window=sun_moon.darkness_window,
            darkness_window_for_date=lambda d: compute_darkness_window_for_date(
                config.latitude,
                config.longitude,
                d,
                elevation=astro_elevation,
                tz_name=config.timezone,
            ),
        )
        return AstronomySnapshot(
            fetched_at=now_utc,
            sun_moon=sun_moon,
            aurora=None,
            meteor_showers=showers,
            upcoming_darkness_windows=upcoming_darkness,
            upcoming_lunar_times=upcoming_lunar,
        )

    if not config.enable_aurora:
        try:
            return _local_astronomy_only(), None
        except BaseException as exc:
            return None, str(exc) or type(exc).__name__

    try:
        snapshot = await asyncio.wait_for(
            fetch_astronomy_snapshot(
                config.latitude,
                config.longitude,
                elevation=astro_elevation,
                tz_name=config.timezone,
                now=now_utc,
                swpc_client=swpc_client,
                include_ovation=include_ovation,
                include_solar_wind=include_solar_wind,
                meteor_cache_path=meteor_cache_path,
            ),
            timeout=timeout,
        )
        return snapshot, None
    except BaseException as exc:
        err_msg = str(exc) or type(exc).__name__
        try:
            return _local_astronomy_only(), err_msg
        except BaseException:
            return None, err_msg


async def build_weather_snapshot(
    config: SiteConfig | None = None,
    *,
    nws_user_agent: str | None = None,
    snotel_db: str | Path | None = None,
    snotel_duration: SnotelDurationName = "daily",
    snotel_update_db: bool = True,
    previous_snapshot: WeatherSnapshot | None = None,
    open_meteo_client: OpenMeteoClient | None = None,
    nws_client: NWSClient | None = None,
    awdb_client: AWDBClient | None = None,
    swpc_client: SWPCClient | None = None,
    meteor_cache_path: str | Path | None = None,
    include_ovation: bool = True,
    include_solar_wind: bool = True,
    now: datetime | None = None,
    source_timeout_seconds: float = 45.0,
    hourly_forecast_hours: int = 48,
    air_quality_hours: int = 24,
) -> WeatherSnapshot:
    """Concurrently aggregate all weather sources into a resilient, pure-metric WeatherSnapshot."""
    cfg = config or SiteConfig()
    now_utc = _utc_now(now)
    generated_at_utc = to_utc_iso(now_utc) or ""
    now_hour_utc = _floor_hour_utc(now_utc)
    site_tz = ZoneInfo(cfg.timezone)
    today_local = now_utc.astimezone(site_tz).date()
    yesterday_local = today_local - timedelta(days=1)

    om_result, nws_cwop_result, snotel_result, astro_result = await asyncio.gather(
        _fetch_open_meteo_bundle(cfg, client=open_meteo_client, timeout=source_timeout_seconds),
        _fetch_nws_and_cwop_bundle(
            cfg,
            nws_client=nws_client,
            nws_user_agent=nws_user_agent,
            now_utc=now_utc,
            timeout=source_timeout_seconds,
        ),
        _fetch_snotel_bundle(
            cfg,
            awdb_client=awdb_client,
            user_agent=(nws_user_agent or os.environ.get("NWS_USER_AGENT") or "weatherstation-snotel").strip(),
            snotel_db=snotel_db,
            snotel_duration=snotel_duration,
            snotel_update_db=snotel_update_db,
            now_utc=now_utc,
            timeout=source_timeout_seconds,
        ),
        _fetch_astronomy_bundle(
            cfg,
            swpc_client=swpc_client,
            now_utc=now_utc,
            include_ovation=include_ovation,
            include_solar_wind=include_solar_wind,
            meteor_cache_path=meteor_cache_path,
            timeout=source_timeout_seconds,
        ),
    )

    source_status: dict[str, SourceStatus] = {}

    # --- Open-Meteo (Forecast + Air Quality) ---
    om_forecast_raw, om_aq_raw = om_result
    om_forecast: ForecastResponse | None = None
    om_aq: AirQualityResponse | None = None
    om_sub: dict[str, SourceStatus] = {}
    om_errors: list[str] = []

    if isinstance(om_forecast_raw, BaseException):
        msg = str(om_forecast_raw) or type(om_forecast_raw).__name__
        om_errors.append(f"forecast: {msg}")
        om_sub["forecast"] = SourceStatus(status="offline", fetched_at_utc=generated_at_utc, error=msg)
    else:
        om_forecast = om_forecast_raw
        om_ts = to_utc_iso(om_forecast.current.time) if om_forecast.current is not None else None
        om_sub["forecast"] = SourceStatus(
            status="ok",
            fetched_at_utc=generated_at_utc,
            data_timestamp_utc=om_ts,
        )

    if not cfg.enable_air_quality:
        om_sub["air_quality"] = SourceStatus(status="disabled", fetched_at_utc=generated_at_utc)
    elif isinstance(om_aq_raw, BaseException):
        msg = str(om_aq_raw) or type(om_aq_raw).__name__
        om_errors.append(f"air_quality: {msg}")
        om_sub["air_quality"] = SourceStatus(status="offline", fetched_at_utc=generated_at_utc, error=msg)
    elif om_aq_raw is not None:
        om_aq = om_aq_raw
        aq_ts = to_utc_iso(om_aq.current.time) if om_aq.current is not None else None
        om_sub["air_quality"] = SourceStatus(
            status="ok",
            fetched_at_utc=generated_at_utc,
            data_timestamp_utc=aq_ts,
        )

    open_meteo_hourly: list[HourlyForecastItem]
    open_meteo_daily: list[DailyForecastItem]
    if om_forecast is not None:
        open_meteo_hourly = _convert_open_meteo_hourly(
            om_forecast, start_utc=now_hour_utc, max_hours=hourly_forecast_hours
        )
        open_meteo_daily = _convert_open_meteo_daily(om_forecast, today_local=today_local)
    elif previous_snapshot is not None and (
        previous_snapshot.forecast.open_meteo_hourly or previous_snapshot.forecast.open_meteo_daily
    ):
        open_meteo_hourly = list(previous_snapshot.forecast.open_meteo_hourly)
        open_meteo_daily = list(previous_snapshot.forecast.open_meteo_daily)
        prev_om_status = previous_snapshot.source_status.get("open_meteo")
        om_sub["forecast"] = SourceStatus(
            status="stale",
            fetched_at_utc=generated_at_utc,
            data_timestamp_utc=prev_om_status.data_timestamp_utc if prev_om_status else None,
            error=om_sub["forecast"].error,
        )
    else:
        open_meteo_hourly = []
        open_meteo_daily = []

    air_quality_section: AirQualitySection | None
    if om_aq is not None:
        air_quality_section = _convert_air_quality(
            om_aq, start_utc=now_hour_utc, max_hours=air_quality_hours
        )
    elif previous_snapshot is not None and previous_snapshot.air_quality is not None:
        air_quality_section = previous_snapshot.air_quality
        om_sub["air_quality"] = SourceStatus(
            status="stale",
            fetched_at_utc=generated_at_utc,
            data_timestamp_utc=previous_snapshot.air_quality.observed_at_utc,
            error=om_sub["air_quality"].error,
        )
    else:
        air_quality_section = None

    # --- NWS & CWOP ---
    nws_enabled = bool(cfg.nws_alert_zones or cfg.nws_snow_zones)
    nws_raw, cwop_raw = nws_cwop_result
    nws_alerts = []
    nws_zones = {}

    if not nws_enabled:
        source_status["nws"] = SourceStatus(
            status="disabled",
            fetched_at_utc=generated_at_utc,
        )
    elif nws_raw is None:
        source_status["nws"] = SourceStatus(
            status="disabled",
            fetched_at_utc=generated_at_utc,
            error="NWS_USER_AGENT is not configured",
        )
    elif isinstance(nws_raw, BaseException):
        msg = str(nws_raw) or type(nws_raw).__name__
        if previous_snapshot is not None and (
            previous_snapshot.alerts.nws or previous_snapshot.forecast.nws_zones
        ):
            nws_alerts = list(previous_snapshot.alerts.nws)
            nws_zones = dict(previous_snapshot.forecast.nws_zones)
            prev_nws = previous_snapshot.source_status.get("nws")
            source_status["nws"] = SourceStatus(
                status="stale",
                fetched_at_utc=generated_at_utc,
                data_timestamp_utc=prev_nws.data_timestamp_utc if prev_nws else None,
                error=msg,
            )
        else:
            source_status["nws"] = SourceStatus(
                status="offline",
                fetched_at_utc=generated_at_utc,
                error=msg,
            )
    else:
        nws_alerts = list(nws_raw.alerts)
        nws_zones = dict(nws_raw.zone_forecasts)
        if nws_raw.status.status == "offline" and previous_snapshot is not None and (
            previous_snapshot.alerts.nws or previous_snapshot.forecast.nws_zones
        ):
            nws_alerts = list(previous_snapshot.alerts.nws)
            nws_zones = dict(previous_snapshot.forecast.nws_zones)
            prev_nws = previous_snapshot.source_status.get("nws")
            source_status["nws"] = SourceStatus(
                status="stale",
                fetched_at_utc=generated_at_utc,
                data_timestamp_utc=prev_nws.data_timestamp_utc if prev_nws else None,
                error=nws_raw.status.error,
                sub_sources=nws_raw.status.sub_sources,
            )
        else:
            source_status["nws"] = nws_raw.status

    cwop_enabled = cfg.effective_cwop_station_id is not None
    cwop_obs: SurfaceObservation | None = None
    if not cwop_enabled:
        source_status["cwop"] = SourceStatus(
            status="disabled",
            fetched_at_utc=generated_at_utc,
        )
    elif cwop_raw is None:
        source_status["cwop"] = SourceStatus(
            status="disabled",
            fetched_at_utc=generated_at_utc,
            error="NWS_USER_AGENT is not configured",
        )
    elif isinstance(cwop_raw, BaseException):
        msg = str(cwop_raw) or type(cwop_raw).__name__
        source_status["cwop"] = SourceStatus(
            status="offline",
            fetched_at_utc=generated_at_utc,
            error=msg,
        )
    else:
        cwop_obs = cwop_raw
        cwop_status_level: StatusLevel = (
            "ok" if cwop_obs.status == "active" else ("stale" if cwop_obs.status == "stale" else "offline")
        )
        source_status["cwop"] = SourceStatus(
            status=cwop_status_level,
            fetched_at_utc=generated_at_utc,
            data_timestamp_utc=to_utc_iso(cwop_obs.observed_at),
            error=cwop_obs.detail,
        )

    # --- SNOTEL ---
    snotel_enabled = cfg.snotel_triplet is not None
    snotel_summary, snotel_sub, snotel_errors = snotel_result
    snowpack_section: SnowpackSection | None = None
    if not snotel_enabled:
        source_status["snotel"] = SourceStatus(
            status="disabled",
            fetched_at_utc=generated_at_utc,
        )
    elif snotel_summary is not None and snotel_summary.observed_at is not None:
        snowpack_section = _convert_snowpack(snotel_summary)
        source_status["snotel"] = SourceStatus(
            status="degraded" if snotel_errors else "ok",
            fetched_at_utc=generated_at_utc,
            data_timestamp_utc=to_utc_iso(snotel_summary.observed_at),
            error="; ".join(snotel_errors) if snotel_errors else None,
            sub_sources=snotel_sub,
        )
    else:
        snotel_err = "; ".join(snotel_errors) if snotel_errors else "No valid SNOTEL observations returned"
        if previous_snapshot is not None and previous_snapshot.snowpack is not None:
            snowpack_section = previous_snapshot.snowpack
            prev_snotel = previous_snapshot.source_status.get("snotel")
            source_status["snotel"] = SourceStatus(
                status="stale",
                fetched_at_utc=generated_at_utc,
                data_timestamp_utc=prev_snotel.data_timestamp_utc if prev_snotel else None,
                error=snotel_err,
                sub_sources=snotel_sub,
            )
        else:
            source_status["snotel"] = SourceStatus(
                status="offline",
                fetched_at_utc=generated_at_utc,
                error=snotel_err,
                sub_sources=snotel_sub,
            )

    # --- Astronomy & Aurora ---
    astro_snapshot, astro_swpc_error = astro_result
    aurora_section: AuroraSection | None = None
    astronomy_section: AstronomySection | None = None
    if not cfg.enable_astronomy:
        source_status["astronomy"] = SourceStatus(
            status="disabled",
            fetched_at_utc=generated_at_utc,
        )
    elif astro_snapshot is None:
        msg = astro_swpc_error or "Astronomy collection failed"
        if previous_snapshot is not None and (
            previous_snapshot.astronomy is not None or previous_snapshot.aurora is not None
        ):
            aurora_section = previous_snapshot.aurora
            astronomy_section = previous_snapshot.astronomy
            prev_astro = previous_snapshot.source_status.get("astronomy")
            source_status["astronomy"] = SourceStatus(
                status="stale",
                fetched_at_utc=generated_at_utc,
                data_timestamp_utc=prev_astro.data_timestamp_utc if prev_astro else None,
                error=msg,
            )
        else:
            source_status["astronomy"] = SourceStatus(
                status="offline",
                fetched_at_utc=generated_at_utc,
                error=msg,
            )
    else:
        aurora_section, astronomy_section = _convert_astronomy(astro_snapshot)
        astro_sub: dict[str, SourceStatus] = {}
        astro_errors: list[str] = []
        if not cfg.enable_aurora:
            astro_sub["aurora"] = SourceStatus(status="disabled", fetched_at_utc=generated_at_utc)
        elif astro_swpc_error is not None:
            astro_errors.append(f"swpc: {astro_swpc_error}")
            if previous_snapshot is not None and previous_snapshot.aurora is not None:
                aurora_section = previous_snapshot.aurora
                astro_sub["swpc"] = SourceStatus(
                    status="stale",
                    fetched_at_utc=generated_at_utc,
                    data_timestamp_utc=previous_snapshot.aurora.fetched_at_utc,
                    error=astro_swpc_error,
                )
            else:
                astro_sub["swpc"] = SourceStatus(
                    status="offline",
                    fetched_at_utc=generated_at_utc,
                    error=astro_swpc_error,
                )
        feed_errors = astro_snapshot.aurora.feed_errors if astro_snapshot.aurora is not None else {}
        for feed_name, err_msg in sorted(feed_errors.items()):
            astro_errors.append(f"{feed_name}: {err_msg}")
            astro_sub[feed_name] = SourceStatus(
                status="offline",
                fetched_at_utc=generated_at_utc,
                error=err_msg,
            )
        astro_data_ts = (
            to_utc_iso(astro_snapshot.aurora.observed_kp_time or astro_snapshot.fetched_at)
            if astro_snapshot.aurora is not None
            else generated_at_utc
        )
        source_status["astronomy"] = SourceStatus(
            status="degraded" if astro_errors else "ok",
            fetched_at_utc=generated_at_utc,
            data_timestamp_utc=astro_data_ts,
            error="; ".join(astro_errors) if astro_errors else None,
            sub_sources=dict(sorted(astro_sub.items())),
        )

    # --- Resolve Current Conditions (Priority Chains) ---
    current_conditions = _resolve_current_conditions(
        cwop=cwop_obs,
        snotel=snotel_summary,
        open_meteo=om_forecast,
        today_local=today_local,
        yesterday_local=yesterday_local,
        site_tz=site_tz,
        now_utc=now_utc,
        cwop_enabled=cwop_enabled,
        snotel_enabled=snotel_enabled,
    )
    if (
        current_conditions.temperature.value is None
        and previous_snapshot is not None
        and previous_snapshot.current.temperature.value is not None
    ):
        current_conditions = previous_snapshot.current

    # Finalize open_meteo SourceStatus based strictly on Open-Meteo's own health
    om_statuses = {item.status for item in om_sub.values()}
    if om_forecast is None and om_aq is None:
        om_level: StatusLevel = "stale" if "stale" in om_statuses else "offline"
    elif om_errors or "degraded" in om_statuses or "offline" in om_statuses or "stale" in om_statuses:
        om_level = "degraded"
    else:
        om_level = "ok"

    om_ts_candidates = [
        ts for item in om_sub.values() if (ts := item.data_timestamp_utc) is not None
    ]
    source_status["open_meteo"] = SourceStatus(
        status=om_level,
        fetched_at_utc=generated_at_utc,
        data_timestamp_utc=max(om_ts_candidates) if om_ts_candidates else None,
        error="; ".join(om_errors) if om_errors else None,
        sub_sources=dict(sorted(om_sub.items())),
    )

    resolved_elevation_m = (
        cfg.elevation_m
        if cfg.elevation_m is not None
        else (round(om_forecast.elevation.m) if om_forecast is not None and om_forecast.elevation is not None else None)
    )

    forecast_section = ForecastSection(
        primary_source="open_meteo",
        nws_zones=nws_zones,
        open_meteo_hourly=open_meteo_hourly,
        open_meteo_daily=open_meteo_daily,
    )
    synthetic_alerts = evaluate_synthetic_alerts(
        current=current_conditions,
        forecast=forecast_section,
        nws_alerts=nws_alerts,
        air_quality=air_quality_section,
        aurora=aurora_section,
        astronomy=astronomy_section,
        generated_at_utc=generated_at_utc,
        now_utc=now_utc,
    )

    return WeatherSnapshot(
        units=dict(CANONICAL_METRIC_UNITS),
        meta=SnapshotMeta(
            generated_at_utc=generated_at_utc,
            cadence_minutes=cfg.cadence_minutes,
        ),
        location=LocationInfo(
            name=cfg.site_name,
            latitude=cfg.latitude,
            longitude=cfg.longitude,
            elevation=resolved_elevation_m,
            timezone=cfg.timezone,
            nws_alert_zones=list(cfg.nws_alert_zones),
            nws_snow_zones=list(cfg.nws_snow_zones),
            snotel_triplet=cfg.snotel_triplet,
            cwop_station_id=cfg.cwop_station_id,
            madis_station_id=cfg.madis_station_id,
        ),
        source_status=dict(sorted(source_status.items())),
        alerts=AlertsSection(nws=nws_alerts, synthetic=synthetic_alerts),
        current=current_conditions,
        forecast=forecast_section,
        snowpack=snowpack_section,
        air_quality=air_quality_section,
        aurora=aurora_section,
        astronomy=astronomy_section,
        mountain_pass=None,
    )
