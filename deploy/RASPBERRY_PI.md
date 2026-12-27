# Raspberry Pi Zero 2 W Deployment Guide

Concise setup guide for running the hourly `weatherstation.publish` collector on a **Raspberry Pi Zero 2 W** (512 MB RAM) and publishing `weather.json` to a dedicated public GitHub Pages repository.

## 1. OS & Hardware Notes

- **Use 64-bit Raspberry Pi OS Lite (`aarch64` / Bookworm or newer).** Prebuilt `pydantic-core` wheels are published for `manylinux_aarch64`, avoiding slow/OOM Rust builds on 512 MB RAM.
- **Keep SD writes and memory lean:**
  - Use `SNOTEL_DURATION=daily` (default) so the local SNOTEL historical SQLite database stays ~14–15 MB instead of ~420 MB for hourly history.
  - The publisher writes `weather.json` atomically (`tmp` + `os.replace`) and uses an exclusive non-blocking `flock` lockfile to prevent overlapping runs.
  - Ensure at least 512 MB of swap is configured if installing Python packages for the first time.

## 2. Install `uv` and the Project

```bash
sudo apt-get update && sudo apt-get install -y git curl
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.local/bin/env

git clone https://github.com/<you>/WeatherStation.git ~/WeatherStation
cd ~/WeatherStation
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e .
```

## 3. Bootstrap the Local SNOTEL `DAILY` SQLite Database (One-Time)

This downloads ~46 years of daily Blewett Pass (`352:WA:SNTL`) history (~15 MB, ~20 seconds) so every published snapshot includes historical day-of-year snowpack medians and percentiles:

```bash
mkdir -p ~/weatherstation-data
~/WeatherStation/.venv/bin/python -c '
import asyncio
from snotel import replace_history, clean_outliers

async def main():
    db = "/home/pi/weatherstation-data/blewett_snotel_daily.sqlite"
    await replace_history(db_path=db, station_triplet="352:WA:SNTL", duration="DAILY", user_agent="(old-blewett-weatherstation, you@example.com)")
    await clean_outliers(db_path=db, station_triplet="352:WA:SNTL", duration="DAILY")

asyncio.run(main())
'
```

*(If you omit `SNOTEL_DB_PATH` in `deploy/.env`, the publisher still runs statelessly using live SNOTEL fetches without historical comparisons.)*

## 4. Dedicated Public GitHub Pages Repo & Deploy Key

Publish `weather.json` to a **separate public GitHub repository** that also serves the static web client on GitHub Pages (keeping hourly data commits out of the source code repo and making `./weather.json` same-origin with zero CORS issues):

1. Use the dedicated public repo `eiderman/blewett_weather` (`git@github.com:eiderman/blewett_weather.git`) with GitHub Pages enabled from the `main` branch root.
2. Generate an SSH deploy key on the Pi (no passphrase):
   ```bash
   ssh-keygen -t ed25519 -C "pi-weatherstation-deploy" -f ~/.ssh/weatherstation_deploy -N ""
   cat ~/.ssh/weatherstation_deploy.pub
   ```
3. Add the public key to the public Pages repo under **Settings -> Deploy keys** with **Allow write access** checked.
4. Configure `~/.ssh/config` on the Pi:
   ```sshconfig
   Host github-weather-pages
     HostName github.com
     User git
     IdentityFile ~/.ssh/weatherstation_deploy
     IdentitiesOnly yes
   ```
5. Clone the Pages repo and set commit identity:
   ```bash
   git clone git@github-weather-pages:eiderman/blewett_weather.git ~/blewett_weather
   git -C ~/blewett_weather config user.name "WeatherStation Pi"
   git -C ~/blewett_weather config user.email "weatherstation-bot@users.noreply.github.com"
   ```

## 5. Configure Environment & Smoke Test

```bash
cd ~/WeatherStation
cp deploy/.env.example deploy/.env
nano deploy/.env   # set real NWS_USER_AGENT and verify paths

# Dry run (collects live data without writing files or touching Git)
set -a && source deploy/.env && set +a
.venv/bin/python -m weatherstation.publish --dry-run

# First real write, commit, and push
.venv/bin/python -m weatherstation.publish --push
```

## 6. Enable the Hourly `systemd` Timer

Adjust `User=`, `Group=`, and `/home/pi/...` paths in `deploy/weatherstation-collect.service` if your Pi username is not `pi`, then install:

```bash
sudo cp ~/WeatherStation/deploy/weatherstation-collect.service /etc/systemd/system/
sudo cp ~/WeatherStation/deploy/weatherstation-collect.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now weatherstation-collect.timer
```

Check timer schedule and logs:

```bash
systemctl list-timers weatherstation-collect.timer
sudo systemctl start weatherstation-collect.service
journalctl -u weatherstation-collect.service -n 50 --no-pager
```

*(Prefer cron over `systemd`? See `deploy/crontab.example`.)*

## 7. Forecast Verification Report (Optional)

When `VERIFICATION_DB_PATH` is set in `deploy/.env`, each hourly run appends issued Open-Meteo and NWS forecasts alongside CWOP/SNOTEL ground-truth observations into a local append-only SQLite WAL database (zero indexes on the Pi, never committed to Git, and any logging error never blocks publishing `weather.json`). Inspect accuracy over the last 90 days at any time:

```bash
~/WeatherStation/.venv/bin/python -m weatherstation.verification_log \
  --db /home/pi/weatherstation-data/forecast_verification.sqlite --days 90
```

For the full SQLite schema, safe Pi export steps, workstation indexing, and ad-hoc SQL analysis queries, see [deploy/VERIFICATION_LOG.md](VERIFICATION_LOG.md).
