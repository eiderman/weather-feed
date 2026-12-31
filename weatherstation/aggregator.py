"""Thin, concurrent, partial-failure-resilient WeatherSnapshot aggregator over SourceAdapters."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from contextlib import AsyncExitStack
from datetime import datetime

from weatherstation_nws import NWSClient
from weatherstation_units import CANONICAL_METRIC_UNITS

from .alerts import evaluate_synthetic_alerts
from .config import WeatherStationConfig
from .formatting import to_utc_iso, utc_now
from .http import per_attempt_timeout
from .resolve import resolve_current_conditions
from .schema import (
    AlertsSection,
    AuroraVisibilityThresholds,
    ForecastSection,
    LocationInfo,
    SnapshotMeta,
    WeatherSnapshot,
)
from .sources import (
    SourceAdapter,
    SourceClients,
    SourceContext,
    default_adapters,
    merge_contributions,
    run_source,
)
from .sources.snotel import Duration, build_snowpack_history

logger = logging.getLogger(__name__)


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

    active_adapters = tuple(adapters) if adapters is not None else default_adapters()
    base_clients = clients or SourceClients()

    async with AsyncExitStack() as stack:
        # Share one standalone NWSClient (HTTP pool + TTLCache) across NWS and CWOP when both run.
        shared_nws = base_clients.nws
        nws_ua = config.sources.nws.user_agent or config.sources.user_agent
        if (
            shared_nws is None
            and nws_ua
            and (config.sources.nws.is_enabled or config.sources.cwop.enabled)
        ):
            shared_nws = await stack.enter_async_context(
                NWSClient(
                    nws_ua,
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
    merged = merge_contributions([res.contribution for res in results])

    current = resolve_current_conditions(
        config,
        cwop=merged.cwop_conditions,
        snotel=merged.snotel_conditions,
        open_meteo=merged.open_meteo_conditions,
        now_utc=now_utc,
        previous_current=previous_snapshot.current if previous_snapshot is not None else None,
    )

    nws_alerts = merged.nws_alerts or []
    forecast = ForecastSection(
        primary_source="open_meteo",
        nws_zones=merged.nws_zones or {},
        open_meteo_hourly=merged.open_meteo_hourly or [],
        open_meteo_daily=merged.open_meteo_daily or [],
    )
    snowpack = merged.snowpack
    snotel_cfg = config.sources.snotel
    if (
        snowpack is not None
        and snotel_cfg.enabled
        and snotel_cfg.publish_history
        and snotel_cfg.db_path is not None
        and snotel_cfg.db_path.exists()
        and snotel_cfg.triplet is not None
    ):
        try:
            db_duration = Duration.HOURLY if snotel_cfg.duration == "hourly" else Duration.DAILY
            history = await build_snowpack_history(
                snotel_cfg.db_path,
                snotel_cfg.triplet,
                duration=db_duration,
                baseline_years=snotel_cfg.history_baseline_years,
                daily_forecast=forecast.open_meteo_daily,
                generated_at_utc=generated_at_utc,
            )
            if history is not None and history.trajectory is not None:
                snowpack = snowpack.model_copy(update={"outlook": history.trajectory.outlook})
        except Exception:
            logger.warning(
                "Could not compute snowpack outlook for %s from %s; continuing without outlook.",
                config.site.slug,
                snotel_cfg.db_path,
                exc_info=True,
            )
    alert_thresholds = config.alerts.for_latitude(config.site.latitude)
    aurora = merged.aurora
    if aurora is not None:
        aurora = aurora.model_copy(
            update={
                "visibility_thresholds": AuroraVisibilityThresholds(
                    kp_min=alert_thresholds.aurora_kp_min,
                    kp_prime_min=alert_thresholds.aurora_prime_kp_min,
                    g_scale_min=alert_thresholds.aurora_g_scale_min,
                    g_scale_prime_min=alert_thresholds.aurora_prime_g_scale_min,
                )
            }
        )
    synthetic_alerts = evaluate_synthetic_alerts(
        current=current,
        forecast=forecast,
        nws_alerts=nws_alerts,
        air_quality=merged.air_quality,
        aurora=aurora,
        astronomy=merged.astronomy,
        generated_at_utc=generated_at_utc,
        now_utc=now_utc,
        thresholds=alert_thresholds,
    )

    resolved_elevation_m = (
        config.site.elevation_m if config.site.elevation_m is not None else merged.resolved_elevation_m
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
                merged.resolved_nws_alert_zones
                if merged.resolved_nws_alert_zones is not None
                else list(config.sources.nws.alert_zones)
            ),
            nws_snow_zones=(
                merged.resolved_nws_snow_zones
                if merged.resolved_nws_snow_zones is not None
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
        air_quality=merged.air_quality,
        aurora=aurora,
        astronomy=merged.astronomy,
        mountain_pass=None,
    )
