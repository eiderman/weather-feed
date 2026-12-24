"""Fast HOURLY SNOTEL backfill/update for one station triplet."""

from __future__ import annotations

import argparse
import asyncio
import sqlite3

from snotel import clean_hourly_outliers, get_hourly_elements, replace_hourly_history, update_hourly_history


async def run(args: argparse.Namespace) -> None:
    if args.mode == "replace":
        changed = await replace_hourly_history(
            db_path=args.db,
            station_triplet=args.triplet,
            user_agent=args.user_agent,
            chunk_size=args.chunk_size,
            max_concurrency=args.max_concurrency,
        )
        print(f"replace_hourly_history changed={changed}")
    else:
        changed = await update_hourly_history(
            db_path=args.db,
            station_triplet=args.triplet,
            user_agent=args.user_agent,
            chunk_size=args.chunk_size,
            max_concurrency=args.max_concurrency,
        )
        print(f"update_hourly_history changed={changed}")

    if args.clean_outliers:
        nulled = await clean_hourly_outliers(
            db_path=args.db,
            station_triplet=args.triplet,
            neighbor_span=args.outlier_neighbor_span,
            mad_scale=args.outlier_mad_scale,
        )
        print(f"outlier_cleanup_nulled={nulled}")

    hourly_elements = await get_hourly_elements(
        station_triplet=args.triplet,
        user_agent=args.user_agent,
    )
    with sqlite3.connect(args.db) as conn:
        total_rows = conn.execute(
            "SELECT COUNT(*) FROM snotel_observations WHERE station_triplet = ? AND duration = 'HOURLY'",
            (args.triplet,),
        ).fetchone()[0]
        latest = conn.execute(
            "SELECT MAX(end_date) FROM snotel_observations WHERE station_triplet = ? AND duration = 'HOURLY'",
            (args.triplet,),
        ).fetchone()[0]
        print(f"hourly_elements={hourly_elements}")
        print(f"hourly_rows={total_rows}")
        print(f"latest_hourly_end_date={latest}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Populate/update HOURLY SNOTEL history quickly.")
    parser.add_argument("--db", default="blewett_snotel.sqlite", help="SQLite database path.")
    parser.add_argument("--triplet", default="352:WA:SNTL", help="AWDB station triplet.")
    parser.add_argument(
        "--user-agent",
        default="(weatherstation-snotel-history, you@example.com)",
        help="User-Agent for AWDB requests.",
    )
    parser.add_argument("--chunk-size", type=int, default=10, help="Element codes per API request.")
    parser.add_argument("--max-concurrency", type=int, default=6, help="Parallel per-year request limit.")
    parser.add_argument("--mode", choices=("replace", "update"), default="replace")
    parser.add_argument("--clean-outliers", action="store_true", help="Null obvious outlier values after load.")
    parser.add_argument("--outlier-neighbor-span", type=int, default=3, help="Neighbor span per side for outlier checks.")
    parser.add_argument("--outlier-mad-scale", type=float, default=10.0, help="MAD multiplier threshold for outliers.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
