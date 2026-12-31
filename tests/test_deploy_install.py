"""Tests for deploy/install.sh and deployment templates."""

from __future__ import annotations

import getpass
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = REPO_ROOT / "deploy" / "install.sh"
INSTALL_WEB_UI_SCRIPT = REPO_ROOT / "deploy" / "install-web-ui.sh"


def _run_install(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(INSTALL_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_install_dry_run_system_mode_uses_current_user_and_no_hardcoded_python(tmp_path: Path) -> None:
    user = getpass.getuser()
    env_file = tmp_path / "deploy.env"
    data_dir = tmp_path / "data"
    git_dir = tmp_path / "blewett_weather"
    venv_dir = tmp_path / ".venv"

    proc = _run_install(
        "--dry-run",
        "--env-file",
        str(env_file),
        "--data-dir",
        str(data_dir),
        "--git-repo-dir",
        str(git_dir),
        "--venv",
        str(venv_dir),
        "--user-agent",
        "(test-app, test@example.com)",
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout

    lines = out.splitlines()
    assert f"User={user}" in lines
    assert f"WorkingDirectory={REPO_ROOT}" in lines
    assert f"EnvironmentFile={env_file}" in lines
    assert f"ExecStart={venv_dir}/bin/weatherstation publish --push" in lines
    assert 'WEATHERSTATION_SOURCES__NWS__USER_AGENT="(test-app, test@example.com)"' in out
    assert "OnCalendar=hourly" in lines
    assert "--python 3.12" not in out
    assert "PrivateTmp=" not in out
    assert "IOSchedulingClass=" not in out
    assert "352:WA:SNTL" not in out
    assert "--allow-existing" in out or "-m venv" in out
    assert not env_file.exists()


def test_install_dry_run_rebuild_passes_clear(tmp_path: Path) -> None:
    proc = _run_install(
        "--dry-run",
        "--rebuild",
        "--systemd",
        "none",
        "--venv",
        str(tmp_path / ".venv"),
        "--env-file",
        str(tmp_path / "deploy.env"),
    )
    assert proc.returncode == 0, proc.stderr
    assert "--clear" in proc.stdout


def test_install_dry_run_user_mode_and_15min_cadence(tmp_path: Path) -> None:
    proc = _run_install(
        "--dry-run",
        "--systemd",
        "user",
        "--cadence",
        "15min",
        "--no-push",
        "--env-file",
        str(tmp_path / "deploy.env"),
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout

    assert "WantedBy=default.target" in out
    assert "User=" not in out
    assert "Group=" not in out
    assert "OnCalendar=*:0/15" in out
    assert "--skip-if-unchanged --heartbeat-minutes 60" in out
    assert "--push" not in out


def test_install_dry_run_local_only_multi_site_inky_pi(tmp_path: Path) -> None:
    env_file = tmp_path / "deploy.env"
    out_dir = tmp_path / "weather"
    proc = _run_install(
        "--dry-run",
        "--local-only",
        "--config-dir",
        str(REPO_ROOT / "sites"),
        "--output-dir",
        str(out_dir),
        "--env-file",
        str(env_file),
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert f"WEATHERSTATION_CONFIG_DIR={REPO_ROOT / 'sites'}" in out
    assert f"WEATHERSTATION_PUBLISH__OUTPUT_DIR={out_dir}" in out
    assert "WEATHERSTATION_PUBLISH__GIT__REPO_DIR=" not in out
    assert "weatherstation publish --no-git" in out
    assert "--push" not in out


def test_install_rejects_invalid_options() -> None:
    bad_cadence = _run_install("--dry-run", "--cadence", "daily")
    assert bad_cadence.returncode == 2

    bad_systemd = _run_install("--dry-run", "--systemd", "invalid")
    assert bad_systemd.returncode == 2


def test_env_example_sources_cleanly_in_bash() -> None:
    env_example = REPO_ROOT / "deploy" / ".env.example"
    proc = subprocess.run(
        [
            "bash",
            "-c",
            f'set -euo pipefail; set -a; source "{env_example}"; printf "%s" "$WEATHERSTATION_SOURCES__NWS__USER_AGENT"',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "(weatherstation, you@example.com)"


def test_install_web_ui_dry_run_and_no_nginx(tmp_path: Path) -> None:
    env_file = tmp_path / "deploy.env"
    proc = subprocess.run(
        [
            "bash",
            str(INSTALL_WEB_UI_SCRIPT),
            "--dry-run",
            "--env-file",
            str(env_file),
            "--port",
            "8090",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert "http://127.0.0.1:8090" in out
    assert "proxy_pass http://127.0.0.1:8090/;" in out
    assert "# portal-path: /feed/" in out
    assert "start --no-block weatherstation-collect.service" in out
    assert "restart weatherstation-web.service" in out
    assert "/etc/nginx/weather-portal.d" in out
    assert "/usr/local/sbin/update-weather-portal-index" in out

    proc_no_nginx = subprocess.run(
        [
            "bash",
            str(INSTALL_WEB_UI_SCRIPT),
            "--dry-run",
            "--no-nginx",
            "--env-file",
            str(env_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_no_nginx.returncode == 0, proc_no_nginx.stderr
    assert "Configure nginx : no" in proc_no_nginx.stdout
    assert "proxy_pass" not in proc_no_nginx.stdout


def test_install_with_web_ui_flag_and_validation(tmp_path: Path) -> None:
    env_file = tmp_path / "deploy.env"
    proc = _run_install(
        "--dry-run",
        "--web-ui",
        "--web-port",
        "8085",
        "--env-file",
        str(env_file),
    )
    assert proc.returncode == 0, proc.stderr
    assert "weather-feed Web UI install configuration" in proc.stdout
    assert "proxy_pass http://127.0.0.1:8085/;" in proc.stdout

    bad = _run_install("--dry-run", "--systemd", "user", "--web-ui", "--env-file", str(env_file))
    assert bad.returncode == 2
    assert "--web-ui requires --systemd system" in bad.stderr


def test_deploy_and_readme_have_no_hardcoded_pi_or_python_312() -> None:
    files = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "deploy" / ".env.example",
        REPO_ROOT / "deploy" / "crontab.example",
        REPO_ROOT / "deploy" / "weatherstation-collect.service",
        REPO_ROOT / "deploy" / "weatherstation-web.service",
        REPO_ROOT / "deploy" / "weather-portal-feed.conf",
        REPO_ROOT / "deploy" / "update-portal-index.sh",
        REPO_ROOT / "deploy" / "RASPBERRY_PI.md",
        REPO_ROOT / "deploy" / "VERIFICATION_LOG.md",
        INSTALL_SCRIPT,
        INSTALL_WEB_UI_SCRIPT,
    ]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "/home/pi" not in text, f"Found hardcoded /home/pi in {path}"
        assert "--python 3.12" not in text, f"Found hardcoded --python 3.12 in {path}"
