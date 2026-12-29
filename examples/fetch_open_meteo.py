"""Fetch and print elevation-adjusted Open-Meteo forecast and air quality (metric) for Old Blewett Pass."""

from __future__ import annotations

import argparse
import asyncio
from zoneinfo import ZoneInfo

from weatherstation.formatting import parse_utc
from weatherstation.sources.open_meteo import OpenMeteoClient
from weatherstation_units import Length

LATITUDE = 47.3482
LONGITUDE = -120.6734
ELEVATION_M = 1308
DISPLAY_TZ = ZoneInfo("America/Los_Angeles")


def _fmt_num(value: float | None, unit: str = "", digits: int = 1) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}{unit}"


def _fmt_local(iso_utc: str | None) -> str:
    dt = parse_utc(iso_utc)
    if dt is None:
        return "n/a"
    return dt.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M %Z")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch Open-Meteo forecast and air quality (metric).")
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
                elevation=Length.from_m(args.elevation_m),
                forecast_days=args.days,
            ),
            client.get_air_quality(args.lat, args.lon),
        )

    print(
        f"Location: lat={forecast.latitude:.4f}, lon={forecast.longitude:.4f}, "
        f"elevation={_fmt_num(forecast.elevation_m, ' m', 0)}"
    )
    print(f"Timezone: {forecast.timezone} ({forecast.timezone_abbreviation})")

    cur = forecast.current
    if cur is not None:
        print("")
        print(f"Current ({_fmt_local(cur.observed_at_utc)} | UTC {cur.observed_at_utc}):")
        print(f"  Conditions:       {cur.weather_description or 'n/a'} (WMO {cur.weather_code})")
        print(
            f"  Temp / Feels:     {_fmt_num(cur.temperature_c, '°C')} / "
            f"{_fmt_num(cur.apparent_temperature_c, '°C')} (raw apparent_temperature)"
        )
        print(
            f"  Humidity / DP:    {_fmt_num(cur.relative_humidity, '%', 0)} / "
            f"{_fmt_num(cur.dew_point_c, '°C')} (wet-bulb {_fmt_num(cur.wet_bulb_temperature_c, '°C')})"
        )
        print(
            f"  Wind / Gusts:     {_fmt_num(cur.wind_speed_mps, ' m/s')} / "
            f"{_fmt_num(cur.wind_gusts_mps, ' m/s')} @ {_fmt_num(cur.wind_direction_deg, '°', 0)}"
        )
        print(
            f"  UV / ClearUV:     {_fmt_num(cur.uv_index)} / {_fmt_num(cur.uv_index_clear_sky)} "
            f"| Shortwave {_fmt_num(cur.shortwave_radiation, ' W/m²', 0)}"
        )
        print(f"  Freezing Level:   {_fmt_num(cur.freezing_level_height_m, ' m', 0)}")
        print(
            f"  Clouds (T/L/M/H): {_fmt_num(cur.cloud_cover, '%', 0)} / "
            f"{_fmt_num(cur.cloud_cover_low, '%', 0)} / "
            f"{_fmt_num(cur.cloud_cover_mid, '%', 0)} / "
            f"{_fmt_num(cur.cloud_cover_high, '%', 0)}"
        )
        print(
            f"  Precip / Depth:   {_fmt_num(cur.precipitation_mm, ' mm')} "
            f"| Snow depth {_fmt_num(cur.snow_depth_m, ' m', 2)}"
        )

    print("")
    print("Hourly (first 6 points):")
    for pt in forecast.hourly[:6]:
        print(
            f"  {_fmt_local(pt.time_utc)}: "
            f"T={_fmt_num(pt.temperature, '°C')} feels={_fmt_num(pt.apparent_temperature, '°C')} "
            f"UV={_fmt_num(pt.uv_index)} fzl={_fmt_num(pt.freezing_level_height, ' m', 0)} "
            f"cloud={_fmt_num(pt.cloud_cover, '%', 0)} snow={_fmt_num(pt.snowfall, ' mm')}"
        )

    print("")
    print(f"Daily ({len(forecast.daily)} days):")
    for day in forecast.daily:
        print(
            f"  {day.date}: "
            f"hi={_fmt_num(day.temperature_max, '°C')} lo={_fmt_num(day.temperature_min, '°C')} "
            f"uv_max={_fmt_num(day.uv_index_max)} snow={_fmt_num(day.snowfall_sum, ' mm')} "
            f"precip={_fmt_num(day.precipitation_sum, ' mm')} ({day.weather_description or 'n/a'})"
        )

    print("")
    if air_quality.observed_at_utc is not None:
        print(f"Air Quality ({_fmt_local(air_quality.observed_at_utc)}):")
        print(
            f"  US AQI={_fmt_num(air_quality.us_aqi, '', 0)} | PM2.5={_fmt_num(air_quality.pm2_5, ' µg/m³')} "
            f"| PM10={_fmt_num(air_quality.pm10, ' µg/m³')} | O3={_fmt_num(air_quality.ozone, ' µg/m³')} "
            f"| Dust={_fmt_num(air_quality.dust, ' µg/m³')}"
        )
    else:
        print("Air Quality: n/a")


if __name__ == "__main__":
    asyncio.run(main())
