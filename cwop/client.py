"""Async CWOP surface observation providers (NWS/MADIS and aprs.fi) and composite client."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

import httpx
from weatherstation_nws import NWSAPIError, NWSClient, StationObservation
from weatherstation_units import Length, Pressure, Speed, Temperature

from .exceptions import CWOPAPIError
from .models import ObservationStatus, SurfaceObservation, degrees_to_cardinal

DEFAULT_APRS_FI_BASE_URL = "https://api.aprs.fi/api/get"
_CWOP_LETTER_W_RE = re.compile(r"^([A-G])W(\d{4})$", re.IGNORECASE)


def derive_madis_station_id(station_id: str) -> str:
    """Derive the NWS/MADIS station identifier from a CWOP callsign (e.g. GW3895 -> G3895)."""
    cleaned = station_id.strip().upper()
    match = _CWOP_LETTER_W_RE.match(cleaned)
    if match:
        return f"{match.group(1)}{match.group(2)}"
    return cleaned


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _classify_status(
    observed_at: datetime | None,
    *,
    now: datetime,
    stale_after_minutes: float,
    has_measurements: bool,
) -> tuple[ObservationStatus, float | None, str | None]:
    if observed_at is None:
        return "offline", None, "Observation missing timestamp"
    age_minutes = max(0.0, (now - observed_at).total_seconds() / 60.0)
    if not has_measurements:
        return "offline", age_minutes, "Observation contained no valid measurements"
    if age_minutes <= stale_after_minutes:
        return "active", age_minutes, None
    return (
        "stale",
        age_minutes,
        f"Observation is {age_minutes:.1f} min old (stale threshold: {stale_after_minutes:.0f} min)",
    )


def _has_nws_measurements(obs: StationObservation) -> bool:
    return any(
        value is not None
        for value in (
            obs.temperature,
            obs.dewpoint,
            obs.relative_humidity,
            obs.wind_speed,
            obs.wind_gust,
            obs.barometric_pressure,
            obs.sea_level_pressure,
            obs.precip_last_hour,
        )
    )


def _parse_optional_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return float(text)
    return float(value)


class NWSMadisProvider:
    """Fetch CWOP/MADIS surface observations via the NWS api.weather.gov endpoints."""

    def __init__(
        self,
        *,
        nws_client: NWSClient | None = None,
        user_agent: str | None = None,
        timeout: float = 10.0,
    ) -> None:
        if nws_client is None and not (user_agent and user_agent.strip()):
            raise ValueError("Either nws_client or a non-empty user_agent is required")
        self._owns_client = nws_client is None
        self.nws_client = nws_client or NWSClient(user_agent=user_agent or "", timeout=timeout)

    async def __aenter__(self) -> "NWSMadisProvider":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self.nws_client.aclose()

    async def get_observation(
        self,
        station_id: str,
        *,
        stale_after_minutes: float = 60.0,
        now: datetime | None = None,
    ) -> SurfaceObservation:
        cleaned_id = station_id.strip().upper()
        if not cleaned_id:
            raise ValueError("station_id must be non-empty")

        reference_now = _utc_now(now)
        obs: StationObservation | None = None
        fallback_needed = False

        try:
            obs = await self.nws_client.get_latest_station_observation(cleaned_id)
            if not _has_nws_measurements(obs):
                fallback_needed = True
        except NWSAPIError as exc:
            if exc.status_code == 404:
                fallback_needed = True
            else:
                raise CWOPAPIError(
                    f"NWS/MADIS lookup failed for {cleaned_id}: {exc}",
                    status_code=exc.status_code,
                    detail=exc.detail,
                ) from exc

        if fallback_needed:
            try:
                recent = await self.nws_client.get_station_observations(cleaned_id, limit=1)
            except NWSAPIError as exc:
                if exc.status_code == 404:
                    recent = []
                else:
                    raise CWOPAPIError(
                        f"NWS/MADIS history lookup failed for {cleaned_id}: {exc}",
                        status_code=exc.status_code,
                        detail=exc.detail,
                    ) from exc

            if recent:
                candidate = recent[0]
                if obs is None or _has_nws_measurements(candidate):
                    obs = candidate

        if obs is None:
            return SurfaceObservation(
                station_id=cleaned_id,
                provider="nws_madis",
                status="offline",
                detail="No observations returned by NWS/MADIS",
            )

        pressure = obs.barometric_pressure if obs.barometric_pressure is not None else obs.sea_level_pressure
        has_measurements = _has_nws_measurements(obs)
        status, age_minutes, detail = _classify_status(
            obs.timestamp,
            now=reference_now,
            stale_after_minutes=stale_after_minutes,
            has_measurements=has_measurements,
        )

        return SurfaceObservation(
            station_id=obs.station_id or cleaned_id,
            provider="nws_madis",
            status=status,
            observed_at=obs.timestamp,
            age_minutes=age_minutes,
            temperature=obs.temperature,
            dewpoint=obs.dewpoint,
            relative_humidity=obs.relative_humidity,
            wind_speed=obs.wind_speed,
            wind_gust=obs.wind_gust,
            wind_direction=obs.wind_direction,
            wind_direction_cardinal=degrees_to_cardinal(obs.wind_direction),
            pressure=pressure,
            precip_1h=obs.precip_last_hour,
            detail=detail,
        )


class AprsFiProvider:
    """Fetch CWOP surface observations via the aprs.fi JSON weather API."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_APRS_FI_BASE_URL,
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.5,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("api_key must be non-empty")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if retry_backoff_seconds < 0:
            raise ValueError("retry_backoff_seconds must be >= 0")

        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self._sleep = sleep
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            timeout=self.timeout,
            headers={"Accept": "application/json"},
        )

    async def __aenter__(self) -> "AprsFiProvider":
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

    async def _request_json(self, params: dict[str, str]) -> dict[str, Any]:
        response: httpx.Response | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await self.client.get(self.base_url, params=params, follow_redirects=True)
            except httpx.TransportError as exc:
                if attempt < self.max_retries:
                    await self._sleep(self._retry_delay(attempt))
                    continue
                raise CWOPAPIError(f"aprs.fi request failed: {exc}") from exc
            except httpx.HTTPError as exc:
                raise CWOPAPIError(f"aprs.fi request failed: {exc}") from exc

            if self._is_retryable_status(response.status_code) and attempt < self.max_retries:
                await self._sleep(self._retry_delay(attempt, response))
                continue
            break

        assert response is not None
        if response.status_code >= 400:
            raise CWOPAPIError(
                f"aprs.fi API returned HTTP {response.status_code}",
                status_code=response.status_code,
                detail=response.text[:500] or None,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise CWOPAPIError("aprs.fi API returned non-JSON response") from exc

        if not isinstance(payload, dict):
            raise CWOPAPIError("Expected JSON object response from aprs.fi API")

        if payload.get("result") == "fail":
            description = payload.get("description")
            raise CWOPAPIError(
                f"aprs.fi API error: {description or 'unknown error'}",
                status_code=response.status_code,
                detail=str(description) if description is not None else None,
            )

        return payload

    async def get_observation(
        self,
        station_id: str,
        *,
        stale_after_minutes: float = 60.0,
        now: datetime | None = None,
    ) -> SurfaceObservation:
        cleaned_id = station_id.strip().upper()
        if not cleaned_id:
            raise ValueError("station_id must be non-empty")

        reference_now = _utc_now(now)
        payload = await self._request_json(
            {
                "name": cleaned_id,
                "what": "wx",
                "apikey": self.api_key,
                "format": "json",
            }
        )

        entries = payload.get("entries") or []
        found = int(payload.get("found") or len(entries))
        if found == 0 or not entries:
            return SurfaceObservation(
                station_id=cleaned_id,
                provider="aprs_fi",
                status="offline",
                detail="No weather entries returned by aprs.fi",
            )

        entry = entries[0]
        raw_time = _parse_optional_float(entry.get("time"))
        observed_at = datetime.fromtimestamp(raw_time, tz=timezone.utc) if raw_time is not None else None

        temp_val = _parse_optional_float(entry.get("temp"))
        humidity_val = _parse_optional_float(entry.get("humidity"))
        pressure_val = _parse_optional_float(entry.get("pressure"))
        wind_speed_val = _parse_optional_float(entry.get("wind_speed"))
        wind_gust_val = _parse_optional_float(entry.get("wind_gust"))
        wind_dir_val = _parse_optional_float(entry.get("wind_direction"))
        rain_1h_val = _parse_optional_float(entry.get("rain_1h"))

        temperature = Temperature.from_c(temp_val) if temp_val is not None else None
        pressure = Pressure.from_hpa(pressure_val) if pressure_val is not None else None
        wind_speed = Speed.from_mps(wind_speed_val) if wind_speed_val is not None else None
        wind_gust = Speed.from_mps(wind_gust_val) if wind_gust_val is not None else None
        precip_1h = Length.from_mm(rain_1h_val) if rain_1h_val is not None else None

        has_measurements = any(
            value is not None
            for value in (temperature, humidity_val, pressure, wind_speed, wind_gust, precip_1h)
        )
        status, age_minutes, detail = _classify_status(
            observed_at,
            now=reference_now,
            stale_after_minutes=stale_after_minutes,
            has_measurements=has_measurements,
        )

        return SurfaceObservation(
            station_id=str(entry.get("name") or cleaned_id),
            provider="aprs_fi",
            status=status,
            observed_at=observed_at,
            age_minutes=age_minutes,
            temperature=temperature,
            dewpoint=None,
            relative_humidity=humidity_val,
            wind_speed=wind_speed,
            wind_gust=wind_gust,
            wind_direction=wind_dir_val,
            wind_direction_cardinal=degrees_to_cardinal(wind_dir_val),
            pressure=pressure,
            precip_1h=precip_1h,
            detail=detail,
        )


class CWOPClient:
    """Composite CWOP client: tries NWS/MADIS first and falls back to aprs.fi when configured."""

    def __init__(
        self,
        *,
        nws_client: NWSClient | None = None,
        nws_user_agent: str | None = None,
        aprs_fi_api_key: str | None = None,
        nws_provider: NWSMadisProvider | None = None,
        aprs_fi_provider: AprsFiProvider | None = None,
        stale_after_minutes: float = 60.0,
    ) -> None:
        if stale_after_minutes < 0:
            raise ValueError("stale_after_minutes must be >= 0")

        self.stale_after_minutes = stale_after_minutes

        if nws_provider is not None:
            self._nws_provider: NWSMadisProvider | None = nws_provider
            self._owns_nws_provider = False
        elif nws_client is not None or (nws_user_agent and nws_user_agent.strip()):
            self._nws_provider = NWSMadisProvider(nws_client=nws_client, user_agent=nws_user_agent)
            self._owns_nws_provider = True
        else:
            self._nws_provider = None
            self._owns_nws_provider = False

        if aprs_fi_provider is not None:
            self._aprs_fi_provider: AprsFiProvider | None = aprs_fi_provider
            self._owns_aprs_fi_provider = False
        elif aprs_fi_api_key and aprs_fi_api_key.strip():
            self._aprs_fi_provider = AprsFiProvider(api_key=aprs_fi_api_key)
            self._owns_aprs_fi_provider = True
        else:
            self._aprs_fi_provider = None
            self._owns_aprs_fi_provider = False

        if self._nws_provider is None and self._aprs_fi_provider is None:
            raise ValueError("Configure at least one provider (NWS/MADIS or aprs.fi)")

    async def __aenter__(self) -> "CWOPClient":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_nws_provider and self._nws_provider is not None:
            await self._nws_provider.aclose()
        if self._owns_aprs_fi_provider and self._aprs_fi_provider is not None:
            await self._aprs_fi_provider.aclose()

    @staticmethod
    def _prefer_observation(
        primary: SurfaceObservation,
        fallback: SurfaceObservation,
    ) -> SurfaceObservation:
        rank = {"active": 2, "stale": 1, "offline": 0}
        if rank[fallback.status] > rank[primary.status]:
            return fallback
        if rank[fallback.status] < rank[primary.status]:
            return primary
        if primary.status == "stale" and primary.observed_at and fallback.observed_at:
            return fallback if fallback.observed_at > primary.observed_at else primary
        return primary

    async def get_observation(
        self,
        station_id: str,
        *,
        madis_station_id: str | None = None,
        stale_after_minutes: float | None = None,
        now: datetime | None = None,
    ) -> SurfaceObservation:
        threshold = self.stale_after_minutes if stale_after_minutes is None else stale_after_minutes
        reference_now = _utc_now(now)

        nws_obs: SurfaceObservation | None = None
        nws_error: CWOPAPIError | None = None

        if self._nws_provider is not None:
            resolved_madis_id = madis_station_id or derive_madis_station_id(station_id)
            try:
                nws_obs = await self._nws_provider.get_observation(
                    resolved_madis_id,
                    stale_after_minutes=threshold,
                    now=reference_now,
                )
            except CWOPAPIError as exc:
                nws_error = exc

            if nws_obs is not None and nws_obs.status == "active":
                return nws_obs

        if self._aprs_fi_provider is not None:
            try:
                aprs_obs = await self._aprs_fi_provider.get_observation(
                    station_id,
                    stale_after_minutes=threshold,
                    now=reference_now,
                )
            except CWOPAPIError:
                if nws_obs is not None:
                    return nws_obs
                raise

            if nws_obs is not None:
                return self._prefer_observation(nws_obs, aprs_obs)
            return aprs_obs

        if nws_obs is not None:
            return nws_obs
        assert nws_error is not None
        raise nws_error
