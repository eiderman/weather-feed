"""Pure, deterministic synthetic alerts engine over WeatherSnapshot sections."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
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
    MeteorShowerItem,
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

    # Night-sky alert lookahead. Nights beyond hourly cloud coverage alert as advisories
    # with unknown cloud cover. Aurora is limited by SWPC's 3-day Kp forecast.
    aurora_lookahead_nights: int = 3
    meteor_lookahead_nights: int = 7

    # 1. Aurora Viewing Opportunity
    aurora_kp_min: float = 5.0
    aurora_ovation_overhead_min: int = 15
    aurora_ovation_north_min: int = 35
    # When OVATION (site-specific, ~30 min ahead) is available and both its overhead and
    # north-horizon probabilities are below this %, it overrides current Kp/G/Bz triggers.
    aurora_ovation_gate_min: int = 10
    # Real-time signals (observed Kp, G-scale, OVATION, Bz) older than this are ignored.
    aurora_realtime_max_age_minutes: int = 90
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


@dataclass(frozen=True)
class _Night:
    """One upcoming darkness window with the sky conditions that gate viewing alerts."""

    window: DarknessWindowItem
    start: datetime
    end: datetime
    view_start: datetime  # max(start, now): the part of the night still ahead
    is_current: bool
    night_of: str  # Local date of the evening the night begins
    cloud_pct: float | None  # None = no cloud forecast covers this night yet
    moon_pct: float
    moon_up_fraction: float

    @property
    def effective_moon_pct(self) -> float:
        """Moon illumination weighted by the fraction of darkness the moon is above the horizon."""
        return self.moon_pct * self.moon_up_fraction

    def cloud_ok(self, max_pct: float) -> bool:
        return self.cloud_pct is None or self.cloud_pct <= max_pct

    def cloud_prime(self, max_pct: float) -> bool:
        return self.cloud_pct is not None and self.cloud_pct <= max_pct

    def metrics(self) -> dict[str, Any]:
        return {
            "darkness_kind": self.window.kind,
            "night_of": self.night_of,
            "night_cloud_cover_pct": self.cloud_pct,
            "cloud_forecast_available": self.cloud_pct is not None,
            "moon_illumination_pct": round_opt(self.moon_pct, 1),
            "moon_up_fraction": round_opt(self.moon_up_fraction, 2),
            "effective_moon_pct": round_opt(self.effective_moon_pct, 1),
        }

    def conditions_text(self) -> str:
        cloud = (
            f"~{self.cloud_pct:.0f}% cloud cover"
            if self.cloud_pct is not None
            else "cloud cover not yet forecast"
        )
        moon = f"{self.moon_pct:.0f}% moon"
        if self.moon_up_fraction < 1.0:
            moon += f" (up {self.moon_up_fraction * 100:.0f}% of darkness)"
        return f"{self.window.kind} darkness on the night of {self.night_of}, {cloud}, {moon}"


def _night_cloud_cover(
    hourly: Sequence[HourlyForecastItem],
    *,
    view_start: datetime,
    end: datetime,
    is_current: bool,
    current: CurrentConditions,
) -> float | None:
    """Mean forecast cloud cover (%) over the remaining dark hours, or None if not forecast."""
    samples: list[float] = []
    for pt in hourly:
        if pt.cloud_cover is None:
            continue
        pt_time = _parse_utc(pt.time_utc)
        if pt_time is not None and _intervals_overlap(pt_time, pt_time + timedelta(hours=1), view_start, end):
            samples.append(pt.cloud_cover)
    if samples:
        return round_opt(sum(samples) / len(samples), 1)
    if is_current and current.cloud_cover is not None:
        return round_opt(current.cloud_cover, 1)
    return None


def _upcoming_nights(
    astronomy: AstronomySection,
    *,
    forecast: ForecastSection,
    current: CurrentConditions,
    now_utc: datetime,
    max_nights: int,
) -> list[_Night]:
    """Darkness windows that have not ended yet (the night in progress first), with sky conditions."""
    sun_moon = astronomy.sun_moon
    windows = list(astronomy.upcoming_darkness_windows)
    if not windows and sun_moon is not None and sun_moon.darkness_window is not None:
        windows = [sun_moon.darkness_window]
    fallback_moon = sun_moon.moon_illumination_pct if sun_moon is not None else 0.0

    nights: list[_Night] = []
    for win in windows:
        start = _parse_utc(win.start_utc)
        end = _parse_utc(win.end_utc)
        if start is None or end is None or end <= start or end <= now_utc:
            continue
        is_current = start <= now_utc
        view_start = max(start, now_utc)
        nights.append(
            _Night(
                window=win,
                start=start,
                end=end,
                view_start=view_start,
                is_current=is_current,
                night_of=win.local_date or win.start_utc[:10],
                cloud_pct=_night_cloud_cover(
                    forecast.open_meteo_hourly,
                    view_start=view_start,
                    end=end,
                    is_current=is_current,
                    current=current,
                ),
                moon_pct=win.moon_illumination_pct if win.moon_illumination_pct is not None else fallback_moon,
                moon_up_fraction=win.moon_up_fraction if win.moon_up_fraction is not None else 1.0,
            )
        )
        if len(nights) >= max_nights:
            break
    return nights


# ---------------------------------------------------------------------------
# Aurora
# ---------------------------------------------------------------------------

# OVATION nowcast looks roughly this far ahead.
_OVATION_HORIZON = timedelta(minutes=30)
# An observed SWPC K-index ALERT describes roughly the current 3-hour synoptic period.
_OBSERVED_ALERT_RELEVANCE = timedelta(hours=3)


@dataclass(frozen=True)
class _AuroraNow:
    """Fresh real-time aurora signals (None when missing or stale)."""

    observed_kp: float | None
    g_scale: int | None
    overhead_pct: int | None
    north_pct: int | None
    bz_nt: float | None
    ovation_quiet: bool  # Fresh OVATION reports a quiet sky at this site


def _is_fresh(raw: str | None, fallback: str, now_utc: datetime, max_age: timedelta) -> bool:
    ts = _parse_utc(raw) or _parse_utc(fallback)
    return ts is not None and now_utc - max_age <= ts <= now_utc + _OVATION_HORIZON


def _aurora_now(aurora: AuroraSection, now_utc: datetime, thresholds: AlertThresholds) -> _AuroraNow:
    max_age = timedelta(minutes=thresholds.aurora_realtime_max_age_minutes)
    fetched = aurora.fetched_at_utc

    observed_kp = (
        aurora.observed_kp if _is_fresh(aurora.observed_kp_time_utc, fetched, now_utc, max_age) else None
    )
    g_scale = aurora.current_g_scale if _is_fresh(None, fetched, now_utc, max_age) else None

    overhead = north = None
    quiet = False
    ov = aurora.ovation
    if ov is not None and _is_fresh(ov.observation_time_utc, fetched, now_utc, max_age):
        overhead, north = ov.overhead_probability, ov.north_horizon_max_probability
        if overhead is not None or north is not None:
            quiet = all((p or 0) < thresholds.aurora_ovation_gate_min for p in (overhead, north))

    bz = None
    sw = aurora.solar_wind
    if sw is not None and _is_fresh(sw.observed_at_utc, fetched, now_utc, max_age):
        bz = sw.bz_gsm_nt

    return _AuroraNow(
        observed_kp=observed_kp,
        g_scale=g_scale,
        overhead_pct=overhead,
        north_pct=north,
        bz_nt=bz,
        ovation_quiet=quiet,
    )


def _watch_levels_by_day(aurora: AuroraSection) -> dict[str, int]:
    """Predicted G level per UTC day; the most recently issued watch supersedes older ones."""
    watches = [a for a in aurora.active_alerts if a.kind == "watch" and a.daily_g_scale]
    watches.sort(key=lambda a: _parse_utc(a.issue_time_utc) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    levels: dict[str, int] = {}
    for watch in watches:
        for day, level in watch.daily_g_scale.items():
            levels.setdefault(day, level)
    return levels


def _utc_days(start: datetime, end: datetime) -> list[str]:
    days: list[str] = []
    day = start.date()
    last = (end - timedelta(microseconds=1)).date()
    while day <= last:
        days.append(day.isoformat())
        day += timedelta(days=1)
    return days


def _swpc_level_for_night(
    aurora: AuroraSection,
    night: _Night,
    *,
    watch_levels: dict[str, int],
    rt: _AuroraNow,
    now_utc: datetime,
) -> tuple[int, str] | None:
    """Highest G level SWPC watches/warnings/alerts give for the rest of this night."""
    best: tuple[int, str] | None = None

    def consider(level: int | None, label: str) -> None:
        nonlocal best
        if level is not None and (best is None or level > best[0]):
            best = (level, label)

    watch_days = [watch_levels[d] for d in _utc_days(night.view_start, night.end) if d in watch_levels]
    if watch_days:
        consider(max(watch_days), "watch")

    for item in aurora.active_alerts:
        if item.g_scale is None:
            continue
        issued = _parse_utc(item.issue_time_utc)
        if item.kind == "warning":
            valid_from = _parse_utc(item.valid_from_utc) or issued
            valid_to = _parse_utc(item.valid_to_utc)
            if valid_from is not None and valid_to is not None and _intervals_overlap(
                valid_from, valid_to, night.view_start, night.end
            ):
                consider(item.g_scale, "warning")
        elif item.kind == "alert":
            # Observed conditions: as current as observed Kp, so OVATION can overrule it.
            if (
                night.is_current
                and not rt.ovation_quiet
                and issued is not None
                and now_utc - issued <= _OBSERVED_ALERT_RELEVANCE
            ):
                consider(item.g_scale, "alert")
    return best


def _evaluate_aurora_night(
    *,
    aurora: AuroraSection,
    night: _Night,
    rt: _AuroraNow,
    watch_levels: dict[str, int],
    now_utc: datetime,
    thresholds: AlertThresholds,
) -> SyntheticAlert | None:
    triggers: list[str] = []
    strong = False
    best_kp: float | None = None
    best_g: int | None = None
    metrics: dict[str, Any] = {}

    # Real-time signals describe the sky right now, so they only apply to the night in progress.
    if night.is_current:
        indices_apply = not rt.ovation_quiet
        if indices_apply and rt.observed_kp is not None and rt.observed_kp >= thresholds.aurora_kp_min:
            best_kp = rt.observed_kp
            triggers.append(f"observed Kp {rt.observed_kp:.1f}")
            strong |= rt.observed_kp >= thresholds.aurora_prime_kp_min
        if indices_apply and rt.g_scale is not None and rt.g_scale >= thresholds.aurora_g_scale_min:
            best_g = rt.g_scale
            triggers.append(f"G{rt.g_scale} geomagnetic storm")
            strong |= rt.g_scale >= thresholds.aurora_prime_g_scale_min
        if rt.overhead_pct is not None and rt.overhead_pct >= thresholds.aurora_ovation_overhead_min:
            metrics["ovation_overhead_pct"] = rt.overhead_pct
            triggers.append(f"OVATION overhead {rt.overhead_pct}%")
            strong |= rt.overhead_pct >= thresholds.aurora_prime_ovation_overhead_min
        if rt.north_pct is not None and rt.north_pct >= thresholds.aurora_ovation_north_min:
            metrics["ovation_north_horizon_pct"] = rt.north_pct
            triggers.append(f"OVATION north horizon {rt.north_pct}%")
            strong |= rt.north_pct >= thresholds.aurora_prime_ovation_north_min
        if indices_apply and rt.bz_nt is not None and rt.bz_nt <= thresholds.aurora_bz_max_nt:
            metrics["bz_gsm_nt"] = round_opt(rt.bz_nt, 2)
            triggers.append(f"southward IMF Bz {rt.bz_nt:.1f} nT")
            strong |= rt.bz_nt <= thresholds.aurora_prime_bz_max_nt

    # Forecast Kp: 3-hour blocks covering the rest of this night.
    forecast_kps: list[float] = []
    for pt in aurora.kp_forecast:
        pt_start = _parse_utc(pt.time_utc)
        if pt_start is None or pt.kp < thresholds.aurora_kp_min:
            continue
        pt_end = pt_start + timedelta(hours=3)
        if not _intervals_overlap(pt_start, pt_end, night.view_start, night.end):
            continue
        if night.is_current and rt.ovation_quiet and pt_end <= now_utc + _OVATION_HORIZON:
            continue  # Block lies within OVATION's range, which says quiet.
        forecast_kps.append(pt.kp)
    if forecast_kps:
        max_kp = max(forecast_kps)
        best_kp = max_kp if best_kp is None else max(best_kp, max_kp)
        triggers.append(f"forecast Kp {max_kp:.1f}")
        strong |= max_kp >= thresholds.aurora_prime_kp_min

    swpc = _swpc_level_for_night(aurora, night, watch_levels=watch_levels, rt=rt, now_utc=now_utc)
    if swpc is not None and swpc[0] >= thresholds.aurora_g_scale_min:
        level, kind = swpc
        best_g = level if best_g is None else max(best_g, level)
        triggers.append(f"SWPC G{level} {kind}")
        strong |= level >= thresholds.aurora_prime_g_scale_min

    if not triggers or not night.cloud_ok(thresholds.aurora_max_cloud_cover_pct):
        return None

    is_prime = (
        strong
        and night.cloud_prime(thresholds.aurora_prime_max_cloud_cover_pct)
        and night.effective_moon_pct <= thresholds.aurora_prime_max_moon_pct
    )
    if best_kp is not None:
        metrics["kp"] = round_opt(best_kp, 2)
    if best_g is not None:
        metrics["g_scale"] = best_g

    return SyntheticAlert(
        id=f"aurora-viewing-{night.night_of}",
        category="aurora",
        severity="prime" if is_prime else "advisory",
        tone="opportunity",
        title="Prime Aurora Viewing Opportunity" if is_prime else "Aurora Viewing Opportunity",
        summary=f"Geomagnetic activity ({', '.join(triggers)}) with {night.conditions_text()}.",
        valid_from_utc=night.window.start_utc,
        valid_until_utc=night.window.end_utc,
        metrics={**night.metrics(), **metrics, "triggers": triggers},
    )


def evaluate_aurora_alerts(
    *,
    aurora: AuroraSection | None,
    astronomy: AstronomySection | None,
    forecast: ForecastSection,
    current: CurrentConditions,
    now_utc: datetime,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
) -> list[SyntheticAlert]:
    """Aurora Viewing Opportunity alerts, one per qualifying night within the lookahead."""
    if aurora is None or astronomy is None:
        return []
    nights = _upcoming_nights(
        astronomy,
        forecast=forecast,
        current=current,
        now_utc=now_utc,
        max_nights=thresholds.aurora_lookahead_nights,
    )
    rt = _aurora_now(aurora, now_utc, thresholds)
    watch_levels = _watch_levels_by_day(aurora)
    alerts: list[SyntheticAlert] = []
    for night in nights:
        alert = _evaluate_aurora_night(
            aurora=aurora,
            night=night,
            rt=rt,
            watch_levels=watch_levels,
            now_utc=now_utc,
            thresholds=thresholds,
        )
        if alert is not None:
            alerts.append(alert)
    return alerts


# ---------------------------------------------------------------------------
# Meteor showers
# ---------------------------------------------------------------------------


def _shower_peak(shower: MeteorShowerItem) -> tuple[datetime, float] | None:
    """Peak instant and peak duration (hours); date-only peaks assume noon UTC and >= 24h."""
    peak = _parse_utc(shower.peak_utc)
    if peak is not None:
        return peak, max(shower.peak_duration_hours, 1.0)
    try:
        peak_date = date.fromisoformat(shower.peak_date)
    except ValueError:
        return None
    return datetime.combine(peak_date, time(12), timezone.utc), max(shower.peak_duration_hours, 24.0)


def _shower_activity(shower: MeteorShowerItem, start: datetime, end: datetime) -> tuple[float, float] | None:
    """Estimated best ZHR during [start, end) and hours from the peak.

    Activity falls off exponentially from the peak, halving every ``peak_duration_hours / 2``,
    and is zero outside the shower's active dates.
    """
    resolved = _shower_peak(shower)
    if resolved is None:
        return None
    peak, duration_h = resolved
    try:
        active_from = datetime.combine(date.fromisoformat(shower.active_start), time(0), timezone.utc)
        active_to = datetime.combine(date.fromisoformat(shower.active_end), time(0), timezone.utc) + timedelta(days=1)
    except ValueError:
        return None
    if not _intervals_overlap(active_from, active_to, start, end):
        return None
    if start <= peak <= end:
        offset_h = 0.0
    else:
        offset_h = min(abs((peak - start).total_seconds()), abs((peak - end).total_seconds())) / 3600.0
    return shower.zhr * 0.5 ** (offset_h / (duration_h / 2.0)), offset_h


def evaluate_meteor_shower_alerts(
    *,
    astronomy: AstronomySection | None,
    forecast: ForecastSection,
    current: CurrentConditions,
    now_utc: datetime,
    thresholds: AlertThresholds = DEFAULT_ALERT_THRESHOLDS,
) -> list[SyntheticAlert]:
    """Meteor Shower Viewing Opportunity alerts, one per shower per qualifying night."""
    if astronomy is None or not astronomy.meteor_showers:
        return []
    nights = _upcoming_nights(
        astronomy,
        forecast=forecast,
        current=current,
        now_utc=now_utc,
        max_nights=thresholds.meteor_lookahead_nights,
    )

    alerts: list[SyntheticAlert] = []
    for night in nights:
        if not night.cloud_ok(thresholds.meteor_max_cloud_cover_pct):
            continue
        if night.effective_moon_pct > thresholds.meteor_max_moon_pct:
            continue
        for shower in astronomy.meteor_showers:
            activity = _shower_activity(shower, night.view_start, night.end)
            if activity is None or activity[0] < thresholds.meteor_min_zhr:
                continue
            expected_zhr, offset_h = activity
            resolved = _shower_peak(shower)
            half_peak_h = resolved[1] / 2.0 if resolved is not None else 0.0
            is_prime = (
                expected_zhr >= thresholds.meteor_prime_min_zhr
                and night.cloud_prime(thresholds.meteor_prime_max_cloud_cover_pct)
                and night.effective_moon_pct <= thresholds.meteor_prime_max_moon_pct
            )
            metrics: dict[str, Any] = {
                **night.metrics(),
                "code": shower.code,
                "zhr": shower.zhr,
                "expected_zhr": round(expected_zhr),
                "hours_from_peak": round_opt(offset_h, 1),
                "peak_overlaps_darkness": offset_h <= half_peak_h,
                "days_to_peak": shower.days_to_peak,
                "details_url": shower.details_url,
            }
            if shower.peak_utc is not None:
                metrics["peak_utc"] = shower.peak_utc
            alerts.append(
                SyntheticAlert(
                    id=f"meteor-shower-{shower.code.lower()}-{night.night_of}",
                    category="meteor_shower",
                    severity="prime" if is_prime else "advisory",
                    tone="opportunity",
                    title=(
                        f"Prime {shower.name} Meteor Shower Viewing"
                        if is_prime
                        else f"{shower.name} Meteor Shower Viewing Opportunity"
                    ),
                    summary=(
                        f"{shower.name} at ~{expected_zhr:.0f}/h (peak ZHR {shower.zhr}) with "
                        f"{night.conditions_text()}."
                    ),
                    valid_from_utc=night.window.start_utc,
                    valid_until_utc=night.window.end_utc,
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
    lambda ctx: evaluate_aurora_alerts(
        aurora=ctx.aurora,
        astronomy=ctx.astronomy,
        forecast=ctx.forecast,
        current=ctx.current,
        now_utc=ctx.now_utc,
        thresholds=ctx.thresholds,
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
