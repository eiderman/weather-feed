"""Pure, deterministic synthetic alerts engine over WeatherSnapshot sections."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import SiteConfig
from .formatting import round_opt
from .schema import (
    AirQualitySection,
    AstronomySection,
    AuroraSection,
    CurrentConditions,
    DarknessWindowItem,
    ForecastSection,
    HourlyForecastItem,
    SnowpackSection,
    SyntheticAlert,
    SyntheticAlertSeverity,
    WeatherSnapshot,
)

_SEVERITY_RANK: dict[SyntheticAlertSeverity, int] = {
    "prime": 0,
    "watch": 1,
    "advisory": 2,
    "info": 3,
}

_GEOMAGNETIC_ALERT_KEYWORDS: tuple[str, ...] = (
    "G1",
    "G2",
    "G3",
    "G4",
    "G5",
    "GEOMAGNETIC",
    "WATCH",
    "WARNING",
)


@dataclass(frozen=True, slots=True)
class AlertThresholds:
    """Centralized thresholds for all synthetic alert rules (canonical metric units)."""

    # Night-sky alert lookahead (matches 48h hourly Open-Meteo cloud cover window)
    night_alert_max_nights: int = 2

    # 1. Aurora Viewing Opportunity
    aurora_kp_min: float = 5.0
    aurora_ovation_overhead_min: int = 15
    aurora_ovation_north_min: int = 35
    aurora_g_scale_min: int = 1
    aurora_bz_max_nt: float = -7.0
    aurora_max_cloud_cover_pct: float = 40.0
    aurora_prime_max_cloud_cover_pct: float = 20.0
    aurora_prime_max_moon_pct: float = 50.0
    aurora_prime_kp_min: float = 6.0
    aurora_prime_ovation_overhead_min: int = 30
    aurora_prime_ovation_north_min: int = 55
    aurora_prime_g_scale_min: int = 2
    aurora_prime_bz_max_nt: float = -10.0

    # 2. Meteor Shower Viewing Opportunity
    meteor_min_zhr: int = 20
    meteor_fallback_peak_window_days: int = 2
    meteor_max_cloud_cover_pct: float = 35.0
    meteor_max_moon_pct: float = 50.0
    meteor_prime_min_zhr: int = 60
    meteor_prime_max_cloud_cover_pct: float = 20.0
    meteor_prime_max_moon_pct: float = 25.0

    # 3. High-Elevation Solar / Heat Stress (°C, UV index)
    heat_apparent_temp_c: float = 32.2  # 90°F
    heat_temp_with_uv_c: float = 25.6  # 78°F
    heat_uv_index_min: float = 8.0
    heat_watch_apparent_temp_c: float = 37.8  # 100°F
    heat_watch_temp_with_uv_c: float = 32.2  # 90°F
    heat_watch_uv_index_min: float = 10.0

    # 4. Snow Level / Accumulation (mm, NWS periods)
    snow_min_24h_mm: float = 25.4  # 1 inch
    snow_watch_24h_mm: float = 152.4  # 6 inches
    snow_watch_combined_24h_mm: float = 101.6  # 4 inches when NWS snow-level also triggers
    snow_nws_max_periods: int = 4  # ~48h near-term NWS zone periods

    # 5. Wildfire Smoke / Air Quality (US AQI, µg/m³)
    aq_us_aqi_min: float = 101.0
    aq_pm2_5_min_ugm3: float = 35.5
    aq_watch_us_aqi_min: float = 151.0
    aq_watch_pm2_5_min_ugm3: float = 55.5


DEFAULT_ALERT_THRESHOLDS = AlertThresholds()


def _parse_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _intervals_overlap(start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime) -> bool:
    return start_a < end_b and end_a > start_b


def _nighttime_cloud_cover(
    hourly: Sequence[HourlyForecastItem],
    darkness: DarknessWindowItem,
    current: CurrentConditions,
    now_utc: datetime,
) -> float | None:
    """Return mean Open-Meteo cloud cover (%) during tonight's darkness window."""
    dark_start = _parse_utc(darkness.start_utc)
    dark_end = _parse_utc(darkness.end_utc)
    if dark_start is None or dark_end is None or dark_end <= dark_start:
        return None

    samples: list[float] = []
    for pt in hourly:
        if pt.cloud_cover is None:
            continue
        pt_time = _parse_utc(pt.time_utc)
        if pt_time is not None and dark_start <= pt_time <= dark_end:
            samples.append(pt.cloud_cover)

    if samples:
        return round_opt(sum(samples) / len(samples), 1)

    if dark_start <= now_utc <= dark_end and current.cloud_cover is not None:
        return round_opt(current.cloud_cover, 1)

    return None


def _candidate_darkness_windows(
    astronomy: AstronomySection,
    *,
    max_nights: int,
) -> list[DarknessWindowItem]:
    """Return up to max_nights darkness windows (tonight first, then tomorrow night)."""
    if astronomy.upcoming_darkness_windows:
        return list(astronomy.upcoming_darkness_windows[:max_nights])
    if astronomy.sun_moon is not None and astronomy.sun_moon.darkness_window is not None:
        return [astronomy.sun_moon.darkness_window]
    return []


def _evaluate_aurora_for_window(
    *,
    aurora: AuroraSection,
    darkness: DarknessWindowItem,
    moon_pct: float,
    forecast: ForecastSection,
    current: CurrentConditions,
    now_utc: datetime,
    thresholds: AlertThresholds,
) -> SyntheticAlert | None:
    dark_start = _parse_utc(darkness.start_utc)
    dark_end = _parse_utc(darkness.end_utc)
    if dark_start is None or dark_end is None or dark_end <= dark_start or dark_end <= now_utc:
        return None

    is_currently_dark = dark_start <= now_utc <= dark_end
    triggers: list[str] = []
    strong_activity = False

    best_kp: float | None = None
    best_g_scale: int | None = None
    overhead_prob: int | None = None
    north_prob: int | None = None
    bz_nt: float | None = None

    # Real-time activity only counts for viewing when it is currently dark.
    if is_currently_dark:
        if aurora.observed_kp is not None and aurora.observed_kp >= thresholds.aurora_kp_min:
            best_kp = aurora.observed_kp
            triggers.append(f"observed Kp {aurora.observed_kp:.1f}")
            if aurora.observed_kp >= thresholds.aurora_prime_kp_min:
                strong_activity = True

        if aurora.current_g_scale is not None and aurora.current_g_scale >= thresholds.aurora_g_scale_min:
            best_g_scale = aurora.current_g_scale
            triggers.append(f"G{aurora.current_g_scale} geomagnetic storm")
            if aurora.current_g_scale >= thresholds.aurora_prime_g_scale_min:
                strong_activity = True

        if aurora.ovation is not None:
            ov = aurora.ovation
            if ov.overhead_probability is not None and ov.overhead_probability >= thresholds.aurora_ovation_overhead_min:
                overhead_prob = ov.overhead_probability
                triggers.append(f"OVATION overhead {ov.overhead_probability}%")
                if ov.overhead_probability >= thresholds.aurora_prime_ovation_overhead_min:
                    strong_activity = True
            if (
                ov.north_horizon_max_probability is not None
                and ov.north_horizon_max_probability >= thresholds.aurora_ovation_north_min
            ):
                north_prob = ov.north_horizon_max_probability
                triggers.append(f"OVATION north horizon {ov.north_horizon_max_probability}%")
                if ov.north_horizon_max_probability >= thresholds.aurora_prime_ovation_north_min:
                    strong_activity = True

        if aurora.solar_wind is not None and aurora.solar_wind.bz_gsm_nt is not None:
            bz = aurora.solar_wind.bz_gsm_nt
            if bz <= thresholds.aurora_bz_max_nt:
                bz_nt = bz
                triggers.append(f"southward IMF Bz {bz:.1f} nT")
                if bz <= thresholds.aurora_prime_bz_max_nt:
                    strong_activity = True

    # Forecasted Kp points (3-hour intervals) overlapping this darkness window.
    forecast_dark_kps: list[float] = []
    for pt in aurora.kp_forecast:
        pt_start = _parse_utc(pt.time_utc)
        if pt_start is None:
            continue
        pt_end = pt_start + timedelta(hours=3)
        if _intervals_overlap(pt_start, pt_end, dark_start, dark_end) and pt.kp >= thresholds.aurora_kp_min:
            forecast_dark_kps.append(pt.kp)
    if forecast_dark_kps:
        max_fc_kp = max(forecast_dark_kps)
        if best_kp is None or max_fc_kp > best_kp:
            best_kp = max_fc_kp
        triggers.append(f"forecast Kp {max_fc_kp:.1f} during darkness")
        if max_fc_kp >= thresholds.aurora_prime_kp_min:
            strong_activity = True

    # Active SWPC geomagnetic storm watches/warnings overlapping this darkness window.
    matching_swpc_alerts: list[str] = []
    for swpc_alert in aurora.active_alerts:
        combined_text = f"{swpc_alert.headline} {swpc_alert.message}".upper()
        if not any(kw in combined_text for kw in _GEOMAGNETIC_ALERT_KEYWORDS):
            continue
        a_from = _parse_utc(swpc_alert.valid_from_utc)
        a_to = _parse_utc(swpc_alert.valid_to_utc)
        overlaps = False
        if a_from is not None and a_to is not None:
            overlaps = _intervals_overlap(a_from, a_to, dark_start, dark_end)
        elif a_from is not None:
            overlaps = a_from <= dark_end
        elif a_to is not None:
            overlaps = a_to >= dark_start
        else:
            issued = _parse_utc(swpc_alert.issue_time_utc)
            if issued is not None:
                overlaps = (dark_start - timedelta(hours=24)) <= issued <= dark_end
        if overlaps:
            matching_swpc_alerts.append(swpc_alert.headline)
            if any(scale in combined_text for scale in ("G2", "G3", "G4", "G5")):
                strong_activity = True
                if best_g_scale is None or best_g_scale < 2:
                    best_g_scale = 2
    if matching_swpc_alerts:
        triggers.append(f"SWPC alert ({matching_swpc_alerts[0]})")

    if not triggers:
        return None

    night_cloud = _nighttime_cloud_cover(forecast.open_meteo_hourly, darkness, current, now_utc)
    if night_cloud is None or night_cloud > thresholds.aurora_max_cloud_cover_pct:
        return None

    is_prime = (
        strong_activity
        and night_cloud <= thresholds.aurora_prime_max_cloud_cover_pct
        and moon_pct <= thresholds.aurora_prime_max_moon_pct
    )
    severity: SyntheticAlertSeverity = "prime" if is_prime else "advisory"
    title = "Prime Aurora Viewing Opportunity" if is_prime else "Aurora Viewing Opportunity"
    summary = (
        f"Geomagnetic activity ({', '.join(triggers)}) aligns with {darkness.kind} darkness "
        f"under ~{night_cloud:.0f}% cloud cover and {moon_pct:.0f}% moon illumination."
    )

    metrics: dict[str, Any] = {
        "darkness_kind": darkness.kind,
        "moon_illumination_pct": round_opt(moon_pct, 1),
        "night_cloud_cover_pct": night_cloud,
        "triggers": triggers,
    }
    if best_kp is not None:
        metrics["kp"] = round_opt(best_kp, 2)
    if best_g_scale is not None:
        metrics["g_scale"] = best_g_scale
    if overhead_prob is not None:
        metrics["ovation_overhead_pct"] = overhead_prob
    if north_prob is not None:
        metrics["ovation_north_horizon_pct"] = north_prob
    if bz_nt is not None:
        metrics["bz_gsm_nt"] = round_opt(bz_nt, 2)

    return SyntheticAlert(
        id="aurora-viewing",
        category="aurora",
        severity=severity,
        title=title,
        summary=summary,
        valid_from_utc=darkness.start_utc,
        valid_until_utc=darkness.end_utc,
        metrics=metrics,
    )


def evaluate_aurora_alert(
    *,
    aurora: AuroraSection | None,
    astronomy: AstronomySection | None,
    forecast: ForecastSection,
    current: CurrentConditions,
    now_utc: datetime,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
) -> SyntheticAlert | None:
    """Evaluate Aurora Viewing Opportunity rule across the next 2 nights (cloud-gated)."""
    if aurora is None or astronomy is None or astronomy.sun_moon is None:
        return None

    windows = _candidate_darkness_windows(astronomy, max_nights=thresholds.night_alert_max_nights)
    if not windows:
        return None

    moon_pct = astronomy.sun_moon.moon_illumination_pct
    for darkness in windows:
        alert = _evaluate_aurora_for_window(
            aurora=aurora,
            darkness=darkness,
            moon_pct=moon_pct,
            forecast=forecast,
            current=current,
            now_utc=now_utc,
            thresholds=thresholds,
        )
        if alert is not None:
            return alert
    return None


def _shower_overlaps_window(
    peak_utc_str: str | None,
    peak_duration_hours: float,
    peak_overlaps_tonight: bool | None,
    days_to_peak: int,
    night_index: int,
    dark_start: datetime,
    dark_end: datetime,
    fallback_window_days: int,
) -> bool:
    if peak_utc_str is not None:
        if night_index == 0 and peak_overlaps_tonight is not None:
            return peak_overlaps_tonight
        peak_dt = _parse_utc(peak_utc_str)
        if peak_dt is not None:
            half = timedelta(hours=max(peak_duration_hours, 1.0) / 2.0)
            return (peak_dt - half) <= dark_end and (peak_dt + half) >= dark_start
    return abs(days_to_peak - night_index) <= fallback_window_days


def evaluate_meteor_shower_alerts(
    *,
    astronomy: AstronomySection | None,
    forecast: ForecastSection,
    current: CurrentConditions,
    now_utc: datetime,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
) -> list[SyntheticAlert]:
    """Evaluate Meteor Shower Viewing Opportunity rule across the next 2 nights (cloud-gated)."""
    if astronomy is None or astronomy.sun_moon is None or not astronomy.meteor_showers:
        return []

    windows = _candidate_darkness_windows(astronomy, max_nights=thresholds.night_alert_max_nights)
    if not windows:
        return []

    # Pre-filter candidate darkness windows that are still active/upcoming with clear skies.
    clear_windows: list[tuple[int, DarknessWindowItem, datetime, datetime, float]] = []
    for night_idx, darkness in enumerate(windows):
        dark_start = _parse_utc(darkness.start_utc)
        dark_end = _parse_utc(darkness.end_utc)
        if dark_start is None or dark_end is None or dark_end <= dark_start or dark_end <= now_utc:
            continue
        night_cloud = _nighttime_cloud_cover(forecast.open_meteo_hourly, darkness, current, now_utc)
        if night_cloud is None or night_cloud > thresholds.meteor_max_cloud_cover_pct:
            continue
        clear_windows.append((night_idx, darkness, dark_start, dark_end, night_cloud))

    if not clear_windows:
        return []

    tonight_moon_pct = astronomy.sun_moon.moon_illumination_pct
    if tonight_moon_pct > thresholds.meteor_max_moon_pct:
        return []

    alerts: list[SyntheticAlert] = []
    for shower in astronomy.meteor_showers:
        if shower.zhr < thresholds.meteor_min_zhr:
            continue

        matched: tuple[int, DarknessWindowItem, float] | None = None
        for night_idx, darkness, dark_start, dark_end, night_cloud in clear_windows:
            if _shower_overlaps_window(
                shower.peak_utc,
                shower.peak_duration_hours,
                shower.peak_overlaps_darkness,
                shower.days_to_peak,
                night_idx,
                dark_start,
                dark_end,
                thresholds.meteor_fallback_peak_window_days,
            ):
                matched = (night_idx, darkness, night_cloud)
                break

        if matched is None:
            continue

        _night_idx, darkness, night_cloud = matched
        is_prime = (
            shower.zhr >= thresholds.meteor_prime_min_zhr
            and night_cloud <= thresholds.meteor_prime_max_cloud_cover_pct
            and tonight_moon_pct <= thresholds.meteor_prime_max_moon_pct
        )
        severity: SyntheticAlertSeverity = "prime" if is_prime else "advisory"
        title = (
            f"Prime {shower.name} Meteor Shower Viewing"
            if is_prime
            else f"{shower.name} Meteor Shower Viewing Opportunity"
        )
        summary = (
            f"{shower.name} (ZHR ~{shower.zhr}) peak window aligns with {darkness.kind} darkness "
            f"under ~{night_cloud:.0f}% cloud cover and {tonight_moon_pct:.0f}% moon illumination."
        )
        metrics: dict[str, Any] = {
            "code": shower.code,
            "days_to_peak": shower.days_to_peak,
            "details_url": shower.details_url,
            "moon_illumination_pct": round_opt(tonight_moon_pct, 1),
            "night_cloud_cover_pct": night_cloud,
            "peak_overlaps_darkness": True,
            "zhr": shower.zhr,
        }
        if shower.peak_utc is not None:
            metrics["peak_utc"] = shower.peak_utc

        alerts.append(
            SyntheticAlert(
                id=f"meteor-shower-{shower.code.lower()}",
                category="meteor_shower",
                severity=severity,
                title=title,
                summary=summary,
                valid_from_utc=darkness.start_utc,
                valid_until_utc=darkness.end_utc,
                metrics=metrics,
            )
        )

    return alerts


def evaluate_heat_solar_alert(
    *,
    current: CurrentConditions,
    generated_at_utc: str,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
) -> SyntheticAlert | None:
    """Evaluate High-Elevation Solar / Heat Stress rule (metric °C and UV index)."""
    apparent_c = current.apparent_temperature.value
    temp_c = current.temperature.value
    uv = current.uv_index

    apparent_trigger = apparent_c is not None and apparent_c >= thresholds.heat_apparent_temp_c
    temp_uv_trigger = (
        temp_c is not None
        and uv is not None
        and temp_c >= thresholds.heat_temp_with_uv_c
        and uv >= thresholds.heat_uv_index_min
    )
    if not (apparent_trigger or temp_uv_trigger):
        return None

    is_watch = (
        apparent_c is not None and apparent_c >= thresholds.heat_watch_apparent_temp_c
    ) or (
        temp_c is not None
        and uv is not None
        and temp_c >= thresholds.heat_watch_temp_with_uv_c
        and uv >= thresholds.heat_watch_uv_index_min
    )
    severity: SyntheticAlertSeverity = "watch" if is_watch else "advisory"
    title = "High-Elevation Heat / Solar Stress Watch" if is_watch else "High-Elevation Solar / Heat Stress"

    parts: list[str] = []
    if apparent_c is not None:
        parts.append(f"apparent temperature {apparent_c:.1f}°C")
    if temp_c is not None:
        parts.append(f"air temperature {temp_c:.1f}°C")
    if uv is not None:
        parts.append(f"UV index {uv:.1f}")

    summary = f"Elevated solar and heat load at elevation ({', '.join(parts)})."

    metrics: dict[str, Any] = {}
    if apparent_c is not None:
        metrics["apparent_temperature_c"] = apparent_c
    if temp_c is not None:
        metrics["temperature_c"] = temp_c
    if uv is not None:
        metrics["uv_index"] = uv
    if current.shortwave_radiation is not None:
        metrics["shortwave_radiation_wm2"] = current.shortwave_radiation

    return SyntheticAlert(
        id="high-elevation-heat-solar",
        category="heat_solar",
        severity=severity,
        title=title,
        summary=summary,
        valid_from_utc=generated_at_utc,
        valid_until_utc=None,
        metrics=metrics,
    )


def evaluate_snow_level_alert(
    *,
    config: SiteConfig,
    forecast: ForecastSection,
    current: CurrentConditions,
    snowpack: SnowpackSection | None,
    now_utc: datetime,
    generated_at_utc: str,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
) -> SyntheticAlert | None:
    """Evaluate Snow Level / Accumulation rule (NWS zones + Open-Meteo 24h + SNOTEL delta)."""
    threshold_m = float(config.snow_level_threshold_m)

    # 1. NWS zone forecast near-term snow-level mentions <= threshold
    nws_matched_zones: list[str] = []
    nws_min_snow_level_m: float | None = None
    nws_accumulations: list[str] = []
    for zone_id in sorted(forecast.nws_zones.keys()):
        zone_fc = forecast.nws_zones[zone_id]
        zone_hit = False
        for period in zone_fc.periods[: thresholds.snow_nws_max_periods]:
            if period.snow_level_min_m is not None and period.snow_level_min_m <= threshold_m:
                zone_hit = True
                if nws_min_snow_level_m is None or period.snow_level_min_m < nws_min_snow_level_m:
                    nws_min_snow_level_m = period.snow_level_min_m
                for acc in period.snow_accumulation_mentions:
                    if acc not in nws_accumulations:
                        nws_accumulations.append(acc)
        if zone_hit:
            nws_matched_zones.append(zone_id)

    # 2. Open-Meteo 24h snowfall >= 25.4 mm with freezing level <= threshold
    window_start = now_utc - timedelta(hours=1)
    window_end = now_utc + timedelta(hours=24)
    om_snowfall_24h_mm = 0.0
    om_has_snowfall_data = False
    om_freezing_levels: list[float] = []
    for pt in forecast.open_meteo_hourly:
        pt_time = _parse_utc(pt.time_utc)
        if pt_time is None or not (window_start <= pt_time < window_end):
            continue
        if pt.snowfall is not None:
            om_snowfall_24h_mm += pt.snowfall
            om_has_snowfall_data = True
        if pt.freezing_level_height is not None:
            om_freezing_levels.append(pt.freezing_level_height)

    om_min_freezing_m: float | None = (
        min(om_freezing_levels)
        if om_freezing_levels
        else current.freezing_level_height
    )
    om_triggered = (
        om_has_snowfall_data
        and om_snowfall_24h_mm >= thresholds.snow_min_24h_mm
        and om_min_freezing_m is not None
        and om_min_freezing_m <= threshold_m
    )

    if not nws_matched_zones and not om_triggered:
        return None

    is_watch = (
        om_triggered and om_snowfall_24h_mm >= thresholds.snow_watch_24h_mm
    ) or (
        bool(nws_matched_zones)
        and om_triggered
        and om_snowfall_24h_mm >= thresholds.snow_watch_combined_24h_mm
    )
    severity: SyntheticAlertSeverity = "watch" if is_watch else "advisory"
    title = f"{config.site_name} Snow Level / Accumulation"

    summary_parts: list[str] = []
    if nws_matched_zones and nws_min_snow_level_m is not None:
        summary_parts.append(
            f"NWS zones ({', '.join(nws_matched_zones)}) forecast snow levels down to {nws_min_snow_level_m:.0f} m"
        )
    if om_triggered and om_min_freezing_m is not None:
        summary_parts.append(
            f"Open-Meteo forecasts {om_snowfall_24h_mm:.1f} mm snowfall over 24h "
            f"(min freezing level {om_min_freezing_m:.0f} m)"
        )

    snotel_delta_24h_m = snowpack.deltas.snow_depth_24h if snowpack is not None else None
    snotel_depth_m = (
        snowpack.snotel_current.snow_depth
        if snowpack is not None and snowpack.snotel_current is not None
        else None
    )
    if snotel_delta_24h_m is not None:
        summary_parts.append(f"SNOTEL 24h snow depth change {snotel_delta_24h_m:+.3f} m")

    summary = "; ".join(summary_parts) + "."

    metrics: dict[str, Any] = {
        "snow_level_threshold_m": config.snow_level_threshold_m,
    }
    if nws_matched_zones:
        metrics["nws_zones"] = nws_matched_zones
    if nws_min_snow_level_m is not None:
        metrics["nws_min_snow_level_m"] = round_opt(nws_min_snow_level_m, 1)
    if nws_accumulations:
        metrics["nws_accumulation_mentions"] = nws_accumulations
    if om_has_snowfall_data:
        metrics["open_meteo_snowfall_24h_mm"] = round_opt(om_snowfall_24h_mm, 1)
    if om_min_freezing_m is not None:
        metrics["open_meteo_min_freezing_level_m"] = round_opt(om_min_freezing_m, 1)
    if snotel_delta_24h_m is not None:
        metrics["snotel_snow_depth_24h_m"] = snotel_delta_24h_m
    if snotel_depth_m is not None:
        metrics["snotel_snow_depth_m"] = snotel_depth_m

    return SyntheticAlert(
        id="snow-level-accumulation",
        category="snow_level",
        severity=severity,
        title=title,
        summary=summary,
        valid_from_utc=generated_at_utc,
        valid_until_utc=None,
        metrics=metrics,
    )


def evaluate_air_quality_alert(
    *,
    air_quality: AirQualitySection | None,
    generated_at_utc: str,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
) -> SyntheticAlert | None:
    """Evaluate Wildfire Smoke / Air Quality rule (US AQI >= 101 or PM2.5 >= 35.5 µg/m³)."""
    if air_quality is None:
        return None

    us_aqi = air_quality.us_aqi
    pm2_5 = air_quality.pm2_5
    aqi_trigger = us_aqi is not None and us_aqi >= thresholds.aq_us_aqi_min
    pm25_trigger = pm2_5 is not None and pm2_5 >= thresholds.aq_pm2_5_min_ugm3
    if not (aqi_trigger or pm25_trigger):
        return None

    is_watch = (
        us_aqi is not None and us_aqi >= thresholds.aq_watch_us_aqi_min
    ) or (
        pm2_5 is not None and pm2_5 >= thresholds.aq_watch_pm2_5_min_ugm3
    )
    severity: SyntheticAlertSeverity = "watch" if is_watch else "advisory"
    title = "Wildfire Smoke / Unhealthy Air Quality" if is_watch else "Wildfire Smoke / Air Quality Advisory"

    parts: list[str] = []
    if us_aqi is not None:
        parts.append(f"US AQI {us_aqi:.0f}")
    if pm2_5 is not None:
        parts.append(f"PM2.5 {pm2_5:.1f} µg/m³")

    summary = f"Degraded air quality / smoke detected ({', '.join(parts)})."

    metrics: dict[str, Any] = {}
    if us_aqi is not None:
        metrics["us_aqi"] = us_aqi
    if pm2_5 is not None:
        metrics["pm2_5_ugm3"] = pm2_5
    if air_quality.pm10 is not None:
        metrics["pm10_ugm3"] = air_quality.pm10

    return SyntheticAlert(
        id="wildfire-smoke-air-quality",
        category="air_quality",
        severity=severity,
        title=title,
        summary=summary,
        valid_from_utc=air_quality.observed_at_utc or generated_at_utc,
        valid_until_utc=None,
        metrics=metrics,
    )


def evaluate_synthetic_alerts(
    *,
    config: SiteConfig,
    current: CurrentConditions,
    forecast: ForecastSection,
    snowpack: SnowpackSection | None = None,
    air_quality: AirQualitySection | None = None,
    aurora: AuroraSection | None = None,
    astronomy: AstronomySection | None = None,
    generated_at_utc: str,
    now_utc: datetime | None = None,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
) -> list[SyntheticAlert]:
    """Evaluate all synthetic alert rules and return a deterministically sorted list."""
    resolved_now = now_utc or _parse_utc(generated_at_utc) or datetime.now(timezone.utc)
    if resolved_now.tzinfo is None:
        resolved_now = resolved_now.replace(tzinfo=timezone.utc)
    else:
        resolved_now = resolved_now.astimezone(timezone.utc)

    results: list[SyntheticAlert] = []

    aurora_alert = evaluate_aurora_alert(
        aurora=aurora,
        astronomy=astronomy,
        forecast=forecast,
        current=current,
        now_utc=resolved_now,
        thresholds=thresholds,
    )
    if aurora_alert is not None:
        results.append(aurora_alert)

    results.extend(
        evaluate_meteor_shower_alerts(
            astronomy=astronomy,
            forecast=forecast,
            current=current,
            now_utc=resolved_now,
            thresholds=thresholds,
        )
    )

    heat_alert = evaluate_heat_solar_alert(
        current=current,
        generated_at_utc=generated_at_utc,
        thresholds=thresholds,
    )
    if heat_alert is not None:
        results.append(heat_alert)

    snow_alert = evaluate_snow_level_alert(
        config=config,
        forecast=forecast,
        current=current,
        snowpack=snowpack,
        now_utc=resolved_now,
        generated_at_utc=generated_at_utc,
        thresholds=thresholds,
    )
    if snow_alert is not None:
        results.append(snow_alert)

    aq_alert = evaluate_air_quality_alert(
        air_quality=air_quality,
        generated_at_utc=generated_at_utc,
        thresholds=thresholds,
    )
    if aq_alert is not None:
        results.append(aq_alert)

    results.sort(key=lambda item: (_SEVERITY_RANK.get(item.severity, 99), item.category, item.id))
    return results


def evaluate_snapshot_alerts(
    snapshot: WeatherSnapshot,
    config: SiteConfig | None = None,
    *,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
) -> list[SyntheticAlert]:
    """Convenience helper to evaluate synthetic alerts directly from a WeatherSnapshot."""
    cfg = config or SiteConfig(
        site_name=snapshot.location.name,
        latitude=snapshot.location.latitude,
        longitude=snapshot.location.longitude,
        elevation_m=snapshot.location.elevation,
        timezone=snapshot.location.timezone,
        nws_alert_zones=tuple(snapshot.location.nws_alert_zones),
        nws_snow_zones=tuple(snapshot.location.nws_snow_zones),
        snotel_triplet=snapshot.location.snotel_triplet,
        cwop_station_id=snapshot.location.cwop_station_id,
        madis_station_id=snapshot.location.madis_station_id,
    )
    return evaluate_synthetic_alerts(
        config=cfg,
        current=snapshot.current,
        forecast=snapshot.forecast,
        snowpack=snapshot.snowpack,
        air_quality=snapshot.air_quality,
        aurora=snapshot.aurora,
        astronomy=snapshot.astronomy,
        generated_at_utc=snapshot.meta.generated_at_utc,
        thresholds=thresholds,
    )
