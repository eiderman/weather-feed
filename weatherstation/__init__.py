"""Core foundation, schema, NWS fusion, and unified aggregator for Old Blewett Pass."""

from .aggregator import build_weather_snapshot
from .alerts import (
    DEFAULT_ALERT_THRESHOLDS,
    AlertThresholds,
    evaluate_air_quality_alert,
    evaluate_aurora_alert,
    evaluate_heat_solar_alert,
    evaluate_meteor_shower_alerts,
    evaluate_snapshot_alerts,
    evaluate_synthetic_alerts,
    evaluate_wind_gust_alert,
)
from .config import SiteConfig, load_site_config
from .cwop import SurfaceObservation, derive_madis_station_id, fetch_cwop_observation
from .formatting import SourceStatus, round_opt, to_deterministic_json, to_utc_iso
from .nws_fusion import (
    NWSFusionResult,
    build_nws_zone_forecast,
    classify_nws_alert_category,
    deduplicate_nws_alerts,
    extract_snow_accumulations,
    extract_snow_level_feet,
    fetch_nws_fusion,
    parse_nws_zone_period,
)
from .schema import (
    SCHEMA_VERSION,
    WeatherSnapshot,
    build_json_schema,
    export_json_schema,
)

__all__ = [
    "DEFAULT_ALERT_THRESHOLDS",
    "SCHEMA_VERSION",
    "AlertThresholds",
    "NWSFusionResult",
    "SiteConfig",
    "SourceStatus",
    "SurfaceObservation",
    "WeatherSnapshot",
    "build_json_schema",
    "build_nws_zone_forecast",
    "build_weather_snapshot",
    "classify_nws_alert_category",
    "deduplicate_nws_alerts",
    "derive_madis_station_id",
    "evaluate_air_quality_alert",
    "evaluate_aurora_alert",
    "evaluate_heat_solar_alert",
    "evaluate_meteor_shower_alerts",
    "evaluate_snapshot_alerts",
    "evaluate_synthetic_alerts",
    "evaluate_wind_gust_alert",
    "export_json_schema",
    "extract_snow_accumulations",
    "extract_snow_level_feet",
    "fetch_cwop_observation",
    "fetch_nws_fusion",
    "load_site_config",
    "parse_nws_zone_period",
    "round_opt",
    "to_deterministic_json",
    "to_utc_iso",
]
