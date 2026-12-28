import asyncio
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from weatherstation.sources.snotel import (
    AWDBClient,
    Duration,
    SnotelObservation,
    SnotelSQLiteStore,
    parse_snotel_timestamp,
    replace_history,
    summarize_observations,
    summarize_snotel_live,
    update_history,
)


def _obs(
    triplet: str,
    code: str,
    stamp: str,
    value: float | None,
    *,
    duration: Duration = Duration.DAILY,
    qc_flag: str | None = None,
) -> SnotelObservation:
    return SnotelObservation(
        station_triplet=triplet,
        element_code=code,
        ordinal=1,
        duration=duration,
        start_date=parse_snotel_timestamp(stamp),
        end_date=parse_snotel_timestamp(stamp),
        value=value,
        qc_flag=qc_flag,
    )


def test_fixed_pst_to_utc_across_winter_and_summer_dst() -> None:
    # SNOTEL stays in fixed PST (UTC-8) year-round — never shifts to PDT (-7) in summer.
    assert parse_snotel_timestamp("2026-01-15 06:00") == datetime(2026, 1, 15, 14, 0, tzinfo=timezone.utc)
    assert parse_snotel_timestamp("2026-07-15 06:00") == datetime(2026, 7, 15, 14, 0, tzinfo=timezone.utc)
    assert parse_snotel_timestamp("2026-07-15") == datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    assert parse_snotel_timestamp("2026-01-15") == datetime(2026, 1, 15, 8, 0, tzinfo=timezone.utc)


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
        _obs(triplet, "TMAX", "2026-02-21", 34.2),
        _obs(triplet, "TMIN", "2026-02-21", 19.8),
    ]

    summary = summarize_observations(triplet, observations, duration=Duration.DAILY)
    assert summary.station_triplet == triplet
    assert summary.duration is Duration.DAILY
    assert summary.observed_at == datetime(2026, 2, 21, 8, 0, tzinfo=timezone.utc)
    assert summary.snwd is not None and summary.snwd.in_ == pytest.approx(41.5)
    assert summary.wteq is not None and summary.wteq.in_ == pytest.approx(12.8)
    assert summary.tobs is not None and summary.tobs.f == pytest.approx(27.4)  # outlier -999.0 skipped
    assert summary.tmax is not None and summary.tmax.f == pytest.approx(34.2)
    assert summary.tmin is not None and summary.tmin.f == pytest.approx(19.8)
    assert summary.prec is not None and summary.prec.in_ == pytest.approx(22.9)
    assert summary.water_year_precip is not None and summary.water_year_precip.in_ == pytest.approx(22.9)
    assert summary.deltas.snwd_24h is not None and summary.deltas.snwd_24h.in_ == pytest.approx(3.5)
    assert summary.deltas.snwd_48h is not None and summary.deltas.snwd_48h.in_ == pytest.approx(7.5)
    assert summary.deltas.snwd_72h is not None and summary.deltas.snwd_72h.in_ == pytest.approx(11.5)
    assert summary.deltas.wteq_24h is not None and summary.deltas.wteq_24h.in_ == pytest.approx(0.8)
    assert summary.deltas.prec_24h is not None and summary.deltas.prec_24h.in_ == pytest.approx(0.9)
    assert summary.deltas.prec_48h is not None and summary.deltas.prec_48h.in_ == pytest.approx(1.4)
    assert summary.deltas.prec_72h is not None and summary.deltas.prec_72h.in_ == pytest.approx(2.9)
    assert summary.historical_comparison is None


def test_store_get_summary_daily_and_hourly_with_midnight_preference(tmp_path: Path) -> None:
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

        # Store HOURLY rows including both midnight (00:00 PST scrubbed) and midday (noisy) readings.
        hourly_obs = [
            _obs(triplet, "SNWD", "2025-07-15 00:00", 10.0, duration=Duration.HOURLY),
            _obs(triplet, "SNWD", "2025-07-15 12:00", 18.0, duration=Duration.HOURLY),
            _obs(triplet, "SNWD", "2026-07-14 06:00", 4.0, duration=Duration.HOURLY),
            _obs(triplet, "SNWD", "2026-07-15 06:00", 2.0, duration=Duration.HOURLY),
            _obs(triplet, "TOBS", "2026-07-15 06:00", 62.5, duration=Duration.HOURLY),
        ]
        await store.upsert_observations(hourly_obs)

        daily_summary = await store.get_summary(triplet)  # defaults to DAILY
        assert daily_summary.duration is Duration.DAILY
        assert daily_summary.observed_at == datetime(2026, 2, 21, 8, 0, tzinfo=timezone.utc)
        assert daily_summary.snwd is not None and daily_summary.snwd.in_ == pytest.approx(40.0)
        assert daily_summary.deltas.snwd_24h is not None and daily_summary.deltas.snwd_24h.in_ == pytest.approx(4.0)
        assert daily_summary.deltas.prec_24h is not None and daily_summary.deltas.prec_24h.in_ == pytest.approx(0.6)

        hist = daily_summary.historical_comparison
        assert hist is not None
        assert hist.target_month_day == "02-21"
        assert hist.snwd is not None
        # Prior years per-year medians: [21.0, 30.0, 40.0, 50.0] -> median = 35.0
        assert hist.snwd.sample_years == 4
        assert hist.snwd.median is not None and hist.snwd.median.in_ == pytest.approx(35.0)
        assert hist.snwd.min is not None and hist.snwd.min.in_ == pytest.approx(21.0)
        assert hist.snwd.max is not None and hist.snwd.max.in_ == pytest.approx(50.0)
        assert hist.snwd.percent_of_median == 114.3
        assert hist.snwd.percentile == 62.5

        hourly_summary = await store.get_summary(triplet, duration=Duration.HOURLY)
        assert hourly_summary.duration is Duration.HOURLY
        # Fixed PST in July: 06:00 PST -> 14:00:00Z
        assert hourly_summary.observed_at == datetime(2026, 7, 15, 14, 0, tzinfo=timezone.utc)
        assert hourly_summary.snwd is not None and hourly_summary.snwd.in_ == pytest.approx(2.0)
        assert hourly_summary.tobs is not None and hourly_summary.tobs.f == pytest.approx(62.5)
        assert hourly_summary.deltas.snwd_24h is not None and hourly_summary.deltas.snwd_24h.in_ == pytest.approx(-2.0)
        assert hourly_summary.historical_comparison is not None
        assert hourly_summary.historical_comparison.snwd is not None
        assert hourly_summary.historical_comparison.snwd.sample_years == 1
        # Prefers the 00:00 PST midnight reading (10.0) over midday (18.0)
        assert hourly_summary.historical_comparison.snwd.median is not None
        assert hourly_summary.historical_comparison.snwd.median.in_ == pytest.approx(10.0)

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
                    "Date,PREC,PREC QC,PREC QA,SNWD,SNWD QC,SNWD QA,TMAX,TMAX QC,TMAX QA,TMIN,TMIN QC,TMIN QA,TOBS,TOBS QC,TOBS QA,WTEQ,WTEQ QC,WTEQ QA",
                    "2026-02-20,21.0,V,R,35.0,V,R,31.5,V,R,18.0,V,R,24.0,V,R,11.0,V,R",
                    "2026-02-21,21.8,V,R,38.0,V,R,33.4,V,R,20.2,V,R,26.5,V,R,11.6,V,R",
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
        assert summary.observed_at == datetime(2026, 2, 21, 8, 0, tzinfo=timezone.utc)
        assert summary.snwd is not None and summary.snwd.in_ == pytest.approx(38.0)
        assert summary.wteq is not None and summary.wteq.in_ == pytest.approx(11.6)
        assert summary.tobs is not None and summary.tobs.f == pytest.approx(26.5)
        assert summary.tmax is not None and summary.tmax.f == pytest.approx(33.4)
        assert summary.tmin is not None and summary.tmin.f == pytest.approx(20.2)
        assert summary.deltas.snwd_24h is not None and summary.deltas.snwd_24h.in_ == pytest.approx(3.0)
        assert summary.deltas.prec_24h is not None and summary.deltas.prec_24h.in_ == pytest.approx(0.8)
        assert summary.historical_comparison is None

    asyncio.run(_run())


def test_update_hourly_history_uses_earliest_watermark_across_elements(tmp_path: Path, monkeypatch) -> None:
    import weatherstation.sources.snotel.sync as sync_mod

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

        # Element 0 (WTEQ) is ahead at Dec 23 05:00 PST; Element 1 (SNWD) lags at Dec 21 10:00 PST.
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

        await update_history(
            db_path=db_path,
            station_triplet=triplet,
            duration=Duration.HOURLY,
            elements=["WTEQ", "SNWD"],
            progress=False,
            awdb_client=awdb,
        )
        await async_client.aclose()

        # Must start from Dec 21 (SNWD's lagging watermark), not Dec 23 (WTEQ's watermark).
        assert requested_ranges == ["2026-12-21,2026-12-23"]

    asyncio.run(_run())


def test_replace_and_update_daily_history(tmp_path: Path, monkeypatch) -> None:
    import weatherstation.sources.snotel.sync as sync_mod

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

        replaced = await replace_history(
            db_path=db_path,
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            elements=["SNWD", "WTEQ"],
            progress=False,
            awdb_client=awdb,
        )
        assert replaced == 2

        updated = await update_history(
            db_path=db_path,
            station_triplet=triplet,
            user_agent="(example.com, dev@example.com)",
            elements=["SNWD", "WTEQ"],
            progress=False,
            awdb_client=awdb,
        )
        assert updated == 1
        await async_client.aclose()

        store = SnotelSQLiteStore(db_path)
        summary = await store.get_summary(triplet, duration=Duration.DAILY)
        assert summary.observed_at == datetime(2026, 2, 22, 8, 0, tzinfo=timezone.utc)
        assert summary.snwd is not None and summary.snwd.in_ == pytest.approx(35.0)
        assert summary.deltas.snwd_24h is not None and summary.deltas.snwd_24h.in_ == pytest.approx(3.0)
        assert summary.deltas.snwd_48h is not None and summary.deltas.snwd_48h.in_ == pytest.approx(5.0)

    asyncio.run(_run())


def test_qc_flags_s_and_r_filtered_in_summary_and_null_outliers(tmp_path: Path) -> None:
    async def _run() -> None:
        triplet = "352:WA:SNTL"
        db_path = tmp_path / "qc_filter.sqlite"
        store = SnotelSQLiteStore(db_path)
        await store.initialize()

        obs = [
            _obs(triplet, "SNWD", "2026-02-20", 30.0, qc_flag="V"),
            _obs(triplet, "SNWD", "2026-02-21", 95.0, qc_flag="S"),  # suspect -> ignored
            _obs(triplet, "WTEQ", "2026-02-20", 10.0, qc_flag="E"),  # edited -> kept
            _obs(triplet, "WTEQ", "2026-02-21", 40.0, qc_flag="R"),  # rejected -> ignored
        ]
        # Stateless summary filters S/R
        stateless = summarize_observations(triplet, obs, duration=Duration.DAILY)
        assert stateless.snwd is not None and stateless.snwd.in_ == pytest.approx(30.0)
        assert stateless.wteq is not None and stateless.wteq.in_ == pytest.approx(10.0)

        # SQLite summary filters S/R before outlier cleanup
        await store.upsert_observations(obs)
        db_summary = await store.get_summary(triplet, duration=Duration.DAILY)
        assert db_summary.snwd is not None and db_summary.snwd.in_ == pytest.approx(30.0)
        assert db_summary.wteq is not None and db_summary.wteq.in_ == pytest.approx(10.0)

        # null_outliers nulls S/R rows in SQLite
        nulled = await store.null_outliers(station_triplet=triplet, duration="DAILY", columns=["snwd", "wteq"])
        assert nulled == {"snwd": 1, "wteq": 1}

    asyncio.run(_run())


def test_clean_hourly_series_rejects_ultrasonic_spikes_and_smooths() -> None:
    from datetime import timedelta
    from weatherstation.sources.snotel.summary import clean_hourly_series

    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    # Normal snowpack ~20 in with a mid-series +15 in spike, small jitter, and a latest-point +10 in spike
    raw = [
        (t0, 20.0),
        (t0 + timedelta(hours=1), 20.0),
        (t0 + timedelta(hours=2), 35.0),  # mid-series ultrasonic spike -> rejected
        (t0 + timedelta(hours=3), 21.0),
        (t0 + timedelta(hours=4), 20.0),
        (t0 + timedelta(hours=5), 21.0),
        (t0 + timedelta(hours=6), 31.0),  # latest-point unconfirmed spike -> rejected
    ]
    cleaned = clean_hourly_series(raw, max_step_diff=4.0, smooth_window=3)
    assert [dt for dt, _ in cleaned] == [
        t0,
        t0 + timedelta(hours=1),
        t0 + timedelta(hours=3),
        t0 + timedelta(hours=4),
        t0 + timedelta(hours=5),
    ]
    # Latest cleaned & 3-hour-median-smoothed reading should be median(21.0, 20.0, 21.0) == 21.0
    assert cleaned[-1][1] == pytest.approx(21.0)


def test_poison_element_bisect_and_zdum_filtering(tmp_path: Path) -> None:
    """An unsupported NRCS element (e.g. ZDUM) must not poison TMIN/WTEQ in the same chunk."""
    from weatherstation.sources.snotel.sync import get_elements_for_duration

    async def _run() -> None:
        triplet = "352:WA:SNTL"
        db_path = tmp_path / "poison_chunk.sqlite"
        station_payload = [
            {
                "stationTriplet": triplet,
                "stationElements": [
                    {"elementCode": "TMAX", "durationName": "DAILY", "beginDate": "2026-02-20 00:00"},
                    {"elementCode": "TMIN", "durationName": "DAILY", "beginDate": "2026-02-20 00:00"},
                    {"elementCode": "WTEQ", "durationName": "DAILY", "beginDate": "2026-02-20 00:00"},
                    {"elementCode": "ZDUM", "durationName": "DAILY", "beginDate": "2026-02-20 00:00"},
                ],
            }
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            path = str(request.url)
            if "/services/v1/stations" in path:
                return httpx.Response(200, json=station_payload)
            if "/reportGenerator/view_csv/" in path:
                # Simulate NRCS returning an empty CSV whenever BADX is in the batch
                if "BADX::" in path:
                    return httpx.Response(200, text="# empty due to unsupported element\n")
                if "TMIN::" in path and "WTEQ::" in path:
                    csv_text = (
                        "Date,Air Temperature Minimum (degF),Air Temperature Minimum QC Flag,"
                        "Air Temperature Minimum QA Flag,Snow Water Equivalent (in) Start of Day Values,"
                        "Snow Water Equivalent QC Flag Start of Day Values,"
                        "Snow Water Equivalent QA Flag Start of Day Values\n"
                        "2026-02-20,22.5,V,U,4.5,V,U\n"
                    )
                    return httpx.Response(200, text=csv_text)
                if "TMIN::" in path:
                    return httpx.Response(
                        200,
                        text="Date,Air Temperature Minimum (degF),Air Temperature Minimum QC Flag,Air Temperature Minimum QA Flag\n2026-02-20,22.5,V,U\n",
                    )
                if "WTEQ::" in path:
                    return httpx.Response(
                        200,
                        text="Date,Snow Water Equivalent (in) Start of Day Values,Snow Water Equivalent QC Flag Start of Day Values,Snow Water Equivalent QA Flag Start of Day Values\n2026-02-20,4.5,V,U\n",
                    )
                return httpx.Response(200, text="# no data\n")
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as async_client:
            awdb = AWDBClient("(test, test@example.com)", client=async_client, base_url="https://example.test")

            # 1. get_elements_for_duration filters out ZDUM automatically
            els = await get_elements_for_duration(station_triplet=triplet, duration=Duration.DAILY, awdb_client=awdb)
            assert "ZDUM" not in els
            assert set(els) == {"TMAX", "TMIN", "WTEQ"}

            # 2. Even if an unknown bad element ("BADX") is passed in a batch alongside TMIN & WTEQ,
            # _sync_windows bisects the empty batch so TMIN & WTEQ still populate cleanly.
            changed = await replace_history(
                db_path=db_path,
                station_triplet=triplet,
                user_agent="(test, test@example.com)",
                elements=["TMIN", "WTEQ", "BADX"],
                chunk_size=10,
                progress=False,
                awdb_client=awdb,
            )
            assert changed >= 1

        store = SnotelSQLiteStore(db_path)
        summary = await store.get_summary(triplet, duration=Duration.DAILY)
        assert summary.tmin is not None and summary.tmin.f == pytest.approx(22.5)
        assert summary.wteq is not None and summary.wteq.in_ == pytest.approx(4.5)
        # BADX returned 0 observations so its watermark must NOT be stamped
        assert await store.get_latest_timestamp(triplet, "BADX", duration=Duration.DAILY) is None
        assert await store.get_latest_timestamp(triplet, "TMIN", duration=Duration.DAILY) is not None

    asyncio.run(_run())

