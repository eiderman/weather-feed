"""Lightweight stdlib HTTP configuration UI for WeatherStation (`weather-feed`).

Designed to run standalone on localhost (`127.0.0.1:8082`) or behind the shared
nginx portal (`http://<host>.local/feed/`). Uses relative URLs (`./api/...`)
throughout so no path prefix configuration is required.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from pydantic import ValidationError

from .alerts import AlertThresholds
from .config import (
    CONFIG_DIR_ENV,
    CONFIG_PATH_ENV,
    ENV_PREFIX,
    WeatherStationConfig,
    load_config,
    slugify_site_id,
)
from .formatting import atomic_write_text, parse_utc
from .migrate import parse_dotenv_file

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8082
DEFAULT_ENV_FILE = Path("deploy/.env")
DEFAULT_COLLECT_SERVICE = "weatherstation-collect.service"
DEFAULT_COLLECT_TIMER = "weatherstation-collect.timer"
MAX_BODY_BYTES = 128 * 1024

MANAGED_ENV_KEYS: tuple[str, ...] = (
    CONFIG_PATH_ENV,
    CONFIG_DIR_ENV,
    "WEATHERSTATION_SOURCES__NWS__USER_AGENT",
    "WEATHERSTATION_SOURCES__SNOTEL__DB_PATH",
    "WEATHERSTATION_SOURCES__SNOTEL__DURATION",
    "WEATHERSTATION_SOURCES__ASTRONOMY__METEOR_CACHE_PATH",
    "WEATHERSTATION_PUBLISH__VERIFICATION_DB_PATH",
    "WEATHERSTATION_PUBLISH__OUTPUT_PATH",
    "WEATHERSTATION_PUBLISH__OUTPUT_DIR",
    "WEATHERSTATION_PUBLISH__GIT__REPO_DIR",
    "WEATHERSTATION_PUBLISH__GIT__REMOTE",
    "WEATHERSTATION_PUBLISH__GIT__BRANCH",
)

_SHELL_UNSAFE_RE = re.compile(r"[\s\"'\\$`!#&;()|<>?*~\[\]{}]")
_VALID_SNOTEL_DURATIONS = {"", "daily", "hourly"}
_PLACEHOLDER_UA_TOKEN = "you@example.com"


class WebConfigError(ValueError):
    """Raised when web UI config or env input fails validation."""


def trigger_collect_service(service_name: str, *, timeout: float = 15.0) -> tuple[bool, str]:
    """Start a systemd oneshot service asynchronously (`--no-block`)."""
    systemctl_bin = shutil.which("systemctl")
    if not systemctl_bin:
        return False, "systemctl not found"

    cmd = [systemctl_bin, "start", "--no-block", service_name]
    if os.geteuid() != 0:
        cmd = ["sudo", "-n", *cmd]

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)

    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        return False, detail
    return True, ""


def query_collector_status(
    service_name: str | None,
    timer_name: str | None,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Query systemd collector service and timer status (read-only, no sudo)."""
    info: dict[str, Any] = {
        "service_name": service_name,
        "timer_name": timer_name,
        "service_active_state": None,
        "service_sub_state": None,
        "service_result": None,
        "service_last_exit": None,
        "timer_status": None,
    }
    systemctl_bin = shutil.which("systemctl")
    if not systemctl_bin:
        return info

    if service_name:
        try:
            res = subprocess.run(
                [
                    systemctl_bin,
                    "show",
                    service_name,
                    "--property=ActiveState,SubState,Result,ExecMainExitTimestamp",
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            props: dict[str, str] = {}
            for line in res.stdout.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    props[k.strip()] = v.strip()
            info["service_active_state"] = props.get("ActiveState") or None
            info["service_sub_state"] = props.get("SubState") or None
            info["service_result"] = props.get("Result") or None
            info["service_last_exit"] = props.get("ExecMainExitTimestamp") or None
        except (OSError, subprocess.TimeoutExpired):
            pass

    if timer_name:
        try:
            res = subprocess.run(
                [systemctl_bin, "is-active", timer_name],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            info["timer_status"] = res.stdout.strip() or None
        except (OSError, subprocess.TimeoutExpired):
            pass

    return info


@dataclass
class WebContext:
    env_file: Path
    config_path: Path | None = None
    collect_service: str | None = DEFAULT_COLLECT_SERVICE
    collect_timer: str | None = DEFAULT_COLLECT_TIMER
    trigger_fn: Callable[[], tuple[bool, str]] | None = None
    service_status_fn: Callable[[], dict[str, Any]] | None = None
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

    def trigger_collect(self) -> tuple[bool, str]:
        if self.trigger_fn is not None:
            return self.trigger_fn()
        if not self.collect_service:
            return False, "Collector trigger disabled"
        return trigger_collect_service(self.collect_service)

    def collector_status(self) -> dict[str, Any]:
        if self.service_status_fn is not None:
            return self.service_status_fn()
        return query_collector_status(self.collect_service, self.collect_timer)


def read_env_file(env_file: Path) -> dict[str, str]:
    """Read key/value pairs from an `.env` file; returns `{}` if missing."""
    path = env_file.expanduser()
    if not path.is_file():
        return {}
    return parse_dotenv_file(path)


def _format_env_value(key: str, value: str) -> str:
    needs_quotes = (
        key == "WEATHERSTATION_SOURCES__NWS__USER_AGENT"
        or value == ""
        or _SHELL_UNSAFE_RE.search(value) is not None
    )
    if needs_quotes:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def write_env_file(env_file: Path, updates: dict[str, Any]) -> dict[str, str]:
    """Validate and atomically write managed `.env` keys while preserving unmanaged keys."""
    existing = read_env_file(env_file)
    merged: dict[str, str] = dict(existing)

    for key in MANAGED_ENV_KEYS:
        if key not in updates:
            continue
        raw_val = updates[key]
        if raw_val is None:
            merged.pop(key, None)
            continue
        if not isinstance(raw_val, (str, int, float)):
            raise WebConfigError(f"Invalid value type for {key}.")
        text = str(raw_val).strip()
        if "\r" in text or "\n" in text:
            raise WebConfigError(f"{key} must not contain newlines.")
        if key == "WEATHERSTATION_SOURCES__SNOTEL__DURATION":
            lowered = text.lower()
            if lowered not in _VALID_SNOTEL_DURATIONS:
                raise WebConfigError(
                    f"Invalid {key}: {text!r} (expected 'daily', 'hourly', or empty)."
                )
            text = lowered
        if text == "":
            merged.pop(key, None)
        else:
            merged[key] = text

    # Validate effective weatherstation env overrides if a config path can be resolved?
    # Individual managed keys are already validated above; full config validation happens
    # when saving sites and is surfaced in GET /api/config.
    lines: list[str] = [
        "# WeatherStation environment configuration (managed by web UI / deploy/install.sh).",
        "# Quotes ensure compatibility with both systemd EnvironmentFile and bash source.",
        "",
    ]
    for key in MANAGED_ENV_KEYS:
        if key in merged:
            lines.append(f"{key}={_format_env_value(key, merged[key])}")

    unmanaged = [k for k in sorted(merged.keys()) if k not in MANAGED_ENV_KEYS]
    if unmanaged:
        lines.append("")
        lines.append("# Preserved custom variables")
        for key in unmanaged:
            lines.append(f"{key}={_format_env_value(key, merged[key])}")

    content = "\n".join(lines) + "\n"
    atomic_write_text(env_file.expanduser(), content, mode=0o600)
    return merged


def _resolve_site_mode(ctx: WebContext, env: dict[str, str]) -> tuple[str, Path | None, list[str]]:
    """Return `(mode, base_path, site_files)` where mode is `'single'` or `'multi'`."""
    if ctx.config_path is not None:
        cfg_path = ctx.config_path.expanduser()
        return "single", cfg_path, [cfg_path.name]

    cfg_dir_raw = env.get(CONFIG_DIR_ENV, "").strip()
    if cfg_dir_raw:
        cfg_dir = Path(cfg_dir_raw).expanduser()
        files: list[str] = []
        if cfg_dir.is_dir():
            files = sorted(
                p.name
                for p in cfg_dir.iterdir()
                if p.is_file()
                and p.suffix.lower() == ".json"
                and not p.name.startswith(".")
                and p.name.lower() != "index.json"
            )
        return "multi", cfg_dir, files

    cfg_path_raw = env.get(CONFIG_PATH_ENV, "").strip()
    if cfg_path_raw:
        cfg_path = Path(cfg_path_raw).expanduser()
        return "single", cfg_path, [cfg_path.name]

    return "single", None, []


def _validate_site_filename(config_dir: Path, filename: str) -> Path:
    """Strictly validate a bare `*.json` filename inside `config_dir`."""
    cleaned = filename.strip()
    if (
        not cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or cleaned.startswith(".")
        or not cleaned.lower().endswith(".json")
        or cleaned.lower() == "index.json"
    ):
        raise WebConfigError(f"Invalid site filename: {filename!r}")
    resolved_dir = config_dir.resolve()
    target = (resolved_dir / cleaned).resolve()
    if target.parent != resolved_dir:
        raise WebConfigError(f"Site path escapes config directory: {filename!r}")
    return target


def _strip_empty_alerts(payload: dict[str, Any]) -> dict[str, Any]:
    """Omit blank/None alert overrides so AlertThresholds.for_latitude() stays effective."""
    cleaned = dict(payload)
    raw_alerts = cleaned.get("alerts")
    if isinstance(raw_alerts, dict):
        kept = {
            k: v
            for k, v in raw_alerts.items()
            if v is not None and not (isinstance(v, str) and v.strip() == "")
        }
        if kept:
            cleaned["alerts"] = kept
        else:
            cleaned.pop("alerts", None)
    elif raw_alerts is None:
        cleaned.pop("alerts", None)
    return cleaned


def _strip_empty_sections(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove null/empty optional keys before strict Pydantic validation."""
    cleaned = _strip_empty_alerts(payload)
    for section in ("sources", "conditions", "publish"):
        if cleaned.get(section) is None:
            cleaned.pop(section, None)
    return cleaned


def _validate_with_env(raw_payload: dict[str, Any], env: dict[str, str]) -> WeatherStationConfig:
    """Validate raw site JSON both standalone and merged with current WEATHERSTATION_* env."""
    try:
        cfg = WeatherStationConfig.model_validate(raw_payload)
    except ValidationError as exc:
        raise WebConfigError(str(exc)) from exc

    ws_env = {k: v for k, v in env.items() if k.startswith(ENV_PREFIX)}
    if ws_env:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", suffix=".json", delete=False
            ) as handle:
                tmp_path = Path(handle.name)
                json.dump(raw_payload, handle)
            load_config(tmp_path, env=ws_env)
        except (ValidationError, ValueError) as exc:
            raise WebConfigError(f"Invalid when combined with deploy/.env overrides: {exc}") from exc
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
    return cfg


def _alert_defaults_payload(latitude: float | None) -> dict[str, Any]:
    base = AlertThresholds()
    defaults = base.model_dump(mode="json")
    if latitude is not None:
        lat_derived = base.for_latitude(latitude)
        return {
            "base": defaults,
            "for_latitude": {
                "aurora_kp_min": lat_derived.aurora_kp_min,
                "aurora_prime_kp_min": lat_derived.aurora_prime_kp_min,
                "aurora_g_scale_min": lat_derived.aurora_g_scale_min,
                "aurora_prime_g_scale_min": lat_derived.aurora_prime_g_scale_min,
            },
        }
    return {"base": defaults, "for_latitude": None}


def _summarize_snapshot_file(path: Path, now_utc: datetime) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"path": str(path), "error": f"Unreadable JSON: {exc}"}
    if not isinstance(data, dict):
        return {"path": str(path), "error": "Snapshot JSON is not an object"}

    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    location = data.get("location") if isinstance(data.get("location"), dict) else {}
    gen_raw = meta.get("generated_at_utc") or data.get("generated_at_utc")
    gen_dt = parse_utc(gen_raw) if isinstance(gen_raw, str) else None
    age_minutes = (
        round(max(0.0, (now_utc - gen_dt).total_seconds() / 60.0), 1)
        if gen_dt is not None
        else None
    )

    source_statuses: dict[str, str] = {}
    raw_sources = data.get("sources") or data.get("source_status")
    if isinstance(raw_sources, dict):
        for name, detail in raw_sources.items():
            if isinstance(detail, dict) and isinstance(detail.get("status"), str):
                source_statuses[name] = detail["status"]
            elif isinstance(detail, str):
                source_statuses[name] = detail

    return {
        "path": str(path),
        "location": location.get("name") or meta.get("site_name") or path.stem,
        "generated_at_utc": gen_raw,
        "age_minutes": age_minutes,
        "sources": source_statuses,
        "error": None,
    }


def _build_status_payload(ctx: WebContext) -> dict[str, Any]:
    env = read_env_file(ctx.env_file)
    mode, base_path, site_files = _resolve_site_mode(ctx, env)
    collector = ctx.collector_status()
    now_utc = ctx.now_fn()
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    ua = env.get("WEATHERSTATION_SOURCES__NWS__USER_AGENT", "")
    ua_warning = (not ua) or (_PLACEHOLDER_UA_TOKEN in ua.lower())

    snapshots: list[dict[str, Any]] = []
    output_dir_raw = env.get("WEATHERSTATION_PUBLISH__OUTPUT_DIR", "").strip()
    output_path_raw = env.get("WEATHERSTATION_PUBLISH__OUTPUT_PATH", "").strip()

    if output_dir_raw:
        out_dir = Path(output_dir_raw).expanduser()
        index_path = out_dir / "index.json"
        if index_path.is_file():
            try:
                manifest = json.loads(index_path.read_text(encoding="utf-8"))
                if isinstance(manifest, dict) and isinstance(manifest.get("sites"), list):
                    for entry in manifest["sites"]:
                        if not isinstance(entry, dict):
                            continue
                        fname = entry.get("file")
                        if isinstance(fname, str):
                            summary = _summarize_snapshot_file(out_dir / fname, now_utc)
                            if summary is not None:
                                snapshots.append(summary)
            except (OSError, ValueError):
                pass
        if not snapshots and out_dir.is_dir():
            for p in sorted(out_dir.iterdir()):
                if p.is_file() and p.suffix.lower() == ".json" and p.name.lower() != "index.json":
                    summary = _summarize_snapshot_file(p, now_utc)
                    if summary is not None:
                        snapshots.append(summary)
    elif output_path_raw:
        summary = _summarize_snapshot_file(Path(output_path_raw).expanduser(), now_utc)
        if summary is not None:
            snapshots.append(summary)
    elif mode == "single" and base_path is not None and base_path.is_file():
        try:
            cfg = load_config(base_path, env=env)
            summary = _summarize_snapshot_file(cfg.publish.output_path.expanduser(), now_utc)
            if summary is not None:
                snapshots.append(summary)
        except Exception:
            pass

    return {
        "env_file": str(ctx.env_file.expanduser()),
        "env_exists": ctx.env_file.expanduser().is_file(),
        "mode": mode,
        "config_target": str(base_path) if base_path is not None else None,
        "site_files": site_files,
        "user_agent_warning": ua_warning,
        "collector": collector,
        "snapshots": snapshots,
    }


def _build_config_payload(ctx: WebContext, requested_site: str | None) -> dict[str, Any]:
    env = read_env_file(ctx.env_file)
    mode, base_path, site_files = _resolve_site_mode(ctx, env)
    managed_env = {k: env.get(k, "") for k in MANAGED_ENV_KEYS}
    unmanaged_keys = sorted(k for k in env.keys() if k not in MANAGED_ENV_KEYS)

    active_file: str | None = None
    active_path: Path | None = None
    raw_site: dict[str, Any] | None = None
    effective_site: dict[str, Any] | None = None
    config_error: str | None = None
    latitude: float | None = None

    if mode == "multi":
        if base_path is None:
            config_error = f"{CONFIG_DIR_ENV} is not set."
        elif requested_site:
            try:
                active_path = _validate_site_filename(base_path, requested_site)
                active_file = active_path.name
            except WebConfigError as exc:
                config_error = str(exc)
        elif site_files:
            active_file = site_files[0]
            active_path = base_path / active_file
    else:
        if base_path is not None:
            active_path = base_path
            active_file = base_path.name
        else:
            config_error = f"No site config path configured ({CONFIG_PATH_ENV} is unset)."

    if active_path is not None and config_error is None:
        if active_path.is_file():
            try:
                loaded = json.loads(active_path.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    raise ValueError("Site config JSON must be an object.")
                raw_site = loaded
                site_block = loaded.get("site")
                if isinstance(site_block, dict) and isinstance(site_block.get("latitude"), (int, float)):
                    latitude = float(site_block["latitude"])
                eff = load_config(active_path, env=env)
                effective_site = eff.model_dump(mode="json")
            except Exception as exc:
                config_error = str(exc)
        else:
            config_error = f"Site config file does not exist yet: {active_path}"

    return {
        "env_file": str(ctx.env_file.expanduser()),
        "env": managed_env,
        "unmanaged_env_keys": unmanaged_keys,
        "mode": mode,
        "config_target": str(base_path) if base_path is not None else None,
        "site_files": site_files,
        "active_site": active_file,
        "active_site_path": str(active_path) if active_path is not None else None,
        "site_config": raw_site,
        "effective_config": effective_site,
        "alert_defaults": _alert_defaults_payload(latitude),
        "config_error": config_error,
    }


def _save_site_config(
    ctx: WebContext,
    payload: dict[str, Any],
) -> tuple[Path, WeatherStationConfig, bool]:
    """Validate and atomically save site JSON. Returns `(path, config, collect_requested)`."""
    env = read_env_file(ctx.env_file)
    mode, base_path, _ = _resolve_site_mode(ctx, env)
    if base_path is None:
        raise WebConfigError(
            f"No site config path configured. Set {CONFIG_PATH_ENV} or {CONFIG_DIR_ENV} first."
        )

    raw_config = payload.get("config")
    if not isinstance(raw_config, dict):
        raise WebConfigError("Request must contain a 'config' JSON object.")

    collect_requested = bool(payload.get("collect", False))
    create_new = bool(payload.get("create", False))
    site_file = payload.get("site_file")

    cleaned = _strip_empty_sections(raw_config)
    validated = _validate_with_env(cleaned, env)

    if mode == "multi":
        base_path.mkdir(parents=True, exist_ok=True)
        if create_new:
            slug = validated.site.slug
            target = _validate_site_filename(base_path, f"{slug}.json")
            if target.exists():
                raise WebConfigError(f"Site config '{target.name}' already exists.")
        else:
            if not isinstance(site_file, str) or not site_file.strip():
                raise WebConfigError("Multi-site save requires 'site_file'.")
            target = _validate_site_filename(base_path, site_file)
    else:
        target = base_path

    rendered = json.dumps(cleaned, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(target, rendered, mode=0o644)
    return target, validated, collect_requested


_INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>weather-feed Settings</title>
<style>
  :root {
    --bg: #f4f2ec;
    --card: #ffffff;
    --ink: #1a1f24;
    --muted: #5a646e;
    --border: #d8d3c8;
    --accent: #1d4e89;
    --accent-hover: #163c6a;
    --ok-bg: #e6f4ea;
    --ok-ink: #1e5631;
    --err-bg: #fce8e6;
    --err-ink: #9c1f1a;
    --warn-bg: #fef7e0;
    --warn-ink: #7a5200;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 20px 14px 48px;
    font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    background: var(--bg);
    color: var(--ink);
    line-height: 1.45;
  }
  main { max-width: 900px; margin: 0 auto; }
  header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: baseline;
    gap: 8px;
    margin-bottom: 16px;
  }
  h1 { margin: 0; font-size: 1.45rem; letter-spacing: -0.01em; }
  h2 { margin: 0 0 12px; font-size: 1.1rem; }
  h3 { margin: 14px 0 8px; font-size: 0.95rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.03em; }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px 18px;
    margin-bottom: 16px;
  }
  .badge {
    display: inline-block;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 600;
    background: var(--border);
    color: var(--ink);
  }
  .badge.ok { background: var(--ok-bg); color: var(--ok-ink); }
  .badge.warn { background: var(--warn-bg); color: var(--warn-ink); }
  .badge.err { background: var(--err-bg); color: var(--err-ink); }
  .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
    gap: 10px 14px;
  }
  label {
    display: flex;
    flex-direction: column;
    font-size: 0.85rem;
    color: var(--muted);
    gap: 3px;
  }
  label.inline {
    flex-direction: row;
    align-items: center;
    gap: 6px;
    color: var(--ink);
    padding-top: 18px;
  }
  input, select, textarea {
    font: inherit;
    font-size: 0.92rem;
    color: var(--ink);
    background: #fff;
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 8px;
  }
  input:focus, select:focus { outline: 2px solid var(--accent); outline-offset: 1px; }
  button {
    font: inherit;
    font-size: 0.9rem;
    font-weight: 600;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: #fff;
    color: var(--ink);
    padding: 7px 14px;
    cursor: pointer;
  }
  button.primary {
    background: var(--accent);
    border-color: var(--accent);
    color: #fff;
  }
  button.primary:hover { background: var(--accent-hover); }
  button:disabled { opacity: 0.6; cursor: wait; }
  .muted { color: var(--muted); font-size: 0.85rem; }
  .msg {
    margin-top: 10px;
    padding: 8px 10px;
    border-radius: 6px;
    font-size: 0.88rem;
    display: none;
  }
  .msg.ok { display: block; background: var(--ok-bg); color: var(--ok-ink); }
  .msg.err { display: block; background: var(--err-bg); color: var(--err-ink); }
  .snap-item {
    border-top: 1px solid var(--border);
    padding-top: 8px;
    margin-top: 8px;
  }
  .sources { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 4px; }
  details { margin-top: 14px; border-top: 1px solid var(--border); padding-top: 10px; }
  summary { cursor: pointer; font-weight: 600; font-size: 0.92rem; color: var(--accent); }
  .actions { margin-top: 14px; display: flex; flex-wrap: wrap; gap: 8px; }
</style>
</head>
<body>
<main>
  <header>
    <div>
      <h1>weather-feed Settings</h1>
      <div class="muted" id="subtitle">Loading configuration...</div>
    </div>
    <div class="row">
      <span class="badge" id="timer-badge">timer: ?</span>
      <span class="badge" id="service-badge">service: ?</span>
    </div>
  </header>

  <section class="card">
    <div class="row" style="justify-content: space-between;">
      <h2 style="margin: 0;">Status &amp; Latest Snapshot</h2>
      <div class="row">
        <button type="button" id="btn-refresh">Refresh Status</button>
        <button type="button" class="primary" id="btn-collect">Run Collection Now</button>
      </div>
    </div>
    <div class="muted" id="collector-detail" style="margin-top: 8px;"></div>
    <div id="ua-warning" class="msg err" style="display: none;">
      NWS User-Agent is missing or still uses the placeholder <code>you@example.com</code>. Set a real contact string in Environment below.
    </div>
    <div id="snapshots"></div>
    <div id="status-msg" class="msg"></div>
  </section>

  <section class="card">
    <div class="row" style="justify-content: space-between; margin-bottom: 10px;">
      <h2 style="margin: 0;">Site Configuration</h2>
      <div class="row" id="site-selector-wrap" style="display: none;">
        <select id="site-select" aria-label="Select site"></select>
        <button type="button" id="btn-new-site">+ New Site</button>
      </div>
    </div>
    <div class="muted" id="site-path-label"></div>
    <div id="site-error" class="msg err" style="display: none;"></div>

    <form id="site-form">
      <h3>Location</h3>
      <div class="grid">
        <label>Name *<input id="site_name" required></label>
        <label>Site ID / Slug (optional)<input id="site_id" placeholder="auto from name"></label>
        <label>Latitude *<input id="site_latitude" type="number" step="any" min="-90" max="90" required></label>
        <label>Longitude *<input id="site_longitude" type="number" step="any" min="-180" max="180" required></label>
        <label>Timezone (IANA) *<input id="site_timezone" placeholder="America/Los_Angeles" required></label>
        <label>Elevation (m)<input id="site_elevation_m" type="number" step="1"></label>
      </div>

      <h3>Sources</h3>
      <div class="grid">
        <label>HTTP Timeout (s)<input id="src_timeout" type="number" step="any" min="1"></label>
        <label>User-Agent Override (optional)<input id="src_user_agent" placeholder="uses .env if blank"></label>
        <label class="inline"><input id="om_enabled" type="checkbox"> Open-Meteo enabled</label>
        <label class="inline"><input id="om_aq" type="checkbox"> Air quality enabled</label>
        <label>Forecast Days<input id="om_forecast_days" type="number" step="1" min="1"></label>
        <label>Past Days<input id="om_past_days" type="number" step="1" min="0"></label>
        <label>Hourly Hours<input id="om_hourly_hours" type="number" step="1" min="1"></label>
        <label>Air Quality Hours<input id="om_aq_hours" type="number" step="1" min="1"></label>
      </div>

      <h3>NOAA / NWS &amp; CWOP</h3>
      <div class="grid">
        <label>NWS Mode
          <select id="nws_enabled">
            <option value="">Auto (when zones set)</option>
            <option value="true">Enabled (auto-discover zone)</option>
            <option value="false">Disabled</option>
          </select>
        </label>
        <label>Alert Zones (comma-separated)<input id="nws_alert_zones" placeholder="WAZ522, WAZ048"></label>
        <label>Snow Zones (comma-separated)<input id="nws_snow_zones" placeholder="WAZ522, WAZ048"></label>
        <label>Snow Level Threshold (m)<input id="nws_snow_level" type="number" step="1"></label>
        <label>CWOP Station ID<input id="cwop_station" placeholder="GW3895"></label>
        <label>MADIS Station ID<input id="cwop_madis" placeholder="G3895"></label>
        <label>CWOP Stale After (min)<input id="cwop_stale" type="number" step="any"></label>
      </div>

      <h3>SNOTEL &amp; Astronomy</h3>
      <div class="grid">
        <label>SNOTEL Triplet<input id="snotel_triplet" placeholder="352:WA:SNTL"></label>
        <label>SNOTEL Duration
          <select id="snotel_duration">
            <option value="daily">daily</option>
            <option value="hourly">hourly</option>
          </select>
        </label>
        <label class="inline"><input id="snotel_update_db" type="checkbox"> Auto-update SNOTEL DB</label>
        <label>SNOTEL Temp Max Age (min)<input id="snotel_max_age" type="number" step="any"></label>
        <label class="inline"><input id="astro_enabled" type="checkbox"> Astronomy enabled</label>
        <label class="inline"><input id="astro_aurora" type="checkbox"> Aurora enabled</label>
        <label class="inline"><input id="astro_ovation" type="checkbox"> Include OVATION</label>
        <label class="inline"><input id="astro_solar_wind" type="checkbox"> Include Solar Wind</label>
      </div>

      <h3>Conditions &amp; Publish Policy</h3>
      <div class="grid">
        <label>Winter Rain Temp (°C)<input id="cond_winter_rain" type="number" step="any"></label>
        <label>Cadence (min)<input id="pub_cadence" type="number" step="1" min="1"></label>
        <label>Heartbeat (min)<input id="pub_heartbeat" type="number" step="1" min="1"></label>
        <label class="inline"><input id="pub_skip_unchanged" type="checkbox"> Skip if unchanged</label>
        <label class="inline"><input id="pub_use_prev" type="checkbox"> Use existing as previous</label>
      </div>

      <details id="alerts-details">
        <summary>Alert Threshold Overrides (blank = default / latitude-derived)</summary>
        <div class="grid" id="alerts-grid" style="margin-top: 10px;"></div>
      </details>

      <div class="actions">
        <button type="submit" class="primary" id="btn-save-site">Save Site Config</button>
        <button type="button" id="btn-save-and-collect">Save &amp; Collect Now</button>
      </div>
      <div id="site-msg" class="msg"></div>
    </form>
  </section>

  <section class="card">
    <h2>Environment &amp; Deployment (<code>deploy/.env</code>)</h2>
    <div class="muted" id="env-path-label"></div>
    <form id="env-form" style="margin-top: 10px;">
      <div class="grid">
        <label>Single Site Config Path<input id="env_WEATHERSTATION_CONFIG_PATH"></label>
        <label>Multi-Site Config Dir<input id="env_WEATHERSTATION_CONFIG_DIR"></label>
        <label style="grid-column: span 2;">NWS User-Agent<input id="env_WEATHERSTATION_SOURCES__NWS__USER_AGENT" placeholder="(my-weatherstation, you@example.com)"></label>
        <label>Output File Path (single)<input id="env_WEATHERSTATION_PUBLISH__OUTPUT_PATH"></label>
        <label>Output Directory (multi)<input id="env_WEATHERSTATION_PUBLISH__OUTPUT_DIR"></label>
        <label>SNOTEL SQLite DB Path<input id="env_WEATHERSTATION_SOURCES__SNOTEL__DB_PATH"></label>
        <label>SNOTEL Duration
          <select id="env_WEATHERSTATION_SOURCES__SNOTEL__DURATION">
            <option value="">(default)</option>
            <option value="daily">daily</option>
            <option value="hourly">hourly</option>
          </select>
        </label>
        <label>Meteor Cache Path<input id="env_WEATHERSTATION_SOURCES__ASTRONOMY__METEOR_CACHE_PATH"></label>
        <label>Verification DB Path<input id="env_WEATHERSTATION_PUBLISH__VERIFICATION_DB_PATH"></label>
        <label>Git Repo Dir (optional)<input id="env_WEATHERSTATION_PUBLISH__GIT__REPO_DIR"></label>
        <label>Git Remote<input id="env_WEATHERSTATION_PUBLISH__GIT__REMOTE" placeholder="origin"></label>
        <label>Git Branch<input id="env_WEATHERSTATION_PUBLISH__GIT__BRANCH" placeholder="main"></label>
      </div>
      <div class="muted" id="unmanaged-env-note" style="margin-top: 8px;"></div>
      <div class="actions">
        <button type="submit" class="primary" id="btn-save-env">Save Environment</button>
      </div>
      <div id="env-msg" class="msg"></div>
    </form>
  </section>
</main>

<script>
(function() {
  const ENV_KEYS = [
    "WEATHERSTATION_CONFIG_PATH",
    "WEATHERSTATION_CONFIG_DIR",
    "WEATHERSTATION_SOURCES__NWS__USER_AGENT",
    "WEATHERSTATION_SOURCES__SNOTEL__DB_PATH",
    "WEATHERSTATION_SOURCES__SNOTEL__DURATION",
    "WEATHERSTATION_SOURCES__ASTRONOMY__METEOR_CACHE_PATH",
    "WEATHERSTATION_PUBLISH__VERIFICATION_DB_PATH",
    "WEATHERSTATION_PUBLISH__OUTPUT_PATH",
    "WEATHERSTATION_PUBLISH__OUTPUT_DIR",
    "WEATHERSTATION_PUBLISH__GIT__REPO_DIR",
    "WEATHERSTATION_PUBLISH__GIT__REMOTE",
    "WEATHERSTATION_PUBLISH__GIT__BRANCH",
  ];

  const ALERT_FIELDS = [
    ["aurora_lookahead_nights", "Aurora lookahead (nights)"],
    ["meteor_lookahead_nights", "Meteor lookahead (nights)"],
    ["aurora_kp_min", "Aurora Kp min"],
    ["aurora_prime_kp_min", "Aurora prime Kp min"],
    ["aurora_g_scale_min", "Aurora G-scale min"],
    ["aurora_prime_g_scale_min", "Aurora prime G-scale min"],
    ["aurora_bz_max_nt", "Aurora Bz max (nT)"],
    ["aurora_prime_bz_max_nt", "Aurora prime Bz max (nT)"],
    ["aurora_max_cloud_cover_pct", "Aurora max cloud (%)"],
    ["aurora_prime_max_cloud_cover_pct", "Aurora prime max cloud (%)"],
    ["aurora_prime_max_moon_pct", "Aurora prime max moon (%)"],
    ["aurora_ovation_overhead_min", "OVATION overhead min (%)"],
    ["aurora_ovation_north_min", "OVATION north min (%)"],
    ["aurora_ovation_gate_min", "OVATION gate min (%)"],
    ["aurora_prime_ovation_overhead_min", "OVATION prime overhead (%)"],
    ["aurora_prime_ovation_north_min", "OVATION prime north (%)"],
    ["aurora_realtime_max_age_minutes", "Aurora max age (min)"],
    ["meteor_min_zhr", "Meteor min ZHR"],
    ["meteor_prime_min_zhr", "Meteor prime ZHR"],
    ["meteor_max_cloud_cover_pct", "Meteor max cloud (%)"],
    ["meteor_prime_max_cloud_cover_pct", "Meteor prime cloud (%)"],
    ["meteor_max_moon_pct", "Meteor max moon (%)"],
    ["meteor_prime_max_moon_pct", "Meteor prime moon (%)"],
    ["heat_apparent_temp_c", "Heat apparent temp (°C)"],
    ["heat_temp_with_uv_c", "Heat temp w/ UV (°C)"],
    ["heat_uv_index_min", "Heat UV min"],
    ["heat_watch_apparent_temp_c", "Heat watch apparent (°C)"],
    ["heat_watch_temp_with_uv_c", "Heat watch temp w/ UV (°C)"],
    ["heat_watch_uv_index_min", "Heat watch UV min"],
    ["aq_us_aqi_min", "AQ US AQI min"],
    ["aq_pm2_5_min_ugm3", "AQ PM2.5 min (µg/m³)"],
    ["aq_watch_us_aqi_min", "AQ watch AQI min"],
    ["aq_watch_pm2_5_min_ugm3", "AQ watch PM2.5 min"],
    ["wind_gust_info_mps", "Wind gust info (m/s)"],
    ["wind_gust_advisory_mps", "Wind gust advisory (m/s)"],
    ["wind_gust_warning_mps", "Wind gust warning (m/s)"],
    ["wind_gust_lookahead_hours", "Wind lookahead (h)"],
  ];

  let currentMode = "single";
  let currentSiteFile = null;
  let creatingNew = false;

  const $ = (id) => document.getElementById(id);

  function showMsg(id, text, ok) {
    const el = $(id);
    el.textContent = text;
    el.className = "msg " + (ok ? "ok" : "err");
    el.style.display = "block";
  }

  function clearMsg(id) {
    const el = $(id);
    el.style.display = "none";
    el.textContent = "";
  }

  function setBadge(el, label, status) {
    el.textContent = label;
    let cls = "badge";
    if (status === "active" || status === "ok" || status === "success") cls += " ok";
    else if (status === "failed" || status === "offline" || status === "error") cls += " err";
    else if (status) cls += " warn";
    el.className = cls;
  }

  function buildAlertGrid() {
    const grid = $("alerts-grid");
    grid.innerHTML = "";
    for (const [key, label] of ALERT_FIELDS) {
      const lbl = document.createElement("label");
      lbl.textContent = label;
      const inp = document.createElement("input");
      inp.id = "alert_" + key;
      inp.type = "number";
      inp.step = "any";
      lbl.appendChild(inp);
      grid.appendChild(lbl);
    }
  }

  function numOrNull(id) {
    const v = $(id).value.trim();
    if (!v) return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : v;
  }

  function intOrNull(id) {
    const v = $(id).value.trim();
    if (!v) return null;
    const n = parseInt(v, 10);
    return Number.isFinite(n) ? n : v;
  }

  function strOrNull(id) {
    const v = $(id).value.trim();
    return v ? v : null;
  }

  function listFromCsv(id) {
    const v = $(id).value.trim();
    if (!v) return [];
    return v.split(",").map((s) => s.trim().toUpperCase()).filter(Boolean);
  }

  async function loadStatus() {
    try {
      const res = await fetch("./api/status");
      const data = await res.json();
      const col = data.collector || {};
      setBadge($("timer-badge"), "timer: " + (col.timer_status || "unknown"), col.timer_status);
      const svcState = col.service_active_state || "unknown";
      setBadge($("service-badge"), "collector: " + svcState, col.service_result === "success" ? "ok" : svcState);
      const parts = [];
      if (col.service_result) parts.push("last result: " + col.service_result);
      if (col.service_last_exit) parts.push("last run: " + col.service_last_exit);
      parts.push("mode: " + data.mode);
      $("collector-detail").textContent = parts.join(" · ");
      $("subtitle").textContent = data.config_target || data.env_file;
      $("ua-warning").style.display = data.user_agent_warning ? "block" : "none";

      const snapBox = $("snapshots");
      snapBox.innerHTML = "";
      if (!data.snapshots || data.snapshots.length === 0) {
        const p = document.createElement("div");
        p.className = "muted";
        p.style.marginTop = "8px";
        p.textContent = "No on-disk snapshot found yet.";
        snapBox.appendChild(p);
      } else {
        for (const s of data.snapshots) {
          const item = document.createElement("div");
          item.className = "snap-item";
          if (s.error) {
            item.textContent = s.path + ": " + s.error;
          } else {
            const title = document.createElement("div");
            const ageTxt = s.age_minutes != null ? " (" + s.age_minutes + " min ago)" : "";
            title.innerHTML = "";
            const strong = document.createElement("strong");
            strong.textContent = s.location;
            title.appendChild(strong);
            const meta = document.createElement("span");
            meta.className = "muted";
            meta.textContent = " · " + (s.generated_at_utc || "unknown time") + ageTxt;
            title.appendChild(meta);
            item.appendChild(title);

            const srcRow = document.createElement("div");
            srcRow.className = "sources";
            for (const [name, st] of Object.entries(s.sources || {})) {
              const b = document.createElement("span");
              setBadge(b, name + ": " + st, st);
              srcRow.appendChild(b);
            }
            item.appendChild(srcRow);
          }
          snapBox.appendChild(item);
        }
      }
    } catch (err) {
      showMsg("status-msg", "Failed to load status: " + err, false);
    }
  }

  function populateSiteForm(raw, alertDefaults) {
    const cfg = raw || {};
    const site = cfg.site || {};
    const src = cfg.sources || {};
    const om = src.open_meteo || {};
    const nws = src.nws || {};
    const cwop = src.cwop || {};
    const snotel = src.snotel || {};
    const astro = src.astronomy || {};
    const cond = cfg.conditions || {};
    const pub = cfg.publish || {};
    const alerts = cfg.alerts || {};

    $("site_name").value = site.name || "";
    $("site_id").value = site.id || "";
    $("site_latitude").value = site.latitude != null ? site.latitude : "";
    $("site_longitude").value = site.longitude != null ? site.longitude : "";
    $("site_timezone").value = site.timezone || "";
    $("site_elevation_m").value = site.elevation_m != null ? site.elevation_m : "";

    $("src_timeout").value = src.timeout_seconds != null ? src.timeout_seconds : "";
    $("src_user_agent").value = src.user_agent || "";
    $("om_enabled").checked = om.enabled !== false;
    $("om_aq").checked = om.air_quality !== false;
    $("om_forecast_days").value = om.forecast_days != null ? om.forecast_days : "";
    $("om_past_days").value = om.past_days != null ? om.past_days : "";
    $("om_hourly_hours").value = om.hourly_hours != null ? om.hourly_hours : "";
    $("om_aq_hours").value = om.air_quality_hours != null ? om.air_quality_hours : "";

    $("nws_enabled").value = nws.enabled === true ? "true" : (nws.enabled === false ? "false" : "");
    $("nws_alert_zones").value = (nws.alert_zones || []).join(", ");
    $("nws_snow_zones").value = (nws.snow_zones || []).join(", ");
    $("nws_snow_level").value = nws.snow_level_threshold_m != null ? nws.snow_level_threshold_m : "";

    $("cwop_station").value = cwop.station_id || "";
    $("cwop_madis").value = cwop.madis_station_id || "";
    $("cwop_stale").value = cwop.stale_after_minutes != null ? cwop.stale_after_minutes : "";

    $("snotel_triplet").value = snotel.triplet || "";
    $("snotel_duration").value = snotel.duration || "daily";
    $("snotel_update_db").checked = Boolean(snotel.update_db);
    $("snotel_max_age").value = snotel.temp_max_age_minutes != null ? snotel.temp_max_age_minutes : "";

    $("astro_enabled").checked = astro.enabled !== false;
    $("astro_aurora").checked = astro.aurora !== false;
    $("astro_ovation").checked = astro.include_ovation !== false;
    $("astro_solar_wind").checked = astro.include_solar_wind !== false;

    $("cond_winter_rain").value = cond.winter_rain_temp_c != null ? cond.winter_rain_temp_c : "";
    $("pub_cadence").value = pub.cadence_minutes != null ? pub.cadence_minutes : "";
    $("pub_heartbeat").value = pub.heartbeat_minutes != null ? pub.heartbeat_minutes : "";
    $("pub_skip_unchanged").checked = Boolean(pub.skip_if_unchanged);
    $("pub_use_prev").checked = pub.use_existing_as_previous !== false;

    const baseDefaults = (alertDefaults && alertDefaults.base) || {};
    const latDefaults = (alertDefaults && alertDefaults.for_latitude) || {};
    for (const [key] of ALERT_FIELDS) {
      const inp = $("alert_" + key);
      inp.value = alerts[key] != null ? alerts[key] : "";
      if (latDefaults[key] != null) {
        inp.placeholder = "auto: " + latDefaults[key];
      } else if (baseDefaults[key] != null) {
        inp.placeholder = String(baseDefaults[key]);
      }
    }
  }

  function readSiteForm() {
    const site = {
      name: $("site_name").value.trim(),
      latitude: Number($("site_latitude").value),
      longitude: Number($("site_longitude").value),
      timezone: $("site_timezone").value.trim(),
    };
    const siteId = strOrNull("site_id");
    if (siteId) site.id = siteId;
    const elev = intOrNull("site_elevation_m");
    if (elev != null) site.elevation_m = elev;

    const om = {
      enabled: $("om_enabled").checked,
      air_quality: $("om_aq").checked,
    };
    for (const [field, id] of [
      ["forecast_days", "om_forecast_days"],
      ["past_days", "om_past_days"],
      ["hourly_hours", "om_hourly_hours"],
      ["air_quality_hours", "om_aq_hours"],
    ]) {
      const v = intOrNull(id);
      if (v != null) om[field] = v;
    }

    const nws = {
      alert_zones: listFromCsv("nws_alert_zones"),
      snow_zones: listFromCsv("nws_snow_zones"),
    };
    const nwsMode = $("nws_enabled").value;
    if (nwsMode === "true") nws.enabled = true;
    else if (nwsMode === "false") nws.enabled = false;
    const snowLvl = intOrNull("nws_snow_level");
    if (snowLvl != null) nws.snow_level_threshold_m = snowLvl;

    const cwop = {};
    if (strOrNull("cwop_station")) cwop.station_id = strOrNull("cwop_station");
    if (strOrNull("cwop_madis")) cwop.madis_station_id = strOrNull("cwop_madis");
    if (numOrNull("cwop_stale") != null) cwop.stale_after_minutes = numOrNull("cwop_stale");

    const snotel = {
      duration: $("snotel_duration").value || "daily",
      update_db: $("snotel_update_db").checked,
    };
    if (strOrNull("snotel_triplet")) snotel.triplet = strOrNull("snotel_triplet");
    if (numOrNull("snotel_max_age") != null) snotel.temp_max_age_minutes = numOrNull("snotel_max_age");

    const astro = {
      enabled: $("astro_enabled").checked,
      aurora: $("astro_aurora").checked,
      include_ovation: $("astro_ovation").checked,
      include_solar_wind: $("astro_solar_wind").checked,
    };

    const sources = { open_meteo: om, nws, cwop, snotel, astronomy: astro };
    if (numOrNull("src_timeout") != null) sources.timeout_seconds = numOrNull("src_timeout");
    if (strOrNull("src_user_agent")) sources.user_agent = strOrNull("src_user_agent");

    const cfg = { site, sources };
    const wr = numOrNull("cond_winter_rain");
    if (wr != null) cfg.conditions = { winter_rain_temp_c: wr };

    const pub = {
      skip_if_unchanged: $("pub_skip_unchanged").checked,
      use_existing_as_previous: $("pub_use_prev").checked,
    };
    if (intOrNull("pub_cadence") != null) pub.cadence_minutes = intOrNull("pub_cadence");
    if (intOrNull("pub_heartbeat") != null) pub.heartbeat_minutes = intOrNull("pub_heartbeat");
    cfg.publish = pub;

    const alerts = {};
    for (const [key] of ALERT_FIELDS) {
      const v = numOrNull("alert_" + key);
      if (v != null) alerts[key] = v;
    }
    if (Object.keys(alerts).length > 0) cfg.alerts = alerts;
    return cfg;
  }

  async function loadConfig(siteFile) {
    try {
      const url = siteFile ? "./api/config?site=" + encodeURIComponent(siteFile) : "./api/config";
      const res = await fetch(url);
      const data = await res.json();
      currentMode = data.mode;
      currentSiteFile = data.active_site;
      creatingNew = false;

      $("env-path-label").textContent = "File: " + data.env_file;
      for (const key of ENV_KEYS) {
        const el = $("env_" + key);
        if (el) el.value = (data.env && data.env[key]) || "";
      }
      const unm = data.unmanaged_env_keys || [];
      $("unmanaged-env-note").textContent = unm.length
        ? "Preserved custom keys: " + unm.join(", ")
        : "";

      const wrap = $("site-selector-wrap");
      if (data.mode === "multi") {
        wrap.style.display = "flex";
        const sel = $("site-select");
        sel.innerHTML = "";
        for (const f of data.site_files || []) {
          const opt = document.createElement("option");
          opt.value = f;
          opt.textContent = f;
          if (f === data.active_site) opt.selected = true;
          sel.appendChild(opt);
        }
      } else {
        wrap.style.display = "none";
      }

      $("site-path-label").textContent = data.active_site_path || data.config_target || "";
      if (data.config_error) {
        $("site-error").textContent = data.config_error;
        $("site-error").style.display = "block";
      } else {
        $("site-error").style.display = "none";
      }
      populateSiteForm(data.site_config, data.alert_defaults);
    } catch (err) {
      showMsg("site-msg", "Failed to load config: " + err, false);
    }
  }

  async function saveSite(collect) {
    clearMsg("site-msg");
    try {
      const body = {
        config: readSiteForm(),
        collect: Boolean(collect),
        create: creatingNew,
      };
      if (currentMode === "multi" && !creatingNew) {
        body.site_file = currentSiteFile;
      }
      const res = await fetch("./api/site", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json();
      if (!res.ok) {
        showMsg("site-msg", data.error || "Save failed", false);
        return;
      }
      let msg = "Saved " + data.file + ".";
      if (collect) {
        msg += data.triggered
          ? " Collection triggered."
          : " Trigger failed: " + (data.trigger_error || "unknown error");
      }
      showMsg("site-msg", msg, true);
      await loadConfig(data.file);
      await loadStatus();
    } catch (err) {
      showMsg("site-msg", "Request failed: " + err, false);
    }
  }

  async function saveEnv(ev) {
    ev.preventDefault();
    clearMsg("env-msg");
    const env = {};
    for (const key of ENV_KEYS) {
      const el = $("env_" + key);
      if (el) env[key] = el.value;
    }
    try {
      const res = await fetch("./api/env", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ env }),
      });
      const data = await res.json();
      if (!res.ok) {
        showMsg("env-msg", data.error || "Save failed", false);
        return;
      }
      showMsg("env-msg", "Saved deploy/.env.", true);
      await loadConfig(null);
      await loadStatus();
    } catch (err) {
      showMsg("env-msg", "Request failed: " + err, false);
    }
  }

  async function triggerCollect() {
    clearMsg("status-msg");
    try {
      const res = await fetch("./api/collect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const data = await res.json();
      if (!res.ok) {
        showMsg("status-msg", data.error || "Trigger failed", false);
        return;
      }
      showMsg("status-msg", "Collection triggered (non-blocking). Refresh status in a few seconds.", true);
      setTimeout(loadStatus, 1500);
    } catch (err) {
      showMsg("status-msg", "Request failed: " + err, false);
    }
  }

  buildAlertGrid();
  $("btn-refresh").addEventListener("click", loadStatus);
  $("btn-collect").addEventListener("click", triggerCollect);
  $("site-select").addEventListener("change", (ev) => loadConfig(ev.target.value));
  $("btn-new-site").addEventListener("click", () => {
    creatingNew = true;
    $("site-path-label").textContent = "Creating new site (<slug>.json)";
    populateSiteForm({}, null);
  });
  $("site-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    saveSite(false);
  });
  $("btn-save-and-collect").addEventListener("click", () => saveSite(true));
  $("env-form").addEventListener("submit", saveEnv);

  loadStatus();
  loadConfig(null);
})();
</script>
</body>
</html>
"""


def _make_handler(ctx: WebContext) -> type[BaseHTTPRequestHandler]:
    class WeatherStationWebHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            logger.debug("web: " + format, *args)

        def _send_headers(self, status: int, content_type: str, length: int) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'",
            )
            self.end_headers()

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
            self._send_headers(status, "application/json; charset=utf-8", len(body))
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                raise ValueError("Missing Content-Length header.")
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header.") from exc
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError(f"Request body exceeds {MAX_BODY_BYTES} bytes.")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"Invalid JSON body: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object.")
            return data

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                body = _INDEX_HTML.encode("utf-8")
                self._send_headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return

            if path == "/api/status":
                self._send_json(HTTPStatus.OK, _build_status_payload(ctx))
                return

            if path == "/api/config":
                qs = parse_qs(parsed.query)
                requested_site = (qs.get("site") or [None])[0]
                self._send_json(HTTPStatus.OK, _build_config_payload(ctx, requested_site))
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/site":
                try:
                    payload = self._read_json_body()
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return

                try:
                    target, validated, collect_req = _save_site_config(ctx, payload)
                except WebConfigError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except OSError as exc:
                    logger.exception("Failed to write site config")
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Write failed: {exc}"}
                    )
                    return

                triggered = False
                trigger_error: str | None = None
                if collect_req and (ctx.collect_service or ctx.trigger_fn is not None):
                    triggered, err = ctx.trigger_collect()
                    trigger_error = err or None

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "file": target.name,
                        "path": str(target),
                        "slug": validated.site.slug,
                        "triggered": triggered,
                        "trigger_error": trigger_error,
                    },
                )
                return

            if path == "/api/env":
                try:
                    payload = self._read_json_body()
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return

                updates = payload.get("env")
                if not isinstance(updates, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Request must contain 'env' object."})
                    return

                try:
                    saved = write_env_file(ctx.env_file, updates)
                except WebConfigError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except OSError as exc:
                    logger.exception("Failed to write env file %s", ctx.env_file)
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Write failed: {exc}"}
                    )
                    return

                triggered = False
                trigger_error = None
                if payload.get("collect") and (ctx.collect_service or ctx.trigger_fn is not None):
                    triggered, err = ctx.trigger_collect()
                    trigger_error = err or None

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "env_file": str(ctx.env_file.expanduser()),
                        "env": {k: saved.get(k, "") for k in MANAGED_ENV_KEYS},
                        "triggered": triggered,
                        "trigger_error": trigger_error,
                    },
                )
                return

            if path == "/api/collect":
                if not ctx.collect_service and ctx.trigger_fn is None:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST, {"error": "Collector trigger is disabled."}
                    )
                    return
                ok, err = ctx.trigger_collect()
                if not ok:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": err or "Collector trigger failed"},
                    )
                    return
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    return WeatherStationWebHandler


def create_server(host: str, port: int, ctx: WebContext) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer for WeatherStation settings."""
    return ThreadingHTTPServer((host, port), _make_handler(ctx))


def run_server(
    *,
    env_file: Path = DEFAULT_ENV_FILE,
    config_path: Path | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    collect_service: str | None = DEFAULT_COLLECT_SERVICE,
    collect_timer: str | None = DEFAULT_COLLECT_TIMER,
) -> int:
    """Run the blocking HTTP server until interrupted."""
    ctx = WebContext(
        env_file=env_file.expanduser(),
        config_path=config_path.expanduser() if config_path is not None else None,
        collect_service=collect_service.strip() if collect_service else None,
        collect_timer=collect_timer.strip() if collect_timer else None,
    )
    server = create_server(host, port, ctx)
    logger.info(
        "Serving weather-feed web UI on http://%s:%d (env=%s, service=%s)",
        host,
        port,
        ctx.env_file,
        ctx.collect_service or "disabled",
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down web UI")
    finally:
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="weatherstation-web",
        description="Lightweight configuration web UI for WeatherStation.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help=f"Path to deploy/.env file (default: {DEFAULT_ENV_FILE}).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional single site config JSON override.",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=DEFAULT_HOST,
        help=f"Bind address (default: {DEFAULT_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Bind port (default: {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--service",
        type=str,
        default=DEFAULT_COLLECT_SERVICE,
        help=f"systemd service to trigger (default: {DEFAULT_COLLECT_SERVICE}; empty to disable).",
    )
    parser.add_argument(
        "--timer",
        type=str,
        default=DEFAULT_COLLECT_TIMER,
        help=f"systemd timer to inspect (default: {DEFAULT_COLLECT_TIMER}; empty to disable).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return run_server(
        env_file=args.env_file,
        config_path=args.config,
        host=args.host,
        port=args.port,
        collect_service=args.service,
        collect_timer=args.timer,
    )


if __name__ == "__main__":
    raise SystemExit(main())
