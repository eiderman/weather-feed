"""CLI example fetching live CWOP / MADIS surface observations via NWS."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from weatherstation import load_config
from weatherstation.sources.nws.cwop import SurfaceObservation, fetch_cwop_observation
from weatherstation_nws import NWSClient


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
    config = load_config(args.config)
    station_id = args.station or config.sources.cwop.effective_station_id
    if not station_id:
        raise SystemExit("No CWOP/MADIS station configured (pass --station or set sources.cwop)")
    user_agent = (
        args.user_agent
        or config.sources.nws.user_agent
        or "(WeatherStation-CLI, weatherstation@example.com)"
    )

    async with NWSClient(user_agent=user_agent) as nws_client:
        obs = await fetch_cwop_observation(
            nws_client,
            station_id,
            stale_after_minutes=args.stale_minutes,
        )

    print(f"Station:     {obs.station_id}")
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
    parser = argparse.ArgumentParser(description="Fetch live CWOP / MADIS surface observations via NWS.")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("sites/old_blewett_pass.json"),
        help="Path to WeatherStationConfig JSON",
    )
    parser.add_argument("--station", default=None, help="CWOP/MADIS station ID override")
    parser.add_argument("--stale-minutes", type=float, default=60.0, help="Staleness threshold in minutes (default: 60)")
    parser.add_argument("--user-agent", default=None, help="NWS User-Agent header override")
    args = parser.parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
