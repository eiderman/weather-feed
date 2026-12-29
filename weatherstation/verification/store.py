"""Append-only SQLite persistence for forecast verification records."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ..formatting import to_utc_iso, utc_now
from ..schema import WeatherSnapshot
from .extract import (
    ForecastRecord,
    ObservationRecord,
    extract_forecast_records,
    extract_observation_records,
)


@dataclass(frozen=True, slots=True)
class VerificationCounts:
    """Number of new records persisted during a snapshot log call."""

    forecasts_inserted: int
    observations_inserted: int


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
