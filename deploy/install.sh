#!/usr/bin/env bash
# Build, install, and configure WeatherStation on Raspberry Pi / Linux.
# Renders deploy/.env and systemd units from templates for the current (or --user) account
# without hardcoding site settings, Python versions, or the `pi` user.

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
OUTPUT_DIR=""
SITE_CONFIG=""
SITE_CONFIG_DIR=""
USER_AGENT=""
CADENCE="hourly"
SYSTEMD_MODE="system"
LOCAL_ONLY=0
INSTALL_DEV=0
REBUILD_VENV=0
BOOTSTRAP_SNOTEL=0
ENABLE_TIMER=1
AUTO_UPDATE=0
WEB_UI=0
WEB_PORT=8082
NO_NGINX=0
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
                           (default: <user-home>/weather-pages; ignored with --local-only)
  --local-only             Write snapshots locally only (no Git repo/commit/push; ideal for Inky Pi)
  --output-dir DIR         Output directory for multi-site <slug>.json + index.json
  --config PATH            Single WeatherStationConfig JSON path (default: <repo-dir>/sites/example.json)
  --config-dir DIR         Directory of site JSON configs (multi-site mode; writes <slug>.json + index.json)
  --user-agent STR         Set WEATHERSTATION_SOURCES__NWS__USER_AGENT when creating --env-file
  --cadence hourly|15min   Timer cadence (default: hourly; 15min adds --skip-if-unchanged)
  --no-push                Omit --push from systemd ExecStart
  --dev                    Install dev dependencies (pytest) via ".[dev]"
  --rebuild                Recreate the virtualenv from scratch (--clear)
  --bootstrap-snotel       Run one-time DAILY SNOTEL SQLite backfill + outlier cleanup for --config
  --systemd MODE           systemd install mode: system | user | none (default: system)
  --auto-update            Also install a daily timer that runs deploy/update.sh (git pull --ff-only,
                           reinstall if pyproject.toml changed); requires --systemd system|user
  --web-ui                 Also install the configuration web UI and shared nginx portal (/feed/)
                           via deploy/install-web-ui.sh; requires --systemd system
  --web-port PORT          Localhost port for the web UI backend (default: 8082)
  --no-nginx               With --web-ui, skip installing/configuring nginx (localhost only)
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
    --local-only) LOCAL_ONLY=1; shift ;;
    --output-dir) OUTPUT_DIR="$2"; shift 2 ;;
    --config) SITE_CONFIG="$2"; shift 2 ;;
    --config-dir) SITE_CONFIG_DIR="$2"; shift 2 ;;
    --user-agent) USER_AGENT="$2"; shift 2 ;;
    --cadence) CADENCE="$2"; shift 2 ;;
    --no-push) PUSH_FLAG=""; shift ;;
    --dev) INSTALL_DEV=1; shift ;;
    --rebuild) REBUILD_VENV=1; shift ;;
    --bootstrap-snotel) BOOTSTRAP_SNOTEL=1; shift ;;
    --systemd) SYSTEMD_MODE="$2"; shift 2 ;;
    --auto-update) AUTO_UPDATE=1; shift ;;
    --web-ui) WEB_UI=1; shift ;;
    --web-port) WEB_PORT="$2"; shift 2 ;;
    --no-nginx) NO_NGINX=1; shift ;;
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

if [[ "${AUTO_UPDATE}" -eq 1 && "${SYSTEMD_MODE}" == "none" ]]; then
  echo "--auto-update requires --systemd system|user (or run deploy/update.sh from cron)." >&2
  exit 2
fi

if [[ "${WEB_UI}" -eq 1 && "${SYSTEMD_MODE}" != "system" ]]; then
  echo "--web-ui requires --systemd system." >&2
  exit 2
fi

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
if [[ "${LOCAL_ONLY}" -eq 1 ]]; then
  GIT_REPO_DIR=""
  PUSH_FLAG=""
else
  GIT_REPO_DIR="${GIT_REPO_DIR:-${TARGET_HOME}/weather-pages}"
fi
if [[ -z "${SITE_CONFIG_DIR}" ]]; then
  SITE_CONFIG="${SITE_CONFIG:-${REPO_DIR}/sites/example.json}"
fi

if [[ -n "${SITE_CONFIG_DIR}" && -z "${OUTPUT_DIR}" ]]; then
  if [[ "${LOCAL_ONLY}" -eq 1 ]]; then
    OUTPUT_DIR="${DATA_DIR}/weather"
  else
    OUTPUT_DIR="${GIT_REPO_DIR}/weather"
  fi
fi

EXEC_ARGS="publish"
if [[ "${LOCAL_ONLY}" -eq 1 ]]; then
  EXEC_ARGS="${EXEC_ARGS} --no-git"
elif [[ -n "${PUSH_FLAG}" ]]; then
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
  local ua="${USER_AGENT:-(weatherstation, you@example.com)}"
  cat <<EOF
# Generated by deploy/install.sh (never commit deploy/.env with real contact info or keys).
# Quotes around USER_AGENT ensure compatibility with both systemd EnvironmentFile and bash source.

EOF
  if [[ -n "${SITE_CONFIG_DIR}" ]]; then
    echo "WEATHERSTATION_CONFIG_DIR=${SITE_CONFIG_DIR}"
  else
    echo "WEATHERSTATION_CONFIG_PATH=${SITE_CONFIG}"
  fi
  cat <<EOF
WEATHERSTATION_SOURCES__NWS__USER_AGENT="${ua}"

WEATHERSTATION_SOURCES__SNOTEL__DB_PATH=${DATA_DIR}/snotel_daily.sqlite
WEATHERSTATION_SOURCES__SNOTEL__DURATION=daily

WEATHERSTATION_SOURCES__ASTRONOMY__METEOR_CACHE_PATH=${DATA_DIR}/meteor_showers_cache.json
WEATHERSTATION_PUBLISH__VERIFICATION_DB_PATH=${DATA_DIR}/forecast_verification.sqlite

EOF
  if [[ -n "${OUTPUT_DIR}" ]]; then
    echo "WEATHERSTATION_PUBLISH__OUTPUT_DIR=${OUTPUT_DIR}"
  elif [[ "${LOCAL_ONLY}" -eq 1 ]]; then
    echo "WEATHERSTATION_PUBLISH__OUTPUT_PATH=${DATA_DIR}/weather.json"
  else
    echo "WEATHERSTATION_PUBLISH__OUTPUT_PATH=${GIT_REPO_DIR}/weather.json"
  fi
  if [[ "${LOCAL_ONLY}" -eq 0 ]]; then
    cat <<EOF
WEATHERSTATION_PUBLISH__GIT__REPO_DIR=${GIT_REPO_DIR}
WEATHERSTATION_PUBLISH__GIT__REMOTE=origin
WEATHERSTATION_PUBLISH__GIT__BRANCH=main
EOF
  fi
}

render_service() {
  local mode="$1"
  local template="${REPO_DIR}/deploy/${2:-weatherstation-collect}.service"
  local nl=$'\n'
  local user_directives=""
  local wanted_by="default.target"
  if [[ "${mode}" == "system" ]]; then
    user_directives="User=${TARGET_USER}${nl}Group=${TARGET_GROUP}${nl}"
    wanted_by="multi-user.target"
  fi
  local content
  content="$(cat "${template}")"
  content="${content//@USER_DIRECTIVES@/${user_directives}}"
  content="${content//@REPO_DIR@/${REPO_DIR}}"
  content="${content//@ENV_FILE@/${ENV_FILE}}"
  content="${content//@VENV_DIR@/${VENV_DIR}}"
  content="${content//@EXEC_ARGS@/${EXEC_ARGS}}"
  content="${content//@WANTED_BY@/${wanted_by}}"
  printf '%s\n' "${content}"
}

render_timer() {
  local template="${REPO_DIR}/deploy/${1:-weatherstation-collect}.timer"
  local content
  content="$(cat "${template}")"
  content="${content//@CADENCE@/${CADENCE}}"
  content="${content//@ON_CALENDAR@/${ON_CALENDAR}}"
  printf '%s\n' "${content}"
}

echo "==> WeatherStation install configuration"
echo "    User / Group : ${TARGET_USER}:${TARGET_GROUP} (home: ${TARGET_HOME})"
echo "    Repo dir     : ${REPO_DIR}"
echo "    Venv dir     : ${VENV_DIR}"
echo "    Python       : ${PYTHON_SPEC:-auto (system python3 / uv default)}"
echo "    Site config  : ${SITE_CONFIG_DIR:-${SITE_CONFIG}}"
echo "    Env file     : ${ENV_FILE}"
echo "    Data dir     : ${DATA_DIR}"
echo "    Output dir   : ${OUTPUT_DIR:-<single file>}"
echo "    Git repo dir : ${GIT_REPO_DIR:-<disabled (--local-only)>}"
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
  echo "WARNING: ${ENV_FILE} still contains placeholder 'you@example.com' in WEATHERSTATION_SOURCES__NWS__USER_AGENT." >&2
  echo "         Edit ${ENV_FILE} and set a real contact string before running live NWS fetches." >&2
fi

# 3. Optional SNOTEL daily SQLite bootstrap (reads station triplet & DB path from config + .env)
if [[ "${BOOTSTRAP_SNOTEL}" -eq 1 ]]; then
  echo "==> Bootstrapping DAILY SNOTEL SQLite history from ${SITE_CONFIG}"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] ${VENV_DIR}/bin/weatherstation snotel-sync --mode replace --clean-outliers"
  else
    set -a
    # shellcheck disable=SC1090
    source "${ENV_FILE}"
    set +a
    "${VENV_DIR}/bin/weatherstation" snotel-sync --mode replace --clean-outliers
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

# 5. Optional auto-update timer (daily git pull via deploy/update.sh)
if [[ "${AUTO_UPDATE}" -eq 1 ]]; then
  if [[ "${SYSTEMD_MODE}" == "system" ]]; then
    UNIT_DIR="/etc/systemd/system"
  else
    UNIT_DIR="${TARGET_HOME}/.config/systemd/user"
  fi
  echo "==> Installing auto-update units to ${UNIT_DIR}"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "--- ${UNIT_DIR}/weatherstation-update.service ---"
    render_service "${SYSTEMD_MODE}" weatherstation-update
    echo "--- ${UNIT_DIR}/weatherstation-update.timer ---"
    render_timer weatherstation-update
  elif [[ "${SYSTEMD_MODE}" == "system" ]]; then
    SUDO_PREFIX=()
    if [[ "$(id -u)" -ne 0 ]]; then
      SUDO_PREFIX=(sudo)
    fi
    tmp_service="$(mktemp)"
    tmp_timer="$(mktemp)"
    trap 'rm -f "${tmp_service}" "${tmp_timer}"' EXIT
    render_service system weatherstation-update > "${tmp_service}"
    render_timer weatherstation-update > "${tmp_timer}"
    "${SUDO_PREFIX[@]}" install -m 0644 "${tmp_service}" "${UNIT_DIR}/weatherstation-update.service"
    "${SUDO_PREFIX[@]}" install -m 0644 "${tmp_timer}" "${UNIT_DIR}/weatherstation-update.timer"
    "${SUDO_PREFIX[@]}" systemctl daemon-reload
    if [[ "${ENABLE_TIMER}" -eq 1 ]]; then
      "${SUDO_PREFIX[@]}" systemctl enable --now weatherstation-update.timer
    fi
  else
    mkdir -p "${UNIT_DIR}"
    render_service user weatherstation-update > "${UNIT_DIR}/weatherstation-update.service"
    render_timer weatherstation-update > "${UNIT_DIR}/weatherstation-update.timer"
    systemctl --user daemon-reload
    if [[ "${ENABLE_TIMER}" -eq 1 ]]; then
      systemctl --user enable --now weatherstation-update.timer
    fi
  fi
  echo "    Check with: systemctl list-timers weatherstation-update.timer"
fi

# 6. Optional web configuration UI + shared nginx portal (/feed/)
if [[ "${WEB_UI}" -eq 1 ]]; then
  echo "==> Installing web configuration UI via deploy/install-web-ui.sh"
  WEB_UI_ARGS=(
    --user "${TARGET_USER}"
    --group "${TARGET_GROUP}"
    --repo-dir "${REPO_DIR}"
    --venv "${VENV_DIR}"
    --env-file "${ENV_FILE}"
    --port "${WEB_PORT}"
  )
  if [[ "${NO_NGINX}" -eq 1 ]]; then
    WEB_UI_ARGS+=(--no-nginx)
  fi
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    WEB_UI_ARGS+=(--dry-run)
  fi
  "${SCRIPT_DIR}/install-web-ui.sh" "${WEB_UI_ARGS[@]}"
fi
