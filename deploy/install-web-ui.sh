#!/usr/bin/env bash
set -euo pipefail

# Installs the WeatherStation (weather-feed) configuration web UI (127.0.0.1:8082)
# and wires it into the shared nginx portal on port 80 (/etc/nginx/weather-portal.d/*.conf)
# so it works standalone or side-by-side with weather_inky (/inky/).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

TARGET_USER="${SUDO_USER:-$(id -un)}"
TARGET_GROUP=""
REPO_DIR="${DEFAULT_REPO_DIR}"
VENV_DIR=""
ENV_FILE=""
PORT=8082
COLLECT_SERVICE="weatherstation-collect.service"
COLLECT_TIMER="weatherstation-collect.timer"
WEB_SERVICE="weatherstation-web.service"
CONFIGURE_NGINX=1
DRY_RUN=0

usage() {
    cat <<EOF
Usage: $(basename "$0") [options]

Options:
  --user USER              User to run the web UI service (default: ${TARGET_USER})
  --group GROUP            Group to run the web UI service (default: primary group of --user)
  --repo-dir DIR           WeatherStation checkout directory (default: ${DEFAULT_REPO_DIR})
  --venv DIR               Virtualenv directory (default: <repo-dir>/.venv)
  --env-file PATH          Path to deploy/.env (default: <repo-dir>/deploy/.env)
  --port PORT              Localhost port for the web UI backend (default: ${PORT})
  --collect-service NAME   Collector service to trigger on demand (default: ${COLLECT_SERVICE})
  --collect-timer NAME     Collector timer to report status for (default: ${COLLECT_TIMER})
  --no-nginx               Skip installing/configuring nginx (localhost only)
  --dry-run                Print planned actions and rendered files without making changes
  -h, --help               Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user) TARGET_USER="$2"; shift 2 ;;
        --group) TARGET_GROUP="$2"; shift 2 ;;
        --repo-dir) REPO_DIR="$2"; shift 2 ;;
        --venv) VENV_DIR="$2"; shift 2 ;;
        --env-file) ENV_FILE="$2"; shift 2 ;;
        --port) PORT="$2"; shift 2 ;;
        --collect-service) COLLECT_SERVICE="$2"; shift 2 ;;
        --collect-timer) COLLECT_TIMER="$2"; shift 2 ;;
        --no-nginx) CONFIGURE_NGINX=0; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if ! [[ "${PORT}" =~ ^[0-9]+$ ]] || [[ "${PORT}" -lt 1 ]] || [[ "${PORT}" -gt 65535 ]]; then
    echo "Invalid --port '${PORT}' (expected integer 1-65535)" >&2
    exit 2
fi

if [[ "${DRY_RUN}" -eq 0 ]] && ! id "${TARGET_USER}" >/dev/null 2>&1; then
    echo "User '${TARGET_USER}' does not exist." >&2
    exit 1
fi

if [[ -z "${TARGET_GROUP}" ]]; then
    if id "${TARGET_USER}" >/dev/null 2>&1; then
        TARGET_GROUP="$(id -gn "${TARGET_USER}")"
    else
        TARGET_GROUP="${TARGET_USER}"
    fi
fi

REPO_DIR="$(cd "${REPO_DIR}" && pwd)"
VENV_DIR="${VENV_DIR:-${REPO_DIR}/.venv}"
ENV_FILE="${ENV_FILE:-${REPO_DIR}/deploy/.env}"
SYSTEMCTL_BIN="$(command -v systemctl || echo /bin/systemctl)"

render_web_service() {
    local nl=$'\n'
    local user_directives="User=${TARGET_USER}${nl}Group=${TARGET_GROUP}${nl}"
    local content
    content="$(cat "${SCRIPT_DIR}/${WEB_SERVICE}")"
    content="${content//@USER_DIRECTIVES@/${user_directives}}"
    content="${content//@REPO_DIR@/${REPO_DIR}}"
    content="${content//@VENV_DIR@/${VENV_DIR}}"
    content="${content//@ENV_FILE@/${ENV_FILE}}"
    content="${content//@PORT@/${PORT}}"
    content="${content//@COLLECT_SERVICE@/${COLLECT_SERVICE}}"
    content="${content//@COLLECT_TIMER@/${COLLECT_TIMER}}"
    content="${content//@WANTED_BY@/multi-user.target}"
    printf '%s\n' "${content}"
}

render_sudoers() {
    printf '%s ALL=(root) NOPASSWD: %s start --no-block %s\n' \
        "${TARGET_USER}" "${SYSTEMCTL_BIN}" "${COLLECT_SERVICE}"
    printf '%s ALL=(root) NOPASSWD: %s restart %s\n' \
        "${TARGET_USER}" "${SYSTEMCTL_BIN}" "${WEB_SERVICE}"
}

render_nginx_dropin() {
    sed "s|__PORT__|${PORT}|g" "${SCRIPT_DIR}/weather-portal-feed.conf"
}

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

echo "==> weather-feed Web UI install configuration"
echo "    User / Group    : ${TARGET_USER}:${TARGET_GROUP}"
echo "    Repo dir        : ${REPO_DIR}"
echo "    Venv dir        : ${VENV_DIR}"
echo "    Env file        : ${ENV_FILE}"
echo "    Backend bind    : http://127.0.0.1:${PORT}"
echo "    Collect service : ${COLLECT_SERVICE}"
echo "    Collect timer   : ${COLLECT_TIMER}"
echo "    Configure nginx : $([[ "${CONFIGURE_NGINX}" -eq 1 ]] && echo yes || echo no)"

SUDO_PREFIX=()
if [[ "$(id -u)" -ne 0 ]]; then
    SUDO_PREFIX=(sudo)
fi

if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "--- /etc/systemd/system/${WEB_SERVICE} ---"
    render_web_service
    echo "--- /etc/sudoers.d/weatherstation-web ---"
    render_sudoers
    run_cmd "${SUDO_PREFIX[@]}" systemctl daemon-reload
    run_cmd "${SUDO_PREFIX[@]}" systemctl enable --now "${WEB_SERVICE}"
    if [[ "${CONFIGURE_NGINX}" -eq 1 ]]; then
        echo "--- /etc/nginx/weather-portal.d/feed.conf ---"
        render_nginx_dropin
        run_cmd "${SUDO_PREFIX[@]}" install -d -m 0755 -o root -g root /etc/nginx/weather-portal.d /var/www/weather-portal
        run_cmd "${SUDO_PREFIX[@]}" install -m 0755 -o root -g root "${SCRIPT_DIR}/update-portal-index.sh" /usr/local/sbin/update-weather-portal-index
        run_cmd "${SUDO_PREFIX[@]}" install -m 0644 -o root -g root "${SCRIPT_DIR}/weather-portal-nginx.conf" /etc/nginx/sites-available/weather-portal
        run_cmd "${SUDO_PREFIX[@]}" ln -sfn /etc/nginx/sites-available/weather-portal /etc/nginx/sites-enabled/weather-portal
        run_cmd "${SUDO_PREFIX[@]}" rm -f /etc/nginx/sites-enabled/default
        run_cmd "${SUDO_PREFIX[@]}" /usr/local/sbin/update-weather-portal-index --portal-dir /etc/nginx/weather-portal.d --www-dir /var/www/weather-portal
        run_cmd "${SUDO_PREFIX[@]}" nginx -t
        run_cmd "${SUDO_PREFIX[@]}" systemctl enable nginx
        run_cmd "${SUDO_PREFIX[@]}" systemctl reload-or-restart nginx
    fi
    exit 0
fi

tmp_dir="$(mktemp -d /tmp/weatherstation-web.XXXXXX)"
trap 'rm -rf "${tmp_dir}"' EXIT

render_web_service > "${tmp_dir}/${WEB_SERVICE}"
"${SUDO_PREFIX[@]}" install -m 0644 -o root -g root "${tmp_dir}/${WEB_SERVICE}" "/etc/systemd/system/${WEB_SERVICE}"

render_sudoers > "${tmp_dir}/weatherstation-web.sudoers"
"${SUDO_PREFIX[@]}" visudo -cf "${tmp_dir}/weatherstation-web.sudoers" >/dev/null
"${SUDO_PREFIX[@]}" install -m 0440 -o root -g root "${tmp_dir}/weatherstation-web.sudoers" /etc/sudoers.d/weatherstation-web

"${SUDO_PREFIX[@]}" systemctl daemon-reload
"${SUDO_PREFIX[@]}" systemctl enable --now "${WEB_SERVICE}"
echo "Enabled ${WEB_SERVICE} on http://127.0.0.1:${PORT}"

if [[ "${CONFIGURE_NGINX}" -eq 1 ]]; then
    if ! command -v nginx >/dev/null 2>&1; then
        echo "Installing nginx..."
        "${SUDO_PREFIX[@]}" apt-get update
        "${SUDO_PREFIX[@]}" apt-get install -y nginx
    fi

    PORTAL_DIR="/etc/nginx/weather-portal.d"
    WWW_DIR="/var/www/weather-portal"
    PORTAL_HELPER="/usr/local/sbin/update-weather-portal-index"

    "${SUDO_PREFIX[@]}" install -d -m 0755 -o root -g root "${PORTAL_DIR}" "${WWW_DIR}"
    "${SUDO_PREFIX[@]}" install -m 0755 -o root -g root "${SCRIPT_DIR}/update-portal-index.sh" "${PORTAL_HELPER}"
    "${SUDO_PREFIX[@]}" install -m 0644 -o root -g root "${SCRIPT_DIR}/weather-portal-nginx.conf" \
        /etc/nginx/sites-available/weather-portal
    "${SUDO_PREFIX[@]}" ln -sfn /etc/nginx/sites-available/weather-portal /etc/nginx/sites-enabled/weather-portal
    "${SUDO_PREFIX[@]}" rm -f /etc/nginx/sites-enabled/default

    render_nginx_dropin > "${tmp_dir}/feed.conf"
    "${SUDO_PREFIX[@]}" install -m 0644 -o root -g root "${tmp_dir}/feed.conf" "${PORTAL_DIR}/feed.conf"

    "${SUDO_PREFIX[@]}" "${PORTAL_HELPER}" --portal-dir "${PORTAL_DIR}" --www-dir "${WWW_DIR}"
    "${SUDO_PREFIX[@]}" nginx -t
    "${SUDO_PREFIX[@]}" systemctl enable nginx
    "${SUDO_PREFIX[@]}" systemctl reload-or-restart nginx

    HOSTNAME_SHORT="$(hostname -s 2>/dev/null || echo weather)"
    echo "Web UI available at http://${HOSTNAME_SHORT}.local/ (and http://${HOSTNAME_SHORT}.local/feed/)"

    if [[ -x /usr/local/sbin/wifi-connect ]] && [[ ! -x /usr/local/sbin/wifi-connect-wrapper ]]; then
        echo "Note: wifi-connect is installed without the nginx wrapper."
        echo "If weather_inky is installed, re-run its scripts/install-wifi-connect.sh so Button D pauses nginx cleanly."
    fi
fi

"${SUDO_PREFIX[@]}" systemctl status --no-pager "${WEB_SERVICE}"
