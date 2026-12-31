"""Versioned Pydantic v2 schema and JSON Schema export for published weather snapshots."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from weatherstation_units import CANONICAL_METRIC_UNITS

from .formatting import SourceStatus, to_deterministic_json

SCHEMA_VERSION: Literal["1.0"] = "1.0"

SyntheticAlertSeverity = Literal["info", "advisory", "watch", "warning", "prime"]
SyntheticAlertTone = Literal["hazard", "opportunity"]
NWSAlertCategory = Literal[
    "wind",
    "winter",
    "fire",
    "flood",
    "heat",
    "cold",
    "storm",
    "fog",
    "air_quality",
    "other",
]
ObservationSourceName = Literal["cwop", "snotel", "open_meteo"]
CwopStatus = Literal["active", "stale", "offline"]
SnotelDurationName = Literal["daily", "hourly"]
SnowpackTrajectoryMode = Literal["fall_persistence", "spring_meltout", "snow_free"]
DarknessKind = Literal["astronomical", "nautical", "civil"]
KpStatus = Literal["observed", "estimated", "predicted"]
MeteorShowerStatus = Literal["peak", "active", "upcoming"]
MoonInterference = Literal["low", "moderate", "high"]
GeomagneticAlertKind = Literal["watch", "warning", "alert", "summary", "other"]


class _SnapshotModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SnapshotMeta(_SnapshotModel):
    """Generation metadata for a published snapshot."""

    generated_at_utc: str
    cadence_minutes: int = 60


class LocationInfo(_SnapshotModel):
    """Target site coordinates, elevation (m), and configured upstream station/zone IDs."""

    name: str
    latitude: float
    longitude: float
    elevation: int | None = None
    timezone: str
    nws_alert_zones: list[str] = Field(default_factory=list)
    nws_snow_zones: list[str] = Field(default_factory=list)
    snotel_triplet: str | None = None
    cwop_station_id: str | None = None
    madis_station_id: str | None = None


class NWSAlertItem(_SnapshotModel):
    """Deduplicated active NWS alert with border-zone attribution."""

    id: str
    event: str | None = None
    category: NWSAlertCategory = "other"
    severity: str | None = None
    certainty: str | None = None
    urgency: str | None = None
    headline: str | None = None
    description: str | None = None
    instruction: str | None = None
    sent_utc: str | None = None
    onset_utc: str | None = None
    effective_utc: str | None = None
    expires_utc: str | None = None
    ends_utc: str | None = None
    area_desc: str | None = None
    sender_name: str | None = None
    zones: list[str] = Field(default_factory=list)


class SyntheticAlert(_SnapshotModel):
    """Cross-source synthetic alert (populated by weatherstation.alerts in Phase 6)."""

    id: str
    category: str
    severity: SyntheticAlertSeverity
    tone: SyntheticAlertTone = "hazard"
    title: str
    summary: str
    valid_from_utc: str | None = None
    valid_until_utc: str | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)


class AlertsSection(_SnapshotModel):
    """Union of NWS border-zone alerts and synthetic alerts."""

    nws: list[NWSAlertItem] = Field(default_factory=list)
    synthetic: list[SyntheticAlert] = Field(default_factory=list)


class ResolvedMetric(_SnapshotModel):
    """Pre-interpreted scalar metric with winning source attribution."""

    value: float | None = None
    source: ObservationSourceName | None = None
    is_fallback: bool = False
    observed_at_utc: str | None = None


class ResolvedWind(_SnapshotModel):
    """Pre-interpreted wind observation with winning source attribution (m/s, degrees)."""

    speed: float | None = None
    gusts: float | None = None
    direction: float | None = None
    direction_cardinal: str | None = None
    source: ObservationSourceName | None = None
    is_fallback: bool = False
    observed_at_utc: str | None = None


class ResolvedTempRange(_SnapshotModel):
    """Pre-interpreted min/max temperature range (e.g., yesterday's extremes in °C)."""

    min: float | None = None
    max: float | None = None
    source: ObservationSourceName | None = None
    is_fallback: bool = False
    observed_at_utc: str | None = None


class CurrentConditions(_SnapshotModel):
    """Pre-interpreted current conditions and solar/heat telemetry in canonical metric units."""

    temperature: ResolvedMetric = Field(default_factory=ResolvedMetric)
    apparent_temperature: ResolvedMetric = Field(default_factory=ResolvedMetric)
    snow_depth: ResolvedMetric = Field(default_factory=ResolvedMetric)
    rain: ResolvedMetric = Field(default_factory=ResolvedMetric)
    precip_today: ResolvedMetric = Field(default_factory=ResolvedMetric)
    precip_yesterday: ResolvedMetric = Field(default_factory=ResolvedMetric)
    water_year_precip: ResolvedMetric = Field(default_factory=ResolvedMetric)
    wind: ResolvedWind = Field(default_factory=ResolvedWind)
    yesterday_temperature: ResolvedTempRange = Field(default_factory=ResolvedTempRange)
    relative_humidity: float | None = None
    dew_point: float | None = None
    wet_bulb_temperature: float | None = None
    pressure: float | None = None
    freezing_level_height: float | None = None
    cloud_cover: float | None = None
    cloud_cover_low: float | None = None
    cloud_cover_mid: float | None = None
    cloud_cover_high: float | None = None
    shortwave_radiation: float | None = None
    direct_radiation: float | None = None
    direct_normal_irradiance: float | None = None
    uv_index: float | None = None
    uv_index_clear_sky: float | None = None
    weather_code: int | None = None
    weather_description: str | None = None
    cwop_status: CwopStatus | None = None
    winter_rain_override_active: bool = False


class NWSZonePeriod(_SnapshotModel):
    """Single NWS zone forecast period with extracted snow-level and accumulation details."""

    number: int | None = None
    name: str | None = None
    detailed_forecast: str | None = None
    snow_mentioned: bool = False
    snow_level_mentions_m: list[float] = Field(default_factory=list)
    snow_level_min_m: float | None = None
    snow_level_in_focus: bool = False
    snow_accumulation_mentions: list[str] = Field(default_factory=list)


class NWSZoneForecast(_SnapshotModel):
    """Zone forecast for a single NWS forecast zone (e.g. WAZ522 or WAZ048)."""

    zone_id: str
    zone_name: str | None = None
    forecast_office: str | None = None
    updated_at_utc: str | None = None
    periods: list[NWSZonePeriod] = Field(default_factory=list)


class HourlyForecastItem(_SnapshotModel):
    """Single hourly elevation-adjusted forecast point from Open-Meteo (metric)."""

    time_utc: str
    temperature: float | None = None
    apparent_temperature: float | None = None
    relative_humidity: float | None = None
    dew_point: float | None = None
    wind_speed: float | None = None
    wind_gusts: float | None = None
    wind_direction: float | None = None
    wind_direction_cardinal: str | None = None
    precipitation: float | None = None
    precipitation_probability: float | None = None
    snowfall: float | None = None
    snow_depth: float | None = None
    freezing_level_height: float | None = None
    cloud_cover: float | None = None
    cloud_cover_low: float | None = None
    cloud_cover_mid: float | None = None
    cloud_cover_high: float | None = None
    shortwave_radiation: float | None = None
    direct_radiation: float | None = None
    direct_normal_irradiance: float | None = None
    uv_index: float | None = None
    uv_index_clear_sky: float | None = None
    wet_bulb_temperature: float | None = None
    weather_code: int | None = None
    weather_description: str | None = None


class DailyForecastItem(_SnapshotModel):
    """Single daily elevation-adjusted forecast point from Open-Meteo (metric)."""

    date: str
    temperature_max: float | None = None
    temperature_min: float | None = None
    daytime_temperature_max: float | None = None
    overnight_temperature_min: float | None = None
    apparent_temperature_max: float | None = None
    apparent_temperature_min: float | None = None
    precipitation_sum: float | None = None
    snowfall_sum: float | None = None
    precipitation_probability_max: float | None = None
    wind_speed_max: float | None = None
    wind_gusts_max: float | None = None
    uv_index_max: float | None = None
    uv_index_clear_sky_max: float | None = None
    sunrise_utc: str | None = None
    sunset_utc: str | None = None
    weather_code: int | None = None
    weather_description: str | None = None


class ForecastSection(_SnapshotModel):
    """Combined forecast data: Open-Meteo primary + NWS border-zone comparison."""

    primary_source: Literal["open_meteo"] = "open_meteo"
    nws_zones: dict[str, NWSZoneForecast] = Field(default_factory=dict)
    open_meteo_hourly: list[HourlyForecastItem] = Field(default_factory=list)
    open_meteo_daily: list[DailyForecastItem] = Field(default_factory=list)


class SnotelCurrentMetrics(_SnapshotModel):
    """Latest cleaned SNOTEL measurements in canonical metric units."""

    station_triplet: str
    duration: SnotelDurationName = "daily"
    observed_at_utc: str | None = None
    snow_depth: float | None = None
    swe: float | None = None
    temperature_obs: float | None = None
    temperature_max: float | None = None
    temperature_min: float | None = None
    precip_accum: float | None = None
    water_year_precip: float | None = None
    precip_today: float | None = None
    precip_yesterday: float | None = None


class SnotelDeltasItem(_SnapshotModel):
    """24h / 48h / 72h snowpack and precipitation deltas (snow depth in m, SWE/precip in mm)."""

    snow_depth_24h: float | None = None
    snow_depth_48h: float | None = None
    snow_depth_72h: float | None = None
    swe_24h: float | None = None
    swe_48h: float | None = None
    swe_72h: float | None = None
    precip_24h: float | None = None
    precip_48h: float | None = None
    precip_72h: float | None = None


class HistoricalMetricItem(_SnapshotModel):
    """Historical day-of-year statistics for a single snowpack metric."""

    current: float | None = None
    median: float | None = None
    min: float | None = None
    max: float | None = None
    percent_of_median: float | None = None
    percentile: float | None = None
    sample_years: int = 0


class HistoricalComparisonItem(_SnapshotModel):
    """Day-of-year (±window_days) historical comparison from local SQLite."""

    target_month_day: str
    window_days: int = 3
    snow_depth: HistoricalMetricItem | None = None
    swe: HistoricalMetricItem | None = None
    precip: HistoricalMetricItem | None = None


class DateQuantiles(_SnapshotModel):
    """Historical date quantiles (`MM-DD` or `YYYY-MM-DD`)."""

    earliest: str | None = None
    p25: str | None = None
    median: str | None = None
    p75: str | None = None
    latest: str | None = None
    sample_years: int = 0


class MeltoutDateForecast(_SnapshotModel):
    """Ensemble melt-out date percentiles (`YYYY-MM-DD`)."""

    p10: str | None = None
    p25: str | None = None
    median: str | None = None
    p75: str | None = None
    p90: str | None = None


class ValueQuantiles(_SnapshotModel):
    """Historical scalar value quantiles."""

    min: float | None = None
    p25: float | None = None
    median: float | None = None
    p75: float | None = None
    max: float | None = None
    sample_years: int = 0


class SnowpackCalibration(_SnapshotModel):
    """Self-calibrated degree-day and rain-on-snow melt parameters (metric)."""

    mf_fall_mm_per_c: float
    mf_mar_mm_per_c: float
    mf_may_mm_per_c: float
    ros_factor: float
    t0_c: float
    tsnow_c: float


class SnowpackOutlook(_SnapshotModel):
    """Compact live snowpack persistence/melt-out headline summary."""

    mode: SnowpackTrajectoryMode
    as_of_date: str
    current_swe_mm: float | None = None
    forecast_days_used: int = 0
    ensemble_years: list[int] = Field(default_factory=list)
    temp_regime_shift_c: float | None = None
    melt_off_probability: float | None = None
    expected_melt_off_date: str | None = None
    predicted_meltout_date: MeltoutDateForecast | None = None


class SnowpackFan(_SnapshotModel):
    """Forward ensemble SWE trajectory fan (mm) starting at `start_date`."""

    start_date: str
    p25: list[float]
    median: list[float]
    p75: list[float]


class SnowpackTrajectory(_SnapshotModel):
    """Forward ESP snowpack trajectory, headline outlook, and fitted model parameters."""

    outlook: SnowpackOutlook
    swe_fan_mm: SnowpackFan | None = None
    calibration: SnowpackCalibration | None = None


class SnowpackSeasonStats(_SnapshotModel):
    """Trailing-baseline season-boundary quantiles and POR trends."""

    baseline_window_years: list[int]
    sustained_onset: DateQuantiles
    current_wy_onset: str | None = None
    peak_swe_date: DateQuantiles
    peak_swe_mm: ValueQuantiles
    current_wy_peak_swe_mm: float | None = None
    current_wy_peak_date: str | None = None
    melt_out: DateQuantiles
    melt_out_trend_days_per_decade: float | None = None
    onset_trend_days_per_decade: float | None = None


class SweChartSeries(_SnapshotModel):
    """366-slot water-year SWE chart series (mm, Oct 1–Sep 30 incl. Feb 29)."""

    por_min: list[float | None]
    por_max: list[float | None]
    p10: list[float | None]
    p30: list[float | None]
    median: list[float | None]
    mean: list[float | None]
    p70: list[float | None]
    p90: list[float | None]
    current_wy: list[float | None]
    previous_wy: list[float | None]


class SnowDepthChartSeries(_SnapshotModel):
    """366-slot water-year snow depth chart series (m, Oct 1–Sep 30 incl. Feb 29)."""

    median: list[float | None]
    current_wy: list[float | None]
    previous_wy: list[float | None]


class SnowpackHistoryMeta(_SnapshotModel):
    """Generation metadata for a companion `<slug>.snowpack.json` file."""

    generated_at_utc: str
    as_of_date: str
    station_triplet: str
    water_year: int
    por_start_year: int
    por_end_year: int
    por_year_count: int
    baseline_start_year: int
    baseline_end_year: int
    baseline_year_count: int


class SnowpackHistorySnapshot(_SnapshotModel):
    """Companion water-year snowpack chart, season stats, and forward ESP trajectory."""

    schema_version: Literal["1.0"] = SCHEMA_VERSION
    units: dict[str, str] = Field(
        default_factory=lambda: {"swe": "mm", "snow_depth": "m", "temperature": "C"}
    )
    meta: SnowpackHistoryMeta
    water_year_days: list[str]
    swe_mm: SweChartSeries
    snow_depth_m: SnowDepthChartSeries | None = None
    season_stats: SnowpackSeasonStats
    trajectory: SnowpackTrajectory | None = None


class SnowpackSection(_SnapshotModel):
    """SNOTEL current snowpack, multi-day deltas, and optional historical comparison."""

    snotel_current: SnotelCurrentMetrics | None = None
    deltas: SnotelDeltasItem = Field(default_factory=SnotelDeltasItem)
    historical_comparison: HistoricalComparisonItem | None = None
    outlook: SnowpackOutlook | None = None
    history_file: str | None = None


class AirQualityPointItem(_SnapshotModel):
    """Single air-quality observation or forecast point (µg/m³ for particulates/gases)."""

    time_utc: str
    us_aqi: float | None = None
    pm2_5: float | None = None
    pm10: float | None = None
    ozone: float | None = None
    dust: float | None = None


class AirQualitySection(_SnapshotModel):
    """Current and hourly wildfire smoke / air quality metrics from Open-Meteo."""

    observed_at_utc: str | None = None
    us_aqi: float | None = None
    pm2_5: float | None = None
    pm10: float | None = None
    ozone: float | None = None
    dust: float | None = None
    hourly: list[AirQualityPointItem] = Field(default_factory=list)


class KpForecastItem(_SnapshotModel):
    """Single 3-hour planetary K-index observation or prediction."""

    time_utc: str
    kp: float
    status: KpStatus
    noaa_scale: str | None = None
    in_darkness: bool | None = None


class GeomagneticAlertItem(_SnapshotModel):
    """Active geomagnetic watch, warning, or alert from NOAA SWPC."""

    product_id: str
    issue_time_utc: str
    headline: str
    message: str
    valid_from_utc: str | None = None
    valid_to_utc: str | None = None
    kind: GeomagneticAlertKind = "other"
    g_scale: int | None = None
    daily_g_scale: dict[str, int] = Field(default_factory=dict)


class OvationSummaryItem(_SnapshotModel):
    """Local and northern-horizon aurora probabilities from NOAA OVATION."""

    site_lon_360: int
    site_lat: int
    observation_time_utc: str | None = None
    forecast_time_utc: str | None = None
    overhead_probability: int | None = None
    north_horizon_max_probability: int | None = None


class SolarWindItem(_SnapshotModel):
    """Latest real-time solar wind IMF Bz (nT) and speed (km/s) summary."""

    observed_at_utc: str | None = None
    bz_gsm_nt: float | None = None
    bt_nt: float | None = None
    speed_kms: float | None = None
    density_p_cm3: float | None = None
    source: str | None = None


class AuroraVisibilityThresholds(_SnapshotModel):
    """Latitude-adjusted minimum geomagnetic activity for a visible aurora at the site."""

    kp_min: float
    kp_prime_min: float
    g_scale_min: int
    g_scale_prime_min: int


class AuroraSection(_SnapshotModel):
    """Aggregated aurora and geomagnetic snapshot from NOAA SWPC."""

    fetched_at_utc: str
    observed_kp: float | None = None
    observed_kp_time_utc: str | None = None
    current_g_scale: int | None = None
    current_g_text: str | None = None
    forecast_g_scale_max: int | None = None
    forecast_kp_max: float | None = None
    kp_forecast: list[KpForecastItem] = Field(default_factory=list)
    active_alerts: list[GeomagneticAlertItem] = Field(default_factory=list)
    ovation: OvationSummaryItem | None = None
    visibility_thresholds: AuroraVisibilityThresholds | None = None
    solar_wind: SolarWindItem | None = None
    feed_errors: dict[str, str] = Field(default_factory=dict)


class DarknessWindowItem(_SnapshotModel):
    """Continuous local nighttime darkness window across midnight (UTC)."""

    start_utc: str
    end_utc: str
    kind: DarknessKind
    local_date: str | None = None
    moon_illumination_pct: float | None = None
    moon_up_fraction: float | None = None


class SunMoonItem(_SnapshotModel):
    """Sunrise/sunset, twilight, tonight's darkness window, and moon state."""

    local_date: str
    timezone_name: str
    sunrise_utc: str | None = None
    sunset_utc: str | None = None
    civil_dawn_utc: str | None = None
    civil_dusk_utc: str | None = None
    nautical_dawn_utc: str | None = None
    nautical_dusk_utc: str | None = None
    astronomical_dawn_utc: str | None = None
    astronomical_dusk_utc: str | None = None
    darkness_window: DarknessWindowItem | None = None
    moonrise_utc: str | None = None
    moonset_utc: str | None = None
    moon_phase_days: float
    moon_phase_name: str
    moon_illumination_pct: float


class MeteorShowerItem(_SnapshotModel):
    """Active or upcoming major Northern Hemisphere meteor shower."""

    code: str
    name: str
    active_start: str
    active_end: str
    peak_date: str
    peak_utc: str | None = None
    peak_duration_hours: float = 24.0
    peak_overlaps_darkness: bool | None = None
    peak_darkness_window: DarknessWindowItem | None = None
    peak_occurs_in_darkness: bool | None = None
    zhr: int
    status: MeteorShowerStatus
    days_to_peak: int
    moon_illumination_pct: float
    moon_interference: MoonInterference
    viewing_note: str
    details_url: str


class LunarTimesItem(_SnapshotModel):
    """UTC moonrise/moonset times for a single local calendar date."""

    local_date: str
    moonrise_utc: str | None = None
    moonset_utc: str | None = None


class AstronomySection(_SnapshotModel):
    """Local sun/moon darkness windows and active/upcoming meteor showers."""

    sun_moon: SunMoonItem | None = None
    upcoming_darkness_windows: list[DarknessWindowItem] = Field(default_factory=list)
    upcoming_lunar_times: list[LunarTimesItem] = Field(default_factory=list)
    meteor_showers: list[MeteorShowerItem] = Field(default_factory=list)


class MountainPassSection(_SnapshotModel):
    """Placeholder for Phase 10 WSDOT Blewett Pass restrictions and NWAC avalanche danger."""

    model_config = ConfigDict(extra="allow", frozen=True)


class WeatherSnapshot(_SnapshotModel):
    """Published Old Blewett Pass weather snapshot (pure metric, UTC ISO-8601 timestamps)."""

    schema_version: Literal["1.0"] = SCHEMA_VERSION
    units: dict[str, str] = Field(default_factory=lambda: dict(CANONICAL_METRIC_UNITS))
    meta: SnapshotMeta
    location: LocationInfo
    source_status: dict[str, SourceStatus] = Field(default_factory=dict)
    alerts: AlertsSection = Field(default_factory=AlertsSection)
    current: CurrentConditions = Field(default_factory=CurrentConditions)
    forecast: ForecastSection = Field(default_factory=ForecastSection)
    snowpack: SnowpackSection | None = None
    air_quality: AirQualitySection | None = None
    aurora: AuroraSection | None = None
    astronomy: AstronomySection | None = None
    mountain_pass: MountainPassSection | None = None


def build_json_schema() -> dict[str, Any]:
    """Return the Pydantic-generated JSON Schema dictionary for WeatherSnapshot."""
    return WeatherSnapshot.model_json_schema()


def export_json_schema(output_path: str | Path) -> Path:
    """Write deterministic WeatherSnapshot JSON Schema to disk."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(to_deterministic_json(build_json_schema()), encoding="utf-8")
    return path
