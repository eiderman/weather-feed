"""SQLite append-only verification archive and snapshot record extraction."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from weatherstation_units import CANONICAL_METRIC_UNITS, Length, Speed, Temperature

from ..formatting import parse_utc, round_opt, to_utc_iso, utc_now
from ..schema import NWSZoneForecast, WeatherSnapshot

logger = logging.getLogger(__name__)

_WEEKDAY_MAP: dict[str, int] = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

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


def _date_anchor_utc(day: date) -> str:
    return f"{day.isoformat()}T00:00:00Z"


def _extract_nws_temp_c(text: str | None, *, is_night: bool) -> float | None:
    if not text:
        return None
    target_prefix = "low" if is_night else "high"

    for match in _NWS_TEMP_RANGE_RE.finditer(text):
        if match.group(1).lower().startswith(target_prefix):
            low_f = float(match.group(2))
            high_f = float(match.group(3))
            return round_opt(Temperature.from_f((low_f + high_f) / 2.0).c, 1)

    for match in _NWS_TEMP_SINGLE_RE.finditer(text):
        if match.group(1).lower().startswith(target_prefix):
            return round_opt(Temperature.from_f(float(match.group(2))).c, 1)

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
    return round_opt(Speed.from_mph(max_mph).mps, 1) if max_mph is not None else None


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
            return round_opt(Length.from_in(float(single_match.group(1))).mm, 1)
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
    raw = (period_name or "").strip().lower()
    is_night = any(tok in raw for tok in ("night", "overnight", "evening"))

    if any(tok in raw for tok in ("today", "this afternoon", "this morning", "rest of today")):
        return issued_local_date, False
    if raw in {"tonight", "overnight", "this evening"} or raw.startswith("tonight"):
        return issued_local_date, True

    for day_name, weekday in _WEEKDAY_MAP.items():
        if raw.startswith(day_name):
            delta = (weekday - cursor_date.weekday()) % 7
            return cursor_date + timedelta(days=delta), is_night

    return issued_local_date + timedelta(days=period_index // 2), is_night


def _extract_nws_zone_forecasts(
    zone_id: str,
    zone_forecast: NWSZoneForecast,
    *,
    fallback_issued_at_utc: str,
    site_tz: ZoneInfo,
) -> list[ForecastRecord]:
    issued_iso = to_utc_iso(zone_forecast.updated_at_utc) or fallback_issued_at_utc
    issued_dt = parse_utc(issued_iso)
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
        cursor_date = period_date + timedelta(days=1) if is_night else period_date

        day_lead_hours = float(max(0, (period_date - issued_local_date).days) * 24)
        period_valid_utc = f"{period_date.isoformat()}T12:00:00Z" if is_night else _date_anchor_utc(period_date)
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
    issued_dt = parse_utc(issued_iso)
    if issued_iso is None or issued_dt is None:
        return []

    site_tz = ZoneInfo(snapshot.location.timezone)
    issued_local_date = issued_dt.astimezone(site_tz).date()
    records: list[ForecastRecord] = []

    for item in snapshot.forecast.open_meteo_hourly:
        valid_iso = to_utc_iso(item.time_utc)
        valid_dt = parse_utc(valid_iso)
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
    """Extract ground-truth CWOP and SNOTEL observations from a snapshot (never Open-Meteo)."""
    generated_dt = parse_utc(snapshot.meta.generated_at_utc)
    site_tz = ZoneInfo(snapshot.location.timezone)
    yesterday_anchor = (
        _date_anchor_utc(generated_dt.astimezone(site_tz).date() - timedelta(days=1))
        if generated_dt is not None
        else None
    )

    records: list[ObservationRecord] = []
    cur = snapshot.current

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
        if (
            yesterday_anchor is not None
            and cur.precip_yesterday.source == "snotel"
            and cur.precip_yesterday.value is not None
        ):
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
                    unit TEXT NOT NULL,
                    site_id TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS observation_records (
                    observed_at_utc TEXT NOT NULL,
                    source TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    value REAL NOT NULL,
                    unit TEXT NOT NULL,
                    site_id TEXT NOT NULL DEFAULT ''
                );
                """
            )
            for table in ("forecast_records", "observation_records"):
                cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if "site_id" not in cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN site_id TEXT NOT NULL DEFAULT ''")

    def record_forecasts(self, records: Sequence[ForecastRecord], *, site_id: str = "") -> int:
        self.init_schema()
        if not records:
            return 0
        with self._connect() as conn:
            before = conn.total_changes
            conn.executemany(
                """
                INSERT INTO forecast_records (
                    issued_at_utc, valid_time_utc, lead_hours, source, metric, value, unit, site_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (r.issued_at_utc, r.valid_time_utc, r.lead_hours, r.source, r.metric, r.value, r.unit, site_id)
                    for r in records
                ],
            )
            return conn.total_changes - before

    def record_observations(self, records: Sequence[ObservationRecord], *, site_id: str = "") -> int:
        self.init_schema()
        if not records:
            return 0
        with self._connect() as conn:
            before = conn.total_changes
            conn.executemany(
                """
                INSERT INTO observation_records (
                    observed_at_utc, source, metric, value, unit, site_id
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                [(r.observed_at_utc, r.source, r.metric, r.value, r.unit, site_id) for r in records],
            )
            return conn.total_changes - before

    def log_snapshot(self, snapshot: WeatherSnapshot, *, site_id: str | None = None) -> VerificationCounts:
        """Extract and append forecast + observation records from a WeatherSnapshot."""
        resolved_site = site_id if site_id is not None else snapshot.location.name
        forecasts = extract_forecast_records(snapshot)
        observations = extract_observation_records(snapshot)
        self.init_schema()
        with self._connect() as conn:
            before_f = conn.total_changes
            if forecasts:
                conn.executemany(
                    """
                    INSERT INTO forecast_records (
                        issued_at_utc, valid_time_utc, lead_hours, source, metric, value, unit, site_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            r.issued_at_utc,
                            r.valid_time_utc,
                            r.lead_hours,
                            r.source,
                            r.metric,
                            r.value,
                            r.unit,
                            resolved_site,
                        )
                        for r in forecasts
                    ],
                )
            forecasts_inserted = conn.total_changes - before_f

            before_o = conn.total_changes
            if observations:
                conn.executemany(
                    """
                    INSERT INTO observation_records (
                        observed_at_utc, source, metric, value, unit, site_id
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (r.observed_at_utc, r.source, r.metric, r.value, r.unit, resolved_site)
                        for r in observations
                    ],
                )
            observations_inserted = conn.total_changes - before_o

        return VerificationCounts(
            forecasts_inserted=forecasts_inserted,
            observations_inserted=observations_inserted,
        )

    def fetch_rows(
        self,
        *,
        days: int | None = 90,
        now: datetime | None = None,
        metric: str | None = None,
        source: str | None = None,
        obs_source: str | None = None,
        site_id: str | None = None,
        match_tolerance_minutes: int = 30,
    ) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
        """Read raw forecast and observation rows matching optional filters."""
        if not self.db_path.exists():
            return [], []

        now_utc = utc_now(now)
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
            if site_id is not None:
                f_clauses.append("site_id = ?")
                f_params.append(site_id)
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
            if site_id is not None:
                o_clauses.append("site_id = ?")
                o_params.append(site_id)
            o_where = f"WHERE {' AND '.join(o_clauses)}" if o_clauses else ""
            obs_rows = conn.execute(
                f"""
                SELECT observed_at_utc, source, metric, value, unit
                FROM observation_records
                {o_where}
                """,
                o_params,
            ).fetchall()

        return forecast_rows, obs_rows

    def compute_scores(
        self,
        *,
        days: int | None = 90,
        now: datetime | None = None,
        metric: str | None = None,
        source: str | None = None,
        obs_source: str | None = None,
        site_id: str | None = None,
        match_tolerance_minutes: int = 30,
    ):
        """Join forecasts against observations and return bias & MAE scores."""
        from .scoring import compute_scores

        return compute_scores(
            self,
            days=days,
            now=now,
            metric=metric,
            source=source,
            obs_source=obs_source,
            site_id=site_id,
            match_tolerance_minutes=match_tolerance_minutes,
        )


def log_snapshot_to_db(
    db_path: str | Path,
    snapshot: WeatherSnapshot,
    *,
    site_id: str | None = None,
) -> VerificationCounts:
    """Convenience helper to log a WeatherSnapshot into the SQLite verification archive."""
    return VerificationLogStore(db_path).log_snapshot(snapshot, site_id=site_id)
