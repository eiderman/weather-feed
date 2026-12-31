# Raspberry Pi Deployment Guide

How to run `weatherstation publish` unattended on a **Raspberry Pi Zero 2 W** (512 MB RAM)—either writing straight to disk for an on-device display (like an Inky e-paper screen) or pushing to a public GitHub Pages repo.

## 1. OS & Hardware Notes

- **Use 64-bit Raspberry Pi OS Lite (`aarch64`, Bookworm or Trixie, Python 3.10–3.13+).** Prebuilt `pydantic-core` wheels exist for `manylinux_aarch64`, which spares a 512 MB board from trying to compile Rust in swap.
- **Be kind to the SD card:**
  - Leave `WEATHERSTATION_SOURCES__SNOTEL__DURATION=daily` at its default. Forty-plus years of daily SNOTEL history fits in ~15 MB; hourly history swells past 400 MB.
  - Every JSON write goes through a temp file, `fsync`, and `os.replace`, and a non-blocking `flock` lockfile stops slow runs from piling up.
  - Keep at least 512 MB of swap enabled during the first install.

## 2. Clone & Pick Your Sites

```bash
sudo apt-get update && sudo apt-get install -y git curl python3-venv
# Optional (faster installs): uv
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.local/bin/env

git clone https://github.com/eiderman/weather-feed.git ~/weather-feed
cd ~/weather-feed
```

Running **multiple locations**? Symlink just the configs you want into a dedicated directory so `sites/example.json` doesn't hitch a ride:

```bash
mkdir -p ~/weatherstation-data/sites
ln -sf ~/weather-feed/sites/old_blewett_pass.json ~/weatherstation-data/sites/old_blewett_pass.json
ln -sf ~/weather-feed/sites/seattle.json ~/weatherstation-data/sites/seattle.json
```

---

## 3. Pick a Deployment Mode

### Option A: Local-Only Install (Inky Pi / On-Device Renderer)

If the same Pi fetches the weather and draws it onto a Pimoroni Inky screen or serves it locally, skip Git entirely. No deploy key, no remote repo, no commit churn—just fresh, atomically replaced JSON waiting on disk whenever your renderer wakes up.

```bash
# Single site -> ~/weatherstation-data/weather.json
./deploy/install.sh \
  --local-only \
  --config "$HOME/weather-feed/sites/seattle.json" \
  --user-agent "(my-inky-pi, you@example.com)"

# Multi-site -> ~/weatherstation-data/weather/<slug>.json + index.json
./deploy/install.sh \
  --local-only \
  --config-dir "$HOME/weatherstation-data/sites" \
  --output-dir "$HOME/weatherstation-data/weather" \
  --user-agent "(my-inky-pi, you@example.com)"
```

`--local-only` omits `WEATHERSTATION_PUBLISH__GIT__*` from `deploy/.env` and wires the systemd service to `weatherstation publish --no-git`.

### Option B: Publish to Git (GitHub Pages / Static Clients)

To feed static web or mobile clients without running a server, publish into a dedicated public GitHub Pages repo. Data commits stay out of your source repo, `./weather.json` (or `./weather/index.json`) loads same-origin with zero CORS fuss, and `publish` only stages the files it wrote.

#### 1. Set up the Pages repo and SSH deploy key

1. Enable GitHub Pages on your public data repo (e.g. `<you>/weather-pages`) from the `main` branch root.
2. Generate a passphrase-free SSH deploy key on the Pi:
   ```bash
   ssh-keygen -t ed25519 -C "pi-weatherstation-deploy" -f ~/.ssh/weatherstation_deploy -N ""
   cat ~/.ssh/weatherstation_deploy.pub
   ```
3. Add that public key to the data repo under **Settings -> Deploy keys** with **Allow write access** checked.
4. Point SSH at the key in `~/.ssh/config`:
   ```sshconfig
   Host github.com
     HostName github.com
     User git
     IdentityFile ~/.ssh/weatherstation_deploy
     IdentitiesOnly yes
   ```
5. Clone the repo, set a bot identity, and turn on `core.fsync` so an untimely power cut doesn't leave a scrambled `.git` directory:
   ```bash
   git clone git@github.com:<you>/weather-pages.git ~/weather-pages
   git -C ~/weather-pages config user.name "WeatherStation Pi"
   git -C ~/weather-pages config user.email "weatherstation-bot@users.noreply.github.com"
   git -C ~/weather-pages config core.fsync all
   ```

#### 2. Run `deploy/install.sh`

```bash
# Single site -> ~/weather-pages/weather.json
./deploy/install.sh \
  --config "$HOME/weather-feed/sites/old_blewett_pass.json" \
  --git-repo-dir "$HOME/weather-pages" \
  --user-agent "(my-weatherstation, you@example.com)" \
  --bootstrap-snotel

# Multi-site -> ~/weather-pages/weather/<slug>.json + index.json (one commit per run)
./deploy/install.sh \
  --config-dir "$HOME/weatherstation-data/sites" \
  --git-repo-dir "$HOME/weather-pages" \
  --output-dir "$HOME/weather-pages/weather" \
  --user-agent "(my-weatherstation, you@example.com)" \
  --bootstrap-snotel
```

Handy `deploy/install.sh` flags (`--help` lists them all):
- `--dry-run` — print the planned commands, `deploy/.env`, and rendered systemd units without touching disk.
- `--cadence hourly|15min` — hourly by default, or every 15 minutes with `--skip-if-unchanged --heartbeat-minutes 60`.
- `--no-push` — commit locally without pushing.
- `--systemd system|user|none` — system units in `/etc/systemd/system` (default), rootless user units in `~/.config/systemd/user`, or no systemd at all.
- `--web-ui` (with optional `--web-port PORT`, `--no-nginx`) — also install the configuration web UI on `127.0.0.1:8082` and register `/feed/` in the shared `nginx` portal (`/etc/nginx/weather-portal.d/`).
- `--auto-update` — also install a daily `weatherstation-update.timer` that runs [`deploy/update.sh`](update.sh): `git pull --ff-only`, plus a reinstall when `pyproject.toml` changed. Changed systemd unit templates aren't applied automatically; the script warns, so re-run `install.sh`. (Cron users: run `deploy/update.sh` daily.)
- `--user USER` / `--group GROUP` / `--python BIN_OR_VER` — override the target account or Python interpreter.

---

## 4. Smoke Test & Verify `systemd`

```bash
cd ~/weather-feed
set -a && source deploy/.env && set +a

# Dry run (fetches live data without writing files or touching Git)
.venv/bin/weatherstation publish --dry-run

# Trigger a real run via systemd and read the logs
sudo systemctl start weatherstation-collect.service
journalctl -u weatherstation-collect.service -n 50 --no-pager
systemctl list-timers weatherstation-collect.timer
```

*(Prefer `cron`? See [deploy/crontab.example](crontab.example).)*

## 5. Web Configuration UI & Shared Nginx Portal (Optional)

Run the lightweight configuration web UI alongside the collector by passing `--web-ui` to `deploy/install.sh`, or install it standalone on an existing checkout:

```bash
./deploy/install-web-ui.sh
```

How it shares port 80 with `weather_inky`:
- The backend binds to `127.0.0.1:8082` (`weather_inky` uses `127.0.0.1:8081`) under its own `weatherstation-web.service` and `/etc/sudoers.d/weatherstation-web` (only allowing `systemctl start --no-block weatherstation-collect.service`).
- It registers `/etc/nginx/weather-portal.d/feed.conf` (`/feed/`) and runs `/usr/local/sbin/update-weather-portal-index`:
  - **Standalone:** `http://<host>.local/` redirects straight to `/feed/`.
  - **With `weather_inky`:** `http://<host>.local/` serves the shared portal index with cards for both `/feed/` and `/inky/`.
- Pass `--no-nginx` for localhost-only access, or `--port PORT` to change the backend port.

## 6. Forecast Verification Report (Optional)

When `WEATHERSTATION_PUBLISH__VERIFICATION_DB_PATH` is set in `deploy/.env`, every publish run quietly logs Open-Meteo and NWS forecasts alongside CWOP and SNOTEL ground truth in a local SQLite WAL file. It stays out of Git, and a broken disk write never blocks publishing. Check who has been lying less over the last 90 days:

```bash
~/weather-feed/.venv/bin/weatherstation verify \
  --db "$HOME/weatherstation-data/forecast_verification.sqlite" \
  --days 90
```

Add `--site <slug>` to slice a multi-site archive. See [deploy/VERIFICATION_LOG.md](VERIFICATION_LOG.md) for the schema, safe export, and SQL recipes.
