"""Site configuration for the Old Blewett Pass Weather Aggregator."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, field_validator
from weatherstation_units import Length

ENV_PREFIX = "WEATHERSTATION_"

_TUPLE_FIELDS = frozenset({"nws_alert_zones", "nws_snow_zones"})
_INT_FIELDS = frozenset({"elevation_m", "snow_level_threshold_m", "cadence_minutes"})
_FLOAT_FIELDS = frozenset({"latitude", "longitude"})
_STR_FIELDS = frozenset(
    {
        "site_name",
        "timezone",
        "snotel_triplet",
        "cwop_station_id",
        "madis_station_id",
    }
)


class SiteConfig(BaseModel):
    """Static site configuration with Old Blewett Pass defaults."""

    model_config = ConfigDict(extra="allow", frozen=True)

    site_name: str = "Old Blewett Pass"
    latitude: float = 47.3482
    longitude: float = -120.6734
    elevation_m: int = 1308
    timezone: str = "America/Los_Angeles"
    nws_alert_zones: tuple[str, ...] = ("WAZ523", "WAZ048")
    nws_snow_zones: tuple[str, ...] = ("WAZ523", "WAZ048")
    snow_level_threshold_m: int = 1524
    snotel_triplet: str = "352:WA:SNTL"
    cwop_station_id: str = "GW3895"
    madis_station_id: str = "G3895"
    cadence_minutes: int = 60

    @property
    def elevation(self) -> Length:
        return Length.from_m(self.elevation_m)

    @property
    def snow_level_threshold(self) -> Length:
        return Length.from_m(self.snow_level_threshold_m)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("nws_alert_zones", "nws_snow_zones", mode="before")
    @classmethod
    def _normalize_zones(cls, value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            items = [part.strip().upper() for part in value.split(",") if part.strip()]
            return tuple(items)
        if isinstance(value, (list, tuple)):
            return tuple(str(item).strip().upper() for item in value if str(item).strip())
        return value

    @classmethod
    def load(
        cls,
        config_path: str | Path | None = None,
        *,
        env: Mapping[str, str] | None = None,
    ) -> "SiteConfig":
        """Load configuration with precedence: defaults < JSON file < environment variables."""
        return load_site_config(config_path=config_path, env=env)


def load_site_config(
    config_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> SiteConfig:
    """Load `SiteConfig` from optional JSON file and `WEATHERSTATION_*` env overrides."""
    environ = os.environ if env is None else env
    resolved_path = config_path if config_path is not None else environ.get(f"{ENV_PREFIX}CONFIG_PATH")

    merged: dict[str, Any] = {}
    if resolved_path:
        path = Path(resolved_path)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Site config JSON must be an object: {path}")
        merged.update(raw)

    all_fields = _STR_FIELDS | _INT_FIELDS | _FLOAT_FIELDS | _TUPLE_FIELDS
    for field_name in sorted(all_fields):
        env_key = f"{ENV_PREFIX}{field_name.upper()}"
        raw_value = environ.get(env_key)
        if raw_value is None or raw_value.strip() == "":
            continue
        cleaned = raw_value.strip()
        if field_name in _INT_FIELDS:
            merged[field_name] = int(cleaned)
        elif field_name in _FLOAT_FIELDS:
            merged[field_name] = float(cleaned)
        elif field_name in _TUPLE_FIELDS:
            merged[field_name] = tuple(part.strip().upper() for part in cleaned.split(",") if part.strip())
        else:
            merged[field_name] = cleaned

    return SiteConfig(**merged)
