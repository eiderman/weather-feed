"""CLI entrypoint for collecting and writing deterministic Old Blewett Pass weather snapshots."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from pathlib import Path

from .aggregator import build_weather_snapshot
from .config import load_site_config
from .formatting import to_deterministic_json
from .schema import SnotelDurationName, WeatherSnapshot, export_json_schema

logger = logging.getLogger(__name__)


def load_previous_snapshot(path: str | Path | None) -> WeatherSnapshot | None:
    """Load a prior WeatherSnapshot JSON file for stale carryover; return None on missing/invalid."""
    if path is None:
        return None
    target = Path(path)
    if not target.exists():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return WeatherSnapshot.model_validate(raw)
    except Exception as exc:
        logger.warning("Could not load previous snapshot from %s: %s", target, exc)
        return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect Old Blewett Pass weather data and write deterministic static JSON."
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("data/weather.json"),
        help="Output JSON file path (default: data/weather.json)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional JSON SiteConfig override file",
    )
    parser.add_argument(
        "--snotel-db",
        type=Path,
        default=None,
        help="Optional local SNOTEL SQLite DB path for historical day-of-year comparisons",
    )
    parser.add_argument(
        "--snotel-duration",
        choices=("daily", "hourly"),
        default="daily",
        help="SNOTEL observation duration (default: daily)",
    )
    parser.add_argument(
        "--no-snotel-update",
        action="store_true",
        help="Skip live NRCS sync before reading --snotel-db",
    )
    parser.add_argument(
        "--previous",
        type=Path,
        default=None,
        help="Optional prior weather.json for stale carryover when an upstream source is offline",
    )
    parser.add_argument(
        "--meteor-cache",
        type=Path,
        default=None,
        help="Optional path for the 30-day cached meteor shower catalog JSON",
    )
    parser.add_argument(
        "--nws-user-agent",
        default=None,
        help="NWS User-Agent header (defaults to NWS_USER_AGENT env var)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="Per-source timeout in seconds (default: 20.0)",
    )
    parser.add_argument(
        "--export-schema",
        type=Path,
        default=None,
        help="Export WeatherSnapshot JSON Schema to the specified path and exit",
    )
    return parser.parse_args(argv)


async def run_collect(args: argparse.Namespace) -> Path:
    if args.export_schema is not None:
        return export_json_schema(args.export_schema)

    config = load_site_config(args.config)
    previous = load_previous_snapshot(args.previous)
    duration: SnotelDurationName = args.snotel_duration

    snapshot = await build_weather_snapshot(
        config,
        nws_user_agent=args.nws_user_agent,
        snotel_db=args.snotel_db,
        snotel_duration=duration,
        snotel_update_db=not args.no_snotel_update,
        previous_snapshot=previous,
        meteor_cache_path=args.meteor_cache,
        source_timeout_seconds=args.timeout,
    )

    out_path: Path = args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(to_deterministic_json(snapshot), encoding="utf-8")
    return out_path


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = parse_args(argv)
    out_path = asyncio.run(run_collect(args))
    print(f"Wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
