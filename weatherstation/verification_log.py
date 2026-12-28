"""Pi-local SQLite archive and accuracy scoring for issued forecasts vs. ground-truth observations."""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from weatherstation_units import CANONICAL_METRIC_UNITS, Length, Speed, Temperature

from .formatting import round_opt, to_utc_iso
from .schema import NWSZoneForecast, WeatherSnapshot

logger = logging.getLogger(__name__)

LEAD_BUCKET_ORDER: tuple[str, ...] = ("0-24h", "24-48h", "48-72h", "72h+")

DAILY_METRICS: frozenset[str] = frozenset(
    {
        "temperature_max",
        "temperature_min",
        "precipitation_daily",
        "snowfall_daily",
        "wind_speed_max",
    }
)

# Ground-truth sensor preference when multiple sensors observe the same metric at the same time.
_OBS_SOURCE_PRIORITY: dict[str, int] = {
    "cwop": 0,
    "snotel": 1,
}

_WEEKDAY_MAP: dict[str, int] = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

# NWS zone prose patterns for numeric verification extraction (Fahrenheit / inches / mph).
_NWS_TEMP_RANGE_RE = re.compile(
    r"\b(highs?|lows?)\s+(?:from\s+|between\s+)?(-?\d{1,3})\s*(?:to|and|-)\s*(-?\d{1,3})\b",
    flags=re.IGNORECASE,
)
_NWS_TEMP_SINGLE_RE = re.compile(
    r"\b(highs?|lows?)\s+(?:around|near|in\s+the\s+vicinity\s+of|of)\s+(-?\d{1,3})\b",
    flags=re.IGNORECASE,
)
_NWS_TEMP_DECADE_RE = re.compile(
    r"\b(highs?|lows?)\s+in\s+the\s+(?:(lower|mid|upper)\s+)?(-?\d{1,2})0s\b",
    flags=re.IGNORECASE,
)
_NWS_WIND_RE = re.compile(
    r"\bwind(?:s)?\s+(?:[a-z]+\s+){0,2}"
    r"(?:(?:around|near|up\s+to)\s+)?(\d{1,3})(?:\s*(?:to|-)\s*(\d{1,3}))?\s*mph\b",
    flags=re.IGNORECASE,
)
_NWS_SNOW_INCH_RANGE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:to|-)\s*(\d+(?:\.\d+)?)\s*inch(?:es)?\b",
    flags=re.IGNORECASE,
)
_NWS_SNOW_INCH_SINGLE_RE = re.compile(
    r"(?:up\s+to|around|near|about|of)\s+(\d+(?:\.\d+)?)\s*inch(?:es)?\b",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ForecastRecord:
    """Single issued forecast point in canonical metric units."""

    issued_at_utc: str
    valid_time_utc: str
    lead_hours: float
    source: str
    metric: str
    value: float
    unit: str


@dataclass(frozen=True, slots=True)
class ObservationRecord:
    """Single ground-truth observation point in canonical metric units."""

    observed_at_utc: str
    source: str
    metric: str
    value: float
    unit: str


@dataclass(frozen=True, slots=True)
class VerificationCounts:
    """Number of new records persisted during a snapshot log call."""

    forecasts_inserted: int
    observations_inserted: int


@dataclass(frozen=True, slots=True)
class VerificationScore:
    """Aggregate forecast accuracy statistics for a (metric, source, lead_bucket) slice."""

    metric: str
    source: str
    lead_bucket: str
    unit: str
    sample_count: int
    bias: float
    mae: float


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _date_anchor_utc(day: date) -> str:
    return f"{day.isoformat()}T00:00:00Z"


def lead_bucket_for_hours(lead_hours: float) -> str:
    """Classify forecast lead time (hours) into standard verification buckets."""
    if lead_hours <= 24.0:
        return "0-24h"
    if lead_hours <= 48.0:
        return "24-48h"
    if lead_hours <= 72.0:
        return "48-72h"
    return "72h+"


def _extract_nws_temp_c(text: str | None, *, is_night: bool) -> float | None:
    if not text:
        return None
    target_prefix = "low" if is_night else "high"

    for match in _NWS_TEMP_RANGE_RE.finditer(text):
        if match.group(1).lower().startswith(target_prefix):
            low_f = float(match.group(2))
            high_f = float(match.group(3))
            mid_f = (low_f + high_f) / 2.0
            return round_opt(Temperature.from_f(mid_f).c, 1)

    for match in _NWS_TEMP_SINGLE_RE.finditer(text):
        if match.group(1).lower().startswith(target_prefix):
            val_f = float(match.group(2))
            return round_opt(Temperature.from_f(val_f).c, 1)

    for match in _NWS_TEMP_DECADE_RE.finditer(text):
        if match.group(1).lower().startswith(target_prefix):
            qualifier = (match.group(2) or "").lower()
            decade = int(match.group(3)) * 10
            offset = {"lower": 2.0, "mid": 5.0, "upper": 8.0}.get(qualifier, 5.0)
            val_f = decade - offset if decade < 0 else decade + offset
            return round_opt(Temperature.from_f(val_f).c, 1)

    return None


def _extract_nws_wind_max_mps(text: str | None) -> float | None:
    if not text:
        return None
    max_mph: float | None = None
    for match in _NWS_WIND_RE.finditer(text):
        first = float(match.group(1))
        second = float(match.group(2)) if match.group(2) else first
        candidate = max(first, second)
        if max_mph is None or candidate > max_mph:
            max_mph = candidate
    if max_mph is None:
        return None
    return round_opt(Speed.from_mph(max_mph).mps, 1)


def _extract_nws_snow_accum_mm(mentions: Sequence[str]) -> float | None:
    if not mentions:
        return None
    for clause in mentions:
        lower = clause.lower()
        range_match = _NWS_SNOW_INCH_RANGE_RE.search(clause)
        if range_match:
            low_in = float(range_match.group(1))
            high_in = float(range_match.group(2))
            return round_opt(Length.from_in((low_in + high_in) / 2.0).mm, 1)
        single_match = _NWS_SNOW_INCH_SINGLE_RE.search(clause)
        if single_match:
            val_in = float(single_match.group(1))
            return round_opt(Length.from_in(val_in).mm, 1)
        if "less than half an inch" in lower:
            return round_opt(Length.from_in(0.25).mm, 1)
        if "around an inch" in lower or "about an inch" in lower or "up to an inch" in lower:
            return round_opt(Length.from_in(1.0).mm, 1)
        if "little or no snow accumulation" in lower:
            return 0.0
    return None


def _resolve_nws_period_date(
    period_name: str | None,
    *,
    issued_local_date: date,
    cursor_date: date,
    period_index: int,
) -> tuple[date, bool]:
    """Resolve an NWS zone period name into `(local_date, is_night)`."""
    raw = (period_name or "").strip().lower()
    is_night = any(tok in raw for tok in ("night", "overnight", "evening"))

    if any(tok in raw for tok in ("today", "this afternoon", "this morning", "rest of today")):
        return issued_local_date, False
    if raw in {"tonight", "overnight", "this evening"} or raw.startswith("tonight"):
        return issued_local_date, True

    for day_name, weekday in _WEEKDAY_MAP.items():
        if raw.startswith(day_name):
            delta = (weekday - cursor_date.weekday()) % 7
            # If the same weekday repeats after a night period (e.g. a week later), advance 7 days.
            resolved = cursor_date + timedelta(days=delta)
            return resolved, is_night

    # Fallback: advance roughly 12 hours per period from issued_local_date.
    fallback_date = issued_local_date + timedelta(days=period_index // 2)
    return fallback_date, is_night


def _extract_nws_zone_forecasts(
    zone_id: str,
    zone_forecast: NWSZoneForecast,
    *,
    fallback_issued_at_utc: str,
    site_tz: ZoneInfo,
) -> list[ForecastRecord]:
    issued_iso = to_utc_iso(zone_forecast.updated_at_utc) or fallback_issued_at_utc
    issued_dt = _parse_iso_utc(issued_iso)
    if issued_dt is None:
        return []
    issued_local_date = issued_dt.astimezone(site_tz).date()
    source = f"nws:{zone_id}"

    records: list[ForecastRecord] = []
    cursor_date = issued_local_date
    for idx, period in enumerate(zone_forecast.periods):
        period_date, is_night = _resolve_nws_period_date(
            period.name,
            issued_local_date=issued_local_date,
            cursor_date=cursor_date,
            period_index=idx,
        )
        # Advance cursor so subsequent same-weekday names move forward.
        cursor_date = period_date + timedelta(days=1) if is_night else period_date

        day_lead_hours = float(max(0, (period_date - issued_local_date).days) * 24)
        period_valid_utc = (
            f"{period_date.isoformat()}T12:00:00Z"
            if is_night
            else _date_anchor_utc(period_date)
        )
        period_lead_hours = day_lead_hours + (12.0 if is_night else 0.0)

        if period.snow_level_min_m is not None:
            records.append(
                ForecastRecord(
                    issued_at_utc=issued_iso,
                    valid_time_utc=period_valid_utc,
                    lead_hours=period_lead_hours,
                    source=source,
                    metric="snow_level_min",
                    value=float(period.snow_level_min_m),
                    unit=CANONICAL_METRIC_UNITS["height"],
                )
            )

        temp_c = _extract_nws_temp_c(period.detailed_forecast, is_night=is_night)
        if temp_c is not None:
            records.append(
                ForecastRecord(
                    issued_at_utc=issued_iso,
                    valid_time_utc=_date_anchor_utc(period_date),
                    lead_hours=day_lead_hours,
                    source=source,
                    metric="temperature_min" if is_night else "temperature_max",
                    value=temp_c,
                    unit=CANONICAL_METRIC_UNITS["temperature"],
                )
            )

        snow_mm = _extract_nws_snow_accum_mm(period.snow_accumulation_mentions)
        if snow_mm is not None:
            records.append(
                ForecastRecord(
                    issued_at_utc=issued_iso,
                    valid_time_utc=period_valid_utc,
                    lead_hours=period_lead_hours,
                    source=source,
                    metric="snowfall",
                    value=snow_mm,
                    unit=CANONICAL_METRIC_UNITS["snowfall"],
                )
            )

        wind_mps = _extract_nws_wind_max_mps(period.detailed_forecast)
        if wind_mps is not None and not is_night:
            records.append(
                ForecastRecord(
                    issued_at_utc=issued_iso,
                    valid_time_utc=_date_anchor_utc(period_date),
                    lead_hours=day_lead_hours,
                    source=source,
                    metric="wind_speed_max",
                    value=wind_mps,
                    unit=CANONICAL_METRIC_UNITS["wind_speed"],
                )
            )

    return records


def extract_forecast_records(snapshot: WeatherSnapshot) -> list[ForecastRecord]:
    """Extract canonical metric forecast records from Open-Meteo and NWS zones in a snapshot."""
    issued_iso = to_utc_iso(snapshot.meta.generated_at_utc)
    issued_dt = _parse_iso_utc(issued_iso)
    if issued_iso is None or issued_dt is None:
        return []

    site_tz = ZoneInfo(snapshot.location.timezone)
    issued_local_date = issued_dt.astimezone(site_tz).date()
    records: list[ForecastRecord] = []

    # 1. Open-Meteo hourly forecasts
    for item in snapshot.forecast.open_meteo_hourly:
        valid_iso = to_utc_iso(item.time_utc)
        valid_dt = _parse_iso_utc(valid_iso)
        if valid_iso is None or valid_dt is None:
            continue
        lead_hours = round((valid_dt - issued_dt).total_seconds() / 3600.0, 2)
        if lead_hours < 0.0:
            continue

        hourly_fields: tuple[tuple[str, float | None, str], ...] = (
            ("temperature", item.temperature, CANONICAL_METRIC_UNITS["temperature"]),
            ("precipitation", item.precipitation, CANONICAL_METRIC_UNITS["precipitation"]),
            ("snowfall", item.snowfall, CANONICAL_METRIC_UNITS["snowfall"]),
            ("snow_depth", item.snow_depth, CANONICAL_METRIC_UNITS["snow_depth"]),
            ("freezing_level_height", item.freezing_level_height, CANONICAL_METRIC_UNITS["height"]),
            ("wind_speed", item.wind_speed, CANONICAL_METRIC_UNITS["wind_speed"]),
            ("wind_gusts", item.wind_gusts, CANONICAL_METRIC_UNITS["wind_speed"]),
        )
        for metric, val, unit in hourly_fields:
            if val is not None:
                records.append(
                    ForecastRecord(
                        issued_at_utc=issued_iso,
                        valid_time_utc=valid_iso,
                        lead_hours=lead_hours,
                        source="open_meteo",
                        metric=metric,
                        value=float(val),
                        unit=unit,
                    )
                )

    # 2. Open-Meteo daily forecasts
    for item in snapshot.forecast.open_meteo_daily:
        try:
            day = date.fromisoformat(item.date)
        except ValueError:
            continue
        lead_days = (day - issued_local_date).days
        if lead_days < 0:
            continue
        lead_hours = float(lead_days * 24)
        valid_iso = _date_anchor_utc(day)

        daily_fields: tuple[tuple[str, float | None, str], ...] = (
            ("temperature_max", item.temperature_max, CANONICAL_METRIC_UNITS["temperature"]),
            ("temperature_min", item.temperature_min, CANONICAL_METRIC_UNITS["temperature"]),
            ("precipitation_daily", item.precipitation_sum, CANONICAL_METRIC_UNITS["precipitation"]),
            ("snowfall_daily", item.snowfall_sum, CANONICAL_METRIC_UNITS["snowfall"]),
            ("wind_speed_max", item.wind_speed_max, CANONICAL_METRIC_UNITS["wind_speed"]),
        )
        for metric, val, unit in daily_fields:
            if val is not None:
                records.append(
                    ForecastRecord(
                        issued_at_utc=issued_iso,
                        valid_time_utc=valid_iso,
                        lead_hours=lead_hours,
                        source="open_meteo",
                        metric=metric,
                        value=float(val),
                        unit=unit,
                    )
                )

    # 3. NWS zone forecasts (e.g. nws:WAZ522, nws:WAZ048)
    for zone_id, zone_forecast in sorted(snapshot.forecast.nws_zones.items()):
        records.extend(
            _extract_nws_zone_forecasts(
                zone_id,
                zone_forecast,
                fallback_issued_at_utc=issued_iso,
                site_tz=site_tz,
            )
        )

    return records


def extract_observation_records(snapshot: WeatherSnapshot) -> list[ObservationRecord]:
    """Extract ground-truth CWOP and SNOTEL observations from a snapshot (never modeled Open-Meteo)."""
    generated_dt = _parse_iso_utc(snapshot.meta.generated_at_utc)
    site_tz = ZoneInfo(snapshot.location.timezone)
    yesterday_anchor = (
        _date_anchor_utc(generated_dt.astimezone(site_tz).date() - timedelta(days=1))
        if generated_dt is not None
        else None
    )

    records: list[ObservationRecord] = []
    cur = snapshot.current

    # 1. Local CWOP ground truth
    if cur.temperature.source == "cwop" and cur.temperature.value is not None:
        obs_iso = to_utc_iso(cur.temperature.observed_at_utc)
        if obs_iso is not None:
            records.append(
                ObservationRecord(
                    observed_at_utc=obs_iso,
                    source="cwop",
                    metric="temperature",
                    value=float(cur.temperature.value),
                    unit=CANONICAL_METRIC_UNITS["temperature"],
                )
            )

    if cur.rain.source == "cwop" and cur.rain.value is not None:
        obs_iso = to_utc_iso(cur.rain.observed_at_utc)
        if obs_iso is not None:
            records.append(
                ObservationRecord(
                    observed_at_utc=obs_iso,
                    source="cwop",
                    metric="precipitation",
                    value=float(cur.rain.value),
                    unit=CANONICAL_METRIC_UNITS["precipitation"],
                )
            )

    if cur.wind.source == "cwop":
        obs_iso = to_utc_iso(cur.wind.observed_at_utc)
        if obs_iso is not None:
            if cur.wind.speed is not None:
                records.append(
                    ObservationRecord(
                        observed_at_utc=obs_iso,
                        source="cwop",
                        metric="wind_speed",
                        value=float(cur.wind.speed),
                        unit=CANONICAL_METRIC_UNITS["wind_speed"],
                    )
                )
            if cur.wind.gusts is not None:
                records.append(
                    ObservationRecord(
                        observed_at_utc=obs_iso,
                        source="cwop",
                        metric="wind_gusts",
                        value=float(cur.wind.gusts),
                        unit=CANONICAL_METRIC_UNITS["wind_speed"],
                    )
                )

    # 2. SNOTEL ground truth (snowpack section is primary; current.* fills in if snowpack absent)
    snotel = snapshot.snowpack.snotel_current if snapshot.snowpack is not None else None
    if snotel is not None:
        obs_iso = to_utc_iso(snotel.observed_at_utc)
        if obs_iso is not None:
            instant_fields: tuple[tuple[str, float | None, str], ...] = (
                ("temperature", snotel.temperature_obs, CANONICAL_METRIC_UNITS["temperature"]),
                ("snow_depth", snotel.snow_depth, CANONICAL_METRIC_UNITS["snow_depth"]),
                ("swe", snotel.swe, CANONICAL_METRIC_UNITS["precipitation"]),
                ("precip_accum", snotel.precip_accum, CANONICAL_METRIC_UNITS["precipitation"]),
                ("water_year_precip", snotel.water_year_precip, CANONICAL_METRIC_UNITS["precipitation"]),
                ("precip_today", snotel.precip_today, CANONICAL_METRIC_UNITS["precipitation"]),
            )
            for metric, val, unit in instant_fields:
                if val is not None:
                    records.append(
                        ObservationRecord(
                            observed_at_utc=obs_iso,
                            source="snotel",
                            metric=metric,
                            value=float(val),
                            unit=unit,
                        )
                    )

        if yesterday_anchor is not None:
            daily_snotel: tuple[tuple[str, float | None, str], ...] = (
                ("temperature_max", snotel.temperature_max, CANONICAL_METRIC_UNITS["temperature"]),
                ("temperature_min", snotel.temperature_min, CANONICAL_METRIC_UNITS["temperature"]),
                ("precipitation_daily", snotel.precip_yesterday, CANONICAL_METRIC_UNITS["precipitation"]),
            )
            for metric, val, unit in daily_snotel:
                if val is not None:
                    records.append(
                        ObservationRecord(
                            observed_at_utc=yesterday_anchor,
                            source="snotel",
                            metric=metric,
                            value=float(val),
                            unit=unit,
                        )
                    )
    else:
        if cur.temperature.source == "snotel" and cur.temperature.value is not None:
            obs_iso = to_utc_iso(cur.temperature.observed_at_utc)
            if obs_iso is not None:
                records.append(
                    ObservationRecord(
                        observed_at_utc=obs_iso,
                        source="snotel",
                        metric="temperature",
                        value=float(cur.temperature.value),
                        unit=CANONICAL_METRIC_UNITS["temperature"],
                    )
                )
        if cur.snow_depth.source == "snotel" and cur.snow_depth.value is not None:
            obs_iso = to_utc_iso(cur.snow_depth.observed_at_utc)
            if obs_iso is not None:
                records.append(
                    ObservationRecord(
                        observed_at_utc=obs_iso,
                        source="snotel",
                        metric="snow_depth",
                        value=float(cur.snow_depth.value),
                        unit=CANONICAL_METRIC_UNITS["snow_depth"],
                    )
                )
        if yesterday_anchor is not None and cur.yesterday_temperature.source == "snotel":
            if cur.yesterday_temperature.max is not None:
                records.append(
                    ObservationRecord(
                        observed_at_utc=yesterday_anchor,
                        source="snotel",
                        metric="temperature_max",
                        value=float(cur.yesterday_temperature.max),
                        unit=CANONICAL_METRIC_UNITS["temperature"],
                    )
                )
            if cur.yesterday_temperature.min is not None:
                records.append(
                    ObservationRecord(
                        observed_at_utc=yesterday_anchor,
                        source="snotel",
                        metric="temperature_min",
                        value=float(cur.yesterday_temperature.min),
                        unit=CANONICAL_METRIC_UNITS["temperature"],
                    )
                )
        if yesterday_anchor is not None and cur.precip_yesterday.source == "snotel" and cur.precip_yesterday.value is not None:
            records.append(
                ObservationRecord(
                    observed_at_utc=yesterday_anchor,
                    source="snotel",
                    metric="precipitation_daily",
                    value=float(cur.precip_yesterday.value),
                    unit=CANONICAL_METRIC_UNITS["precipitation"],
                )
            )

    return records


class VerificationLogStore:
    """Append-only Pi-local SQLite store (WAL mode, no indexes) for forecast verification."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def init_schema(self) -> None:
        """Create append-only tables with no secondary or composite indexes for lean Pi writes."""
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS forecast_records (
                    issued_at_utc TEXT NOT NULL,
                    valid_time_utc TEXT NOT NULL,
                    lead_hours REAL NOT NULL,
                    source TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    value REAL NOT NULL,
                    unit TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS observation_records (
                    observed_at_utc TEXT NOT NULL,
                    source TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    value REAL NOT NULL,
                    unit TEXT NOT NULL
                );
                """
            )

    def record_forecasts(self, records: Sequence[ForecastRecord]) -> int:
        if not records:
            self.init_schema()
            return 0
        self.init_schema()
        with self._connect() as conn:
            before = conn.total_changes
            conn.executemany(
                """
                INSERT INTO forecast_records (
                    issued_at_utc, valid_time_utc, lead_hours, source, metric, value, unit
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        rec.issued_at_utc,
                        rec.valid_time_utc,
                        rec.lead_hours,
                        rec.source,
                        rec.metric,
                        rec.value,
                        rec.unit,
                    )
                    for rec in records
                ],
            )
            return conn.total_changes - before

    def record_observations(self, records: Sequence[ObservationRecord]) -> int:
        if not records:
            self.init_schema()
            return 0
        self.init_schema()
        with self._connect() as conn:
            before = conn.total_changes
            conn.executemany(
                """
                INSERT INTO observation_records (
                    observed_at_utc, source, metric, value, unit
                ) VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        rec.observed_at_utc,
                        rec.source,
                        rec.metric,
                        rec.value,
                        rec.unit,
                    )
                    for rec in records
                ],
            )
            return conn.total_changes - before

    def log_snapshot(self, snapshot: WeatherSnapshot) -> VerificationCounts:
        """Extract and append forecast + observation records from a WeatherSnapshot."""
        forecasts = extract_forecast_records(snapshot)
        observations = extract_observation_records(snapshot)
        self.init_schema()
        with self._connect() as conn:
            before_f = conn.total_changes
            if forecasts:
                conn.executemany(
                    """
                    INSERT INTO forecast_records (
                        issued_at_utc, valid_time_utc, lead_hours, source, metric, value, unit
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            rec.issued_at_utc,
                            rec.valid_time_utc,
                            rec.lead_hours,
                            rec.source,
                            rec.metric,
                            rec.value,
                            rec.unit,
                        )
                        for rec in forecasts
                    ],
                )
            forecasts_inserted = conn.total_changes - before_f

            before_o = conn.total_changes
            if observations:
                conn.executemany(
                    """
                    INSERT INTO observation_records (
                        observed_at_utc, source, metric, value, unit
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            rec.observed_at_utc,
                            rec.source,
                            rec.metric,
                            rec.value,
                            rec.unit,
                        )
                        for rec in observations
                    ],
                )
            observations_inserted = conn.total_changes - before_o

        return VerificationCounts(
            forecasts_inserted=forecasts_inserted,
            observations_inserted=observations_inserted,
        )

    def compute_scores(
        self,
        *,
        days: int | None = 90,
        now: datetime | None = None,
        metric: str | None = None,
        source: str | None = None,
        obs_source: str | None = None,
        match_tolerance_minutes: int = 30,
    ) -> list[VerificationScore]:
        """Join forecasts against ground-truth observations by valid_time_utc and score bias & MAE."""
        if not self.db_path.exists():
            return []

        now_utc = (
            datetime.now(timezone.utc)
            if now is None
            else (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc))
        )
        cutoff_iso = to_utc_iso(now_utc - timedelta(days=days)) if days is not None and days > 0 else None

        with self._connect() as conn:
            f_clauses: list[str] = []
            f_params: list[object] = []
            if cutoff_iso is not None:
                f_clauses.append("valid_time_utc >= ?")
                f_params.append(cutoff_iso)
            if metric is not None:
                f_clauses.append("metric = ?")
                f_params.append(metric)
            if source is not None:
                f_clauses.append("source = ?")
                f_params.append(source)

            f_where = f"WHERE {' AND '.join(f_clauses)}" if f_clauses else ""
            forecast_rows = conn.execute(
                f"""
                SELECT issued_at_utc, valid_time_utc, lead_hours, source, metric, value, unit
                FROM forecast_records
                {f_where}
                """,
                f_params,
            ).fetchall()

            o_clauses: list[str] = []
            o_params: list[object] = []
            if cutoff_iso is not None:
                # Pad observation cutoff by match tolerance so boundary forecasts still find matches.
                obs_cutoff = to_utc_iso(
                    now_utc - timedelta(days=days, minutes=max(0, match_tolerance_minutes))
                )
                if obs_cutoff is not None:
                    o_clauses.append("observed_at_utc >= ?")
                    o_params.append(obs_cutoff)
            if metric is not None:
                o_clauses.append("metric = ?")
                o_params.append(metric)
            if obs_source is not None:
                o_clauses.append("source = ?")
                o_params.append(obs_source)

            o_where = f"WHERE {' AND '.join(o_clauses)}" if o_clauses else ""
            obs_rows = conn.execute(
                f"""
                SELECT observed_at_utc, source, metric, value, unit
                FROM observation_records
                {o_where}
                """,
                o_params,
            ).fetchall()

        # Deduplicate append-only observations by (observed_at_utc, source, metric) at read time.
        dedup_obs: dict[tuple[str, str, str], float] = {}
        for obs_iso, o_src, o_metric, o_val, _o_unit in obs_rows:
            dedup_obs[(obs_iso, o_src, o_metric)] = float(o_val)

        # Index deduplicated observations by metric for fast exact and tolerance-based lookup.
        obs_exact: dict[tuple[str, str], list[tuple[str, float]]] = defaultdict(list)
        obs_by_metric: dict[str, list[tuple[datetime, str, float]]] = defaultdict(list)
        for (obs_iso, o_src, o_metric), o_val in dedup_obs.items():
            obs_exact[(o_metric, obs_iso)].append((o_src, o_val))
            obs_dt = _parse_iso_utc(obs_iso)
            if obs_dt is not None:
                obs_by_metric[o_metric].append((obs_dt, o_src, o_val))

        # Deduplicate append-only forecasts by (issued_at_utc, valid_time_utc, source, metric).
        dedup_forecasts: dict[tuple[str, str, str, str], tuple[float, float, str]] = {}
        for issued_iso, valid_iso, lead_hours, f_source, f_metric, f_val, f_unit in forecast_rows:
            dedup_forecasts[(issued_iso, valid_iso, f_source, f_metric)] = (
                float(lead_hours),
                float(f_val),
                f_unit,
            )

        tolerance_seconds = max(0, match_tolerance_minutes) * 60

        def _find_observation(f_metric: str, valid_iso: str) -> float | None:
            exact_candidates = obs_exact.get((f_metric, valid_iso))
            if exact_candidates:
                exact_candidates_sorted = sorted(
                    exact_candidates,
                    key=lambda item: (_OBS_SOURCE_PRIORITY.get(item[0], 99), item[0]),
                )
                return exact_candidates_sorted[0][1]

            if f_metric in DAILY_METRICS or tolerance_seconds <= 0:
                return None

            valid_dt = _parse_iso_utc(valid_iso)
            if valid_dt is None:
                return None

            best_key: tuple[float, int, str] | None = None
            best_val: float | None = None
            for obs_dt, o_src, o_val in obs_by_metric.get(f_metric, ()):
                delta = abs((obs_dt - valid_dt).total_seconds())
                if delta <= tolerance_seconds:
                    candidate_key = (delta, _OBS_SOURCE_PRIORITY.get(o_src, 99), o_src)
                    if best_key is None or candidate_key < best_key:
                        best_key = candidate_key
                        best_val = o_val
            return best_val

        # Group paired errors by (metric, source, lead_bucket).
        errors_by_key: dict[tuple[str, str, str], list[float]] = defaultdict(list)
        units_by_key: dict[tuple[str, str, str], str] = {}

        for (_issued, valid_iso, f_source, f_metric), (lead_hours, f_val, f_unit) in dedup_forecasts.items():
            obs_val = _find_observation(f_metric, valid_iso)
            if obs_val is None:
                continue
            bucket = lead_bucket_for_hours(lead_hours)
            key = (f_metric, f_source, bucket)
            errors_by_key[key].append(f_val - obs_val)
            units_by_key[key] = f_unit

        bucket_rank = {name: idx for idx, name in enumerate(LEAD_BUCKET_ORDER)}
        scores: list[VerificationScore] = []
        for (s_metric, s_source, s_bucket), errs in sorted(
            errors_by_key.items(),
            key=lambda item: (item[0][0], item[0][1], bucket_rank.get(item[0][2], 99)),
        ):
            n = len(errs)
            bias = sum(errs) / n
            mae = sum(abs(e) for e in errs) / n
            scores.append(
                VerificationScore(
                    metric=s_metric,
                    source=s_source,
                    lead_bucket=s_bucket,
                    unit=units_by_key[(s_metric, s_source, s_bucket)],
                    sample_count=n,
                    bias=round(bias, 3),
                    mae=round(mae, 3),
                )
            )
        return scores


def log_snapshot_to_db(db_path: str | Path, snapshot: WeatherSnapshot) -> VerificationCounts:
    """Convenience helper to log a WeatherSnapshot into the SQLite verification archive."""
    return VerificationLogStore(db_path).log_snapshot(snapshot)


def format_score_report(
    scores: Sequence[VerificationScore],
    *,
    days: int | None = None,
) -> str:
    """Format verification scores as a concise, human-readable ASCII table."""
    window_label = f"last {days} days" if days is not None and days > 0 else "all time"
    if not scores:
        return f"No paired forecast/observation records found ({window_label})."

    headers = ("Metric", "Source", "Lead", "Unit", "N", "Bias", "MAE")
    rows = [
        (
            s.metric,
            s.source,
            s.lead_bucket,
            s.unit,
            str(s.sample_count),
            f"{s.bias:+.3f}",
            f"{s.mae:.3f}",
        )
        for s in scores
    ]
    widths = [
        max(len(headers[i]), *(len(row[i]) for row in rows))
        for i in range(len(headers))
    ]
    right_align = {4, 5, 6}

    def _fmt_row(cols: tuple[str, ...]) -> str:
        parts = [
            cols[i].rjust(widths[i]) if i in right_align else cols[i].ljust(widths[i])
            for i in range(len(cols))
        ]
        return "  ".join(parts)

    lines = [
        f"Forecast Verification Report ({window_label})",
        _fmt_row(headers),
        "  ".join("-" * w for w in widths),
        *(_fmt_row(row) for row in rows),
    ]
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Score archived forecasts against ground-truth observations (bias, MAE, N)."
    )
    parser.add_argument(
        "--db",
        type=Path,
        required=True,
        help="Path to the Pi-local forecast verification SQLite database",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=90,
        help="Lookback window in days based on valid_time_utc (default: 90; 0 for all time)",
    )
    parser.add_argument(
        "--metric",
        default=None,
        help="Optional metric filter (e.g., temperature, temperature_max, snow_depth, wind_speed)",
    )
    parser.add_argument(
        "--source",
        default=None,
        help="Optional forecast source filter (e.g., open_meteo, nws:WAZ522, nws:WAZ048)",
    )
    parser.add_argument(
        "--obs-source",
        default=None,
        help="Optional ground-truth observation source filter (cwop or snotel)",
    )
    parser.add_argument(
        "--tolerance-minutes",
        type=int,
        default=30,
        help="Max timestamp delta in minutes when matching sub-daily observations (default: 30)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit report as JSON instead of an ASCII table",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    store = VerificationLogStore(args.db)
    days = args.days if args.days and args.days > 0 else None
    scores = store.compute_scores(
        days=days,
        metric=args.metric,
        source=args.source,
        obs_source=args.obs_source,
        match_tolerance_minutes=args.tolerance_minutes,
    )
    if args.json:
        print(json.dumps([asdict(s) for s in scores], indent=2, ensure_ascii=False))
    else:
        print(format_score_report(scores, days=days))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
