"""Async typed client for Open-Meteo forecast and air quality APIs."""

from .client import (
    AIR_QUALITY_VARIABLES,
    CURRENT_AND_HOURLY_VARIABLES,
    DAILY_VARIABLES,
    DEFAULT_AIR_QUALITY_BASE_URL,
    DEFAULT_FORECAST_BASE_URL,
    OpenMeteoClient,
)
from .exceptions import OpenMeteoAPIError
from .models import (
    WMO_WEATHER_CODES,
    AirQualityPoint,
    AirQualityResponse,
    CurrentWeather,
    DailyForecastPoint,
    ForecastResponse,
    HourlyForecastPoint,
    describe_weather_code,
    meters_to_feet,
    meters_to_inches,
    parse_open_meteo_timestamp,
    resolve_open_meteo_timezone,
)

__all__ = [
    "AIR_QUALITY_VARIABLES",
    "CURRENT_AND_HOURLY_VARIABLES",
    "DAILY_VARIABLES",
    "DEFAULT_AIR_QUALITY_BASE_URL",
    "DEFAULT_FORECAST_BASE_URL",
    "WMO_WEATHER_CODES",
    "AirQualityPoint",
    "AirQualityResponse",
    "CurrentWeather",
    "DailyForecastPoint",
    "ForecastResponse",
    "HourlyForecastPoint",
    "OpenMeteoAPIError",
    "OpenMeteoClient",
    "describe_weather_code",
    "meters_to_feet",
    "meters_to_inches",
    "parse_open_meteo_timestamp",
    "resolve_open_meteo_timezone",
]
