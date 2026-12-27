"""CLI example fetching live CWOP / MADIS surface observations."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from cwop import CWOPClient, SurfaceObservation
from weatherstation import SiteConfig


def _fmt_temp(obs: SurfaceObservation) -> str:
    if obs.temperature is None:
        return "n/a"
    return f"{obs.temperature.c:.1f}°C ({obs.temperature.f:.1f}°F)"


def _fmt_wind(obs: SurfaceObservation) -> str:
    if obs.wind_speed is None and obs.wind_gust is None:
        return "n/a"
    parts: list[str] = []
    if obs.wind_speed is not None:
        parts.append(f"{obs.wind_speed.mps:.1f} m/s ({obs.wind_speed.mph:.1f} mph)")
    if obs.wind_gust is not None:
        parts.append(f"gust {obs.wind_gust.mps:.1f} m/s ({obs.wind_gust.mph:.1f} mph)")
    if obs.wind_direction is not None:
        cardinal = obs.wind_direction_cardinal or ""
        parts.append(f"from {obs.wind_direction:.0f}° {cardinal}".strip())
    return ", ".join(parts)


async def _run(args: argparse.Namespace) -> int:
    config = SiteConfig.load()
    station_id = args.station or config.cwop_station_id
    madis_id = args.madis_station
    if madis_id is None and station_id.upper() == config.cwop_station_id.upper():
        madis_id = config.madis_station_id

    user_agent = args.user_agent or os.environ.get("NWS_USER_AGENT", "(WeatherStation-CLI, weatherstation@example.com)")
    aprs_key = os.environ.get("APRS_FI_API_KEY")

    async with CWOPClient(
        nws_user_agent=user_agent,
        aprs_fi_api_key=aprs_key,
        stale_after_minutes=args.stale_minutes,
    ) as client:
        obs = await client.get_observation(station_id, madis_station_id=madis_id)

    print(f"Station:     {obs.station_id} (provider={obs.provider})")
    print(f"Status:      {obs.status}")
    if obs.observed_at is not None:
        age = f" ({obs.age_minutes:.1f} min ago)" if obs.age_minutes is not None else ""
        print(f"Observed:    {obs.observed_at.isoformat()}{age}")
    if obs.detail:
        print(f"Detail:      {obs.detail}")
    print(f"Temperature: {_fmt_temp(obs)}")
    if obs.dewpoint is not None:
        print(f"Dewpoint:    {obs.dewpoint.c:.1f}°C ({obs.dewpoint.f:.1f}°F)")
    if obs.relative_humidity is not None:
        print(f"Humidity:    {obs.relative_humidity:.0f}%")
    print(f"Wind:        {_fmt_wind(obs)}")
    if obs.pressure is not None:
        print(f"Pressure:    {obs.pressure.hpa:.1f} hPa ({obs.pressure.inhg:.2f} inHg)")
    if obs.precip_1h is not None:
        print(f"Precip 1h:   {obs.precip_1h.mm:.1f} mm ({obs.precip_1h.in_:.2f} in)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch live CWOP / MADIS surface observations.")
    parser.add_argument("--station", default=None, help="CWOP/NWS station ID (default: SiteConfig cwop_station_id, GW3895)")
    parser.add_argument("--madis-station", default=None, help="Optional explicit NWS/MADIS station ID (e.g. G3895)")
    parser.add_argument("--stale-minutes", type=float, default=60.0, help="Staleness threshold in minutes (default: 60)")
    parser.add_argument("--user-agent", default=None, help="NWS User-Agent header (or set NWS_USER_AGENT)")
    args = parser.parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
