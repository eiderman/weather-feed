"""Async typed client for the NWS api.weather.gov endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

import httpx
from cachetools import TTLCache

from .exceptions import NWSAPIError
from .models import (
    Alert,
    Forecast,
    PointReference,
    ProductSummary,
    ProductText,
    Station,
    StationObservation,
    Zone,
)


class NWSClient:
    """Async typed client for common NWS API workflows."""

    def __init__(
        self,
        user_agent: str,
        *,
        base_url: str = "https://api.weather.gov",
        timeout: float = 10.0,
        client: httpx.AsyncClient | None = None,
        cache_ttl_seconds: float = 300.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.5,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not user_agent.strip():
            raise ValueError("user_agent must be non-empty")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if retry_backoff_seconds < 0:
            raise ValueError("retry_backoff_seconds must be >= 0")

        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.cache_ttl_seconds = cache_ttl_seconds
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self._sleep = sleep
        self._cache: TTLCache[tuple[str, str, tuple[tuple[str, str], ...] | None], dict[str, Any]] = TTLCache(
            maxsize=1024,
            ttl=max(cache_ttl_seconds, 0.0),
        )
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            headers={
                "User-Agent": user_agent,
                "Accept": "application/geo+json,application/ld+json;q=0.9,application/json;q=0.8",
            },
        )

    async def __aenter__(self) -> "NWSClient":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    def clear_cache(self) -> None:
        self._cache.clear()

    def _cache_key(
        self, method: str, url: str, params: dict[str, str] | None
    ) -> tuple[str, str, tuple[tuple[str, str], ...] | None]:
        return (method.upper(), url, tuple(sorted(params.items())) if params else None)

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

    async def _request_json(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, str] | None = None,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            url = path_or_url
        else:
            url = f"{self.base_url}{path_or_url}"

        if method.upper() == "GET" and use_cache:
            key = self._cache_key(method, url, params)
            cached = self._cache.get(key)
            if cached is not None:
                return cached

        response: httpx.Response | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await self.client.request(method=method, url=url, params=params, follow_redirects=True)
            except httpx.TransportError as exc:
                if attempt < self.max_retries:
                    await self._sleep(self._retry_delay(attempt))
                    continue
                raise NWSAPIError(f"Request failed: {exc}") from exc
            except httpx.HTTPError as exc:
                raise NWSAPIError(f"Request failed: {exc}") from exc

            if self._is_retryable_status(response.status_code) and attempt < self.max_retries:
                await self._sleep(self._retry_delay(attempt, response))
                continue
            break

        assert response is not None
        if response.status_code >= 400:
            detail = None
            try:
                detail = (response.json() or {}).get("detail")
            except ValueError:
                detail = response.text[:500] or None
            raise NWSAPIError(
                f"NWS API returned HTTP {response.status_code} for {url}",
                status_code=response.status_code,
                detail=detail,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise NWSAPIError(f"NWS API returned non-JSON response for {url}") from exc

        if not isinstance(payload, dict):
            raise NWSAPIError(f"Expected JSON object response from {url}")

        if method.upper() == "GET" and use_cache:
            self._cache[key] = payload

        return payload

    async def get_point(self, latitude: float, longitude: float) -> PointReference:
        payload = await self._request_json("GET", f"/points/{latitude},{longitude}")
        geometry = payload.get("geometry")
        if not isinstance(geometry, dict) or not geometry.get("coordinates"):
            payload["geometry"] = {"coordinates": [longitude, latitude]}
        return PointReference.from_api(payload)

    async def get_forecast_by_grid(self, office: str, grid_x: int, grid_y: int) -> Forecast:
        payload = await self._request_json("GET", f"/gridpoints/{office}/{grid_x},{grid_y}/forecast")
        return Forecast.from_api(payload)

    async def get_hourly_forecast_by_grid(self, office: str, grid_x: int, grid_y: int) -> Forecast:
        payload = await self._request_json("GET", f"/gridpoints/{office}/{grid_x},{grid_y}/forecast/hourly")
        return Forecast.from_api(payload)

    async def get_forecast(self, latitude: float, longitude: float) -> Forecast:
        point = await self.get_point(latitude, longitude)
        return await point.fetch_forecast(self)

    async def get_hourly_forecast(self, latitude: float, longitude: float) -> Forecast:
        point = await self.get_point(latitude, longitude)
        return await point.fetch_hourly_forecast(self)

    @staticmethod
    def _params(**raw: str | int | bool | None) -> dict[str, str]:
        out: dict[str, str] = {}
        for key, value in raw.items():
            if value is None:
                continue
            if isinstance(value, bool):
                out[key] = "true" if value else "false"
            else:
                out[key] = str(value)
        return out

    @staticmethod
    def _parse_alerts(payload: dict[str, Any]) -> tuple[list[Alert], str | None]:
        features = payload.get("features") or []
        pagination = payload.get("pagination") or {}
        alerts = [Alert.from_api(item) for item in features]
        return alerts, pagination.get("next")

    async def get_alerts(
        self,
        *,
        active: bool | None = None,
        start: str | None = None,
        end: str | None = None,
        status: str | None = None,
        message_type: str | None = None,
        event: str | None = None,
        code: str | None = None,
        area: str | None = None,
        point: str | None = None,
        region: str | None = None,
        region_type: str | None = None,
        zone: str | None = None,
        urgency: str | None = None,
        severity: str | None = None,
        certainty: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> list[Alert]:
        params = self._params(
            active=active,
            start=start,
            end=end,
            status=status,
            message_type=message_type,
            event=event,
            code=code,
            area=area,
            point=point,
            region=region,
            region_type=region_type,
            zone=zone,
            urgency=urgency,
            severity=severity,
            certainty=certainty,
            limit=limit,
            cursor=cursor,
        )
        payload = await self._request_json("GET", "/alerts", params=params or None)
        alerts, _ = self._parse_alerts(payload)
        return alerts

    async def iter_alerts(
        self,
        *,
        active: bool | None = None,
        start: str | None = None,
        end: str | None = None,
        status: str | None = None,
        message_type: str | None = None,
        event: str | None = None,
        code: str | None = None,
        area: str | None = None,
        point: str | None = None,
        region: str | None = None,
        region_type: str | None = None,
        zone: str | None = None,
        urgency: str | None = None,
        severity: str | None = None,
        certainty: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        max_pages: int | None = None,
    ) -> AsyncIterator[Alert]:
        page_count = 0
        params = self._params(
            active=active,
            start=start,
            end=end,
            status=status,
            message_type=message_type,
            event=event,
            code=code,
            area=area,
            point=point,
            region=region,
            region_type=region_type,
            zone=zone,
            urgency=urgency,
            severity=severity,
            certainty=certainty,
            limit=limit,
            cursor=cursor,
        )
        path_or_url = "/alerts"

        while True:
            payload = await self._request_json("GET", path_or_url, params=params)
            alerts, next_url = self._parse_alerts(payload)

            for alert in alerts:
                yield alert

            page_count += 1
            if (max_pages is not None and page_count >= max_pages) or not next_url:
                return

            path_or_url = next_url
            params = None

    async def get_active_alerts(
        self,
        *,
        area: str | None = None,
        zone: str | None = None,
        event: str | None = None,
        severity: str | None = None,
        urgency: str | None = None,
        certainty: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> list[Alert]:
        params = self._params(
            area=area,
            zone=zone,
            event=event,
            severity=severity,
            urgency=urgency,
            certainty=certainty,
            limit=limit,
            cursor=cursor,
        )
        payload = await self._request_json("GET", "/alerts/active", params=params or None)
        alerts, _ = self._parse_alerts(payload)
        return alerts

    async def get_alert(self, alert_id: str) -> Alert:
        payload = await self._request_json("GET", f"/alerts/{alert_id}")
        return Alert.from_api(payload)

    async def get_zones(
        self,
        *,
        zone_type: str | None = None,
        area: str | None = None,
        point: str | None = None,
        region: str | None = None,
    ) -> list[Zone]:
        params = self._params(area=area, point=point, region=region)
        path = f"/zones/{zone_type}" if zone_type else "/zones"
        payload = await self._request_json("GET", path, params=params or None)
        features = payload.get("features") or []
        return [Zone.from_api(item) for item in features]

    async def get_zone(self, zone_type: str, zone_id: str) -> Zone:
        payload = await self._request_json("GET", f"/zones/{zone_type}/{zone_id}")
        return Zone.from_api(payload)

    async def get_zone_forecast(self, zone_type: str, zone_id: str) -> Forecast:
        payload = await self._request_json("GET", f"/zones/{zone_type}/{zone_id}/forecast")
        return Forecast.from_api(payload)

    async def get_stations(
        self,
        *,
        state: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> list[Station]:
        params = self._params(state=state, limit=limit, cursor=cursor)
        payload = await self._request_json("GET", "/stations", params=params or None)
        features = payload.get("features") or []
        return [Station.from_api(item) for item in features]

    async def get_stations_from_url(self, stations_url: str) -> list[Station]:
        payload = await self._request_json("GET", stations_url)
        features = payload.get("features") or []
        return [Station.from_api(item) for item in features]

    async def get_station(self, station_id: str) -> Station:
        payload = await self._request_json("GET", f"/stations/{station_id}")
        return Station.from_api(payload)

    @staticmethod
    def _format_utc_param(value: datetime | str | None) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            return value
        dt = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")

    async def get_latest_station_observation(self, station_id: str) -> StationObservation:
        payload = await self._request_json("GET", f"/stations/{station_id}/observations/latest")
        return StationObservation.from_api(payload)

    async def get_station_observations(
        self,
        station_id: str,
        *,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        limit: int | None = None,
    ) -> list[StationObservation]:
        params = self._params(
            start=self._format_utc_param(start),
            end=self._format_utc_param(end),
            limit=limit,
        )
        payload = await self._request_json(
            "GET",
            f"/stations/{station_id}/observations",
            params=params or None,
        )
        features = payload.get("features") or []
        return [StationObservation.from_api(item) for item in features]

    async def get_products(
        self,
        *,
        location: str | None = None,
        product_type: str | None = None,
        start: str | None = None,
        end: str | None = None,
        limit: int | None = None,
    ) -> list[ProductSummary]:
        params = self._params(
            location=location,
            type=product_type,
            start=start,
            end=end,
            limit=limit,
        )
        payload = await self._request_json("GET", "/products", params=params or None)
        items = payload.get("@graph") or payload.get("products") or []
        return [ProductSummary.from_api(item) for item in items]

    async def get_products_by_type(self, product_type: str) -> list[ProductSummary]:
        payload = await self._request_json("GET", f"/products/types/{product_type}")
        items = payload.get("@graph") or payload.get("products") or []
        return [ProductSummary.from_api(item) for item in items]

    async def get_product(self, product_id: str) -> ProductText:
        payload = await self._request_json("GET", f"/products/{product_id}")
        return ProductText.from_api(payload)
