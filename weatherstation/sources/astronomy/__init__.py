"""Aurora (NOAA SWPC), local sun/moon darkness windows, and meteor shower catalog."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from weatherstation_units import Length

from .celestial import (
    compute_darkness_window_for_date,
    compute_darkness_windows,
    compute_lunar_times,
    compute_sun_moon,
    moon_illumination_from_phase,
    moon_phase_name,
)
from .events import (
    DEFAULT_METEOR_CACHE_MAX_AGE_DAYS,
    DEFAULT_METEOR_SHOWER_CATALOG_URL,
    METEOR_SHOWER_CATALOG,
    MeteorShowerCatalogEntry,
    classify_moon_interference,
    get_meteor_showers,
    load_meteor_shower_catalog,
    parse_remote_shower_catalog,
    peak_overlaps_darkness,
    solar_longitude_to_utc,
    sun_ecliptic_longitude,
)
from .exceptions import AstronomyError, SWPCAPIError
from .models import (
    AstronomySnapshot,
    AuroraSnapshot,
    DarknessWindow,
    GeomagneticAlert,
    KpForecastPoint,
    LunarDayTimes,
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


# Nights of darkness windows published (covers the longest alert lookahead).
UPCOMING_DARKNESS_NIGHTS = 8


async def build_local_astronomy(
    latitude: float,
    longitude: float,
    *,
    elevation: Length | float | int = 0.0,
    tz_name: str = "America/Los_Angeles",
    now: datetime | None = None,
    upcoming_shower_days: int = 14,
    meteor_cache_path: Path | str | None = None,
    meteor_cache_max_age_days: int = DEFAULT_METEOR_CACHE_MAX_AGE_DAYS,
) -> tuple[AstronomySnapshot, str | None]:
    """Compute local sun/moon, upcoming darkness/lunar times, and meteor showers (no SWPC)."""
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
    catalog, catalog_error = await load_meteor_shower_catalog(
        meteor_cache_path,
        max_age_days=meteor_cache_max_age_days,
        now=fetched_at,
    )
    # Start from yesterday's evening so the night in progress after local midnight is kept;
    # drop windows that have already ended.
    upcoming_darkness = tuple(
        win
        for win in compute_darkness_windows(
            latitude,
            longitude,
            sun_moon.local_date - timedelta(days=1),
            days=UPCOMING_DARKNESS_NIGHTS + 1,
            elevation=elevation,
            tz_name=tz_name,
        )
        if win.end > fetched_at
    )[:UPCOMING_DARKNESS_NIGHTS]
    upcoming_lunar = compute_lunar_times(
        latitude,
        longitude,
        sun_moon.local_date,
        days=3,
        elevation=elevation,
        tz_name=tz_name,
    )
    showers = get_meteor_showers(
        sun_moon.local_date,
        upcoming_days=upcoming_shower_days,
        catalog=catalog,
        darkness_window=sun_moon.darkness_window,
        darkness_window_for_date=lambda d: compute_darkness_window_for_date(
            latitude,
            longitude,
            d,
            elevation=elevation,
            tz_name=tz_name,
        ),
    )
    return (
        AstronomySnapshot(
            fetched_at=fetched_at,
            sun_moon=sun_moon,
            aurora=None,
            meteor_showers=showers,
            upcoming_darkness_windows=upcoming_darkness,
            upcoming_lunar_times=upcoming_lunar,
        ),
        catalog_error,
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
    meteor_cache_path: Path | str | None = None,
    meteor_cache_max_age_days: int = DEFAULT_METEOR_CACHE_MAX_AGE_DAYS,
) -> AstronomySnapshot:
    """Compute local sun/moon + meteor showers and fetch NOAA SWPC aurora data."""
    local_snapshot, _catalog_error = await build_local_astronomy(
        latitude,
        longitude,
        elevation=elevation,
        tz_name=tz_name,
        now=now,
        upcoming_shower_days=upcoming_shower_days,
        meteor_cache_path=meteor_cache_path,
        meteor_cache_max_age_days=meteor_cache_max_age_days,
    )
    fetched_at = local_snapshot.fetched_at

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
        sun_moon=local_snapshot.sun_moon,
        aurora=aurora,
        meteor_showers=local_snapshot.meteor_showers,
        upcoming_darkness_windows=local_snapshot.upcoming_darkness_windows,
        upcoming_lunar_times=local_snapshot.upcoming_lunar_times,
    )


__all__ = [
    "DEFAULT_METEOR_CACHE_MAX_AGE_DAYS",
    "DEFAULT_METEOR_SHOWER_CATALOG_URL",
    "DEFAULT_SWPC_BASE_URL",
    "METEOR_SHOWER_CATALOG",
    "AstronomyError",
    "AstronomySnapshot",
    "AuroraSnapshot",
    "DarknessWindow",
    "GeomagneticAlert",
    "KpForecastPoint",
    "MeteorShowerCatalogEntry",
    "MeteorShowerEvent",
    "OvationSummary",
    "SWPCAPIError",
    "SWPCClient",
    "SolarWindSummary",
    "SunMoonWindow",
    "classify_moon_interference",
    "compute_darkness_window_for_date",
    "compute_darkness_windows",
    "compute_sun_moon",
    "fetch_astronomy_snapshot",
    "get_meteor_showers",
    "load_meteor_shower_catalog",
    "lon_to_ovation_grid",
    "moon_illumination_from_phase",
    "moon_phase_name",
    "parse_ovation_aurora",
    "parse_remote_shower_catalog",
    "parse_solar_wind",
    "parse_swpc_timestamp",
    "peak_overlaps_darkness",
    "solar_longitude_to_utc",
    "sun_ecliptic_longitude",
]
