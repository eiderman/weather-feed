# weatherstation-nws

Async typed Python client for the National Weather Service API (`api.weather.gov`).

## Install

```bash
pip install -e .
```

## Features

- Async-first API (`httpx.AsyncClient`)
- Typed Pydantic models in `weatherstation_nws.models`
- In-memory GET caching with configurable TTL
- Coverage for points, forecasts, alerts, zones, stations, and products
- Model fetch helpers (for example `PointReference.fetch_forecast(client)`)
- Alert filtering uses plain method parameters (no query wrapper object)

## Return Shapes

- `get_alerts(...)` returns `list[Alert]`.
- `get_active_alerts(...)` returns `list[Alert]`.
- `get_zones(...)` returns `list[Zone]`.
- `get_stations(...)` and `get_stations_from_url(...)` return `list[Station]`.
- `get_products(...)` and `get_products_by_type(...)` return `list[ProductSummary]`.

## Example

```python
import asyncio

from weatherstation_nws import NWSClient


async def main() -> None:
    async with NWSClient("(myapp.example, weather-team@myapp.example)") as client:
        point = await client.get_point(39.7456, -97.0892)
        forecast = await point.fetch_forecast(client)
        print(forecast.periods[0].name)

        zones = await client.get_zones(zone_type="forecast", area="KS")
        print(len(zones))

        stations = await point.fetch_stations(client)
        print(len(stations))

        products = await client.get_products(location="TOP", limit=5)
        print(len(products))


asyncio.run(main())
```

## Real API Examples

- `examples/fetch_zone_forecast.py`
- `examples/fetch_point_forecast.py`
- `examples/fetch_fire_zone_forecast.py`
- `examples/write_weather_snapshot.py`

## Snapshot Script

`examples/write_weather_snapshot.py` builds a single consolidated JSON report for:

- Alerts for zones `WAZ696`, `WAZ522`, and `WAZ048`
- Point forecast for `lat=47.35563332176082`, `lon=-120.68000793457033`
- Zone-enriched snow/wind context merged into each point forecast period using `zone_`-prefixed fields
- Time-overlap alert tagging per forecast period via deduped `alert_events`

Output file defaults to `weather_snapshot.json`.

## Verification

- End-to-end verification instructions live in `VERIFICATION.md`.
- Includes machine-checkable validation commands for snapshot structure and parsing rules.

## Notes

- The NWS API requires a `User-Agent` header that identifies your app.
- Typical flow is to resolve lat/lon with `/points/{lat},{lon}` and then call the forecast endpoints.
- Fire zones (for example `WAZ696`) may not expose `/zones/fire/{zone}/forecast`; the fire-zone example handles this gracefully.
- Documentation: https://www.weather.gov/documentation/services-web-api
