"""IMO / IAU MDC meteor shower catalog with optional monthly cached refresh from meteorshowercal.com."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from astral.moon import phase as astral_moon_phase

from weatherstation.formatting import atomic_write_text, utc_now
from weatherstation.http import request_with_retry

from .celestial import moon_illumination_from_phase
from .models import DarknessWindow, MeteorShowerEvent, MeteorShowerStatus, MoonInterference

DEFAULT_METEOR_SHOWER_CATALOG_URL = "https://meteorshowercal.com/api/v1/showers"
DEFAULT_METEOR_CACHE_MAX_AGE_DAYS = 30
_DEFAULT_USER_AGENT = "WeatherStation/0.1"


@dataclass(frozen=True, slots=True)
class MeteorShowerCatalogEntry:
    """Annual meteor shower definition (fixed date or exact solar-longitude peak)."""

    code: str
    name: str
    start_month: int
    start_day: int
    end_month: int
    end_day: int
    zhr: int
    details_url: str
    peak_month: int | None = None
    peak_day: int | None = None
    solar_longitude_peak: float | None = None
    peak_duration_hours: float = 24.0
    viewing_note: str = ""


METEOR_SHOWER_CATALOG: tuple[MeteorShowerCatalogEntry, ...] = (
    MeteorShowerCatalogEntry(
        code="QUA",
        name="Quadrantids",
        start_month=12,
        start_day=28,
        end_month=1,
        end_day=12,
        peak_month=1,
        peak_day=3,
        solar_longitude_peak=283.15,
        peak_duration_hours=6.0,
        zhr=120,
        viewing_note="Sharp, brief peak (~6h); best after midnight toward the northeast.",
        details_url="https://www.imo.net/resources/calendar/#qua",
    ),
    MeteorShowerCatalogEntry(
        code="LYR",
        name="Lyrids",
        start_month=4,
        start_day=14,
        end_month=4,
        end_day=30,
        peak_month=4,
        peak_day=22,
        solar_longitude_peak=32.32,
        peak_duration_hours=12.0,
        zhr=18,
        viewing_note="Fast, bright meteors with occasional fireballs; best after midnight.",
        details_url="https://www.imo.net/resources/calendar/#lyr",
    ),
    MeteorShowerCatalogEntry(
        code="ETA",
        name="Eta Aquariids",
        start_month=4,
        start_day=19,
        end_month=5,
        end_day=28,
        peak_month=5,
        peak_day=6,
        solar_longitude_peak=45.5,
        peak_duration_hours=48.0,
        zhr=50,
        viewing_note="Low radiant at 47°N; best in the pre-dawn hours toward the southeast.",
        details_url="https://www.imo.net/resources/calendar/#eta",
    ),
    MeteorShowerCatalogEntry(
        code="SDA",
        name="Southern Delta Aquariids",
        start_month=7,
        start_day=12,
        end_month=8,
        end_day=23,
        peak_month=7,
        peak_day=30,
        solar_longitude_peak=127.0,
        peak_duration_hours=48.0,
        zhr=25,
        viewing_note="Faint meteors from a low southern radiant; overlaps early Perseids.",
        details_url="https://www.imo.net/resources/calendar/#sda",
    ),
    MeteorShowerCatalogEntry(
        code="PER",
        name="Perseids",
        start_month=7,
        start_day=17,
        end_month=8,
        end_day=24,
        peak_month=8,
        peak_day=12,
        solar_longitude_peak=140.0,
        peak_duration_hours=24.0,
        zhr=100,
        viewing_note="Prime summer Northern Hemisphere shower; strong after midnight.",
        details_url="https://www.imo.net/resources/calendar/#per",
    ),
    MeteorShowerCatalogEntry(
        code="DRA",
        name="Draconids",
        start_month=10,
        start_day=6,
        end_month=10,
        end_day=10,
        peak_month=10,
        peak_day=8,
        solar_longitude_peak=195.4,
        peak_duration_hours=4.0,
        zhr=10,
        viewing_note="Slow meteors with a brief peak; best in the early evening right after dusk.",
        details_url="https://www.imo.net/resources/calendar/#dra",
    ),
    MeteorShowerCatalogEntry(
        code="ORI",
        name="Orionids",
        start_month=10,
        start_day=2,
        end_month=11,
        end_day=7,
        peak_month=10,
        peak_day=21,
        solar_longitude_peak=208.0,
        peak_duration_hours=24.0,
        zhr=20,
        viewing_note="Fast meteors from Halley's Comet; best after midnight.",
        details_url="https://www.imo.net/resources/calendar/#ori",
    ),
    MeteorShowerCatalogEntry(
        code="TAU",
        name="Taurids",
        start_month=9,
        start_day=10,
        end_month=12,
        end_day=10,
        peak_month=11,
        peak_day=5,
        solar_longitude_peak=223.0,
        peak_duration_hours=120.0,
        zhr=10,
        viewing_note="Broad, low-rate shower notable for slow, bright fireballs.",
        details_url="https://www.imo.net/resources/calendar/#sta",
    ),
    MeteorShowerCatalogEntry(
        code="LEO",
        name="Leonids",
        start_month=11,
        start_day=6,
        end_month=11,
        end_day=30,
        peak_month=11,
        peak_day=17,
        solar_longitude_peak=235.27,
        peak_duration_hours=12.0,
        zhr=15,
        viewing_note="Very fast meteors; best between midnight and dawn.",
        details_url="https://www.imo.net/resources/calendar/#leo",
    ),
    MeteorShowerCatalogEntry(
        code="GEM",
        name="Geminids",
        start_month=12,
        start_day=4,
        end_month=12,
        end_day=20,
        peak_month=12,
        peak_day=13,
        solar_longitude_peak=262.2,
        peak_duration_hours=24.0,
        zhr=120,
        viewing_note="Most reliable annual shower; active from mid-evening through dawn.",
        details_url="https://www.imo.net/resources/calendar/#gem",
    ),
    MeteorShowerCatalogEntry(
        code="URS",
        name="Ursids",
        start_month=12,
        start_day=17,
        end_month=12,
        end_day=26,
        peak_month=12,
        peak_day=22,
        solar_longitude_peak=270.7,
        peak_duration_hours=12.0,
        zhr=10,
        viewing_note="Circumpolar radiant at 47°N; modest winter rates near solstice.",
        details_url="https://www.imo.net/resources/calendar/#urs",
    ),
)

_BUILTIN_NOTES_BY_CODE: dict[str, str] = {entry.code: entry.viewing_note for entry in METEOR_SHOWER_CATALOG}
_BUILTIN_PEAK_DURATION_BY_CODE: dict[str, float] = {
    entry.code: entry.peak_duration_hours for entry in METEOR_SHOWER_CATALOG
}


def sun_ecliptic_longitude(dt: datetime) -> float:
    """Compute apparent solar ecliptic longitude in degrees [0, 360) for a UTC datetime."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    j2000 = datetime(2000, 1, 1, 12, 0, tzinfo=timezone.utc)
    n = (dt - j2000).total_seconds() / 86400.0
    mean_long = (280.460 + 0.9856474 * n) % 360.0
    mean_anom = math.radians((357.528 + 0.9856003 * n) % 360.0)
    return (mean_long + 1.915 * math.sin(mean_anom) + 0.020 * math.sin(2.0 * mean_anom)) % 360.0


# General precession in ecliptic longitude (degrees per Julian year).
_PRECESSION_DEG_PER_YEAR = 50.29 / 3600.0


def solar_longitude_to_utc(target_deg: float, year: int) -> datetime:
    """Resolve the UTC instant when the Sun reaches J2000.0 solar longitude ``target_deg`` in ``year``.

    IMO/IAU shower peaks are given in J2000.0 coordinates, while ``sun_ecliptic_longitude``
    returns longitude of date, so the target is shifted by accumulated precession.
    """
    years_since_j2000 = year + 0.5 - 2000.0
    target = (target_deg + _PRECESSION_DEG_PER_YEAR * years_since_j2000) % 360.0
    approx_days = (target / 360.0) * 365.2422
    dt = datetime(year, 3, 20, 12, 0, tzinfo=timezone.utc) + timedelta(days=approx_days)
    if dt.year > year:
        dt -= timedelta(days=365.2422)
    elif dt.year < year:
        dt += timedelta(days=365.2422)

    for _ in range(5):
        cur = sun_ecliptic_longitude(dt)
        diff = ((target - cur + 180.0) % 360.0) - 180.0
        dt += timedelta(days=diff / 0.9856)
    return dt


def _parse_mm_dd(raw: str) -> tuple[int, int]:
    parts = raw.strip().split("-")
    if len(parts) != 2:
        raise ValueError(f"Expected MM-DD date string, got {raw!r}")
    month, day = int(parts[0]), int(parts[1])
    date(2024, month, day)  # validate month/day
    return month, day


def parse_remote_shower_catalog(payload: Any) -> tuple[MeteorShowerCatalogEntry, ...]:
    """Parse meteorshowercal.com /api/v1/showers JSON into typed catalog entries."""
    if not isinstance(payload, dict) or not isinstance(payload.get("showers"), list):
        raise ValueError("Expected JSON object with 'showers' list")

    entries: list[MeteorShowerCatalogEntry] = []
    for item in payload["showers"]:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip().upper()
        name = str(item.get("name") or "").strip()
        active = item.get("active")
        if not code or not name or not isinstance(active, dict):
            continue
        start_raw = active.get("start")
        end_raw = active.get("end")
        if not start_raw or not end_raw:
            continue
        start_month, start_day = _parse_mm_dd(str(start_raw))
        end_month, end_day = _parse_mm_dd(str(end_raw))

        zhr_raw = item.get("zhr")
        zhr = int(round(float(zhr_raw))) if zhr_raw is not None else 0
        sol_peak_raw = item.get("solLongPeak")
        sol_peak = float(sol_peak_raw) if sol_peak_raw is not None else None
        if sol_peak is None:
            continue

        url = str(item.get("url") or f"https://www.imo.net/resources/calendar/#{code.lower()}").strip()
        note = _BUILTIN_NOTES_BY_CODE.get(code, "Annual meteor shower; check link for radiant and hourly rates.")

        entries.append(
            MeteorShowerCatalogEntry(
                code=code,
                name=name,
                start_month=start_month,
                start_day=start_day,
                end_month=end_month,
                end_day=end_day,
                zhr=zhr,
                details_url=url,
                solar_longitude_peak=sol_peak,
                peak_duration_hours=_BUILTIN_PEAK_DURATION_BY_CODE.get(code, 24.0),
                viewing_note=note,
            )
        )

    if not entries:
        raise ValueError("Remote meteor shower catalog contained no valid showers")
    return tuple(entries)


def _read_cached_catalog(cache_path: Path) -> tuple[tuple[MeteorShowerCatalogEntry, ...], datetime] | None:
    if not cache_path.exists():
        return None
    raw = json.loads(cache_path.read_text(encoding="utf-8"))
    entries = parse_remote_shower_catalog(raw)
    mtime_utc = datetime.fromtimestamp(cache_path.stat().st_mtime, tz=timezone.utc)
    return entries, mtime_utc


def _write_cache_atomic(cache_path: Path, payload: dict[str, Any]) -> None:
    content = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    atomic_write_text(cache_path, content)


async def load_meteor_shower_catalog(
    cache_path: Path | str | None = None,
    *,
    max_age_days: int = DEFAULT_METEOR_CACHE_MAX_AGE_DAYS,
    url: str = DEFAULT_METEOR_SHOWER_CATALOG_URL,
    client: httpx.AsyncClient | None = None,
    timeout: float = 15.0,
    now: datetime | None = None,
) -> tuple[tuple[MeteorShowerCatalogEntry, ...], str | None]:
    """Load meteor shower catalog using a local disk cache refreshed at most every ``max_age_days``.

    When ``cache_path`` is omitted, returns the embedded catalog with zero network calls.
    When ``cache_path`` is fresh (< ``max_age_days`` old), returns the cached catalog with
    zero network calls. On refresh failure, falls back to stale cache or embedded catalog
    and returns the error message as the second tuple element.
    """
    if max_age_days < 1:
        raise ValueError("max_age_days must be >= 1")
    if cache_path is None:
        return METEOR_SHOWER_CATALOG, None

    path = Path(cache_path)
    ref_now = utc_now(now)

    stale_entries: tuple[MeteorShowerCatalogEntry, ...] | None = None
    try:
        cached = _read_cached_catalog(path)
        if cached is not None:
            entries, cached_at = cached
            if ref_now - cached_at < timedelta(days=max_age_days):
                return entries, None
            stale_entries = entries
    except (OSError, ValueError, TypeError):
        stale_entries = None

    owns_client = client is None
    http_client = client or httpx.AsyncClient(
        timeout=timeout,
        headers={"User-Agent": _DEFAULT_USER_AGENT, "Accept": "application/json"},
    )
    try:
        response = await request_with_retry(
            http_client,
            "GET",
            url,
            headers={"User-Agent": _DEFAULT_USER_AGENT, "Accept": "application/json"},
            max_retries=1,
            retry_backoff_seconds=0.5,
        )
        if response.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {response.status_code} fetching meteor catalog",
                request=response.request,
                response=response,
            )
        payload = response.json()
        entries = parse_remote_shower_catalog(payload)
        _write_cache_atomic(path, payload)
        return entries, None
    except Exception as exc:
        fallback = stale_entries if stale_entries is not None else METEOR_SHOWER_CATALOG
        return fallback, f"Meteor catalog refresh failed ({url}): {exc}"
    finally:
        if owns_client:
            await http_client.aclose()


def classify_moon_interference(illumination_pct: float) -> MoonInterference:
    """Rate moonlight interference for meteor observing from illumination percentage."""
    if illumination_pct <= 30.0:
        return "low"
    if illumination_pct <= 65.0:
        return "moderate"
    return "high"


def peak_overlaps_darkness(
    peak_utc: datetime | None,
    peak_duration_hours: float,
    darkness_window: DarknessWindow | None,
) -> bool | None:
    """Return True if [peak_utc - duration/2, peak_utc + duration/2] overlaps darkness_window."""
    if peak_utc is None or darkness_window is None:
        return None
    half = timedelta(hours=max(0.0, peak_duration_hours) / 2.0)
    peak_start = peak_utc - half
    peak_end = peak_utc + half
    return peak_start <= darkness_window.end and peak_end >= darkness_window.start


def _instantiate_window(
    entry: MeteorShowerCatalogEntry,
    peak_year: int,
) -> tuple[date, date, date, datetime | None]:
    """Resolve (active_start, peak_date, active_end, peak_utc) for a shower peaking in peak_year."""
    if entry.solar_longitude_peak is not None:
        peak_utc: datetime | None = solar_longitude_to_utc(entry.solar_longitude_peak, peak_year)
        peak_date = peak_utc.date()
    elif entry.peak_month is not None and entry.peak_day is not None:
        peak_utc = None
        peak_date = date(peak_year, entry.peak_month, entry.peak_day)
    else:
        raise ValueError(f"Shower {entry.code} has neither solar_longitude_peak nor peak_month/peak_day")

    start_year = peak_year - 1 if entry.start_month > peak_date.month else peak_year
    end_year = peak_year + 1 if entry.end_month < peak_date.month else peak_year
    return (
        date(start_year, entry.start_month, entry.start_day),
        peak_date,
        date(end_year, entry.end_month, entry.end_day),
        peak_utc,
    )


def _resolve_peak_darkness(
    peak_date: date,
    peak_utc: datetime | None,
    peak_duration_hours: float,
    darkness_window_for_date: Callable[[date], DarknessWindow | None] | None,
) -> tuple[DarknessWindow | None, bool | None]:
    """Find the peak night's darkness window and whether the peak occurs during darkness."""
    if darkness_window_for_date is None:
        return None, None

    if peak_utc is None:
        return darkness_window_for_date(peak_date), None

    candidates: list[DarknessWindow] = []
    for offset in (-1, 0, 1):
        win = darkness_window_for_date(peak_date + timedelta(days=offset))
        if win is not None:
            candidates.append(win)

    if not candidates:
        return None, False

    for win in candidates:
        if peak_overlaps_darkness(peak_utc, peak_duration_hours, win) is True:
            return win, True

    # Pick the darkness window whose midpoint is closest to peak_utc.
    closest = min(
        candidates,
        key=lambda w: abs(((w.start + (w.end - w.start) / 2) - peak_utc).total_seconds()),
    )
    return closest, False


def get_meteor_showers(
    reference_date: date,
    *,
    upcoming_days: int = 14,
    peak_window_days: int = 2,
    catalog: tuple[MeteorShowerCatalogEntry, ...] | None = None,
    darkness_window: DarknessWindow | None = None,
    darkness_window_for_date: Callable[[date], DarknessWindow | None] | None = None,
) -> tuple[MeteorShowerEvent, ...]:
    """Return active and upcoming major Northern Hemisphere meteor showers."""
    if upcoming_days < 0:
        raise ValueError("upcoming_days must be >= 0")
    if peak_window_days < 0:
        raise ValueError("peak_window_days must be >= 0")

    entries = catalog if catalog is not None else METEOR_SHOWER_CATALOG
    events: list[MeteorShowerEvent] = []
    seen_codes: set[str] = set()

    for entry in entries:
        # Check adjacent years for year-boundary showers (e.g., Quadrantids).
        for candidate_year in (reference_date.year - 1, reference_date.year, reference_date.year + 1):
            active_start, peak_date, active_end, peak_utc = _instantiate_window(entry, candidate_year)
            is_active = active_start <= reference_date <= active_end
            days_to_start = (active_start - reference_date).days
            days_to_peak = (peak_date - reference_date).days
            is_upcoming = (not is_active) and (
                (0 < days_to_start <= upcoming_days) or (0 < days_to_peak <= upcoming_days)
            )
            if not is_active and not is_upcoming:
                continue
            if entry.code in seen_codes:
                continue
            seen_codes.add(entry.code)

            if is_active and abs(days_to_peak) <= peak_window_days:
                status: MeteorShowerStatus = "peak"
            elif is_active:
                status = "active"
            else:
                status = "upcoming"

            moon_eval_date = reference_date if is_active else peak_date
            illum = moon_illumination_from_phase(float(astral_moon_phase(moon_eval_date)))

            peak_darkness_window, peak_occurs_in_darkness = _resolve_peak_darkness(
                peak_date,
                peak_utc,
                entry.peak_duration_hours,
                darkness_window_for_date,
            )

            events.append(
                MeteorShowerEvent(
                    code=entry.code,
                    name=entry.name,
                    active_start=active_start,
                    active_end=active_end,
                    peak_date=peak_date,
                    peak_utc=peak_utc,
                    peak_duration_hours=entry.peak_duration_hours,
                    peak_overlaps_darkness=peak_overlaps_darkness(
                        peak_utc,
                        entry.peak_duration_hours,
                        darkness_window,
                    ),
                    peak_darkness_window=peak_darkness_window,
                    peak_occurs_in_darkness=peak_occurs_in_darkness,
                    zhr=entry.zhr,
                    status=status,
                    days_to_peak=days_to_peak,
                    moon_illumination_pct=illum,
                    moon_interference=classify_moon_interference(illum),
                    viewing_note=entry.viewing_note,
                    details_url=entry.details_url,
                )
            )

    status_rank = {"peak": 0, "active": 1, "upcoming": 2}
    events.sort(key=lambda e: (status_rank[e.status], abs(e.days_to_peak), -e.zhr, e.code))
    return tuple(events)
