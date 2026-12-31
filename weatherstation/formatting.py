"""Shared status models, UTC timestamp normalization, and deterministic JSON formatting."""

from __future__ import annotations

import json
import math
import os
import tempfile
from datetime import date, datetime, timezone, tzinfo
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

StatusLevel = Literal["ok", "stale", "degraded", "offline", "disabled"]


class SourceStatus(BaseModel):
    """Structured health and error metadata for a data source or sub-feed."""

    model_config = ConfigDict(extra="allow", frozen=True)

    status: StatusLevel
    fetched_at_utc: str | None = None
    data_timestamp_utc: str | None = None
    error: str | None = None
    sub_sources: dict[str, SourceStatus] = Field(default_factory=dict)


SourceStatus.model_rebuild()


def utc_now(now: datetime | None = None) -> datetime:
    """Return `now` normalized to UTC, or current UTC time when omitted."""
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def parse_utc(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime; return None if invalid."""
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    """Atomically write UTF-8 text via a temp file in `path.parent`, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def to_utc_iso(
    value: datetime | date | str | None,
    *,
    default_tz: tzinfo = timezone.utc,
) -> str | None:
    """Normalize a datetime, date, or ISO-like string to ISO-8601 UTC (`YYYY-MM-DDTHH:MM:SSZ`)."""
    if value is None:
        return None

    dt: datetime
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day, tzinfo=default_tz)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        normalized = text
        if normalized.endswith(("Z", "z")):
            normalized = normalized[:-1] + "+00:00"
        if "T" not in normalized and " " in normalized:
            normalized = normalized.replace(" ", "T", 1)
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            parsed_date = date.fromisoformat(text)
            dt = datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=default_tz)
    else:
        raise TypeError(f"Unsupported timestamp type: {type(value).__name__}")

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    utc_dt = dt.astimezone(timezone.utc).replace(microsecond=0)
    return utc_dt.isoformat().replace("+00:00", "Z")


def round_opt(value: float | int | None, ndigits: int = 1) -> float | None:
    """Round an optional numeric value cleanly, returning None for None/NaN/Inf."""
    if value is None:
        return None
    numeric = float(value)
    if math.isnan(numeric) or math.isinf(numeric):
        return None
    rounded = round(numeric, ndigits)
    if rounded == 0.0:
        return 0.0
    return rounded


def _json_default(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, datetime):
        return to_utc_iso(obj)
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def to_deterministic_json(data: Any, *, indent: int = 2) -> str:
    """Serialize data to deterministic, multi-line, diff-friendly JSON with a trailing newline."""
    payload = data.model_dump(mode="json") if isinstance(data, BaseModel) else data
    return json.dumps(
        payload,
        indent=indent,
        sort_keys=True,
        ensure_ascii=False,
        default=_json_default,
    ) + "\n"


def to_compact_json(data: Any) -> str:
    """Serialize data to deterministic, compact single-line JSON with a trailing newline."""
    payload = data.model_dump(mode="json") if isinstance(data, BaseModel) else data
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    ) + "\n"
