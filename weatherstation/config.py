"""Site configuration for the WeatherStation Aggregator."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from weatherstation_units import Length

ENV_PREFIX = "WEATHERSTATION_"

_TUPLE_FIELDS = frozenset({"nws_alert_zones", "nws_snow_zones"})
_INT_FIELDS = frozenset({"snow_level_threshold_m", "cadence_minutes"})
_OPT_INT_FIELDS = frozenset({"elevation_m"})
_FLOAT_FIELDS = frozenset({"latitude", "longitude"})
_STR_FIELDS = frozenset({"site_name", "timezone"})
_OPT_STR_FIELDS = frozenset({"snotel_triplet", "cwop_station_id", "madis_station_id"})
_BOOL_FIELDS = frozenset({"enable_air_quality", "enable_astronomy", "enable_aurora"})


def _parse_bool_env(raw: str) -> bool:
    norm = raw.strip().lower()
    if norm in {"1", "true", "yes", "on"}:
        return True
    if norm in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {raw!r}")


class SiteConfig(BaseModel):
    """Location-driven site configuration.

    Open-Meteo and at least one NWS zone (`nws_alert_zones` or `nws_snow_zones`) are required.
    All other sources (SNOTEL, CWOP/MADIS, air quality, astronomy/aurora) are optional and
    can be disabled by setting their station ID to `None` or their enable flag to `False`.
    """

    model_config = ConfigDict(extra="allow", frozen=True)

    site_name: str = "Old Blewett Pass"
    latitude: float = 47.3482
    longitude: float = -120.6734
    elevation_m: int | None = 1308
    timezone: str = "America/Los_Angeles"
    nws_alert_zones: tuple[str, ...] = ("WAZ523", "WAZ048")
    nws_snow_zones: tuple[str, ...] = ("WAZ523", "WAZ048")
    snow_level_threshold_m: int = 1524
    snotel_triplet: str | None = "352:WA:SNTL"
    cwop_station_id: str | None = "GW3895"
    madis_station_id: str | None = "G3895"
    enable_air_quality: bool = True
    enable_astronomy: bool = True
    enable_aurora: bool = True
    cadence_minutes: int = 60

    @property
    def elevation(self) -> Length | None:
        return Length.from_m(self.elevation_m) if self.elevation_m is not None else None

    @property
    def snow_level_threshold(self) -> Length:
        return Length.from_m(self.snow_level_threshold_m)

    @property
    def effective_cwop_station_id(self) -> str | None:
        return self.madis_station_id or self.cwop_station_id

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("elevation_m", mode="before")
    @classmethod
    def _normalize_optional_int(cls, value: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned or cleaned.lower() in {"none", "null"}:
                return None
            return int(cleaned)
        return value

    @field_validator("snotel_triplet", "cwop_station_id", "madis_station_id", mode="before")
    @classmethod
    def _normalize_optional_id(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        if not cleaned or cleaned.lower() in {"none", "null"}:
            return None
        return cleaned

    @field_validator("nws_alert_zones", "nws_snow_zones", mode="before")
    @classmethod
    def _normalize_zones(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            items = [part.strip().upper() for part in value.split(",") if part.strip()]
            return tuple(items)
        if isinstance(value, (list, tuple)):
            return tuple(str(item).strip().upper() for item in value if str(item).strip())
        return value

    @model_validator(mode="after")
    def _require_nws_zone(self) -> "SiteConfig":
        if not self.nws_alert_zones and not self.nws_snow_zones:
            raise ValueError("SiteConfig requires at least one NWS zone in nws_alert_zones or nws_snow_zones")
        return self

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

    all_fields = (
        _STR_FIELDS
        | _OPT_STR_FIELDS
        | _INT_FIELDS
        | _OPT_INT_FIELDS
        | _FLOAT_FIELDS
        | _TUPLE_FIELDS
        | _BOOL_FIELDS
    )
    for field_name in sorted(all_fields):
        env_key = f"{ENV_PREFIX}{field_name.upper()}"
        raw_value = environ.get(env_key)
        if raw_value is None:
            continue
        cleaned = raw_value.strip()
        if field_name in _OPT_STR_FIELDS:
            merged[field_name] = None if (not cleaned or cleaned.lower() in {"none", "null"}) else cleaned
            continue
        if field_name in _OPT_INT_FIELDS:
            merged[field_name] = None if (not cleaned or cleaned.lower() in {"none", "null"}) else int(cleaned)
            continue
        if not cleaned:
            continue
        if field_name in _INT_FIELDS:
            merged[field_name] = int(cleaned)
        elif field_name in _FLOAT_FIELDS:
            merged[field_name] = float(cleaned)
        elif field_name in _TUPLE_FIELDS:
            merged[field_name] = tuple(part.strip().upper() for part in cleaned.split(",") if part.strip())
        elif field_name in _BOOL_FIELDS:
            merged[field_name] = _parse_bool_env(cleaned)
        else:
            merged[field_name] = cleaned

    return SiteConfig(**merged)
