"""Direct Open-Meteo payload parsers emitting canonical WeatherSnapshot models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from weatherstation_units import Length, Speed, Temperature, degrees_to_cardinal

from ...formatting import round_opt, to_utc_iso
from ...schema import (
    AirQualityPointItem,
    AirQualitySection,
    DailyForecastItem,
    HourlyForecastItem,
)
from ..base import OpenMeteoConditionsInput

DAYTIME_START_HOUR = 7
DAYTIME_END_HOUR = 19

WMO_WEATHER_CODES: dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snow fall",
    73: "Moderate snow fall",
    75: "Heavy snow fall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}


def describe_weather_code(code: int | None) -> str | None:
    """Return a human-readable WMO weather interpretation string."""
    if code is None:
        return None
    return WMO_WEATHER_CODES.get(code, f"WMO code {code}")


def resolve_open_meteo_timezone(
    timezone_name: str | None,
    utc_offset_seconds: int | None,
) -> tzinfo:
    """Resolve Open-Meteo response timezone metadata to a tzinfo (preferring IANA ZoneInfo)."""
    if timezone_name:
        cleaned = timezone_name.strip()
        if cleaned.upper() in {"UTC", "GMT", "Z"}:
            return timezone.utc
        try:
            return ZoneInfo(cleaned)
        except ZoneInfoNotFoundError:
            pass
    if utc_offset_seconds is not None:
        return timezone(timedelta(seconds=utc_offset_seconds))
    return timezone.utc


def parse_open_meteo_timestamp(value: str, tz: tzinfo) -> datetime:
    """Parse an Open-Meteo ISO-8601 timestamp into a UTC-aware datetime."""
    text = value.strip()
    if not text:
        raise ValueError("Open-Meteo timestamp cannot be empty")
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc)


def _as_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _as_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _unit(units: dict[str, Any], key: str, default: str) -> str:
    raw = units.get(key)
    return raw if isinstance(raw, str) and raw.strip() else default


def _series_item(block: dict[str, Any], key: str, index: int) -> Any:
    values = block.get(key)
    if not isinstance(values, list) or index >= len(values):
        return None
    return values[index]


def _temp_c(value: Any, unit: str) -> float | None:
    parsed = Temperature.from_optional(value, unit)
    return parsed.c if parsed is not None else None


def _speed_mps(value: Any, unit: str) -> float | None:
    parsed = Speed.from_optional(value, unit)
    return parsed.mps if parsed is not None else None


def _len_m(value: Any, unit: str) -> float | None:
    parsed = Length.from_optional(value, unit)
    return parsed.m if parsed is not None else None


def _len_mm(value: Any, unit: str) -> float | None:
    parsed = Length.from_optional(value, unit)
    return parsed.mm if parsed is not None else None


@dataclass(frozen=True, slots=True)
class OpenMeteoForecast:
    """Parsed Open-Meteo /v1/forecast payload in canonical schema & condition types."""

    latitude: float
    longitude: float
    elevation_m: int | None
    timezone: str | None
    timezone_abbreviation: str | None
    current: OpenMeteoConditionsInput | None
    hourly: tuple[HourlyForecastItem, ...]
    daily: tuple[DailyForecastItem, ...]


def _parse_current(
    block: dict[str, Any],
    tz: tzinfo,
    units: dict[str, Any],
) -> OpenMeteoConditionsInput:
    raw_time = block.get("time")
    if not isinstance(raw_time, str):
        raise ValueError("Missing 'current.time' in Open-Meteo response")
    weather_code = _as_int(block.get("weather_code"))
    return OpenMeteoConditionsInput(
        observed_at_utc=to_utc_iso(parse_open_meteo_timestamp(raw_time, tz)),
        temperature_c=_temp_c(block.get("temperature_2m"), _unit(units, "temperature_2m", "°C")),
        apparent_temperature_c=_temp_c(
            block.get("apparent_temperature"), _unit(units, "apparent_temperature", "°C")
        ),
        snow_depth_m=_len_m(block.get("snow_depth"), _unit(units, "snow_depth", "m")),
        precipitation_mm=_len_mm(block.get("precipitation"), _unit(units, "precipitation", "mm")),
        wind_speed_mps=_speed_mps(block.get("wind_speed_10m"), _unit(units, "wind_speed_10m", "m/s")),
        wind_gusts_mps=_speed_mps(block.get("wind_gusts_10m"), _unit(units, "wind_gusts_10m", "m/s")),
        wind_direction_deg=_as_float(block.get("wind_direction_10m")),
        relative_humidity=_as_float(block.get("relative_humidity_2m")),
        dew_point_c=_temp_c(block.get("dew_point_2m"), _unit(units, "dew_point_2m", "°C")),
        wet_bulb_temperature_c=_temp_c(
            block.get("wet_bulb_temperature_2m"), _unit(units, "wet_bulb_temperature_2m", "°C")
        ),
        freezing_level_height_m=_len_m(
            block.get("freezing_level_height"), _unit(units, "freezing_level_height", "m")
        ),
        cloud_cover=_as_float(block.get("cloud_cover")),
        cloud_cover_low=_as_float(block.get("cloud_cover_low")),
        cloud_cover_mid=_as_float(block.get("cloud_cover_mid")),
        cloud_cover_high=_as_float(block.get("cloud_cover_high")),
        shortwave_radiation=_as_float(block.get("shortwave_radiation")),
        direct_radiation=_as_float(block.get("direct_radiation")),
        direct_normal_irradiance=_as_float(block.get("direct_normal_irradiance")),
        uv_index=_as_float(block.get("uv_index")),
        uv_index_clear_sky=_as_float(block.get("uv_index_clear_sky")),
        weather_code=weather_code,
        weather_description=describe_weather_code(weather_code),
    )


def parse_forecast_payload(payload: dict[str, Any]) -> OpenMeteoForecast:
    """Parse an Open-Meteo /v1/forecast JSON object directly into canonical types."""
    tz_name = payload.get("timezone")
    utc_offset = _as_int(payload.get("utc_offset_seconds"))
    tz = resolve_open_meteo_timezone(tz_name, utc_offset)

    current_block = payload.get("current")
    current_units = payload.get("current_units") if isinstance(payload.get("current_units"), dict) else {}
    current = (
        _parse_current(current_block, tz, current_units)
        if isinstance(current_block, dict) and current_block.get("time") is not None
        else None
    )

    hourly_items: list[HourlyForecastItem] = []
    daytime_temps: dict[date, list[float]] = {}
    overnight_evening_temps: dict[date, list[float]] = {}
    overnight_morning_temps: dict[date, list[float]] = {}
    hourly_block = payload.get("hourly")
    hourly_units = payload.get("hourly_units") if isinstance(payload.get("hourly_units"), dict) else {}
    if isinstance(hourly_block, dict) and isinstance(hourly_block.get("time"), list):
        temp_unit = _unit(hourly_units, "temperature_2m", "°C")
        apparent_unit = _unit(hourly_units, "apparent_temperature", temp_unit)
        dew_unit = _unit(hourly_units, "dew_point_2m", temp_unit)
        wet_bulb_unit = _unit(hourly_units, "wet_bulb_temperature_2m", temp_unit)
        wind_unit = _unit(hourly_units, "wind_speed_10m", "m/s")
        gust_unit = _unit(hourly_units, "wind_gusts_10m", wind_unit)
        precip_unit = _unit(hourly_units, "precipitation", "mm")
        snowfall_unit = _unit(hourly_units, "snowfall", "cm")
        snow_depth_unit = _unit(hourly_units, "snow_depth", "m")
        fzl_unit = _unit(hourly_units, "freezing_level_height", "m")
        for idx, raw_time in enumerate(hourly_block["time"]):
            if not isinstance(raw_time, str):
                continue
            dt_utc = parse_open_meteo_timestamp(raw_time, tz)
            temp_c = _temp_c(_series_item(hourly_block, "temperature_2m", idx), temp_unit)
            if temp_c is not None:
                local_dt = dt_utc.astimezone(tz)
                local_date = local_dt.date()
                if DAYTIME_START_HOUR <= local_dt.hour < DAYTIME_END_HOUR:
                    daytime_temps.setdefault(local_date, []).append(temp_c)
                elif local_dt.hour >= DAYTIME_END_HOUR:
                    overnight_evening_temps.setdefault(local_date, []).append(temp_c)
                else:
                    overnight_morning_temps.setdefault(local_date - timedelta(days=1), []).append(temp_c)
            wind_dir = _as_float(_series_item(hourly_block, "wind_direction_10m", idx))
            weather_code = _as_int(_series_item(hourly_block, "weather_code", idx))
            hourly_items.append(
                HourlyForecastItem(
                    time_utc=to_utc_iso(dt_utc) or "",
                    temperature=round_opt(temp_c, 1),
                    apparent_temperature=round_opt(
                        _temp_c(_series_item(hourly_block, "apparent_temperature", idx), apparent_unit), 1
                    ),
                    relative_humidity=round_opt(_as_float(_series_item(hourly_block, "relative_humidity_2m", idx)), 1),
                    dew_point=round_opt(_temp_c(_series_item(hourly_block, "dew_point_2m", idx), dew_unit), 1),
                    wind_speed=round_opt(_speed_mps(_series_item(hourly_block, "wind_speed_10m", idx), wind_unit), 1),
                    wind_gusts=round_opt(_speed_mps(_series_item(hourly_block, "wind_gusts_10m", idx), gust_unit), 1),
                    wind_direction=round_opt(wind_dir, 0),
                    wind_direction_cardinal=degrees_to_cardinal(wind_dir),
                    precipitation=round_opt(
                        _len_mm(_series_item(hourly_block, "precipitation", idx), precip_unit), 1
                    ),
                    precipitation_probability=round_opt(
                        _as_float(_series_item(hourly_block, "precipitation_probability", idx)), 0
                    ),
                    snowfall=round_opt(_len_mm(_series_item(hourly_block, "snowfall", idx), snowfall_unit), 1),
                    snow_depth=round_opt(_len_m(_series_item(hourly_block, "snow_depth", idx), snow_depth_unit), 3),
                    freezing_level_height=round_opt(
                        _len_m(_series_item(hourly_block, "freezing_level_height", idx), fzl_unit), 1
                    ),
                    cloud_cover=round_opt(_as_float(_series_item(hourly_block, "cloud_cover", idx)), 0),
                    cloud_cover_low=round_opt(_as_float(_series_item(hourly_block, "cloud_cover_low", idx)), 0),
                    cloud_cover_mid=round_opt(_as_float(_series_item(hourly_block, "cloud_cover_mid", idx)), 0),
                    cloud_cover_high=round_opt(_as_float(_series_item(hourly_block, "cloud_cover_high", idx)), 0),
                    shortwave_radiation=round_opt(
                        _as_float(_series_item(hourly_block, "shortwave_radiation", idx)), 1
                    ),
                    direct_radiation=round_opt(_as_float(_series_item(hourly_block, "direct_radiation", idx)), 1),
                    direct_normal_irradiance=round_opt(
                        _as_float(_series_item(hourly_block, "direct_normal_irradiance", idx)), 1
                    ),
                    uv_index=round_opt(_as_float(_series_item(hourly_block, "uv_index", idx)), 1),
                    uv_index_clear_sky=round_opt(
                        _as_float(_series_item(hourly_block, "uv_index_clear_sky", idx)), 1
                    ),
                    wet_bulb_temperature=round_opt(
                        _temp_c(_series_item(hourly_block, "wet_bulb_temperature_2m", idx), wet_bulb_unit), 1
                    ),
                    weather_code=weather_code,
                    weather_description=describe_weather_code(weather_code),
                )
            )

    daily_items: list[DailyForecastItem] = []
    daily_block = payload.get("daily")
    daily_units = payload.get("daily_units") if isinstance(payload.get("daily_units"), dict) else {}
    if isinstance(daily_block, dict) and isinstance(daily_block.get("time"), list):
        tmax_unit = _unit(daily_units, "temperature_2m_max", "°C")
        tmin_unit = _unit(daily_units, "temperature_2m_min", tmax_unit)
        amax_unit = _unit(daily_units, "apparent_temperature_max", tmax_unit)
        amin_unit = _unit(daily_units, "apparent_temperature_min", tmin_unit)
        precip_sum_unit = _unit(daily_units, "precipitation_sum", "mm")
        snowfall_sum_unit = _unit(daily_units, "snowfall_sum", "cm")
        wmax_unit = _unit(daily_units, "wind_speed_10m_max", "m/s")
        gmax_unit = _unit(daily_units, "wind_gusts_10m_max", wmax_unit)
        for idx, raw_date in enumerate(daily_block["time"]):
            if not isinstance(raw_date, str):
                continue
            parsed_date = date.fromisoformat(raw_date.strip())
            raw_sunrise = _series_item(daily_block, "sunrise", idx)
            raw_sunset = _series_item(daily_block, "sunset", idx)
            weather_code = _as_int(_series_item(daily_block, "weather_code", idx))
            daytime_vals = daytime_temps.get(parsed_date)
            morning_vals = overnight_morning_temps.get(parsed_date)
            overnight_vals = (
                [*overnight_evening_temps.get(parsed_date, ()), *morning_vals]
                if morning_vals
                else None
            )
            daily_items.append(
                DailyForecastItem(
                    date=parsed_date.isoformat(),
                    temperature_max=round_opt(
                        _temp_c(_series_item(daily_block, "temperature_2m_max", idx), tmax_unit), 1
                    ),
                    temperature_min=round_opt(
                        _temp_c(_series_item(daily_block, "temperature_2m_min", idx), tmin_unit), 1
                    ),
                    daytime_temperature_max=round_opt(max(daytime_vals), 1) if daytime_vals else None,
                    overnight_temperature_min=round_opt(min(overnight_vals), 1) if overnight_vals else None,
                    apparent_temperature_max=round_opt(
                        _temp_c(_series_item(daily_block, "apparent_temperature_max", idx), amax_unit), 1
                    ),
                    apparent_temperature_min=round_opt(
                        _temp_c(_series_item(daily_block, "apparent_temperature_min", idx), amin_unit), 1
                    ),
                    precipitation_sum=round_opt(
                        _len_mm(_series_item(daily_block, "precipitation_sum", idx), precip_sum_unit), 1
                    ),
                    snowfall_sum=round_opt(
                        _len_mm(_series_item(daily_block, "snowfall_sum", idx), snowfall_sum_unit), 1
                    ),
                    precipitation_probability_max=round_opt(
                        _as_float(_series_item(daily_block, "precipitation_probability_max", idx)), 0
                    ),
                    wind_speed_max=round_opt(
                        _speed_mps(_series_item(daily_block, "wind_speed_10m_max", idx), wmax_unit), 1
                    ),
                    wind_gusts_max=round_opt(
                        _speed_mps(_series_item(daily_block, "wind_gusts_10m_max", idx), gmax_unit), 1
                    ),
                    uv_index_max=round_opt(_as_float(_series_item(daily_block, "uv_index_max", idx)), 1),
                    uv_index_clear_sky_max=round_opt(
                        _as_float(_series_item(daily_block, "uv_index_clear_sky_max", idx)), 1
                    ),
                    sunrise_utc=(
                        to_utc_iso(parse_open_meteo_timestamp(raw_sunrise, tz))
                        if isinstance(raw_sunrise, str) and raw_sunrise.strip()
                        else None
                    ),
                    sunset_utc=(
                        to_utc_iso(parse_open_meteo_timestamp(raw_sunset, tz))
                        if isinstance(raw_sunset, str) and raw_sunset.strip()
                        else None
                    ),
                    weather_code=weather_code,
                    weather_description=describe_weather_code(weather_code),
                )
            )

    raw_elev = payload.get("elevation")
    elevation_m = round(float(raw_elev)) if raw_elev is not None else None

    return OpenMeteoForecast(
        latitude=float(payload["latitude"]),
        longitude=float(payload["longitude"]),
        elevation_m=elevation_m,
        timezone=tz_name,
        timezone_abbreviation=payload.get("timezone_abbreviation"),
        current=current,
        hourly=tuple(hourly_items),
        daily=tuple(daily_items),
    )


def parse_air_quality_payload(payload: dict[str, Any]) -> AirQualitySection:
    """Parse an Open-Meteo /v1/air-quality JSON object directly into AirQualitySection."""
    tz_name = payload.get("timezone")
    utc_offset = _as_int(payload.get("utc_offset_seconds"))
    tz = resolve_open_meteo_timezone(tz_name, utc_offset)

    current_block = payload.get("current")
    has_current = isinstance(current_block, dict) and isinstance(current_block.get("time"), str)
    observed_at_utc = (
        to_utc_iso(parse_open_meteo_timestamp(current_block["time"], tz)) if has_current else None
    )

    hourly_items: list[AirQualityPointItem] = []
    hourly_block = payload.get("hourly")
    if isinstance(hourly_block, dict) and isinstance(hourly_block.get("time"), list):
        for idx, raw_time in enumerate(hourly_block["time"]):
            if not isinstance(raw_time, str):
                continue
            hourly_items.append(
                AirQualityPointItem(
                    time_utc=to_utc_iso(parse_open_meteo_timestamp(raw_time, tz)) or "",
                    us_aqi=round_opt(_as_float(_series_item(hourly_block, "us_aqi", idx)), 0),
                    pm2_5=round_opt(_as_float(_series_item(hourly_block, "pm2_5", idx)), 1),
                    pm10=round_opt(_as_float(_series_item(hourly_block, "pm10", idx)), 1),
                    ozone=round_opt(_as_float(_series_item(hourly_block, "ozone", idx)), 1),
                    dust=round_opt(_as_float(_series_item(hourly_block, "dust", idx)), 1),
                )
            )

    return AirQualitySection(
        observed_at_utc=observed_at_utc,
        us_aqi=round_opt(_as_float(current_block.get("us_aqi")), 0) if has_current else None,
        pm2_5=round_opt(_as_float(current_block.get("pm2_5")), 1) if has_current else None,
        pm10=round_opt(_as_float(current_block.get("pm10")), 1) if has_current else None,
        ozone=round_opt(_as_float(current_block.get("ozone")), 1) if has_current else None,
        dust=round_opt(_as_float(current_block.get("dust")), 1) if has_current else None,
        hourly=hourly_items,
    )
