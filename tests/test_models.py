import asyncio

import pytest

from weatherstation_nws.models import (
    Alert,
    Forecast,
    PointReference,
    ProductSummary,
    Station,
    Zone,
)


def test_point_reference_parsing() -> None:
    payload = {
        "@id": "https://api.weather.gov/points/39.7456,-97.0892",
        "geometry": {"coordinates": [-97.0892, 39.7456]},
        "properties": {
            "gridId": "TOP",
            "gridX": 31,
            "gridY": 80,
            "forecast": "https://api.weather.gov/gridpoints/TOP/31,80/forecast",
            "forecastHourly": "https://api.weather.gov/gridpoints/TOP/31,80/forecast/hourly",
            "forecastGridData": "https://api.weather.gov/gridpoints/TOP/31,80",
            "observationStations": "https://api.weather.gov/gridpoints/TOP/31,80/stations",
            "forecastOffice": "https://api.weather.gov/offices/TOP",
            "timeZone": "America/Chicago",
            "radarStation": "KTWX",
            "relativeLocation": {"properties": {"city": "Linn", "state": "KS"}},
        },
    }
    point = PointReference.from_api(payload)
    assert point.grid_id == "TOP"
    assert point.grid_x == 31
    assert point.city == "Linn"


def test_forecast_parsing() -> None:
    payload = {
        "properties": {
            "units": "us",
            "generatedAt": "2026-02-21T14:00:00+00:00",
            "updateTime": "2026-02-21T13:30:00+00:00",
            "validTimes": "2026-02-21T08:00:00+00:00/P7DT1H",
            "elevation": {"unitCode": "wmoUnit:m", "value": 365.1},
            "periods": [
                {
                    "number": 1,
                    "name": "Today",
                    "startTime": "2026-02-21T08:00:00-06:00",
                    "endTime": "2026-02-21T18:00:00-06:00",
                    "isDaytime": True,
                    "temperature": 41,
                    "temperatureUnit": "F",
                    "probabilityOfPrecipitation": {"value": 10},
                    "windSpeed": "10 mph",
                    "windDirection": "NW",
                    "shortForecast": "Mostly Sunny",
                    "detailedForecast": "Mostly sunny, with a high near 41.",
                }
            ],
        }
    }
    forecast = Forecast.from_api(payload)
    assert forecast.units == "us"
    assert forecast.elevation is not None
    assert forecast.elevation.m == pytest.approx(365.1)
    assert len(forecast.periods) == 1
    assert forecast.periods[0].name == "Today"
    assert forecast.periods[0].temperature_quantity is not None
    assert forecast.periods[0].temperature_quantity.c == pytest.approx(5.0)


def test_alert_collection_parsing() -> None:
    payload = {
        "features": [
            {
                "id": "https://api.weather.gov/alerts/abc",
                "properties": {
                    "event": "Wind Advisory",
                    "severity": "Moderate",
                    "certainty": "Likely",
                    "urgency": "Expected",
                },
            }
        ]
    }
    alerts = [Alert.from_api(item) for item in payload["features"]]
    assert len(alerts) == 1
    assert alerts[0].event == "Wind Advisory"


def test_zone_station_product_collections() -> None:
    zone_payload = {
        "geometry": {"type": "Polygon", "coordinates": []},
        "properties": {
            "id": "KSZ001",
            "type": "forecast",
            "name": "Test Zone",
            "forecastOffices": ["https://api.weather.gov/offices/TOP"],
            "observationStations": ["https://api.weather.gov/zones/forecast/KSZ001/stations"],
            "awipsLocationIdentifier": "KSZ001",
            "cwa": ["TOP"],
            "effectiveDate": "2026-02-22T00:00:00+00:00",
            "expirationDate": "2026-12-31T23:59:59+00:00",
            "gridIdentifier": "TOP31",
            "radarStation": "KTWX",
            "timeZone": ["America/Chicago"],
            "@id": "https://api.weather.gov/zones/forecast/KSZ001",
            "@type": "wx:Zone",
        },
    }
    station_payload = {"id": "https://api.weather.gov/stations/KXYZ", "properties": {"stationIdentifier": "KXYZ"}}
    product_payload = {"@id": "https://api.weather.gov/products/ABC123", "productCode": "SPS"}
    zone = Zone.from_api(zone_payload)
    station = Station.from_api(station_payload)
    product = ProductSummary.from_api(product_payload)
    assert zone.id == "KSZ001"
    assert zone.forecast_offices == ["https://api.weather.gov/offices/TOP"]
    assert zone.raw_payload is not None
    assert zone.raw_payload.get("geometry", {}).get("type") == "Polygon"
    assert station.station_identifier == "KXYZ"
    assert product.product_code == "SPS"


def test_point_fetch_forecast_helper() -> None:
    class _FakeClient:
        async def get_forecast_by_grid(self, office: str, x: int, y: int) -> str:
            return f"{office}-{x}-{y}"

    point = PointReference(
        latitude=39.0,
        longitude=-97.0,
        grid_id="TOP",
        grid_x=31,
        grid_y=80,
        forecast="x",
        forecast_hourly="y",
        forecast_grid_data="z",
    )
    result = asyncio.run(point.fetch_forecast(_FakeClient()))  # type: ignore[arg-type]
    assert result == "TOP-31-80"
