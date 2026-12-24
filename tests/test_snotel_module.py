import asyncio
import json
import sqlite3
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
            if begin_date == "2026-02-20":
                csv_text = "\n".join(
                    [
                        "# comment",
                        "2026-02-20,12.3",
                        "2026-02-21,12.8",
                    ]
                )
            elif begin_date == "2026-02-22":
                csv_text = "\n".join(
                    [
                        "# comment",
                        "2026-02-22,13.1",
                        "2026-02-23,13.4",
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
            assert max_row[0] == "2026-02-23"
            typed_row = conn.execute(
                """
                SELECT duration, start_date, end_date, wteq, qc_flags_json, qa_flags_json, extras_json
                FROM snotel_observations
                WHERE station_triplet = ? AND start_date = ? AND end_date = ?
                """,
                (triplet, "2026-02-23", "2026-02-23"),
            ).fetchone()
            assert typed_row is not None
            assert typed_row[0] == "DAILY"
            assert typed_row[1] == "2026-02-23"
            assert typed_row[2] == "2026-02-23"
            assert typed_row[3] == 13.4
            assert typed_row[4] == "{}"
            assert typed_row[5] == "{}"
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
            if element_segment == "WTEQ::value":
                csv_text = "\n".join(["# comment", "2026-02-20,12.3", "2026-02-21,12.8"])
            elif element_segment == "SNWD::value":
                csv_text = "\n".join(["# comment", "2026-02-20,30.0", "2026-02-21,29.0"])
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
                WHERE station_triplet = ? AND start_date = '2026-02-21' AND end_date = '2026-02-21'
                """,
                (triplet,),
            ).fetchone()
            assert row is not None
            assert row[0] == 12.8
            assert row[1] == 29.0
            assert row[2] == "{}"
            assert row[3] == "{}"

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
    assert observations[0].start_date == "1980-01-01 00:00"
    assert observations[0].end_date == "1980-01-01 00:00"


def test_update_hourly_history_fetches_same_day_updates(tmp_path: Path, monkeypatch) -> None:
    from datetime import datetime, timezone
    import snotel.sync as sync_mod

    db_path = tmp_path / "hourly.sqlite"
    triplet = "352:WA:SNTL"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        csv_text = f"# comment\n{today} 02:00,4.5\n"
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
        assert await store.get_latest_timestamp(triplet, "WTEQ") == f"{today} 02:00"

    asyncio.run(_run())
