"""Fetch and print elevation-adjusted Open-Meteo forecast and air quality for Old Blewett Pass."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from open_meteo import OpenMeteoClient

LATITUDE = 47.3482
LONGITUDE = -120.6734
ELEVATION_M = 1308
DISPLAY_TZ = ZoneInfo("America/Los_Angeles")


def _fmt_num(value: float | None, unit: str = "", digits: int = 1) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}{unit}"


def _fmt_local(dt: datetime | None) -> str:
    if dt is None:
        return "n/a"
    return dt.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M %Z")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch Open-Meteo forecast and air quality.")
    parser.add_argument("--lat", type=float, default=LATITUDE)
    parser.add_argument("--lon", type=float, default=LONGITUDE)
    parser.add_argument("--elevation-m", type=float, default=ELEVATION_M)
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()

    async with OpenMeteoClient() as client:
        forecast, air_quality = await asyncio.gather(
            client.get_forecast(
                args.lat,
                args.lon,
                elevation_m=args.elevation_m,
                forecast_days=args.days,
            ),
            client.get_air_quality(args.lat, args.lon),
        )

    print(
        f"Location: lat={forecast.latitude:.4f}, lon={forecast.longitude:.4f}, "
        f"elevation={_fmt_num(forecast.elevation_m, ' m', 0)} ({_fmt_num(forecast.elevation_ft, ' ft', 0)})"
    )
    print(f"Timezone: {forecast.timezone} ({forecast.timezone_abbreviation})")

    cur = forecast.current
    if cur is not None:
        print("")
        print(f"Current ({_fmt_local(cur.time)} | UTC {cur.time.isoformat()}):")
        print(f"  Conditions:    {cur.weather_description or 'n/a'} (WMO {cur.weather_code})")
        print(
            f"  Temp / Feels:  {_fmt_num(cur.temperature_f, '°F')} / "
            f"{_fmt_num(cur.apparent_temperature_f, '°F')} (raw apparent_temperature)"
        )
        print(
            f"  Humidity / DP: {_fmt_num(cur.relative_humidity_pct, '%', 0)} / "
            f"{_fmt_num(cur.dew_point_f, '°F')} (wet-bulb {_fmt_num(cur.wet_bulb_temperature_f, '°F')})"
        )
        print(
            f"  Wind / Gusts:  {_fmt_num(cur.wind_speed_mph, ' mph')} / "
            f"{_fmt_num(cur.wind_gusts_mph, ' mph')} @ {_fmt_num(cur.wind_direction_deg, '°', 0)}"
        )
        print(
            f"  UV / ClearUV:  {_fmt_num(cur.uv_index)} / {_fmt_num(cur.uv_index_clear_sky)} "
            f"| Shortwave {_fmt_num(cur.shortwave_radiation_wm2, ' W/m²', 0)}"
        )
        print(
            f"  Freezing Lvl:  {_fmt_num(cur.freezing_level_height_ft, ' ft', 0)} "
            f"({_fmt_num(cur.freezing_level_height_m, ' m', 0)})"
        )
        print(
            f"  Clouds (T/L/M/H): {_fmt_num(cur.cloud_cover_pct, '%', 0)} / "
            f"{_fmt_num(cur.cloud_cover_low_pct, '%', 0)} / "
            f"{_fmt_num(cur.cloud_cover_mid_pct, '%', 0)} / "
            f"{_fmt_num(cur.cloud_cover_high_pct, '%', 0)}"
        )
        print(
            f"  Precip / Snow: {_fmt_num(cur.precipitation_in, ' in', 2)} / "
            f"{_fmt_num(cur.snowfall_in, ' in', 2)} | Snow depth {_fmt_num(cur.snow_depth_in, ' in', 1)}"
        )

    print("")
    print("Hourly (first 6 points):")
    for pt in forecast.hourly[:6]:
        print(
            f"  {_fmt_local(pt.time)}: "
            f"T={_fmt_num(pt.temperature_f, '°F')} feels={_fmt_num(pt.apparent_temperature_f, '°F')} "
            f"UV={_fmt_num(pt.uv_index)} fzl={_fmt_num(pt.freezing_level_height_ft, ' ft', 0)} "
            f"cloud={_fmt_num(pt.cloud_cover_pct, '%', 0)} snow={_fmt_num(pt.snowfall_in, ' in', 2)}"
        )

    print("")
    print(f"Daily ({len(forecast.daily)} days):")
    for day in forecast.daily:
        print(
            f"  {day.date.isoformat()}: "
            f"hi={_fmt_num(day.temperature_max_f, '°F')} lo={_fmt_num(day.temperature_min_f, '°F')} "
            f"uv_max={_fmt_num(day.uv_index_max)} snow={_fmt_num(day.snowfall_sum_in, ' in', 2)} "
            f"precip={_fmt_num(day.precipitation_sum_in, ' in', 2)} ({day.weather_description or 'n/a'})"
        )

    aq = air_quality.current
    print("")
    if aq is not None:
        print(f"Air Quality ({_fmt_local(aq.time)}):")
        print(
            f"  US AQI={_fmt_num(aq.us_aqi, '', 0)} | PM2.5={_fmt_num(aq.pm2_5_ugm3, ' µg/m³')} "
            f"| PM10={_fmt_num(aq.pm10_ugm3, ' µg/m³')} | O3={_fmt_num(aq.ozone_ugm3, ' µg/m³')} "
            f"| Dust={_fmt_num(aq.dust_ugm3, ' µg/m³')}"
        )
    else:
        print("Air Quality: n/a")


if __name__ == "__main__":
    asyncio.run(main())
