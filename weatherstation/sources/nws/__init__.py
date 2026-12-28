"""NWS zone fusion, CWOP surface helper, and source adapters wrapping `weatherstation_nws`."""

from .adapter import CWOPSourceAdapter, NWSSourceAdapter
from .cwop import ObservationStatus, SurfaceObservation, derive_madis_station_id, fetch_cwop_observation
from .fusion import (
    NWSFusionResult,
    build_nws_zone_forecast,
    classify_nws_alert_category,
    deduplicate_nws_alerts,
    extract_snow_accumulations,
    extract_snow_level_feet,
    fetch_nws_fusion,
    parse_nws_zone_period,
)

__all__ = [
    "CWOPSourceAdapter",
    "NWSFusionResult",
    "NWSSourceAdapter",
    "ObservationStatus",
    "SurfaceObservation",
    "build_nws_zone_forecast",
    "classify_nws_alert_category",
    "deduplicate_nws_alerts",
    "derive_madis_station_id",
    "extract_snow_accumulations",
    "extract_snow_level_feet",
    "fetch_cwop_observation",
    "fetch_nws_fusion",
    "parse_nws_zone_period",
]
