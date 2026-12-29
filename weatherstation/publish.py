"""Overlap-safe snapshot collection runner, atomic writer, and diff-friendly Git publisher."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import logging
import os
import subprocess
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .aggregator import build_weather_snapshot
from .config import WeatherStationConfig
from .formatting import atomic_write_text, parse_utc, to_deterministic_json
from .schema import SCHEMA_VERSION, WeatherSnapshot
from .sources import SourceClients
from .verification import log_snapshot_to_db

logger = logging.getLogger(__name__)

LOCK_EXIT_CODE = 75  # EX_TEMPFAIL


class PublishLockError(RuntimeError):
    """Raised when another publish run already holds the exclusive lock."""


class GitPublishError(RuntimeError):
    """Raised when staging, committing, rebasing, or pushing to Git fails."""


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


def _degraded_sources(snapshot: WeatherSnapshot) -> tuple[str, ...]:
    return tuple(
        name
        for name, status in sorted(snapshot.source_status.items())
        if status.status not in {"ok", "disabled"}
    )


def _format_commit_message(generated_at_utc: str, degraded_sources: tuple[str, ...]) -> str:
    if degraded_sources:
        return f"Update weather snapshot ({generated_at_utc}; degraded: {','.join(degraded_sources)})"
    return f"Update weather snapshot ({generated_at_utc})"


def _run_git(
    repo_dir: Path,
    args: list[str],
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-C", str(repo_dir), *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise GitPublishError(f"git {' '.join(args)} failed (exit {proc.returncode}): {detail}")
    return proc


def _is_non_fast_forward(stderr: str) -> bool:
    lowered = stderr.lower()
    markers = (
        "non-fast-forward",
        "fetch first",
        "updates were rejected",
        "failed to push some refs",
    )
    return any(marker in lowered for marker in markers)


def publish_to_git(
    *,
    repo_dir: Path,
    output_path: Path | None = None,
    output_paths: Sequence[Path] | None = None,
    commit_message: str,
    remote: str = "origin",
    branch: str = "main",
    push: bool = False,
) -> tuple[bool, str | None, bool, bool]:
    """Stage and commit only the specified output path(s) in `repo_dir`, optionally pushing with rebase retry."""
    resolved_repo = repo_dir.resolve()
    targets: list[Path] = []
    if output_path is not None:
        targets.append(output_path)
    if output_paths is not None:
        targets.extend(output_paths)
    if not targets:
        raise ValueError("publish_to_git requires output_path or output_paths")

    rel_paths: list[str] = []
    for target in targets:
        resolved_target = target.resolve()
        try:
            rel_paths.append(resolved_target.relative_to(resolved_repo).as_posix())
        except ValueError as exc:
            raise GitPublishError(
                f"Output path {resolved_target} is not inside git repo {resolved_repo}"
            ) from exc

    rel_paths = sorted(set(rel_paths))
    _run_git(resolved_repo, ["add", "--", *rel_paths])

    diff_check = _run_git(resolved_repo, ["diff", "--cached", "--quiet", "--", *rel_paths], check=False)
    if diff_check.returncode == 0:
        logger.info("No git diff for %s; skipping commit.", ", ".join(rel_paths))
        return False, None, False, False
    if diff_check.returncode not in (0, 1):
        detail = (diff_check.stderr or diff_check.stdout).strip()
        raise GitPublishError(f"git diff --cached failed: {detail}")

    _run_git(resolved_repo, ["commit", "--only", "-m", commit_message, "--", *rel_paths])
    commit_sha = _run_git(resolved_repo, ["rev-parse", "HEAD"]).stdout.strip()

    if not push:
        return True, commit_sha, False, False

    rebased = False
    push_proc = _run_git(resolved_repo, ["push", remote, branch], check=False)
    if push_proc.returncode != 0:
        if not _is_non_fast_forward(push_proc.stderr):
            detail = (push_proc.stderr or push_proc.stdout).strip()
            raise GitPublishError(
                f"git push {remote} {branch} failed (exit {push_proc.returncode}): {detail}"
            )
        logger.warning(
            "Non-fast-forward push to %s/%s; attempting git pull --rebase and retry.",
            remote,
            branch,
        )
        rebase_proc = _run_git(
            resolved_repo,
            ["pull", "--rebase", "--autostash", remote, branch],
            check=False,
        )
        if rebase_proc.returncode != 0:
            _run_git(resolved_repo, ["rebase", "--abort"], check=False)
            detail = (rebase_proc.stderr or rebase_proc.stdout).strip()
            raise GitPublishError(f"git pull --rebase {remote} {branch} failed (aborted): {detail}")
        rebased = True
        commit_sha = _run_git(resolved_repo, ["rev-parse", "HEAD"]).stdout.strip()
        _run_git(resolved_repo, ["push", remote, branch])

    return True, commit_sha, True, rebased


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
        previous_snapshot = load_previous_snapshot(effective_previous)

        builder = snapshot_builder or build_weather_snapshot
        if snapshot_builder is not None:
            snapshot: WeatherSnapshot = await builder(
                config,
                previous_snapshot=previous_snapshot,
            )
        else:
            snapshot = await builder(
                config,
                previous_snapshot=previous_snapshot,
                clients=clients,
            )

        serialized = to_deterministic_json(snapshot)
        generated_at_utc = snapshot.meta.generated_at_utc
        degraded = _degraded_sources(snapshot)
        if degraded:
            logger.warning(
                "Snapshot %s has degraded/offline sources (publishing anyway): %s",
                generated_at_utc,
                ", ".join(degraded),
            )

        verification_logged = False
        if not dry_run and pub.verification_db_path is not None:
            try:
                counts = log_snapshot_to_db(pub.verification_db_path, snapshot, site_id=config.site.slug)
                verification_logged = True
                logger.info(
                    "Logged verification records to %s (+%d forecasts, +%d observations).",
                    pub.verification_db_path,
                    counts.forecasts_inserted,
                    counts.observations_inserted,
                )
            except Exception:
                logger.exception(
                    "Verification logging to %s failed; continuing snapshot publish.",
                    pub.verification_db_path,
                )

        if pub.skip_if_unchanged and output_path.exists():
            existing_text = output_path.read_text(encoding="utf-8")
            if snapshots_substantively_equal(existing_text, serialized) and not _heartbeat_elapsed(
                existing_text, generated_at_utc, pub.heartbeat_minutes
            ):
                logger.info(
                    "Snapshot unchanged since last write and heartbeat (%dm) not elapsed; skipping.",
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
            )

        atomic_write_text(output_path, serialized)

        committed = False
        commit_sha: str | None = None
        pushed = False
        rebased = False
        if pub.git.repo_dir is not None:
            commit_msg = _format_commit_message(generated_at_utc, degraded)
            committed, commit_sha, pushed, rebased = publish_to_git(
                repo_dir=pub.git.repo_dir,
                output_path=output_path,
                commit_message=commit_msg,
                remote=pub.git.remote,
                branch=pub.git.branch,
                push=pub.git.push,
            )

        return PublishResult(
            output_path=output_path,
            generated_at_utc=generated_at_utc,
            wrote_file=True,
            skipped_unchanged=False,
            committed=committed,
            commit_sha=commit_sha,
            pushed=pushed,
            rebased_on_push=rebased,
            dry_run=False,
            degraded_sources=degraded,
            verification_logged=verification_logged,
            site_id=config.site.slug,
        )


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
        previous_snapshot = (
            load_previous_snapshot(site_out)
            if cfg.publish.use_existing_as_previous and site_out.exists()
            else None
        )
        builder = snapshot_builder or build_weather_snapshot
        if snapshot_builder is not None:
            snap: WeatherSnapshot = await builder(cfg, previous_snapshot=previous_snapshot)
        else:
            snap = await builder(cfg, previous_snapshot=previous_snapshot, clients=clients)
        return cfg, site_out, snap

    with acquire_process_lock(resolved_lock):
        collected = await asyncio.gather(*(_collect_one(cfg) for cfg in configs))

        site_results: list[PublishResult] = []
        manifest_entries: list[tuple[WeatherStationConfig, WeatherSnapshot, str, tuple[str, ...]]] = []
        written_paths: list[Path] = []
        all_degraded: list[str] = []

        for cfg, site_out, snapshot in collected:
            serialized = to_deterministic_json(snapshot)
            generated_at = snapshot.meta.generated_at_utc
            degraded = _degraded_sources(snapshot)
            if degraded:
                all_degraded.append(f"{cfg.site.slug}:{'+'.join(degraded)}")
                logger.warning(
                    "Snapshot %s (%s) has degraded/offline sources: %s",
                    cfg.site.slug,
                    generated_at,
                    ", ".join(degraded),
                )

            verification_logged = False
            if not dry_run and cfg.publish.verification_db_path is not None:
                try:
                    counts = log_snapshot_to_db(
                        cfg.publish.verification_db_path, snapshot, site_id=cfg.site.slug
                    )
                    verification_logged = True
                    logger.info(
                        "Logged verification records for %s (+%d forecasts, +%d observations).",
                        cfg.site.slug,
                        counts.forecasts_inserted,
                        counts.observations_inserted,
                    )
                except Exception:
                    logger.exception(
                        "Verification logging for %s failed; continuing publish.", cfg.site.slug
                    )

            manifest_entries.append((cfg, snapshot, site_out.name, degraded))

            if cfg.publish.skip_if_unchanged and site_out.exists():
                existing_text = site_out.read_text(encoding="utf-8")
                if snapshots_substantively_equal(existing_text, serialized) and not _heartbeat_elapsed(
                    existing_text, generated_at, cfg.publish.heartbeat_minutes
                ):
                    site_results.append(
                        PublishResult(
                            output_path=site_out,
                            generated_at_utc=generated_at,
                            wrote_file=False,
                            skipped_unchanged=True,
                            committed=False,
                            commit_sha=None,
                            pushed=False,
                            rebased_on_push=False,
                            dry_run=dry_run,
                            degraded_sources=degraded,
                            verification_logged=verification_logged,
                            site_id=cfg.site.slug,
                        )
                    )
                    continue

            if not dry_run:
                atomic_write_text(site_out, serialized)
                written_paths.append(site_out)

            site_results.append(
                PublishResult(
                    output_path=site_out,
                    generated_at_utc=generated_at,
                    wrote_file=not dry_run,
                    skipped_unchanged=False,
                    committed=False,
                    commit_sha=None,
                    pushed=False,
                    rebased_on_push=False,
                    dry_run=dry_run,
                    degraded_sources=degraded,
                    verification_logged=verification_logged,
                    site_id=cfg.site.slug,
                )
            )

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
