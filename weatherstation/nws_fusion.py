"""Multi-zone NWS alert deduplication and border-zone snow-level fusion (WAZ522 / WAZ048)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from weatherstation_nws import Alert, Forecast, ForecastPeriod, NWSClient
from weatherstation_units import Length

from .formatting import SourceStatus, StatusLevel, round_opt, to_utc_iso
from .schema import NWSAlertCategory, NWSAlertItem, NWSZoneForecast, NWSZonePeriod

_SEVERITY_RANK: dict[str, int] = {
    "extreme": 0,
    "severe": 1,
    "moderate": 2,
    "minor": 3,
    "unknown": 4,
}

# Matches explicit "snow level ..." clauses, including ranges like "4500 to 5000 feet"
# and transitions like "lowering to around 4,500 feet" or "rising to 5500 feet".
_SNOW_LEVEL_PHRASE_RE = re.compile(
    r"snow\s+level(?:s)?\s+"
    r"(?:(?:lowering|falling|dropping|rising|climbing)\s+to\s+)?"
    r"(?:around|near|at|to|from|above|below|between)?\s*"
    r"(\d{1,2},?\d{3})(?:\s*(?:to|and|-)\s*(\d{1,2},?\d{3}))?\s*(?:feet|ft)\b",
    flags=re.IGNORECASE,
)

# Matches elevation-qualified snow clauses used by PDT/OTX such as
# "snow above 4500 feet", "accumulations above 4500 to 5000 feet", "snow down to 4000 feet".
_SNOW_ELEVATION_QUALIFIER_RE = re.compile(
    r"(?:snow(?:\s+accumulation(?:s)?)?|accumulation(?:s)?)\s+"
    r"(?:[^.;]{0,40}?)\b(?:above|down\s+to|at\s+and\s+above)\s+"
    r"(?:around|near)?\s*(\d{1,2},?\d{3})(?:\s*(?:to|and|-)\s*(\d{1,2},?\d{3}))?\s*(?:feet|ft)\b",
    flags=re.IGNORECASE,
)

# Matches standalone "above 4500 feet" / "down to 4500 feet" when the sentence mentions snow.
_SENTENCE_ABOVE_FEET_RE = re.compile(
    r"\b(?:above|down\s+to|at\s+and\s+above)\s+(?:around|near)?\s*"
    r"(\d{1,2},?\d{3})(?:\s*(?:to|and|-)\s*(\d{1,2},?\d{3}))?\s*(?:feet|ft)\b",
    flags=re.IGNORECASE,
)

# Matches follow-up transitions like ", rising to 5500 feet in the afternoon" when the sentence mentions snow level.
_SENTENCE_TRANSITION_FEET_RE = re.compile(
    r"\b(?:rising|lowering|falling|dropping|climbing)\s+to\s+(?:around|near)?\s*"
    r"(\d{1,2},?\d{3})(?:\s*(?:to|and|-)\s*(\d{1,2},?\d{3}))?\s*(?:feet|ft)\b",
    flags=re.IGNORECASE,
)

_SNOW_ACCUMULATION_RE = re.compile(
    r"(?:little\s+or\s+no\s+snow\s+accumulation[^.;]*|"
    r"(?:(?:new|light|moderate|heavy|minor|significant|additional)\s+)?snow\s+accumulation(?:s)?"
    r"(?:\s+(?:of|up\s+to|around|near)\s+[^.;]+)?)",
    flags=re.IGNORECASE,
)


def _parse_feet_token(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = raw.replace(",", "").strip()
    if not cleaned.isdigit():
        return None
    value = int(cleaned)
    if 500 <= value <= 20000:
        return value
    return None


def extract_snow_level_feet(text: str) -> list[int]:
    """Extract sorted unique snow-level elevations (in feet) from NWS zone forecast prose."""
    if not text or "snow" not in text.lower():
        return []

    found: set[int] = set()
    for pattern in (_SNOW_LEVEL_PHRASE_RE, _SNOW_ELEVATION_QUALIFIER_RE):
        for match in pattern.finditer(text):
            for group in match.groups():
                parsed = _parse_feet_token(group)
                if parsed is not None:
                    found.add(parsed)

    for sentence in re.split(r"(?<=[.!?])\s+", text):
        lower_sentence = sentence.lower()
        if "snow" not in lower_sentence:
            continue
        for match in _SENTENCE_ABOVE_FEET_RE.finditer(sentence):
            for group in match.groups():
                parsed = _parse_feet_token(group)
                if parsed is not None:
                    found.add(parsed)
        if "snow level" in lower_sentence:
            for match in _SENTENCE_TRANSITION_FEET_RE.finditer(sentence):
                for group in match.groups():
                    parsed = _parse_feet_token(group)
                    if parsed is not None:
                        found.add(parsed)

    return sorted(found)


def extract_snow_accumulations(text: str) -> list[str]:
    """Extract normalized snow-accumulation mention clauses from NWS forecast prose."""
    if not text or "snow" not in text.lower():
        return []
    seen: list[str] = []
    seen_lower: set[str] = set()
    for match in _SNOW_ACCUMULATION_RE.finditer(text):
        clause = " ".join(match.group(0).strip().rstrip(".,;").split())
        key = clause.lower()
        if clause and key not in seen_lower:
            seen_lower.add(key)
            seen.append(clause)
    return seen


def parse_nws_zone_period(
    period: ForecastPeriod,
    *,
    snow_level_threshold_m: float = 1524.0,
) -> NWSZonePeriod:
    """Convert an NWS ForecastPeriod into a metric NWSZonePeriod with snow-level extraction."""
    text = (period.detailed_forecast or period.short_forecast or "").strip() or None
    snow_mentioned = bool(text and "snow" in text.lower())
    feet_mentions = extract_snow_level_feet(text or "")
    mentions_m = [
        val
        for ft in feet_mentions
        if (val := round_opt(Length.from_ft(ft).m, 1)) is not None
    ]
    min_m = min(mentions_m) if mentions_m else None
    in_focus = bool(
        snow_mentioned and (min_m is None or min_m <= snow_level_threshold_m)
    )
    accum_mentions = extract_snow_accumulations(text or "")

    return NWSZonePeriod(
        number=period.number,
        name=period.name,
        detailed_forecast=text,
        snow_mentioned=snow_mentioned,
        snow_level_mentions_m=mentions_m,
        snow_level_min_m=min_m,
        snow_level_in_focus=in_focus,
        snow_accumulation_mentions=accum_mentions,
    )


def build_nws_zone_forecast(
    zone_id: str,
    forecast: Forecast,
    *,
    snow_level_threshold_m: float = 1524.0,
    zone_name: str | None = None,
    forecast_office: str | None = None,
) -> NWSZoneForecast:
    """Build a typed NWSZoneForecast from a single NWS zone Forecast response."""
    updated_raw = forecast.update_time or forecast.generated_at
    periods = [
        parse_nws_zone_period(period, snow_level_threshold_m=snow_level_threshold_m)
        for period in forecast.periods
    ]
    return NWSZoneForecast(
        zone_id=zone_id,
        zone_name=zone_name,
        forecast_office=forecast_office,
        updated_at_utc=to_utc_iso(updated_raw),
        periods=periods,
    )


def classify_nws_alert_category(event: str | None) -> NWSAlertCategory:
    """Classify an NWS alert event name into a normalized hazard category for icons/styling."""
    text = (event or "").strip().lower()
    if not text:
        return "other"
    if any(k in text for k in ("red flag", "fire weather", "fire warning")):
        return "fire"
    if any(k in text for k in ("blizzard", "winter", "snow", "ice storm", "freezing rain", "sleet", "avalanche")):
        return "winter"
    if any(k in text for k in ("wind", "gale", "high wind")):
        return "wind"
    if any(k in text for k in ("flood", "hydrologic", "debris flow")):
        return "flood"
    if any(k in text for k in ("thunderstorm", "tornado", "severe storm")):
        return "storm"
    if any(k in text for k in ("heat",)):
        return "heat"
    if any(k in text for k in ("freeze", "frost", "cold", "chill")):
        return "cold"
    if any(k in text for k in ("fog",)):
        return "fog"
    if any(k in text for k in ("air quality", "smoke", "dust", "ashfall")):
        return "air_quality"
    return "other"


def deduplicate_nws_alerts(
    alerts_by_zone: Mapping[str, Sequence[Alert]],
) -> list[NWSAlertItem]:
    """Deduplicate active NWS alerts across border zones while preserving sorted zone attribution."""
    merged: dict[str, tuple[Alert, set[str]]] = {}

    for zone_id in sorted(alerts_by_zone.keys()):
        for alert in alerts_by_zone[zone_id]:
            dedup_key = alert.id.strip() if alert.id and alert.id.strip() else (
                f"{alert.event or ''}|{alert.headline or ''}|{alert.sent or ''}|{alert.expires or ''}"
            )
            if dedup_key not in merged:
                merged[dedup_key] = (alert, {zone_id})
            else:
                merged[dedup_key][1].add(zone_id)

    items: list[NWSAlertItem] = []
    for alert, zones in merged.values():
        items.append(
            NWSAlertItem(
                id=alert.id,
                event=alert.event,
                category=classify_nws_alert_category(alert.event),
                severity=alert.severity,
                certainty=alert.certainty,
                urgency=alert.urgency,
                headline=alert.headline,
                description=alert.description,
                instruction=alert.instruction,
                sent_utc=to_utc_iso(alert.sent),
                onset_utc=to_utc_iso(alert.onset),
                effective_utc=to_utc_iso(alert.effective),
                expires_utc=to_utc_iso(alert.expires),
                ends_utc=to_utc_iso(alert.ends),
                area_desc=alert.area_desc,
                sender_name=alert.sender_name,
                zones=sorted(zones),
            )
        )

    items.sort(
        key=lambda item: (
            _SEVERITY_RANK.get((item.severity or "").strip().lower(), 99),
            item.onset_utc or item.effective_utc or item.sent_utc or "",
            item.event or "",
            item.id,
        )
    )
    return items


@dataclass(frozen=True, slots=True)
class NWSFusionResult:
    """Result of resilient multi-zone NWS alerts + zone forecast fusion."""

    alerts: list[NWSAlertItem]
    zone_forecasts: dict[str, NWSZoneForecast]
    status: SourceStatus


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


async def fetch_nws_fusion(
    client: NWSClient,
    *,
    alert_zones: Sequence[str],
    snow_zones: Sequence[str],
    snow_level_threshold_m: float = 1524.0,
    now: datetime | None = None,
) -> NWSFusionResult:
    """Fetch active alerts and zone forecasts for all configured border zones with per-zone isolation."""
    fetched_at_utc = to_utc_iso(_utc_now(now))
    unique_alert_zones = list(dict.fromkeys(z.strip().upper() for z in alert_zones if z.strip()))
    unique_snow_zones = list(dict.fromkeys(z.strip().upper() for z in snow_zones if z.strip()))

    alert_tasks = [client.get_active_alerts(zone=zone_id) for zone_id in unique_alert_zones]
    forecast_tasks = [client.get_zone_forecast("forecast", zone_id) for zone_id in unique_snow_zones]
    zone_meta_tasks = [client.get_zone("forecast", zone_id) for zone_id in unique_snow_zones]

    results = await asyncio.gather(*alert_tasks, *forecast_tasks, *zone_meta_tasks, return_exceptions=True)
    n_alert = len(unique_alert_zones)
    n_snow = len(unique_snow_zones)
    alert_results = results[:n_alert]
    forecast_results = results[n_alert : n_alert + n_snow]
    zone_meta_results = results[n_alert + n_snow :]

    zone_meta_by_id: dict[str, tuple[str | None, str | None]] = {}
    for zone_id, meta in zip(unique_snow_zones, zone_meta_results):
        if isinstance(meta, BaseException):
            continue
        office_code: str | None = None
        if meta.forecast_offices:
            office_code = meta.forecast_offices[0].rstrip("/").rsplit("/", 1)[-1] or None
        zone_meta_by_id[zone_id] = (meta.name, office_code)

    sub_sources: dict[str, SourceStatus] = {}
    alerts_by_zone: dict[str, Sequence[Alert]] = {}
    zone_forecasts: dict[str, NWSZoneForecast] = {}
    timestamps: list[str] = []
    errors: list[str] = []

    for zone_id, result in zip(unique_alert_zones, alert_results):
        key = f"alerts:{zone_id}"
        if isinstance(result, BaseException):
            msg = str(result)
            errors.append(f"{key}: {msg}")
            sub_sources[key] = SourceStatus(
                status="offline",
                fetched_at_utc=fetched_at_utc,
                error=msg,
            )
            continue
        alerts_by_zone[zone_id] = result
        latest_sent = max(
            (ts for alert in result if (ts := to_utc_iso(alert.sent)) is not None),
            default=None,
        )
        if latest_sent is not None:
            timestamps.append(latest_sent)
        sub_sources[key] = SourceStatus(
            status="ok",
            fetched_at_utc=fetched_at_utc,
            data_timestamp_utc=latest_sent,
        )

    for zone_id, result in zip(unique_snow_zones, forecast_results):
        key = f"forecast:{zone_id}"
        if isinstance(result, BaseException):
            msg = str(result)
            errors.append(f"{key}: {msg}")
            sub_sources[key] = SourceStatus(
                status="offline",
                fetched_at_utc=fetched_at_utc,
                error=msg,
            )
            continue
        zone_name, forecast_office = zone_meta_by_id.get(zone_id, (None, None))
        zone_forecast = build_nws_zone_forecast(
            zone_id,
            result,
            snow_level_threshold_m=snow_level_threshold_m,
            zone_name=zone_name,
            forecast_office=forecast_office,
        )
        zone_forecasts[zone_id] = zone_forecast
        if zone_forecast.updated_at_utc is not None:
            timestamps.append(zone_forecast.updated_at_utc)
        sub_sources[key] = SourceStatus(
            status="ok",
            fetched_at_utc=fetched_at_utc,
            data_timestamp_utc=zone_forecast.updated_at_utc,
        )

    ok_count = sum(1 for item in sub_sources.values() if item.status == "ok")
    total_count = len(sub_sources)
    if total_count == 0:
        overall_status: StatusLevel = "disabled"
    elif ok_count == total_count:
        overall_status = "ok"
    elif ok_count > 0:
        overall_status = "degraded"
    else:
        overall_status = "offline"

    status = SourceStatus(
        status=overall_status,
        fetched_at_utc=fetched_at_utc,
        data_timestamp_utc=max(timestamps) if timestamps else None,
        error="; ".join(errors) if errors else None,
        sub_sources=dict(sorted(sub_sources.items())),
    )

    return NWSFusionResult(
        alerts=deduplicate_nws_alerts(alerts_by_zone),
        zone_forecasts=dict(sorted(zone_forecasts.items())),
        status=status,
    )
