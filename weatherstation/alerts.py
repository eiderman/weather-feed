"""Pure, deterministic synthetic alerts engine over WeatherSnapshot sections."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict

from .formatting import parse_utc, round_opt, to_utc_iso
from .schema import (
    AirQualitySection,
    AstronomySection,
    AuroraSection,
    CurrentConditions,
    DarknessWindowItem,
    ForecastSection,
    HourlyForecastItem,
    NWSAlertItem,
    SyntheticAlert,
    SyntheticAlertSeverity,
    WeatherSnapshot,
)

_SEVERITY_RANK: dict[SyntheticAlertSeverity, int] = {
    "prime": 0,
    "warning": 1,
    "watch": 2,
    "advisory": 3,
    "info": 4,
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


# Reference: Kp 5 is the minimum for a visible horizon glow at ~47.35°N (Blewett Pass, WA).
# The auroral oval's visibility line moves ~2° of latitude per Kp step (NOAA Kp chart,
# North American longitudes, where geomagnetic latitude exceeds geographic).
_AURORA_REF_LATITUDE = 47.35
_AURORA_REF_KP = 5.0
_AURORA_DEG_PER_KP = 2.0


def aurora_kp_min_for_latitude(latitude: float) -> float:
    """Approximate minimum Kp for a visible aurora at a (northern-hemisphere) latitude."""
    kp = _AURORA_REF_KP + (_AURORA_REF_LATITUDE - abs(latitude)) / _AURORA_DEG_PER_KP
    return round(min(9.0, max(1.0, kp)) * 2) / 2


def _g_scale_for_kp(kp: float) -> int:
    """NOAA G-scale for a Kp value (G1=Kp5 ... G5=Kp9); at least G1."""
    return max(1, min(5, int(kp) - 4))


class AlertThresholds(BaseModel):
    """Centralized thresholds for all synthetic alert rules (canonical metric units)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Night-sky alert lookahead (matches 48h hourly Open-Meteo cloud cover window)
    night_alert_max_nights: int = 2

    # 1. Aurora Viewing Opportunity
    aurora_kp_min: float = 5.0
    aurora_ovation_overhead_min: int = 15
    aurora_ovation_north_min: int = 35
    # When OVATION (site-specific, ~30 min ahead) is available and both its overhead and
    # north-horizon probabilities are below this %, it overrides current Kp/G/Bz triggers.
    aurora_ovation_gate_min: int = 10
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

    def for_latitude(self, latitude: float) -> "AlertThresholds":
        """Return thresholds with aurora Kp/G minimums scaled to the site latitude.

        Fields set explicitly (config/env) are left untouched; the rest are derived.
        """
        kp_min = aurora_kp_min_for_latitude(latitude)
        derived = {
            "aurora_kp_min": kp_min,
            "aurora_prime_kp_min": min(9.0, kp_min + 1.0),
            "aurora_g_scale_min": _g_scale_for_kp(kp_min),
            "aurora_prime_g_scale_min": _g_scale_for_kp(min(9.0, kp_min + 1.0)),
        }
        update = {k: v for k, v in derived.items() if k not in self.model_fields_set}
        return self.model_copy(update=update)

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

    # 4. Wildfire Smoke / Air Quality (US AQI, µg/m³)
    aq_us_aqi_min: float = 101.0
    aq_pm2_5_min_ugm3: float = 35.5
    aq_watch_us_aqi_min: float = 151.0
    aq_watch_pm2_5_min_ugm3: float = 55.5

    # 5. Wind Gusts (m/s; NWS ZFP terminology: 20+ mph info, 25+ mph advisory, 35+ mph warning)
    wind_gust_info_mps: float = 8.94  # 20 mph
    wind_gust_advisory_mps: float = 11.18  # 25 mph
    wind_gust_warning_mps: float = 15.65  # 35 mph
    wind_gust_lookahead_hours: int = 24


DEFAULT_ALERT_THRESHOLDS = AlertThresholds()


def _parse_utc(raw: str | None) -> datetime | None:
    return parse_utc(raw)


def _intervals_overlap(start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime) -> bool:
    return start_a < end_b and end_a > start_b


def _nws_alert_overlaps(nws_alert: NWSAlertItem, start: datetime | None, end: datetime | None) -> bool:
    """Return True if an NWS alert's active interval overlaps [start, end)."""
    nws_start = (
        _parse_utc(nws_alert.onset_utc)
        or _parse_utc(nws_alert.effective_utc)
        or _parse_utc(nws_alert.sent_utc)
    )
    nws_end = _parse_utc(nws_alert.ends_utc) or _parse_utc(nws_alert.expires_utc)

    if start is not None and end is not None and end <= start:
        return False
    if nws_start is not None and nws_end is not None and nws_end <= nws_start:
        return False
    if nws_start is not None and end is not None and nws_start >= end:
        return False
    if nws_end is not None and start is not None and nws_end <= start:
        return False
    return True


def _is_suppressed_by_nws(alert: SyntheticAlert, nws_alerts: Sequence[NWSAlertItem]) -> bool:
    """Suppress synthetic weather (hazard) alerts that overlap any official NWS alert."""
    if alert.tone != "hazard" or not nws_alerts:
        return False
    start = _parse_utc(alert.valid_from_utc)
    end = _parse_utc(alert.valid_until_utc)
    return any(_nws_alert_overlaps(nws_alert, start, end) for nws_alert in nws_alerts)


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


# OVATION nowcast looks roughly this far ahead.
_OVATION_HORIZON = timedelta(minutes=30)

_SWPC_G_RE = re.compile(r"\bG([1-5])\b")
_SWPC_K_RE = re.compile(r"K-INDEX OF ([0-9])")


def _swpc_alert_g_level(text: str) -> int | None:
    """Highest NOAA G level implied by SWPC alert text (G-category or K-index), else None."""
    levels = [int(m) for m in _SWPC_G_RE.findall(text)]
    levels += [int(m) - 4 for m in _SWPC_K_RE.findall(text)]
    return max(levels) if levels else None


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
    # OVATION is the most location-specific signal. If it reports a quiet sky for this
    # site right now, planetary indices (Kp/G/Bz) do not apply to the current moment.
    ovation_quiet = False
    if aurora.ovation is not None:
        probs = [
            aurora.ovation.overhead_probability,
            aurora.ovation.north_horizon_max_probability,
        ]
        if any(p is not None for p in probs):
            ovation_quiet = all((p or 0) < thresholds.aurora_ovation_gate_min for p in probs)
    index_triggers_apply = not ovation_quiet

    if is_currently_dark:
        if (
            index_triggers_apply
            and aurora.observed_kp is not None
            and aurora.observed_kp >= thresholds.aurora_kp_min
        ):
            best_kp = aurora.observed_kp
            triggers.append(f"observed Kp {aurora.observed_kp:.1f}")
            if aurora.observed_kp >= thresholds.aurora_prime_kp_min:
                strong_activity = True

        if (
            index_triggers_apply
            and aurora.current_g_scale is not None
            and aurora.current_g_scale >= thresholds.aurora_g_scale_min
        ):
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

        if index_triggers_apply and aurora.solar_wind is not None and aurora.solar_wind.bz_gsm_nt is not None:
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
        if is_currently_dark and ovation_quiet and pt_end <= now_utc + _OVATION_HORIZON:
            continue  # Block lies within OVATION's range, which says quiet.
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
        alert_g = _swpc_alert_g_level(combined_text)
        if alert_g is not None and alert_g < thresholds.aurora_g_scale_min:
            continue  # Too weak to reach this latitude.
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
            if alert_g is not None and alert_g >= thresholds.aurora_prime_g_scale_min:
                strong_activity = True
                if best_g_scale is None or best_g_scale < alert_g:
                    best_g_scale = alert_g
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
        tone="opportunity",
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
                tone="opportunity",
                title=title,
                summary=summary,
                valid_from_utc=darkness.start_utc,
                valid_until_utc=darkness.end_utc,
                metrics=metrics,
            )
        )

    return alerts


def _valid_until_after_hour(dt_or_iso: datetime | str | None, fallback: datetime | None = None) -> str | None:
    """Return the exclusive end of a 1-hour closed-open interval [t, t + 1h) in UTC ISO format."""
    base = dt_or_iso if isinstance(dt_or_iso, datetime) else _parse_utc(dt_or_iso)
    if base is None:
        base = fallback
    if base is None:
        return None
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    else:
        base = base.astimezone(timezone.utc)
    return to_utc_iso(base + timedelta(hours=1))


def evaluate_heat_solar_alert(
    *,
    current: CurrentConditions,
    generated_at_utc: str,
    forecast: ForecastSection | None = None,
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

    valid_from_dt = _parse_utc(generated_at_utc)
    valid_until_utc: str | None = _valid_until_after_hour(valid_from_dt)
    if forecast is not None and valid_from_dt is not None:
        last_hot_dt: datetime | None = None
        for pt in forecast.open_meteo_hourly:
            pt_time = _parse_utc(pt.time_utc)
            if pt_time is None or pt_time < valid_from_dt - timedelta(hours=1):
                continue
            pt_hot = (
                pt.apparent_temperature is not None
                and pt.apparent_temperature >= thresholds.heat_apparent_temp_c
            ) or (
                pt.temperature is not None
                and pt.uv_index is not None
                and pt.temperature >= thresholds.heat_temp_with_uv_c
                and pt.uv_index >= thresholds.heat_uv_index_min
            )
            if pt_hot:
                last_hot_dt = pt_time
            elif pt_time > valid_from_dt:
                # First safe hour after alert onset ends [valid_from, first_safe)
                valid_until_utc = to_utc_iso(pt_time)
                break
        else:
            if last_hot_dt is not None and last_hot_dt >= valid_from_dt:
                valid_until_utc = _valid_until_after_hour(last_hot_dt)

    return SyntheticAlert(
        id="high-elevation-heat-solar",
        category="heat_solar",
        severity=severity,
        tone="hazard",
        title=title,
        summary=summary,
        valid_from_utc=generated_at_utc,
        valid_until_utc=valid_until_utc,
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

    aq_valid_from = air_quality.observed_at_utc or generated_at_utc
    return SyntheticAlert(
        id="wildfire-smoke-air-quality",
        category="air_quality",
        severity=severity,
        tone="hazard",
        title=title,
        summary=summary,
        valid_from_utc=aq_valid_from,
        valid_until_utc=_valid_until_after_hour(aq_valid_from, fallback=_parse_utc(generated_at_utc)),
        metrics=metrics,
    )


def _nws_wind_zfp_term(gust_mps: float) -> str:
    """Map wind gust speed (m/s) to NWS descriptive wind terminology (wind-only)."""
    mph = gust_mps * 2.23694
    if mph >= 40.0:
        return "Strong Winds"
    if mph >= 35.0:
        return "Very Windy"
    if mph >= 25.0:
        return "Windy"
    return "Breezy / Gusty"


def evaluate_wind_gust_alert(
    *,
    current: CurrentConditions,
    forecast: ForecastSection,
    nws_alerts: Sequence[NWSAlertItem] = (),
    now_utc: datetime,
    generated_at_utc: str,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
) -> SyntheticAlert | None:
    """Evaluate Wind Gust alert (20+ mph info -> 25+ mph advisory -> 35+ mph warning).

    Suppressed whenever an official NWS alert overlaps the gust window.
    """
    window_end = now_utc + timedelta(hours=thresholds.wind_gust_lookahead_hours)
    peak_gust_mps: float | None = None
    peak_time_utc: str | None = None
    valid_from_utc: str | None = None
    last_trigger_dt: datetime | None = None

    if current.wind.gusts is not None and current.wind.gusts >= thresholds.wind_gust_info_mps:
        peak_gust_mps = current.wind.gusts
        peak_time_utc = current.wind.observed_at_utc or generated_at_utc
        valid_from_utc = generated_at_utc
        last_trigger_dt = _parse_utc(generated_at_utc) or now_utc

    for pt in forecast.open_meteo_hourly:
        pt_time = _parse_utc(pt.time_utc)
        if pt_time is None or pt_time < now_utc - timedelta(hours=1) or pt_time > window_end:
            continue
        if pt.wind_gusts is None or pt.wind_gusts < thresholds.wind_gust_info_mps:
            continue
        if valid_from_utc is None:
            valid_from_utc = pt.time_utc
        if last_trigger_dt is None or pt_time > last_trigger_dt:
            last_trigger_dt = pt_time
        if peak_gust_mps is None or pt.wind_gusts > peak_gust_mps:
            peak_gust_mps = pt.wind_gusts
            peak_time_utc = pt.time_utc

    if peak_gust_mps is None or peak_gust_mps < thresholds.wind_gust_info_mps:
        return None

    # Closed-open interval [valid_from, first_safe_hour) so a single triggering hour spans 1h.
    valid_until_utc = _valid_until_after_hour(last_trigger_dt, fallback=now_utc)

    if peak_gust_mps >= thresholds.wind_gust_warning_mps:
        severity: SyntheticAlertSeverity = "warning"
        title = "Strong Wind Gusts Warning"
    elif peak_gust_mps >= thresholds.wind_gust_advisory_mps:
        severity = "advisory"
        title = "Windy Conditions Advisory"
    else:
        severity = "info"
        title = "Gusty Winds"

    zfp_term = _nws_wind_zfp_term(peak_gust_mps)
    peak_mph = round(peak_gust_mps * 2.23694)
    summary = f"{zfp_term} conditions with gusts up to {peak_mph} mph ({peak_gust_mps:.1f} m/s) expected."

    metrics: dict[str, Any] = {
        "peak_gust_mps": round_opt(peak_gust_mps, 1),
        "peak_gust_mph": peak_mph,
        "zfp_term": zfp_term,
    }
    if peak_time_utc is not None:
        metrics["peak_gust_time_utc"] = peak_time_utc
    if current.wind.gusts is not None:
        metrics["current_gust_mps"] = round_opt(current.wind.gusts, 1)

    alert = SyntheticAlert(
        id="wind-gusts",
        category="wind",
        severity=severity,
        tone="hazard",
        title=title,
        summary=summary,
        valid_from_utc=valid_from_utc or generated_at_utc,
        valid_until_utc=valid_until_utc,
        metrics=metrics,
    )
    if _is_suppressed_by_nws(alert, nws_alerts):
        return None
    return alert


@dataclass(frozen=True, slots=True)
class AlertContext:
    """Immutable inputs passed to composable synthetic alert rules."""

    current: CurrentConditions
    forecast: ForecastSection
    nws_alerts: Sequence[NWSAlertItem]
    air_quality: AirQualitySection | None
    aurora: AuroraSection | None
    astronomy: AstronomySection | None
    generated_at_utc: str
    now_utc: datetime
    thresholds: AlertThresholds


AlertRule = Callable[[AlertContext], Sequence[SyntheticAlert]]


def _optional_rule(fn: Callable[[AlertContext], SyntheticAlert | None]) -> AlertRule:
    def _wrapped(ctx: AlertContext) -> Sequence[SyntheticAlert]:
        alert = fn(ctx)
        return (alert,) if alert is not None else ()

    return _wrapped


DEFAULT_ALERT_RULES: tuple[AlertRule, ...] = (
    _optional_rule(
        lambda ctx: evaluate_aurora_alert(
            aurora=ctx.aurora,
            astronomy=ctx.astronomy,
            forecast=ctx.forecast,
            current=ctx.current,
            now_utc=ctx.now_utc,
            thresholds=ctx.thresholds,
        )
    ),
    lambda ctx: evaluate_meteor_shower_alerts(
        astronomy=ctx.astronomy,
        forecast=ctx.forecast,
        current=ctx.current,
        now_utc=ctx.now_utc,
        thresholds=ctx.thresholds,
    ),
    _optional_rule(
        lambda ctx: evaluate_heat_solar_alert(
            current=ctx.current,
            generated_at_utc=ctx.generated_at_utc,
            forecast=ctx.forecast,
            thresholds=ctx.thresholds,
        )
    ),
    _optional_rule(
        lambda ctx: evaluate_air_quality_alert(
            air_quality=ctx.air_quality,
            generated_at_utc=ctx.generated_at_utc,
            thresholds=ctx.thresholds,
        )
    ),
    _optional_rule(
        lambda ctx: evaluate_wind_gust_alert(
            current=ctx.current,
            forecast=ctx.forecast,
            nws_alerts=ctx.nws_alerts,
            now_utc=ctx.now_utc,
            generated_at_utc=ctx.generated_at_utc,
            thresholds=ctx.thresholds,
        )
    ),
)


def evaluate_synthetic_alerts(
    *,
    current: CurrentConditions,
    forecast: ForecastSection,
    nws_alerts: Sequence[NWSAlertItem] = (),
    air_quality: AirQualitySection | None = None,
    aurora: AuroraSection | None = None,
    astronomy: AstronomySection | None = None,
    generated_at_utc: str,
    now_utc: datetime | None = None,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
    rules: Sequence[AlertRule] = DEFAULT_ALERT_RULES,
) -> list[SyntheticAlert]:
    """Evaluate composable synthetic alert rules and return a deterministically sorted list."""
    resolved_now = now_utc or _parse_utc(generated_at_utc) or datetime.now(timezone.utc)
    if resolved_now.tzinfo is None:
        resolved_now = resolved_now.replace(tzinfo=timezone.utc)
    else:
        resolved_now = resolved_now.astimezone(timezone.utc)

    ctx = AlertContext(
        current=current,
        forecast=forecast,
        nws_alerts=nws_alerts,
        air_quality=air_quality,
        aurora=aurora,
        astronomy=astronomy,
        generated_at_utc=generated_at_utc,
        now_utc=resolved_now,
        thresholds=thresholds,
    )

    results: list[SyntheticAlert] = []
    for rule in rules:
        results.extend(rule(ctx))

    results = [item for item in results if not _is_suppressed_by_nws(item, nws_alerts)]
    results.sort(key=lambda item: (_SEVERITY_RANK.get(item.severity, 99), item.category, item.id))
    return results


def evaluate_snapshot_alerts(
    snapshot: WeatherSnapshot,
    *,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
    rules: Sequence[AlertRule] = DEFAULT_ALERT_RULES,
) -> list[SyntheticAlert]:
    """Convenience helper to evaluate synthetic alerts directly from a WeatherSnapshot."""
    return evaluate_synthetic_alerts(
        current=snapshot.current,
        forecast=snapshot.forecast,
        nws_alerts=snapshot.alerts.nws,
        air_quality=snapshot.air_quality,
        aurora=snapshot.aurora,
        astronomy=snapshot.astronomy,
        generated_at_utc=snapshot.meta.generated_at_utc,
        thresholds=thresholds,
        rules=rules,
    )
