"""Fetch and print forecast for a specific lat/lon from the real NWS API."""

from __future__ import annotations

import asyncio

from weatherstation_nws import NWSClient


LATITUDE = 47.35563332176082
LONGITUDE = -120.68000793457033


async def main() -> None:
    # NWS asks clients to provide identifying contact info in User-Agent.
    user_agent = "(weatherstation-nws-example, you@example.com)"

    async with NWSClient(user_agent) as client:
        point = await client.get_point(LATITUDE, LONGITUDE)
        forecast = await point.fetch_forecast(client)
        hourly = await point.fetch_hourly_forecast(client)

        print(f"Point: lat={LATITUDE}, lon={LONGITUDE}")
        print(f"Grid: {point.grid_id}/{point.grid_x},{point.grid_y}")
        print(f"Location: {point.city}, {point.state}")
        print("")
        print("Forecast:")
        for period in forecast.periods[:6]:
            label = period.name or "Unnamed period"
            temp = f"{period.temperature}{period.temperature_unit or ''}" if period.temperature is not None else "n/a"
            summary = period.short_forecast or period.detailed_forecast or "No forecast summary available."
            print(f"- {label}: {temp} - {summary}")

        print("")
        print("Hourly (next 6):")
        for period in hourly.periods[:6]:
            label = period.name or period.start_time or "Unnamed hour"
            temp = f"{period.temperature}{period.temperature_unit or ''}" if period.temperature is not None else "n/a"
            summary = period.short_forecast or period.detailed_forecast or "No forecast summary available."
            print(f"- {label}: {temp} - {summary}")

        alerts = await client.get_alerts(point=f"{LATITUDE},{LONGITUDE}", active=True, limit=10)
        print("")
        print(f"Active alerts near point: {len(alerts)}")
        for alert in alerts:
            event = alert.event or "Unknown event"
            expires = alert.expires or "Unknown expiration"
            headline = alert.headline or "No headline"
            print(f"- {event} (expires: {expires})")
            print(f"  {headline}")


if __name__ == "__main__":
    asyncio.run(main())
