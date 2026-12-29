"""Uniform source adapter protocol and resilient runner for WeatherStation."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from ..config import WeatherStationConfig
from ..formatting import SourceStatus
from ..schema import (
    AirQualitySection,
    AstronomySection,
    AuroraSection,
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
    from .nws.cwop import SurfaceObservation
    from .open_meteo.client import OpenMeteoClient
    from .open_meteo.models import ForecastResponse
    from .snotel.client import AWDBClient
    from .snotel.summary import SnotelSummary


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

    raw_open_meteo: ForecastResponse | None = None
    raw_cwop: SurfaceObservation | None = None
    raw_snotel: SnotelSummary | None = None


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
