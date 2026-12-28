"""Fetch and print elevation-adjusted Open-Meteo forecast and air quality (metric) for Old Blewett Pass."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from weatherstation.sources.open_meteo import OpenMeteoClient
from weatherstation_units import Length, Speed, Temperature

LATITUDE = 47.3482
LONGITUDE = -120.6734
ELEVATION_M = 1308
DISPLAY_TZ = ZoneInfo("America/Los_Angeles")


def _fmt_num(value: float | None, unit: str = "", digits: int = 1) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}{unit}"


def _fmt_temp(value: Temperature | None) -> str:
    return "n/a" if value is None else f"{value.c:.1f}°C"


def _fmt_speed(value: Speed | None) -> str:
    return "n/a" if value is None else f"{value.mps:.1f} m/s"


def _fmt_len_m(value: Length | None, digits: int = 0) -> str:
    return "n/a" if value is None else f"{value.m:.{digits}f} m"


def _fmt_len_mm(value: Length | None, digits: int = 1) -> str:
    return "n/a" if value is None else f"{value.mm:.{digits}f} mm"


def _fmt_local(dt: datetime | None) -> str:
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
        f"elevation={_fmt_len_m(forecast.elevation)}"
    )
    print(f"Timezone: {forecast.timezone} ({forecast.timezone_abbreviation})")

    cur = forecast.current
    if cur is not None:
        print("")
        print(f"Current ({_fmt_local(cur.time)} | UTC {cur.time.isoformat()}):")
        print(f"  Conditions:       {cur.weather_description or 'n/a'} (WMO {cur.weather_code})")
        print(
            f"  Temp / Feels:     {_fmt_temp(cur.temperature)} / "
            f"{_fmt_temp(cur.apparent_temperature)} (raw apparent_temperature)"
        )
        print(
            f"  Humidity / DP:    {_fmt_num(cur.relative_humidity, '%', 0)} / "
            f"{_fmt_temp(cur.dew_point)} (wet-bulb {_fmt_temp(cur.wet_bulb_temperature)})"
        )
        print(
            f"  Wind / Gusts:     {_fmt_speed(cur.wind_speed)} / "
            f"{_fmt_speed(cur.wind_gusts)} @ {_fmt_num(cur.wind_direction, '°', 0)}"
        )
        print(
            f"  UV / ClearUV:     {_fmt_num(cur.uv_index)} / {_fmt_num(cur.uv_index_clear_sky)} "
            f"| Shortwave {_fmt_num(cur.shortwave_radiation, ' W/m²', 0)}"
        )
        print(f"  Freezing Level:   {_fmt_len_m(cur.freezing_level_height)}")
        print(
            f"  Clouds (T/L/M/H): {_fmt_num(cur.cloud_cover, '%', 0)} / "
            f"{_fmt_num(cur.cloud_cover_low, '%', 0)} / "
            f"{_fmt_num(cur.cloud_cover_mid, '%', 0)} / "
            f"{_fmt_num(cur.cloud_cover_high, '%', 0)}"
        )
        print(
            f"  Precip / Snow:    {_fmt_len_mm(cur.precipitation)} / "
            f"{_fmt_len_mm(cur.snowfall)} | Snow depth {_fmt_len_m(cur.snow_depth, 2)}"
        )

    print("")
    print("Hourly (first 6 points):")
    for pt in forecast.hourly[:6]:
        print(
            f"  {_fmt_local(pt.time)}: "
            f"T={_fmt_temp(pt.temperature)} feels={_fmt_temp(pt.apparent_temperature)} "
            f"UV={_fmt_num(pt.uv_index)} fzl={_fmt_len_m(pt.freezing_level_height)} "
            f"cloud={_fmt_num(pt.cloud_cover, '%', 0)} snow={_fmt_len_mm(pt.snowfall)}"
        )

    print("")
    print(f"Daily ({len(forecast.daily)} days):")
    for day in forecast.daily:
        print(
            f"  {day.date.isoformat()}: "
            f"hi={_fmt_temp(day.temperature_max)} lo={_fmt_temp(day.temperature_min)} "
            f"uv_max={_fmt_num(day.uv_index_max)} snow={_fmt_len_mm(day.snowfall_sum)} "
            f"precip={_fmt_len_mm(day.precipitation_sum)} ({day.weather_description or 'n/a'})"
        )

    aq = air_quality.current
    print("")
    if aq is not None:
        print(f"Air Quality ({_fmt_local(aq.time)}):")
        print(
            f"  US AQI={_fmt_num(aq.us_aqi, '', 0)} | PM2.5={_fmt_num(aq.pm2_5, ' µg/m³')} "
            f"| PM10={_fmt_num(aq.pm10, ' µg/m³')} | O3={_fmt_num(aq.ozone, ' µg/m³')} "
            f"| Dust={_fmt_num(aq.dust, ' µg/m³')}"
        )
    else:
        print("Air Quality: n/a")


if __name__ == "__main__":
    asyncio.run(main())
