"""Typed frozen models and unit/timestamp helpers for Open-Meteo responses."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

METERS_TO_FEET = 3.280839895013123
METERS_TO_INCHES = 39.37007874015748
CM_TO_INCHES = 1.0 / 2.54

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


def meters_to_feet(value: float | None) -> float | None:
    """Convert meters to feet, preserving None."""
    if value is None:
        return None
    return value * METERS_TO_FEET


def meters_to_inches(value: float | None) -> float | None:
    """Convert meters to inches, preserving None."""
    if value is None:
        return None
    return value * METERS_TO_INCHES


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
    if value is None:
        return None
    return float(value)


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


def _as_length_m(value: Any, unit: str | None) -> float | None:
    parsed = _as_float(value)
    if parsed is None:
        return None
    normalized = (unit or "m").strip().lower()
    if normalized in {"ft", "feet", "foot"}:
        return parsed / METERS_TO_FEET
    if normalized in {"in", "inch", "inches"}:
        return parsed / METERS_TO_INCHES
    if normalized == "cm":
        return parsed / 100.0
    return parsed


def _as_snowfall_in(value: Any, unit: str | None) -> float | None:
    parsed = _as_float(value)
    if parsed is None:
        return None
    if unit and unit.strip().lower() == "cm":
        return parsed * CM_TO_INCHES
    return parsed


def _series_item(block: dict[str, Any], key: str, index: int) -> Any:
    values = block.get(key)
    if not isinstance(values, list) or index >= len(values):
        return None
    return values[index]


@dataclass(frozen=True)
class CurrentWeather:
    """Current elevation-adjusted weather conditions from Open-Meteo."""

    time: datetime
    interval_seconds: int | None = None
    temperature_f: float | None = None
    apparent_temperature_f: float | None = None
    relative_humidity_pct: float | None = None
    dew_point_f: float | None = None
    wind_speed_mph: float | None = None
    wind_gusts_mph: float | None = None
    wind_direction_deg: float | None = None
    precipitation_in: float | None = None
    precipitation_probability_pct: float | None = None
    snowfall_in: float | None = None
    snow_depth_m: float | None = None
    freezing_level_height_m: float | None = None
    cloud_cover_pct: float | None = None
    cloud_cover_low_pct: float | None = None
    cloud_cover_mid_pct: float | None = None
    cloud_cover_high_pct: float | None = None
    shortwave_radiation_wm2: float | None = None
    direct_radiation_wm2: float | None = None
    direct_normal_irradiance_wm2: float | None = None
    uv_index: float | None = None
    uv_index_clear_sky: float | None = None
    wet_bulb_temperature_f: float | None = None
    weather_code: int | None = None

    @property
    def freezing_level_height_ft(self) -> float | None:
        return meters_to_feet(self.freezing_level_height_m)

    @property
    def snow_depth_in(self) -> float | None:
        return meters_to_inches(self.snow_depth_m)

    @property
    def weather_description(self) -> str | None:
        return describe_weather_code(self.weather_code)

    @classmethod
    def from_api(
        cls,
        block: dict[str, Any],
        tz: tzinfo,
        units: dict[str, Any] | None = None,
    ) -> "CurrentWeather":
        units = units or {}
        raw_time = block.get("time")
        if not isinstance(raw_time, str):
            raise ValueError("Missing 'current.time' in Open-Meteo response")
        return cls(
            time=parse_open_meteo_timestamp(raw_time, tz),
            interval_seconds=_as_int(block.get("interval")),
            temperature_f=_as_float(block.get("temperature_2m")),
            apparent_temperature_f=_as_float(block.get("apparent_temperature")),
            relative_humidity_pct=_as_float(block.get("relative_humidity_2m")),
            dew_point_f=_as_float(block.get("dew_point_2m")),
            wind_speed_mph=_as_float(block.get("wind_speed_10m")),
            wind_gusts_mph=_as_float(block.get("wind_gusts_10m")),
            wind_direction_deg=_as_float(block.get("wind_direction_10m")),
            precipitation_in=_as_float(block.get("precipitation")),
            precipitation_probability_pct=_as_float(block.get("precipitation_probability")),
            snowfall_in=_as_snowfall_in(block.get("snowfall"), units.get("snowfall")),
            snow_depth_m=_as_length_m(block.get("snow_depth"), units.get("snow_depth")),
            freezing_level_height_m=_as_length_m(
                block.get("freezing_level_height"),
                units.get("freezing_level_height"),
            ),
            cloud_cover_pct=_as_float(block.get("cloud_cover")),
            cloud_cover_low_pct=_as_float(block.get("cloud_cover_low")),
            cloud_cover_mid_pct=_as_float(block.get("cloud_cover_mid")),
            cloud_cover_high_pct=_as_float(block.get("cloud_cover_high")),
            shortwave_radiation_wm2=_as_float(block.get("shortwave_radiation")),
            direct_radiation_wm2=_as_float(block.get("direct_radiation")),
            direct_normal_irradiance_wm2=_as_float(block.get("direct_normal_irradiance")),
            uv_index=_as_float(block.get("uv_index")),
            uv_index_clear_sky=_as_float(block.get("uv_index_clear_sky")),
            wet_bulb_temperature_f=_as_float(block.get("wet_bulb_temperature_2m")),
            weather_code=_as_int(block.get("weather_code")),
        )


@dataclass(frozen=True)
class HourlyForecastPoint:
    """Single hourly forecast point from Open-Meteo."""

    time: datetime
    temperature_f: float | None = None
    apparent_temperature_f: float | None = None
    relative_humidity_pct: float | None = None
    dew_point_f: float | None = None
    wind_speed_mph: float | None = None
    wind_gusts_mph: float | None = None
    wind_direction_deg: float | None = None
    precipitation_in: float | None = None
    precipitation_probability_pct: float | None = None
    snowfall_in: float | None = None
    snow_depth_m: float | None = None
    freezing_level_height_m: float | None = None
    cloud_cover_pct: float | None = None
    cloud_cover_low_pct: float | None = None
    cloud_cover_mid_pct: float | None = None
    cloud_cover_high_pct: float | None = None
    shortwave_radiation_wm2: float | None = None
    direct_radiation_wm2: float | None = None
    direct_normal_irradiance_wm2: float | None = None
    uv_index: float | None = None
    uv_index_clear_sky: float | None = None
    wet_bulb_temperature_f: float | None = None
    weather_code: int | None = None

    @property
    def freezing_level_height_ft(self) -> float | None:
        return meters_to_feet(self.freezing_level_height_m)

    @property
    def snow_depth_in(self) -> float | None:
        return meters_to_inches(self.snow_depth_m)

    @property
    def weather_description(self) -> str | None:
        return describe_weather_code(self.weather_code)


@dataclass(frozen=True)
class DailyForecastPoint:
    """Single daily forecast summary from Open-Meteo."""

    date: date
    temperature_max_f: float | None = None
    temperature_min_f: float | None = None
    apparent_temperature_max_f: float | None = None
    apparent_temperature_min_f: float | None = None
    precipitation_sum_in: float | None = None
    snowfall_sum_in: float | None = None
    precipitation_probability_max_pct: float | None = None
    wind_speed_max_mph: float | None = None
    wind_gusts_max_mph: float | None = None
    uv_index_max: float | None = None
    uv_index_clear_sky_max: float | None = None
    sunrise: datetime | None = None
    sunset: datetime | None = None
    weather_code: int | None = None

    @property
    def weather_description(self) -> str | None:
        return describe_weather_code(self.weather_code)


@dataclass(frozen=True)
class ForecastResponse:
    """Parsed Open-Meteo /v1/forecast response."""

    latitude: float
    longitude: float
    elevation_m: float | None
    timezone: str | None
    timezone_abbreviation: str | None
    utc_offset_seconds: int | None
    current: CurrentWeather | None
    hourly: tuple[HourlyForecastPoint, ...]
    daily: tuple[DailyForecastPoint, ...]

    @property
    def elevation_ft(self) -> float | None:
        return meters_to_feet(self.elevation_m)

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "ForecastResponse":
        tz_name = payload.get("timezone")
        utc_offset = _as_int(payload.get("utc_offset_seconds"))
        tz = resolve_open_meteo_timezone(tz_name, utc_offset)

        current_block = payload.get("current")
        current_units = payload.get("current_units") if isinstance(payload.get("current_units"), dict) else None
        current = (
            CurrentWeather.from_api(current_block, tz, current_units)
            if isinstance(current_block, dict) and current_block.get("time") is not None
            else None
        )

        hourly_points: list[HourlyForecastPoint] = []
        hourly_block = payload.get("hourly")
        hourly_units = payload.get("hourly_units") if isinstance(payload.get("hourly_units"), dict) else {}
        if isinstance(hourly_block, dict):
            times = hourly_block.get("time")
            if isinstance(times, list):
                snowfall_unit = hourly_units.get("snowfall")
                snow_depth_unit = hourly_units.get("snow_depth")
                fzl_unit = hourly_units.get("freezing_level_height")
                for idx, raw_time in enumerate(times):
                    if not isinstance(raw_time, str):
                        continue
                    hourly_points.append(
                        HourlyForecastPoint(
                            time=parse_open_meteo_timestamp(raw_time, tz),
                            temperature_f=_as_float(_series_item(hourly_block, "temperature_2m", idx)),
                            apparent_temperature_f=_as_float(
                                _series_item(hourly_block, "apparent_temperature", idx)
                            ),
                            relative_humidity_pct=_as_float(
                                _series_item(hourly_block, "relative_humidity_2m", idx)
                            ),
                            dew_point_f=_as_float(_series_item(hourly_block, "dew_point_2m", idx)),
                            wind_speed_mph=_as_float(_series_item(hourly_block, "wind_speed_10m", idx)),
                            wind_gusts_mph=_as_float(_series_item(hourly_block, "wind_gusts_10m", idx)),
                            wind_direction_deg=_as_float(_series_item(hourly_block, "wind_direction_10m", idx)),
                            precipitation_in=_as_float(_series_item(hourly_block, "precipitation", idx)),
                            precipitation_probability_pct=_as_float(
                                _series_item(hourly_block, "precipitation_probability", idx)
                            ),
                            snowfall_in=_as_snowfall_in(
                                _series_item(hourly_block, "snowfall", idx), snowfall_unit
                            ),
                            snow_depth_m=_as_length_m(
                                _series_item(hourly_block, "snow_depth", idx), snow_depth_unit
                            ),
                            freezing_level_height_m=_as_length_m(
                                _series_item(hourly_block, "freezing_level_height", idx), fzl_unit
                            ),
                            cloud_cover_pct=_as_float(_series_item(hourly_block, "cloud_cover", idx)),
                            cloud_cover_low_pct=_as_float(_series_item(hourly_block, "cloud_cover_low", idx)),
                            cloud_cover_mid_pct=_as_float(_series_item(hourly_block, "cloud_cover_mid", idx)),
                            cloud_cover_high_pct=_as_float(_series_item(hourly_block, "cloud_cover_high", idx)),
                            shortwave_radiation_wm2=_as_float(
                                _series_item(hourly_block, "shortwave_radiation", idx)
                            ),
                            direct_radiation_wm2=_as_float(
                                _series_item(hourly_block, "direct_radiation", idx)
                            ),
                            direct_normal_irradiance_wm2=_as_float(
                                _series_item(hourly_block, "direct_normal_irradiance", idx)
                            ),
                            uv_index=_as_float(_series_item(hourly_block, "uv_index", idx)),
                            uv_index_clear_sky=_as_float(
                                _series_item(hourly_block, "uv_index_clear_sky", idx)
                            ),
                            wet_bulb_temperature_f=_as_float(
                                _series_item(hourly_block, "wet_bulb_temperature_2m", idx)
                            ),
                            weather_code=_as_int(_series_item(hourly_block, "weather_code", idx)),
                        )
                    )

        daily_points: list[DailyForecastPoint] = []
        daily_block = payload.get("daily")
        daily_units = payload.get("daily_units") if isinstance(payload.get("daily_units"), dict) else {}
        if isinstance(daily_block, dict):
            dates = daily_block.get("time")
            if isinstance(dates, list):
                snowfall_sum_unit = daily_units.get("snowfall_sum")
                for idx, raw_date in enumerate(dates):
                    if not isinstance(raw_date, str):
                        continue
                    raw_sunrise = _series_item(daily_block, "sunrise", idx)
                    raw_sunset = _series_item(daily_block, "sunset", idx)
                    daily_points.append(
                        DailyForecastPoint(
                            date=date.fromisoformat(raw_date.strip()),
                            temperature_max_f=_as_float(_series_item(daily_block, "temperature_2m_max", idx)),
                            temperature_min_f=_as_float(_series_item(daily_block, "temperature_2m_min", idx)),
                            apparent_temperature_max_f=_as_float(
                                _series_item(daily_block, "apparent_temperature_max", idx)
                            ),
                            apparent_temperature_min_f=_as_float(
                                _series_item(daily_block, "apparent_temperature_min", idx)
                            ),
                            precipitation_sum_in=_as_float(_series_item(daily_block, "precipitation_sum", idx)),
                            snowfall_sum_in=_as_snowfall_in(
                                _series_item(daily_block, "snowfall_sum", idx), snowfall_sum_unit
                            ),
                            precipitation_probability_max_pct=_as_float(
                                _series_item(daily_block, "precipitation_probability_max", idx)
                            ),
                            wind_speed_max_mph=_as_float(_series_item(daily_block, "wind_speed_10m_max", idx)),
                            wind_gusts_max_mph=_as_float(_series_item(daily_block, "wind_gusts_10m_max", idx)),
                            uv_index_max=_as_float(_series_item(daily_block, "uv_index_max", idx)),
                            uv_index_clear_sky_max=_as_float(
                                _series_item(daily_block, "uv_index_clear_sky_max", idx)
                            ),
                            sunrise=(
                                parse_open_meteo_timestamp(raw_sunrise, tz)
                                if isinstance(raw_sunrise, str) and raw_sunrise.strip()
                                else None
                            ),
                            sunset=(
                                parse_open_meteo_timestamp(raw_sunset, tz)
                                if isinstance(raw_sunset, str) and raw_sunset.strip()
                                else None
                            ),
                            weather_code=_as_int(_series_item(daily_block, "weather_code", idx)),
                        )
                    )

        return cls(
            latitude=float(payload["latitude"]),
            longitude=float(payload["longitude"]),
            elevation_m=_as_float(payload.get("elevation")),
            timezone=tz_name,
            timezone_abbreviation=payload.get("timezone_abbreviation"),
            utc_offset_seconds=utc_offset,
            current=current,
            hourly=tuple(hourly_points),
            daily=tuple(daily_points),
        )


@dataclass(frozen=True)
class AirQualityPoint:
    """Single current or hourly air-quality observation/forecast point from Open-Meteo."""

    time: datetime
    us_aqi: float | None = None
    pm2_5_ugm3: float | None = None
    pm10_ugm3: float | None = None
    ozone_ugm3: float | None = None
    dust_ugm3: float | None = None
    interval_seconds: int | None = None


@dataclass(frozen=True)
class AirQualityResponse:
    """Parsed Open-Meteo /v1/air-quality response."""

    latitude: float
    longitude: float
    elevation_m: float | None
    timezone: str | None
    timezone_abbreviation: str | None
    utc_offset_seconds: int | None
    current: AirQualityPoint | None
    hourly: tuple[AirQualityPoint, ...]

    @property
    def elevation_ft(self) -> float | None:
        return meters_to_feet(self.elevation_m)

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "AirQualityResponse":
        tz_name = payload.get("timezone")
        utc_offset = _as_int(payload.get("utc_offset_seconds"))
        tz = resolve_open_meteo_timezone(tz_name, utc_offset)

        current_block = payload.get("current")
        current: AirQualityPoint | None = None
        if isinstance(current_block, dict) and isinstance(current_block.get("time"), str):
            current = AirQualityPoint(
                time=parse_open_meteo_timestamp(current_block["time"], tz),
                us_aqi=_as_float(current_block.get("us_aqi")),
                pm2_5_ugm3=_as_float(current_block.get("pm2_5")),
                pm10_ugm3=_as_float(current_block.get("pm10")),
                ozone_ugm3=_as_float(current_block.get("ozone")),
                dust_ugm3=_as_float(current_block.get("dust")),
                interval_seconds=_as_int(current_block.get("interval")),
            )

        hourly_points: list[AirQualityPoint] = []
        hourly_block = payload.get("hourly")
        if isinstance(hourly_block, dict):
            times = hourly_block.get("time")
            if isinstance(times, list):
                for idx, raw_time in enumerate(times):
                    if not isinstance(raw_time, str):
                        continue
                    hourly_points.append(
                        AirQualityPoint(
                            time=parse_open_meteo_timestamp(raw_time, tz),
                            us_aqi=_as_float(_series_item(hourly_block, "us_aqi", idx)),
                            pm2_5_ugm3=_as_float(_series_item(hourly_block, "pm2_5", idx)),
                            pm10_ugm3=_as_float(_series_item(hourly_block, "pm10", idx)),
                            ozone_ugm3=_as_float(_series_item(hourly_block, "ozone", idx)),
                            dust_ugm3=_as_float(_series_item(hourly_block, "dust", idx)),
                        )
                    )

        return cls(
            latitude=float(payload["latitude"]),
            longitude=float(payload["longitude"]),
            elevation_m=_as_float(payload.get("elevation")),
            timezone=tz_name,
            timezone_abbreviation=payload.get("timezone_abbreviation"),
            utc_offset_seconds=utc_offset,
            current=current,
            hourly=tuple(hourly_points),
        )
