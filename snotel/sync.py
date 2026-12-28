"""SQLite sync helpers for SNOTEL observations."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any

from weatherstation_units import Length, Temperature

from .client import (
    AWDBClient,
    DEFAULT_AWDB_BASE_URL,
    SNOTEL_FIXED_PST,
    Duration,
    SnotelObservation,
    _normalize_duration,
    format_utc_timestamp,
    parse_snotel_timestamp,
)

DEFAULT_SUMMARY_ELEMENTS: tuple[str, ...] = ("SNWD", "WTEQ", "TOBS", "TMAX", "TMIN", "PREC")
DEFAULT_HOURLY_SUMMARY_ELEMENTS: tuple[str, ...] = ("SNWD", "WTEQ", "TOBS", "PREC")
IGNORED_REPORT_ELEMENTS: frozenset[str] = frozenset({"ZDUM"})
REJECTED_QC_FLAGS: frozenset[str] = frozenset({"S", "R"})

ELEMENT_COLUMN_MAP: dict[str, str] = {
    "WTEQ": "wteq",
    "SNWD": "snwd",
    "TMAX": "tmax",
    "TMIN": "tmin",
    "TAVG": "tavg",
    "TOBS": "tobs",
    "PRCP": "prcp",
    "PREC": "prec",
}

OBSERVATION_COLUMNS = [
    "wteq",
    "snwd",
    "tmax",
    "tmin",
    "tavg",
    "tobs",
    "prcp",
    "prec",
]

DEFAULT_OUTLIER_COLUMNS = ["wteq", "snwd", "tmax", "tmin", "tavg", "tobs"]
OUTLIER_MIN_ABS_DIFF = {
    "wteq": 8.0,
    "snwd": 20.0,
    "tmax": 25.0,
    "tmin": 25.0,
    "tavg": 20.0,
    "tobs": 25.0,
}
HARD_OUTLIER_SENTINELS = {-99.0, -999.0, -9999.0, 5000.0, 9999.0}
HARD_OUTLIER_BOUNDS = {
    "wteq": (0.0, 300.0),
    "snwd": (0.0, 600.0),
    "prcp": (0.0, 1000.0),
    "prec": (0.0, 1000.0),
    "tmax": (-80.0, 150.0),
    "tmin": (-80.0, 150.0),
    "tavg": (-80.0, 150.0),
    "tobs": (-80.0, 150.0),
}


class SnotelSQLiteStore:
    """SQLite persistence for station-triplet timeseries records."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._write_lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    @staticmethod
    def _create_observations_table(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS snotel_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                station_triplet TEXT NOT NULL,
                duration TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                wteq REAL,
                snwd REAL,
                tmax REAL,
                tmin REAL,
                tavg REAL,
                tobs REAL,
                prcp REAL,
                prec REAL,
                extras_json TEXT NOT NULL DEFAULT '{}',
                qc_flags_json TEXT NOT NULL DEFAULT '{}',
                qa_flags_json TEXT NOT NULL DEFAULT '{}',
                source TEXT NOT NULL,
                inserted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(station_triplet, duration, start_date, end_date)
            );
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_snotel_observations_station_ts
            ON snotel_observations(station_triplet, duration, end_date);
            """
        )

    @staticmethod
    def _next_legacy_table_name(conn: sqlite3.Connection) -> str:
        base = "snotel_observations_legacy"
        candidate = base
        idx = 1
        while conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (candidate,),
        ).fetchone():
            idx += 1
            candidate = f"{base}_{idx}"
        return candidate

    def _initialize_sync(self) -> None:
        with self._write_lock, self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='snotel_observations'"
            ).fetchone()
            if exists:
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(snotel_observations)").fetchall()
                    if len(row) > 1
                }
                # Migrate any prior schema variants to a legacy table once.
                if "start_date" not in cols or "end_date" not in cols:
                    legacy_name = self._next_legacy_table_name(conn)
                    conn.execute(f"ALTER TABLE snotel_observations RENAME TO {legacy_name};")

            self._create_observations_table(conn)

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS snotel_sync_state (
                    station_triplet TEXT NOT NULL,
                    element_code TEXT NOT NULL,
                    last_timestamp TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(station_triplet, element_code)
                );
                """
            )

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize_sync)

    @staticmethod
    def _observation_metadata(row: SnotelObservation) -> dict[str, Any]:
        metadata = {
            "ordinal": row.ordinal,
            "orig_value": row.orig_value,
            "orig_qc_flag": row.orig_qc_flag,
            "average": row.average,
            "median": row.median,
        }
        compact = {k: v for k, v in metadata.items() if v is not None}
        if row.extras:
            compact["row_extras"] = row.extras
        return compact

    @staticmethod
    def _aggregate_rows(observations: Iterable[SnotelObservation]) -> list[dict[str, Any]]:
        grouped: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for row in observations:
            duration_str = row.duration.value
            start_iso = format_utc_timestamp(row.start_date)
            end_iso = format_utc_timestamp(row.end_date)
            key = (row.station_triplet, duration_str, start_iso, end_iso)
            existing = grouped.get(key)
            if existing is None:
                existing = {
                    "station_triplet": row.station_triplet,
                    "duration": duration_str,
                    "start_date": start_iso,
                    "end_date": end_iso,
                    "wteq": None,
                    "snwd": None,
                    "tmax": None,
                    "tmin": None,
                    "tavg": None,
                    "tobs": None,
                    "prcp": None,
                    "prec": None,
                    "extras_json": {},
                    "qc_flags_json": {},
                    "qa_flags_json": {},
                }
                grouped[key] = existing

            code = row.element_code.upper()
            mapped_column = ELEMENT_COLUMN_MAP.get(code)
            if mapped_column:
                existing[mapped_column] = row.value
            else:
                existing["extras_json"][code] = {"value": row.value}

            metadata = SnotelSQLiteStore._observation_metadata(row)
            if metadata:
                merged = existing["extras_json"].get(code, {})
                merged.update(metadata)
                existing["extras_json"][code] = merged

            if row.qc_flag is not None:
                existing["qc_flags_json"][code] = row.qc_flag
            if row.qa_flag is not None:
                existing["qa_flags_json"][code] = row.qa_flag

        return list(grouped.values())

    @staticmethod
    def _json_load(raw: str | None) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}

    def _merge_with_existing(self, conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
        current = conn.execute(
            """
            SELECT wteq, snwd, tmax, tmin, tavg, tobs, prcp, prec,
                   extras_json, qc_flags_json, qa_flags_json
            FROM snotel_observations
            WHERE station_triplet = ? AND duration = ? AND start_date = ? AND end_date = ?
            """,
            (row["station_triplet"], row["duration"], row["start_date"], row["end_date"]),
        ).fetchone()
        if current is None:
            return row

        for idx, column in enumerate(OBSERVATION_COLUMNS):
            if row[column] is None:
                row[column] = current[idx]

        existing_extras = self._json_load(current[8])
        existing_qc = self._json_load(current[9])
        existing_qa = self._json_load(current[10])

        existing_extras.update(row["extras_json"])
        existing_qc.update(row["qc_flags_json"])
        existing_qa.update(row["qa_flags_json"])

        row["extras_json"] = existing_extras
        row["qc_flags_json"] = existing_qc
        row["qa_flags_json"] = existing_qa
        return row

    def _upsert_observations_sync(self, observations: list[SnotelObservation], *, source: str) -> int:
        if not observations:
            return 0
        aggregated_rows = self._aggregate_rows(observations)
        with self._write_lock, self._connect() as conn:
            before = conn.total_changes
            prepared: list[tuple[Any, ...]] = []
            for row in aggregated_rows:
                merged = self._merge_with_existing(conn, row)
                prepared.append(
                    (
                        merged["station_triplet"],
                        merged["duration"],
                        merged["start_date"],
                        merged["end_date"],
                        merged["wteq"],
                        merged["snwd"],
                        merged["tmax"],
                        merged["tmin"],
                        merged["tavg"],
                        merged["tobs"],
                        merged["prcp"],
                        merged["prec"],
                        json.dumps(merged["extras_json"], sort_keys=True, separators=(",", ":")),
                        json.dumps(merged["qc_flags_json"], sort_keys=True, separators=(",", ":")),
                        json.dumps(merged["qa_flags_json"], sort_keys=True, separators=(",", ":")),
                        source,
                    )
                )

            conn.executemany(
                """
                INSERT INTO snotel_observations (
                    station_triplet, duration, start_date, end_date, wteq, snwd, tmax, tmin, tavg,
                    tobs, prcp, prec, extras_json, qc_flags_json, qa_flags_json, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(station_triplet, duration, start_date, end_date) DO UPDATE SET
                    wteq = excluded.wteq,
                    snwd = excluded.snwd,
                    tmax = excluded.tmax,
                    tmin = excluded.tmin,
                    tavg = excluded.tavg,
                    tobs = excluded.tobs,
                    prcp = excluded.prcp,
                    prec = excluded.prec,
                    extras_json = excluded.extras_json,
                    qc_flags_json = excluded.qc_flags_json,
                    qa_flags_json = excluded.qa_flags_json,
                    source = excluded.source;
                """,
                prepared,
            )
            return conn.total_changes - before

    async def upsert_observations(self, observations: list[SnotelObservation], *, source: str = "awdb-rest") -> int:
        return await asyncio.to_thread(self._upsert_observations_sync, observations, source=source)

    def _latest_timestamp_sync(
        self,
        station_triplet: str,
        element_code: str,
        *,
        duration: Duration | str | None = None,
    ) -> datetime | None:
        code = element_code.upper()
        duration_filter = _normalize_duration(duration).value if duration is not None else None
        where_parts = ["station_triplet = ?"]
        params: list[Any] = [station_triplet]
        if duration_filter is not None:
            where_parts.append("duration = ?")
            params.append(duration_filter)

        mapped_column = ELEMENT_COLUMN_MAP.get(code)
        if mapped_column is not None:
            where_parts.append(f"{mapped_column} IS NOT NULL")
        else:
            where_parts.append("json_extract(extras_json, ?) IS NOT NULL")
            params.append(f"$.{code}.value")

        with self._connect() as conn:
            row = conn.execute(
                f"SELECT MAX(end_date) FROM snotel_observations WHERE {' AND '.join(where_parts)};",
                params,
            ).fetchone()
            if row and isinstance(row[0], str):
                return parse_snotel_timestamp(row[0])

            state_row = conn.execute(
                """
                SELECT last_timestamp
                FROM snotel_sync_state
                WHERE station_triplet = ? AND element_code = ?;
                """,
                (station_triplet, code),
            ).fetchone()
            if state_row and isinstance(state_row[0], str):
                return parse_snotel_timestamp(state_row[0])
        return None

    async def get_latest_timestamp(
        self,
        station_triplet: str,
        element_code: str,
        *,
        duration: Duration | str | None = None,
    ) -> datetime | None:
        return await asyncio.to_thread(
            self._latest_timestamp_sync,
            station_triplet,
            element_code,
            duration=duration,
        )

    def _set_latest_timestamp_sync(
        self,
        station_triplet: str,
        element_code: str,
        last_timestamp: datetime | str,
    ) -> None:
        normalized = format_utc_timestamp(parse_snotel_timestamp(last_timestamp))
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO snotel_sync_state (station_triplet, element_code, last_timestamp)
                VALUES (?, ?, ?)
                ON CONFLICT(station_triplet, element_code) DO UPDATE SET
                    last_timestamp = excluded.last_timestamp,
                    updated_at = CURRENT_TIMESTAMP;
                """,
                (station_triplet, element_code.upper(), normalized),
            )

    async def set_latest_timestamp(
        self,
        station_triplet: str,
        element_code: str,
        last_timestamp: datetime | str,
    ) -> None:
        await asyncio.to_thread(self._set_latest_timestamp_sync, station_triplet, element_code, last_timestamp)

    def _null_outliers_sync(
        self,
        *,
        station_triplet: str,
        duration: str = "HOURLY",
        columns: list[str] | None = None,
        neighbor_span: int = 3,
        mad_scale: float = 10.0,
    ) -> dict[str, int]:
        target_columns = columns or DEFAULT_OUTLIER_COLUMNS
        results: dict[str, int] = {}
        with self._write_lock, self._connect() as conn:
            for column in target_columns:
                if column not in OBSERVATION_COLUMNS:
                    continue
                element_code = column.upper()
                rows = conn.execute(
                    f"""
                    SELECT id, {column}, qc_flags_json
                    FROM snotel_observations
                    WHERE station_triplet = ? AND duration = ?
                    ORDER BY end_date
                    """,
                    (station_triplet, duration),
                ).fetchall()
                ids = [row[0] for row in rows]
                vals = [row[1] for row in rows]
                qc_dicts = [self._json_load(row[2]) for row in rows]
                to_null: list[int] = []
                min_abs_diff = OUTLIER_MIN_ABS_DIFF.get(column, 0.0)

                for idx, value in enumerate(vals):
                    if value is None:
                        continue
                    qc_flag = qc_dicts[idx].get(element_code)
                    if isinstance(qc_flag, str) and qc_flag.strip().upper() in REJECTED_QC_FLAGS:
                        to_null.append(ids[idx])
                        continue
                    numeric = float(value)
                    if numeric in HARD_OUTLIER_SENTINELS:
                        to_null.append(ids[idx])
                        continue
                    bounds = HARD_OUTLIER_BOUNDS.get(column)
                    if bounds is not None and (numeric < bounds[0] or numeric > bounds[1]):
                        to_null.append(ids[idx])
                        continue
                    left = max(0, idx - neighbor_span)
                    right = min(len(vals), idx + neighbor_span + 1)
                    neighbors = [vals[j] for j in range(left, right) if j != idx and vals[j] is not None]
                    if len(neighbors) < max(2, neighbor_span):
                        continue
                    center = median(neighbors)
                    abs_devs = [abs(item - center) for item in neighbors]
                    mad = median(abs_devs) if abs_devs else 0.0
                    diff = abs(value - center)
                    if diff < min_abs_diff:
                        continue
                    if mad == 0:
                        if diff >= min_abs_diff * 2:
                            to_null.append(ids[idx])
                        continue
                    if diff > mad_scale * mad:
                        to_null.append(ids[idx])

                if to_null:
                    conn.executemany(
                        f"UPDATE snotel_observations SET {column} = NULL WHERE id = ?",
                        [(row_id,) for row_id in to_null],
                    )
                results[column] = len(to_null)
        return results

    async def null_outliers(
        self,
        *,
        station_triplet: str,
        duration: str = "HOURLY",
        columns: list[str] | None = None,
        neighbor_span: int = 3,
        mad_scale: float = 10.0,
    ) -> dict[str, int]:
        return await asyncio.to_thread(
            self._null_outliers_sync,
            station_triplet=station_triplet,
            duration=duration,
            columns=columns,
            neighbor_span=neighbor_span,
            mad_scale=mad_scale,
        )


    async def get_summary(
        self,
        station_triplet: str,
        *,
        duration: Duration | str = Duration.DAILY,
        window_days: int = 3,
    ) -> "SnotelSummary":
        """Build a `SnotelSummary` with day-of-year historical comparison from this SQLite store."""
        duration_enum = _normalize_duration(duration)
        return await asyncio.to_thread(
            _summarize_sqlite_sync,
            self.db_path,
            station_triplet,
            duration_enum,
            window_days,
        )


def _next_daily_date(last_timestamp: datetime | str) -> str:
    dt_pst = parse_snotel_timestamp(last_timestamp).astimezone(SNOTEL_FIXED_PST)
    return (dt_pst.date() + timedelta(days=1)).isoformat()


def _next_hourly_timestamp(last_timestamp: datetime | str) -> str:
    dt_pst = parse_snotel_timestamp(last_timestamp).astimezone(SNOTEL_FIXED_PST)
    return (dt_pst + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")


def _build_year_windows(start_date: str, end_date: str) -> list[tuple[str, str]]:
    start_year = int(start_date[:4])
    end_year = int(end_date[:4])
    windows: list[tuple[str, str]] = []
    for year in range(start_year, end_year + 1):
        window_start = f"{year}-01-01"
        window_end = f"{year}-12-31"
        if year == start_year and start_date > window_start:
            window_start = start_date
        if year == end_year and end_date < window_end:
            window_end = end_date
        windows.append((window_start, window_end))
    return windows


def _resolve_sync_user_agent(user_agent: str | None, awdb_client: AWDBClient | None) -> str:
    if user_agent and user_agent.strip():
        return user_agent.strip()
    if awdb_client is not None:
        return awdb_client.user_agent
    raise ValueError("user_agent is required when awdb_client is not provided")


async def get_elements_for_duration(
    *,
    station_triplet: str,
    user_agent: str | None = None,
    duration: Duration | str = Duration.DAILY,
    base_url: str = DEFAULT_AWDB_BASE_URL,
    awdb_client: AWDBClient | None = None,
) -> list[str]:
    duration_name = _normalize_duration(duration).value
    if awdb_client is not None:
        station_elements = await awdb_client.get_station_elements(station_triplet)
    else:
        resolved_ua = _resolve_sync_user_agent(user_agent, None)
        async with AWDBClient(user_agent=resolved_ua, base_url=base_url) as client:
            station_elements = await client.get_station_elements(station_triplet)
    matching = {
        str(item.get("elementCode")).upper()
        for item in station_elements
        if isinstance(item, dict)
        and str(item.get("durationName", "")).upper() == duration_name
        and item.get("elementCode")
        and str(item.get("elementCode")).upper() not in IGNORED_REPORT_ELEMENTS
    }
    return sorted(matching)


async def get_hourly_elements(
    *,
    station_triplet: str,
    user_agent: str,
    base_url: str = DEFAULT_AWDB_BASE_URL,
    awdb_client: AWDBClient | None = None,
) -> list[str]:
    return await get_elements_for_duration(
        station_triplet=station_triplet,
        user_agent=user_agent,
        duration=Duration.HOURLY,
        base_url=base_url,
        awdb_client=awdb_client,
    )


async def list_awdb_stations(
    *,
    user_agent: str,
    station_triplets: str | None = None,
    station_names: str | None = None,
    dco_codes: str | None = None,
    county_names: str | None = None,
    elements: str | None = None,
    durations: str | None = None,
    hucs: str | None = None,
    active_only: bool | None = None,
    return_station_elements: bool | None = None,
    base_url: str = DEFAULT_AWDB_BASE_URL,
    awdb_client: AWDBClient | None = None,
) -> list[dict[str, Any]]:
    if awdb_client is not None:
        return await awdb_client.list_stations(
            station_triplets=station_triplets,
            station_names=station_names,
            dco_codes=dco_codes,
            county_names=county_names,
            elements=elements,
            durations=durations,
            hucs=hucs,
            active_only=active_only,
            return_station_elements=return_station_elements,
        )
    async with AWDBClient(user_agent=user_agent, base_url=base_url) as client:
        return await client.list_stations(
            station_triplets=station_triplets,
            station_names=station_names,
            dco_codes=dco_codes,
            county_names=county_names,
            elements=elements,
            durations=durations,
            hucs=hucs,
            active_only=active_only,
            return_station_elements=return_station_elements,
        )


async def find_awdb_station_triplets(
    *,
    user_agent: str,
    station_names: str | None = None,
    dco_codes: str | None = None,
    county_names: str | None = None,
    elements: str | None = None,
    durations: str | None = None,
    hucs: str | None = None,
    active_only: bool | None = None,
    base_url: str = DEFAULT_AWDB_BASE_URL,
    awdb_client: AWDBClient | None = None,
) -> list[str]:
    if awdb_client is not None:
        return await awdb_client.find_station_triplets(
            station_names=station_names,
            dco_codes=dco_codes,
            county_names=county_names,
            elements=elements,
            durations=durations,
            hucs=hucs,
            active_only=active_only,
        )
    async with AWDBClient(user_agent=user_agent, base_url=base_url) as client:
        return await client.find_station_triplets(
            station_names=station_names,
            dco_codes=dco_codes,
            county_names=county_names,
            elements=elements,
            durations=durations,
            hucs=hucs,
            active_only=active_only,
        )


async def download_historical_data(
    *,
    db_path: str | Path,
    station_triplet: str,
    user_agent: str,
    element_code: str = "WTEQ",
    begin_date: str | None = None,
    end_date: str | None = None,
    duration: str = "DAILY",
    base_url: str = DEFAULT_AWDB_BASE_URL,
    awdb_client: AWDBClient | None = None,
    store: SnotelSQLiteStore | None = None,
) -> int:
    selected_store = store or SnotelSQLiteStore(db_path)
    await selected_store.initialize()
    if awdb_client is not None:
        observations = await awdb_client.get_data(
            station_triplet,
            element_code=element_code,
            begin_date=begin_date,
            end_date=end_date,
            duration=duration,
        )
    else:
        async with AWDBClient(user_agent=user_agent, base_url=base_url) as client:
            observations = await client.get_data(
                station_triplet,
                element_code=element_code,
                begin_date=begin_date,
                end_date=end_date,
                duration=duration,
            )
    changed = await selected_store.upsert_observations(observations)
    if observations:
        latest_timestamp = max(item.end_date for item in observations)
        await selected_store.set_latest_timestamp(station_triplet, element_code, latest_timestamp)
    return changed


async def update_current_data(
    *,
    db_path: str | Path,
    station_triplet: str,
    user_agent: str,
    element_code: str = "WTEQ",
    duration: str = "DAILY",
    base_url: str = DEFAULT_AWDB_BASE_URL,
    awdb_client: AWDBClient | None = None,
    store: SnotelSQLiteStore | None = None,
) -> int:
    selected_store = store or SnotelSQLiteStore(db_path)
    await selected_store.initialize()
    last_timestamp = await selected_store.get_latest_timestamp(station_triplet, element_code)
    begin_date = _next_daily_date(last_timestamp) if last_timestamp else None
    end_date = datetime.now(timezone.utc).date().isoformat()
    if begin_date and begin_date > end_date:
        return 0
    if awdb_client is not None:
        observations = await awdb_client.get_data(
            station_triplet,
            element_code=element_code,
            begin_date=begin_date,
            end_date=end_date,
            duration=duration,
        )
    else:
        async with AWDBClient(user_agent=user_agent, base_url=base_url) as client:
            observations = await client.get_data(
                station_triplet,
                element_code=element_code,
                begin_date=begin_date,
                end_date=end_date,
                duration=duration,
            )
    changed = await selected_store.upsert_observations(observations)
    if observations:
        latest_timestamp = max(item.end_date for item in observations)
        await selected_store.set_latest_timestamp(station_triplet, element_code, latest_timestamp)
    return changed


def _chunk_elements(elements: list[str], chunk_size: int) -> list[list[str]]:
    step = max(1, chunk_size)
    ordered = sorted(elements)
    return [ordered[idx : idx + step] for idx in range(0, len(ordered), step)]


async def _earliest_begin_date(
    client: AWDBClient,
    station_triplet: str,
    selected_elements: list[str],
    *,
    duration: Duration | str = Duration.DAILY,
) -> str | None:
    duration_name = _normalize_duration(duration).value
    station_elements = await client.get_station_elements(station_triplet)
    selected = {code.upper() for code in selected_elements}
    begin_candidates = [
        item["beginDate"]
        for item in station_elements
        if isinstance(item, dict)
        and str(item.get("durationName", "")).upper() == duration_name
        and str(item.get("elementCode", "")).upper() in selected
        and isinstance(item.get("beginDate"), str)
        and item["beginDate"]
    ]
    return min(begin_candidates).split(" ")[0] if begin_candidates else None


async def _earliest_hourly_begin_date(
    client: AWDBClient,
    station_triplet: str,
    selected_elements: list[str],
) -> str | None:
    return await _earliest_begin_date(
        client,
        station_triplet,
        selected_elements,
        duration=Duration.HOURLY,
    )


async def _sync_windows(
    *,
    mode: str,
    client: AWDBClient,
    store: SnotelSQLiteStore,
    station_triplet: str,
    selected_elements: list[str],
    windows: list[tuple[str, str]],
    duration: Duration | str = Duration.DAILY,
    chunk_size: int,
    max_concurrency: int,
    progress: bool,
    extra_summary: str = "",
) -> int:
    duration_enum = _normalize_duration(duration)
    batches = _chunk_elements(selected_elements, chunk_size)
    jobs = [
        (batch_idx, batch, window_idx, begin, end)
        for batch_idx, batch in enumerate(batches, start=1)
        for window_idx, (begin, end) in enumerate(windows, start=1)
    ]
    total_batches = len(batches)
    total_windows = len(windows)
    total_jobs = len(jobs)
    worker_count = min(max(1, max_concurrency), total_jobs)

    if progress:
        suffix = f" {extra_summary}" if extra_summary else ""
        print(
            f"[{mode}] station={station_triplet} duration={duration_enum.value} "
            f"elements={len(selected_elements)} batches={total_batches} "
            f"windows={total_windows} concurrency={max(1, max_concurrency)}{suffix}"
        )

    if not jobs:
        return 0

    queue: asyncio.Queue[tuple[int, list[str], int, str, str]] = asyncio.Queue()
    for job in jobs:
        queue.put_nowait(job)

    total_changed = 0
    latest_by_element: dict[str, datetime] = {}
    completed = 0

    async def _fetch_batch_resilient(
        batch: list[str],
        begin: str,
        end: str,
    ) -> list[SnotelObservation]:
        observations = await client.get_data_for_elements(
            station_triplet,
            elements=batch,
            begin_date=begin,
            end_date=end,
            duration=duration_enum.value,
        )
        if observations or len(batch) <= 1:
            return observations
        # NRCS Report Generator silently returns an empty CSV (HTTP 200) if any single
        # element in the batch is unsupported/invalid. Bisect to isolate bad elements
        # so they never poison valid neighbors (e.g. TMIN/WTEQ alongside ZDUM).
        mid = len(batch) // 2
        left = await _fetch_batch_resilient(batch[:mid], begin, end)
        right = await _fetch_batch_resilient(batch[mid:], begin, end)
        return [*left, *right]

    async def _worker() -> None:
        nonlocal total_changed, completed
        while True:
            try:
                batch_idx, batch, window_idx, begin, end = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            observations = await _fetch_batch_resilient(batch, begin, end)
            changed = await store.upsert_observations(observations)
            completed += 1
            total_changed += changed
            for item in observations:
                code = item.element_code.upper()
                prev = latest_by_element.get(code)
                if prev is None or item.end_date > prev:
                    latest_by_element[code] = item.end_date
            if progress:
                print(
                    f"[{mode}] {completed}/{total_jobs} "
                    f"batch={batch_idx}/{total_batches} window={window_idx}/{total_windows} "
                    f"year={begin[:4]} elements={','.join(batch)} "
                    f"observations={len(observations)} changed={changed} total_changed={total_changed}"
                )

    workers = [asyncio.create_task(_worker()) for _ in range(worker_count)]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for worker in workers:
            if not worker.done():
                worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise

    for code, latest_dt in latest_by_element.items():
        await store.set_latest_timestamp(station_triplet, code, latest_dt)
    return total_changed


async def _earliest_element_watermark(
    store: SnotelSQLiteStore,
    station_triplet: str,
    selected_elements: list[str],
    *,
    duration: Duration,
) -> datetime | None:
    timestamps = [
        await store.get_latest_timestamp(station_triplet, code, duration=duration)
        for code in selected_elements
    ]
    non_null = [ts for ts in timestamps if ts is not None]
    return min(non_null) if non_null else None


async def replace_history(
    *,
    db_path: str | Path,
    station_triplet: str,
    user_agent: str | None = None,
    duration: Duration | str = Duration.DAILY,
    base_url: str = DEFAULT_AWDB_BASE_URL,
    elements: list[str] | None = None,
    chunk_size: int = 10,
    max_concurrency: int = 6,
    progress: bool = True,
    awdb_client: AWDBClient | None = None,
) -> int:
    """Populate missing years for the requested duration (default DAILY) in bounded parallel batches."""
    resolved_ua = _resolve_sync_user_agent(user_agent, awdb_client)
    duration_enum = _normalize_duration(duration)
    store = SnotelSQLiteStore(db_path)
    await store.initialize()

    async def _run_with_client(client: AWDBClient) -> int:
        selected_elements = elements or await get_elements_for_duration(
            station_triplet=station_triplet,
            user_agent=resolved_ua,
            duration=duration_enum,
            awdb_client=client,
        )
        if not selected_elements:
            return 0

        today = datetime.now(timezone.utc).date().isoformat()
        earliest = await _earliest_begin_date(
            client,
            station_triplet,
            selected_elements,
            duration=duration_enum,
        ) or today
        all_windows = _build_year_windows(earliest, today)
        with sqlite3.connect(str(db_path)) as conn:
            year_rows = conn.execute(
                """
                SELECT DISTINCT SUBSTR(end_date, 1, 4)
                FROM snotel_observations
                WHERE station_triplet = ? AND duration = ?
                """,
                (station_triplet, duration_enum.value),
            ).fetchall()
        existing_years = {row[0] for row in year_rows if row and isinstance(row[0], str) and len(row[0]) == 4}
        windows = [window for window in all_windows if window[0][:4] not in existing_years]

        return await _sync_windows(
            mode="replace",
            client=client,
            store=store,
            station_triplet=station_triplet,
            selected_elements=selected_elements,
            windows=windows,
            duration=duration_enum,
            chunk_size=chunk_size,
            max_concurrency=max_concurrency,
            progress=progress,
            extra_summary=f"existing_years={len(existing_years)} missing_years={len(windows)}",
        )

    if awdb_client is not None:
        return await _run_with_client(awdb_client)
    async with AWDBClient(user_agent=resolved_ua, base_url=base_url) as client:
        return await _run_with_client(client)


async def update_history(
    *,
    db_path: str | Path,
    station_triplet: str,
    user_agent: str | None = None,
    duration: Duration | str = Duration.DAILY,
    base_url: str = DEFAULT_AWDB_BASE_URL,
    elements: list[str] | None = None,
    chunk_size: int = 10,
    max_concurrency: int = 6,
    progress: bool = True,
    awdb_client: AWDBClient | None = None,
) -> int:
    """Incrementally populate new rows for the requested duration (default DAILY) from earliest watermark."""
    resolved_ua = _resolve_sync_user_agent(user_agent, awdb_client)
    duration_enum = _normalize_duration(duration)
    store = SnotelSQLiteStore(db_path)
    await store.initialize()

    async def _run_with_client(client: AWDBClient) -> int:
        selected_elements = elements or await get_elements_for_duration(
            station_triplet=station_triplet,
            user_agent=resolved_ua,
            duration=duration_enum,
            awdb_client=client,
        )
        if not selected_elements:
            return 0

        latest_seen = await _earliest_element_watermark(
            store,
            station_triplet,
            selected_elements,
            duration=duration_enum,
        )
        if latest_seen is None:
            begin_value = await _earliest_begin_date(
                client,
                station_triplet,
                selected_elements,
                duration=duration_enum,
            )
        elif duration_enum is Duration.DAILY:
            begin_value = _next_daily_date(latest_seen)
        else:
            begin_value = _next_hourly_timestamp(latest_seen)

        now_stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        start_date = begin_value.split(" ")[0] if begin_value else now_stamp
        if start_date > now_stamp:
            return 0
        windows = _build_year_windows(start_date, now_stamp)

        return await _sync_windows(
            mode="update",
            client=client,
            store=store,
            station_triplet=station_triplet,
            selected_elements=selected_elements,
            windows=windows,
            duration=duration_enum,
            chunk_size=chunk_size,
            max_concurrency=max_concurrency,
            progress=progress,
            extra_summary=f"begin={start_date} end={now_stamp}",
        )

    if awdb_client is not None:
        return await _run_with_client(awdb_client)
    async with AWDBClient(user_agent=resolved_ua, base_url=base_url) as client:
        return await _run_with_client(client)


async def replace_hourly_history(
    *,
    db_path: str | Path,
    station_triplet: str,
    user_agent: str,
    base_url: str = DEFAULT_AWDB_BASE_URL,
    elements: list[str] | None = None,
    chunk_size: int = 10,
    max_concurrency: int = 6,
    progress: bool = True,
    awdb_client: AWDBClient | None = None,
) -> int:
    """Populate missing HOURLY years in bounded parallel batches."""
    return await replace_history(
        db_path=db_path,
        station_triplet=station_triplet,
        user_agent=user_agent,
        duration=Duration.HOURLY,
        base_url=base_url,
        elements=elements,
        chunk_size=chunk_size,
        max_concurrency=max_concurrency,
        progress=progress,
        awdb_client=awdb_client,
    )


async def update_hourly_history(
    *,
    db_path: str | Path,
    station_triplet: str,
    user_agent: str,
    base_url: str = DEFAULT_AWDB_BASE_URL,
    elements: list[str] | None = None,
    chunk_size: int = 10,
    max_concurrency: int = 6,
    progress: bool = True,
    awdb_client: AWDBClient | None = None,
) -> int:
    """Incrementally populate new HOURLY rows from the earliest element watermark until now."""
    return await update_history(
        db_path=db_path,
        station_triplet=station_triplet,
        user_agent=user_agent,
        duration=Duration.HOURLY,
        base_url=base_url,
        elements=elements,
        chunk_size=chunk_size,
        max_concurrency=max_concurrency,
        progress=progress,
        awdb_client=awdb_client,
    )


async def clean_outliers(
    *,
    db_path: str | Path,
    station_triplet: str,
    duration: Duration | str = Duration.DAILY,
    columns: list[str] | None = None,
    neighbor_span: int = 3,
    mad_scale: float = 10.0,
) -> dict[str, int]:
    store = SnotelSQLiteStore(db_path)
    await store.initialize()
    return await store.null_outliers(
        station_triplet=station_triplet,
        duration=_normalize_duration(duration).value,
        columns=columns,
        neighbor_span=neighbor_span,
        mad_scale=mad_scale,
    )


async def clean_hourly_outliers(
    *,
    db_path: str | Path,
    station_triplet: str,
    columns: list[str] | None = None,
    neighbor_span: int = 3,
    mad_scale: float = 10.0,
) -> dict[str, int]:
    return await clean_outliers(
        db_path=db_path,
        station_triplet=station_triplet,
        duration=Duration.HOURLY,
        columns=columns,
        neighbor_span=neighbor_span,
        mad_scale=mad_scale,
    )


@dataclass(slots=True, frozen=True)
class SnotelDeltas:
    """24h / 48h / 72h deltas for snow depth, SWE, and accumulated precipitation."""

    snwd_24h: Length | None = None
    snwd_48h: Length | None = None
    snwd_72h: Length | None = None
    wteq_24h: Length | None = None
    wteq_48h: Length | None = None
    wteq_72h: Length | None = None
    prec_24h: Length | None = None
    prec_48h: Length | None = None
    prec_72h: Length | None = None


@dataclass(slots=True, frozen=True)
class HistoricalMetricStats:
    """Historical day-of-year comparison statistics across prior years."""

    current: Length | None = None
    median: Length | None = None
    min: Length | None = None
    max: Length | None = None
    percent_of_median: float | None = None
    percentile: float | None = None
    sample_years: int = 0


@dataclass(slots=True, frozen=True)
class HistoricalComparison:
    """Day-of-year (±window_days) comparison against prior years in SQLite."""

    target_month_day: str
    window_days: int = 3
    snwd: HistoricalMetricStats | None = None
    wteq: HistoricalMetricStats | None = None
    prec: HistoricalMetricStats | None = None


@dataclass(slots=True, frozen=True)
class SnotelSummary:
    """Typed summary of current SNOTEL conditions, recent deltas, and historical context (metric)."""

    station_triplet: str
    duration: Duration = Duration.DAILY
    observed_at: datetime | None = None
    snwd: Length | None = None
    wteq: Length | None = None
    tobs: Temperature | None = None
    tmax: Temperature | None = None
    tmin: Temperature | None = None
    prec: Length | None = None
    water_year_precip: Length | None = None
    precip_today: Length | None = None
    precip_yesterday: Length | None = None
    deltas: SnotelDeltas = field(default_factory=SnotelDeltas)
    historical_comparison: HistoricalComparison | None = None


def _round_clean(value: float | None, ndigits: int = 2) -> float | None:
    if value is None:
        return None
    numeric = float(value)
    if math.isnan(numeric) or math.isinf(numeric):
        return None
    rounded = round(numeric, ndigits)
    return 0.0 if rounded == 0.0 else rounded


def _is_valid_value(column: str, value: float | None, qc_flag: str | None = None) -> bool:
    if value is None:
        return False
    if isinstance(qc_flag, str) and qc_flag.strip().upper() in REJECTED_QC_FLAGS:
        return False
    numeric = float(value)
    if math.isnan(numeric) or math.isinf(numeric) or numeric in HARD_OUTLIER_SENTINELS:
        return False
    bounds = HARD_OUTLIER_BOUNDS.get(column)
    return bounds is None or (bounds[0] <= numeric <= bounds[1])


def clean_hourly_series(
    series: list[tuple[datetime, float]],
    *,
    max_step_diff: float,
    mad_scale: float = 6.0,
    neighbor_span: int = 3,
    smooth_window: int = 0,
) -> list[tuple[datetime, float]]:
    """Reject ultrasonic/sensor spikes in an hourly series and optionally apply a trailing median."""
    if len(series) < 3:
        return list(series)

    cleaned: list[tuple[datetime, float]] = []
    n = len(series)
    for idx, (dt_utc, val) in enumerate(series):
        left = [series[j][1] for j in range(max(0, idx - neighbor_span), idx)]
        right = [series[j][1] for j in range(idx + 1, min(n, idx + neighbor_span + 1))]
        neighbors = left + right
        if len(neighbors) >= 2:
            local_med = float(median(neighbors))
            local_mad = float(median([abs(x - local_med) for x in neighbors]))
            threshold = max(max_step_diff, mad_scale * 1.4826 * local_mad)
            if abs(val - local_med) > threshold:
                continue
        cleaned.append((dt_utc, val))

    if smooth_window > 1 and len(cleaned) >= 2:
        smoothed: list[tuple[datetime, float]] = []
        for idx, (dt_utc, _) in enumerate(cleaned):
            window_vals = [cleaned[j][1] for j in range(max(0, idx - smooth_window + 1), idx + 1)]
            smoothed.append((dt_utc, float(median(window_vals))))
        return smoothed

    return cleaned


def _compute_delta(
    series: list[tuple[datetime, float]],
    *,
    hours: int,
    tolerance: timedelta,
    non_negative: bool = False,
) -> Length | None:
    if len(series) < 2:
        return None
    latest_dt, latest_val = series[-1]
    target_dt = latest_dt - timedelta(hours=hours)
    best_diff: timedelta | None = None
    best_val: float | None = None
    for dt_utc, val in series[:-1]:
        diff = abs(dt_utc - target_dt)
        if diff <= tolerance and (best_diff is None or diff < best_diff):
            best_diff = diff
            best_val = val
    if best_val is None:
        return None
    delta_in = latest_val - best_val
    if non_negative and delta_in < 0:
        return None
    return Length.from_in(delta_in)


def _doy_leap(month: int, day: int) -> int:
    return date(2000, month, day).timetuple().tm_yday


def _circular_day_distance(doy_a: int, doy_b: int) -> int:
    diff = abs(doy_a - doy_b)
    return min(diff, 366 - diff)


def _cohort_year(obs_date: date, target_date: date, window_days: int) -> int | None:
    target_doy = _doy_leap(target_date.month, target_date.day)
    obs_doy = _doy_leap(obs_date.month, obs_date.day)
    if _circular_day_distance(obs_doy, target_doy) > window_days:
        return None
    cohort = obs_date.year
    if target_doy <= window_days and obs_doy >= 366 - window_days:
        cohort += 1
    elif target_doy >= 366 - window_days and obs_doy <= window_days:
        cohort -= 1
    return cohort


def _build_metric_stats(
    current: Length | None,
    per_year_values_in: list[float],
) -> HistoricalMetricStats | None:
    if not per_year_values_in:
        return None
    per_year_lengths = [Length.from_in(val) for val in per_year_values_in]
    med_m = float(median(item.m for item in per_year_lengths))
    med = Length.from_m(med_m)
    pct_of_median = _round_clean((current.m / med.m) * 100.0, 1) if (current is not None and med.m > 0) else None
    percentile: float | None = None
    if current is not None:
        below = sum(1 for item in per_year_lengths if item < current)
        equal = sum(1 for item in per_year_lengths if item == current)
        percentile = _round_clean(((below + 0.5 * equal) / len(per_year_lengths)) * 100.0, 1)
    return HistoricalMetricStats(
        current=current,
        median=med,
        min=min(per_year_lengths),
        max=max(per_year_lengths),
        percent_of_median=pct_of_median,
        percentile=percentile,
        sample_years=len(per_year_lengths),
    )


def _summarize_rows(
    *,
    station_triplet: str,
    duration: Duration,
    rows: list[
        tuple[
            datetime,
            float | None,
            float | None,
            float | None,
            float | None,
            float | None,
            float | None,
            float | None,
            dict[str, Any],
        ]
    ],
    historical_comparison: HistoricalComparison | None = None,
) -> SnotelSummary:
    if not rows:
        return SnotelSummary(
            station_triplet=station_triplet,
            duration=duration,
            historical_comparison=historical_comparison,
        )

    snwd_series: list[tuple[datetime, float]] = []
    wteq_series: list[tuple[datetime, float]] = []
    tobs_series: list[tuple[datetime, float]] = []
    tmax_series: list[tuple[datetime, float]] = []
    tmin_series: list[tuple[datetime, float]] = []
    prec_series: list[tuple[datetime, float]] = []
    prcp_series: list[tuple[datetime, float]] = []
    latest_dt_utc: datetime | None = None

    for dt_utc, snwd, wteq, tobs, tmax, tmin, prec, prcp, qc_flags in rows:
        has_valid = False
        if _is_valid_value("snwd", snwd, qc_flags.get("SNWD")):
            snwd_series.append((dt_utc, float(snwd)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("wteq", wteq, qc_flags.get("WTEQ")):
            wteq_series.append((dt_utc, float(wteq)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("tobs", tobs, qc_flags.get("TOBS")):
            tobs_series.append((dt_utc, float(tobs)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("tmax", tmax, qc_flags.get("TMAX")):
            tmax_series.append((dt_utc, float(tmax)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("tmin", tmin, qc_flags.get("TMIN")):
            tmin_series.append((dt_utc, float(tmin)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("prec", prec, qc_flags.get("PREC")):
            prec_series.append((dt_utc, float(prec)))  # type: ignore[arg-type]
            has_valid = True
        if _is_valid_value("prcp", prcp, qc_flags.get("PRCP")):
            prcp_series.append((dt_utc, float(prcp)))  # type: ignore[arg-type]
            has_valid = True
        if has_valid and (latest_dt_utc is None or dt_utc > latest_dt_utc):
            latest_dt_utc = dt_utc

    for series in (snwd_series, wteq_series, tobs_series, tmax_series, tmin_series, prec_series, prcp_series):
        series.sort(key=lambda item: item[0])

    if duration is Duration.HOURLY:
        snwd_series = clean_hourly_series(snwd_series, max_step_diff=4.0, smooth_window=3)
        wteq_series = clean_hourly_series(wteq_series, max_step_diff=2.0, smooth_window=0)
        tobs_series = clean_hourly_series(tobs_series, max_step_diff=15.0, smooth_window=0)
        cleaned_latest = [
            s[-1][0]
            for s in (snwd_series, wteq_series, tobs_series, tmax_series, tmin_series, prec_series, prcp_series)
            if s
        ]
        latest_dt_utc = max(cleaned_latest) if cleaned_latest else None

    tolerance = timedelta(hours=12) if duration is Duration.DAILY else timedelta(hours=3)
    latest_snwd = snwd_series[-1] if snwd_series else None
    latest_wteq = wteq_series[-1] if wteq_series else None
    latest_tobs = tobs_series[-1] if tobs_series else None
    latest_tmax = tmax_series[-1] if tmax_series else None
    latest_tmin = tmin_series[-1] if tmin_series else None
    latest_prec = prec_series[-1] if prec_series else None

    water_year_precip: Length | None = None
    if latest_prec is not None:
        water_year_precip = Length.from_in(latest_prec[1])
    elif prcp_series and latest_dt_utc is not None:
        latest_pst_date = latest_dt_utc.astimezone(SNOTEL_FIXED_PST).date()
        wy_start_year = latest_pst_date.year if latest_pst_date.month >= 10 else latest_pst_date.year - 1
        wy_start = date(wy_start_year, 10, 1)
        wy_sum = sum(
            val
            for dt_utc, val in prcp_series
            if wy_start <= dt_utc.astimezone(SNOTEL_FIXED_PST).date() <= latest_pst_date
        )
        water_year_precip = Length.from_in(wy_sum)

    precip_today: Length | None = None
    precip_yesterday: Length | None = None
    if prec_series and latest_dt_utc is not None:
        latest_pst_date = latest_dt_utc.astimezone(SNOTEL_FIXED_PST).date()
        yesterday_pst_date = latest_pst_date - timedelta(days=1)
        midnight_prec_by_date: dict[date, float] = {}
        for dt_utc, val in prec_series:
            pst_dt = dt_utc.astimezone(SNOTEL_FIXED_PST)
            if pst_dt.hour == 0 and pst_dt.minute == 0:
                midnight_prec_by_date[pst_dt.date()] = val
        start_today_val = midnight_prec_by_date.get(latest_pst_date)
        start_yesterday_val = midnight_prec_by_date.get(yesterday_pst_date)
        if duration is Duration.HOURLY and latest_prec is not None and start_today_val is not None:
            if latest_prec[0].astimezone(SNOTEL_FIXED_PST).date() == latest_pst_date:
                diff_today = latest_prec[1] - start_today_val
                if diff_today >= 0:
                    precip_today = Length.from_in(diff_today)
        if start_today_val is not None and start_yesterday_val is not None:
            diff_yesterday = start_today_val - start_yesterday_val
            if diff_yesterday >= 0:
                precip_yesterday = Length.from_in(diff_yesterday)

    return SnotelSummary(
        station_triplet=station_triplet,
        duration=duration,
        observed_at=latest_dt_utc,
        snwd=Length.from_in(latest_snwd[1]) if latest_snwd is not None else None,
        wteq=Length.from_in(latest_wteq[1]) if latest_wteq is not None else None,
        tobs=Temperature.from_f(latest_tobs[1]) if latest_tobs is not None else None,
        tmax=Temperature.from_f(latest_tmax[1]) if latest_tmax is not None else None,
        tmin=Temperature.from_f(latest_tmin[1]) if latest_tmin is not None else None,
        prec=Length.from_in(latest_prec[1]) if latest_prec is not None else None,
        water_year_precip=water_year_precip,
        precip_today=precip_today,
        precip_yesterday=precip_yesterday,
        deltas=SnotelDeltas(
            snwd_24h=_compute_delta(snwd_series, hours=24, tolerance=tolerance),
            snwd_48h=_compute_delta(snwd_series, hours=48, tolerance=tolerance),
            snwd_72h=_compute_delta(snwd_series, hours=72, tolerance=tolerance),
            wteq_24h=_compute_delta(wteq_series, hours=24, tolerance=tolerance),
            wteq_48h=_compute_delta(wteq_series, hours=48, tolerance=tolerance),
            wteq_72h=_compute_delta(wteq_series, hours=72, tolerance=tolerance),
            prec_24h=_compute_delta(prec_series, hours=24, tolerance=tolerance, non_negative=True),
            prec_48h=_compute_delta(prec_series, hours=48, tolerance=tolerance, non_negative=True),
            prec_72h=_compute_delta(prec_series, hours=72, tolerance=tolerance, non_negative=True),
        ),
        historical_comparison=historical_comparison,
    )


def summarize_observations(
    station_triplet: str,
    observations: Iterable[SnotelObservation],
    *,
    duration: Duration | str = Duration.DAILY,
) -> SnotelSummary:
    """Compute a stateless `SnotelSummary` from parsed `SnotelObservation` records."""
    duration_enum = _normalize_duration(duration)
    aggregated = SnotelSQLiteStore._aggregate_rows(
        obs for obs in observations if obs.station_triplet == station_triplet and obs.duration is duration_enum
    )
    rows = [
        (
            parse_snotel_timestamp(row["end_date"]),
            row["snwd"],
            row["wteq"],
            row["tobs"],
            row["tmax"],
            row["tmin"],
            row["prec"],
            row["prcp"],
            row["qc_flags_json"],
        )
        for row in aggregated
    ]
    return _summarize_rows(station_triplet=station_triplet, duration=duration_enum, rows=rows)


def _select_year_values(samples: list[tuple[bool, float]]) -> list[float]:
    """Prefer scrubbed midnight (00:00 PST) readings when present for a cohort year."""
    midnight = [val for is_midnight, val in samples if is_midnight]
    return midnight if midnight else [val for _, val in samples]


def _summarize_sqlite_sync(
    db_path: str,
    station_triplet: str,
    duration: Duration,
    window_days: int,
) -> SnotelSummary:
    with sqlite3.connect(db_path) as conn:
        latest_row = conn.execute(
            """
            SELECT MAX(end_date)
            FROM snotel_observations
            WHERE station_triplet = ? AND duration = ?
              AND (snwd IS NOT NULL OR wteq IS NOT NULL OR tobs IS NOT NULL
                   OR tmax IS NOT NULL OR tmin IS NOT NULL OR prec IS NOT NULL OR prcp IS NOT NULL)
            """,
            (station_triplet, duration.value),
        ).fetchone()
        if not latest_row or not isinstance(latest_row[0], str):
            return SnotelSummary(station_triplet=station_triplet, duration=duration)

        latest_dt_utc = parse_snotel_timestamp(latest_row[0])
        latest_pst_date = latest_dt_utc.astimezone(SNOTEL_FIXED_PST).date()
        recent_cutoff_iso = format_utc_timestamp(latest_dt_utc - timedelta(days=5))
        # Also match legacy naive PST strings that might exist in older SQLite DBs.
        recent_cutoff_date = (latest_pst_date - timedelta(days=5)).isoformat()
        cutoff = min(recent_cutoff_iso, recent_cutoff_date)

        raw_recent = conn.execute(
            """
            SELECT end_date, snwd, wteq, tobs, tmax, tmin, prec, prcp, qc_flags_json
            FROM snotel_observations
            WHERE station_triplet = ? AND duration = ? AND end_date >= ?
            ORDER BY end_date ASC
            """,
            (station_triplet, duration.value, cutoff),
        ).fetchall()
        recent_rows = [
            (
                parse_snotel_timestamp(end_date),
                snwd,
                wteq,
                tobs,
                tmax,
                tmin,
                prec,
                prcp,
                SnotelSQLiteStore._json_load(qc_flags_json),
            )
            for end_date, snwd, wteq, tobs, tmax, tmin, prec, prcp, qc_flags_json in raw_recent
        ]
        summary = _summarize_rows(station_triplet=station_triplet, duration=duration, rows=recent_rows)

        water_year_precip = summary.water_year_precip
        if summary.prec is None:
            wy_start_year = latest_pst_date.year if latest_pst_date.month >= 10 else latest_pst_date.year - 1
            wy_start = f"{wy_start_year:04d}-10-01"
            prcp_rows = conn.execute(
                """
                SELECT end_date, prcp, qc_flags_json
                FROM snotel_observations
                WHERE station_triplet = ? AND duration = ? AND end_date >= ? AND prcp IS NOT NULL
                """,
                (station_triplet, duration.value, wy_start),
            ).fetchall()
            valid_prcp = [
                float(val)
                for end_date, val, qc_flags_json in prcp_rows
                if _is_valid_value("prcp", val, SnotelSQLiteStore._json_load(qc_flags_json).get("PRCP"))
                and date(wy_start_year, 10, 1) <= parse_snotel_timestamp(end_date).astimezone(SNOTEL_FIXED_PST).date() <= latest_pst_date
            ]
            if valid_prcp:
                water_year_precip = Length.from_in(sum(valid_prcp))

        # Widen SQL pre-filter by ±1 day so UTC-shifted timestamps near midnight are never missed.
        target_doy = _doy_leap(latest_pst_date.month, latest_pst_date.day)
        matching_mm_dd = sorted(
            {
                (date(2000, 1, 1) + timedelta(days=offset)).strftime("%m-%d")
                for offset in range(366)
                if _circular_day_distance(offset + 1, target_doy) <= window_days + 1
            }
        )
        placeholders = ",".join("?" for _ in matching_mm_dd)
        hist_rows = conn.execute(
            f"""
            SELECT end_date, snwd, wteq, prec, qc_flags_json
            FROM snotel_observations
            WHERE station_triplet = ?
              AND duration = ?
              AND SUBSTR(end_date, 6, 5) IN ({placeholders})
            """,
            (station_triplet, duration.value, *matching_mm_dd),
        ).fetchall()

    snwd_by_year: dict[int, list[tuple[bool, float]]] = defaultdict(list)
    wteq_by_year: dict[int, list[tuple[bool, float]]] = defaultdict(list)
    prec_by_year: dict[int, list[tuple[bool, float]]] = defaultdict(list)

    for end_date, snwd, wteq, prec, qc_flags_json in hist_rows:
        try:
            obs_pst = parse_snotel_timestamp(end_date).astimezone(SNOTEL_FIXED_PST)
        except ValueError:
            continue
        cohort = _cohort_year(obs_pst.date(), latest_pst_date, window_days)
        if cohort is None or cohort == latest_pst_date.year:
            continue
        qc_flags = SnotelSQLiteStore._json_load(qc_flags_json)
        is_midnight = obs_pst.hour == 0 and obs_pst.minute == 0
        if _is_valid_value("snwd", snwd, qc_flags.get("SNWD")):
            snwd_by_year[cohort].append((is_midnight, float(snwd)))
        if _is_valid_value("wteq", wteq, qc_flags.get("WTEQ")):
            wteq_by_year[cohort].append((is_midnight, float(wteq)))
        if _is_valid_value("prec", prec, qc_flags.get("PREC")):
            prec_by_year[cohort].append((is_midnight, float(prec)))

    snwd_stats = _build_metric_stats(
        summary.snwd,
        [float(median(_select_year_values(vals))) for vals in snwd_by_year.values() if vals],
    )
    wteq_stats = _build_metric_stats(
        summary.wteq,
        [float(median(_select_year_values(vals))) for vals in wteq_by_year.values() if vals],
    )
    prec_stats = _build_metric_stats(
        summary.prec,
        [float(median(_select_year_values(vals))) for vals in prec_by_year.values() if vals],
    )

    historical: HistoricalComparison | None = None
    if snwd_stats is not None or wteq_stats is not None or prec_stats is not None:
        historical = HistoricalComparison(
            target_month_day=latest_pst_date.strftime("%m-%d"),
            window_days=window_days,
            snwd=snwd_stats,
            wteq=wteq_stats,
            prec=prec_stats,
        )

    return SnotelSummary(
        station_triplet=summary.station_triplet,
        duration=summary.duration,
        observed_at=summary.observed_at,
        snwd=summary.snwd,
        wteq=summary.wteq,
        tobs=summary.tobs,
        tmax=summary.tmax,
        tmin=summary.tmin,
        prec=summary.prec,
        water_year_precip=water_year_precip,
        precip_today=summary.precip_today,
        precip_yesterday=summary.precip_yesterday,
        deltas=summary.deltas,
        historical_comparison=historical,
    )


async def summarize_snotel_live(
    awdb_client: AWDBClient,
    station_triplet: str,
    *,
    duration: Duration | str = Duration.DAILY,
    lookback_days: int = 5,
    elements: Sequence[str] | None = None,
    now_utc: datetime | None = None,
) -> SnotelSummary:
    """Build a stateless `SnotelSummary` (no historical comparison) from a live recent-window fetch."""
    duration_enum = _normalize_duration(duration)
    selected_elements = (
        list(elements)
        if elements is not None
        else list(
            DEFAULT_HOURLY_SUMMARY_ELEMENTS
            if duration_enum is Duration.HOURLY
            else DEFAULT_SUMMARY_ELEMENTS
        )
    )
    reference_utc = now_utc or datetime.now(timezone.utc)
    if reference_utc.tzinfo is None:
        reference_utc = reference_utc.replace(tzinfo=timezone.utc)
    end_pst_date = reference_utc.astimezone(SNOTEL_FIXED_PST).date()
    begin_pst_date = end_pst_date - timedelta(days=max(1, lookback_days))

    observations = await awdb_client.get_data_for_elements(
        station_triplet,
        elements=selected_elements,
        begin_date=begin_pst_date.isoformat(),
        end_date=end_pst_date.isoformat(),
        duration=duration_enum,
    )
    return summarize_observations(station_triplet, observations, duration=duration_enum)
