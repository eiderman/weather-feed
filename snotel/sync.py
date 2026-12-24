"""SQLite sync helpers for SNOTEL observations."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any

from .client import AWDBClient, DEFAULT_AWDB_BASE_URL, SnotelObservation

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
        with self._connect() as conn:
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
            key = (row.station_triplet, row.duration, row.start_date, row.end_date)
            existing = grouped.get(key)
            if existing is None:
                existing = {
                    "station_triplet": row.station_triplet,
                    "duration": row.duration,
                    "start_date": row.start_date,
                    "end_date": row.end_date,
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
        with self._connect() as conn:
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

    def _latest_timestamp_sync(self, station_triplet: str, element_code: str) -> str | None:
        code = element_code.upper()
        with self._connect() as conn:
            mapped_column = ELEMENT_COLUMN_MAP.get(code)
            if mapped_column is not None:
                row = conn.execute(
                    f"""
                    SELECT MAX(end_date)
                    FROM snotel_observations
                    WHERE station_triplet = ? AND {mapped_column} IS NOT NULL;
                    """,
                    (station_triplet,),
                ).fetchone()
            else:
                json_path = f"$.{code}.value"
                row = conn.execute(
                    """
                    SELECT MAX(end_date)
                    FROM snotel_observations
                    WHERE station_triplet = ? AND json_extract(extras_json, ?) IS NOT NULL;
                    """,
                    (station_triplet, json_path),
                ).fetchone()

            if row and isinstance(row[0], str):
                return row[0]

            state_row = conn.execute(
                """
                SELECT last_timestamp
                FROM snotel_sync_state
                WHERE station_triplet = ? AND element_code = ?;
                """,
                (station_triplet, code),
            ).fetchone()
            if state_row and isinstance(state_row[0], str):
                return state_row[0]
        return None

    async def get_latest_timestamp(self, station_triplet: str, element_code: str) -> str | None:
        return await asyncio.to_thread(self._latest_timestamp_sync, station_triplet, element_code)

    def _set_latest_timestamp_sync(self, station_triplet: str, element_code: str, last_timestamp: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO snotel_sync_state (station_triplet, element_code, last_timestamp)
                VALUES (?, ?, ?)
                ON CONFLICT(station_triplet, element_code) DO UPDATE SET
                    last_timestamp = excluded.last_timestamp,
                    updated_at = CURRENT_TIMESTAMP;
                """,
                (station_triplet, element_code.upper(), last_timestamp),
            )

    async def set_latest_timestamp(self, station_triplet: str, element_code: str, last_timestamp: str) -> None:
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
        with self._connect() as conn:
            for column in target_columns:
                if column not in OBSERVATION_COLUMNS:
                    continue
                rows = conn.execute(
                    f"""
                    SELECT id, {column}
                    FROM snotel_observations
                    WHERE station_triplet = ? AND duration = ?
                    ORDER BY end_date
                    """,
                    (station_triplet, duration),
                ).fetchall()
                ids = [row[0] for row in rows]
                vals = [row[1] for row in rows]
                to_null: list[int] = []
                min_abs_diff = OUTLIER_MIN_ABS_DIFF.get(column, 0.0)

                for idx, value in enumerate(vals):
                    if value is None:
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


def _next_daily_date(last_timestamp: str) -> str:
    normalized = last_timestamp
    if normalized.endswith("Z"):
        normalized = normalized.replace("Z", "+00:00")
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(f"{normalized}T00:00:00")
        except ValueError:
            parsed = None
    if parsed is None:
        return last_timestamp
    return (parsed.date() + timedelta(days=1)).isoformat()


def _next_hourly_timestamp(last_timestamp: str) -> str:
    normalized = last_timestamp.replace("T", " ")
    parsed: datetime | None = None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(normalized, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        return last_timestamp
    return (parsed + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")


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


async def get_hourly_elements(
    *,
    station_triplet: str,
    user_agent: str,
    base_url: str = DEFAULT_AWDB_BASE_URL,
    awdb_client: AWDBClient | None = None,
) -> list[str]:
    if awdb_client is not None:
        station_elements = await awdb_client.get_station_elements(station_triplet)
    else:
        async with AWDBClient(user_agent=user_agent, base_url=base_url) as client:
            station_elements = await client.get_station_elements(station_triplet)
    hourly = {
        str(item.get("elementCode")).upper()
        for item in station_elements
        if isinstance(item, dict)
        and str(item.get("durationName", "")).upper() == "HOURLY"
        and item.get("elementCode")
    }
    return sorted(hourly)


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
) -> int:
    """Populate missing HOURLY years using one all-sensors call per missing year."""
    store = SnotelSQLiteStore(db_path)
    await store.initialize()

    async with AWDBClient(user_agent=user_agent, base_url=base_url) as client:
        selected_elements = elements or await get_hourly_elements(
            station_triplet=station_triplet,
            user_agent=user_agent,
            awdb_client=client,
        )
        if not selected_elements:
            return 0

        station_elements = await client.get_station_elements(station_triplet)
        begin_candidates: list[str] = []
        for item in station_elements:
            if not isinstance(item, dict):
                continue
            code = str(item.get("elementCode", "")).upper()
            duration = str(item.get("durationName", "")).upper()
            if duration != "HOURLY" or code not in set(selected_elements):
                continue
            begin_raw = item.get("beginDate")
            if isinstance(begin_raw, str) and begin_raw:
                begin_candidates.append(begin_raw)
        earliest = min(begin_candidates).split(" ")[0] if begin_candidates else None
        today = datetime.now(timezone.utc).date().isoformat()
        if earliest is None:
            earliest = today

        all_windows = _build_year_windows(earliest, today)
        with sqlite3.connect(str(db_path)) as conn:
            year_rows = conn.execute(
                """
                SELECT DISTINCT SUBSTR(end_date, 1, 4)
                FROM snotel_observations
                WHERE station_triplet = ? AND duration = 'HOURLY'
                """,
                (station_triplet,),
            ).fetchall()
        existing_years = {row[0] for row in year_rows if row and isinstance(row[0], str) and len(row[0]) == 4}
        windows = [window for window in all_windows if window[0][:4] not in existing_years]

        total_changed = 0
        all_latest: str | None = None
        batch = sorted(selected_elements)
        if progress:
            print(
                f"[replace] station={station_triplet} elements={len(batch)} "
                f"existing_years={len(existing_years)} missing_years={len(windows)}"
            )
        for idx, (begin, end) in enumerate(windows, start=1):
            observations = await client.get_data_for_elements(
                station_triplet,
                elements=batch,
                begin_date=begin,
                end_date=end,
                duration="HOURLY",
            )
            changed = await store.upsert_observations(observations)
            total_changed += changed
            latest = max((item.end_date for item in observations), default="")
            if latest and (all_latest is None or latest > all_latest):
                all_latest = latest
            if progress:
                print(
                    f"[replace] {idx}/{len(windows)} year={begin[:4]} "
                    f"observations={len(observations)} changed={changed} total_changed={total_changed}"
                )

    if all_latest is not None:
        for code in selected_elements:
            await store.set_latest_timestamp(station_triplet, code, all_latest)
    return total_changed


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
) -> int:
    """Incrementally populate new HOURLY rows from latest timestamp until now."""
    store = SnotelSQLiteStore(db_path)
    await store.initialize()

    async with AWDBClient(user_agent=user_agent, base_url=base_url) as client:
        selected_elements = elements or await get_hourly_elements(
            station_triplet=station_triplet,
            user_agent=user_agent,
            awdb_client=client,
        )
        if not selected_elements:
            return 0

        latest_seen = await store.get_latest_timestamp(station_triplet, selected_elements[0])
        if latest_seen is None:
            station_elements = await client.get_station_elements(station_triplet)
            begin_candidates = []
            for item in station_elements:
                if not isinstance(item, dict):
                    continue
                code = str(item.get("elementCode", "")).upper()
                duration = str(item.get("durationName", "")).upper()
                if duration == "HOURLY" and code in set(selected_elements):
                    begin_raw = item.get("beginDate")
                    if isinstance(begin_raw, str) and begin_raw:
                        begin_candidates.append(begin_raw)
            begin_value = min(begin_candidates).split(" ")[0] if begin_candidates else None
        else:
            begin_value = _next_hourly_timestamp(latest_seen)

        now_stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        start_date = begin_value.split(" ")[0] if begin_value else now_stamp
        if start_date > now_stamp:
            return 0
        windows = _build_year_windows(start_date, now_stamp)
        batches = [sorted(selected_elements)]
        total_batches = len(batches)
        total_windows = len(windows)
        semaphore = asyncio.Semaphore(max(1, max_concurrency))

        async def _fetch_window(
            batch_idx: int,
            batch: list[str],
            window_idx: int,
            begin: str,
            end: str,
        ) -> tuple[int, int, str, str, int]:
            async with semaphore:
                observations = await client.get_data_for_elements(
                    station_triplet,
                    elements=batch,
                    begin_date=begin,
                    end_date=end,
                    duration="HOURLY",
                )
            changed = await store.upsert_observations(observations)
            latest = max((item.end_date for item in observations), default="")
            return batch_idx, window_idx, latest, ",".join(batch), changed

        if progress:
            print(
                f"[update] station={station_triplet} elements={len(selected_elements)} "
                f"batches={total_batches} windows={total_windows} concurrency={max(1, max_concurrency)} "
                f"begin={start_date} end={now_stamp}"
            )

        tasks = [
            asyncio.create_task(_fetch_window(batch_idx, batch, window_idx, begin, end))
            for batch_idx, batch in enumerate(batches, start=1)
            for window_idx, (begin, end) in enumerate(windows, start=1)
        ]

        total_changed = 0
        all_latest: str | None = None
        completed = 0
        for task in asyncio.as_completed(tasks):
            batch_idx, window_idx, latest, batch_label, changed = await task
            completed += 1
            total_changed += changed
            if latest and (all_latest is None or latest > all_latest):
                all_latest = latest
            if progress:
                print(
                    f"[update] {completed}/{len(tasks)} "
                    f"batch={batch_idx}/{total_batches} window={window_idx}/{total_windows} "
                    f"elements={batch_label} changed={changed} total_changed={total_changed}"
                )

    if all_latest is not None:
        for code in selected_elements:
            await store.set_latest_timestamp(station_triplet, code, all_latest)
    return total_changed


async def clean_hourly_outliers(
    *,
    db_path: str | Path,
    station_triplet: str,
    columns: list[str] | None = None,
    neighbor_span: int = 3,
    mad_scale: float = 10.0,
) -> dict[str, int]:
    store = SnotelSQLiteStore(db_path)
    await store.initialize()
    return await store.null_outliers(
        station_triplet=station_triplet,
        duration="HOURLY",
        columns=columns,
        neighbor_span=neighbor_span,
        mad_scale=mad_scale,
    )
