"""Translate legacy flat SiteConfig JSON + deploy/.env into unified WeatherStationConfig."""

from __future__ import annotations

import argparse
import json
import shlex
from pathlib import Path
from typing import Any

from .config import WeatherStationConfig


def parse_dotenv_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE shell `.env` file (supporting quoted values and comments)."""
    env: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        try:
            tokens = shlex.split(val)
            env[key] = tokens[0] if len(tokens) == 1 else val.strip("\"'")
        except ValueError:
            env[key] = val.strip("\"'")
    return env


def _clean_opt(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"none", "null"}:
        return None
    return text


def _parse_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    lower = str(value).strip().lower()
    if lower in {"1", "true", "yes", "on"}:
        return True
    if lower in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_zones(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip().upper() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip().upper() for item in value if str(item).strip()]
    return []


def translate_legacy_config(
    legacy_site: dict[str, Any],
    legacy_env: dict[str, str] | None = None,
    *,
    include_user_agent_in_json: bool = False,
) -> tuple[WeatherStationConfig, dict[str, str]]:
    """Convert a legacy flat SiteConfig dict (+ optional legacy .env dict) into WeatherStationConfig.

    Returns `(validated_config, recommended_env_vars)` where `recommended_env_vars` keeps
    personal contact info (`WEATHERSTATION_SOURCES__NWS__USER_AGENT`) out of the JSON file
    unless `include_user_agent_in_json=True`.
    """
    env = legacy_env or {}

    def _pick(field: str, default: Any = None) -> Any:
        env_key = f"WEATHERSTATION_{field.upper()}"
        if env_key in env:
            return env[env_key]
        return legacy_site.get(field, default)

    site_name = _clean_opt(_pick("site_name"))
    if not site_name:
        raise ValueError("Legacy config is missing 'site_name'")
    lat_raw = _pick("latitude")
    lon_raw = _pick("longitude")
    tz_raw = _clean_opt(_pick("timezone"))
    if lat_raw is None or lon_raw is None or not tz_raw:
        raise ValueError("Legacy config must specify 'latitude', 'longitude', and 'timezone'")

    elev_raw = _pick("elevation_m")
    elevation_m = int(elev_raw) if _clean_opt(elev_raw) is not None else None

    user_agent = _clean_opt(env.get("NWS_USER_AGENT"))
    recommended_env: dict[str, str] = {}
    if user_agent and not include_user_agent_in_json:
        recommended_env["WEATHERSTATION_SOURCES__NWS__USER_AGENT"] = user_agent

    timeout_raw = _clean_opt(env.get("WEATHER_SOURCE_TIMEOUT"))
    timeout_seconds = float(timeout_raw) if timeout_raw is not None else 45.0

    snotel_duration = (_clean_opt(env.get("SNOTEL_DURATION")) or "daily").lower()
    if snotel_duration not in {"daily", "hourly"}:
        snotel_duration = "daily"

    payload: dict[str, Any] = {
        "site": {
            "name": site_name,
            "latitude": float(lat_raw),
            "longitude": float(lon_raw),
            "elevation_m": elevation_m,
            "timezone": tz_raw,
        },
        "sources": {
            "timeout_seconds": timeout_seconds,
            "open_meteo": {
                "enabled": True,
                "air_quality": _parse_bool(_pick("enable_air_quality"), True),
            },
            "nws": {
                "user_agent": user_agent if include_user_agent_in_json else None,
                "alert_zones": _parse_zones(_pick("nws_alert_zones")),
                "snow_zones": _parse_zones(_pick("nws_snow_zones")),
                "snow_level_threshold_m": int(_pick("snow_level_threshold_m", 1524)),
            },
            "cwop": {
                "station_id": _clean_opt(_pick("cwop_station_id")),
                "madis_station_id": _clean_opt(_pick("madis_station_id")),
            },
            "snotel": {
                "triplet": _clean_opt(_pick("snotel_triplet")),
                "db_path": _clean_opt(env.get("SNOTEL_DB_PATH")),
                "duration": snotel_duration,
            },
            "astronomy": {
                "enabled": _parse_bool(_pick("enable_astronomy"), True),
                "aurora": _parse_bool(_pick("enable_aurora"), True),
                "meteor_cache_path": _clean_opt(env.get("METEOR_CACHE_PATH")),
            },
        },
        "publish": {
            "output_path": _clean_opt(env.get("WEATHER_OUTPUT_PATH")) or "data/weather.json",
            "cadence_minutes": int(_pick("cadence_minutes", 60)),
            "lock_file": _clean_opt(env.get("WEATHER_LOCK_FILE")),
            "verification_db_path": _clean_opt(env.get("VERIFICATION_DB_PATH")),
            "git": {
                "repo_dir": _clean_opt(env.get("WEATHER_GIT_REPO_DIR")),
                "remote": _clean_opt(env.get("WEATHER_GIT_REMOTE")) or "origin",
                "branch": _clean_opt(env.get("WEATHER_GIT_BRANCH")) or "main",
            },
        },
    }

    config = WeatherStationConfig.model_validate(payload)
    return config, recommended_env


def render_env_file(config_path: Path, env_vars: dict[str, str]) -> str:
    """Render a minimal `deploy/.env` file referencing the unified config JSON."""
    lines = [
        "# Generated by weatherstation config migration.",
        f"WEATHERSTATION_CONFIG_PATH={config_path}",
    ]
    for key, value in sorted(env_vars.items()):
        escaped = value.replace('"', '\\"')
        lines.append(f'{key}="{escaped}"')
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Translate a legacy flat SiteConfig JSON (+ optional deploy/.env) to WeatherStationConfig."
    )
    parser.add_argument(
        "--old-config",
        type=Path,
        required=True,
        help="Path to legacy flat site JSON file",
    )
    parser.add_argument(
        "--old-env",
        type=Path,
        default=None,
        help="Optional path to legacy deploy/.env file",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination path for translated WeatherStationConfig JSON",
    )
    parser.add_argument(
        "--out-env",
        type=Path,
        default=None,
        help="Optional destination path for minimal new deploy/.env (keeps NWS User-Agent out of JSON)",
    )
    parser.add_argument(
        "--include-user-agent-in-json",
        action="store_true",
        help="Write NWS_USER_AGENT directly into the output JSON instead of --out-env",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    legacy_site = json.loads(args.old_config.read_text(encoding="utf-8"))
    if not isinstance(legacy_site, dict):
        raise ValueError(f"Legacy config must be a JSON object: {args.old_config}")
    legacy_env = parse_dotenv_file(args.old_env) if args.old_env is not None else None

    config, rec_env = translate_legacy_config(
        legacy_site,
        legacy_env,
        include_user_agent_in_json=args.include_user_agent_in_json,
    )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    dumped = config.model_dump(mode="json")
    args.out.write_text(json.dumps(dumped, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote migrated config to {args.out}")

    if args.out_env is not None:
        args.out_env.parent.mkdir(parents=True, exist_ok=True)
        args.out_env.write_text(render_env_file(args.out.resolve(), rec_env), encoding="utf-8")
        print(f"Wrote env file to {args.out_env}")
    elif rec_env:
        print("Set the following in your environment or deploy/.env:")
        for key, value in sorted(rec_env.items()):
            print(f'  {key}="{value}"')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
