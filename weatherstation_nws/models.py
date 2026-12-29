"""Pydantic-based typed models for NWS API responses."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field
from weatherstation_units import Length, Pressure, Speed, Temperature

if TYPE_CHECKING:
    from .client import NWSClient


class _NWSModel(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True, arbitrary_types_allowed=True)


def _parse_utc_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_value_unit_qc(properties: dict[str, Any], key: str) -> tuple[Any, str | None, str | None]:
    raw = properties.get(key)
    if not isinstance(raw, dict):
        return None, None, None
    qc = raw.get("qualityControl")
    qc_str = str(qc).strip() if qc is not None and str(qc).strip() else None
    return raw.get("value"), raw.get("unitCode"), qc_str


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _as_list(value: list[str] | str | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


class ForecastPeriod(_NWSModel):
    number: int | None = None
    name: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    is_daytime: bool
    temperature: int | None = None
    temperature_unit: str | None = None
    temperature_trend: str | None = None
    probability_of_precipitation: int | None = None
    wind_speed: str | None = None
    wind_direction: str | None = None
    icon: str | None = None
    short_forecast: str | None = None
    detailed_forecast: str | None = None

    @property
    def temperature_quantity(self) -> Temperature | None:
        return Temperature.from_optional(self.temperature, self.temperature_unit)

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "ForecastPeriod":
        pop = payload.get("probabilityOfPrecipitation") or {}
        return cls(
            number=int(payload["number"]) if payload.get("number") is not None else None,
            name=payload.get("name"),
            start_time=payload.get("startTime") or payload.get("detailedStartTime"),
            end_time=payload.get("endTime") or payload.get("detailedEndTime"),
            is_daytime=bool(payload.get("isDaytime", False)),
            temperature=payload.get("temperature"),
            temperature_unit=payload.get("temperatureUnit"),
            temperature_trend=payload.get("temperatureTrend"),
            probability_of_precipitation=pop.get("value"),
            wind_speed=payload.get("windSpeed"),
            wind_direction=payload.get("windDirection"),
            icon=payload.get("icon"),
            short_forecast=payload.get("shortForecast"),
            detailed_forecast=payload.get("detailedForecast"),
        )


class Forecast(_NWSModel):
    units: str | None = None
    generated_at: str | None = None
    update_time: str | None = None
    valid_times: str | None = None
    elevation_unit_code: str | None = None
    elevation_value: float | None = None
    periods: list[ForecastPeriod]

    @property
    def elevation(self) -> Length | None:
        return Length.from_optional(self.elevation_value, self.elevation_unit_code)

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "Forecast":
        properties = payload.get("properties") or {}
        elevation = properties.get("elevation") or {}
        periods_payload = properties.get("periods") or []
        return cls(
            units=properties.get("units"),
            generated_at=properties.get("generatedAt"),
            update_time=properties.get("updateTime") or properties.get("updated"),
            valid_times=properties.get("validTimes"),
            elevation_unit_code=elevation.get("unitCode"),
            elevation_value=elevation.get("value"),
            periods=[ForecastPeriod.from_api(period) for period in periods_payload],
        )


class PointReference(_NWSModel):
    latitude: float
    longitude: float
    grid_id: str
    grid_x: int
    grid_y: int
    forecast: str
    forecast_hourly: str
    forecast_grid_data: str
    forecast_zone: str | None = None
    observation_stations: str | None = None
    forecast_office: str | None = None
    city: str | None = None
    state: str | None = None
    timezone: str | None = None
    radar_station: str | None = None

    @property
    def forecast_zone_id(self) -> str | None:
        """Extract the NWS forecast zone code (e.g. 'WAZ522') from `forecast_zone` URL."""
        if not self.forecast_zone:
            return None
        cleaned = self.forecast_zone.strip().rstrip("/")
        if not cleaned:
            return None
        return cleaned.rsplit("/", 1)[-1].upper() or None

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "PointReference":
        properties = payload.get("properties") or {}
        relative_location = properties.get("relativeLocation") or {}
        city_info = relative_location.get("properties") or {}
        coordinates = payload.get("geometry", {}).get("coordinates") or []

        if len(coordinates) >= 2:
            longitude = float(coordinates[0])
            latitude = float(coordinates[1])
        else:
            point_id = str(payload.get("@id") or payload.get("id") or "")
            marker = "/points/"
            if marker not in point_id:
                raise ValueError("Point payload did not include geometry coordinates or parseable @id")
            lat_lon = point_id.split(marker, 1)[1].split("/", 1)[0]
            lat_text, lon_text = lat_lon.split(",", 1)
            latitude = float(lat_text)
            longitude = float(lon_text)

        return cls(
            latitude=latitude,
            longitude=longitude,
            grid_id=str(properties["gridId"]),
            grid_x=int(properties["gridX"]),
            grid_y=int(properties["gridY"]),
            forecast=str(properties["forecast"]),
            forecast_hourly=str(properties["forecastHourly"]),
            forecast_grid_data=str(properties["forecastGridData"]),
            forecast_zone=properties.get("forecastZone"),
            observation_stations=properties.get("observationStations"),
            forecast_office=properties.get("forecastOffice"),
            city=city_info.get("city"),
            state=city_info.get("state"),
            timezone=properties.get("timeZone"),
            radar_station=properties.get("radarStation"),
        )

    async def fetch_forecast(self, client: "NWSClient") -> Forecast:
        return await client.get_forecast_by_grid(self.grid_id, self.grid_x, self.grid_y)

    async def fetch_hourly_forecast(self, client: "NWSClient") -> Forecast:
        return await client.get_hourly_forecast_by_grid(self.grid_id, self.grid_x, self.grid_y)

    async def fetch_stations(self, client: "NWSClient") -> list["Station"]:
        if not self.observation_stations:
            raise ValueError("Point payload did not include observation stations URL")
        return await client.get_stations_from_url(self.observation_stations)


class Alert(_NWSModel):
    id: str
    event: str | None = None
    severity: str | None = None
    certainty: str | None = None
    urgency: str | None = None
    status: str | None = None
    message_type: str | None = None
    headline: str | None = None
    description: str | None = None
    instruction: str | None = None
    sent: str | None = None
    onset: str | None = None
    effective: str | None = None
    expires: str | None = None
    ends: str | None = None
    area_desc: str | None = None
    sender_name: str | None = None

    @classmethod
    def from_api(cls, feature: dict[str, Any]) -> "Alert":
        properties = feature.get("properties") or {}
        return cls(
            id=str(feature.get("id") or feature.get("@id") or ""),
            event=properties.get("event"),
            severity=properties.get("severity"),
            certainty=properties.get("certainty"),
            urgency=properties.get("urgency"),
            status=properties.get("status"),
            message_type=properties.get("messageType"),
            headline=properties.get("headline"),
            description=properties.get("description"),
            instruction=properties.get("instruction"),
            sent=properties.get("sent"),
            onset=properties.get("onset"),
            effective=properties.get("effective"),
            expires=properties.get("expires"),
            ends=properties.get("ends"),
            area_desc=properties.get("areaDesc"),
            sender_name=properties.get("senderName"),
        )


class Zone(_NWSModel):
    id: str
    zone_type: str | None = None
    name: str | None = None
    state: str | None = None
    forecast_offices: list[str] = Field(default_factory=list)
    observation_stations: list[str] = Field(default_factory=list)
    awips_location_identifier: str | None = None
    cwa: list[str] = Field(default_factory=list)
    effective_date: str | None = None
    expiration_date: str | None = None
    grid_id: str | None = None
    radar_station: str | None = None
    time_zone: list[str] = Field(default_factory=list)
    api_id: str | None = None
    api_type: str | None = None
    geometry: dict[str, Any] | None = None
    raw_payload: dict[str, Any] | None = None

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "Zone":
        properties = payload.get("properties") or {}
        offices = properties.get("forecastOffices")
        if offices is None:
            office = properties.get("forecastOffice")
            offices = [office] if office else []
        return cls(
            id=str(properties.get("id") or payload.get("id") or ""),
            zone_type=properties.get("type"),
            name=properties.get("name"),
            state=properties.get("state"),
            forecast_offices=offices,
            observation_stations=_as_list(properties.get("observationStations")),
            awips_location_identifier=properties.get("awipsLocationIdentifier"),
            cwa=_as_list(properties.get("cwa")),
            effective_date=properties.get("effectiveDate"),
            expiration_date=properties.get("expirationDate"),
            grid_id=properties.get("gridIdentifier"),
            radar_station=properties.get("radarStation"),
            time_zone=_as_list(properties.get("timeZone")),
            api_id=properties.get("@id"),
            api_type=properties.get("@type"),
            geometry=payload.get("geometry"),
            raw_payload=payload,
        )

    @property
    def grid_identifier(self) -> str | None:
        """Backward-compatible alias for `grid_id`."""
        return self.grid_id

    async def fetch_forecast(self, client: "NWSClient") -> Forecast:
        zone_type = self.zone_type or "forecast"
        return await client.get_zone_forecast(zone_type, self.id)

    async def fetch_stations(self, client: "NWSClient") -> list["Station"]:
        if not self.observation_stations:
            raise ValueError("Zone payload did not include observation stations URL")
        return await client.get_stations_from_url(self.observation_stations[0])


class Station(_NWSModel):
    id: str
    station_identifier: str | None = None
    name: str | None = None
    time_zone: str | None = None

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "Station":
        properties = payload.get("properties") or {}
        return cls(
            id=str(payload.get("id") or payload.get("@id") or ""),
            station_identifier=properties.get("stationIdentifier"),
            name=properties.get("name"),
            time_zone=properties.get("timeZone"),
        )

    async def fetch_latest_observation(self, client: "NWSClient") -> "StationObservation":
        station_id = self.station_identifier or self.id.rsplit("/", 1)[-1]
        return await client.get_latest_station_observation(station_id)


class StationObservation(_NWSModel):
    id: str
    station_id: str | None = None
    station_name: str | None = None
    provider: str | None = None
    timestamp: datetime | None = None
    text_description: str | None = None
    elevation: Length | None = None
    temperature: Temperature | None = None
    dewpoint: Temperature | None = None
    relative_humidity: float | None = None
    wind_direction: float | None = None
    wind_speed: Speed | None = None
    wind_gust: Speed | None = None
    barometric_pressure: Pressure | None = None
    sea_level_pressure: Pressure | None = None
    precip_last_hour: Length | None = None
    quality_control: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "StationObservation":
        properties = payload.get("properties") or {}

        station_id = properties.get("stationId")
        if not station_id:
            station_url = properties.get("station")
            if isinstance(station_url, str) and station_url.strip():
                station_id = station_url.rstrip("/").rsplit("/", 1)[-1]

        qc_flags: dict[str, str] = {}

        elev_val, elev_unit, _ = _extract_value_unit_qc(properties, "elevation")
        temp_val, temp_unit, temp_qc = _extract_value_unit_qc(properties, "temperature")
        dew_val, dew_unit, dew_qc = _extract_value_unit_qc(properties, "dewpoint")
        rh_val, _, rh_qc = _extract_value_unit_qc(properties, "relativeHumidity")
        wdir_val, _, wdir_qc = _extract_value_unit_qc(properties, "windDirection")
        wspd_val, wspd_unit, wspd_qc = _extract_value_unit_qc(properties, "windSpeed")
        wgst_val, wgst_unit, wgst_qc = _extract_value_unit_qc(properties, "windGust")
        baro_val, baro_unit, baro_qc = _extract_value_unit_qc(properties, "barometricPressure")
        slp_val, slp_unit, slp_qc = _extract_value_unit_qc(properties, "seaLevelPressure")
        p1h_val, p1h_unit, p1h_qc = _extract_value_unit_qc(properties, "precipitationLastHour")

        for field_name, qc_val in (
            ("temperature", temp_qc),
            ("dewpoint", dew_qc),
            ("relative_humidity", rh_qc),
            ("wind_direction", wdir_qc),
            ("wind_speed", wspd_qc),
            ("wind_gust", wgst_qc),
            ("barometric_pressure", baro_qc),
            ("sea_level_pressure", slp_qc),
            ("precip_last_hour", p1h_qc),
        ):
            if qc_val is not None:
                qc_flags[field_name] = qc_val

        raw_desc = properties.get("textDescription")
        text_description = str(raw_desc).strip() if isinstance(raw_desc, str) and raw_desc.strip() else None

        raw_provider = properties.get("provider")
        provider = str(raw_provider).strip() if isinstance(raw_provider, str) and raw_provider.strip() else None

        return cls(
            id=str(payload.get("id") or properties.get("@id") or ""),
            station_id=str(station_id) if station_id else None,
            station_name=properties.get("stationName"),
            provider=provider,
            timestamp=_parse_utc_timestamp(properties.get("timestamp")),
            text_description=text_description,
            elevation=Length.from_optional(elev_val, elev_unit),
            temperature=Temperature.from_optional(temp_val, temp_unit),
            dewpoint=Temperature.from_optional(dew_val, dew_unit),
            relative_humidity=_optional_float(rh_val),
            wind_direction=_optional_float(wdir_val),
            wind_speed=Speed.from_optional(wspd_val, wspd_unit),
            wind_gust=Speed.from_optional(wgst_val, wgst_unit),
            barometric_pressure=Pressure.from_optional(baro_val, baro_unit),
            sea_level_pressure=Pressure.from_optional(slp_val, slp_unit),
            precip_last_hour=Length.from_optional(p1h_val, p1h_unit),
            quality_control=qc_flags,
        )


class ProductSummary(_NWSModel):
    id: str
    issuing_office: str | None = None
    product_code: str | None = None
    product_name: str | None = None
    issue_time: str | None = None

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "ProductSummary":
        return cls(
            id=str(payload.get("@id") or payload.get("id") or ""),
            issuing_office=payload.get("issuingOffice"),
            product_code=payload.get("productCode"),
            product_name=payload.get("productName"),
            issue_time=payload.get("issueTime"),
        )

    async def fetch_full_product(self, client: "NWSClient") -> "ProductText":
        return await client.get_product(self.id.rsplit("/", 1)[-1])


class ProductText(_NWSModel):
    id: str
    product_text: str | None = None
    issuance_time: str | None = None

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "ProductText":
        return cls(
            id=str(payload.get("id") or payload.get("@id") or ""),
            product_text=payload.get("productText"),
            issuance_time=payload.get("issuanceTime"),
        )
