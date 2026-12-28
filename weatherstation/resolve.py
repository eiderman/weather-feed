"""Pure current-conditions resolution engine applying explicit source priority policies."""

from __future__ import annotations

import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

from weatherstation_units import degrees_to_cardinal

from .config import WeatherStationConfig
from .formatting import round_opt, to_utc_iso
from .schema import CurrentConditions, ResolvedMetric, ResolvedTempRange, ResolvedWind
from .sources.nws.cwop import SurfaceObservation
from .sources.open_meteo.models import ForecastResponse
from .sources.snotel.summary import SnotelSummary

logger = logging.getLogger(__name__)


def resolve_current_conditions(
    config: WeatherStationConfig,
    *,
    cwop: SurfaceObservation | None,
    snotel: SnotelSummary | None,
    open_meteo: ForecastResponse | None,
    today_local: date,
    yesterday_local: date,
    site_tz: ZoneInfo,
    now_utc: datetime,
) -> CurrentConditions:
    """Apply configured source priority rules to emit pre-interpreted current conditions."""
    cwop_enabled = config.sources.cwop.enabled
    snotel_enabled = config.sources.snotel.enabled
    snotel_temp_max_age_minutes = config.sources.snotel.temp_max_age_minutes
    winter_rain_temp_c = config.conditions.winter_rain_temp_c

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

    # 1. Current Temperature: CWOP -> SNOTEL (fresh <= configured max age) -> [Open-Meteo]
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
    near_freezing = temperature.value is not None and temperature.value <= winter_rain_temp_c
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

    # 7. Today Accumulated Precip: SNOTEL -> [Open-Meteo hourly sum today]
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

    # 8. Yesterday Total Precip: SNOTEL -> [Open-Meteo yesterday daily sum]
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

    return CurrentConditions(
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
