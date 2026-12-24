"""Fetch and print forecast for zone PDT/WAZ522 from the real NWS API."""

from __future__ import annotations

import asyncio

from weatherstation_nws import NWSClient


async def main() -> None:
    # NWS asks clients to provide identifying contact info in User-Agent.
    user_agent = "(weatherstation-nws-example, you@example.com)"

    async with NWSClient(user_agent) as client:
        zone = await client.get_zone("forecast", "WAZ522")
        office = zone.forecast_offices[0] if zone.forecast_offices else None

        if office and not office.endswith("/PDT"):
            raise RuntimeError(f"Expected forecast office PDT, got {office!r}")

        forecast = await zone.fetch_forecast(client)
        alerts = await client.get_active_alerts(zone="WAZ522")

        print(f"Zone: {zone.id} ({zone.name})")
        print(f"Office: {office}")
        print("")
        print("Forecast:")
        for period in forecast.periods:
            label = period.name or "Unnamed period"
            temp = f"{period.temperature}{period.temperature_unit or ''}" if period.temperature is not None else "n/a"
            summary = period.short_forecast or period.detailed_forecast or "No forecast summary available."
            print(f"{label}: {temp} - {summary}")

        print("")
        print(f"Active alerts for zone WAZ522: {len(alerts)}")
        for alert in alerts:
            event = alert.event or "Unknown event"
            headline = alert.headline or "No headline"
            expires = alert.expires or "Unknown expiration"
            print(f"- {event} (expires: {expires})")
            print(f"  {headline}")


if __name__ == "__main__":
    asyncio.run(main())
