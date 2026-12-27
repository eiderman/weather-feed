"""Typed frozen models and timestamp helpers for Open-Meteo responses."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from weatherstation_units import Length, Speed, Temperature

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
    if value is None:
        return None
    return float(value)


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


def _unit(units: dict[str, Any], key: str, default: str) -> str:
    raw = units.get(key)
    return raw if isinstance(raw, str) and raw.strip() else default


def _series_item(block: dict[str, Any], key: str, index: int) -> Any:
    values = block.get(key)
    if not isinstance(values, list) or index >= len(values):
        return None
    return values[index]


@dataclass(frozen=True, slots=True)
class CurrentWeather:
    """Current elevation-adjusted weather conditions from Open-Meteo (canonical metric quantities)."""

    time: datetime
    interval_seconds: int | None = None
    temperature: Temperature | None = None
    apparent_temperature: Temperature | None = None
    relative_humidity: float | None = None  # %
    dew_point: Temperature | None = None
    wind_speed: Speed | None = None
    wind_gusts: Speed | None = None
    wind_direction: float | None = None  # degrees (0-360)
    precipitation: Length | None = None
    precipitation_probability: float | None = None  # %
    snowfall: Length | None = None
    snow_depth: Length | None = None
    freezing_level_height: Length | None = None
    cloud_cover: float | None = None  # %
    cloud_cover_low: float | None = None  # %
    cloud_cover_mid: float | None = None  # %
    cloud_cover_high: float | None = None  # %
    shortwave_radiation: float | None = None  # W/m²
    direct_radiation: float | None = None  # W/m²
    direct_normal_irradiance: float | None = None  # W/m²
    uv_index: float | None = None
    uv_index_clear_sky: float | None = None
    wet_bulb_temperature: Temperature | None = None
    weather_code: int | None = None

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
            temperature=Temperature.from_optional(
                block.get("temperature_2m"), _unit(units, "temperature_2m", "°C")
            ),
            apparent_temperature=Temperature.from_optional(
                block.get("apparent_temperature"), _unit(units, "apparent_temperature", "°C")
            ),
            relative_humidity=_as_float(block.get("relative_humidity_2m")),
            dew_point=Temperature.from_optional(
                block.get("dew_point_2m"), _unit(units, "dew_point_2m", "°C")
            ),
            wind_speed=Speed.from_optional(
                block.get("wind_speed_10m"), _unit(units, "wind_speed_10m", "m/s")
            ),
            wind_gusts=Speed.from_optional(
                block.get("wind_gusts_10m"), _unit(units, "wind_gusts_10m", "m/s")
            ),
            wind_direction=_as_float(block.get("wind_direction_10m")),
            precipitation=Length.from_optional(
                block.get("precipitation"), _unit(units, "precipitation", "mm")
            ),
            precipitation_probability=_as_float(block.get("precipitation_probability")),
            snowfall=Length.from_optional(
                block.get("snowfall"), _unit(units, "snowfall", "cm")
            ),
            snow_depth=Length.from_optional(
                block.get("snow_depth"), _unit(units, "snow_depth", "m")
            ),
            freezing_level_height=Length.from_optional(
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
            wet_bulb_temperature=Temperature.from_optional(
                block.get("wet_bulb_temperature_2m"), _unit(units, "wet_bulb_temperature_2m", "°C")
            ),
            weather_code=_as_int(block.get("weather_code")),
        )


@dataclass(frozen=True, slots=True)
class HourlyForecastPoint:
    """Single hourly forecast point from Open-Meteo (canonical metric quantities)."""

    time: datetime
    temperature: Temperature | None = None
    apparent_temperature: Temperature | None = None
    relative_humidity: float | None = None  # %
    dew_point: Temperature | None = None
    wind_speed: Speed | None = None
    wind_gusts: Speed | None = None
    wind_direction: float | None = None  # degrees (0-360)
    precipitation: Length | None = None
    precipitation_probability: float | None = None  # %
    snowfall: Length | None = None
    snow_depth: Length | None = None
    freezing_level_height: Length | None = None
    cloud_cover: float | None = None  # %
    cloud_cover_low: float | None = None  # %
    cloud_cover_mid: float | None = None  # %
    cloud_cover_high: float | None = None  # %
    shortwave_radiation: float | None = None  # W/m²
    direct_radiation: float | None = None  # W/m²
    direct_normal_irradiance: float | None = None  # W/m²
    uv_index: float | None = None
    uv_index_clear_sky: float | None = None
    wet_bulb_temperature: Temperature | None = None
    weather_code: int | None = None

    @property
    def weather_description(self) -> str | None:
        return describe_weather_code(self.weather_code)


@dataclass(frozen=True, slots=True)
class DailyForecastPoint:
    """Single daily forecast summary from Open-Meteo (canonical metric quantities)."""

    date: date
    temperature_max: Temperature | None = None
    temperature_min: Temperature | None = None
    apparent_temperature_max: Temperature | None = None
    apparent_temperature_min: Temperature | None = None
    precipitation_sum: Length | None = None
    snowfall_sum: Length | None = None
    precipitation_probability_max: float | None = None  # %
    wind_speed_max: Speed | None = None
    wind_gusts_max: Speed | None = None
    uv_index_max: float | None = None
    uv_index_clear_sky_max: float | None = None
    sunrise: datetime | None = None
    sunset: datetime | None = None
    weather_code: int | None = None

    @property
    def weather_description(self) -> str | None:
        return describe_weather_code(self.weather_code)


@dataclass(frozen=True, slots=True)
class ForecastResponse:
    """Parsed Open-Meteo /v1/forecast response."""

    latitude: float
    longitude: float
    elevation: Length | None
    timezone: str | None
    timezone_abbreviation: str | None
    utc_offset_seconds: int | None
    current: CurrentWeather | None
    hourly: tuple[HourlyForecastPoint, ...]
    daily: tuple[DailyForecastPoint, ...]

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
                for idx, raw_time in enumerate(times):
                    if not isinstance(raw_time, str):
                        continue
                    hourly_points.append(
                        HourlyForecastPoint(
                            time=parse_open_meteo_timestamp(raw_time, tz),
                            temperature=Temperature.from_optional(
                                _series_item(hourly_block, "temperature_2m", idx), temp_unit
                            ),
                            apparent_temperature=Temperature.from_optional(
                                _series_item(hourly_block, "apparent_temperature", idx), apparent_unit
                            ),
                            relative_humidity=_as_float(
                                _series_item(hourly_block, "relative_humidity_2m", idx)
                            ),
                            dew_point=Temperature.from_optional(
                                _series_item(hourly_block, "dew_point_2m", idx), dew_unit
                            ),
                            wind_speed=Speed.from_optional(
                                _series_item(hourly_block, "wind_speed_10m", idx), wind_unit
                            ),
                            wind_gusts=Speed.from_optional(
                                _series_item(hourly_block, "wind_gusts_10m", idx), gust_unit
                            ),
                            wind_direction=_as_float(_series_item(hourly_block, "wind_direction_10m", idx)),
                            precipitation=Length.from_optional(
                                _series_item(hourly_block, "precipitation", idx), precip_unit
                            ),
                            precipitation_probability=_as_float(
                                _series_item(hourly_block, "precipitation_probability", idx)
                            ),
                            snowfall=Length.from_optional(
                                _series_item(hourly_block, "snowfall", idx), snowfall_unit
                            ),
                            snow_depth=Length.from_optional(
                                _series_item(hourly_block, "snow_depth", idx), snow_depth_unit
                            ),
                            freezing_level_height=Length.from_optional(
                                _series_item(hourly_block, "freezing_level_height", idx), fzl_unit
                            ),
                            cloud_cover=_as_float(_series_item(hourly_block, "cloud_cover", idx)),
                            cloud_cover_low=_as_float(_series_item(hourly_block, "cloud_cover_low", idx)),
                            cloud_cover_mid=_as_float(_series_item(hourly_block, "cloud_cover_mid", idx)),
                            cloud_cover_high=_as_float(_series_item(hourly_block, "cloud_cover_high", idx)),
                            shortwave_radiation=_as_float(
                                _series_item(hourly_block, "shortwave_radiation", idx)
                            ),
                            direct_radiation=_as_float(
                                _series_item(hourly_block, "direct_radiation", idx)
                            ),
                            direct_normal_irradiance=_as_float(
                                _series_item(hourly_block, "direct_normal_irradiance", idx)
                            ),
                            uv_index=_as_float(_series_item(hourly_block, "uv_index", idx)),
                            uv_index_clear_sky=_as_float(
                                _series_item(hourly_block, "uv_index_clear_sky", idx)
                            ),
                            wet_bulb_temperature=Temperature.from_optional(
                                _series_item(hourly_block, "wet_bulb_temperature_2m", idx), wet_bulb_unit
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
                tmax_unit = _unit(daily_units, "temperature_2m_max", "°C")
                tmin_unit = _unit(daily_units, "temperature_2m_min", tmax_unit)
                amax_unit = _unit(daily_units, "apparent_temperature_max", tmax_unit)
                amin_unit = _unit(daily_units, "apparent_temperature_min", tmin_unit)
                precip_sum_unit = _unit(daily_units, "precipitation_sum", "mm")
                snowfall_sum_unit = _unit(daily_units, "snowfall_sum", "cm")
                wmax_unit = _unit(daily_units, "wind_speed_10m_max", "m/s")
                gmax_unit = _unit(daily_units, "wind_gusts_10m_max", wmax_unit)
                for idx, raw_date in enumerate(dates):
                    if not isinstance(raw_date, str):
                        continue
                    raw_sunrise = _series_item(daily_block, "sunrise", idx)
                    raw_sunset = _series_item(daily_block, "sunset", idx)
                    daily_points.append(
                        DailyForecastPoint(
                            date=date.fromisoformat(raw_date.strip()),
                            temperature_max=Temperature.from_optional(
                                _series_item(daily_block, "temperature_2m_max", idx), tmax_unit
                            ),
                            temperature_min=Temperature.from_optional(
                                _series_item(daily_block, "temperature_2m_min", idx), tmin_unit
                            ),
                            apparent_temperature_max=Temperature.from_optional(
                                _series_item(daily_block, "apparent_temperature_max", idx), amax_unit
                            ),
                            apparent_temperature_min=Temperature.from_optional(
                                _series_item(daily_block, "apparent_temperature_min", idx), amin_unit
                            ),
                            precipitation_sum=Length.from_optional(
                                _series_item(daily_block, "precipitation_sum", idx), precip_sum_unit
                            ),
                            snowfall_sum=Length.from_optional(
                                _series_item(daily_block, "snowfall_sum", idx), snowfall_sum_unit
                            ),
                            precipitation_probability_max=_as_float(
                                _series_item(daily_block, "precipitation_probability_max", idx)
                            ),
                            wind_speed_max=Speed.from_optional(
                                _series_item(daily_block, "wind_speed_10m_max", idx), wmax_unit
                            ),
                            wind_gusts_max=Speed.from_optional(
                                _series_item(daily_block, "wind_gusts_10m_max", idx), gmax_unit
                            ),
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
            elevation=Length.from_optional(payload.get("elevation"), "m"),
            timezone=tz_name,
            timezone_abbreviation=payload.get("timezone_abbreviation"),
            utc_offset_seconds=utc_offset,
            current=current,
            hourly=tuple(hourly_points),
            daily=tuple(daily_points),
        )


@dataclass(frozen=True, slots=True)
class AirQualityPoint:
    """Single current or hourly air-quality point from Open-Meteo (µg/m³ for particulates/gases)."""

    time: datetime
    us_aqi: float | None = None
    pm2_5: float | None = None  # µg/m³
    pm10: float | None = None  # µg/m³
    ozone: float | None = None  # µg/m³
    dust: float | None = None  # µg/m³
    interval_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class AirQualityResponse:
    """Parsed Open-Meteo /v1/air-quality response."""

    latitude: float
    longitude: float
    elevation: Length | None
    timezone: str | None
    timezone_abbreviation: str | None
    utc_offset_seconds: int | None
    current: AirQualityPoint | None
    hourly: tuple[AirQualityPoint, ...]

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
                pm2_5=_as_float(current_block.get("pm2_5")),
                pm10=_as_float(current_block.get("pm10")),
                ozone=_as_float(current_block.get("ozone")),
                dust=_as_float(current_block.get("dust")),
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
                            pm2_5=_as_float(_series_item(hourly_block, "pm2_5", idx)),
                            pm10=_as_float(_series_item(hourly_block, "pm10", idx)),
                            ozone=_as_float(_series_item(hourly_block, "ozone", idx)),
                            dust=_as_float(_series_item(hourly_block, "dust", idx)),
                        )
                    )

        return cls(
            latitude=float(payload["latitude"]),
            longitude=float(payload["longitude"]),
            elevation=Length.from_optional(payload.get("elevation"), "m"),
            timezone=tz_name,
            timezone_abbreviation=payload.get("timezone_abbreviation"),
            utc_offset_seconds=utc_offset,
            current=current,
            hourly=tuple(hourly_points),
        )
