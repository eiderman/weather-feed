#!/usr/bin/env bash
# Fast-forward the WeatherStation checkout and reinstall only when dependencies may have changed.
# Run by weatherstation-update.timer (or cron); safe to run by hand.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo-dir) REPO_DIR="$2"; shift 2 ;;
    --venv) VENV_DIR="$2"; shift 2 ;;
    -h|--help)
      echo "Usage: deploy/update.sh [--repo-dir DIR] [--venv DIR]"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done
VENV_DIR="${VENV_DIR:-${REPO_DIR}/.venv}"

old="$(git -C "${REPO_DIR}" rev-parse HEAD)"
git -C "${REPO_DIR}" pull --ff-only --quiet
new="$(git -C "${REPO_DIR}" rev-parse HEAD)"

if [[ "${old}" == "${new}" ]]; then
  echo "Already up to date (${new:0:12})."
  exit 0
fi
echo "Updated ${old:0:12} -> ${new:0:12}."

changed="$(git -C "${REPO_DIR}" diff --name-only "${old}" "${new}")"

if grep -qx 'pyproject.toml' <<<"${changed}"; then
  echo "pyproject.toml changed; reinstalling."
  if command -v uv >/dev/null 2>&1; then
    uv pip install --python "${VENV_DIR}/bin/python" -e "${REPO_DIR}"
  else
    "${VENV_DIR}/bin/pip" install -e "${REPO_DIR}"
  fi
fi

if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet weatherstation-web.service; then
  echo "Restarting weatherstation-web.service."
  if [[ "$(id -u)" -eq 0 ]]; then
    systemctl restart weatherstation-web.service || \
      echo "WARNING: failed to restart weatherstation-web.service." >&2
  else
    sudo -n "$(command -v systemctl)" restart weatherstation-web.service || \
      echo "WARNING: failed to restart weatherstation-web.service; re-run deploy/install-web-ui.sh to update sudoers." >&2
  fi
fi

if grep -qE '^deploy/(weatherstation-.*\.(service|timer)|weather-portal-.*\.conf|update-portal-index\.sh)$' <<<"${changed}"; then
  echo "WARNING: systemd/portal templates changed; re-run deploy/install.sh or deploy/install-web-ui.sh to apply them." >&2
fi
