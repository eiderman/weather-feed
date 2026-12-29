# Raspberry Pi Deployment Guide

Concise setup guide for running the scheduled `weatherstation publish` collector on a **Raspberry Pi Zero 2 W** (512 MB RAM)—either **locally** for an on-device renderer (e.g. Inky e-paper display) or **publishing to a Git repo** (e.g. GitHub Pages).

## 1. OS & Hardware Notes

- **Use 64-bit Raspberry Pi OS Lite (`aarch64` / Bookworm or Trixie, Python 3.10–3.13+).** Prebuilt `pydantic-core` wheels are published for `manylinux_aarch64`, avoiding slow/OOM Rust builds on 512 MB RAM.
- **Keep SD writes and memory lean:**
  - Use `WEATHERSTATION_SOURCES__SNOTEL__DURATION=daily` (default) so the local SNOTEL historical SQLite database stays ~14–15 MB instead of ~420 MB for hourly history.
  - Snapshots are written atomically (`tempfile` + `fsync` + `os.replace`), and an exclusive non-blocking `flock` lockfile prevents overlapping runs.
  - Ensure at least 512 MB of swap is configured for initial Python package installs.

## 2. Clone & Prerequisites

```bash
sudo apt-get update && sudo apt-get install -y git curl python3-venv
# Optional (faster installs): install uv
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.local/bin/env

git clone https://github.com/eiderman/weatherstation.git ~/weatherstation
cd ~/weatherstation
```

If you want to publish **multiple locations** (e.g. Old Blewett Pass + Downtown Seattle) without picking up `sites/example.json`, create a directory containing symlinks to just the site configs you want:

```bash
mkdir -p ~/weatherstation-data/sites
ln -sf ~/weatherstation/sites/old_blewett_pass.json ~/weatherstation-data/sites/old_blewett_pass.json
ln -sf ~/weatherstation/sites/seattle.json ~/weatherstation-data/sites/seattle.json
```

---

## 3. Choose a Deployment Mode

### Option A: Local-Only Install (Inky Pi / On-Device Renderer, No Git)

Use `--local-only` when the Pi both fetches weather data and renders it locally (e.g. Pimoroni Inky Impression/pHAT, kiosk screen, or local web server). No Git repo or SSH key is needed, and every write is atomic so your renderer never reads a half-written file.

```bash
# Single site -> ~/weatherstation-data/weather.json
./deploy/install.sh \
  --local-only \
  --config "$HOME/weatherstation/sites/seattle.json" \
  --user-agent "(my-inky-pi, you@example.com)"

# Multi-site -> ~/weatherstation-data/weather/<slug>.json + index.json
./deploy/install.sh \
  --local-only \
  --config-dir "$HOME/weatherstation-data/sites" \
  --output-dir "$HOME/weatherstation-data/weather" \
  --user-agent "(my-inky-pi, you@example.com)"
```

What `--local-only` configures:
- Omits `WEATHERSTATION_PUBLISH__GIT__*` from `deploy/.env`.
- Sets systemd `ExecStart` to `weatherstation publish --no-git`.
- Writes snapshots locally to `WEATHERSTATION_PUBLISH__OUTPUT_PATH` (single site) or `WEATHERSTATION_PUBLISH__OUTPUT_DIR` (multi-site, plus `index.json`).

### Option B: Publish to a Git Repo (GitHub Pages / Static Clients)

Publish snapshots to a dedicated public GitHub Pages repository so thin web/mobile clients fetch static JSON same-origin with zero CORS issues and hourly data commits stay out of the source code repo.

#### 1. Prepare the Pages repo & SSH deploy key

1. Enable GitHub Pages on your public data repo (e.g. `<you>/weather-pages`) from the `main` branch root.
2. Generate an SSH deploy key on the Pi (no passphrase):
   ```bash
   ssh-keygen -t ed25519 -C "pi-weatherstation-deploy" -f ~/.ssh/weatherstation_deploy -N ""
   cat ~/.ssh/weatherstation_deploy.pub
   ```
3. Add the public key to the data repo under **Settings -> Deploy keys** with **Allow write access** checked.
4. Configure `~/.ssh/config` on the Pi:
   ```sshconfig
   Host github.com
     HostName github.com
     User git
     IdentityFile ~/.ssh/weatherstation_deploy
     IdentitiesOnly yes
   ```
5. Clone the data repo, set commit identity, and enable `core.fsync` to protect against SD-card corruption on power loss:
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
  --config "$HOME/weatherstation/sites/old_blewett_pass.json" \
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

Useful `deploy/install.sh` flags (run `./deploy/install.sh --help` for the full list):
- `--dry-run` — preview planned commands, `deploy/.env`, and rendered systemd units without making changes.
- `--cadence hourly|15min` — switch between hourly (default) and 15-minute (`--skip-if-unchanged --heartbeat-minutes 60`).
- `--no-push` — commit to the Git repo locally without pushing.
- `--systemd system|user|none` — install system units in `/etc/systemd/system` (default), rootless user units in `~/.config/systemd/user`, or skip systemd.
- `--user USER` / `--group GROUP` / `--python BIN_OR_VER` — override target account or Python binary.

---

## 4. Smoke Test & Verify `systemd`

```bash
cd ~/weatherstation
set -a && source deploy/.env && set +a

# Dry run (collects live data without writing files or touching Git)
.venv/bin/weatherstation publish --dry-run

# Trigger one real run via systemd and inspect logs
sudo systemctl start weatherstation-collect.service
journalctl -u weatherstation-collect.service -n 50 --no-pager
systemctl list-timers weatherstation-collect.timer
```

*(Prefer `cron` over `systemd`? See [deploy/crontab.example](crontab.example).)*

## 5. Forecast Verification Report (Optional)

When `WEATHERSTATION_PUBLISH__VERIFICATION_DB_PATH` is set in `deploy/.env`, each run appends issued Open-Meteo and NWS forecasts alongside CWOP/SNOTEL ground-truth observations into a Pi-local SQLite WAL database (excluded from Git; logging failures never block publishing). Inspect accuracy over the last 90 days:

```bash
~/weatherstation/.venv/bin/weatherstation verify \
  --db "$HOME/weatherstation-data/forecast_verification.sqlite" \
  --days 90
```

For multi-site archives, filter by site with `--site <slug>`. See [deploy/VERIFICATION_LOG.md](VERIFICATION_LOG.md) for the schema, safe export, and SQL queries.
