"""Overlap-safe Raspberry Pi collection runner and diff-friendly Git publisher."""

from __future__ import annotations

import argparse
import asyncio
import errno
import fcntl
import json
import logging
import os
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .aggregator import build_weather_snapshot
from .collect import load_previous_snapshot
from .config import SiteConfig, load_site_config
from .formatting import to_deterministic_json
from .schema import SnotelDurationName, WeatherSnapshot
from .verification_log import log_snapshot_to_db

logger = logging.getLogger(__name__)

LOCK_EXIT_CODE = 75  # EX_TEMPFAIL


class PublishLockError(RuntimeError):
    """Raised when another publish run already holds the exclusive lock."""


class GitPublishError(RuntimeError):
    """Raised when staging, committing, rebasing, or pushing to Git fails."""


@dataclass(frozen=True)
class PublishResult:
    """Outcome of a single publish run."""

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


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via a temp file in the target directory + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _strip_volatile_timestamps(obj: Any) -> Any:
    """Return a copy of a parsed snapshot dict with per-run fetch timestamps removed."""
    if isinstance(obj, dict):
        result: dict[str, Any] = {}
        for key, value in obj.items():
            if key in {"generated_at_utc", "fetched_at_utc"}:
                continue
            result[key] = _strip_volatile_timestamps(value)
        return result
    if isinstance(obj, list):
        return [_strip_volatile_timestamps(item) for item in obj]
    return obj


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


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
    prev_ts = _parse_iso_utc(prev_obj.get("meta", {}).get("generated_at_utc"))
    new_ts = _parse_iso_utc(new_generated_at_utc)
    if prev_ts is None or new_ts is None:
        return True
    elapsed_seconds = (new_ts - prev_ts).total_seconds()
    return elapsed_seconds >= heartbeat_minutes * 60


def _degraded_sources(snapshot: WeatherSnapshot) -> tuple[str, ...]:
    degraded: list[str] = []
    for name, status in sorted(snapshot.source_status.items()):
        if status.status not in {"ok", "disabled"}:
            degraded.append(name)
    return tuple(degraded)


def _format_commit_message(generated_at_utc: str, degraded_sources: tuple[str, ...]) -> str:
    if degraded_sources:
        joined = ",".join(degraded_sources)
        return f"Update weather snapshot ({generated_at_utc}; degraded: {joined})"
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
    output_path: Path,
    commit_message: str,
    remote: str = "origin",
    branch: str = "main",
    push: bool = False,
) -> tuple[bool, str | None, bool, bool]:
    """Stage and commit only `output_path` in `repo_dir`, optionally pushing with rebase retry.

    Returns `(committed, commit_sha, pushed, rebased_on_push)`.
    """
    resolved_repo = repo_dir.resolve()
    resolved_output = output_path.resolve()
    try:
        rel_path = resolved_output.relative_to(resolved_repo)
    except ValueError as exc:
        raise GitPublishError(
            f"Output path {resolved_output} is not inside git repo {resolved_repo}"
        ) from exc

    rel_str = rel_path.as_posix()
    _run_git(resolved_repo, ["add", "--", rel_str])

    diff_check = _run_git(
        resolved_repo,
        ["diff", "--cached", "--quiet", "--", rel_str],
        check=False,
    )
    if diff_check.returncode == 0:
        logger.info("No git diff for %s; skipping commit.", rel_str)
        return False, None, False, False
    if diff_check.returncode not in (0, 1):
        detail = (diff_check.stderr or diff_check.stdout).strip()
        raise GitPublishError(f"git diff --cached failed: {detail}")

    _run_git(
        resolved_repo,
        ["commit", "--only", "-m", commit_message, "--", rel_str],
    )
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
            raise GitPublishError(
                f"git pull --rebase {remote} {branch} failed (aborted): {detail}"
            )
        rebased = True
        commit_sha = _run_git(resolved_repo, ["rev-parse", "HEAD"]).stdout.strip()
        _run_git(resolved_repo, ["push", remote, branch])

    return True, commit_sha, True, rebased


async def run_publish(
    *,
    output_path: Path,
    config: SiteConfig | None = None,
    config_path: Path | None = None,
    snotel_db: Path | None = None,
    snotel_duration: SnotelDurationName = "daily",
    snotel_update_db: bool = True,
    previous_path: Path | None = None,
    use_existing_as_previous: bool = True,
    meteor_cache_path: Path | None = None,
    nws_user_agent: str | None = None,
    source_timeout_seconds: float = 45.0,
    lock_path: Path | None = None,
    skip_if_unchanged: bool = False,
    heartbeat_minutes: int = 60,
    git_repo_dir: Path | None = None,
    git_remote: str = "origin",
    git_branch: str = "main",
    git_push: bool = False,
    dry_run: bool = False,
    verification_db: Path | None = None,
    snapshot_builder: Callable[..., Any] | None = None,
) -> PublishResult:
    """Run an overlap-safe collection, atomic write, and optional Git commit/push."""
    resolved_lock = lock_path or output_path.parent / f".{output_path.name}.lock"

    with acquire_process_lock(resolved_lock):
        site_config = config if config is not None else load_site_config(config_path)

        effective_previous = previous_path
        if effective_previous is None and use_existing_as_previous and output_path.exists():
            effective_previous = output_path
        previous_snapshot = load_previous_snapshot(effective_previous)

        builder = snapshot_builder or build_weather_snapshot
        snapshot: WeatherSnapshot = await builder(
            site_config,
            nws_user_agent=nws_user_agent,
            snotel_db=snotel_db,
            snotel_duration=snotel_duration,
            snotel_update_db=snotel_update_db,
            previous_snapshot=previous_snapshot,
            meteor_cache_path=meteor_cache_path,
            source_timeout_seconds=source_timeout_seconds,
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
        if not dry_run and verification_db is not None:
            try:
                counts = log_snapshot_to_db(verification_db, snapshot)
                verification_logged = True
                logger.info(
                    "Logged verification records to %s (+%d forecasts, +%d observations).",
                    verification_db,
                    counts.forecasts_inserted,
                    counts.observations_inserted,
                )
            except Exception:
                logger.exception(
                    "Verification logging to %s failed; continuing snapshot publish.",
                    verification_db,
                )

        if skip_if_unchanged and output_path.exists():
            existing_text = output_path.read_text(encoding="utf-8")
            if snapshots_substantively_equal(existing_text, serialized) and not _heartbeat_elapsed(
                existing_text, generated_at_utc, heartbeat_minutes
            ):
                logger.info(
                    "Snapshot unchanged since last write and heartbeat (%dm) not elapsed; skipping.",
                    heartbeat_minutes,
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
                    f" and commit to {git_repo_dir} ({git_remote}/{git_branch}, push={git_push})"
                    if git_repo_dir is not None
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
        if git_repo_dir is not None:
            commit_msg = _format_commit_message(generated_at_utc, degraded)
            committed, commit_sha, pushed, rebased = publish_to_git(
                repo_dir=git_repo_dir,
                output_path=output_path,
                commit_message=commit_msg,
                remote=git_remote,
                branch=git_branch,
                push=git_push,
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
        )


def _env_path(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    return Path(raw) if raw else None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    default_out = _env_path("WEATHER_OUTPUT_PATH") or Path("data/weather.json")
    default_snotel_db = _env_path("SNOTEL_DB_PATH")
    default_snotel_duration = os.environ.get("SNOTEL_DURATION", "daily").strip().lower() or "daily"
    if default_snotel_duration not in {"daily", "hourly"}:
        default_snotel_duration = "daily"
    default_meteor_cache = _env_path("METEOR_CACHE_PATH")
    default_git_repo = _env_path("WEATHER_GIT_REPO_DIR")
    default_git_remote = os.environ.get("WEATHER_GIT_REMOTE", "origin").strip() or "origin"
    default_git_branch = os.environ.get("WEATHER_GIT_BRANCH", "main").strip() or "main"
    default_lock = _env_path("WEATHER_LOCK_FILE")
    default_verification_db = _env_path("VERIFICATION_DB_PATH")
    raw_timeout = os.environ.get("WEATHER_SOURCE_TIMEOUT", "").strip()
    default_timeout = float(raw_timeout) if raw_timeout else 45.0

    parser = argparse.ArgumentParser(
        description="Overlap-safe weather snapshot collector and diff-friendly Git publisher."
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=default_out,
        help="Output JSON file path (default: $WEATHER_OUTPUT_PATH or data/weather.json)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional JSON SiteConfig file (falls back to $WEATHERSTATION_CONFIG_PATH)",
    )
    parser.add_argument(
        "--snotel-db",
        type=Path,
        default=default_snotel_db,
        help="Optional local SNOTEL SQLite DB path (default: $SNOTEL_DB_PATH)",
    )
    parser.add_argument(
        "--snotel-duration",
        choices=("daily", "hourly"),
        default=default_snotel_duration,
        help="SNOTEL observation duration (default: $SNOTEL_DURATION or daily)",
    )
    parser.add_argument(
        "--no-snotel-update",
        action="store_true",
        help="Skip live NRCS sync before reading --snotel-db",
    )
    parser.add_argument(
        "--previous",
        type=Path,
        default=None,
        help="Prior weather.json for stale carryover (defaults to --out if it exists)",
    )
    parser.add_argument(
        "--no-previous",
        action="store_true",
        help="Disable stale carryover from existing --out file",
    )
    parser.add_argument(
        "--meteor-cache",
        type=Path,
        default=default_meteor_cache,
        help="Optional path for the 30-day cached meteor shower catalog JSON",
    )
    parser.add_argument(
        "--nws-user-agent",
        default=None,
        help="NWS User-Agent header (defaults to $NWS_USER_AGENT)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=default_timeout,
        help="Per-source timeout in seconds (default: $WEATHER_SOURCE_TIMEOUT or 45.0)",
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=default_lock,
        help="Lockfile path for exclusive flock (default: sibling .<out>.lock)",
    )
    parser.add_argument(
        "--skip-if-unchanged",
        action="store_true",
        help=(
            "Skip write/commit if substantive weather data is unchanged and heartbeat has not "
            "elapsed (useful for 15-minute cadence)"
        ),
    )
    parser.add_argument(
        "--heartbeat-minutes",
        type=int,
        default=60,
        help="Max minutes between writes when --skip-if-unchanged is set (default: 60; 0 disables)",
    )
    parser.add_argument(
        "--git-repo-dir",
        type=Path,
        default=default_git_repo,
        help="Dedicated public Git repo containing --out (default: $WEATHER_GIT_REPO_DIR)",
    )
    parser.add_argument(
        "--remote",
        default=default_git_remote,
        help="Git remote name (default: $WEATHER_GIT_REMOTE or origin)",
    )
    parser.add_argument(
        "--branch",
        default=default_git_branch,
        help="Git branch name to push (default: $WEATHER_GIT_BRANCH or main)",
    )
    parser.add_argument(
        "--push",
        action="store_true",
        help="Push the commit to --remote/--branch (with rebase retry on non-fast-forward)",
    )
    parser.add_argument(
        "--verification-db",
        type=Path,
        default=default_verification_db,
        help=(
            "Optional Pi-local SQLite DB for archiving forecasts and observations "
            "(default: $VERIFICATION_DB_PATH; failures never block publish)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Collect snapshot and log planned write/commit/push without modifying files or Git",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = parse_args(argv)
    try:
        result = asyncio.run(
            run_publish(
                output_path=args.out,
                config_path=args.config,
                snotel_db=args.snotel_db,
                snotel_duration=args.snotel_duration,
                snotel_update_db=not args.no_snotel_update,
                previous_path=args.previous,
                use_existing_as_previous=not args.no_previous,
                meteor_cache_path=args.meteor_cache,
                nws_user_agent=args.nws_user_agent,
                source_timeout_seconds=args.timeout,
                lock_path=args.lock_file,
                skip_if_unchanged=args.skip_if_unchanged,
                heartbeat_minutes=args.heartbeat_minutes,
                git_repo_dir=args.git_repo_dir,
                git_remote=args.remote,
                git_branch=args.branch,
                git_push=args.push,
                dry_run=args.dry_run,
                verification_db=args.verification_db,
            )
        )
    except PublishLockError as exc:
        logger.warning("%s", exc)
        return LOCK_EXIT_CODE

    if result.dry_run:
        print(f"Dry run complete for {result.output_path} ({result.generated_at_utc})")
    elif result.skipped_unchanged:
        print(f"Skipped unchanged snapshot for {result.output_path} ({result.generated_at_utc})")
    else:
        summary = f"Wrote {result.output_path} ({result.generated_at_utc})"
        if result.committed:
            short_sha = (result.commit_sha or "")[:10]
            summary += f", committed {short_sha}"
        if result.pushed:
            summary += ", pushed"
            if result.rebased_on_push:
                summary += " (after rebase)"
        print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
