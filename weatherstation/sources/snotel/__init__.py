"""Async SNOTEL/AWDB client, SQLite persistence, sync, summaries, and source adapter."""

from .adapter import SnotelSourceAdapter, convert_snowpack, merge_snotel_summaries
from .client import (
    DEFAULT_AWDB_BASE_URL,
    SNOTEL_FIXED_PST,
    AWDBClient,
    Duration,
    SnotelObservation,
    format_utc_timestamp,
    parse_snotel_timestamp,
)
from .exceptions import AWDBAPIError
from .store import SnotelSQLiteStore
from .summary import (
    DEFAULT_HOURLY_SUMMARY_ELEMENTS,
    DEFAULT_SUMMARY_ELEMENTS,
    HistoricalComparison,
    HistoricalMetricStats,
    SnotelDeltas,
    SnotelSummary,
    clean_hourly_series,
    summarize_observations,
    summarize_snotel_live,
    summarize_snotel_store,
)
from .sync import (
    clean_outliers,
    find_awdb_station_triplets,
    get_elements_for_duration,
    list_awdb_stations,
    replace_history,
    update_history,
)

__all__ = [
    "AWDBAPIError",
    "AWDBClient",
    "DEFAULT_AWDB_BASE_URL",
    "DEFAULT_HOURLY_SUMMARY_ELEMENTS",
    "DEFAULT_SUMMARY_ELEMENTS",
    "Duration",
    "HistoricalComparison",
    "HistoricalMetricStats",
    "SNOTEL_FIXED_PST",
    "SnotelDeltas",
    "SnotelObservation",
    "SnotelSQLiteStore",
    "SnotelSourceAdapter",
    "SnotelSummary",
    "clean_hourly_series",
    "clean_outliers",
    "convert_snowpack",
    "find_awdb_station_triplets",
    "format_utc_timestamp",
    "get_elements_for_duration",
    "list_awdb_stations",
    "merge_snotel_summaries",
    "parse_snotel_timestamp",
    "replace_history",
    "summarize_observations",
    "summarize_snotel_live",
    "summarize_snotel_store",
    "update_history",
]
