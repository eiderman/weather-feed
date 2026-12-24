"""Gather requested NWS data and write a JSON snapshot."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from weatherstation_nws import NWSClient


POINT_LAT = 47.35563332176082
POINT_LON = -120.68000793457033
ALERT_ZONES = ["WAZ696", "WAZ522", "WAZ048"]
WIND_DIRECTIONS = [
    "north",
    "south",
    "east",
    "west",
    "northeast",
    "northwest",
    "southeast",
    "southwest",
]
WIND_DIRECTION_MAP = {
    "north": "N",
    "north-northeast": "NNE",
    "northeast": "NE",
    "east-northeast": "ENE",
    "east": "E",
    "east-southeast": "ESE",
    "southeast": "SE",
    "south-southeast": "SSE",
    "south": "S",
    "south-southwest": "SSW",
    "southwest": "SW",
    "west-southwest": "WSW",
    "west": "W",
    "west-northwest": "WNW",
    "northwest": "NW",
    "north-northwest": "NNW",
}


def _alert_to_dict(alert: Any) -> dict[str, Any]:
    return {
        "id": alert.id,
        "event": alert.event,
        "headline": alert.headline,
        "severity": alert.severity,
        "urgency": alert.urgency,
        "certainty": alert.certainty,
        "sent": alert.sent,
        "onset": alert.onset,
        "effective": alert.effective,
        "expires": alert.expires,
        "ends": alert.ends,
        "area_desc": alert.area_desc,
    }


def _forecast_period_to_dict(period: Any) -> dict[str, Any]:
    temperature_f = _to_fahrenheit(period.temperature, period.temperature_unit)
    return {
        "name": period.name,
        "start_time": period.start_time,
        "end_time": period.end_time,
        "temperature_f": temperature_f,
        "wind_speed": period.wind_speed,
        "wind_direction": period.wind_direction,
        "short_forecast": period.short_forecast,
        "detailed_forecast": period.detailed_forecast,
    }


def _to_fahrenheit(value: Any, unit: Any) -> float | None:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    unit_text = str(unit or "").strip().upper()
    if unit_text == "F":
        return round(numeric, 1)
    if unit_text == "C":
        return round((numeric * 9.0 / 5.0) + 32.0, 1)
    return round(numeric, 1)


def _extract_snow_wind_for_5000ft(period: Any) -> dict[str, Any] | None:
    text = (period.detailed_forecast or period.short_forecast or "").strip()
    if not text:
        return None

    if "snow" not in text.lower():
        return None

    levels = [
        int(value)
        for value in re.findall(
            r"snow level\s*(?:around|near|at|to|from|above|below)?\s*(\d{3,5})\s*feet",
            text,
            flags=re.IGNORECASE,
        )
    ]
    level_focus_match = True if not levels else min(levels) <= 5000
    if not level_focus_match:
        return None

    accum = re.findall(
        r"(?:snow\s+)?accumulation(?:s)?\s+of\s+([^.]+?)(?:\.|,|$)",
        text,
        flags=re.IGNORECASE,
    )
    wind_details = _extract_wind_details(period, text)
    wind_sentences = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if "wind" in sentence.lower():
            wind_sentences.append(sentence.strip())

    return {
        "name": period.name,
        "start_time": period.start_time,
        "end_time": period.end_time,
        "snow_level_feet_mentions": levels,
        "snow_accumulation_mentions": accum,
        "wind_mentions": wind_sentences,
        "wind_details": wind_details,
        "detailed_forecast": text,
    }


def _extract_wind_details(period: Any, text: str) -> dict[str, Any]:
    raw_wind_speed = period.wind_speed
    raw_wind_direction = period.wind_direction

    sustained_mph_values = [int(v) for v in re.findall(r"(\d{1,3})\s*mph", raw_wind_speed or "", flags=re.IGNORECASE)]
    if not sustained_mph_values:
        matches = re.findall(r"\bwind\s+(\d{1,3})(?:\s*to\s*(\d{1,3}))?\s*mph", text, flags=re.IGNORECASE)
        sustained_mph_values = [int(val) for pair in matches for val in pair if val]

    gust_mph_values = [
        int(v)
        for v in re.findall(
            r"gusts?\s+(?:to\s+around\s+|to\s+up\s+to\s+|up\s+to\s+|to\s+)?(\d{1,3})\s*mph",
            raw_wind_speed or "",
            flags=re.IGNORECASE,
        )
    ]
    if not gust_mph_values:
        gust_mph_values = [
            int(v)
            for v in re.findall(
                r"gusts?\s+(?:to\s+around\s+|to\s+up\s+to\s+|up\s+to\s+|to\s+)?(\d{1,3})\s*mph",
                text,
                flags=re.IGNORECASE,
            )
        ]

    direction_hits: list[str] = []
    direction_source = f"{raw_wind_direction or ''} {text}".lower()
    normalized_direction_source = re.sub(r"(?<!-)\b([nsew]{1,3})\b(?!-)", lambda m: f" {m.group(1).upper()} ", direction_source)

    # Parse cardinal words (including hyphenated forms) and convert to short compass forms.
    for long_form, short_form in WIND_DIRECTION_MAP.items():
        if re.search(rf"\b{re.escape(long_form)}\b", direction_source):
            direction_hits.append(short_form)

    # Also accept already-short forms from dedicated fields or text (N, NE, SSE, etc.).
    for short_form in WIND_DIRECTION_MAP.values():
        if re.search(rf"\b{re.escape(short_form)}\b", normalized_direction_source):
            direction_hits.append(short_form)

    descriptor_hits = _nws_wind_descriptors_from_speed(
        sustained_mph_values=sustained_mph_values,
        temperature_f=_to_fahrenheit(period.temperature, period.temperature_unit),
    )
    if not descriptor_hits:
        descriptor_hits = _nws_wind_descriptors_from_text(period, text)

    return {
        "raw_wind_speed": raw_wind_speed,
        "raw_wind_direction": raw_wind_direction,
        "sustained_speed_mph_values": sorted(set(sustained_mph_values)),
        "gust_speed_mph_values": sorted(set(gust_mph_values)),
        "directions": sorted(set(direction_hits)),
        "descriptions": sorted(set(descriptor_hits)),
    }


def _nws_wind_descriptors_from_speed(sustained_mph_values: list[int], temperature_f: float | None) -> list[str]:
    if not sustained_mph_values:
        return []

    max_sustained = max(sustained_mph_values)

    if 0 <= max_sustained <= 5:
        return ["light"]
    if 5 < max_sustained < 15:
        return []
    if 15 <= max_sustained < 20:
        if temperature_f is not None and temperature_f <= 40:
            return ["blustery", "brisk"]
        return ["breezy"]
    if 20 <= max_sustained < 30:
        return ["windy"]
    if 30 <= max_sustained < 40:
        return ["very windy"]
    if max_sustained >= 40:
        return ["damaging", "dangerous", "high", "strong"]
    return []


def _nws_wind_descriptors_from_text(period: Any, text: str) -> list[str]:
    src = f"{period.short_forecast or ''} {text}".lower()
    found: list[str] = []

    # Multi-word phrases first.
    if re.search(r"\bvery\s+windy\b", src):
        found.append("very windy")
    if re.search(r"\blight\s+and\s+variable\s+wind\b", src):
        found.append("light")

    # Single-word / simple phrase detections.
    if re.search(r"\bbreezy\b", src):
        found.append("breezy")
    if re.search(r"\bbrisk\b", src):
        found.append("brisk")
    if re.search(r"\bblustery\b", src):
        found.append("blustery")
    if re.search(r"\bwindy\b", src):
        found.append("windy")
    if re.search(r"\bstrong\b", src):
        found.append("strong")
    if re.search(r"\bdangerous\b", src):
        found.append("dangerous")
    if re.search(r"\bdamaging\b", src):
        found.append("damaging")
    if re.search(r"\bhigh\s+wind\b", src) or re.search(r"\bhigh\b", src):
        found.append("high")

    # Keep "light" wind-specific to avoid snow false positives.
    if re.search(r"\blight\s+wind\b", src) or re.search(r"\bwinds?\s+(?:becoming\s+|remain\s+|are\s+)?light\b", src):
        found.append("light")

    return sorted(set(found))


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _overlaps(start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime) -> bool:
    return start_a <= end_b and start_b <= end_a


def _enrich_point_period_with_zone(period_dict: dict[str, Any], zone_data: dict[str, Any] | None) -> dict[str, Any]:
    enriched = dict(period_dict)
    if not zone_data:
        enriched.update(
            {
                "zone_match_found": False,
                "zone_snow_level_feet_mentions": [],
                "zone_snow_accumulation_mentions": [],
                "zone_wind_sustained_speed_mph_values": [],
                "zone_wind_gust_speed_mph_values": [],
                "zone_wind_directions": [],
                "zone_wind_descriptions": [],
                "zone_detailed_forecast": None,
            }
        )
        return enriched

    wind = zone_data.get("wind_details", {})
    enriched.update(
        {
            "zone_match_found": True,
            "zone_snow_level_feet_mentions": zone_data.get("snow_level_feet_mentions", []),
            "zone_snow_accumulation_mentions": zone_data.get("snow_accumulation_mentions", []),
            "zone_wind_sustained_speed_mph_values": wind.get("sustained_speed_mph_values", []),
            "zone_wind_gust_speed_mph_values": wind.get("gust_speed_mph_values", []),
            "zone_wind_directions": wind.get("directions", []),
            "zone_wind_descriptions": wind.get("descriptions", []),
            "zone_detailed_forecast": zone_data.get("detailed_forecast"),
        }
    )
    return enriched


def _tag_period_with_alert_events(
    period_dict: dict[str, Any],
    alerts_by_zone: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    tagged = dict(period_dict)
    period_start = _parse_dt(tagged.get("start_time"))
    period_end = _parse_dt(tagged.get("end_time"))
    if period_start is None or period_end is None:
        tagged["alert_events"] = []
        return tagged

    matched_events: set[str] = set()
    for alerts in alerts_by_zone.values():
        for alert in alerts:
            alert_event = alert.get("event")
            if not alert_event:
                continue
            alert_start = _parse_dt(alert.get("onset")) or _parse_dt(alert.get("effective")) or _parse_dt(alert.get("sent"))
            alert_end = _parse_dt(alert.get("ends")) or _parse_dt(alert.get("expires"))
            if alert_start is None or alert_end is None:
                continue
            if _overlaps(period_start, period_end, alert_start, alert_end):
                matched_events.add(str(alert_event))

    tagged["alert_events"] = sorted(matched_events)
    return tagged


async def build_snapshot(user_agent: str) -> dict[str, Any]:
    async with NWSClient(user_agent) as client:
        alerts_by_zone: dict[str, list[dict[str, Any]]] = {}
        for zone in ALERT_ZONES:
            alerts = await client.get_active_alerts(zone=zone)
            alerts_by_zone[zone] = [_alert_to_dict(a) for a in alerts]

        waz522 = await client.get_zone("forecast", "WAZ522")
        waz522_forecast = await waz522.fetch_forecast(client)
        waz522_snow_wind = []
        waz522_by_name: dict[str, dict[str, Any]] = {}
        waz522_by_index: list[dict[str, Any]] = []
        for period in waz522_forecast.periods:
            parsed = _extract_snow_wind_for_5000ft(period)
            if parsed is not None:
                waz522_snow_wind.append(parsed)
                waz522_by_index.append(parsed)
                key = (period.name or "").strip().lower()
                if key and key not in waz522_by_name:
                    waz522_by_name[key] = parsed

        point = await client.get_point(POINT_LAT, POINT_LON)
        point_forecast = await point.fetch_forecast(client)
        point_hourly = await point.fetch_hourly_forecast(client)
        enriched_point_periods: list[dict[str, Any]] = []
        for idx, period in enumerate(point_forecast.periods):
            base = _forecast_period_to_dict(period)
            key = (period.name or "").strip().lower()
            zone_match = waz522_by_name.get(key)
            if zone_match is None and idx < len(waz522_by_index):
                zone_match = waz522_by_index[idx]
            enriched = _enrich_point_period_with_zone(base, zone_match)
            enriched = _tag_period_with_alert_events(enriched, alerts_by_zone)
            enriched_point_periods.append(enriched)

        return {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "alerts_by_zone": alerts_by_zone,
            "point_forecast": {
                "latitude": POINT_LAT,
                "longitude": POINT_LON,
                "city": point.city,
                "state": point.state,
                "grid_id": point.grid_id,
                "grid_x": point.grid_x,
                "grid_y": point.grid_y,
                "zone_context": {
                    "zone_id": waz522.id,
                    "forecast_offices": waz522.forecast_offices,
                },
                "forecast_periods": enriched_point_periods,
                "hourly_periods": [_forecast_period_to_dict(p) for p in point_hourly.periods[:24]],
            },
        }


async def _main() -> None:
    parser = argparse.ArgumentParser(description="Write a weather snapshot JSON file.")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("weather_snapshot.json"),
        help="Output JSON file path (default: weather_snapshot.json)",
    )
    parser.add_argument(
        "--user-agent",
        default="(weatherstation-nws-snapshot, you@example.com)",
        help="NWS User-Agent contact string",
    )
    args = parser.parse_args()

    snapshot = await build_snapshot(args.user_agent)
    args.out.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    print(f"Wrote {args.out}")


if __name__ == "__main__":
    asyncio.run(_main())
