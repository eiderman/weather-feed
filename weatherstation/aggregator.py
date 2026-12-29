"""Thin, concurrent, partial-failure-resilient WeatherSnapshot aggregator over SourceAdapters."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from weatherstation_nws import NWSClient
from weatherstation_units import CANONICAL_METRIC_UNITS

from .alerts import evaluate_synthetic_alerts
from .config import WeatherStationConfig
from .formatting import to_utc_iso, utc_now
from .http import per_attempt_timeout
from .resolve import resolve_current_conditions
from .schema import (
    AirQualitySection,
    AlertsSection,
    AstronomySection,
    AuroraSection,
    DailyForecastItem,
    ForecastSection,
    HourlyForecastItem,
    LocationInfo,
    NWSAlertItem,
    NWSZoneForecast,
    SnapshotMeta,
    SnowpackSection,
    WeatherSnapshot,
)
from .sources import SourceAdapter, SourceClients, SourceContext, default_adapters, run_source


async def build_weather_snapshot(
    config: WeatherStationConfig,
    *,
    previous_snapshot: WeatherSnapshot | None = None,
    clients: SourceClients | None = None,
    adapters: Sequence[SourceAdapter] | None = None,
    now: datetime | None = None,
) -> WeatherSnapshot:
    """Concurrently run enabled source adapters and assemble a deterministic WeatherSnapshot."""
    now_utc = utc_now(now)
    generated_at_utc = to_utc_iso(now_utc) or ""
    site_tz = ZoneInfo(config.site.timezone)
    today_local = now_utc.astimezone(site_tz).date()
    yesterday_local = today_local - timedelta(days=1)

    active_adapters = tuple(adapters) if adapters is not None else default_adapters()
    base_clients = clients or SourceClients()

    async with AsyncExitStack() as stack:
        # Share one standalone NWSClient (HTTP pool + TTLCache) across NWS and CWOP when both run.
        shared_nws = base_clients.nws
        if (
            shared_nws is None
            and config.sources.nws.user_agent
            and (config.sources.nws.is_enabled or config.sources.cwop.enabled)
        ):
            shared_nws = await stack.enter_async_context(
                NWSClient(
                    config.sources.nws.user_agent,
                    timeout=per_attempt_timeout(config.sources.timeout_seconds),
                )
            )

        effective_clients = SourceClients(
            open_meteo=base_clients.open_meteo,
            nws=shared_nws,
            awdb=base_clients.awdb,
            swpc=base_clients.swpc,
        )
        ctx = SourceContext(
            config=config,
            now_utc=now_utc,
            generated_at_utc=generated_at_utc,
            previous_snapshot=previous_snapshot,
            clients=effective_clients,
        )
        results = await asyncio.gather(*(run_source(adapter, ctx) for adapter in active_adapters))

    source_status = dict(sorted((res.name, res.status) for res in results))

    open_meteo_hourly: list[HourlyForecastItem] = []
    open_meteo_daily: list[DailyForecastItem] = []
    air_quality: AirQualitySection | None = None
    nws_alerts: list[NWSAlertItem] = []
    nws_zones: dict[str, NWSZoneForecast] = {}
    resolved_nws_alert_zones: list[str] | None = None
    resolved_nws_snow_zones: list[str] | None = None
    snowpack: SnowpackSection | None = None
    aurora: AuroraSection | None = None
    astronomy: AstronomySection | None = None
    resolved_om_elevation_m: int | None = None

    raw_open_meteo = None
    raw_cwop = None
    raw_snotel = None

    for res in results:
        c = res.contribution
        if c.open_meteo_hourly is not None:
            open_meteo_hourly = c.open_meteo_hourly
        if c.open_meteo_daily is not None:
            open_meteo_daily = c.open_meteo_daily
        if c.air_quality is not None:
            air_quality = c.air_quality
        if c.nws_alerts is not None:
            nws_alerts = c.nws_alerts
        if c.nws_zones is not None:
            nws_zones = c.nws_zones
        if c.resolved_nws_alert_zones is not None:
            resolved_nws_alert_zones = c.resolved_nws_alert_zones
        if c.resolved_nws_snow_zones is not None:
            resolved_nws_snow_zones = c.resolved_nws_snow_zones
        if c.snowpack is not None:
            snowpack = c.snowpack
        if c.aurora is not None:
            aurora = c.aurora
        if c.astronomy is not None:
            astronomy = c.astronomy
        if c.resolved_elevation_m is not None:
            resolved_om_elevation_m = c.resolved_elevation_m
        if c.raw_open_meteo is not None:
            raw_open_meteo = c.raw_open_meteo
        if c.raw_cwop is not None:
            raw_cwop = c.raw_cwop
        if c.raw_snotel is not None:
            raw_snotel = c.raw_snotel

    current = resolve_current_conditions(
        config,
        cwop=raw_cwop,
        snotel=raw_snotel,
        open_meteo=raw_open_meteo,
        today_local=today_local,
        yesterday_local=yesterday_local,
        site_tz=site_tz,
        now_utc=now_utc,
    )
    if (
        current.temperature.value is None
        and previous_snapshot is not None
        and previous_snapshot.current.temperature.value is not None
    ):
        current = previous_snapshot.current

    forecast = ForecastSection(
        primary_source="open_meteo",
        nws_zones=nws_zones,
        open_meteo_hourly=open_meteo_hourly,
        open_meteo_daily=open_meteo_daily,
    )
    synthetic_alerts = evaluate_synthetic_alerts(
        current=current,
        forecast=forecast,
        nws_alerts=nws_alerts,
        air_quality=air_quality,
        aurora=aurora,
        astronomy=astronomy,
        generated_at_utc=generated_at_utc,
        now_utc=now_utc,
        thresholds=config.alerts,
    )

    resolved_elevation_m = (
        config.site.elevation_m if config.site.elevation_m is not None else resolved_om_elevation_m
    )

    return WeatherSnapshot(
        units=dict(CANONICAL_METRIC_UNITS),
        meta=SnapshotMeta(
            generated_at_utc=generated_at_utc,
            cadence_minutes=config.publish.cadence_minutes,
        ),
        location=LocationInfo(
            name=config.site.name,
            latitude=config.site.latitude,
            longitude=config.site.longitude,
            elevation=resolved_elevation_m,
            timezone=config.site.timezone,
            nws_alert_zones=(
                resolved_nws_alert_zones
                if resolved_nws_alert_zones is not None
                else list(config.sources.nws.alert_zones)
            ),
            nws_snow_zones=(
                resolved_nws_snow_zones
                if resolved_nws_snow_zones is not None
                else list(config.sources.nws.snow_zones)
            ),
            snotel_triplet=config.sources.snotel.triplet,
            cwop_station_id=config.sources.cwop.station_id,
            madis_station_id=config.sources.cwop.madis_station_id,
        ),
        source_status=source_status,
        alerts=AlertsSection(nws=nws_alerts, synthetic=synthetic_alerts),
        current=current,
        forecast=forecast,
        snowpack=snowpack,
        air_quality=air_quality,
        aurora=aurora,
        astronomy=astronomy,
        mountain_pass=None,
    )
