"""Uniform source adapter protocol and resilient runner for WeatherStation."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from ..config import WeatherStationConfig
from ..formatting import SourceStatus
from ..schema import (
    AirQualitySection,
    AstronomySection,
    AuroraSection,
    CwopStatus,
    DailyForecastItem,
    HourlyForecastItem,
    NWSAlertItem,
    NWSZoneForecast,
    SnowpackSection,
    WeatherSnapshot,
)

if TYPE_CHECKING:
    from weatherstation_nws import NWSClient

    from .astronomy.swpc import SWPCClient
    from .open_meteo.client import OpenMeteoClient
    from .snotel.client import AWDBClient


@dataclass(frozen=True, slots=True)
class SourceClients:
    """Optional pre-built client instances (for connection sharing or test injection)."""

    open_meteo: OpenMeteoClient | None = None
    nws: NWSClient | None = None
    awdb: AWDBClient | None = None
    swpc: SWPCClient | None = None


@dataclass(frozen=True, slots=True)
class SourceContext:
    """Immutable inputs provided to every source adapter during snapshot collection."""

    config: WeatherStationConfig
    now_utc: datetime
    generated_at_utc: str
    previous_snapshot: WeatherSnapshot | None = None
    clients: SourceClients = field(default_factory=SourceClients)


@dataclass(frozen=True, slots=True)
class CwopConditionsInput:
    """Canonical metric CWOP/MADIS surface readings passed to current-conditions resolution."""

    status: CwopStatus
    observed_at_utc: str | None = None
    temperature_c: float | None = None
    precip_1h_mm: float | None = None
    wind_speed_mps: float | None = None
    wind_gust_mps: float | None = None
    wind_direction_deg: float | None = None
    wind_direction_cardinal: str | None = None
    relative_humidity: float | None = None
    dew_point_c: float | None = None
    pressure_hpa: float | None = None


@dataclass(frozen=True, slots=True)
class SnotelConditionsInput:
    """Canonical metric SNOTEL readings passed to current-conditions resolution."""

    observed_at: datetime | None = None
    observed_at_utc: str | None = None
    temperature_c: float | None = None
    snow_depth_m: float | None = None
    precip_24h_mm: float | None = None
    temp_min_c: float | None = None
    temp_max_c: float | None = None
    precip_today_mm: float | None = None
    precip_yesterday_mm: float | None = None
    water_year_precip_mm: float | None = None


@dataclass(frozen=True, slots=True)
class OpenMeteoConditionsInput:
    """Canonical metric Open-Meteo current & daily-summary readings for conditions resolution."""

    observed_at_utc: str | None = None
    temperature_c: float | None = None
    apparent_temperature_c: float | None = None
    snow_depth_m: float | None = None
    precipitation_mm: float | None = None
    wind_speed_mps: float | None = None
    wind_gusts_mps: float | None = None
    wind_direction_deg: float | None = None
    relative_humidity: float | None = None
    dew_point_c: float | None = None
    wet_bulb_temperature_c: float | None = None
    freezing_level_height_m: float | None = None
    cloud_cover: float | None = None
    cloud_cover_low: float | None = None
    cloud_cover_mid: float | None = None
    cloud_cover_high: float | None = None
    shortwave_radiation: float | None = None
    direct_radiation: float | None = None
    direct_normal_irradiance: float | None = None
    uv_index: float | None = None
    uv_index_clear_sky: float | None = None
    weather_code: int | None = None
    weather_description: str | None = None
    yesterday_temp_min_c: float | None = None
    yesterday_temp_max_c: float | None = None
    yesterday_precip_mm: float | None = None
    yesterday_date_utc: str | None = None
    today_precip_mm: float | None = None


@dataclass(frozen=True, slots=True)
class SourceContribution:
    """Plain data payload returned by a source adapter for snapshot assembly."""

    open_meteo_hourly: list[HourlyForecastItem] | None = None
    open_meteo_daily: list[DailyForecastItem] | None = None
    air_quality: AirQualitySection | None = None
    nws_alerts: list[NWSAlertItem] | None = None
    nws_zones: dict[str, NWSZoneForecast] | None = None
    resolved_nws_alert_zones: list[str] | None = None
    resolved_nws_snow_zones: list[str] | None = None
    snowpack: SnowpackSection | None = None
    aurora: AuroraSection | None = None
    astronomy: AstronomySection | None = None
    resolved_elevation_m: int | None = None

    open_meteo_conditions: OpenMeteoConditionsInput | None = None
    cwop_conditions: CwopConditionsInput | None = None
    snotel_conditions: SnotelConditionsInput | None = None


def merge_contributions(contributions: Sequence[SourceContribution]) -> SourceContribution:
    """Merge non-None fields across adapter contributions (last non-None wins)."""
    merged: dict[str, Any] = {}
    for contrib in contributions:
        for f in fields(SourceContribution):
            val = getattr(contrib, f.name)
            if val is not None:
                merged[f.name] = val
    return SourceContribution(**merged)


@dataclass(frozen=True, slots=True)
class SourceResult:
    """Normalized outcome of running a single source adapter."""

    name: str
    status: SourceStatus
    contribution: SourceContribution = field(default_factory=SourceContribution)


class SourceAdapter(Protocol):
    """Contract implemented by every weather/astronomy data source."""

    name: str

    def is_enabled(self, ctx: SourceContext) -> bool:
        """Return True if this source should run for the given configuration."""
        ...

    async def fetch(self, ctx: SourceContext) -> SourceResult:
        """Fetch and normalize this source's data into a SourceResult."""
        ...

    def carryover(self, ctx: SourceContext, error: str) -> SourceResult | None:
        """Optionally reuse stale data from `ctx.previous_snapshot` on total failure."""
        ...


async def run_source(adapter: SourceAdapter, ctx: SourceContext) -> SourceResult:
    """Execute one adapter with uniform disabled checks, timeouts, isolation, and stale carryover."""
    if not adapter.is_enabled(ctx):
        return SourceResult(
            name=adapter.name,
            status=SourceStatus(status="disabled", fetched_at_utc=ctx.generated_at_utc),
        )

    timeout = ctx.config.sources.timeout_seconds
    try:
        return await asyncio.wait_for(adapter.fetch(ctx), timeout=timeout)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        err_msg = str(exc) or type(exc).__name__
        stale = adapter.carryover(ctx, err_msg)
        if stale is not None:
            return stale
        return SourceResult(
            name=adapter.name,
            status=SourceStatus(
                status="offline",
                fetched_at_utc=ctx.generated_at_utc,
                error=err_msg,
            ),
        )
