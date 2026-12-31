"""Unit tests for Phase 7 overlap-safe runner, atomic writer, and diff-friendly Git publisher."""

from __future__ import annotations

import asyncio
import json
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from weatherstation.cli import main as cli_main
from weatherstation.config import (
    GitPublishConfig,
    PublishConfig,
    SiteConfig,
    SnotelSourceConfig,
    SourcesConfig,
    WeatherStationConfig,
)
from weatherstation.formatting import SourceStatus, atomic_write_text, to_compact_json
from weatherstation.publish import (
    LOCK_EXIT_CODE,
    GitPublishError,
    PublishLockError,
    acquire_process_lock,
    companion_snowpack_path,
    run_publish,
    run_publish_many,
    snapshots_substantively_equal,
    snowpack_history_needs_update,
)
from weatherstation.schema import (
    CurrentConditions,
    LocationInfo,
    MeltoutDateForecast,
    ResolvedMetric,
    SnapshotMeta,
    SnowpackHistorySnapshot,
    SnowpackOutlook,
    SnowpackSection,
    WeatherSnapshot,
)


def _make_config(
    output_path: Path,
    *,
    git_repo_dir: Path | None = None,
    git_push: bool = False,
    skip_if_unchanged: bool = False,
    heartbeat_minutes: int = 60,
    lock_file: Path | None = None,
) -> WeatherStationConfig:
    return WeatherStationConfig(
        site=SiteConfig(
            name="Old Blewett Pass",
            latitude=47.3482,
            longitude=-120.6734,
            elevation_m=1308,
            timezone="America/Los_Angeles",
        ),
        publish=PublishConfig(
            output_path=output_path,
            lock_file=lock_file,
            skip_if_unchanged=skip_if_unchanged,
            heartbeat_minutes=heartbeat_minutes,
            git=GitPublishConfig(repo_dir=git_repo_dir, push=git_push),
        ),
    )


def _make_snapshot(
    *,
    generated_at_utc: str = "2026-12-27T18:00:00Z",
    temperature_c: float = -2.0,
    cwop_status: str = "ok",
    cwop_error: str | None = None,
) -> WeatherSnapshot:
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
        source_status={
            "open_meteo": SourceStatus(
                status="ok",
                fetched_at_utc=generated_at_utc,
                data_timestamp_utc="2026-12-27T18:00:00Z",
            ),
            "cwop": SourceStatus(
                status=cwop_status,  # type: ignore[arg-type]
                fetched_at_utc=generated_at_utc,
                error=cwop_error,
            ),
        },
        current=CurrentConditions(
            temperature=ResolvedMetric(
                value=temperature_c,
                source="snotel",
                is_fallback=False,
                observed_at_utc="2026-12-27T18:00:00Z",
            )
        ),
    )


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repos(tmp_path: Path) -> tuple[Path, Path]:
    """Create a bare remote and a local working clone on `main`."""
    remote_dir = tmp_path / "remote.git"
    work_dir = tmp_path / "pages-repo"

    subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main", str(remote_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    subprocess.run(
        ["git", "clone", str(remote_dir), str(work_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    _git(work_dir, "checkout", "-B", "main")
    _git(work_dir, "config", "user.name", "WeatherStation Test")
    _git(work_dir, "config", "user.email", "test@example.com")

    (work_dir / "index.html").write_text("<h1>Old Blewett Pass</h1>\n", encoding="utf-8")
    _git(work_dir, "add", "index.html")
    _git(work_dir, "commit", "-m", "Initial web client")
    _git(work_dir, "push", "-u", "origin", "main")
    return remote_dir, work_dir


def test_atomic_write_text_replaces_cleanly_and_sets_mode(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "weather.json"
    atomic_write_text(target, '{"v": 1}\n')
    assert target.read_text(encoding="utf-8") == '{"v": 1}\n'
    assert stat.S_IMODE(target.stat().st_mode) == 0o644

    atomic_write_text(target, '{"v": 2}\n')
    assert target.read_text(encoding="utf-8") == '{"v": 2}\n'
    leftovers = list(target.parent.glob("*.tmp"))
    assert leftovers == []


def test_publish_commits_only_target_file_and_pushes_minimal_diff(tmp_path: Path) -> None:
    remote_dir, work_dir = _init_git_repos(tmp_path)
    out_path = work_dir / "weather.json"

    # Unrelated staged & untracked files must NOT be committed by publish_to_git
    (work_dir / "unrelated_staged.txt").write_text("keep staged\n", encoding="utf-8")
    _git(work_dir, "add", "unrelated_staged.txt")
    (work_dir / "untracked.txt").write_text("ignore me\n", encoding="utf-8")

    snap1 = _make_snapshot(generated_at_utc="2026-12-27T18:00:00Z", temperature_c=-2.0)

    async def _builder1(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return snap1

    res1 = asyncio.run(
        run_publish(
            _make_config(out_path, git_repo_dir=work_dir, git_push=True),
            snapshot_builder=_builder1,
        )
    )
    assert res1.wrote_file is True
    assert res1.committed is True
    assert res1.pushed is True
    assert res1.rebased_on_push is False
    assert res1.commit_sha is not None

    # Verify only weather.json was in the commit
    committed_files = _git(work_dir, "show", "--pretty=", "--name-only", res1.commit_sha)
    assert committed_files.splitlines() == ["weather.json"]
    # Verify remote HEAD matches
    assert _git(remote_dir, "rev-parse", "refs/heads/main") == res1.commit_sha

    # Second run changes only timestamp and temperature -> minimal multi-line diff
    snap2 = _make_snapshot(generated_at_utc="2026-12-27T19:00:00Z", temperature_c=-1.5)

    async def _builder2(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return snap2

    res2 = asyncio.run(
        run_publish(
            _make_config(out_path, git_repo_dir=work_dir, git_push=True),
            snapshot_builder=_builder2,
        )
    )
    assert res2.committed is True
    assert res2.pushed is True
    assert res2.commit_sha != res1.commit_sha

    diff_text = _git(work_dir, "diff", f"{res1.commit_sha}..{res2.commit_sha}", "--", "weather.json")
    added_lines = [line for line in diff_text.splitlines() if line.startswith("+") and not line.startswith("+++")]
    # Only temperature value + generated_at_utc + 2 fetched_at_utc lines changed (4 lines total)
    assert len(added_lines) == 4
    assert any("-1.5" in line for line in added_lines)


def test_publish_non_fast_forward_rebases_cleanly_and_pushes(tmp_path: Path) -> None:
    remote_dir, work_dir = _init_git_repos(tmp_path)
    out_path = work_dir / "weather.json"

    # Simulate another contributor updating index.html on the remote Pages repo
    other_clone = tmp_path / "other-clone"
    subprocess.run(
        ["git", "clone", str(remote_dir), str(other_clone)],
        capture_output=True,
        text=True,
        check=True,
    )
    _git(other_clone, "config", "user.name", "Web Dev")
    _git(other_clone, "config", "user.email", "web@example.com")
    (other_clone / "index.html").write_text("<h1>Updated Dashboard</h1>\n", encoding="utf-8")
    _git(other_clone, "add", "index.html")
    _git(other_clone, "commit", "-m", "Update dashboard HTML")
    _git(other_clone, "push", "origin", "main")
    remote_web_sha = _git(remote_dir, "rev-parse", "refs/heads/main")

    # Pi's local clone is behind remote; publish should pull --rebase and push cleanly
    async def _builder(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return _make_snapshot(generated_at_utc="2026-12-27T20:00:00Z", temperature_c=-3.0)

    res = asyncio.run(
        run_publish(
            _make_config(out_path, git_repo_dir=work_dir, git_push=True),
            snapshot_builder=_builder,
        )
    )
    assert res.committed is True
    assert res.pushed is True
    assert res.rebased_on_push is True
    assert _git(remote_dir, "rev-parse", "refs/heads/main") == res.commit_sha
    # Verify our commit sits cleanly on top of the web commit
    assert _git(work_dir, "rev-parse", "HEAD~1") == remote_web_sha


def test_publish_rebase_conflict_aborts_cleanly_and_raises(tmp_path: Path) -> None:
    remote_dir, work_dir = _init_git_repos(tmp_path)
    out_path = work_dir / "weather.json"

    # Push a conflicting weather.json from another clone
    other_clone = tmp_path / "other-clone-conflict"
    subprocess.run(
        ["git", "clone", str(remote_dir), str(other_clone)],
        capture_output=True,
        text=True,
        check=True,
    )
    _git(other_clone, "config", "user.name", "Other")
    _git(other_clone, "config", "user.email", "other@example.com")
    (other_clone / "weather.json").write_text('{"conflict": true}\n', encoding="utf-8")
    _git(other_clone, "add", "weather.json")
    _git(other_clone, "commit", "-m", "Conflicting weather.json")
    _git(other_clone, "push", "origin", "main")

    async def _builder(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return _make_snapshot(generated_at_utc="2026-12-27T20:00:00Z")

    with pytest.raises(GitPublishError, match="rebase"):
        asyncio.run(
            run_publish(
                _make_config(out_path, git_repo_dir=work_dir, git_push=True),
                snapshot_builder=_builder,
            )
        )
    # Rebase must have been aborted cleanly (no leftover rebase-merge dir)
    assert not (work_dir / ".git" / "rebase-merge").exists()


def test_partial_upstream_failure_still_publishes_with_degraded_status(tmp_path: Path) -> None:
    _, work_dir = _init_git_repos(tmp_path)
    out_path = work_dir / "weather.json"

    async def _builder(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return _make_snapshot(
            generated_at_utc="2026-12-27T21:00:00Z",
            cwop_status="offline",
            cwop_error="No observations for G3895",
        )

    res = asyncio.run(
        run_publish(
            _make_config(out_path, git_repo_dir=work_dir, git_push=True),
            snapshot_builder=_builder,
        )
    )
    assert res.wrote_file is True
    assert res.committed is True
    assert res.pushed is True
    assert res.degraded_sources == ("cwop",)

    commit_msg = _git(work_dir, "log", "-1", "--pretty=%s")
    assert "degraded: cwop" in commit_msg
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["source_status"]["cwop"]["status"] == "offline"


def test_skip_if_unchanged_and_hourly_heartbeat(tmp_path: Path) -> None:
    _, work_dir = _init_git_repos(tmp_path)
    out_path = work_dir / "weather.json"

    async def _b1(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return _make_snapshot(generated_at_utc="2026-12-27T18:00:00Z", temperature_c=-2.0)

    r1 = asyncio.run(
        run_publish(
            _make_config(out_path, git_repo_dir=work_dir, skip_if_unchanged=True, heartbeat_minutes=60),
            snapshot_builder=_b1,
        )
    )
    assert r1.wrote_file is True
    assert r1.committed is True

    # 15 minutes later, identical weather data (only generated_at/fetched_at changed) -> skipped
    async def _b2(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return _make_snapshot(generated_at_utc="2026-12-27T18:15:00Z", temperature_c=-2.0)

    r2 = asyncio.run(
        run_publish(
            _make_config(out_path, git_repo_dir=work_dir, skip_if_unchanged=True, heartbeat_minutes=60),
            snapshot_builder=_b2,
        )
    )
    assert r2.wrote_file is False
    assert r2.skipped_unchanged is True
    assert r2.committed is False

    # 60 minutes later, still identical weather data -> heartbeat triggers write & commit
    async def _b3(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return _make_snapshot(generated_at_utc="2026-12-27T19:00:00Z", temperature_c=-2.0)

    r3 = asyncio.run(
        run_publish(
            _make_config(out_path, git_repo_dir=work_dir, skip_if_unchanged=True, heartbeat_minutes=60),
            snapshot_builder=_b3,
        )
    )
    assert r3.wrote_file is True
    assert r3.skipped_unchanged is False
    assert r3.committed is True

    # 15 minutes later with actual temperature change -> writes immediately
    async def _b4(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return _make_snapshot(generated_at_utc="2026-12-27T19:15:00Z", temperature_c=-1.0)

    r4 = asyncio.run(
        run_publish(
            _make_config(out_path, git_repo_dir=work_dir, skip_if_unchanged=True, heartbeat_minutes=60),
            snapshot_builder=_b4,
        )
    )
    assert r4.wrote_file is True
    assert r4.committed is True


def test_lockfile_contention_blocks_overlapping_run(tmp_path: Path) -> None:
    out_path = tmp_path / "weather.json"
    lock_path = tmp_path / ".weather.json.lock"

    async def _builder(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return _make_snapshot()

    cfg_path = tmp_path / "site.json"
    cfg_path.write_text(
        json.dumps(_make_config(out_path, lock_file=lock_path).model_dump(mode="json")),
        encoding="utf-8",
    )

    with acquire_process_lock(lock_path):
        with pytest.raises(PublishLockError):
            asyncio.run(
                run_publish(
                    _make_config(out_path, lock_file=lock_path),
                    snapshot_builder=_builder,
                )
            )
        # CLI returns LOCK_EXIT_CODE (75) cleanly without writing
        exit_code = cli_main(["publish", "--config", str(cfg_path)])
        assert exit_code == LOCK_EXIT_CODE

    assert not out_path.exists()


def test_dry_run_makes_no_filesystem_or_git_changes(tmp_path: Path) -> None:
    _, work_dir = _init_git_repos(tmp_path)
    out_path = work_dir / "weather.json"
    head_before = _git(work_dir, "rev-parse", "HEAD")

    async def _builder(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return _make_snapshot()

    res = asyncio.run(
        run_publish(
            _make_config(out_path, git_repo_dir=work_dir, git_push=True),
            dry_run=True,
            snapshot_builder=_builder,
        )
    )
    assert res.dry_run is True
    assert res.wrote_file is False
    assert res.committed is False
    assert res.pushed is False
    assert not out_path.exists()
    assert _git(work_dir, "rev-parse", "HEAD") == head_before


def test_output_outside_git_repo_raises_git_publish_error(tmp_path: Path) -> None:
    _, work_dir = _init_git_repos(tmp_path)
    outside_path = tmp_path / "outside" / "weather.json"

    async def _builder(*args: Any, **kwargs: Any) -> WeatherSnapshot:
        return _make_snapshot()

    with pytest.raises(GitPublishError, match="not inside git repo"):
        asyncio.run(
            run_publish(
                _make_config(outside_path, git_repo_dir=work_dir),
                snapshot_builder=_builder,
            )
        )


def test_snapshots_substantively_equal_ignores_only_fetch_timestamps() -> None:
    a = json.dumps(
        {
            "meta": {"generated_at_utc": "2026-12-27T18:00:00Z"},
            "source_status": {"open_meteo": {"status": "ok", "fetched_at_utc": "2026-12-27T18:00:00Z"}},
            "current": {"temperature": {"value": -2.0}},
        }
    )
    b = json.dumps(
        {
            "meta": {"generated_at_utc": "2026-12-27T18:15:00Z"},
            "source_status": {"open_meteo": {"status": "ok", "fetched_at_utc": "2026-12-27T18:15:00Z"}},
            "current": {"temperature": {"value": -2.0}},
        }
    )
    c = json.dumps(
        {
            "meta": {"generated_at_utc": "2026-12-27T18:15:00Z"},
            "source_status": {"open_meteo": {"status": "ok", "fetched_at_utc": "2026-12-27T18:15:00Z"}},
            "current": {"temperature": {"value": -1.5}},
        }
    )
    assert snapshots_substantively_equal(a, b) is True
    assert snapshots_substantively_equal(a, c) is False


def test_run_publish_many_local_only_and_git_manifest(tmp_path: Path) -> None:
    # 1. Local-only mode (Inky Pi): no Git repo, writes <slug>.json + index.json
    local_dir = tmp_path / "local_weather"
    cfg_a = WeatherStationConfig(
        site=SiteConfig(id="old_blewett_pass", name="Old Blewett Pass", latitude=47.35, longitude=-120.68, timezone="America/Los_Angeles"),
        publish=PublishConfig(output_dir=local_dir),
    )
    cfg_b = WeatherStationConfig(
        site=SiteConfig(id="seattle", name="Downtown Seattle", latitude=47.6062, longitude=-122.3321, timezone="America/Los_Angeles"),
        publish=PublishConfig(output_dir=local_dir),
    )

    async def _builder(cfg: WeatherStationConfig, **kwargs: Any) -> WeatherSnapshot:
        snap = _make_snapshot(generated_at_utc="2026-12-28T18:00:00Z")
        return snap.model_copy(
            update={
                "location": snap.location.model_copy(
                    update={
                        "name": cfg.site.name,
                        "latitude": cfg.site.latitude,
                        "longitude": cfg.site.longitude,
                    }
                )
            }
        )

    local_res = asyncio.run(run_publish_many([cfg_a, cfg_b], snapshot_builder=_builder))
    assert local_res.committed is False
    assert local_res.pushed is False
    assert local_res.wrote_manifest is True
    assert (local_dir / "old_blewett_pass.json").exists()
    assert (local_dir / "seattle.json").exists()
    manifest = json.loads((local_dir / "index.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "1.0"
    assert [s["id"] for s in manifest["sites"]] == ["old_blewett_pass", "seattle"]
    assert [s["file"] for s in manifest["sites"]] == ["old_blewett_pass.json", "seattle.json"]

    # 2. Git mode: stages all updated site files + index.json in one commit & pushes
    remote_dir, work_dir = _init_git_repos(tmp_path)
    git_out_dir = work_dir / "weather"
    git_cfg_a = cfg_a.model_copy(
        update={"publish": PublishConfig(output_dir=git_out_dir, git=GitPublishConfig(repo_dir=work_dir, push=True))}
    )
    git_cfg_b = cfg_b.model_copy(
        update={"publish": PublishConfig(output_dir=git_out_dir, git=GitPublishConfig(repo_dir=work_dir, push=True))}
    )

    git_res = asyncio.run(run_publish_many([git_cfg_a, git_cfg_b], snapshot_builder=_builder))
    assert git_res.committed is True
    assert git_res.pushed is True
    assert git_res.commit_sha is not None
    committed_files = sorted(_git(work_dir, "show", "--pretty=", "--name-only", git_res.commit_sha).splitlines())
    assert committed_files == [
        "weather/index.json",
        "weather/old_blewett_pass.json",
        "weather/seattle.json",
    ]
    assert _git(remote_dir, "rev-parse", "refs/heads/main") == git_res.commit_sha
    assert all("snowpack_history_file" not in s for s in manifest["sites"])


def test_snowpack_history_needs_update_rules(tmp_path: Path) -> None:
    from weatherstation.schema import (
        DateQuantiles,
        SnowpackHistoryMeta,
        SnowpackSeasonStats,
        SnowpackTrajectory,
        SweChartSeries,
        ValueQuantiles,
    )

    companion = tmp_path / "old_blewett_pass.snowpack.json"
    base_outlook = SnowpackOutlook(
        mode="spring_meltout",
        as_of_date="2026-03-15",
        current_swe_mm=300.0,
        predicted_meltout_date=MeltoutDateForecast(
            p10="2026-04-10", p25="2026-04-15", median="2026-04-20", p75="2026-04-25", p90="2026-05-01"
        ),
    )
    assert snowpack_history_needs_update(companion, base_outlook) is True

    zeros: list[float | None] = [0.0] * 366
    history = SnowpackHistorySnapshot(
        meta=SnowpackHistoryMeta(
            generated_at_utc="2026-03-15T12:00:00Z",
            as_of_date="2026-03-15",
            station_triplet="352:WA:SNTL",
            water_year=2026,
            por_start_year=2010,
            por_end_year=2025,
            por_year_count=16,
            baseline_start_year=2010,
            baseline_end_year=2025,
            baseline_year_count=16,
        ),
        water_year_days=["10-01"] * 366,
        swe_mm=SweChartSeries(
            por_min=zeros,
            por_max=zeros,
            p10=zeros,
            p30=zeros,
            median=zeros,
            mean=zeros,
            p70=zeros,
            p90=zeros,
            current_wy=zeros,
            previous_wy=zeros,
        ),
        season_stats=SnowpackSeasonStats(
            baseline_window_years=[2010, 2025],
            sustained_onset=DateQuantiles(),
            peak_swe_date=DateQuantiles(),
            peak_swe_mm=ValueQuantiles(),
            melt_out=DateQuantiles(),
        ),
        trajectory=SnowpackTrajectory(outlook=base_outlook),
    )
    atomic_write_text(companion, to_compact_json(history))

    assert snowpack_history_needs_update(companion, base_outlook) is False
    assert (
        snowpack_history_needs_update(
            companion, base_outlook.model_copy(update={"as_of_date": "2026-03-16"})
        )
        is True
    )
    shifted = base_outlook.model_copy(
        update={
            "predicted_meltout_date": MeltoutDateForecast(
                p10="2026-04-11", p25="2026-04-16", median="2026-04-21", p75="2026-04-26", p90="2026-05-02"
            )
        }
    )
    assert snowpack_history_needs_update(companion, shifted) is True

    fall_outlook = SnowpackOutlook(
        mode="fall_persistence",
        as_of_date="2026-12-01",
        current_swe_mm=30.0,
        melt_off_probability=0.25,
    )
    fall_history = history.model_copy(
        update={
            "meta": history.meta.model_copy(update={"as_of_date": "2026-12-01"}),
            "trajectory": SnowpackTrajectory(outlook=fall_outlook),
        }
    )
    atomic_write_text(companion, to_compact_json(fall_history))
    assert (
        snowpack_history_needs_update(
            companion, fall_outlook.model_copy(update={"melt_off_probability": 0.30})
        )
        is False
    )
    assert (
        snowpack_history_needs_update(
            companion, fall_outlook.model_copy(update={"melt_off_probability": 0.40})
        )
        is True
    )


def test_run_publish_writes_companion_history_and_commits_both(tmp_path: Path) -> None:
    from datetime import date

    from test_snotel_history import _populate_db

    db_path = tmp_path / "snotel.sqlite"
    asyncio.run(_populate_db(db_path, list(range(2014, 2026)), current_wy_end=date(2026, 3, 20)))

    _remote_dir, work_dir = _init_git_repos(tmp_path)
    out_path = work_dir / "old_blewett_pass.json"
    cfg = WeatherStationConfig(
        site=SiteConfig(
            name="Old Blewett Pass",
            latitude=47.3482,
            longitude=-120.6734,
            elevation_m=1308,
            timezone="America/Los_Angeles",
        ),
        sources=SourcesConfig(
            snotel=SnotelSourceConfig(triplet="352:WA:SNTL", db_path=db_path, publish_history=True)
        ),
        publish=PublishConfig(
            output_path=out_path,
            git=GitPublishConfig(repo_dir=work_dir, push=False),
        ),
    )

    outlook = SnowpackOutlook(
        mode="spring_meltout",
        as_of_date="2026-03-20",
        current_swe_mm=300.0,
        predicted_meltout_date=MeltoutDateForecast(
            p10="2026-04-10", p25="2026-04-15", median="2026-04-20", p75="2026-04-25", p90="2026-05-01"
        ),
    )

    async def _builder(_cfg: WeatherStationConfig, **_kw: Any) -> WeatherSnapshot:
        return _make_snapshot().model_copy(
            update={"snowpack": SnowpackSection(outlook=outlook)}
        )

    res1 = asyncio.run(run_publish(cfg, snapshot_builder=_builder))
    companion = companion_snowpack_path(out_path)
    assert res1.wrote_file is True
    assert res1.wrote_snowpack_history is True
    assert res1.snowpack_history_path == companion
    assert companion.exists()
    assert res1.committed is True

    published_snap = json.loads(out_path.read_text(encoding="utf-8"))
    assert published_snap["snowpack"]["history_file"] == companion.name

    changed_files = sorted(
        _git(work_dir, "show", "--pretty=", "--name-only", res1.commit_sha or "HEAD").splitlines()
    )
    assert changed_files == [
        "old_blewett_pass.json",
        "old_blewett_pass.snowpack.json",
    ]

    # Second run with identical as_of_date and outlook (matching what was written) skips rewriting companion file.
    written_history = SnowpackHistorySnapshot.model_validate(
        json.loads(companion.read_text(encoding="utf-8"))
    )
    assert written_history.trajectory is not None
    actual_outlook = written_history.trajectory.outlook

    async def _builder_same(_cfg: WeatherStationConfig, **_kw: Any) -> WeatherSnapshot:
        return _make_snapshot().model_copy(
            update={"snowpack": SnowpackSection(outlook=actual_outlook)}
        )

    res2 = asyncio.run(run_publish(cfg, snapshot_builder=_builder_same))
    assert res2.wrote_snowpack_history is False
    assert res2.snowpack_history_path == companion
