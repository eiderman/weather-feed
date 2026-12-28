"""Unit tests for Phase 8 Pi-local forecast & observation verification logging."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from weatherstation.cli import main as cli_main
from weatherstation.config import PublishConfig, SiteConfig, WeatherStationConfig
from weatherstation.publish import run_publish
from weatherstation.schema import (
    CurrentConditions,
    DailyForecastItem,
    ForecastSection,
    HourlyForecastItem,
    LocationInfo,
    NWSZoneForecast,
    NWSZonePeriod,
    ResolvedMetric,
    ResolvedTempRange,
    ResolvedWind,
    SnapshotMeta,
    SnotelCurrentMetrics,
    SnowpackSection,
    WeatherSnapshot,
)
from weatherstation.verification import (
    ForecastRecord,
    ObservationRecord,
    VerificationLogStore,
    extract_forecast_records,
    extract_observation_records,
    format_score_report,
    lead_bucket_for_hours,
)


def _verification_cli(argv: list[str]) -> int:
    return cli_main(["verify", *argv])


def _make_ver_config(out_path: Path, ver_db: Path) -> WeatherStationConfig:
    return WeatherStationConfig(
        site=SiteConfig(
            name="Old Blewett Pass",
            latitude=47.3482,
            longitude=-120.6734,
            elevation_m=1308,
            timezone="America/Los_Angeles",
        ),
        publish=PublishConfig(output_path=out_path, verification_db_path=ver_db),
    )


def _make_full_snapshot(
    *,
    generated_at_utc: str = "2026-12-27T18:00:00Z",
    cwop_active: bool = True,
    open_meteo_fallback_only: bool = False,
) -> WeatherSnapshot:
    if open_meteo_fallback_only:
        current = CurrentConditions(
            temperature=ResolvedMetric(
                value=-1.5,
                source="open_meteo",
                is_fallback=True,
                observed_at_utc="2026-12-27T18:00:00Z",
            ),
            snow_depth=ResolvedMetric(
                value=0.45,
                source="open_meteo",
                is_fallback=True,
                observed_at_utc="2026-12-27T18:00:00Z",
            ),
            rain=ResolvedMetric(
                value=0.5,
                source="open_meteo",
                is_fallback=True,
                observed_at_utc="2026-12-27T18:00:00Z",
            ),
            wind=ResolvedWind(
                speed=4.2,
                gusts=7.5,
                direction=270.0,
                direction_cardinal="W",
                source="open_meteo",
                is_fallback=True,
                observed_at_utc="2026-12-27T18:00:00Z",
            ),
        )
        snowpack = None
    else:
        current = CurrentConditions(
            temperature=ResolvedMetric(
                value=-2.4 if cwop_active else -2.0,
                source="cwop" if cwop_active else "snotel",
                is_fallback=False,
                observed_at_utc="2026-12-27T18:00:00Z",
            ),
            snow_depth=ResolvedMetric(
                value=0.508,
                source="snotel",
                is_fallback=False,
                observed_at_utc="2026-12-27T18:00:00Z",
            ),
            rain=ResolvedMetric(
                value=1.2,
                source="cwop" if cwop_active else "snotel",
                is_fallback=False,
                observed_at_utc="2026-12-27T18:00:00Z",
            ),
            wind=ResolvedWind(
                speed=5.1 if cwop_active else 4.0,
                gusts=9.2 if cwop_active else 7.0,
                direction=260.0,
                direction_cardinal="W",
                source="cwop" if cwop_active else "open_meteo",
                is_fallback=not cwop_active,
                observed_at_utc="2026-12-27T18:00:00Z",
            ),
            yesterday_temperature=ResolvedTempRange(
                min=-6.0,
                max=0.5,
                source="snotel",
                is_fallback=False,
                observed_at_utc="2026-12-27T08:00:00Z",
            ),
            precip_yesterday=ResolvedMetric(
                value=8.4,
                source="snotel",
                is_fallback=False,
                observed_at_utc="2026-12-27T08:00:00Z",
            ),
        )
        snowpack = SnowpackSection(
            snotel_current=SnotelCurrentMetrics(
                station_triplet="352:WA:SNTL",
                duration="hourly",
                observed_at_utc="2026-12-27T18:00:00Z",
                snow_depth=0.508,
                swe=142.0,
                temperature_obs=-2.0,
                temperature_max=0.5,
                temperature_min=-6.0,
                precip_accum=285.0,
                water_year_precip=285.0,
                precip_today=2.5,
                precip_yesterday=8.4,
            )
        )

    return WeatherSnapshot(
        meta=SnapshotMeta(generated_at_utc=generated_at_utc, cadence_minutes=60),
        location=LocationInfo(
            name="Old Blewett Pass",
            latitude=47.3482,
            longitude=-120.6734,
            elevation=1308,
            timezone="America/Los_Angeles",
            nws_alert_zones=["WAZ523", "WAZ048"],
            nws_snow_zones=["WAZ523", "WAZ048"],
            snotel_triplet="352:WA:SNTL",
            cwop_station_id="GW3895",
            madis_station_id="G3895",
        ),
        current=current,
        snowpack=snowpack,
        forecast=ForecastSection(
            open_meteo_hourly=[
                HourlyForecastItem(
                    time_utc="2026-12-27T17:00:00Z",  # Past hour -> skipped
                    temperature=-3.0,
                ),
                HourlyForecastItem(
                    time_utc="2026-12-27T18:00:00Z",  # 0h lead
                    temperature=-1.8,
                    precipitation=0.4,
                    snowfall=3.0,
                    snow_depth=0.50,
                    freezing_level_height=1350.0,
                    wind_speed=4.5,
                    wind_gusts=8.0,
                ),
                HourlyForecastItem(
                    time_utc="2026-12-28T18:00:00Z",  # 24h lead
                    temperature=-2.5,
                    precipitation=1.0,
                    snowfall=8.0,
                    snow_depth=0.55,
                    freezing_level_height=1200.0,
                    wind_speed=6.0,
                    wind_gusts=10.5,
                ),
            ],
            open_meteo_daily=[
                DailyForecastItem(
                    date="2026-12-27",  # 0h lead (today local)
                    temperature_max=1.0,
                    temperature_min=-5.5,
                    precipitation_sum=6.0,
                    snowfall_sum=40.0,
                    wind_speed_max=7.2,
                ),
                DailyForecastItem(
                    date="2026-12-28",  # 24h lead (tomorrow local)
                    temperature_max=-0.5,
                    temperature_min=-7.0,
                    precipitation_sum=12.0,
                    snowfall_sum=90.0,
                    wind_speed_max=8.5,
                ),
            ],
            nws_zones={
                "WAZ523": NWSZoneForecast(
                    zone_id="WAZ523",
                    updated_at_utc="2026-12-27T16:00:00Z",
                    periods=[
                        NWSZonePeriod(
                            number=1,
                            name="Today",
                            detailed_forecast=(
                                "Snow likely. Highs 30 to 34. West wind 10 to 15 mph. "
                                "Snow level around 4500 feet. Snow accumulation of 2 to 4 inches."
                            ),
                            snow_mentioned=True,
                            snow_level_mentions_m=[1371.6],
                            snow_level_min_m=1371.6,
                            snow_level_in_focus=True,
                            snow_accumulation_mentions=["Snow accumulation of 2 to 4 inches"],
                        ),
                        NWSZonePeriod(
                            number=2,
                            name="Tonight",
                            detailed_forecast="Snow showers. Lows in the lower 20s. Snow level 4000 feet.",
                            snow_mentioned=True,
                            snow_level_mentions_m=[1219.2],
                            snow_level_min_m=1219.2,
                            snow_level_in_focus=True,
                            snow_accumulation_mentions=[],
                        ),
                    ],
                ),
                "WAZ048": NWSZoneForecast(
                    zone_id="WAZ048",
                    updated_at_utc="2026-12-27T16:30:00Z",
                    periods=[
                        NWSZonePeriod(
                            number=1,
                            name="Rest Of Today",
                            detailed_forecast="Cloudy with snow. Highs around 32. Snow level 4800 feet.",
                            snow_mentioned=True,
                            snow_level_mentions_m=[1463.0],
                            snow_level_min_m=1463.0,
                            snow_level_in_focus=True,
                            snow_accumulation_mentions=["Little or no snow accumulation"],
                        ),
                    ],
                ),
            },
        ),
    )


def test_extract_and_log_snapshot_records_all_sources_append_only_without_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "forecast_verification.sqlite"
    store = VerificationLogStore(db_path)
    snapshot = _make_full_snapshot(cwop_active=True)

    counts1 = store.log_snapshot(snapshot)
    assert counts1.forecasts_inserted > 0
    assert counts1.observations_inserted > 0

    # Verify WAL mode is active and there are zero indexes on the Pi DB (pure append-only)
    with sqlite3.connect(str(db_path)) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert journal_mode.lower() == "wal"

        indexes = conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        assert indexes == []

        forecast_sources = {
            row[0] for row in conn.execute("SELECT DISTINCT source FROM forecast_records").fetchall()
        }
        assert forecast_sources == {"open_meteo", "nws:WAZ523", "nws:WAZ048"}

        obs_sources = {
            row[0] for row in conn.execute("SELECT DISTINCT source FROM observation_records").fetchall()
        }
        assert obs_sources == {"cwop", "snotel"}

        # Check NWS WAZ523 Today extracted values (30-34°F avg 32°F = 0.0°C, 2-4 in avg 3 in = 76.2 mm)
        waz523_tmax = conn.execute(
            """
            SELECT value, unit FROM forecast_records
            WHERE source = 'nws:WAZ523' AND metric = 'temperature_max' AND valid_time_utc = '2026-12-27T00:00:00Z'
            """
        ).fetchone()
        assert waz523_tmax == (0.0, "°C")

        waz523_snow = conn.execute(
            """
            SELECT value, unit FROM forecast_records
            WHERE source = 'nws:WAZ523' AND metric = 'snowfall' AND valid_time_utc = '2026-12-27T00:00:00Z'
            """
        ).fetchone()
        assert waz523_snow == (76.2, "mm")

        waz523_snow_level = conn.execute(
            """
            SELECT value, unit FROM forecast_records
            WHERE source = 'nws:WAZ523' AND metric = 'snow_level_min' AND valid_time_utc = '2026-12-27T00:00:00Z'
            """
        ).fetchone()
        assert waz523_snow_level == (1371.6, "m")

        # Past Open-Meteo hour (17:00Z < 18:00Z) must not be logged as a forecast
        past_rows = conn.execute(
            "SELECT COUNT(*) FROM forecast_records WHERE valid_time_utc = '2026-12-27T17:00:00Z'"
        ).fetchone()[0]
        assert past_rows == 0

        # Yesterday SNOTEL daily observations anchored to 2026-12-26T00:00:00Z
        yest_tmax = conn.execute(
            """
            SELECT value FROM observation_records
            WHERE source = 'snotel' AND metric = 'temperature_max' AND observed_at_utc = '2026-12-26T00:00:00Z'
            """
        ).fetchone()
        assert yest_tmax == (0.5,)

    # Re-logging appends rows (append-only on Pi), while scoring deduplicates identically
    scores_before = store.compute_scores(days=None)
    counts2 = store.log_snapshot(snapshot)
    assert counts2.forecasts_inserted == counts1.forecasts_inserted
    assert counts2.observations_inserted == counts1.observations_inserted
    scores_after = store.compute_scores(days=None)
    assert scores_after == scores_before


def test_modeled_open_meteo_fallbacks_are_never_logged_as_observations() -> None:
    snapshot = _make_full_snapshot(open_meteo_fallback_only=True)
    observations = extract_observation_records(snapshot)
    assert observations == []

    forecasts = extract_forecast_records(snapshot)
    assert len(forecasts) > 0


@pytest.mark.parametrize(
    ("lead_hours", "expected_bucket"),
    [
        (0.0, "0-24h"),
        (12.5, "0-24h"),
        (24.0, "0-24h"),
        (24.01, "24-48h"),
        (48.0, "24-48h"),
        (48.5, "48-72h"),
        (72.0, "48-72h"),
        (72.1, "72h+"),
        (120.0, "72h+"),
    ],
)
def test_lead_bucket_boundaries(lead_hours: float, expected_bucket: str) -> None:
    assert lead_bucket_for_hours(lead_hours) == expected_bucket


def test_scoring_bias_mae_lead_buckets_and_sensor_priority(tmp_path: Path) -> None:
    db_path = tmp_path / "scores.sqlite"
    store = VerificationLogStore(db_path)

    # Seed forecasts across sources and lead buckets
    store.record_forecasts(
        [
            # Open-Meteo hourly temperature (0-24h): errors +2.0 and -1.0 -> bias +0.5, MAE 1.5
            ForecastRecord("2026-12-25T18:00:00Z", "2026-12-26T18:00:00Z", 24.0, "open_meteo", "temperature", 1.0, "°C"),
            ForecastRecord("2026-12-26T12:00:00Z", "2026-12-27T00:00:00Z", 12.0, "open_meteo", "temperature", -3.0, "°C"),
            # Open-Meteo hourly temperature (24-48h): error +3.0 -> bias +3.0, MAE 3.0
            ForecastRecord("2026-12-25T00:00:00Z", "2026-12-26T18:00:00Z", 42.0, "open_meteo", "temperature", 2.0, "°C"),
            # Daily temperature_max: Open-Meteo vs NWS WAZ523 vs NWS WAZ048 (48-72h)
            ForecastRecord("2026-12-24T18:00:00Z", "2026-12-27T00:00:00Z", 72.0, "open_meteo", "temperature_max", 2.0, "°C"),
            ForecastRecord("2026-12-24T18:00:00Z", "2026-12-27T00:00:00Z", 72.0, "nws:WAZ523", "temperature_max", 0.5, "°C"),
            ForecastRecord("2026-12-24T18:00:00Z", "2026-12-27T00:00:00Z", 72.0, "nws:WAZ048", "temperature_max", -0.5, "°C"),
            # Old record > 90 days ago (excluded when days=90)
            ForecastRecord("2026-08-01T00:00:00Z", "2026-08-02T00:00:00Z", 24.0, "open_meteo", "temperature", 25.0, "°C"),
        ]
    )

    store.record_observations(
        [
            # Both CWOP (-1.0) and SNOTEL (-4.0) at 2026-12-26T18:00:00Z -> CWOP preferred!
            ObservationRecord("2026-12-26T18:00:00Z", "cwop", "temperature", -1.0, "°C"),
            ObservationRecord("2026-12-26T18:00:00Z", "snotel", "temperature", -4.0, "°C"),
            # Tolerance match: observation at 00:05Z matches 00:00Z hourly forecast (-2.0°C)
            ObservationRecord("2026-12-27T00:05:00Z", "cwop", "temperature", -2.0, "°C"),
            # Daily SNOTEL temperature_max on 2026-12-27 = 1.0°C
            ObservationRecord("2026-12-27T00:00:00Z", "snotel", "temperature_max", 1.0, "°C"),
            # Old observation > 90 days ago
            ObservationRecord("2026-08-02T00:00:00Z", "snotel", "temperature", 10.0, "°C"),
        ]
    )

    now = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    scores = store.compute_scores(days=90, now=now)
    by_key = {(s.metric, s.source, s.lead_bucket): s for s in scores}

    assert by_key[("temperature", "open_meteo", "0-24h")].sample_count == 2
    assert by_key[("temperature", "open_meteo", "0-24h")].bias == 0.5
    assert by_key[("temperature", "open_meteo", "0-24h")].mae == 1.5

    assert by_key[("temperature", "open_meteo", "24-48h")].sample_count == 1
    assert by_key[("temperature", "open_meteo", "24-48h")].bias == 3.0
    assert by_key[("temperature", "open_meteo", "24-48h")].mae == 3.0

    # Daily temperature_max comparisons across all 3 forecast sources
    assert by_key[("temperature_max", "open_meteo", "48-72h")].bias == 1.0
    assert by_key[("temperature_max", "open_meteo", "48-72h")].mae == 1.0
    assert by_key[("temperature_max", "nws:WAZ523", "48-72h")].bias == -0.5
    assert by_key[("temperature_max", "nws:WAZ523", "48-72h")].mae == 0.5
    assert by_key[("temperature_max", "nws:WAZ048", "48-72h")].bias == -1.5
    assert by_key[("temperature_max", "nws:WAZ048", "48-72h")].mae == 1.5

    # Filtering to snotel observations only uses -4.0 at 2026-12-26T18:00:00Z (error +5.0)
    snotel_only = store.compute_scores(days=90, now=now, metric="temperature", obs_source="snotel")
    assert len(snotel_only) == 2
    snotel_by_bucket = {s.lead_bucket: s for s in snotel_only}
    assert snotel_by_bucket["0-24h"].bias == 5.0
    assert snotel_by_bucket["0-24h"].sample_count == 1

    # All-time includes the August observation (3 samples in 0-24h)
    all_time = store.compute_scores(days=None, now=now, metric="temperature")
    all_by_bucket = {s.lead_bucket: s for s in all_time}
    assert all_by_bucket["0-24h"].sample_count == 3


def test_cli_report_table_and_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = tmp_path / "cli_scores.sqlite"
    store = VerificationLogStore(db_path)
    store.record_forecasts(
        [
            ForecastRecord("2026-12-26T00:00:00Z", "2026-12-27T00:00:00Z", 24.0, "open_meteo", "temperature_max", 2.0, "°C"),
        ]
    )
    store.record_observations(
        [
            ObservationRecord("2026-12-27T00:00:00Z", "snotel", "temperature_max", 0.5, "°C"),
        ]
    )

    exit_code = _verification_cli(["--db", str(db_path), "--days", "0"])
    assert exit_code == 0
    table_out = capsys.readouterr().out
    assert "Forecast Verification Report (all time)" in table_out
    assert "temperature_max" in table_out
    assert "open_meteo" in table_out
    assert "+1.500" in table_out

    exit_code_json = _verification_cli(["--db", str(db_path), "--days", "0", "--json"])
    assert exit_code_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert len(parsed) == 1
    assert parsed[0]["bias"] == 1.5
    assert parsed[0]["mae"] == 1.5
    assert parsed[0]["sample_count"] == 1

    # Empty/missing DB prints a clean message and exits 0
    empty_msg = format_score_report([], days=90)
    assert "No paired forecast/observation records found" in empty_msg
    assert _verification_cli(["--db", str(tmp_path / "missing.sqlite")]) == 0


def test_publish_logs_verification_and_survives_logging_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    out_path = tmp_path / "weather.json"
    ver_db = tmp_path / "forecast_verification.sqlite"
    snapshot = _make_full_snapshot()

    async def _builder(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return snapshot

    # Dry run must NOT create or touch the verification DB
    dry_res = asyncio.run(
        run_publish(
            _make_ver_config(out_path, ver_db),
            dry_run=True,
            snapshot_builder=_builder,
        )
    )
    assert dry_res.dry_run is True
    assert dry_res.verification_logged is False
    assert not ver_db.exists()

    # Normal run writes both weather.json and the verification DB
    ok_res = asyncio.run(
        run_publish(
            _make_ver_config(out_path, ver_db),
            snapshot_builder=_builder,
        )
    )
    assert ok_res.wrote_file is True
    assert ok_res.verification_logged is True
    assert out_path.exists()
    assert ver_db.exists()

    # Simulate verification logging failure -> must log error and STILL publish weather.json
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("simulated disk full")

    monkeypatch.setattr("weatherstation.publish.log_snapshot_to_db", _boom)

    out_path_2 = tmp_path / "weather_resilient.json"
    with caplog.at_level(logging.ERROR):
        fail_res = asyncio.run(
            run_publish(
                _make_ver_config(out_path_2, ver_db),
                snapshot_builder=_builder,
            )
        )

    assert fail_res.wrote_file is True
    assert fail_res.verification_logged is False
    assert out_path_2.exists()
    assert any("Verification logging" in rec.message for rec in caplog.records)
