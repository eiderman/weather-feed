import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import httpx

from snotel import (
    AWDBClient,
    SnotelSQLiteStore,
    download_historical_data,
    find_awdb_station_triplets,
    update_current_data,
    update_hourly_history,
)


def test_find_awdb_station_triplets_async() -> None:
    async def _run() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/services/v1/stations"
            payload = [
                {"stationTriplet": "352:WA:SNTL", "name": "Blewett Pass"},
                {"stationTriplet": "353:WA:SNTL", "name": "Fish Lake"},
                {"stationTriplet": "352:WA:SNTL", "name": "Blewett Pass"},
            ]
            return httpx.Response(200, content=json.dumps(payload).encode("utf-8"))

        transport = httpx.MockTransport(handler)
        async_client = httpx.AsyncClient(transport=transport, base_url="https://example.test")
        awdb = AWDBClient("(example.com, dev@example.com)", client=async_client, base_url="https://example.test")
        triplets = await find_awdb_station_triplets(
            user_agent="(example.com, dev@example.com)",
            dco_codes="WA",
            awdb_client=awdb,
        )
        assert triplets == ["352:WA:SNTL", "353:WA:SNTL"]
        await async_client.aclose()

    asyncio.run(_run())


def test_download_historical_and_update_current_async(tmp_path: Path) -> None:
    async def _run() -> None:
        db_path = tmp_path / "snotel.sqlite"
        triplet = "352:WA:SNTL"
        element = "WTEQ"

        def handler(request: httpx.Request) -> httpx.Response:
            prefix = "/reportGenerator/view_csv/customSingleStationReport/daily/"
            if not request.url.path.startswith(prefix):
                return httpx.Response(404, content=b"{}")
            parts = request.url.path.split("/")
            # [..., daily, <triplet>, <begin,end>, <elements>]
            date_range = parts[-2]
            begin_date = date_range.split(",")[0]
            element_segment = parts[-1]
            assert element_segment == "WTEQ::value,WTEQ::qcFlag,WTEQ::qaFlag"
            if begin_date == "2026-02-20":
                csv_text = "\n".join(
                    [
                        "# comment",
                        "2026-02-20,12.3,V,R",
                        "2026-02-21,12.8,V,R",
                    ]
                )
            elif begin_date == "2026-02-22":
                csv_text = "\n".join(
                    [
                        "# comment",
                        "2026-02-22,13.1,V,R",
                        "2026-02-23,13.4,V,P",
                    ]
                )
            else:
                csv_text = "# comment"
            return httpx.Response(200, content=csv_text.encode("utf-8"))

        transport = httpx.MockTransport(handler)
        async_client = httpx.AsyncClient(transport=transport, base_url="https://example.test")
        awdb = AWDBClient("(example.com, dev@example.com)", client=async_client, base_url="https://example.test")

        first = await download_historical_data(
            db_path=str(db_path),
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            element_code=element,
            begin_date="2026-02-20",
            end_date="2026-02-21",
            awdb_client=awdb,
        )
        assert first == 2

        second = await update_current_data(
            db_path=str(db_path),
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            element_code=element,
            awdb_client=awdb,
        )
        assert second == 2

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute("SELECT COUNT(*) FROM snotel_observations").fetchone()
            assert row is not None
            assert row[0] == 4
            max_row = conn.execute(
                """
                SELECT MAX(end_date) FROM snotel_observations
                WHERE station_triplet = ? AND wteq IS NOT NULL
                """,
                (triplet,),
            ).fetchone()
            assert max_row is not None
            assert max_row[0] == "2026-02-23T08:00:00Z"
            typed_row = conn.execute(
                """
                SELECT duration, start_date, end_date, wteq, qc_flags_json, qa_flags_json, extras_json
                FROM snotel_observations
                WHERE station_triplet = ? AND start_date = ? AND end_date = ?
                """,
                (triplet, "2026-02-23T08:00:00Z", "2026-02-23T08:00:00Z"),
            ).fetchone()
            assert typed_row is not None
            assert typed_row[0] == "DAILY"
            assert typed_row[1] == "2026-02-23T08:00:00Z"
            assert typed_row[2] == "2026-02-23T08:00:00Z"
            assert typed_row[3] == 13.4
            assert json.loads(typed_row[4]) == {"WTEQ": "V"}
            assert json.loads(typed_row[5]) == {"WTEQ": "P"}
            assert typed_row[6].startswith("{")

        await async_client.aclose()

    asyncio.run(_run())


def test_multiple_elements_share_same_row_async(tmp_path: Path) -> None:
    async def _run() -> None:
        db_path = tmp_path / "snotel_wide.sqlite"
        triplet = "352:WA:SNTL"

        def handler(request: httpx.Request) -> httpx.Response:
            prefix = "/reportGenerator/view_csv/customSingleStationReport/daily/"
            if not request.url.path.startswith(prefix):
                return httpx.Response(404, content=b"{}")
            element_segment = request.url.path.split("/")[-1]
            if element_segment == "WTEQ::value,WTEQ::qcFlag,WTEQ::qaFlag":
                csv_text = "\n".join(["# comment", "2026-02-20,12.3,V,R", "2026-02-21,12.8,V,R"])
            elif element_segment == "SNWD::value,SNWD::qcFlag,SNWD::qaFlag":
                csv_text = "\n".join(["# comment", "2026-02-20,30.0,V,R", "2026-02-21,29.0,S,P"])
            else:
                csv_text = "# comment"
            return httpx.Response(200, content=csv_text.encode("utf-8"))

        transport = httpx.MockTransport(handler)
        async_client = httpx.AsyncClient(transport=transport, base_url="https://example.test")
        awdb = AWDBClient("(example.com, dev@example.com)", client=async_client, base_url="https://example.test")

        await download_historical_data(
            db_path=str(db_path),
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            element_code="WTEQ",
            begin_date="2026-02-20",
            end_date="2026-02-21",
            awdb_client=awdb,
        )
        await download_historical_data(
            db_path=str(db_path),
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            element_code="SNWD",
            begin_date="2026-02-20",
            end_date="2026-02-21",
            awdb_client=awdb,
        )

        with sqlite3.connect(str(db_path)) as conn:
            count = conn.execute("SELECT COUNT(*) FROM snotel_observations").fetchone()[0]
            assert count == 2
            row = conn.execute(
                """
                SELECT wteq, snwd, qc_flags_json, qa_flags_json
                FROM snotel_observations
                WHERE station_triplet = ? AND start_date = '2026-02-21T08:00:00Z' AND end_date = '2026-02-21T08:00:00Z'
                """,
                (triplet,),
            ).fetchone()
            assert row is not None
            assert row[0] == 12.8
            assert row[1] == 29.0
            assert json.loads(row[2]) == {"SNWD": "S", "WTEQ": "V"}
            assert json.loads(row[3]) == {"SNWD": "P", "WTEQ": "R"}

        await async_client.aclose()

    asyncio.run(_run())


def test_hourly_date_only_defaults_to_midnight_local() -> None:
    observations = AWDBClient._parse_report_csv(
        "# comment\n1980-01-01,1.2",
        station_triplet="352:WA:SNTL",
        element_codes=["WTEQ"],
        duration="HOURLY",
        ordinal=1,
    )
    assert len(observations) == 1
    assert observations[0].start_date == datetime(1980, 1, 1, 8, 0, tzinfo=timezone.utc)
    assert observations[0].end_date == datetime(1980, 1, 1, 8, 0, tzinfo=timezone.utc)


def _freeze_sync_now(monkeypatch, year: int, month: int, day: int) -> None:
    from datetime import datetime, timezone
    import snotel.sync as sync_mod

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = cls(year, month, day, 12, 0, tzinfo=timezone.utc)
            return base.astimezone(tz) if tz is not None else base.replace(tzinfo=None)

    monkeypatch.setattr(sync_mod, "datetime", _FrozenDateTime)


def test_update_hourly_history_fetches_same_day_updates(tmp_path: Path, monkeypatch) -> None:
    import snotel.sync as sync_mod

    db_path = tmp_path / "hourly.sqlite"
    triplet = "352:WA:SNTL"
    today = "2026-12-23"
    _freeze_sync_now(monkeypatch, 2026, 12, 23)
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        csv_text = f"# comment\n{today} 02:00,4.5,V,R\n"
        return httpx.Response(200, content=csv_text.encode("utf-8"))

    class _FakeAWDBClient(AWDBClient):
        def __init__(self, user_agent: str, *, base_url: str = sync_mod.DEFAULT_AWDB_BASE_URL, **kwargs) -> None:
            async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=base_url)
            super().__init__(user_agent, base_url=base_url, client=async_client)
            self._owns_client = True

    monkeypatch.setattr(sync_mod, "AWDBClient", _FakeAWDBClient)

    async def _run() -> None:
        store = SnotelSQLiteStore(db_path)
        await store.initialize()
        await store.set_latest_timestamp(triplet, "WTEQ", f"{today} 01:00")

        changed = await update_hourly_history(
            db_path=db_path,
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            elements=["WTEQ"],
            progress=False,
        )
        assert changed == 1
        assert len(requested_paths) == 1
        assert f"{today},{today}" in requested_paths[0]
        assert requested_paths[0].endswith("WTEQ::value,WTEQ::qcFlag,WTEQ::qaFlag")
        assert await store.get_latest_timestamp(triplet, "WTEQ") == datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)

    asyncio.run(_run())


def test_get_data_for_elements_flags_on_and_off() -> None:
    async def _run() -> None:
        requested_segments: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            segment = request.url.path.split("/")[-1]
            requested_segments.append(segment)
            if "qcFlag" in segment:
                csv_text = (
                    "# comment\n"
                    "Date,SNWD,SNWD QC,SNWD QA,WTEQ,WTEQ QC,WTEQ QA\n"
                    "2026-12-20,10.5,,,3.2,V,R\n"
                    "2026-12-21,,,, , ,M\n"
                )
            else:
                csv_text = (
                    "# comment\n"
                    "Date,SNWD,WTEQ\n"
                    "2026-12-20,10.5,3.2\n"
                    "2026-12-21,,4.0\n"
                )
            return httpx.Response(200, content=csv_text.encode("utf-8"))

        async_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.test",
        )
        awdb = AWDBClient("(example.com, dev@example.com)", client=async_client, base_url="https://example.test")

        with_flags = await awdb.get_data_for_elements(
            "352:WA:SNTL",
            elements=["WTEQ", "SNWD"],
            begin_date="2026-12-20",
            end_date="2026-12-21",
            duration="DAILY",
            get_flags=True,
        )
        without_flags = await awdb.get_data_for_elements(
            "352:WA:SNTL",
            elements=["WTEQ", "SNWD"],
            begin_date="2026-12-20",
            end_date="2026-12-21",
            duration="DAILY",
            get_flags=False,
        )
        await async_client.aclose()

        assert requested_segments == [
            "SNWD::value,SNWD::qcFlag,SNWD::qaFlag,WTEQ::value,WTEQ::qcFlag,WTEQ::qaFlag",
            "SNWD::value,WTEQ::value",
        ]
        assert [(o.element_code, o.value, o.qc_flag, o.qa_flag) for o in with_flags] == [
            ("SNWD", 10.5, None, None),
            ("WTEQ", 3.2, "V", "R"),
            ("SNWD", None, None, None),
            ("WTEQ", None, None, "M"),
        ]
        assert [(o.element_code, o.value, o.qc_flag, o.qa_flag) for o in without_flags] == [
            ("SNWD", 10.5, None, None),
            ("WTEQ", 3.2, None, None),
            ("SNWD", None, None, None),
            ("WTEQ", 4.0, None, None),
        ]

    asyncio.run(_run())


def test_update_hourly_history_respects_chunk_size(tmp_path: Path, monkeypatch) -> None:
    import snotel.sync as sync_mod

    db_path = tmp_path / "chunked.sqlite"
    triplet = "352:WA:SNTL"
    today = "2026-12-23"
    _freeze_sync_now(monkeypatch, 2026, 12, 23)
    element_segments: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        segment = request.url.path.split("/")[-1]
        element_segments.append(segment)
        if segment.startswith("WTEQ"):
            csv_text = f"# comment\n{today} 02:00,4.5,V,R\n"
        else:
            csv_text = f"# comment\n{today} 02:00,12.0,S,P,32.0,V,R\n"
        return httpx.Response(200, content=csv_text.encode("utf-8"))

    class _FakeAWDBClient(AWDBClient):
        def __init__(self, user_agent: str, *, base_url: str = sync_mod.DEFAULT_AWDB_BASE_URL, **kwargs) -> None:
            async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=base_url)
            super().__init__(user_agent, base_url=base_url, client=async_client)
            self._owns_client = True

    monkeypatch.setattr(sync_mod, "AWDBClient", _FakeAWDBClient)

    async def _run() -> None:
        store = SnotelSQLiteStore(db_path)
        await store.initialize()
        await store.set_latest_timestamp(triplet, "WTEQ", f"{today} 01:00")

        changed = await update_hourly_history(
            db_path=db_path,
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            elements=["WTEQ", "SNWD", "TOBS"],
            chunk_size=2,
            progress=False,
        )
        assert changed >= 1
        assert sorted(element_segments) == [
            "SNWD::value,SNWD::qcFlag,SNWD::qaFlag,TOBS::value,TOBS::qcFlag,TOBS::qaFlag",
            "WTEQ::value,WTEQ::qcFlag,WTEQ::qaFlag",
        ]
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                """
                SELECT wteq, snwd, tobs, qc_flags_json, qa_flags_json
                FROM snotel_observations
                WHERE station_triplet = ? AND duration = 'HOURLY' AND end_date = ?
                """,
                (triplet, f"{today}T10:00:00Z"),
            ).fetchone()
        assert row is not None
        assert row[:3] == (4.5, 12.0, 32.0)
        assert json.loads(row[3]) == {"SNWD": "S", "TOBS": "V", "WTEQ": "V"}
        assert json.loads(row[4]) == {"SNWD": "P", "TOBS": "R", "WTEQ": "R"}

    asyncio.run(_run())


def test_replace_hourly_history_respects_chunk_size_and_concurrency(tmp_path: Path, monkeypatch) -> None:
    from snotel import Duration, SnotelObservation, replace_hourly_history
    import snotel.sync as sync_mod

    db_path = tmp_path / "replace_chunked.sqlite"
    triplet = "352:WA:SNTL"
    _freeze_sync_now(monkeypatch, 2026, 12, 23)
    in_flight = 0
    max_in_flight = 0
    calls: list[tuple[str, str, str]] = []

    class _FakeAWDBClient(AWDBClient):
        def __init__(self, user_agent: str, *, base_url: str = sync_mod.DEFAULT_AWDB_BASE_URL, **kwargs) -> None:
            super().__init__(user_agent, base_url=base_url, client=httpx.AsyncClient(base_url=base_url))
            self._owns_client = True

        async def get_station_elements(self, station_triplet: str) -> list[dict]:
            return [
                {"elementCode": code, "durationName": "HOURLY", "beginDate": "2025-01-01"}
                for code in ("SNWD", "TOBS", "WTEQ")
            ]

        async def get_data_for_elements(self, station_triplet: str, *, elements: list[str], begin_date, end_date, **kwargs):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                label = ",".join(sorted(elements))
                calls.append((label, begin_date, end_date))
                # Finish 2026 before 2025 so watermark aggregation must take the max, not last completed.
                delay = 0.01 if begin_date.startswith("2026") else 0.04
                await asyncio.sleep(delay)
                stamp = f"{begin_date[:4]}-06-15 08:00"
                return [
                    SnotelObservation(
                        station_triplet=station_triplet,
                        element_code=code,
                        ordinal=1,
                        duration=Duration.HOURLY,
                        start_date=stamp,
                        end_date=stamp,
                        value=10.0 if code == "SNWD" else (25.0 if code == "TOBS" else 4.0),
                        qc_flag="V",
                        qa_flag="R",
                    )
                    for code in elements
                ]
            finally:
                in_flight -= 1

    monkeypatch.setattr(sync_mod, "AWDBClient", _FakeAWDBClient)

    async def _run() -> None:
        store = SnotelSQLiteStore(db_path)
        changed = await replace_hourly_history(
            db_path=db_path,
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            elements=["WTEQ", "SNWD", "TOBS"],
            chunk_size=2,
            max_concurrency=2,
            progress=False,
        )
        assert changed == 4
        assert max_in_flight == 2
        assert sorted(calls) == [
            ("SNWD,TOBS", "2025-01-01", "2025-12-31"),
            ("SNWD,TOBS", "2026-01-01", "2026-12-23"),
            ("WTEQ", "2025-01-01", "2025-12-31"),
            ("WTEQ", "2026-01-01", "2026-12-23"),
        ]
        with sqlite3.connect(str(db_path)) as conn:
            rows = conn.execute(
                """
                SELECT end_date, wteq, snwd, tobs
                FROM snotel_observations
                WHERE station_triplet = ? AND duration = 'HOURLY'
                ORDER BY end_date
                """,
                (triplet,),
            ).fetchall()
        assert rows == [
            ("2025-06-15T16:00:00Z", 4.0, 10.0, 25.0),
            ("2026-06-15T16:00:00Z", 4.0, 10.0, 25.0),
        ]
        for code in ("SNWD", "TOBS", "WTEQ"):
            assert await store.get_latest_timestamp(triplet, code) == datetime(2026, 6, 15, 16, 0, tzinfo=timezone.utc)

    asyncio.run(_run())
