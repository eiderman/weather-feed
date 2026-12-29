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
from pathlib import Path
from typing import Any

from .aggregator import build_weather_snapshot
from .config import WeatherStationConfig
from .formatting import atomic_write_text, parse_utc, to_deterministic_json
from .git_publish import GitPublishError, publish_to_git
from .schema import SCHEMA_VERSION, WeatherSnapshot
from .sources import SourceClients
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
        result = _process_site_snapshot(config, output_path, snapshot, dry_run=dry_run)

        if result.wrote_file and pub.git.repo_dir is not None:
            commit_msg = _format_commit_message(result.generated_at_utc, result.degraded_sources)
            committed, commit_sha, pushed, rebased = publish_to_git(
                repo_dir=pub.git.repo_dir,
                output_path=output_path,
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
    sites_payload = [
        {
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
        for cfg, snap, filename, degraded in sorted(entries, key=lambda item: item[0].site.slug)
    ]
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
            res = _process_site_snapshot(cfg, site_out, snapshot, dry_run=dry_run)
            site_results.append(res)
            manifest_entries.append((cfg, snapshot, site_out.name, res.degraded_sources))
            if res.degraded_sources:
                all_degraded.append(f"{cfg.site.slug}:{'+'.join(res.degraded_sources)}")
            if res.wrote_file:
                written_paths.append(site_out)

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
    "degraded_sources",
    "load_previous_snapshot",
    "publish_to_git",
    "run_publish",
    "run_publish_many",
    "snapshots_substantively_equal",
]
