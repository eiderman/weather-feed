"""Aurora (NOAA SWPC), local sun/moon darkness windows, and meteor shower catalog."""

from __future__ import annotations

from datetime import datetime, timezone

from weatherstation_units import Length

from .celestial import compute_sun_moon, moon_illumination_from_phase, moon_phase_name
from .events import METEOR_SHOWER_CATALOG, classify_moon_interference, get_meteor_showers
from .exceptions import AstronomyError, SWPCAPIError
from .models import (
    AstronomySnapshot,
    AuroraSnapshot,
    DarknessWindow,
    GeomagneticAlert,
    KpForecastPoint,
    MeteorShowerEvent,
    OvationSummary,
    SolarWindSummary,
    SunMoonWindow,
)
from .swpc import (
    DEFAULT_SWPC_BASE_URL,
    SWPCClient,
    lon_to_ovation_grid,
    parse_ovation_aurora,
    parse_solar_wind,
    parse_swpc_timestamp,
)


async def fetch_astronomy_snapshot(
    latitude: float,
    longitude: float,
    *,
    elevation: Length | float | int = 0.0,
    tz_name: str = "America/Los_Angeles",
    now: datetime | None = None,
    swpc_client: SWPCClient | None = None,
    include_ovation: bool = True,
    include_solar_wind: bool = True,
    upcoming_shower_days: int = 14,
) -> AstronomySnapshot:
    """Compute local sun/moon + meteor showers and fetch NOAA SWPC aurora data."""
    fetched_at = now if now is not None else datetime.now(timezone.utc)
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    else:
        fetched_at = fetched_at.astimezone(timezone.utc)

    sun_moon = compute_sun_moon(
        latitude,
        longitude,
        elevation=elevation,
        tz_name=tz_name,
        now=fetched_at,
    )
    showers = get_meteor_showers(sun_moon.local_date, upcoming_days=upcoming_shower_days)

    if swpc_client is not None:
        aurora = await swpc_client.get_aurora_snapshot(
            latitude,
            longitude,
            now=fetched_at,
            include_ovation=include_ovation,
            include_solar_wind=include_solar_wind,
        )
    else:
        async with SWPCClient() as client:
            aurora = await client.get_aurora_snapshot(
                latitude,
                longitude,
                now=fetched_at,
                include_ovation=include_ovation,
                include_solar_wind=include_solar_wind,
            )

    return AstronomySnapshot(
        fetched_at=fetched_at,
        sun_moon=sun_moon,
        aurora=aurora,
        meteor_showers=showers,
    )


__all__ = [
    "DEFAULT_SWPC_BASE_URL",
    "METEOR_SHOWER_CATALOG",
    "AstronomyError",
    "AstronomySnapshot",
    "AuroraSnapshot",
    "DarknessWindow",
    "GeomagneticAlert",
    "KpForecastPoint",
    "MeteorShowerEvent",
    "OvationSummary",
    "SWPCAPIError",
    "SWPCClient",
    "SolarWindSummary",
    "SunMoonWindow",
    "classify_moon_interference",
    "compute_sun_moon",
    "fetch_astronomy_snapshot",
    "get_meteor_showers",
    "lon_to_ovation_grid",
    "moon_illumination_from_phase",
    "moon_phase_name",
    "parse_ovation_aurora",
    "parse_solar_wind",
    "parse_swpc_timestamp",
]
