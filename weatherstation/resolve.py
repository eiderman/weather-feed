"""Current-conditions resolution engine applying explicit source priority policies."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from weatherstation_units import degrees_to_cardinal

from .config import WeatherStationConfig
from .formatting import round_opt
from .schema import (
    CurrentConditions,
    ObservationSourceName,
    ResolvedMetric,
    ResolvedTempRange,
    ResolvedWind,
)
from .sources.base import (
    CwopConditionsInput,
    OpenMeteoConditionsInput,
    SnotelConditionsInput,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _MetricCandidate:
    source: ObservationSourceName
    value: float | None
    observed_at_utc: str | None
    ndigits: int = 1
    eligible: bool = True
    is_fallback: bool = False
    missing_reasons: tuple[str, ...] = ()
    log_on_fallback: bool = True


def _pick_metric(metric_name: str, candidates: Sequence[_MetricCandidate]) -> ResolvedMetric:
    """Return the first eligible candidate with a non-None value, logging if falling back."""
    for cand in candidates:
        if cand.eligible and cand.value is not None:
            if cand.is_fallback and cand.log_on_fallback and cand.missing_reasons:
                logger.error(
                    "Primary %s source unavailable: %s",
                    metric_name,
                    ", ".join(cand.missing_reasons),
                )
            return ResolvedMetric(
                value=round_opt(cand.value, cand.ndigits),
                source=cand.source,
                is_fallback=cand.is_fallback,
                observed_at_utc=cand.observed_at_utc,
            )
    return ResolvedMetric()


def resolve_current_conditions(
    config: WeatherStationConfig,
    *,
    cwop: CwopConditionsInput | None,
    snotel: SnotelConditionsInput | None,
    open_meteo: OpenMeteoConditionsInput | None,
    now_utc: datetime,
    previous_current: CurrentConditions | None = None,
) -> CurrentConditions:
    """Apply configured source priority rules to emit pre-interpreted current conditions."""
    cwop_enabled = config.sources.cwop.enabled
    snotel_enabled = config.sources.snotel.enabled
    snotel_temp_max_age_minutes = config.sources.snotel.temp_max_age_minutes
    winter_rain_temp_c = config.conditions.winter_rain_temp_c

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
        and snotel.temperature_c is not None
        and snotel_age_minutes is not None
        and snotel_age_minutes <= snotel_temp_max_age_minutes
    )
    snotel_temp_state = (
        f"stale ({snotel_age_minutes:.0f} min old)"
        if snotel is not None and snotel.temperature_c is not None and not snotel_temp_fresh and snotel_age_minutes is not None
        else snotel_state
    )

    om_time = open_meteo.observed_at_utc if open_meteo is not None else None
    cwop_time = cwop.observed_at_utc if cwop is not None else None
    snotel_time = snotel.observed_at_utc if snotel is not None else None

    def _missing(*items: tuple[bool, str]) -> tuple[str, ...]:
        return tuple(label for enabled, label in items if enabled)

    # 1. Current Temperature: CWOP -> SNOTEL (fresh <= configured max age) -> [Open-Meteo]
    temperature = _pick_metric(
        "temperature",
        (
            _MetricCandidate("cwop", cwop.temperature_c if cwop else None, cwop_time, eligible=cwop_active),
            _MetricCandidate("snotel", snotel.temperature_c if snotel else None, snotel_time, eligible=snotel_temp_fresh),
            _MetricCandidate(
                "open_meteo",
                open_meteo.temperature_c if open_meteo else None,
                om_time,
                is_fallback=cwop_enabled or snotel_enabled,
                missing_reasons=_missing(
                    (cwop_enabled, f"cwop ({cwop_state})"),
                    (snotel_enabled, f"snotel ({snotel_temp_state})"),
                ),
            ),
        ),
    )

    # 2. Apparent Temperature: Open-Meteo primary (includes shortwave solar radiation)
    apparent_temperature = _pick_metric(
        "apparent_temperature",
        (
            _MetricCandidate(
                "open_meteo",
                open_meteo.apparent_temperature_c if open_meteo else None,
                om_time,
            ),
        ),
    )

    # 3. Snow Depth: SNOTEL -> [Open-Meteo]
    snow_depth = _pick_metric(
        "snow_depth",
        (
            _MetricCandidate("snotel", snotel.snow_depth_m if snotel else None, snotel_time, ndigits=3, eligible=snotel_enabled),
            _MetricCandidate(
                "open_meteo",
                open_meteo.snow_depth_m if open_meteo else None,
                om_time,
                ndigits=3,
                is_fallback=snotel_enabled,
                missing_reasons=_missing((snotel_enabled, f"snotel ({snotel_state})")),
            ),
        ),
    )

    # 4. Rain / Liquid Precip: CWOP (skipped in winter/snowpack) -> SNOTEL -> [Open-Meteo]
    has_snowpack = (
        (snotel_enabled and snotel is not None and snotel.snow_depth_m is not None and snotel.snow_depth_m > 0.0)
        or (open_meteo is not None and open_meteo.snow_depth_m is not None and open_meteo.snow_depth_m > 0.0)
    )
    near_freezing = temperature.value is not None and temperature.value <= winter_rain_temp_c
    winter_rain_override = has_snowpack or near_freezing

    rain = _pick_metric(
        "precipitation",
        (
            _MetricCandidate(
                "cwop",
                cwop.precip_1h_mm if cwop else None,
                cwop_time,
                eligible=cwop_active and not winter_rain_override,
            ),
            _MetricCandidate("snotel", snotel.precip_24h_mm if snotel else None, snotel_time, eligible=snotel_enabled),
            _MetricCandidate(
                "open_meteo",
                open_meteo.precipitation_mm if open_meteo else None,
                om_time,
                is_fallback=snotel_enabled or (cwop_enabled and not winter_rain_override),
                missing_reasons=_missing(
                    (cwop_enabled and not winter_rain_override, f"cwop ({cwop_state})"),
                    (snotel_enabled, f"snotel ({snotel_state})"),
                ),
            ),
        ),
    )

    # 5. Wind: CWOP -> [Open-Meteo]
    if cwop_active and cwop is not None and cwop.wind_speed_mps is not None:
        wind = ResolvedWind(
            speed=round_opt(cwop.wind_speed_mps, 1),
            gusts=round_opt(cwop.wind_gust_mps, 1),
            direction=round_opt(cwop.wind_direction_deg, 0),
            direction_cardinal=cwop.wind_direction_cardinal,
            source="cwop",
            is_fallback=False,
            observed_at_utc=cwop_time,
        )
    elif open_meteo is not None and open_meteo.wind_speed_mps is not None:
        if cwop_enabled:
            logger.error("Primary wind source unavailable: cwop (%s)", cwop_state)
        wind = ResolvedWind(
            speed=round_opt(open_meteo.wind_speed_mps, 1),
            gusts=round_opt(open_meteo.wind_gusts_mps, 1),
            direction=round_opt(open_meteo.wind_direction_deg, 0),
            direction_cardinal=degrees_to_cardinal(open_meteo.wind_direction_deg),
            source="open_meteo",
            is_fallback=cwop_enabled,
            observed_at_utc=om_time,
        )
    else:
        wind = ResolvedWind()

    # 6. Yesterday Min/Max Temp: SNOTEL -> [Open-Meteo]
    if snotel_enabled and snotel is not None and (snotel.temp_min_c is not None or snotel.temp_max_c is not None):
        yesterday_temp = ResolvedTempRange(
            min=round_opt(snotel.temp_min_c, 1),
            max=round_opt(snotel.temp_max_c, 1),
            source="snotel",
            is_fallback=False,
            observed_at_utc=snotel_time,
        )
    elif open_meteo is not None and (
        open_meteo.yesterday_temp_min_c is not None or open_meteo.yesterday_temp_max_c is not None
    ):
        if snotel_enabled:
            logger.error("Primary yesterday_temperature source unavailable: snotel (%s)", snotel_state)
        yesterday_temp = ResolvedTempRange(
            min=round_opt(open_meteo.yesterday_temp_min_c, 1),
            max=round_opt(open_meteo.yesterday_temp_max_c, 1),
            source="open_meteo",
            is_fallback=snotel_enabled,
            observed_at_utc=open_meteo.yesterday_date_utc,
        )
    else:
        yesterday_temp = ResolvedTempRange()

    # 7. Today Accumulated Precip: SNOTEL -> [Open-Meteo hourly sum today]
    precip_today = _pick_metric(
        "precip_today",
        (
            _MetricCandidate("snotel", snotel.precip_today_mm if snotel else None, snotel_time, eligible=snotel_enabled),
            _MetricCandidate(
                "open_meteo",
                open_meteo.today_precip_mm if open_meteo else None,
                om_time,
                is_fallback=snotel_enabled,
                log_on_fallback=False,
            ),
        ),
    )

    # 8. Yesterday Total Precip: SNOTEL -> [Open-Meteo yesterday daily sum]
    precip_yesterday = _pick_metric(
        "precip_yesterday",
        (
            _MetricCandidate(
                "snotel",
                snotel.precip_yesterday_mm if snotel else None,
                snotel_time,
                eligible=snotel_enabled,
            ),
            _MetricCandidate(
                "open_meteo",
                open_meteo.yesterday_precip_mm if open_meteo else None,
                open_meteo.yesterday_date_utc if open_meteo else None,
                is_fallback=snotel_enabled,
                log_on_fallback=False,
            ),
        ),
    )

    # 9. Water-Year Accumulated Precip: SNOTEL
    water_year_precip = _pick_metric(
        "water_year_precip",
        (
            _MetricCandidate(
                "snotel",
                snotel.water_year_precip_mm if snotel else None,
                snotel_time,
                eligible=snotel_enabled,
            ),
        ),
    )

    relative_humidity = (
        round_opt(cwop.relative_humidity, 1)
        if cwop_active and cwop is not None and cwop.relative_humidity is not None
        else (round_opt(open_meteo.relative_humidity, 1) if open_meteo is not None else None)
    )
    dew_point = (
        round_opt(cwop.dew_point_c, 1)
        if cwop_active and cwop is not None and cwop.dew_point_c is not None
        else (round_opt(open_meteo.dew_point_c, 1) if open_meteo is not None else None)
    )
    pressure = (
        round_opt(cwop.pressure_hpa, 1)
        if cwop_active and cwop is not None and cwop.pressure_hpa is not None
        else None
    )

    resolved = CurrentConditions(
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
        wet_bulb_temperature=round_opt(open_meteo.wet_bulb_temperature_c, 1) if open_meteo is not None else None,
        pressure=pressure,
        freezing_level_height=round_opt(open_meteo.freezing_level_height_m, 1) if open_meteo is not None else None,
        cloud_cover=round_opt(open_meteo.cloud_cover, 0) if open_meteo is not None else None,
        cloud_cover_low=round_opt(open_meteo.cloud_cover_low, 0) if open_meteo is not None else None,
        cloud_cover_mid=round_opt(open_meteo.cloud_cover_mid, 0) if open_meteo is not None else None,
        cloud_cover_high=round_opt(open_meteo.cloud_cover_high, 0) if open_meteo is not None else None,
        shortwave_radiation=round_opt(open_meteo.shortwave_radiation, 1) if open_meteo is not None else None,
        direct_radiation=round_opt(open_meteo.direct_radiation, 1) if open_meteo is not None else None,
        direct_normal_irradiance=round_opt(open_meteo.direct_normal_irradiance, 1) if open_meteo is not None else None,
        uv_index=round_opt(open_meteo.uv_index, 1) if open_meteo is not None else None,
        uv_index_clear_sky=round_opt(open_meteo.uv_index_clear_sky, 1) if open_meteo is not None else None,
        weather_code=open_meteo.weather_code if open_meteo is not None else None,
        weather_description=open_meteo.weather_description if open_meteo is not None else None,
        cwop_status=cwop.status if cwop is not None else None,
        winter_rain_override_active=winter_rain_override,
    )

    if (
        resolved.temperature.value is None
        and previous_current is not None
        and previous_current.temperature.value is not None
    ):
        return previous_current
    return resolved
