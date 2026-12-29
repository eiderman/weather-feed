"""WeatherStation: configurable multi-source weather aggregator and static JSON publisher."""

from __future__ import annotations

from typing import Any

from .alerts import (
    DEFAULT_ALERT_RULES,
    DEFAULT_ALERT_THRESHOLDS,
    AlertContext,
    AlertRule,
    AlertThresholds,
    evaluate_snapshot_alerts,
    evaluate_synthetic_alerts,
)
from .config import (
    AstronomySourceConfig,
    ConditionsConfig,
    CWOPSourceConfig,
    GitPublishConfig,
    NWSSourceConfig,
    OpenMeteoSourceConfig,
    PublishConfig,
    SiteConfig,
    SnotelSourceConfig,
    SourcesConfig,
    WeatherStationConfig,
    load_config,
    load_configs_from_dir,
    slugify_site_id,
)
from .formatting import (
    SourceStatus,
    atomic_write_text,
    parse_utc,
    round_opt,
    to_deterministic_json,
    to_utc_iso,
    utc_now,
)
from .schema import (
    SCHEMA_VERSION,
    WeatherSnapshot,
    build_json_schema,
    export_json_schema,
)


def __getattr__(name: str) -> Any:
    if name == "build_weather_snapshot":
        from .aggregator import build_weather_snapshot

        return build_weather_snapshot
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "DEFAULT_ALERT_RULES",
    "DEFAULT_ALERT_THRESHOLDS",
    "SCHEMA_VERSION",
    "AlertContext",
    "AlertRule",
    "AlertThresholds",
    "AstronomySourceConfig",
    "CWOPSourceConfig",
    "ConditionsConfig",
    "GitPublishConfig",
    "NWSSourceConfig",
    "OpenMeteoSourceConfig",
    "PublishConfig",
    "SiteConfig",
    "SnotelSourceConfig",
    "SourceStatus",
    "SourcesConfig",
    "WeatherSnapshot",
    "WeatherStationConfig",
    "atomic_write_text",
    "build_json_schema",
    "build_weather_snapshot",
    "evaluate_snapshot_alerts",
    "evaluate_synthetic_alerts",
    "export_json_schema",
    "load_config",
    "load_configs_from_dir",
    "parse_utc",
    "round_opt",
    "slugify_site_id",
    "to_deterministic_json",
    "to_utc_iso",
    "utc_now",
]
