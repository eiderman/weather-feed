"""Strict, unified configuration for WeatherStation."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, get_args, get_origin
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator
from weatherstation_units import Length

from .alerts import AlertThresholds
from .schema import SnotelDurationName

ENV_PREFIX = "WEATHERSTATION_"
CONFIG_PATH_ENV = f"{ENV_PREFIX}CONFIG_PATH"
CONFIG_DIR_ENV = f"{ENV_PREFIX}CONFIG_DIR"

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def slugify_site_id(value: str) -> str:
    """Convert a site name or filename stem into a safe lowercase filename slug."""
    slug = _SLUG_CLEAN_RE.sub("_", value.strip().lower()).strip("_")
    if not slug:
        raise ValueError(f"Could not derive a valid site slug from {value!r}")
    return slug


class _ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _normalize_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned or cleaned.lower() in {"none", "null"}:
        return None
    return cleaned


def _normalize_optional_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or cleaned.lower() in {"none", "null"}:
            return None
        return int(cleaned)
    return value


def _normalize_optional_path(value: Any) -> Path | None:
    if value is None:
        return None
    if isinstance(value, Path):
        return value
    cleaned = str(value).strip()
    if not cleaned or cleaned.lower() in {"none", "null"}:
        return None
    return Path(cleaned)


def _normalize_zones(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(part.strip().upper() for part in value.split(",") if part.strip())
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip().upper() for item in value if str(item).strip())
    return value


class SiteConfig(_ConfigModel):
    """Target site coordinates, elevation, and timezone (no hardcoded location defaults)."""

    name: str
    latitude: float
    longitude: float
    timezone: str
    elevation_m: int | None = None
    id: str | None = None

    @property
    def elevation(self) -> Length | None:
        return Length.from_m(self.elevation_m) if self.elevation_m is not None else None

    @property
    def slug(self) -> str:
        return slugify_site_id(self.id or self.name)

    @field_validator("id", mode="before")
    @classmethod
    def _coerce_id(cls, value: Any) -> str | None:
        cleaned = _normalize_optional_str(value)
        return slugify_site_id(cleaned) if cleaned is not None else None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("site.name must be non-empty")
        return cleaned

    @field_validator("latitude")
    @classmethod
    def _validate_lat(cls, value: float) -> float:
        if not (-90.0 <= value <= 90.0):
            raise ValueError(f"site.latitude must be in [-90, 90], got {value}")
        return value

    @field_validator("longitude")
    @classmethod
    def _validate_lon(cls, value: float) -> float:
        if not (-180.0 <= value <= 180.0):
            raise ValueError(f"site.longitude must be in [-180, 180], got {value}")
        return value

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("elevation_m", mode="before")
    @classmethod
    def _coerce_elevation(cls, value: Any) -> int | None:
        return _normalize_optional_int(value)


class OpenMeteoSourceConfig(_ConfigModel):
    """Open-Meteo forecast and air quality source settings."""

    enabled: bool = True
    air_quality: bool = True
    forecast_days: int = 7
    past_days: int = 1
    hourly_hours: int = 48
    air_quality_hours: int = 24


class NWSSourceConfig(_ConfigModel):
    """NOAA/NWS alerts and border-zone forecast settings (optional; US-only).

    - `enabled=None` (default): enabled automatically when `alert_zones` or `snow_zones` is non-empty.
    - `enabled=True` with empty zones: auto-discovers the forecast zone via `/points/{lat},{lon}`.
    - `enabled=False`: explicitly disabled even if zones are configured.
    """

    enabled: bool | None = None
    user_agent: str | None = None
    alert_zones: tuple[str, ...] = ()
    snow_zones: tuple[str, ...] = ()
    snow_level_threshold_m: int = 1524

    @property
    def is_enabled(self) -> bool:
        if self.enabled is False:
            return False
        if self.enabled is True:
            return True
        return bool(self.alert_zones or self.snow_zones)

    @property
    def snow_level_threshold(self) -> Length:
        return Length.from_m(self.snow_level_threshold_m)

    @field_validator("user_agent", mode="before")
    @classmethod
    def _coerce_ua(cls, value: Any) -> str | None:
        return _normalize_optional_str(value)

    @field_validator("alert_zones", "snow_zones", mode="before")
    @classmethod
    def _coerce_zones(cls, value: Any) -> tuple[str, ...]:
        return _normalize_zones(value)


class CWOPSourceConfig(_ConfigModel):
    """CWOP / MADIS surface station settings (fetched via NWS; optional)."""

    station_id: str | None = None
    madis_station_id: str | None = None
    stale_after_minutes: float = 60.0

    @property
    def effective_station_id(self) -> str | None:
        return self.madis_station_id or self.station_id

    @property
    def enabled(self) -> bool:
        return self.effective_station_id is not None

    @field_validator("station_id", "madis_station_id", mode="before")
    @classmethod
    def _coerce_ids(cls, value: Any) -> str | None:
        return _normalize_optional_str(value)


class SnotelSourceConfig(_ConfigModel):
    """USDA NRCS SNOTEL station and optional local SQLite archive settings."""

    triplet: str | None = None
    db_path: Path | None = None
    duration: SnotelDurationName = "daily"
    update_db: bool = False
    temp_max_age_minutes: float = 60.0
    publish_history: bool = True
    history_baseline_years: int = 20

    @property
    def enabled(self) -> bool:
        return self.triplet is not None

    @field_validator("triplet", mode="before")
    @classmethod
    def _coerce_triplet(cls, value: Any) -> str | None:
        return _normalize_optional_str(value)

    @field_validator("db_path", mode="before")
    @classmethod
    def _coerce_db_path(cls, value: Any) -> Path | None:
        return _normalize_optional_path(value)

    @field_validator("history_baseline_years")
    @classmethod
    def _validate_baseline_years(cls, value: int) -> int:
        if value < 5:
            raise ValueError(f"sources.snotel.history_baseline_years must be >= 5, got {value}")
        return value


class AstronomySourceConfig(_ConfigModel):
    """Local sun/moon darkness, meteor showers, and NOAA SWPC aurora settings."""

    enabled: bool = True
    aurora: bool = True
    include_ovation: bool = True
    include_solar_wind: bool = True
    meteor_cache_path: Path | None = None

    @field_validator("meteor_cache_path", mode="before")
    @classmethod
    def _coerce_cache_path(cls, value: Any) -> Path | None:
        return _normalize_optional_path(value)


class SourcesConfig(_ConfigModel):
    """Grouped data-source configuration."""

    timeout_seconds: float = 45.0
    user_agent: str | None = None
    open_meteo: OpenMeteoSourceConfig = Field(default_factory=OpenMeteoSourceConfig)
    nws: NWSSourceConfig = Field(default_factory=NWSSourceConfig)
    cwop: CWOPSourceConfig = Field(default_factory=CWOPSourceConfig)
    snotel: SnotelSourceConfig = Field(default_factory=SnotelSourceConfig)
    astronomy: AstronomySourceConfig = Field(default_factory=AstronomySourceConfig)

    @property
    def effective_user_agent(self) -> str | None:
        return self.user_agent or self.nws.user_agent

    @field_validator("user_agent", mode="before")
    @classmethod
    def _coerce_user_agent(cls, value: Any) -> str | None:
        return _normalize_optional_str(value)


class ConditionsConfig(_ConfigModel):
    """Policy parameters for resolving pre-interpreted current conditions."""

    winter_rain_temp_c: float = 2.0


class GitPublishConfig(_ConfigModel):
    """Optional Git commit/push destination for published snapshots."""

    repo_dir: Path | None = None
    remote: str = "origin"
    branch: str = "main"
    push: bool = False

    @field_validator("repo_dir", mode="before")
    @classmethod
    def _coerce_repo_dir(cls, value: Any) -> Path | None:
        return _normalize_optional_path(value)


class PublishConfig(_ConfigModel):
    """Snapshot output, overlap locking, verification logging, and Git publish settings."""

    output_path: Path = Path("data/weather.json")
    output_dir: Path | None = None
    cadence_minutes: int = 60
    lock_file: Path | None = None
    skip_if_unchanged: bool = False
    heartbeat_minutes: int = 60
    use_existing_as_previous: bool = True
    verification_db_path: Path | None = None
    git: GitPublishConfig = Field(default_factory=GitPublishConfig)

    @field_validator("output_path", mode="before")
    @classmethod
    def _coerce_output_path(cls, value: Any) -> Path:
        if isinstance(value, Path):
            return value
        return Path(str(value).strip())

    @field_validator("output_dir", "lock_file", "verification_db_path", mode="before")
    @classmethod
    def _coerce_opt_paths(cls, value: Any) -> Path | None:
        return _normalize_optional_path(value)


class WeatherStationConfig(_ConfigModel):
    """Top-level validated WeatherStation configuration."""

    site: SiteConfig
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    conditions: ConditionsConfig = Field(default_factory=ConditionsConfig)
    alerts: AlertThresholds = Field(default_factory=AlertThresholds)
    publish: PublishConfig = Field(default_factory=PublishConfig)

    @classmethod
    def load(
        cls,
        config_path: str | Path | None = None,
        *,
        env: Mapping[str, str] | None = None,
    ) -> "WeatherStationConfig":
        """Load configuration with precedence: JSON file < WEATHERSTATION_* env vars."""
        return load_config(config_path=config_path, env=env)


def _unwrap_optional(annotation: Any) -> tuple[Any, bool]:
    origin = get_origin(annotation)
    if origin is None:
        return annotation, False
    args = get_args(annotation)
    if type(None) in args:
        non_none = [arg for arg in args if arg is not type(None)]
        if len(non_none) == 1:
            return non_none[0], True
    return annotation, False


def _resolve_field_annotation(model_cls: type[BaseModel], path: list[str]) -> Any | None:
    current_cls: type[BaseModel] = model_cls
    for idx, segment in enumerate(path):
        field_info = current_cls.model_fields.get(segment)
        if field_info is None:
            return None
        inner, _ = _unwrap_optional(field_info.annotation)
        if idx == len(path) - 1:
            return field_info.annotation
        if isinstance(inner, type) and issubclass(inner, BaseModel):
            current_cls = inner
        else:
            return None
    return None


def _coerce_env_value(raw: str, annotation: Any | None) -> Any:
    cleaned = raw.strip()
    if annotation is None:
        return cleaned

    inner, is_optional = _unwrap_optional(annotation)
    if is_optional and (not cleaned or cleaned.lower() in {"none", "null"}):
        return None
    if inner is bool:
        lower = cleaned.lower()
        if lower in {"1", "true", "yes", "on"}:
            return True
        if lower in {"0", "false", "no", "off"}:
            return False
        raise ValueError(f"Invalid boolean value: {raw!r}")
    origin = get_origin(inner)
    if origin in {tuple, list}:
        if cleaned.startswith("["):
            return json.loads(cleaned)
        return [part.strip() for part in cleaned.split(",") if part.strip()]
    return cleaned


def _set_nested(target: dict[str, Any], path: list[str], value: Any) -> None:
    cursor = target
    for segment in path[:-1]:
        existing = cursor.get(segment)
        if not isinstance(existing, dict):
            existing = {}
            cursor[segment] = existing
        cursor = existing
    cursor[path[-1]] = value


def load_config(
    config_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> WeatherStationConfig:
    """Load `WeatherStationConfig` from JSON + `WEATHERSTATION_*` nested env overrides.

    Nested keys use double underscores (`__`), e.g.:
    - `WEATHERSTATION_SITE__ELEVATION_M=1400`
    - `WEATHERSTATION_SOURCES__NWS__USER_AGENT="(myapp, you@example.com)"`
    - `WEATHERSTATION_PUBLISH__GIT__PUSH=true`
    - `WEATHERSTATION_ALERTS__AURORA_KP_MIN=4.5`
    """
    environ = os.environ if env is None else env
    resolved_path = config_path if config_path is not None else environ.get(CONFIG_PATH_ENV)

    merged: dict[str, Any] = {}
    if resolved_path:
        path = Path(resolved_path)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"WeatherStation config JSON must be an object: {path}")
        merged.update(raw)

    for key in sorted(environ.keys()):
        if not key.startswith(ENV_PREFIX) or key in {CONFIG_PATH_ENV, CONFIG_DIR_ENV}:
            continue
        suffix = key[len(ENV_PREFIX) :]
        if not suffix:
            continue
        segments = [seg.lower() for seg in suffix.split("__") if seg]
        if not segments:
            continue
        annotation = _resolve_field_annotation(WeatherStationConfig, segments)
        coerced = _coerce_env_value(environ[key], annotation)
        _set_nested(merged, segments, coerced)

    return WeatherStationConfig.model_validate(merged)


def load_configs_from_dir(
    config_dir: str | Path,
    *,
    env: Mapping[str, str] | None = None,
) -> list[WeatherStationConfig]:
    """Load all non-hidden `*.json` site configs in `config_dir` with shared env overrides."""
    directory = Path(config_dir)
    if not directory.is_dir():
        raise ValueError(f"Config directory does not exist: {directory}")

    json_files = sorted(
        path
        for path in directory.iterdir()
        if path.is_file()
        and path.suffix.lower() == ".json"
        and not path.name.startswith(".")
        and path.name.lower() != "index.json"
    )
    if not json_files:
        raise ValueError(f"No site config JSON files found in {directory}")

    configs: list[WeatherStationConfig] = []
    seen_slugs: dict[str, Path] = {}
    for path in json_files:
        cfg = load_config(path, env=env)
        if cfg.site.id is None:
            cfg = cfg.model_copy(update={"site": cfg.site.model_copy(update={"id": slugify_site_id(path.stem)})})
        slug = cfg.site.slug
        if slug in seen_slugs:
            raise ValueError(f"Duplicate site id {slug!r} in {seen_slugs[slug]} and {path}")
        seen_slugs[slug] = path
        configs.append(cfg)

    return configs
