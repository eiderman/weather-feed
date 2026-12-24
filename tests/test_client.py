import asyncio
import json

import httpx

from weatherstation_nws.client import NWSClient


def _transport(routes: dict[str, dict]) -> httpx.MockTransport:
    call_count: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        key = str(request.url)
        call_count[key] = call_count.get(key, 0) + 1
        payload = routes[key]
        return httpx.Response(200, content=json.dumps(payload).encode("utf-8"))

    transport = httpx.MockTransport(handler)
    transport.call_count = call_count  # type: ignore[attr-defined]
    return transport


def test_get_forecast_happy_path_async() -> None:
    async def _run() -> None:
        routes = {
            "https://api.weather.gov/points/39.7456,-97.0892": {
                "@id": "https://api.weather.gov/points/39.7456,-97.0892",
                "geometry": {"coordinates": [-97.0892, 39.7456]},
                "properties": {
                    "gridId": "TOP",
                    "gridX": 31,
                    "gridY": 80,
                    "forecast": "https://api.weather.gov/gridpoints/TOP/31,80/forecast",
                    "forecastHourly": "https://api.weather.gov/gridpoints/TOP/31,80/forecast/hourly",
                    "forecastGridData": "https://api.weather.gov/gridpoints/TOP/31,80",
                },
            },
            "https://api.weather.gov/gridpoints/TOP/31,80/forecast": {
                "properties": {
                    "periods": [
                        {
                            "number": 1,
                            "name": "Tonight",
                            "startTime": "2026-02-21T18:00:00-06:00",
                            "endTime": "2026-02-22T06:00:00-06:00",
                            "isDaytime": False,
                        }
                    ]
                }
            },
        }
        transport = _transport(routes)
        async_client = httpx.AsyncClient(transport=transport)
        client = NWSClient("(example.com, dev@example.com)", client=async_client)
        forecast = await client.get_forecast(39.7456, -97.0892)
        assert forecast.periods[0].name == "Tonight"
        await async_client.aclose()

    asyncio.run(_run())


def test_iter_alerts_pagination_async() -> None:
    async def _run() -> None:
        routes = {
            "https://api.weather.gov/alerts?limit=1": {
                "features": [{"id": "https://api.weather.gov/alerts/a", "properties": {"event": "Wind Advisory"}}],
                "pagination": {"next": "https://api.weather.gov/alerts?cursor=next"},
            },
            "https://api.weather.gov/alerts?cursor=next": {
                "features": [{"id": "https://api.weather.gov/alerts/b", "properties": {"event": "Flood Warning"}}]
            },
        }
        transport = _transport(routes)
        async_client = httpx.AsyncClient(transport=transport)
        client = NWSClient("(example.com, dev@example.com)", client=async_client)
        events: list[str | None] = []
        async for alert in client.iter_alerts(limit=1):
            events.append(alert.event)
        assert events == ["Wind Advisory", "Flood Warning"]
        await async_client.aclose()

    asyncio.run(_run())


def test_get_cache_reuses_response() -> None:
    async def _run() -> None:
        routes = {
            "https://api.weather.gov/points/39.7456,-97.0892": {
                "@id": "https://api.weather.gov/points/39.7456,-97.0892",
                "geometry": {"coordinates": [-97.0892, 39.7456]},
                "properties": {
                    "gridId": "TOP",
                    "gridX": 31,
                    "gridY": 80,
                    "forecast": "https://api.weather.gov/gridpoints/TOP/31,80/forecast",
                    "forecastHourly": "https://api.weather.gov/gridpoints/TOP/31,80/forecast/hourly",
                    "forecastGridData": "https://api.weather.gov/gridpoints/TOP/31,80",
                },
            }
        }
        transport = _transport(routes)
        async_client = httpx.AsyncClient(transport=transport)
        client = NWSClient("(example.com, dev@example.com)", client=async_client, cache_ttl_seconds=120)
        await client.get_point(39.7456, -97.0892)
        await client.get_point(39.7456, -97.0892)
        assert transport.call_count["https://api.weather.gov/points/39.7456,-97.0892"] == 1  # type: ignore[attr-defined]
        await async_client.aclose()

    asyncio.run(_run())


def test_get_products_sends_location_param() -> None:
    async def _run() -> None:
        routes = {
            "https://api.weather.gov/products?location=OTX&limit=2": {
                "@graph": [
                    {
                        "@id": "https://api.weather.gov/products/ABC123",
                        "issuingOffice": "KOTX",
                        "productCode": "AFD",
                        "productName": "Area Forecast Discussion",
                    }
                ]
            }
        }
        transport = _transport(routes)
        async_client = httpx.AsyncClient(transport=transport)
        client = NWSClient("(example.com, dev@example.com)", client=async_client)
        products = await client.get_products(location="OTX", limit=2)
        assert len(products) == 1
        assert products[0].product_code == "AFD"
        await async_client.aclose()

    asyncio.run(_run())
