"""Async client for Open-Meteo forecast and air quality APIs (emits canonical schema types)."""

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
    OpenMeteoForecast,
    describe_weather_code,
    parse_air_quality_payload,
    parse_forecast_payload,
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
    "OpenMeteoAPIError",
    "OpenMeteoClient",
    "OpenMeteoForecast",
    "describe_weather_code",
    "parse_air_quality_payload",
    "parse_forecast_payload",
    "parse_open_meteo_timestamp",
    "resolve_open_meteo_timezone",
]
