"""Typed frozen models for aurora, space weather, sun/moon windows, and meteor showers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

KpStatus = Literal["observed", "estimated", "predicted"]
DarknessKind = Literal["astronomical", "nautical", "civil"]
MeteorShowerStatus = Literal["peak", "active", "upcoming"]
MoonInterference = Literal["low", "moderate", "high"]
GeomagneticAlertKind = Literal["watch", "warning", "alert", "summary", "other"]


@dataclass(frozen=True, slots=True)
class KpForecastPoint:
    """Single 3-hour planetary K-index observation or forecast entry (UTC)."""

    time: datetime
    kp: float
    status: KpStatus
    noaa_scale: str | None = None


@dataclass(frozen=True, slots=True)
class GeomagneticAlert:
    """Active geomagnetic watch, warning, or alert from NOAA SWPC."""

    product_id: str
    issue_time: datetime
    headline: str
    message: str
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    kind: GeomagneticAlertKind = "other"
    # Highest NOAA G level stated (G-category or K-index - 4); 0 = below G1; None = no level.
    g_scale: int | None = None
    # Watches only: predicted G level per UTC day (0 = below G1).
    daily_g_scale: tuple[tuple[date, int], ...] = ()


@dataclass(frozen=True, slots=True)
class SolarWindSummary:
    """Latest real-time solar wind magnetic field and plasma summary (SWPC RTSW)."""

    observed_at: datetime | None = None
    bz_gsm_nt: float | None = None
    bt_nt: float | None = None
    speed_kms: float | None = None
    density_p_cm3: float | None = None
    source: str | None = None


@dataclass(frozen=True, slots=True)
class OvationSummary:
    """Local and northern-horizon aurora probabilities from NOAA OVATION."""

    site_lon_360: int
    site_lat: int
    observation_time: datetime | None = None
    forecast_time: datetime | None = None
    overhead_probability: int | None = None
    north_horizon_max_probability: int | None = None


@dataclass(frozen=True, slots=True)
class AuroraSnapshot:
    """Aggregated aurora and geomagnetic snapshot from NOAA SWPC."""

    fetched_at: datetime
    observed_kp: float | None = None
    observed_kp_time: datetime | None = None
    current_g_scale: int | None = None
    current_g_text: str | None = None
    forecast_g_scale_max: int | None = None
    forecast_kp_max: float | None = None
    kp_forecast: tuple[KpForecastPoint, ...] = ()
    active_alerts: tuple[GeomagneticAlert, ...] = ()
    ovation: OvationSummary | None = None
    solar_wind: SolarWindSummary | None = None
    feed_errors: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DarknessWindow:
    """Continuous local nighttime darkness window across midnight (UTC bounds)."""

    start: datetime
    end: datetime
    kind: DarknessKind
    local_date: date | None = None  # Local calendar date of the evening the window begins.
    moon_illumination_pct: float | None = None
    moon_up_fraction: float | None = None  # Fraction of the window with the moon above the horizon.


@dataclass(frozen=True, slots=True)
class SunMoonWindow:
    """Sunrise/sunset, twilight, tonight's darkness window, and moon state (all times UTC)."""

    local_date: date
    timezone_name: str
    sunrise: datetime | None
    sunset: datetime | None
    civil_dawn: datetime | None
    civil_dusk: datetime | None
    nautical_dawn: datetime | None
    nautical_dusk: datetime | None
    astronomical_dawn: datetime | None
    astronomical_dusk: datetime | None
    darkness_window: DarknessWindow | None
    moonrise: datetime | None
    moonset: datetime | None
    moon_phase_days: float
    moon_phase_name: str
    moon_illumination_pct: float


@dataclass(frozen=True, slots=True)
class MeteorShowerEvent:
    """Active or upcoming major Northern Hemisphere meteor shower."""

    code: str
    name: str
    active_start: date
    active_end: date
    peak_date: date
    zhr: int
    status: MeteorShowerStatus
    days_to_peak: int
    moon_illumination_pct: float
    moon_interference: MoonInterference
    viewing_note: str
    details_url: str
    peak_utc: datetime | None = None
    peak_duration_hours: float = 24.0
    peak_overlaps_darkness: bool | None = None
    peak_darkness_window: DarknessWindow | None = None
    peak_occurs_in_darkness: bool | None = None


@dataclass(frozen=True, slots=True)
class LunarDayTimes:
    """UTC moonrise and moonset times for a single local calendar date."""

    local_date: date
    moonrise: datetime | None
    moonset: datetime | None


@dataclass(frozen=True, slots=True)
class AstronomySnapshot:
    """Combined night-sky snapshot (sun/moon, aurora, and meteor showers)."""

    fetched_at: datetime
    sun_moon: SunMoonWindow
    aurora: AuroraSnapshot | None = None
    meteor_showers: tuple[MeteorShowerEvent, ...] = ()
    upcoming_darkness_windows: tuple[DarknessWindow, ...] = ()
    upcoming_lunar_times: tuple[LunarDayTimes, ...] = ()
