"""Async typed client for Open-Meteo Forecast and Air Quality APIs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from weatherstation_units import Length

from .exceptions import OpenMeteoAPIError
from .models import AirQualityResponse, ForecastResponse

DEFAULT_FORECAST_BASE_URL = "https://api.open-meteo.com"
DEFAULT_AIR_QUALITY_BASE_URL = "https://air-quality-api.open-meteo.com"

CURRENT_AND_HOURLY_VARIABLES: tuple[str, ...] = (
    "temperature_2m",
    "apparent_temperature",
    "relative_humidity_2m",
    "dew_point_2m",
    "wind_speed_10m",
    "wind_gusts_10m",
    "wind_direction_10m",
    "precipitation",
    "precipitation_probability",
    "snowfall",
    "snow_depth",
    "freezing_level_height",
    "cloud_cover",
    "cloud_cover_low",
    "cloud_cover_mid",
    "cloud_cover_high",
    "shortwave_radiation",
    "direct_radiation",
    "direct_normal_irradiance",
    "uv_index",
    "uv_index_clear_sky",
    "wet_bulb_temperature_2m",
    "weather_code",
)

DAILY_VARIABLES: tuple[str, ...] = (
    "temperature_2m_max",
    "temperature_2m_min",
    "apparent_temperature_max",
    "apparent_temperature_min",
    "precipitation_sum",
    "snowfall_sum",
    "precipitation_probability_max",
    "wind_speed_10m_max",
    "wind_gusts_10m_max",
    "uv_index_max",
    "uv_index_clear_sky_max",
    "sunrise",
    "sunset",
    "weather_code",
)

AIR_QUALITY_VARIABLES: tuple[str, ...] = (
    "us_aqi",
    "pm2_5",
    "pm10",
    "ozone",
    "dust",
)


def _format_elevation(elevation: Length | float | int) -> str:
    meters = elevation.m if isinstance(elevation, Length) else float(elevation)
    if meters.is_integer():
        return str(int(meters))
    return f"{meters:.2f}".rstrip("0").rstrip(".")


class OpenMeteoClient:
    """Async typed client for Open-Meteo elevation-adjusted forecasts and air quality."""

    def __init__(
        self,
        *,
        forecast_base_url: str = DEFAULT_FORECAST_BASE_URL,
        air_quality_base_url: str = DEFAULT_AIR_QUALITY_BASE_URL,
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.5,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if retry_backoff_seconds < 0:
            raise ValueError("retry_backoff_seconds must be >= 0")

        self.forecast_base_url = forecast_base_url.rstrip("/")
        self.air_quality_base_url = air_quality_base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self._sleep = sleep
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout, connect=min(10.0, self.timeout)),
            headers={"Accept": "application/json"},
        )

    async def __aenter__(self) -> "OpenMeteoClient":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    @staticmethod
    def _is_retryable_status(status_code: int) -> bool:
        return status_code == 429 or 500 <= status_code < 600

    def _retry_delay(self, attempt: int, response: httpx.Response | None = None) -> float:
        if self.retry_backoff_seconds == 0.0:
            return 0.0
        if response is not None and response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    parsed = float(retry_after.strip())
                    if parsed >= 0:
                        return min(parsed, 10.0)
                except ValueError:
                    pass
        return self.retry_backoff_seconds * (2**attempt)

    async def _request_json(self, url: str, *, params: dict[str, str]) -> dict[str, Any]:
        response: httpx.Response | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await self.client.get(url, params=params, follow_redirects=True)
            except httpx.TransportError as exc:
                if attempt < self.max_retries:
                    await self._sleep(self._retry_delay(attempt))
                    continue
                raise OpenMeteoAPIError(f"Request failed: {exc}") from exc
            except httpx.HTTPError as exc:
                raise OpenMeteoAPIError(f"Request failed: {exc}") from exc

            if self._is_retryable_status(response.status_code) and attempt < self.max_retries:
                await self._sleep(self._retry_delay(attempt, response))
                continue
            break

        assert response is not None
        if response.status_code >= 400:
            detail: str | None = None
            try:
                err_payload = response.json()
                if isinstance(err_payload, dict):
                    detail = err_payload.get("reason") or err_payload.get("detail")
            except ValueError:
                detail = response.text[:500] or None
            raise OpenMeteoAPIError(
                f"Open-Meteo API returned HTTP {response.status_code} for {url}",
                status_code=response.status_code,
                detail=detail,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise OpenMeteoAPIError(f"Open-Meteo API returned non-JSON response for {url}") from exc

        if not isinstance(payload, dict):
            raise OpenMeteoAPIError(f"Expected JSON object response from {url}")

        if payload.get("error") is True:
            reason = payload.get("reason")
            raise OpenMeteoAPIError(
                f"Open-Meteo API reported error for {url}: {reason or 'unknown error'}",
                status_code=response.status_code,
                detail=str(reason) if reason is not None else None,
            )

        return payload

    async def get_forecast(
        self,
        latitude: float,
        longitude: float,
        *,
        elevation: Length | float | int | None = None,
        timezone: str = "auto",
        models: str = "best_match",
        forecast_days: int = 7,
        past_days: int | None = None,
    ) -> ForecastResponse:
        """Fetch elevation-adjusted current, hourly, and daily forecast data in canonical metric units."""
        if forecast_days < 1 or forecast_days > 16:
            raise ValueError("forecast_days must be between 1 and 16")
        if past_days is not None and (past_days < 0 or past_days > 92):
            raise ValueError("past_days must be between 0 and 92")

        params: dict[str, str] = {
            "latitude": str(latitude),
            "longitude": str(longitude),
            "temperature_unit": "celsius",
            "wind_speed_unit": "ms",
            "precipitation_unit": "mm",
            "timezone": timezone,
            "forecast_days": str(forecast_days),
            "current": ",".join(CURRENT_AND_HOURLY_VARIABLES),
            "hourly": ",".join(CURRENT_AND_HOURLY_VARIABLES),
            "daily": ",".join(DAILY_VARIABLES),
        }
        if elevation is not None:
            params["elevation"] = _format_elevation(elevation)
        if models:
            params["models"] = models
        if past_days is not None:
            params["past_days"] = str(past_days)

        payload = await self._request_json(f"{self.forecast_base_url}/v1/forecast", params=params)
        try:
            return ForecastResponse.from_api(payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise OpenMeteoAPIError(f"Failed to parse Open-Meteo forecast payload: {exc}") from exc

    async def get_air_quality(
        self,
        latitude: float,
        longitude: float,
        *,
        timezone: str = "auto",
        forecast_days: int = 3,
    ) -> AirQualityResponse:
        """Fetch current and hourly air quality / wildfire smoke metrics."""
        if forecast_days < 1 or forecast_days > 7:
            raise ValueError("forecast_days must be between 1 and 7")

        params: dict[str, str] = {
            "latitude": str(latitude),
            "longitude": str(longitude),
            "timezone": timezone,
            "forecast_days": str(forecast_days),
            "current": ",".join(AIR_QUALITY_VARIABLES),
            "hourly": ",".join(AIR_QUALITY_VARIABLES),
        }

        payload = await self._request_json(
            f"{self.air_quality_base_url}/v1/air-quality",
            params=params,
        )
        try:
            return AirQualityResponse.from_api(payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise OpenMeteoAPIError(f"Failed to parse Open-Meteo air quality payload: {exc}") from exc
