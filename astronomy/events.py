"""Embedded IMO / IAU MDC annual catalog of major Northern Hemisphere meteor showers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from astral.moon import phase as astral_moon_phase

from .celestial import moon_illumination_from_phase
from .models import MeteorShowerEvent, MeteorShowerStatus, MoonInterference


@dataclass(frozen=True, slots=True)
class _ShowerCatalogEntry:
    code: str
    name: str
    start_month: int
    start_day: int
    end_month: int
    end_day: int
    peak_month: int
    peak_day: int
    zhr: int
    viewing_note: str
    details_url: str


METEOR_SHOWER_CATALOG: tuple[_ShowerCatalogEntry, ...] = (
    _ShowerCatalogEntry(
        code="QUA",
        name="Quadrantids",
        start_month=12,
        start_day=28,
        end_month=1,
        end_day=12,
        peak_month=1,
        peak_day=3,
        zhr=120,
        viewing_note="Sharp, brief peak; best after midnight toward the northeast.",
        details_url="https://www.imo.net/resources/calendar/#qua",
    ),
    _ShowerCatalogEntry(
        code="LYR",
        name="Lyrids",
        start_month=4,
        start_day=14,
        end_month=4,
        end_day=30,
        peak_month=4,
        peak_day=22,
        zhr=18,
        viewing_note="Fast, bright meteors with occasional fireballs; best after midnight.",
        details_url="https://www.imo.net/resources/calendar/#lyr",
    ),
    _ShowerCatalogEntry(
        code="ETA",
        name="Eta Aquariids",
        start_month=4,
        start_day=19,
        end_month=5,
        end_day=28,
        peak_month=5,
        peak_day=6,
        zhr=50,
        viewing_note="Low radiant at 47°N; best in the pre-dawn hours toward the southeast.",
        details_url="https://www.imo.net/resources/calendar/#eta",
    ),
    _ShowerCatalogEntry(
        code="SDA",
        name="Southern Delta Aquariids",
        start_month=7,
        start_day=12,
        end_month=8,
        end_day=23,
        peak_month=7,
        peak_day=30,
        zhr=25,
        viewing_note="Faint meteors from a low southern radiant; overlaps early Perseids.",
        details_url="https://www.imo.net/resources/calendar/#sda",
    ),
    _ShowerCatalogEntry(
        code="PER",
        name="Perseids",
        start_month=7,
        start_day=17,
        end_month=8,
        end_day=24,
        peak_month=8,
        peak_day=12,
        zhr=100,
        viewing_note="Prime summer Northern Hemisphere shower; strong after midnight.",
        details_url="https://www.imo.net/resources/calendar/#per",
    ),
    _ShowerCatalogEntry(
        code="DRA",
        name="Draconids",
        start_month=10,
        start_day=6,
        end_month=10,
        end_day=10,
        peak_month=10,
        peak_day=8,
        zhr=10,
        viewing_note="Slow meteors best viewed in the early evening right after dusk.",
        details_url="https://www.imo.net/resources/calendar/#dra",
    ),
    _ShowerCatalogEntry(
        code="ORI",
        name="Orionids",
        start_month=10,
        start_day=2,
        end_month=11,
        end_day=7,
        peak_month=10,
        peak_day=21,
        zhr=20,
        viewing_note="Fast meteors from Halley's Comet; best after midnight.",
        details_url="https://www.imo.net/resources/calendar/#ori",
    ),
    _ShowerCatalogEntry(
        code="TAU",
        name="Taurids",
        start_month=9,
        start_day=10,
        end_month=12,
        end_day=10,
        peak_month=11,
        peak_day=5,
        zhr=10,
        viewing_note="Broad, low-rate shower notable for slow, bright fireballs.",
        details_url="https://www.imo.net/resources/calendar/#sta",
    ),
    _ShowerCatalogEntry(
        code="LEO",
        name="Leonids",
        start_month=11,
        start_day=6,
        end_month=11,
        end_day=30,
        peak_month=11,
        peak_day=17,
        zhr=15,
        viewing_note="Very fast meteors; best between midnight and dawn.",
        details_url="https://www.imo.net/resources/calendar/#leo",
    ),
    _ShowerCatalogEntry(
        code="GEM",
        name="Geminids",
        start_month=12,
        start_day=4,
        end_month=12,
        end_day=20,
        peak_month=12,
        peak_day=13,
        zhr=120,
        viewing_note="Most reliable annual shower; active from mid-evening through dawn.",
        details_url="https://www.imo.net/resources/calendar/#gem",
    ),
    _ShowerCatalogEntry(
        code="URS",
        name="Ursids",
        start_month=12,
        start_day=17,
        end_month=12,
        end_day=26,
        peak_month=12,
        peak_day=22,
        zhr=10,
        viewing_note="Circumpolar radiant at 47°N; modest winter rates near solstice.",
        details_url="https://www.imo.net/resources/calendar/#urs",
    ),
)


def classify_moon_interference(illumination_pct: float) -> MoonInterference:
    """Rate moonlight interference for meteor observing from illumination percentage."""
    if illumination_pct <= 30.0:
        return "low"
    if illumination_pct <= 65.0:
        return "moderate"
    return "high"


def _instantiate_window(entry: _ShowerCatalogEntry, peak_year: int) -> tuple[date, date, date]:
    """Resolve (active_start, peak_date, active_end) for a shower peaking in peak_year."""
    peak_date = date(peak_year, entry.peak_month, entry.peak_day)
    start_year = peak_year - 1 if entry.start_month > entry.peak_month else peak_year
    end_year = peak_year + 1 if entry.end_month < entry.peak_month else peak_year
    return (
        date(start_year, entry.start_month, entry.start_day),
        peak_date,
        date(end_year, entry.end_month, entry.end_day),
    )


def get_meteor_showers(
    reference_date: date,
    *,
    upcoming_days: int = 14,
    peak_window_days: int = 2,
) -> tuple[MeteorShowerEvent, ...]:
    """Return active and upcoming major Northern Hemisphere meteor showers."""
    if upcoming_days < 0:
        raise ValueError("upcoming_days must be >= 0")
    if peak_window_days < 0:
        raise ValueError("peak_window_days must be >= 0")

    events: list[MeteorShowerEvent] = []
    seen_codes: set[str] = set()

    for entry in METEOR_SHOWER_CATALOG:
        # Check current year and adjacent year for year-boundary showers (e.g., Quadrantids).
        for candidate_year in (reference_date.year, reference_date.year + 1):
            active_start, peak_date, active_end = _instantiate_window(entry, candidate_year)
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

            events.append(
                MeteorShowerEvent(
                    code=entry.code,
                    name=entry.name,
                    active_start=active_start,
                    active_end=active_end,
                    peak_date=peak_date,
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
