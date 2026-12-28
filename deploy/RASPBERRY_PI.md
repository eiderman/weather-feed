# Raspberry Pi Zero 2 W Deployment Guide

Concise setup guide for running the hourly `weatherstation.publish` collector on a **Raspberry Pi Zero 2 W** (512 MB RAM) and publishing `weather.json` to `eiderman/blewett_weather` (GitHub Pages).

## 1. OS & Hardware Notes

- **Use 64-bit Raspberry Pi OS Lite (`aarch64` / Bookworm or Trixie, Python 3.10–3.13+).** Prebuilt `pydantic-core` wheels are published for `manylinux_aarch64`, avoiding slow/OOM Rust builds on 512 MB RAM.
- **Keep SD writes and memory lean:**
  - Use `SNOTEL_DURATION=daily` (default) so the local SNOTEL historical SQLite database stays ~14–15 MB instead of ~420 MB for hourly history.
  - The publisher writes `weather.json` atomically (`tmp` + `os.replace`) and uses an exclusive non-blocking `flock` lockfile to prevent overlapping runs.
  - Ensure at least 512 MB of swap is configured if installing Python packages for the first time.

## 2. Quick Build & Install (`deploy/install.sh`)

```bash
sudo apt-get update && sudo apt-get install -y git curl python3-venv
# Optional (faster installs): install uv
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.local/bin/env

git clone https://github.com/eiderman/weatherstation.git ~/weatherstation
cd ~/weatherstation

# Preview what will be built and rendered for $USER (no changes made):
./deploy/install.sh --dry-run

# Build .venv (uses system Python, e.g. 3.13), generate deploy/.env,
# bootstrap the DAILY SNOTEL SQLite DB, and install + enable the hourly systemd timer:
./deploy/install.sh \
  --user-agent "(old-blewett-weatherstation, you@example.com)" \
  --bootstrap-snotel
```

Useful `deploy/install.sh` flags (run `./deploy/install.sh --help` for the full list):
- `--user USER` / `--group GROUP` — override target account (defaults to `$SUDO_USER` or `$USER`).
- `--python BIN_OR_VER` — pick a specific Python binary/version (defaults to system `python3` / `uv` default; never hardcodes 3.12).
- `--systemd system|user|none` — install system units in `/etc/systemd/system` (default), rootless user units in `~/.config/systemd/user`, or skip systemd.
- `--cadence hourly|15min` — switch between hourly (default) and 15-minute (`--skip-if-unchanged --heartbeat-minutes 60`).
- `--dev` — also install `pytest`.
- `--no-enable` / `--no-push` — install without enabling the timer or without `--push`.

## 3. Dedicated Public GitHub Pages Repo & Deploy Key

Publish `weather.json` to `eiderman/blewett_weather` (`git@github.com:eiderman/blewett_weather.git`), which also serves the static web client on GitHub Pages (keeping hourly data commits out of the source code repo and making `./weather.json` same-origin with zero CORS issues):

1. Enable GitHub Pages on `eiderman/blewett_weather` from the `main` branch root.
2. Generate an SSH deploy key on the Pi (no passphrase):
   ```bash
   ssh-keygen -t ed25519 -C "pi-weatherstation-deploy" -f ~/.ssh/weatherstation_deploy -N ""
   cat ~/.ssh/weatherstation_deploy.pub
   ```
3. Add the public key to `eiderman/blewett_weather` under **Settings -> Deploy keys** with **Allow write access** checked.
4. Configure `~/.ssh/config` on the Pi (if using a dedicated deploy key):
   ```sshconfig
   Host github.com
     HostName github.com
     User git
     IdentityFile ~/.ssh/weatherstation_deploy
     IdentitiesOnly yes
   ```
5. Clone the Pages repo, set commit identity, and enable `core.fsync` to protect against SD-card corruption on power loss:
   ```bash
   git clone git@github.com:eiderman/blewett_weather.git ~/blewett_weather
   git -C ~/blewett_weather config user.name "WeatherStation Pi"
   git -C ~/blewett_weather config user.email "weatherstation-bot@users.noreply.github.com"
   git -C ~/blewett_weather config core.fsync all
   ```

## 4. Smoke Test & Verify `systemd`

```bash
cd ~/weatherstation

# Dry run (collects live data without writing files or touching Git)
set -a && source deploy/.env && set +a
.venv/bin/python -m weatherstation.publish --dry-run

# First real write, commit, and push
.venv/bin/python -m weatherstation.publish --push

# Verify systemd timer & trigger an immediate run
systemctl list-timers weatherstation-collect.timer
sudo systemctl start weatherstation-collect.service
journalctl -u weatherstation-collect.service -n 50 --no-pager
```

*(If `systemctl start` fails with `result 'resources'`, run `journalctl -xeu weatherstation-collect.service` — this usually means `EnvironmentFile=` in the unit points to a missing path; re-run `./deploy/install.sh` to re-render the unit for your current user and checkout path.)*

*(Prefer cron over `systemd`? See `deploy/crontab.example`.)*

## 5. Forecast Verification Report (Optional)

When `VERIFICATION_DB_PATH` is set in `deploy/.env`, each hourly run appends issued Open-Meteo and NWS forecasts alongside CWOP/SNOTEL ground-truth observations into a local append-only SQLite WAL database (zero indexes on the Pi, never committed to Git, and any logging error never blocks publishing `weather.json`). Inspect accuracy over the last 90 days at any time:

```bash
~/weatherstation/.venv/bin/python -m weatherstation.verification_log \
  --db "$HOME/weatherstation-data/forecast_verification.sqlite" --days 90
```

For the full SQLite schema, safe Pi export steps, workstation indexing, and ad-hoc SQL analysis queries, see [deploy/VERIFICATION_LOG.md](VERIFICATION_LOG.md).
