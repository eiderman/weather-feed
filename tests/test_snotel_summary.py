import asyncio
from datetime import datetime, timezone
from pathlib import Path

import httpx

from snotel import (
    AWDBClient,
    Duration,
    SnotelObservation,
    SnotelSQLiteStore,
    replace_daily_history,
    snotel_timestamp_to_utc_iso,
    summarize_observations,
    summarize_snotel_live,
    summarize_snotel_sqlite,
    update_daily_history,
    update_hourly_history,
)


def _obs(
    triplet: str,
    code: str,
    stamp: str,
    value: float | None,
    *,
    duration: Duration = Duration.DAILY,
) -> SnotelObservation:
    return SnotelObservation(
        station_triplet=triplet,
        element_code=code,
        ordinal=1,
        duration=duration,
        start_date=stamp,
        end_date=stamp,
        value=value,
    )


def test_fixed_pst_to_utc_across_winter_and_summer_dst() -> None:
    # SNOTEL stays in fixed PST (UTC-8) year-round — never shifts to PDT (-7) in summer.
    assert snotel_timestamp_to_utc_iso("2026-01-15 06:00") == "2026-01-15T14:00:00Z"
    assert snotel_timestamp_to_utc_iso("2026-07-15 06:00") == "2026-07-15T14:00:00Z"
    assert snotel_timestamp_to_utc_iso("2026-07-15") == "2026-07-15T08:00:00Z"
    assert snotel_timestamp_to_utc_iso("2026-01-15") == "2026-01-15T08:00:00Z"
    assert snotel_timestamp_to_utc_iso(None) is None


def test_summarize_observations_daily_deltas_and_outliers() -> None:
    triplet = "352:WA:SNTL"
    observations = [
        # Day -3
        _obs(triplet, "SNWD", "2026-02-18", 30.0),
        _obs(triplet, "WTEQ", "2026-02-18", 10.0),
        _obs(triplet, "PREC", "2026-02-18", 20.0),
        # Day -2
        _obs(triplet, "SNWD", "2026-02-19", 34.0),
        _obs(triplet, "WTEQ", "2026-02-19", 11.2),
        _obs(triplet, "PREC", "2026-02-19", 21.5),
        # Day -1
        _obs(triplet, "SNWD", "2026-02-20", 38.0),
        _obs(triplet, "WTEQ", "2026-02-20", 12.0),
        _obs(triplet, "PREC", "2026-02-20", 22.0),
        # Day 0 (with an outlier TOBS that must be ignored in favor of valid reading)
        _obs(triplet, "SNWD", "2026-02-21", 41.5),
        _obs(triplet, "WTEQ", "2026-02-21", 12.8),
        _obs(triplet, "PREC", "2026-02-21", 22.9),
        _obs(triplet, "TOBS", "2026-02-20", 27.4),
        _obs(triplet, "TOBS", "2026-02-21", -999.0),
    ]

    summary = summarize_observations(triplet, observations, duration=Duration.DAILY)
    assert summary.station_triplet == triplet
    assert summary.duration == "DAILY"
    assert summary.observed_at_utc == "2026-02-21T08:00:00Z"
    assert summary.snwd_in == 41.5
    assert summary.wteq_in == 12.8
    assert summary.tobs_f == 27.4  # outlier -999.0 skipped
    assert summary.prec_in == 22.9
    assert summary.water_year_precip_in == 22.9
    assert summary.deltas.snwd_24h_in == 3.5
    assert summary.deltas.snwd_48h_in == 7.5
    assert summary.deltas.snwd_72h_in == 11.5
    assert summary.deltas.wteq_24h_in == 0.8
    assert summary.deltas.prec_24h_in == 0.9
    assert summary.deltas.prec_48h_in == 1.4
    assert summary.deltas.prec_72h_in == 2.9
    assert summary.historical_comparison is None


def test_summarize_sqlite_daily_and_hourly_with_historical_stats(tmp_path: Path) -> None:
    async def _run() -> None:
        db_path = tmp_path / "blewett.sqlite"
        triplet = "352:WA:SNTL"
        store = SnotelSQLiteStore(db_path)
        await store.initialize()

        daily_obs = [
            # Prior years around Feb 21 (±3 days): 2022, 2023, 2024, 2025
            _obs(triplet, "SNWD", "2022-02-20", 20.0),
            _obs(triplet, "SNWD", "2022-02-21", 22.0),  # 2022 median = 21.0
            _obs(triplet, "WTEQ", "2022-02-21", 6.0),
            _obs(triplet, "SNWD", "2023-02-21", 30.0),
            _obs(triplet, "WTEQ", "2023-02-21", 9.0),
            _obs(triplet, "SNWD", "2024-02-22", 40.0),
            _obs(triplet, "WTEQ", "2024-02-22", 12.0),
            _obs(triplet, "SNWD", "2025-02-19", 50.0),
            _obs(triplet, "WTEQ", "2025-02-19", 15.0),
            # Outlier in prior year must be ignored
            _obs(triplet, "SNWD", "2025-02-21", 9999.0),
            # Out-of-window date in prior year must be excluded
            _obs(triplet, "SNWD", "2021-03-10", 100.0),
            # Current year 2026 (excluded from historical baseline)
            _obs(triplet, "SNWD", "2026-02-20", 36.0),
            _obs(triplet, "SNWD", "2026-02-21", 40.0),
            _obs(triplet, "WTEQ", "2026-02-20", 11.5),
            _obs(triplet, "WTEQ", "2026-02-21", 12.0),
            _obs(triplet, "TOBS", "2026-02-21", 28.0),
            _obs(triplet, "PREC", "2026-02-20", 19.0),
            _obs(triplet, "PREC", "2026-02-21", 19.6),
        ]
        await store.upsert_observations(daily_obs)

        # Also store HOURLY rows in the same DB to verify duration isolation.
        hourly_obs = [
            _obs(triplet, "SNWD", "2025-07-15 06:00", 10.0, duration=Duration.HOURLY),
            _obs(triplet, "SNWD", "2026-07-14 06:00", 4.0, duration=Duration.HOURLY),
            _obs(triplet, "SNWD", "2026-07-15 06:00", 2.0, duration=Duration.HOURLY),
            _obs(triplet, "TOBS", "2026-07-15 06:00", 62.5, duration=Duration.HOURLY),
        ]
        await store.upsert_observations(hourly_obs)

        daily_summary = await summarize_snotel_sqlite(store, triplet)  # defaults to DAILY
        assert daily_summary.duration == "DAILY"
        assert daily_summary.observed_at_utc == "2026-02-21T08:00:00Z"
        assert daily_summary.snwd_in == 40.0
        assert daily_summary.deltas.snwd_24h_in == 4.0
        assert daily_summary.deltas.prec_24h_in == 0.6

        hist = daily_summary.historical_comparison
        assert hist is not None
        assert hist.target_month_day == "02-21"
        assert hist.snwd is not None
        # Prior years per-year medians: [21.0, 30.0, 40.0, 50.0] -> median = 35.0
        assert hist.snwd.sample_years == 4
        assert hist.snwd.median == 35.0
        assert hist.snwd.min == 21.0
        assert hist.snwd.max == 50.0
        assert hist.snwd.percent_of_median == 114.3
        # current=40.0 -> 2 below (21, 30), 1 equal (40) => (2 + 0.5)/4 * 100 = 62.5
        assert hist.snwd.percentile == 62.5

        hourly_summary = await summarize_snotel_sqlite(store, triplet, duration=Duration.HOURLY)
        assert hourly_summary.duration == "HOURLY"
        # Fixed PST in July: 06:00 PST -> 14:00:00Z
        assert hourly_summary.observed_at_utc == "2026-07-15T14:00:00Z"
        assert hourly_summary.snwd_in == 2.0
        assert hourly_summary.tobs_f == 62.5
        assert hourly_summary.deltas.snwd_24h_in == -2.0
        assert hourly_summary.historical_comparison is not None
        assert hourly_summary.historical_comparison.snwd is not None
        assert hourly_summary.historical_comparison.snwd.sample_years == 1
        assert hourly_summary.historical_comparison.snwd.median == 10.0

    asyncio.run(_run())


def test_summarize_snotel_live_stateless() -> None:
    async def _run() -> None:
        triplet = "352:WA:SNTL"
        requested_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_paths.append(request.url.path)
            csv_text = "\n".join(
                [
                    "# comment",
                    "Date,PREC,PREC QC,PREC QA,SNWD,SNWD QC,SNWD QA,TOBS,TOBS QC,TOBS QA,WTEQ,WTEQ QC,WTEQ QA",
                    "2026-02-20,21.0,V,R,35.0,V,R,24.0,V,R,11.0,V,R",
                    "2026-02-21,21.8,V,R,38.0,V,R,26.5,V,R,11.6,V,R",
                ]
            )
            return httpx.Response(200, content=csv_text.encode("utf-8"))

        async_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.test",
        )
        awdb = AWDBClient("(example.com, dev@example.com)", client=async_client, base_url="https://example.test")
        summary = await summarize_snotel_live(
            awdb,
            triplet,
            now_utc=datetime(2026, 2, 21, 18, 0, tzinfo=timezone.utc),
        )
        await async_client.aclose()

        assert len(requested_paths) == 1
        assert "/daily/352:WA:SNTL/2026-02-16,2026-02-21/" in requested_paths[0]
        assert summary.snwd_in == 38.0
        assert summary.wteq_in == 11.6
        assert summary.tobs_f == 26.5
        assert summary.deltas.snwd_24h_in == 3.0
        assert summary.deltas.prec_24h_in == 0.8
        assert summary.historical_comparison is None

    asyncio.run(_run())


def test_update_hourly_history_uses_earliest_watermark_across_elements(tmp_path: Path, monkeypatch) -> None:
    import snotel.sync as sync_mod

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = cls(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
            return base.astimezone(tz) if tz is not None else base.replace(tzinfo=None)

    monkeypatch.setattr(sync_mod, "datetime", _FrozenDateTime)

    async def _run() -> None:
        db_path = tmp_path / "watermark.sqlite"
        triplet = "352:WA:SNTL"
        store = SnotelSQLiteStore(db_path)
        await store.initialize()

        # Element 0 (WTEQ) is ahead at Dec 23 05:00; Element 1 (SNWD) lags at Dec 21 10:00.
        await store.upsert_observations(
            [
                _obs(triplet, "WTEQ", "2026-12-23 05:00", 12.0, duration=Duration.HOURLY),
                _obs(triplet, "SNWD", "2026-12-21 10:00", 30.0, duration=Duration.HOURLY),
            ]
        )

        requested_ranges: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_ranges.append(request.url.path.split("/")[-2])
            csv_text = "# comment\n2026-12-23 06:00,32.0,V,R,12.2,V,R\n"
            return httpx.Response(200, content=csv_text.encode("utf-8"))

        async_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.test",
        )
        awdb = AWDBClient("(example.com, dev@example.com)", client=async_client, base_url="https://example.test")

        await update_hourly_history(
            db_path=db_path,
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            elements=["WTEQ", "SNWD"],
            progress=False,
            awdb_client=awdb,
        )
        await async_client.aclose()

        # Must start from Dec 21 (SNWD's lagging watermark), not Dec 23 (WTEQ's watermark).
        assert requested_ranges == ["2026-12-21,2026-12-23"]

    asyncio.run(_run())


def test_replace_and_update_daily_history(tmp_path: Path, monkeypatch) -> None:
    import snotel.sync as sync_mod

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = cls(2026, 2, 22, 12, 0, tzinfo=timezone.utc)
            return base.astimezone(tz) if tz is not None else base.replace(tzinfo=None)

    monkeypatch.setattr(sync_mod, "datetime", _FrozenDateTime)

    async def _run() -> None:
        db_path = tmp_path / "daily_sync.sqlite"
        triplet = "352:WA:SNTL"
        requested_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_paths.append(request.url.path)
            if request.url.path == "/services/v1/stations":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "stationTriplet": triplet,
                            "stationElements": [
                                {"elementCode": "SNWD", "durationName": "DAILY", "beginDate": "2026-02-20"},
                                {"elementCode": "WTEQ", "durationName": "DAILY", "beginDate": "2026-02-20"},
                            ],
                        }
                    ],
                )
            date_range = request.url.path.split("/")[-2]
            if date_range == "2026-02-20,2026-02-22":
                csv_text = "# comment\n2026-02-20,30.0,V,R,10.0,V,R\n2026-02-21,32.0,V,R,10.5,V,R\n"
            else:
                csv_text = "# comment\n2026-02-22,35.0,V,R,11.1,V,R\n"
            return httpx.Response(200, content=csv_text.encode("utf-8"))

        async_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.test",
        )
        awdb = AWDBClient("(example.com, dev@example.com)", client=async_client, base_url="https://example.test")

        replaced = await replace_daily_history(
            db_path=db_path,
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            elements=["SNWD", "WTEQ"],
            progress=False,
            awdb_client=awdb,
        )
        assert replaced == 2

        updated = await update_daily_history(
            db_path=db_path,
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            elements=["SNWD", "WTEQ"],
            progress=False,
            awdb_client=awdb,
        )
        assert updated == 1
        await async_client.aclose()

        summary = await summarize_snotel_sqlite(db_path, triplet, duration=Duration.DAILY)
        assert summary.observed_at_utc == "2026-02-22T08:00:00Z"
        assert summary.snwd_in == 35.0
        assert summary.deltas.snwd_24h_in == 3.0
        assert summary.deltas.snwd_48h_in == 5.0

    asyncio.run(_run())
