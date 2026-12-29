"""Git staging, commit, and rebase-retry push transport for published snapshots."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Sequence
from pathlib import Path

logger = logging.getLogger(__name__)


class GitPublishError(RuntimeError):
    """Raised when staging, committing, rebasing, or pushing to Git fails."""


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
