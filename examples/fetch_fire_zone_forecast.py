"""Fetch and print fire-zone forecast and alerts for WAZ696."""

from __future__ import annotations

import asyncio

from weatherstation_nws import NWSClient
from weatherstation_nws.exceptions import NWSAPIError


ZONE_TYPE = "fire"
ZONE_ID = "WAZ696"


async def main() -> None:
    user_agent = "(weatherstation-nws-example, you@example.com)"

    async with NWSClient(user_agent) as client:
        zone = await client.get_zone(ZONE_TYPE, ZONE_ID)
        alerts = await client.get_active_alerts(zone=ZONE_ID)
        forecast = None
        try:
            forecast = await zone.fetch_forecast(client)
        except NWSAPIError as exc:
            if exc.status_code != 404:
                raise

        office = zone.forecast_offices[0] if zone.forecast_offices else "Unknown"
        print(f"Zone: {zone.id} ({zone.name})")
        print(f"Type: {zone.zone_type}")
        print(f"Office: {office}")
        print("")
        if forecast is None:
            print("Forecast:")
            print("- Not available for this fire zone from /zones/fire/{zone}/forecast")
        else:
            print("Forecast:")
            for period in forecast.periods:
                label = period.name or "Unnamed period"
                summary = period.short_forecast or period.detailed_forecast or "No forecast summary available."
                print(f"- {label}: {summary}")

        print("")
        print(f"Active alerts for {ZONE_ID}: {len(alerts)}")
        for alert in alerts:
            event = alert.event or "Unknown event"
            expires = alert.expires or "Unknown expiration"
            headline = alert.headline or "No headline"
            print(f"- {event} (expires: {expires})")
            print(f"  {headline}")


if __name__ == "__main__":
    asyncio.run(main())
