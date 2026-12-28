"""Fetch and print Old Blewett Pass darkness window, moon state, NOAA SWPC aurora, and meteor showers."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from weatherstation import load_config
from weatherstation.sources.astronomy import fetch_astronomy_snapshot


def _fmt_local(dt: datetime | None, tz: ZoneInfo) -> str:
    if dt is None:
        return "n/a"
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")


async def _run(args: argparse.Namespace) -> None:
    cfg = load_config(args.config)
    tz = ZoneInfo(cfg.site.timezone)
    lat = args.lat if args.lat is not None else cfg.site.latitude
    lon = args.lon if args.lon is not None else cfg.site.longitude
    elev = args.elevation_m if args.elevation_m is not None else (cfg.site.elevation or 0.0)

    snapshot = await fetch_astronomy_snapshot(
        lat,
        lon,
        elevation=elev,
        tz_name=cfg.site.timezone,
        include_ovation=not args.no_ovation,
        include_solar_wind=not args.no_solar_wind,
        meteor_cache_path=args.meteor_cache,
    )

    sm = snapshot.sun_moon
    print(f"=== {cfg.site.name} Night Sky ({sm.local_date.isoformat()}) ===")
    print(f"Sunrise / Sunset: {_fmt_local(sm.sunrise, tz)} / {_fmt_local(sm.sunset, tz)}")
    if sm.darkness_window is not None:
        dw = sm.darkness_window
        print(f"Tonight Darkness ({dw.kind}): {_fmt_local(dw.start, tz)} -> {_fmt_local(dw.end, tz)}")
    else:
        print("Tonight Darkness: none")
    print(
        f"Moon: {sm.moon_phase_name} ({sm.moon_illumination_pct:.1f}% illum) "
        f"| rise {_fmt_local(sm.moonrise, tz)} | set {_fmt_local(sm.moonset, tz)}"
    )

    aurora = snapshot.aurora
    if aurora is not None:
        print("\n=== NOAA SWPC Aurora ===")
        kp_str = f"{aurora.observed_kp:.2f}" if aurora.observed_kp is not None else "n/a"
        kp_peak_str = f"{aurora.forecast_kp_max:.2f}" if aurora.forecast_kp_max is not None else "n/a"
        g_cur = f"G{aurora.current_g_scale} ({aurora.current_g_text or 'n/a'})" if aurora.current_g_scale is not None else "n/a"
        g_max = f"G{aurora.forecast_g_scale_max}" if aurora.forecast_g_scale_max is not None else "n/a"
        print(f"Observed Kp: {kp_str} (at {_fmt_local(aurora.observed_kp_time, tz)}) | 72h Peak Kp: {kp_peak_str}")
        print(f"NOAA G-Scale: current {g_cur} | 3-day max {g_max}")

        if aurora.ovation is not None:
            ov = aurora.ovation
            print(
                f"OVATION (lat={ov.site_lat}, lon360={ov.site_lon_360}): "
                f"overhead={ov.overhead_probability}% | north horizon max={ov.north_horizon_max_probability}%"
            )
        if aurora.solar_wind is not None:
            sw = aurora.solar_wind
            bz = f"{sw.bz_gsm_nt:.2f} nT" if sw.bz_gsm_nt is not None else "n/a"
            spd = f"{sw.speed_kms:.0f} km/s" if sw.speed_kms is not None else "n/a"
            print(f"Solar Wind ({sw.source or 'unknown'}): Bz={bz} | speed={spd}")
        if aurora.active_alerts:
            print(f"Active Geomagnetic Alerts ({len(aurora.active_alerts)}):")
            for alert in aurora.active_alerts:
                print(f"  - [{alert.product_id}] {alert.headline}")
        else:
            print("Active Geomagnetic Alerts: none")

        if aurora.feed_errors:
            print("Sub-feed errors:")
            for feed, err in sorted(aurora.feed_errors.items()):
                print(f"  ! {feed}: {err}")

    print("\n=== Meteor Showers (Active / Next 14 Days) ===")
    if not snapshot.meteor_showers:
        print("None active or upcoming within 14 days.")
    else:
        for shower in snapshot.meteor_showers:
            peak_str = _fmt_local(shower.peak_utc, tz) if shower.peak_utc is not None else shower.peak_date.isoformat()
            dark_str = ""
            if shower.peak_overlaps_darkness is not None:
                dark_str = f" peak_in_darkness={shower.peak_overlaps_darkness}"
            print(
                f"  - {shower.name} ({shower.code}) [{shower.status}] "
                f"peak={peak_str} (±{shower.peak_duration_hours / 2:.0f}h{dark_str}) (ZHR ~{shower.zhr}) "
                f"moon={shower.moon_illumination_pct:.0f}% ({shower.moon_interference}) "
                f"-> {shower.details_url}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch aurora & astronomy summary for a configured site.")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("sites/old_blewett_pass.json"),
        help="Path to WeatherStationConfig JSON (default: sites/old_blewett_pass.json)",
    )
    parser.add_argument("--lat", type=float, default=None, help="Latitude override")
    parser.add_argument("--lon", type=float, default=None, help="Longitude override")
    parser.add_argument("--elevation-m", type=float, default=None, help="Elevation in meters")
    parser.add_argument("--no-ovation", action="store_true", help="Skip OVATION aurora grid fetch")
    parser.add_argument("--no-solar-wind", action="store_true", help="Skip RTSW solar wind feeds")
    parser.add_argument(
        "--meteor-cache",
        type=str,
        default=None,
        help="Optional local cache JSON path for monthly meteorshowercal.com catalog refresh",
    )
    asyncio.run(_run(parser.parse_args()))


if __name__ == "__main__":
    main()
