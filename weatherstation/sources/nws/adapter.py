"""Source adapters wrapping standalone `weatherstation_nws.NWSClient` for NWS zones and CWOP."""

from __future__ import annotations

from weatherstation_nws import NWSClient

from ...formatting import SourceStatus, StatusLevel, to_utc_iso
from ...http import per_attempt_timeout
from ..base import CwopConditionsInput, SourceContext, SourceContribution, SourceResult
from .cwop import SurfaceObservation, fetch_cwop_observation
from .fusion import fetch_nws_fusion


def _to_cwop_conditions(obs: SurfaceObservation) -> CwopConditionsInput:
    return CwopConditionsInput(
        status=obs.status,
        observed_at_utc=to_utc_iso(obs.observed_at),
        temperature_c=obs.temperature.c if obs.temperature is not None else None,
        precip_1h_mm=obs.precip_1h.mm if obs.precip_1h is not None else None,
        wind_speed_mps=obs.wind_speed.mps if obs.wind_speed is not None else None,
        wind_gust_mps=obs.wind_gust.mps if obs.wind_gust is not None else None,
        wind_direction_deg=obs.wind_direction,
        wind_direction_cardinal=obs.wind_direction_cardinal,
        relative_humidity=obs.relative_humidity,
        dew_point_c=obs.dewpoint.c if obs.dewpoint is not None else None,
        pressure_hpa=obs.pressure.hpa if obs.pressure is not None else None,
    )


class NWSSourceAdapter:
    """Adapter fetching NWS active alerts and zone forecasts via standalone `weatherstation_nws`."""

    name = "nws"

    def is_enabled(self, ctx: SourceContext) -> bool:
        return ctx.config.sources.nws.is_enabled

    async def fetch(self, ctx: SourceContext) -> SourceResult:
        nws_cfg = ctx.config.sources.nws
        user_agent = nws_cfg.user_agent or ctx.config.sources.user_agent
        if ctx.clients.nws is None and not user_agent:
            return SourceResult(
                name=self.name,
                status=SourceStatus(
                    status="disabled",
                    fetched_at_utc=ctx.generated_at_utc,
                    error="sources.user_agent (or sources.nws.user_agent) is not configured",
                ),
            )

        async def _run(client: NWSClient) -> SourceResult:
            alert_zones = nws_cfg.alert_zones
            snow_zones = nws_cfg.snow_zones
            if not alert_zones and not snow_zones:
                point = await client.get_point(ctx.config.site.latitude, ctx.config.site.longitude)
                zone_id = point.forecast_zone_id
                if not zone_id:
                    raise ValueError(
                        f"NWS /points/{ctx.config.site.latitude},{ctx.config.site.longitude} "
                        "did not return a forecastZone"
                    )
                alert_zones = (zone_id,)
                snow_zones = (zone_id,)

            fusion = await fetch_nws_fusion(
                client,
                alert_zones=alert_zones,
                snow_zones=snow_zones,
                snow_level_threshold_m=float(nws_cfg.snow_level_threshold_m),
                now=ctx.now_utc,
            )
            if fusion.status.status == "offline":
                stale = self.carryover(ctx, fusion.status.error or "NWS offline", sub_sources=fusion.status.sub_sources)
                if stale is not None:
                    return stale
            return SourceResult(
                name=self.name,
                status=fusion.status,
                contribution=SourceContribution(
                    nws_alerts=list(fusion.alerts),
                    nws_zones=dict(fusion.zone_forecasts),
                    resolved_nws_alert_zones=list(alert_zones),
                    resolved_nws_snow_zones=list(snow_zones),
                ),
            )

        if ctx.clients.nws is not None:
            return await _run(ctx.clients.nws)

        assert user_agent is not None
        timeout = per_attempt_timeout(ctx.config.sources.timeout_seconds)
        async with NWSClient(user_agent, timeout=timeout) as owned:
            return await _run(owned)

    def carryover(
        self,
        ctx: SourceContext,
        error: str,
        *,
        sub_sources: dict[str, SourceStatus] | None = None,
    ) -> SourceResult | None:
        prev = ctx.previous_snapshot
        if prev is None or not (prev.alerts.nws or prev.forecast.nws_zones):
            return None
        prev_status = prev.source_status.get(self.name)
        return SourceResult(
            name=self.name,
            status=SourceStatus(
                status="stale",
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=prev_status.data_timestamp_utc if prev_status else None,
                error=error,
                sub_sources=sub_sources or {},
            ),
            contribution=SourceContribution(
                nws_alerts=list(prev.alerts.nws),
                nws_zones=dict(prev.forecast.nws_zones),
            ),
        )


class CWOPSourceAdapter:
    """Adapter fetching CWOP/MADIS surface observations via standalone `weatherstation_nws`."""

    name = "cwop"

    def is_enabled(self, ctx: SourceContext) -> bool:
        return ctx.config.sources.cwop.enabled

    async def fetch(self, ctx: SourceContext) -> SourceResult:
        cwop_cfg = ctx.config.sources.cwop
        station_id = cwop_cfg.effective_station_id
        assert station_id is not None

        user_agent = ctx.config.sources.effective_user_agent
        if ctx.clients.nws is None and not user_agent:
            return SourceResult(
                name=self.name,
                status=SourceStatus(
                    status="disabled",
                    fetched_at_utc=ctx.generated_at_utc,
                    error="sources.user_agent (or sources.nws.user_agent) is not configured",
                ),
            )

        async def _run(client: NWSClient) -> SourceResult:
            obs = await fetch_cwop_observation(
                client,
                station_id,
                stale_after_minutes=cwop_cfg.stale_after_minutes,
                now=ctx.now_utc,
            )
            level: StatusLevel = (
                "ok" if obs.status == "active" else ("stale" if obs.status == "stale" else "offline")
            )
            return SourceResult(
                name=self.name,
                status=SourceStatus(
                    status=level,
                    fetched_at_utc=ctx.generated_at_utc,
                    data_timestamp_utc=to_utc_iso(obs.observed_at),
                    error=obs.detail,
                ),
                contribution=SourceContribution(cwop_conditions=_to_cwop_conditions(obs)),
            )

        if ctx.clients.nws is not None:
            return await _run(ctx.clients.nws)

        assert user_agent is not None
        timeout = per_attempt_timeout(ctx.config.sources.timeout_seconds)
        async with NWSClient(user_agent, timeout=timeout) as owned:
            return await _run(owned)

    def carryover(self, ctx: SourceContext, error: str) -> SourceResult | None:
        # Surface telemetry is never carried over stale into current conditions.
        return None
