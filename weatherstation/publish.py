"""Overlap-safe snapshot collection runner, atomic writer, and publish coordinator."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import logging
import os
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any

from .aggregator import build_weather_snapshot
from .config import WeatherStationConfig
from .formatting import atomic_write_text, parse_utc, to_compact_json, to_deterministic_json
from .git_publish import GitPublishError, publish_to_git
from .schema import SCHEMA_VERSION, SnowpackHistorySnapshot, SnowpackOutlook, WeatherSnapshot
from .sources import SourceClients
from .sources.snotel import Duration, build_snowpack_history
from .verification import log_snapshot_to_db

logger = logging.getLogger(__name__)

LOCK_EXIT_CODE = 75  # EX_TEMPFAIL


class PublishLockError(RuntimeError):
    """Raised when another publish run already holds the exclusive lock."""


@dataclass(frozen=True)
class PublishResult:
    """Outcome of a single-site publish run."""

    output_path: Path
    generated_at_utc: str
    wrote_file: bool
    skipped_unchanged: bool
    committed: bool
    commit_sha: str | None
    pushed: bool
    rebased_on_push: bool
    dry_run: bool
    degraded_sources: tuple[str, ...]
    verification_logged: bool = False
    site_id: str | None = None
    snowpack_history_path: Path | None = None
    wrote_snowpack_history: bool = False


@dataclass(frozen=True)
class MultiPublishResult:
    """Outcome of a multi-site directory publish run (including `index.json` manifest)."""

    output_dir: Path
    manifest_path: Path
    generated_at_utc: str
    site_results: tuple[PublishResult, ...]
    wrote_manifest: bool
    committed: bool
    commit_sha: str | None
    pushed: bool
    rebased_on_push: bool
    dry_run: bool


def load_previous_snapshot(path: str | Path | None) -> WeatherSnapshot | None:
    """Load a prior WeatherSnapshot JSON file for stale carryover; return None on missing/invalid."""
    if path is None:
        return None
    target = Path(path)
    if not target.exists():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return WeatherSnapshot.model_validate(raw)
    except Exception as exc:
        logger.warning("Could not load previous snapshot from %s: %s", target, exc)
        return None


@contextmanager
def acquire_process_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive, non-blocking flock lockfile for the duration of a run."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise PublishLockError(
                    f"Another weatherstation publish process holds lock {lock_path}"
                ) from exc
            raise

        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass

        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _strip_volatile_timestamps(obj: Any) -> Any:
    """Return a copy of a parsed snapshot dict with per-run fetch timestamps removed."""
    if isinstance(obj, dict):
        return {
            key: _strip_volatile_timestamps(value)
            for key, value in obj.items()
            if key not in {"generated_at_utc", "fetched_at_utc"}
        }
    if isinstance(obj, list):
        return [_strip_volatile_timestamps(item) for item in obj]
    return obj


def snapshots_substantively_equal(previous_json: str, new_json: str) -> bool:
    """Compare two serialized snapshots ignoring per-run `generated_at_utc`/`fetched_at_utc`."""
    try:
        prev_obj = json.loads(previous_json)
        new_obj = json.loads(new_json)
    except json.JSONDecodeError:
        return False
    return _strip_volatile_timestamps(prev_obj) == _strip_volatile_timestamps(new_obj)


def _heartbeat_elapsed(
    previous_json: str,
    new_generated_at_utc: str,
    heartbeat_minutes: int,
) -> bool:
    if heartbeat_minutes <= 0:
        return False
    try:
        prev_obj = json.loads(previous_json)
    except json.JSONDecodeError:
        return True
    prev_ts = parse_utc(prev_obj.get("meta", {}).get("generated_at_utc"))
    new_ts = parse_utc(new_generated_at_utc)
    if prev_ts is None or new_ts is None:
        return True
    return (new_ts - prev_ts).total_seconds() >= heartbeat_minutes * 60


def degraded_sources(snapshot: WeatherSnapshot) -> tuple[str, ...]:
    """Return sorted names of sources whose status is neither ok nor disabled."""
    return tuple(
        name
        for name, status in sorted(snapshot.source_status.items())
        if status.status not in {"ok", "disabled"}
    )


def _format_commit_message(generated_at_utc: str, degraded: tuple[str, ...]) -> str:
    if degraded:
        return f"Update weather snapshot ({generated_at_utc}; degraded: {','.join(degraded)})"
    return f"Update weather snapshot ({generated_at_utc})"


async def _collect_snapshot(
    config: WeatherStationConfig,
    *,
    previous_path: Path | None,
    clients: SourceClients | None,
    snapshot_builder: Callable[..., Any] | None,
) -> WeatherSnapshot:
    previous_snapshot = load_previous_snapshot(previous_path)
    builder = snapshot_builder or build_weather_snapshot
    if snapshot_builder is not None:
        return await builder(config, previous_snapshot=previous_snapshot)
    return await builder(config, previous_snapshot=previous_snapshot, clients=clients)


def _process_site_snapshot(
    config: WeatherStationConfig,
    output_path: Path,
    snapshot: WeatherSnapshot,
    *,
    dry_run: bool,
) -> PublishResult:
    """Log degraded sources & verification records, apply unchanged/heartbeat check, and write atomically."""
    pub = config.publish
    serialized = to_deterministic_json(snapshot)
    generated_at_utc = snapshot.meta.generated_at_utc
    degraded = degraded_sources(snapshot)
    if degraded:
        logger.warning(
            "Snapshot %s (%s) has degraded/offline sources (publishing anyway): %s",
            config.site.slug,
            generated_at_utc,
            ", ".join(degraded),
        )

    verification_logged = False
    if not dry_run and pub.verification_db_path is not None:
        try:
            counts = log_snapshot_to_db(pub.verification_db_path, snapshot, site_id=config.site.slug)
            verification_logged = True
            logger.info(
                "Logged verification records for %s to %s (+%d forecasts, +%d observations).",
                config.site.slug,
                pub.verification_db_path,
                counts.forecasts_inserted,
                counts.observations_inserted,
            )
        except Exception:
            logger.exception(
                "Verification logging for %s to %s failed; continuing publish.",
                config.site.slug,
                pub.verification_db_path,
            )

    if pub.skip_if_unchanged and output_path.exists():
        existing_text = output_path.read_text(encoding="utf-8")
        if snapshots_substantively_equal(existing_text, serialized) and not _heartbeat_elapsed(
            existing_text, generated_at_utc, pub.heartbeat_minutes
        ):
            logger.info(
                "Snapshot %s unchanged since last write and heartbeat (%dm) not elapsed; skipping.",
                config.site.slug,
                pub.heartbeat_minutes,
            )
            return PublishResult(
                output_path=output_path,
                generated_at_utc=generated_at_utc,
                wrote_file=False,
                skipped_unchanged=True,
                committed=False,
                commit_sha=None,
                pushed=False,
                rebased_on_push=False,
                dry_run=dry_run,
                degraded_sources=degraded,
                verification_logged=verification_logged,
                site_id=config.site.slug,
            )

    if dry_run:
        logger.info(
            "Dry run: would atomically write %d bytes to %s%s.",
            len(serialized.encode("utf-8")),
            output_path,
            (
                f" and commit to {pub.git.repo_dir} ({pub.git.remote}/{pub.git.branch}, push={pub.git.push})"
                if pub.git.repo_dir is not None
                else ""
            ),
        )
        return PublishResult(
            output_path=output_path,
            generated_at_utc=generated_at_utc,
            wrote_file=False,
            skipped_unchanged=False,
            committed=False,
            commit_sha=None,
            pushed=False,
            rebased_on_push=False,
            dry_run=True,
            degraded_sources=degraded,
            site_id=config.site.slug,
        )

    atomic_write_text(output_path, serialized)
    return PublishResult(
        output_path=output_path,
        generated_at_utc=generated_at_utc,
        wrote_file=True,
        skipped_unchanged=False,
        committed=False,
        commit_sha=None,
        pushed=False,
        rebased_on_push=False,
        dry_run=False,
        degraded_sources=degraded,
        verification_logged=verification_logged,
        site_id=config.site.slug,
    )


def companion_snowpack_path(output_path: Path) -> Path:
    """Return the companion `<stem>.snowpack.json` path next to a site snapshot JSON."""
    return output_path.with_name(f"{output_path.stem}.snowpack.json")


def _load_existing_snowpack_history(path: Path) -> SnowpackHistorySnapshot | None:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return SnowpackHistorySnapshot.model_validate(raw)
    except Exception as exc:
        logger.warning("Could not load existing snowpack history from %s: %s", path, exc)
        return None


def _parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def snowpack_history_needs_update(
    existing_path: Path,
    outlook: SnowpackOutlook | None,
    latest_snotel_date: str | None = None,
) -> bool:
    """Return True when companion file is missing, `as_of_date` advanced, or outlook shifted materially."""
    existing = _load_existing_snowpack_history(existing_path)
    if existing is None:
        return True

    target_date = outlook.as_of_date if outlook is not None else latest_snotel_date
    if target_date and existing.meta.as_of_date != target_date:
        return True

    prev_outlook = existing.trajectory.outlook if existing.trajectory is not None else None
    if outlook is None:
        return False
    if prev_outlook is None:
        return True

    if prev_outlook.mode != outlook.mode:
        return True

    if outlook.mode == "spring_meltout":
        prev_med = _parse_iso_date(
            prev_outlook.predicted_meltout_date.median if prev_outlook.predicted_meltout_date else None
        )
        new_med = _parse_iso_date(
            outlook.predicted_meltout_date.median if outlook.predicted_meltout_date else None
        )
        if prev_med != new_med:
            if prev_med is None or new_med is None or abs((new_med - prev_med).days) >= 1:
                return True

    if outlook.mode == "fall_persistence":
        prev_prob = prev_outlook.melt_off_probability
        new_prob = outlook.melt_off_probability
        if prev_prob is None or new_prob is None:
            if prev_prob != new_prob:
                return True
        elif abs(new_prob - prev_prob) >= 0.10:
            return True

    return False


async def _maybe_write_snowpack_history(
    config: WeatherStationConfig,
    output_path: Path,
    snapshot: WeatherSnapshot,
    *,
    dry_run: bool,
) -> tuple[WeatherSnapshot, Path | None, bool]:
    """Ensure `<stem>.snowpack.json` is up to date and attach `history_file` to `snapshot`."""
    snotel_cfg = config.sources.snotel
    if (
        not snotel_cfg.enabled
        or not snotel_cfg.publish_history
        or snotel_cfg.triplet is None
        or snapshot.snowpack is None
    ):
        return snapshot, None, False
    if snotel_cfg.db_path is None:
        logger.info(
            "Skipping companion snowpack history for %s: no SNOTEL db_path configured.",
            config.site.slug,
        )
        return snapshot, None, False
    if not snotel_cfg.db_path.exists():
        logger.info(
            "Skipping companion snowpack history for %s: SNOTEL DB not found at %s.",
            config.site.slug,
            snotel_cfg.db_path,
        )
        return snapshot, None, False

    companion_path = companion_snowpack_path(output_path)
    outlook = snapshot.snowpack.outlook
    latest_date: str | None = None
    if snapshot.snowpack.snotel_current and snapshot.snowpack.snotel_current.observed_at_utc:
        latest_date = snapshot.snowpack.snotel_current.observed_at_utc[:10]

    needs_update = snowpack_history_needs_update(companion_path, outlook, latest_date)
    wrote_companion = False
    has_companion = companion_path.exists()

    if needs_update:
        try:
            db_duration = Duration.HOURLY if snotel_cfg.duration == "hourly" else Duration.DAILY
            history = await build_snowpack_history(
                snotel_cfg.db_path,
                snotel_cfg.triplet,
                duration=db_duration,
                baseline_years=snotel_cfg.history_baseline_years,
                daily_forecast=snapshot.forecast.open_meteo_daily,
                generated_at_utc=snapshot.meta.generated_at_utc,
            )
            if history is None:
                logger.info(
                    "Skipping companion snowpack history for %s: insufficient complete WTEQ water years in %s.",
                    config.site.slug,
                    snotel_cfg.db_path,
                )
            else:
                if outlook is None and history.trajectory is not None:
                    snapshot = snapshot.model_copy(
                        update={
                            "snowpack": snapshot.snowpack.model_copy(
                                update={"outlook": history.trajectory.outlook}
                            )
                        }
                    )
                if not dry_run:
                    atomic_write_text(companion_path, to_compact_json(history))
                    wrote_companion = True
                    has_companion = True
                else:
                    logger.info(
                        "Dry run: would write companion snowpack history to %s.",
                        companion_path,
                    )
        except Exception:
            logger.exception(
                "Could not build companion snowpack history for %s from %s; continuing publish.",
                config.site.slug,
                snotel_cfg.db_path,
            )

    if has_companion and snapshot.snowpack is not None:
        snapshot = snapshot.model_copy(
            update={"snowpack": snapshot.snowpack.model_copy(update={"history_file": companion_path.name})}
        )
        return snapshot, companion_path, wrote_companion

    return snapshot, None, False


async def run_publish(
    config: WeatherStationConfig,
    *,
    dry_run: bool = False,
    previous_path: Path | None = None,
    clients: SourceClients | None = None,
    snapshot_builder: Callable[..., Any] | None = None,
) -> PublishResult:
    """Run an overlap-safe collection, atomic write, and optional Git commit/push."""
    pub = config.publish
    output_path = pub.output_path
    resolved_lock = pub.lock_file or output_path.parent / f".{output_path.name}.lock"

    with acquire_process_lock(resolved_lock):
        effective_previous = previous_path
        if effective_previous is None and pub.use_existing_as_previous and output_path.exists():
            effective_previous = output_path

        snapshot = await _collect_snapshot(
            config,
            previous_path=effective_previous,
            clients=clients,
            snapshot_builder=snapshot_builder,
        )
        snapshot, companion_path, wrote_companion = await _maybe_write_snowpack_history(
            config, output_path, snapshot, dry_run=dry_run
        )
        result = _process_site_snapshot(config, output_path, snapshot, dry_run=dry_run)
        result = replace(
            result,
            snowpack_history_path=companion_path,
            wrote_snowpack_history=wrote_companion,
        )

        git_paths: list[Path] = []
        if result.wrote_file:
            git_paths.append(output_path)
        if wrote_companion and companion_path is not None:
            git_paths.append(companion_path)

        if not dry_run and git_paths and pub.git.repo_dir is not None:
            commit_msg = _format_commit_message(result.generated_at_utc, result.degraded_sources)
            committed, commit_sha, pushed, rebased = publish_to_git(
                repo_dir=pub.git.repo_dir,
                output_paths=git_paths,
                commit_message=commit_msg,
                remote=pub.git.remote,
                branch=pub.git.branch,
                push=pub.git.push,
            )
            result = replace(
                result,
                committed=committed,
                commit_sha=commit_sha,
                pushed=pushed,
                rebased_on_push=rebased,
            )

        return result


def build_directory_manifest(
    entries: Sequence[tuple[WeatherStationConfig, WeatherSnapshot, str, tuple[str, ...]]],
    *,
    generated_at_utc: str,
) -> dict[str, Any]:
    """Build deterministic `index.json` manifest listing all site snapshots in an output directory."""
    sites_payload: list[dict[str, Any]] = []
    for cfg, snap, filename, degraded in sorted(entries, key=lambda item: item[0].site.slug):
        entry: dict[str, Any] = {
            "id": cfg.site.slug,
            "name": snap.location.name,
            "file": filename,
            "latitude": snap.location.latitude,
            "longitude": snap.location.longitude,
            "elevation": snap.location.elevation,
            "timezone": snap.location.timezone,
            "generated_at_utc": snap.meta.generated_at_utc,
            "degraded_sources": list(degraded),
        }
        if snap.snowpack is not None and snap.snowpack.history_file is not None:
            entry["snowpack_history_file"] = snap.snowpack.history_file
        sites_payload.append(entry)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": generated_at_utc,
        "sites": sites_payload,
    }


async def run_publish_many(
    configs: Sequence[WeatherStationConfig],
    *,
    output_dir: Path | None = None,
    dry_run: bool = False,
    clients: SourceClients | None = None,
    snapshot_builder: Callable[..., Any] | None = None,
) -> MultiPublishResult:
    """Collect and publish multiple sites into `<output_dir>/<slug>.json` + `<output_dir>/index.json`."""
    if not configs:
        raise ValueError("run_publish_many requires at least one WeatherStationConfig")

    primary_pub = configs[0].publish
    target_dir = output_dir or primary_pub.output_dir or Path("data/weather")
    manifest_path = target_dir / "index.json"
    resolved_lock = primary_pub.lock_file or target_dir / ".weatherstation.lock"

    async def _collect_one(cfg: WeatherStationConfig) -> tuple[WeatherStationConfig, Path, WeatherSnapshot]:
        site_out = target_dir / f"{cfg.site.slug}.json"
        prev_path = site_out if cfg.publish.use_existing_as_previous and site_out.exists() else None
        snap = await _collect_snapshot(
            cfg,
            previous_path=prev_path,
            clients=clients,
            snapshot_builder=snapshot_builder,
        )
        return cfg, site_out, snap

    with acquire_process_lock(resolved_lock):
        collected = await asyncio.gather(*(_collect_one(cfg) for cfg in configs))

        site_results: list[PublishResult] = []
        manifest_entries: list[tuple[WeatherStationConfig, WeatherSnapshot, str, tuple[str, ...]]] = []
        written_paths: list[Path] = []
        all_degraded: list[str] = []

        for cfg, site_out, snapshot in collected:
            snapshot, companion_path, wrote_companion = await _maybe_write_snowpack_history(
                cfg, site_out, snapshot, dry_run=dry_run
            )
            res = _process_site_snapshot(cfg, site_out, snapshot, dry_run=dry_run)
            res = replace(
                res,
                snowpack_history_path=companion_path,
                wrote_snowpack_history=wrote_companion,
            )
            site_results.append(res)
            manifest_entries.append((cfg, snapshot, site_out.name, res.degraded_sources))
            if res.degraded_sources:
                all_degraded.append(f"{cfg.site.slug}:{'+'.join(res.degraded_sources)}")
            if res.wrote_file:
                written_paths.append(site_out)
            if wrote_companion and companion_path is not None:
                written_paths.append(companion_path)

        run_generated_at = max(r.generated_at_utc for r in site_results)
        wrote_manifest = False
        if not dry_run and (written_paths or not manifest_path.exists()):
            manifest = build_directory_manifest(manifest_entries, generated_at_utc=run_generated_at)
            atomic_write_text(manifest_path, to_deterministic_json(manifest))
            written_paths.append(manifest_path)
            wrote_manifest = True

        committed = False
        commit_sha: str | None = None
        pushed = False
        rebased = False
        if not dry_run and written_paths and primary_pub.git.repo_dir is not None:
            suffix = f"; degraded: {','.join(all_degraded)}" if all_degraded else ""
            commit_msg = f"Update weather snapshots ({len(configs)} sites, {run_generated_at}{suffix})"
            committed, commit_sha, pushed, rebased = publish_to_git(
                repo_dir=primary_pub.git.repo_dir,
                output_paths=written_paths,
                commit_message=commit_msg,
                remote=primary_pub.git.remote,
                branch=primary_pub.git.branch,
                push=primary_pub.git.push,
            )

        return MultiPublishResult(
            output_dir=target_dir,
            manifest_path=manifest_path,
            generated_at_utc=run_generated_at,
            site_results=tuple(site_results),
            wrote_manifest=wrote_manifest,
            committed=committed,
            commit_sha=commit_sha,
            pushed=pushed,
            rebased_on_push=rebased,
            dry_run=dry_run,
        )


__all__ = [
    "LOCK_EXIT_CODE",
    "GitPublishError",
    "MultiPublishResult",
    "PublishLockError",
    "PublishResult",
    "acquire_process_lock",
    "build_directory_manifest",
    "companion_snowpack_path",
    "degraded_sources",
    "load_previous_snapshot",
    "publish_to_git",
    "run_publish",
    "run_publish_many",
    "snapshots_substantively_equal",
    "snowpack_history_needs_update",
]
