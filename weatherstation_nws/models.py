"""Pydantic-based typed models for NWS API responses."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field
from weatherstation_units import Length, Temperature

if TYPE_CHECKING:
    from .client import NWSClient


class _NWSModel(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)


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
            update_time=properties.get("updateTime"),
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
    observation_stations: str | None = None
    forecast_office: str | None = None
    city: str | None = None
    state: str | None = None
    timezone: str | None = None
    radar_station: str | None = None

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

    async def fetch_latest_observation(self, client: "NWSClient") -> dict[str, Any]:
        station_id = self.station_identifier or self.id.rsplit("/", 1)[-1]
        return await client.get_latest_station_observation(station_id)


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
