"""Concurrent SNOTEL historical backfill and incremental SQLite sync."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .client import (
    DEFAULT_AWDB_BASE_URL,
    SNOTEL_FIXED_PST,
    AWDBClient,
    Duration,
    SnotelObservation,
    _normalize_duration,
    parse_snotel_timestamp,
)
from .store import SnotelSQLiteStore

logger = logging.getLogger(__name__)

IGNORED_REPORT_ELEMENTS: frozenset[str] = frozenset({"ZDUM"})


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


def _chunk_elements(elements: list[str], chunk_size: int) -> list[list[str]]:
    step = max(1, chunk_size)
    ordered = sorted(elements)
    return [ordered[idx : idx + step] for idx in range(0, len(ordered), step)]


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
    kwargs = dict(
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
    if awdb_client is not None:
        return await awdb_client.list_stations(**kwargs)
    async with AWDBClient(user_agent=user_agent, base_url=base_url) as client:
        return await client.list_stations(**kwargs)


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
    kwargs = dict(
        station_names=station_names,
        dco_codes=dco_codes,
        county_names=county_names,
        elements=elements,
        durations=durations,
        hucs=hucs,
        active_only=active_only,
    )
    if awdb_client is not None:
        return await awdb_client.find_station_triplets(**kwargs)
    async with AWDBClient(user_agent=user_agent, base_url=base_url) as client:
        return await client.find_station_triplets(**kwargs)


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
        logger.info(
            "[%s] station=%s duration=%s elements=%d batches=%d windows=%d concurrency=%d%s",
            mode,
            station_triplet,
            duration_enum.value,
            len(selected_elements),
            total_batches,
            total_windows,
            max(1, max_concurrency),
            suffix,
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
        # NRCS Report Generator silently returns empty HTTP 200 if any element in the batch
        # is unsupported; bisect so invalid codes never poison valid neighbors.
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
                logger.info(
                    "[%s] %d/%d batch=%d/%d window=%d/%d year=%s elements=%s observations=%d changed=%d total=%d",
                    mode,
                    completed,
                    total_jobs,
                    batch_idx,
                    total_batches,
                    window_idx,
                    total_windows,
                    begin[:4],
                    ",".join(batch),
                    len(observations),
                    changed,
                    total_changed,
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
    """Populate missing years for `duration` (default DAILY) in bounded parallel batches."""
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
        existing_years = await store.get_existing_years(station_triplet, duration_enum)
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
    """Incrementally populate new rows for `duration` (default DAILY) from earliest watermark."""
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
