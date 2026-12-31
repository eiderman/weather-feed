"""SQLite persistence and outlier nulling for SNOTEL station-triplet timeseries."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any

from .client import (
    Duration,
    SnotelObservation,
    _normalize_duration,
    format_utc_timestamp,
    parse_snotel_timestamp,
)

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


def load_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def aggregate_observations(observations: Iterable[SnotelObservation]) -> list[dict[str, Any]]:
    """Group per-element SnotelObservation records into wide per-timestamp rows."""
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
        if compact:
            merged = existing["extras_json"].get(code, {})
            merged.update(compact)
            existing["extras_json"][code] = merged

        if row.qc_flag is not None:
            existing["qc_flags_json"][code] = row.qc_flag
        if row.qa_flag is not None:
            existing["qa_flags_json"][code] = row.qa_flag

    return list(grouped.values())


class SnotelSQLiteStore:
    """SQLite persistence for station-triplet timeseries records."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._write_lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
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
    def _create_calibration_cache_table(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS snotel_calibration_cache (
                station_triplet TEXT NOT NULL,
                duration TEXT NOT NULL,
                weather_years_key TEXT NOT NULL,
                calibration_json TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(station_triplet, duration)
            );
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
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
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
                if "start_date" not in cols or "end_date" not in cols:
                    legacy_name = self._next_legacy_table_name(conn)
                    conn.execute(f"ALTER TABLE snotel_observations RENAME TO {legacy_name};")

            self._create_observations_table(conn)
            self._create_calibration_cache_table(conn)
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

    def _merge_with_existing(self, conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
        merged = dict(row)
        current = conn.execute(
            """
            SELECT wteq, snwd, tmax, tmin, tavg, tobs, prcp, prec,
                   extras_json, qc_flags_json, qa_flags_json
            FROM snotel_observations
            WHERE station_triplet = ? AND duration = ? AND start_date = ? AND end_date = ?
            """,
            (merged["station_triplet"], merged["duration"], merged["start_date"], merged["end_date"]),
        ).fetchone()
        if current is None:
            return merged

        for idx, column in enumerate(OBSERVATION_COLUMNS):
            if merged[column] is None:
                merged[column] = current[idx]

        existing_extras = load_json_dict(current[8])
        existing_qc = load_json_dict(current[9])
        existing_qa = load_json_dict(current[10])

        existing_extras.update(merged["extras_json"])
        existing_qc.update(merged["qc_flags_json"])
        existing_qa.update(merged["qa_flags_json"])

        merged["extras_json"] = existing_extras
        merged["qc_flags_json"] = existing_qc
        merged["qa_flags_json"] = existing_qa
        return merged

    def _upsert_observations_sync(self, observations: list[SnotelObservation], *, source: str) -> int:
        if not observations:
            return 0
        aggregated_rows = aggregate_observations(observations)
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

    def _existing_years_sync(self, station_triplet: str, duration: Duration) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT SUBSTR(end_date, 1, 4)
                FROM snotel_observations
                WHERE station_triplet = ? AND duration = ?
                """,
                (station_triplet, duration.value),
            ).fetchall()
        return {row[0] for row in rows if row and isinstance(row[0], str) and len(row[0]) == 4}

    async def get_existing_years(self, station_triplet: str, duration: Duration | str) -> set[str]:
        return await asyncio.to_thread(self._existing_years_sync, station_triplet, _normalize_duration(duration))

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

    def query_latest_end_date_sync(self, station_triplet: str, duration: Duration) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT MAX(end_date)
                FROM snotel_observations
                WHERE station_triplet = ? AND duration = ?
                  AND (snwd IS NOT NULL OR wteq IS NOT NULL OR tobs IS NOT NULL
                       OR tmax IS NOT NULL OR tmin IS NOT NULL OR prec IS NOT NULL OR prcp IS NOT NULL)
                """,
                (station_triplet, duration.value),
            ).fetchone()
        return row[0] if row and isinstance(row[0], str) else None

    def query_recent_rows_sync(
        self,
        station_triplet: str,
        duration: Duration,
        cutoff: str,
    ) -> list[tuple[Any, ...]]:
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT end_date, snwd, wteq, tobs, tmax, tmin, prec, prcp, qc_flags_json
                FROM snotel_observations
                WHERE station_triplet = ? AND duration = ? AND end_date >= ?
                ORDER BY end_date ASC
                """,
                (station_triplet, duration.value, cutoff),
            ).fetchall()

    def query_water_year_prcp_sync(
        self,
        station_triplet: str,
        duration: Duration,
        wy_start: str,
    ) -> list[tuple[Any, ...]]:
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT end_date, prcp, qc_flags_json
                FROM snotel_observations
                WHERE station_triplet = ? AND duration = ? AND end_date >= ? AND prcp IS NOT NULL
                """,
                (station_triplet, duration.value, wy_start),
            ).fetchall()

    def query_historical_window_sync(
        self,
        station_triplet: str,
        duration: Duration,
        matching_mm_dd: Sequence[str],
    ) -> list[tuple[Any, ...]]:
        if not matching_mm_dd:
            return []
        placeholders = ",".join("?" for _ in matching_mm_dd)
        with self._connect() as conn:
            return conn.execute(
                f"""
                SELECT end_date, snwd, wteq, prec, qc_flags_json
                FROM snotel_observations
                WHERE station_triplet = ?
                  AND duration = ?
                  AND SUBSTR(end_date, 6, 5) IN ({placeholders})
                """,
                (station_triplet, duration.value, *matching_mm_dd),
            ).fetchall()

    def query_daily_history_sync(
        self,
        station_triplet: str,
        duration: Duration = Duration.DAILY,
    ) -> list[tuple[Any, ...]]:
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT end_date, wteq, snwd, tavg, prcp, qc_flags_json
                FROM snotel_observations
                WHERE station_triplet = ? AND duration = ?
                ORDER BY end_date ASC
                """,
                (station_triplet, duration.value),
            ).fetchall()

    def get_cached_calibration_sync(
        self,
        station_triplet: str,
        duration: Duration,
        weather_years_key: str,
    ) -> dict[str, Any] | None:
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT calibration_json
                    FROM snotel_calibration_cache
                    WHERE station_triplet = ? AND duration = ? AND weather_years_key = ?
                    """,
                    (station_triplet, duration.value, weather_years_key),
                ).fetchone()
        except sqlite3.OperationalError:
            return None
        if not row or not isinstance(row[0], str):
            return None
        parsed = load_json_dict(row[0])
        return parsed if parsed else None

    def set_cached_calibration_sync(
        self,
        station_triplet: str,
        duration: Duration,
        weather_years_key: str,
        calibration: dict[str, Any],
    ) -> None:
        payload = json.dumps(calibration, sort_keys=True, separators=(",", ":"))
        with self._write_lock, self._connect() as conn:
            self._create_calibration_cache_table(conn)
            conn.execute(
                """
                INSERT INTO snotel_calibration_cache (
                    station_triplet, duration, weather_years_key, calibration_json
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(station_triplet, duration) DO UPDATE SET
                    weather_years_key = excluded.weather_years_key,
                    calibration_json = excluded.calibration_json,
                    updated_at = CURRENT_TIMESTAMP;
                """,
                (station_triplet, duration.value, weather_years_key, payload),
            )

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
                qc_dicts = [load_json_dict(row[2]) for row in rows]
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
    ):
        """Build a `SnotelSummary` with day-of-year historical comparison from this SQLite store."""
        from .summary import summarize_snotel_store

        return await summarize_snotel_store(
            self,
            station_triplet,
            duration=duration,
            window_days=window_days,
        )
