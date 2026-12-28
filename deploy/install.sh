#!/usr/bin/env bash
# Build, install, and configure WeatherStation on Raspberry Pi / Linux.
# Renders deploy/.env and systemd units for the current (or --user) account
# without hardcoding Python versions or the `pi` user.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

TARGET_USER="${SUDO_USER:-$(id -un)}"
TARGET_GROUP=""
REPO_DIR="${DEFAULT_REPO_DIR}"
VENV_DIR=""
PYTHON_SPEC=""
ENV_FILE=""
DATA_DIR=""
GIT_REPO_DIR=""
SITE_CONFIG=""
USER_AGENT=""
CADENCE="hourly"
SYSTEMD_MODE="system"
INSTALL_DEV=0
REBUILD_VENV=0
BOOTSTRAP_SNOTEL=0
ENABLE_TIMER=1
PUSH_FLAG="--push"
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: deploy/install.sh [OPTIONS]

Build the virtual environment, install WeatherStation, initialize deploy/.env,
and (optionally) install and enable the systemd timer/service.

Options:
  --user USER              Target Linux user (default: $SUDO_USER or current user)
  --group GROUP            Target Linux group (default: primary group of --user)
  --repo-dir DIR           WeatherStation checkout directory (default: repo root)
  --venv DIR               Virtualenv path (default: <repo-dir>/.venv)
  --python BIN_OR_VER      Python binary or version for venv (default: system python3 / uv default;
                           supports Python 3.10+, including Raspberry Pi OS Python 3.13)
  --env-file PATH          Path to .env file (default: <repo-dir>/deploy/.env)
  --data-dir DIR           Local data dir for SNOTEL/verification SQLite DBs
                           (default: <user-home>/weatherstation-data)
  --git-repo-dir DIR       Dedicated public GitHub Pages repo dir
                           (default: <user-home>/blewett_weather)
  --config PATH            SiteConfig JSON path (default: <repo-dir>/sites/old_blewett_pass.json)
  --user-agent STR         Set NWS_USER_AGENT when creating a new --env-file
  --cadence hourly|15min   Timer cadence (default: hourly; 15min adds --skip-if-unchanged)
  --no-push                Omit --push from systemd ExecStart
  --dev                    Install dev dependencies (pytest) via ".[dev]"
  --rebuild                Recreate the virtualenv from scratch (--clear)
  --bootstrap-snotel       Run one-time DAILY SNOTEL SQLite backfill + outlier cleanup
  --systemd MODE           systemd install mode: system | user | none (default: system)
  --no-enable              Install systemd units without enabling/starting the timer
  --dry-run                Print planned actions and rendered units without making changes
  -h, --help               Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) TARGET_USER="$2"; shift 2 ;;
    --group) TARGET_GROUP="$2"; shift 2 ;;
    --repo-dir) REPO_DIR="$2"; shift 2 ;;
    --venv) VENV_DIR="$2"; shift 2 ;;
    --python) PYTHON_SPEC="$2"; shift 2 ;;
    --env-file) ENV_FILE="$2"; shift 2 ;;
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    --git-repo-dir) GIT_REPO_DIR="$2"; shift 2 ;;
    --config) SITE_CONFIG="$2"; shift 2 ;;
    --user-agent) USER_AGENT="$2"; shift 2 ;;
    --cadence) CADENCE="$2"; shift 2 ;;
    --no-push) PUSH_FLAG=""; shift ;;
    --dev) INSTALL_DEV=1; shift ;;
    --rebuild) REBUILD_VENV=1; shift ;;
    --bootstrap-snotel) BOOTSTRAP_SNOTEL=1; shift ;;
    --systemd) SYSTEMD_MODE="$2"; shift 2 ;;
    --no-enable) ENABLE_TIMER=0; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "${CADENCE}" in
  hourly|15min) ;;
  *) echo "Invalid --cadence '${CADENCE}' (expected: hourly or 15min)" >&2; exit 2 ;;
esac

case "${SYSTEMD_MODE}" in
  system|user|none) ;;
  *) echo "Invalid --systemd '${SYSTEMD_MODE}' (expected: system, user, or none)" >&2; exit 2 ;;
esac

if [[ -z "${TARGET_GROUP}" ]]; then
  TARGET_GROUP="$(id -gn "${TARGET_USER}")"
fi

TARGET_HOME="$(getent passwd "${TARGET_USER}" | cut -d: -f6 || true)"
if [[ -z "${TARGET_HOME}" ]]; then
  TARGET_HOME="${HOME}"
fi

REPO_DIR="$(cd "${REPO_DIR}" && pwd)"
VENV_DIR="${VENV_DIR:-${REPO_DIR}/.venv}"
ENV_FILE="${ENV_FILE:-${REPO_DIR}/deploy/.env}"
DATA_DIR="${DATA_DIR:-${TARGET_HOME}/weatherstation-data}"
GIT_REPO_DIR="${GIT_REPO_DIR:-${TARGET_HOME}/blewett_weather}"
SITE_CONFIG="${SITE_CONFIG:-${REPO_DIR}/sites/old_blewett_pass.json}"

EXEC_ARGS="-m weatherstation.publish"
if [[ -n "${PUSH_FLAG}" ]]; then
  EXEC_ARGS="${EXEC_ARGS} ${PUSH_FLAG}"
fi
if [[ "${CADENCE}" == "15min" ]]; then
  EXEC_ARGS="${EXEC_ARGS} --skip-if-unchanged --heartbeat-minutes 60"
  ON_CALENDAR="*:0/15"
else
  ON_CALENDAR="hourly"
fi

INSTALL_SPEC="."
if [[ "${INSTALL_DEV}" -eq 1 ]]; then
  INSTALL_SPEC=".[dev]"
fi

run_cmd() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    printf '[dry-run] %q' "$1"
    shift
    for arg in "$@"; do
      printf ' %q' "${arg}"
    done
    printf '\n'
  else
    "$@"
  fi
}

render_env() {
  local ua="${USER_AGENT:-(old-blewett-weatherstation, you@example.com)}"
  cat <<EOF
# Generated by deploy/install.sh (never commit deploy/.env with real contact info or keys).
# Quotes around NWS_USER_AGENT ensure compatibility with both systemd EnvironmentFile and bash source.

NWS_USER_AGENT="${ua}"

WEATHERSTATION_CONFIG_PATH=${SITE_CONFIG}

SNOTEL_DB_PATH=${DATA_DIR}/blewett_snotel_daily.sqlite
SNOTEL_DURATION=daily

METEOR_CACHE_PATH=${DATA_DIR}/meteor_showers_cache.json
VERIFICATION_DB_PATH=${DATA_DIR}/forecast_verification.sqlite

WEATHER_GIT_REPO_DIR=${GIT_REPO_DIR}
WEATHER_OUTPUT_PATH=${GIT_REPO_DIR}/weather.json
WEATHER_GIT_REMOTE=origin
WEATHER_GIT_BRANCH=main
EOF
}

render_service() {
  local mode="$1"
  cat <<EOF
[Unit]
Description=Old Blewett Pass WeatherStation Snapshot Collector & Publisher
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
EOF
  if [[ "${mode}" == "system" ]]; then
    cat <<EOF
User=${TARGET_USER}
Group=${TARGET_GROUP}
EOF
  fi
  cat <<EOF
WorkingDirectory=${REPO_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${VENV_DIR}/bin/python ${EXEC_ARGS}
# Exit code 75 (EX_TEMPFAIL) indicates another run already held the flock lockfile.
SuccessExitStatus=75
TimeoutStartSec=180
Nice=10
NoNewPrivileges=true

[Install]
EOF
  if [[ "${mode}" == "system" ]]; then
    echo "WantedBy=multi-user.target"
  else
    echo "WantedBy=default.target"
  fi
}

render_timer() {
  cat <<EOF
[Unit]
Description=Run Old Blewett Pass WeatherStation Collector (${CADENCE})

[Timer]
OnCalendar=${ON_CALENDAR}
RandomizedDelaySec=20
Persistent=true
Unit=weatherstation-collect.service

[Install]
WantedBy=timers.target
EOF
}

echo "==> WeatherStation install configuration"
echo "    User / Group : ${TARGET_USER}:${TARGET_GROUP} (home: ${TARGET_HOME})"
echo "    Repo dir     : ${REPO_DIR}"
echo "    Venv dir     : ${VENV_DIR}"
echo "    Python       : ${PYTHON_SPEC:-auto (system python3 / uv default)}"
echo "    Env file     : ${ENV_FILE}"
echo "    Data dir     : ${DATA_DIR}"
echo "    Git repo dir : ${GIT_REPO_DIR}"
echo "    Cadence      : ${CADENCE} (${ON_CALENDAR})"
echo "    systemd mode : ${SYSTEMD_MODE}"

# 1. Build / install virtualenv
if command -v uv >/dev/null 2>&1; then
  echo "==> Creating/updating virtualenv and installing (${INSTALL_SPEC}) with uv"
  UV_VENV_ARGS=("${VENV_DIR}")
  if [[ "${REBUILD_VENV}" -eq 1 ]]; then
    UV_VENV_ARGS+=(--clear)
  else
    UV_VENV_ARGS+=(--allow-existing)
  fi
  if [[ -n "${PYTHON_SPEC}" ]]; then
    UV_VENV_ARGS+=(--python "${PYTHON_SPEC}")
  fi
  run_cmd uv venv "${UV_VENV_ARGS[@]}"
  run_cmd uv pip install --python "${VENV_DIR}/bin/python" -e "${REPO_DIR}/${INSTALL_SPEC}"
else
  PYTHON_BIN="${PYTHON_SPEC:-python3}"
  echo "==> uv not found; creating/updating virtualenv and installing (${INSTALL_SPEC}) with ${PYTHON_BIN}"
  VENV_ARGS=("${VENV_DIR}")
  if [[ "${REBUILD_VENV}" -eq 1 ]]; then
    VENV_ARGS=(--clear "${VENV_DIR}")
  fi
  run_cmd "${PYTHON_BIN}" -m venv "${VENV_ARGS[@]}"
  run_cmd "${VENV_DIR}/bin/pip" install --upgrade pip
  run_cmd "${VENV_DIR}/bin/pip" install -e "${REPO_DIR}/${INSTALL_SPEC}"
fi

# 2. Ensure data directory and deploy/.env exist
run_cmd mkdir -p "${DATA_DIR}"
if [[ ! -f "${ENV_FILE}" ]]; then
  echo "==> Creating ${ENV_FILE}"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "--- ${ENV_FILE} ---"
    render_env
  else
    mkdir -p "$(dirname "${ENV_FILE}")"
    render_env > "${ENV_FILE}"
    chmod 600 "${ENV_FILE}"
  fi
else
  echo "==> Keeping existing ${ENV_FILE}"
fi

if [[ "${DRY_RUN}" -eq 0 ]] && grep -q "you@example.com" "${ENV_FILE}"; then
  echo "WARNING: ${ENV_FILE} still contains placeholder 'you@example.com' in NWS_USER_AGENT." >&2
  echo "         Edit ${ENV_FILE} and set a real contact string before running live NWS fetches." >&2
fi

# 3. Optional SNOTEL daily SQLite bootstrap
if [[ "${BOOTSTRAP_SNOTEL}" -eq 1 ]]; then
  echo "==> Bootstrapping DAILY SNOTEL SQLite history into ${DATA_DIR}/blewett_snotel_daily.sqlite"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] ${VENV_DIR}/bin/python -c '... replace_history + clean_outliers (DAILY) ...'"
  else
    set -a
    # shellcheck disable=SC1090
    source "${ENV_FILE}"
    set +a
    "${VENV_DIR}/bin/python" -c '
import asyncio, os
from snotel import replace_history, clean_outliers

async def main() -> None:
    db = os.environ["SNOTEL_DB_PATH"]
    ua = os.environ.get("NWS_USER_AGENT", "(old-blewett-weatherstation, you@example.com)")
    await replace_history(db_path=db, station_triplet="352:WA:SNTL", duration="DAILY", user_agent=ua)
    await clean_outliers(db_path=db, station_triplet="352:WA:SNTL", duration="DAILY")

asyncio.run(main())
'
  fi
fi

# 4. Render & install systemd units
if [[ "${SYSTEMD_MODE}" == "system" ]]; then
  UNIT_DIR="/etc/systemd/system"
  SERVICE_DEST="${UNIT_DIR}/weatherstation-collect.service"
  TIMER_DEST="${UNIT_DIR}/weatherstation-collect.timer"
  SUDO_PREFIX=()
  if [[ "$(id -u)" -ne 0 ]]; then
    SUDO_PREFIX=(sudo)
  fi

  echo "==> Installing system systemd units to ${UNIT_DIR}"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "--- ${SERVICE_DEST} ---"
    render_service system
    echo "--- ${TIMER_DEST} ---"
    render_timer
  else
    tmp_service="$(mktemp)"
    tmp_timer="$(mktemp)"
    trap 'rm -f "${tmp_service}" "${tmp_timer}"' EXIT
    render_service system > "${tmp_service}"
    render_timer > "${tmp_timer}"
    "${SUDO_PREFIX[@]}" install -m 0644 "${tmp_service}" "${SERVICE_DEST}"
    "${SUDO_PREFIX[@]}" install -m 0644 "${tmp_timer}" "${TIMER_DEST}"
    "${SUDO_PREFIX[@]}" systemctl daemon-reload
    if [[ "${ENABLE_TIMER}" -eq 1 ]]; then
      "${SUDO_PREFIX[@]}" systemctl enable --now weatherstation-collect.timer
    fi
  fi
  echo "==> Done. Check status with:"
  echo "    systemctl list-timers weatherstation-collect.timer"
  echo "    sudo systemctl start weatherstation-collect.service"
  echo "    journalctl -u weatherstation-collect.service -n 50 --no-pager"

elif [[ "${SYSTEMD_MODE}" == "user" ]]; then
  UNIT_DIR="${TARGET_HOME}/.config/systemd/user"
  SERVICE_DEST="${UNIT_DIR}/weatherstation-collect.service"
  TIMER_DEST="${UNIT_DIR}/weatherstation-collect.timer"

  echo "==> Installing user systemd units to ${UNIT_DIR}"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "--- ${SERVICE_DEST} ---"
    render_service user
    echo "--- ${TIMER_DEST} ---"
    render_timer
  else
    mkdir -p "${UNIT_DIR}"
    render_service user > "${SERVICE_DEST}"
    render_timer > "${TIMER_DEST}"
    systemctl --user daemon-reload
    if [[ "${ENABLE_TIMER}" -eq 1 ]]; then
      systemctl --user enable --now weatherstation-collect.timer
    fi
  fi
  echo "==> Done. Ensure user timers run when logged out:"
  echo "    sudo loginctl enable-linger ${TARGET_USER}"
  echo "    systemctl --user list-timers weatherstation-collect.timer"
  echo "    journalctl --user -u weatherstation-collect.service -n 50 --no-pager"
else
  echo "==> Skipping systemd installation (--systemd none)."
fi
