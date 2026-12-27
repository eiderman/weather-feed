"""Typed frozen models for CWOP / MADIS surface observations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from weatherstation_units import Length, Pressure, Speed, Temperature

ObservationStatus = Literal["active", "stale", "offline"]
ProviderName = Literal["nws_madis", "aprs_fi"]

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


def degrees_to_cardinal(degrees: float | None) -> str | None:
    """Convert a wind direction in degrees [0, 360) into a 16-point compass cardinal."""
    if degrees is None:
        return None
    normalized = float(degrees) % 360.0
    index = int((normalized + 11.25) // 22.5) % 16
    return _CARDINAL_DIRECTIONS[index]


@dataclass(frozen=True, slots=True)
class SurfaceObservation:
    """Normalized local surface weather observation in canonical metric units."""

    station_id: str
    provider: ProviderName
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
        """Return True if at least one meteorological measurement is present."""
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
