"""Run ad-hoc SQL queries against a SNOTEL SQLite database."""

from __future__ import annotations

import argparse
import sqlite3
from typing import Any


def _coerce_param(raw: str) -> Any:
    value = raw.strip()
    lower = value.lower()
    if lower == "null":
        return None
    if lower in {"true", "false"}:
        return lower == "true"
    try:
        if "." in value:
            return float(value)
        return int(value)
    except ValueError:
        return value


def _print_rows(cursor: sqlite3.Cursor, rows: list[tuple[Any, ...]]) -> None:
    if cursor.description is None:
        print("No result set.")
        return
    headers = [item[0] for item in cursor.description]
    widths = [len(header) for header in headers]
    for row in rows:
        for idx, col in enumerate(row):
            widths[idx] = max(widths[idx], len("" if col is None else str(col)))

    header_line = " | ".join(header.ljust(widths[idx]) for idx, header in enumerate(headers))
    divider = "-+-".join("-" * widths[idx] for idx in range(len(widths)))
    print(header_line)
    print(divider)
    for row in rows:
        print(" | ".join(("" if col is None else str(col)).ljust(widths[idx]) for idx, col in enumerate(row)))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Execute SQL against a SNOTEL SQLite DB.")
    parser.add_argument("--db", default="blewett_snotel.sqlite", help="SQLite database path.")
    parser.add_argument("--sql", required=True, help="SQL query to execute.")
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        help="Positional SQL parameter value (repeat for each ? placeholder).",
    )
    parser.add_argument("--max-rows", type=int, default=100, help="Maximum rows to print for SELECT queries.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    params = tuple(_coerce_param(item) for item in args.param)
    with sqlite3.connect(args.db) as conn:
        cursor = conn.execute(args.sql, params)
        if cursor.description is None:
            conn.commit()
            print("Statement executed.")
            return
        rows = cursor.fetchmany(max(args.max_rows, 1))
        _print_rows(cursor, rows)
        if len(rows) >= args.max_rows:
            print(f"\nOutput truncated to {args.max_rows} rows.")


if __name__ == "__main__":
    main()
