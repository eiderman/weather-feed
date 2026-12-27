"""Lightweight NWS/MADIS CWOP surface observation helper."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from weatherstation_nws import NWSAPIError, NWSClient, StationObservation
from weatherstation_units import Length, Pressure, Speed, Temperature

ObservationStatus = Literal["active", "stale", "offline"]

_CWOP_LETTER_W_RE = re.compile(r"^([A-G])W(\d{4})$", re.IGNORECASE)
_CARDINAL_DIRECTIONS: tuple[str, ...] = (
    "N",
    "NNE",
    "NE",
    "ENE",
    "E",
    "ESE",
    "SE",
    "SSE",
    "S",
    "SSW",
    "SW",
    "WSW",
    "W",
    "WNW",
    "NW",
    "NNW",
)


def derive_madis_station_id(station_id: str) -> str:
    """Derive the NWS/MADIS station identifier from a CWOP callsign (e.g. GW3895 -> G3895)."""
    cleaned = station_id.strip().upper()
    match = _CWOP_LETTER_W_RE.match(cleaned)
    if match:
        return f"{match.group(1)}{match.group(2)}"
    return cleaned


def degrees_to_cardinal(degrees: float | None) -> str | None:
    """Convert a wind direction in degrees [0, 360) into a 16-point compass cardinal."""
    if degrees is None:
        return None
    normalized = float(degrees) % 360.0
    index = int((normalized + 11.25) // 22.5) % 16
    return _CARDINAL_DIRECTIONS[index]


@dataclass(frozen=True, slots=True)
class SurfaceObservation:
    """Normalized CWOP/MADIS surface weather observation in canonical metric units."""

    station_id: str
    status: ObservationStatus
    observed_at: datetime | None = None
    age_minutes: float | None = None
    temperature: Temperature | None = None
    dewpoint: Temperature | None = None
    relative_humidity: float | None = None
    wind_speed: Speed | None = None
    wind_gust: Speed | None = None
    wind_direction: float | None = None
    wind_direction_cardinal: str | None = None
    pressure: Pressure | None = None
    precip_1h: Length | None = None
    detail: str | None = None

    @property
    def has_measurements(self) -> bool:
        return any(
            value is not None
            for value in (
                self.temperature,
                self.dewpoint,
                self.relative_humidity,
                self.wind_speed,
                self.wind_gust,
                self.pressure,
                self.precip_1h,
            )
        )


def _has_measurements(obs: StationObservation) -> bool:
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


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


async def fetch_cwop_observation(
    nws_client: NWSClient,
    station_id: str,
    *,
    stale_after_minutes: float = 60.0,
    now: datetime | None = None,
) -> SurfaceObservation:
    """Fetch a CWOP/MADIS station observation via NWSClient and classify active/stale/offline."""
    madis_id = derive_madis_station_id(station_id)
    if not madis_id:
        raise ValueError("station_id must be non-empty")
    if stale_after_minutes < 0:
        raise ValueError("stale_after_minutes must be >= 0")

    reference_now = _utc_now(now)
    obs: StationObservation | None = None
    fallback_needed = False

    try:
        obs = await nws_client.get_latest_station_observation(madis_id)
        if not _has_measurements(obs):
            fallback_needed = True
    except NWSAPIError as exc:
        if exc.status_code == 404:
            fallback_needed = True
        else:
            raise

    if fallback_needed:
        try:
            recent = await nws_client.get_station_observations(madis_id, limit=1)
        except NWSAPIError as exc:
            if exc.status_code == 404:
                recent = []
            else:
                raise
        if recent and (obs is None or _has_measurements(recent[0])):
            obs = recent[0]

    if obs is None:
        return SurfaceObservation(
            station_id=madis_id,
            status="offline",
            detail="No observations returned by NWS/MADIS",
        )

    pressure = obs.barometric_pressure if obs.barometric_pressure is not None else obs.sea_level_pressure
    has_data = _has_measurements(obs)

    if obs.timestamp is None:
        status: ObservationStatus = "offline"
        age_minutes: float | None = None
        detail: str | None = "Observation missing timestamp"
    else:
        age_minutes = max(0.0, (reference_now - obs.timestamp).total_seconds() / 60.0)
        if not has_data:
            status = "offline"
            detail = "Observation contained no valid measurements"
        elif age_minutes <= stale_after_minutes:
            status = "active"
            detail = None
        else:
            status = "stale"
            detail = f"Observation is {age_minutes:.1f} min old (stale threshold: {stale_after_minutes:.0f} min)"

    return SurfaceObservation(
        station_id=obs.station_id or madis_id,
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
