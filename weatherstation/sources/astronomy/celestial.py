"""Local sun, twilight, darkness window, and moon calculations via astral."""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from astral import Observer
from astral.moon import elevation as astral_moon_elevation
from astral.moon import moonrise as astral_moonrise
from astral.moon import moonset as astral_moonset
from astral.moon import phase as astral_moon_phase
from astral.sun import dawn as astral_dawn
from astral.sun import dusk as astral_dusk
from astral.sun import sunrise as astral_sunrise
from astral.sun import sunset as astral_sunset

from weatherstation_units import Length

from .models import DarknessKind, DarknessWindow, LunarDayTimes, SunMoonWindow

CIVIL_DEPRESSION = 6.0
NAUTICAL_DEPRESSION = 12.0
ASTRONOMICAL_DEPRESSION = 18.0


def _elevation_meters(elevation: Length | float | int) -> float:
    return elevation.m if isinstance(elevation, Length) else float(elevation)


def _to_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_sun_event(fn, observer: Observer, *, target_date: date, tz: ZoneInfo, **kwargs) -> datetime | None:
    try:
        return _to_utc(fn(observer, date=target_date, tzinfo=tz, **kwargs))
    except ValueError:
        return None


def _safe_moon_event(fn, observer: Observer, *, target_date: date, tz: ZoneInfo) -> datetime | None:
    try:
        return _to_utc(fn(observer, date=target_date, tzinfo=tz))
    except ValueError:
        return None


def moon_illumination_from_phase(phase_days: float) -> float:
    """Convert astral's 0..28 moon phase value into illumination percentage (0..100)."""
    normalized = phase_days % 28.0
    fraction = 0.5 * (1.0 - math.cos(2.0 * math.pi * (normalized / 28.0)))
    return round(fraction * 100.0, 1)


def moon_phase_name(phase_days: float) -> str:
    """Map astral's 0..28 moon phase value to a standard 8-phase label."""
    p = phase_days % 28.0
    if p < 1.0 or p >= 27.0:
        return "New Moon"
    if p < 6.0:
        return "Waxing Crescent"
    if p < 8.0:
        return "First Quarter"
    if p < 13.0:
        return "Waxing Gibbous"
    if p < 15.0:
        return "Full Moon"
    if p < 20.0:
        return "Waning Gibbous"
    if p < 22.0:
        return "Last Quarter"
    return "Waning Crescent"


_MOON_SAMPLE_STEP = timedelta(minutes=15)


def _moon_up_fraction(observer: Observer, start: datetime, end: datetime) -> float:
    """Fraction of [start, end) with the moon's center above the horizon (15-minute sampling)."""
    samples = 0
    up = 0
    t = start
    while t < end:
        samples += 1
        if astral_moon_elevation(observer, t) > 0.0:
            up += 1
        t += _MOON_SAMPLE_STEP
    return round(up / samples, 2) if samples else 0.0


def _with_moon(observer: Observer, window: DarknessWindow, *, local_date: date, tz: ZoneInfo) -> DarknessWindow:
    midpoint = window.start + (window.end - window.start) / 2
    phase_days = float(astral_moon_phase(midpoint.astimezone(tz).date()))
    return DarknessWindow(
        start=window.start,
        end=window.end,
        kind=window.kind,
        local_date=local_date,
        moon_illumination_pct=moon_illumination_from_phase(phase_days),
        moon_up_fraction=_moon_up_fraction(observer, window.start, window.end),
    )


def _compute_tonight_darkness_window(
    observer: Observer,
    *,
    local_date: date,
    tz: ZoneInfo,
    sunset_utc: datetime | None,
) -> DarknessWindow | None:
    """Compute tonight's continuous dark window starting after local_date's sunset.

    Near the summer solstice at ~47.35N, astronomical dusk can occur after local
    midnight (which astral attributes to local_date + 1 or wraps before sunset)
    or never reach -18 degrees. Falls back from astronomical -> nautical -> civil.
    """
    next_date = local_date + timedelta(days=1)
    levels: tuple[tuple[DarknessKind, float], ...] = (
        ("astronomical", ASTRONOMICAL_DEPRESSION),
        ("nautical", NAUTICAL_DEPRESSION),
        ("civil", CIVIL_DEPRESSION),
    )

    for kind, depression in levels:
        dusk_same = _safe_sun_event(astral_dusk, observer, target_date=local_date, tz=tz, depression=depression)
        dusk_next = _safe_sun_event(astral_dusk, observer, target_date=next_date, tz=tz, depression=depression)
        dawn_next = _safe_sun_event(astral_dawn, observer, target_date=next_date, tz=tz, depression=depression)

        start = dusk_same
        if sunset_utc is not None and (start is None or start < sunset_utc):
            # Astronomical dusk crossed midnight into next_date.
            if dusk_next is not None and dusk_next >= sunset_utc:
                start = dusk_next
            else:
                start = None

        if start is not None and dawn_next is not None and start < dawn_next:
            window = DarknessWindow(start=start, end=dawn_next, kind=kind)
            return _with_moon(observer, window, local_date=local_date, tz=tz)

    return None


def compute_sun_moon(
    latitude: float,
    longitude: float,
    *,
    elevation: Length | float | int = 0.0,
    tz_name: str = "America/Los_Angeles",
    target_date: date | None = None,
    now: datetime | None = None,
) -> SunMoonWindow:
    """Compute sunrise/sunset, twilight, tonight's darkness window, and moon data."""
    tz = ZoneInfo(tz_name)
    if target_date is None:
        ref_now = now if now is not None else datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        local_date = ref_now.astimezone(tz).date()
    else:
        local_date = target_date

    observer = Observer(
        latitude=latitude,
        longitude=longitude,
        elevation=_elevation_meters(elevation),
    )

    sunrise_utc = _safe_sun_event(astral_sunrise, observer, target_date=local_date, tz=tz)
    sunset_utc = _safe_sun_event(astral_sunset, observer, target_date=local_date, tz=tz)
    civil_dawn_utc = _safe_sun_event(astral_dawn, observer, target_date=local_date, tz=tz, depression=CIVIL_DEPRESSION)
    civil_dusk_utc = _safe_sun_event(astral_dusk, observer, target_date=local_date, tz=tz, depression=CIVIL_DEPRESSION)
    nautical_dawn_utc = _safe_sun_event(
        astral_dawn, observer, target_date=local_date, tz=tz, depression=NAUTICAL_DEPRESSION
    )
    nautical_dusk_utc = _safe_sun_event(
        astral_dusk, observer, target_date=local_date, tz=tz, depression=NAUTICAL_DEPRESSION
    )
    astro_dawn_utc = _safe_sun_event(
        astral_dawn, observer, target_date=local_date, tz=tz, depression=ASTRONOMICAL_DEPRESSION
    )
    astro_dusk_utc = _safe_sun_event(
        astral_dusk, observer, target_date=local_date, tz=tz, depression=ASTRONOMICAL_DEPRESSION
    )

    darkness = _compute_tonight_darkness_window(
        observer,
        local_date=local_date,
        tz=tz,
        sunset_utc=sunset_utc,
    )

    moonrise_utc = _safe_moon_event(astral_moonrise, observer, target_date=local_date, tz=tz)
    moonset_utc = _safe_moon_event(astral_moonset, observer, target_date=local_date, tz=tz)
    phase_days = float(astral_moon_phase(local_date))

    return SunMoonWindow(
        local_date=local_date,
        timezone_name=tz_name,
        sunrise=sunrise_utc,
        sunset=sunset_utc,
        civil_dawn=civil_dawn_utc,
        civil_dusk=civil_dusk_utc,
        nautical_dawn=nautical_dawn_utc,
        nautical_dusk=nautical_dusk_utc,
        astronomical_dawn=astro_dawn_utc,
        astronomical_dusk=astro_dusk_utc,
        darkness_window=darkness,
        moonrise=moonrise_utc,
        moonset=moonset_utc,
        moon_phase_days=round(phase_days, 2),
        moon_phase_name=moon_phase_name(phase_days),
        moon_illumination_pct=moon_illumination_from_phase(phase_days),
    )


def compute_darkness_window_for_date(
    latitude: float,
    longitude: float,
    target_date: date,
    *,
    elevation: Length | float | int = 0.0,
    tz_name: str = "America/Los_Angeles",
) -> DarknessWindow | None:
    """Compute the continuous nighttime darkness window starting after target_date's sunset."""
    tz = ZoneInfo(tz_name)
    observer = Observer(
        latitude=latitude,
        longitude=longitude,
        elevation=_elevation_meters(elevation),
    )
    sunset_utc = _safe_sun_event(astral_sunset, observer, target_date=target_date, tz=tz)
    return _compute_tonight_darkness_window(
        observer,
        local_date=target_date,
        tz=tz,
        sunset_utc=sunset_utc,
    )


def compute_darkness_windows(
    latitude: float,
    longitude: float,
    start_date: date,
    *,
    days: int = 4,
    elevation: Length | float | int = 0.0,
    tz_name: str = "America/Los_Angeles",
) -> tuple[DarknessWindow, ...]:
    """Compute consecutive nighttime darkness windows starting on start_date."""
    if days <= 0:
        return ()
    tz = ZoneInfo(tz_name)
    observer = Observer(
        latitude=latitude,
        longitude=longitude,
        elevation=_elevation_meters(elevation),
    )
    windows: list[DarknessWindow] = []
    for offset in range(days):
        d = start_date + timedelta(days=offset)
        sunset_utc = _safe_sun_event(astral_sunset, observer, target_date=d, tz=tz)
        window = _compute_tonight_darkness_window(
            observer,
            local_date=d,
            tz=tz,
            sunset_utc=sunset_utc,
        )
        if window is not None:
            windows.append(window)
    return tuple(windows)


def compute_lunar_times(
    latitude: float,
    longitude: float,
    start_date: date,
    *,
    days: int = 3,
    elevation: Length | float | int = 0.0,
    tz_name: str = "America/Los_Angeles",
) -> tuple[LunarDayTimes, ...]:
    """Compute consecutive local-date UTC moonrise/moonset times starting on start_date."""
    if days <= 0:
        return ()
    tz = ZoneInfo(tz_name)
    observer = Observer(
        latitude=latitude,
        longitude=longitude,
        elevation=_elevation_meters(elevation),
    )
    items: list[LunarDayTimes] = []
    for offset in range(days):
        d = start_date + timedelta(days=offset)
        items.append(
            LunarDayTimes(
                local_date=d,
                moonrise=_safe_moon_event(astral_moonrise, observer, target_date=d, tz=tz),
                moonset=_safe_moon_event(astral_moonset, observer, target_date=d, tz=tz),
            )
        )
    return tuple(items)
