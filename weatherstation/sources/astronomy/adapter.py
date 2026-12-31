"""Source adapter for local astronomy (sun/moon/meteors) and optional NOAA SWPC aurora."""

from __future__ import annotations

from datetime import datetime, timedelta

from ...formatting import SourceStatus, round_opt, to_utc_iso
from ...schema import (
    AstronomySection,
    AuroraSection,
    DarknessWindowItem,
    GeomagneticAlertItem,
    KpForecastItem,
    LunarTimesItem,
    MeteorShowerItem,
    OvationSummaryItem,
    SolarWindItem,
    SunMoonItem,
)
from ...http import per_attempt_timeout
from ..base import SourceContext, SourceContribution, SourceResult
from . import build_local_astronomy
from .models import AstronomySnapshot, DarknessWindow
from .swpc import SWPCClient


def _kp_point_in_darkness(
    pt_time: datetime,
    windows: tuple[DarknessWindow, ...],
) -> bool | None:
    if not windows:
        return None
    pt_end = pt_time + timedelta(hours=3)
    return any(pt_time < win.end and pt_end > win.start for win in windows)


def _convert_darkness_window(win: DarknessWindow | None) -> DarknessWindowItem | None:
    if win is None:
        return None
    return DarknessWindowItem(
        start_utc=to_utc_iso(win.start) or "",
        end_utc=to_utc_iso(win.end) or "",
        kind=win.kind,
        local_date=win.local_date.isoformat() if win.local_date is not None else None,
        moon_illumination_pct=round_opt(win.moon_illumination_pct, 1),
        moon_up_fraction=win.moon_up_fraction,
    )


def convert_astronomy(
    snapshot: AstronomySnapshot,
) -> tuple[AuroraSection | None, AstronomySection]:
    darkness_windows = snapshot.upcoming_darkness_windows
    if not darkness_windows and snapshot.sun_moon.darkness_window is not None:
        darkness_windows = (snapshot.sun_moon.darkness_window,)

    aurora_section: AuroraSection | None = None
    if snapshot.aurora is not None:
        au = snapshot.aurora
        aurora_section = AuroraSection(
            fetched_at_utc=to_utc_iso(au.fetched_at) or "",
            observed_kp=round_opt(au.observed_kp, 2),
            observed_kp_time_utc=to_utc_iso(au.observed_kp_time),
            current_g_scale=au.current_g_scale,
            current_g_text=au.current_g_text,
            forecast_g_scale_max=au.forecast_g_scale_max,
            forecast_kp_max=round_opt(au.forecast_kp_max, 2),
            kp_forecast=[
                KpForecastItem(
                    time_utc=to_utc_iso(pt.time) or "",
                    kp=round_opt(pt.kp, 2) or 0.0,
                    status=pt.status,
                    noaa_scale=pt.noaa_scale,
                    in_darkness=_kp_point_in_darkness(pt.time, darkness_windows),
                )
                for pt in au.kp_forecast
            ],
            active_alerts=[
                GeomagneticAlertItem(
                    product_id=alert.product_id,
                    issue_time_utc=to_utc_iso(alert.issue_time) or "",
                    headline=alert.headline,
                    message=alert.message,
                    valid_from_utc=to_utc_iso(alert.valid_from),
                    valid_to_utc=to_utc_iso(alert.valid_to),
                    kind=alert.kind,
                    g_scale=alert.g_scale,
                    daily_g_scale={day.isoformat(): level for day, level in alert.daily_g_scale},
                )
                for alert in au.active_alerts
            ],
            ovation=(
                OvationSummaryItem(
                    site_lon_360=au.ovation.site_lon_360,
                    site_lat=au.ovation.site_lat,
                    observation_time_utc=to_utc_iso(au.ovation.observation_time),
                    forecast_time_utc=to_utc_iso(au.ovation.forecast_time),
                    overhead_probability=au.ovation.overhead_probability,
                    north_horizon_max_probability=au.ovation.north_horizon_max_probability,
                )
                if au.ovation is not None
                else None
            ),
            solar_wind=(
                SolarWindItem(
                    observed_at_utc=to_utc_iso(au.solar_wind.observed_at),
                    bz_gsm_nt=round_opt(au.solar_wind.bz_gsm_nt, 2),
                    bt_nt=round_opt(au.solar_wind.bt_nt, 2),
                    speed_kms=round_opt(au.solar_wind.speed_kms, 1),
                    density_p_cm3=round_opt(au.solar_wind.density_p_cm3, 2),
                    source=au.solar_wind.source,
                )
                if au.solar_wind is not None
                else None
            ),
            feed_errors=dict(sorted(au.feed_errors.items())),
        )

    sm = snapshot.sun_moon
    sun_moon_item = SunMoonItem(
        local_date=sm.local_date.isoformat(),
        timezone_name=sm.timezone_name,
        sunrise_utc=to_utc_iso(sm.sunrise),
        sunset_utc=to_utc_iso(sm.sunset),
        civil_dawn_utc=to_utc_iso(sm.civil_dawn),
        civil_dusk_utc=to_utc_iso(sm.civil_dusk),
        nautical_dawn_utc=to_utc_iso(sm.nautical_dawn),
        nautical_dusk_utc=to_utc_iso(sm.nautical_dusk),
        astronomical_dawn_utc=to_utc_iso(sm.astronomical_dawn),
        astronomical_dusk_utc=to_utc_iso(sm.astronomical_dusk),
        darkness_window=_convert_darkness_window(sm.darkness_window),
        moonrise_utc=to_utc_iso(sm.moonrise),
        moonset_utc=to_utc_iso(sm.moonset),
        moon_phase_days=round_opt(sm.moon_phase_days, 2) or 0.0,
        moon_phase_name=sm.moon_phase_name,
        moon_illumination_pct=round_opt(sm.moon_illumination_pct, 1) or 0.0,
    )

    showers = [
        MeteorShowerItem(
            code=s.code,
            name=s.name,
            active_start=s.active_start.isoformat(),
            active_end=s.active_end.isoformat(),
            peak_date=s.peak_date.isoformat(),
            peak_utc=to_utc_iso(s.peak_utc),
            peak_duration_hours=round_opt(s.peak_duration_hours, 1) or 24.0,
            peak_overlaps_darkness=s.peak_overlaps_darkness,
            peak_darkness_window=_convert_darkness_window(s.peak_darkness_window),
            peak_occurs_in_darkness=s.peak_occurs_in_darkness,
            zhr=s.zhr,
            status=s.status,
            days_to_peak=s.days_to_peak,
            moon_illumination_pct=round_opt(s.moon_illumination_pct, 1) or 0.0,
            moon_interference=s.moon_interference,
            viewing_note=s.viewing_note,
            details_url=s.details_url,
        )
        for s in snapshot.meteor_showers
    ]

    upcoming_darkness_items = [
        item for win in darkness_windows if (item := _convert_darkness_window(win)) is not None
    ]
    upcoming_lunar_items = [
        LunarTimesItem(
            local_date=lt.local_date.isoformat(),
            moonrise_utc=to_utc_iso(lt.moonrise),
            moonset_utc=to_utc_iso(lt.moonset),
        )
        for lt in snapshot.upcoming_lunar_times
    ]

    return aurora_section, AstronomySection(
        sun_moon=sun_moon_item,
        upcoming_darkness_windows=upcoming_darkness_items,
        upcoming_lunar_times=upcoming_lunar_items,
        meteor_showers=showers,
    )


class AstronomySourceAdapter:
    """Adapter computing local sun/moon/meteor windows and optionally fetching SWPC aurora."""

    name = "astronomy"

    def is_enabled(self, ctx: SourceContext) -> bool:
        return ctx.config.sources.astronomy.enabled

    async def fetch(self, ctx: SourceContext) -> SourceResult:
        site = ctx.config.site
        astro_cfg = ctx.config.sources.astronomy
        elevation = site.elevation if site.elevation is not None else 0.0

        local_snapshot, catalog_error = await build_local_astronomy(
            site.latitude,
            site.longitude,
            elevation=elevation,
            tz_name=site.timezone,
            now=ctx.now_utc,
            meteor_cache_path=astro_cfg.meteor_cache_path,
        )

        swpc_error: str | None = None
        aurora_raw = None
        if astro_cfg.aurora:
            try:
                if ctx.clients.swpc is not None:
                    aurora_raw = await ctx.clients.swpc.get_aurora_snapshot(
                        site.latitude,
                        site.longitude,
                        now=ctx.now_utc,
                        include_ovation=astro_cfg.include_ovation,
                        include_solar_wind=astro_cfg.include_solar_wind,
                    )
                else:
                    async with SWPCClient(
                        timeout=per_attempt_timeout(ctx.config.sources.timeout_seconds)
                    ) as owned:
                        aurora_raw = await owned.get_aurora_snapshot(
                            site.latitude,
                            site.longitude,
                            now=ctx.now_utc,
                            include_ovation=astro_cfg.include_ovation,
                            include_solar_wind=astro_cfg.include_solar_wind,
                        )
            except BaseException as exc:
                swpc_error = str(exc) or type(exc).__name__

        snapshot = AstronomySnapshot(
            fetched_at=local_snapshot.fetched_at,
            sun_moon=local_snapshot.sun_moon,
            aurora=aurora_raw,
            meteor_showers=local_snapshot.meteor_showers,
            upcoming_darkness_windows=local_snapshot.upcoming_darkness_windows,
            upcoming_lunar_times=local_snapshot.upcoming_lunar_times,
        )

        aurora_section, astronomy_section = convert_astronomy(snapshot)
        sub: dict[str, SourceStatus] = {}
        errors: list[str] = []

        if catalog_error is not None:
            errors.append(f"meteor_catalog: {catalog_error}")
            sub["meteor_catalog"] = SourceStatus(
                status="degraded",
                fetched_at_utc=ctx.generated_at_utc,
                error=catalog_error,
            )

        if not astro_cfg.aurora:
            sub["aurora"] = SourceStatus(status="disabled", fetched_at_utc=ctx.generated_at_utc)
        elif swpc_error is not None:
            errors.append(f"swpc: {swpc_error}")
            prev = ctx.previous_snapshot
            if prev is not None and prev.aurora is not None:
                aurora_section = prev.aurora
                sub["swpc"] = SourceStatus(
                    status="stale",
                    fetched_at_utc=ctx.generated_at_utc,
                    data_timestamp_utc=prev.aurora.fetched_at_utc,
                    error=swpc_error,
                )
            else:
                sub["swpc"] = SourceStatus(
                    status="offline",
                    fetched_at_utc=ctx.generated_at_utc,
                    error=swpc_error,
                )

        feed_errors = snapshot.aurora.feed_errors if snapshot.aurora is not None else {}
        for feed_name, err_msg in sorted(feed_errors.items()):
            errors.append(f"{feed_name}: {err_msg}")
            sub[feed_name] = SourceStatus(
                status="offline",
                fetched_at_utc=ctx.generated_at_utc,
                error=err_msg,
            )

        data_ts = (
            to_utc_iso(snapshot.aurora.observed_kp_time or snapshot.fetched_at)
            if snapshot.aurora is not None
            else ctx.generated_at_utc
        )
        return SourceResult(
            name=self.name,
            status=SourceStatus(
                status="degraded" if errors else "ok",
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=data_ts,
                error="; ".join(errors) if errors else None,
                sub_sources=dict(sorted(sub.items())),
            ),
            contribution=SourceContribution(
                aurora=aurora_section,
                astronomy=astronomy_section,
            ),
        )

    def carryover(self, ctx: SourceContext, error: str) -> SourceResult | None:
        prev = ctx.previous_snapshot
        if prev is None or (prev.astronomy is None and prev.aurora is None):
            return None
        prev_status = prev.source_status.get(self.name)
        return SourceResult(
            name=self.name,
            status=SourceStatus(
                status="stale",
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=prev_status.data_timestamp_utc if prev_status else None,
                error=error,
            ),
            contribution=SourceContribution(
                aurora=prev.aurora,
                astronomy=prev.astronomy,
            ),
        )
