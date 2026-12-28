"""Unit tests for multi-zone NWS alert deduplication and border-zone snow-level fusion."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from weatherstation.sources.nws.fusion import (
    classify_nws_alert_category,
    deduplicate_nws_alerts,
    extract_snow_accumulations,
    extract_snow_level_feet,
    fetch_nws_fusion,
    parse_nws_zone_period,
)
from weatherstation_nws import Alert, ForecastPeriod, NWSClient


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Rain and snow likely. Snow level around 4500 to 5000 feet. New snow accumulation of 2 to 4 inches possible.",
            [4500, 5000],
        ),
        (
            "Rain changing to snow in the evening. Snow level lowering to around 4,500 feet after midnight.",
            [4500],
        ),
        (
            "Snow level near 4000 feet in the morning, rising to 5500 feet in the afternoon.",
            [4000, 5500],
        ),
        (
            "Heavy snow above 4500 feet with total snow accumulations of 6 to 10 inches.",
            [4500],
        ),
        (
            "Snow showers likely, mainly down to 4000 feet.",
            [4000],
        ),
        (
            "Mostly sunny with highs near 65 and west winds 10 to 15 mph.",
            [],
        ),
    ],
)
def test_extract_snow_level_feet_variants(text: str, expected: list[int]) -> None:
    assert extract_snow_level_feet(text) == expected


def test_extract_snow_accumulations() -> None:
    text = (
        "Snow likely. Snow level around 4500 feet. "
        "New snow accumulation of 2 to 4 inches possible. "
        "Light snow accumulations. "
        "Little or no snow accumulation below 3500 feet."
    )
    assert extract_snow_accumulations(text) == [
        "New snow accumulation of 2 to 4 inches possible",
        "Light snow accumulations",
        "Little or no snow accumulation below 3500 feet",
    ]


def test_parse_nws_zone_period_focus_threshold() -> None:
    in_focus_period = ForecastPeriod(
        number=1,
        name="Tonight",
        is_daytime=False,
        detailed_forecast="Snow likely. Snow level around 4500 to 5000 feet. New snow accumulation of 1 to 3 inches.",
    )
    parsed = parse_nws_zone_period(in_focus_period, snow_level_threshold_m=1524.0)
    assert parsed.snow_mentioned is True
    assert parsed.snow_level_mentions_m == [1371.6, 1524.0]
    assert parsed.snow_level_min_m == 1371.6
    assert parsed.snow_level_in_focus is True
    assert parsed.snow_accumulation_mentions == ["New snow accumulation of 1 to 3 inches"]

    above_threshold = ForecastPeriod(
        number=2,
        name="Tomorrow",
        is_daytime=True,
        detailed_forecast="Rain. Snow level around 6500 feet.",
    )
    parsed_high = parse_nws_zone_period(above_threshold, snow_level_threshold_m=1524.0)
    assert parsed_high.snow_mentioned is True
    assert parsed_high.snow_level_min_m == 1981.2
    assert parsed_high.snow_level_in_focus is False


def test_deduplicate_nws_alerts_preserves_zones_and_orders_by_severity() -> None:
    shared_alert = Alert(
        id="urn:oid:2.49.0.1.840.0.shared",
        event="Winter Storm Warning",
        severity="Severe",
        headline="Winter Storm Warning for East Slopes",
        sent="2026-12-27T10:00:00-08:00",
        onset="2026-12-27T12:00:00-08:00",
        expires="2026-12-28T06:00:00-08:00",
    )
    minor_alert = Alert(
        id="urn:oid:2.49.0.1.840.0.minor",
        event="Wind Advisory",
        severity="Minor",
        headline="Wind Advisory for WAZ048",
        sent="2026-12-27T09:00:00-08:00",
        onset="2026-12-27T10:00:00-08:00",
        expires="2026-12-27T20:00:00-08:00",
    )
    deduped = deduplicate_nws_alerts(
        {
            "WAZ523": [shared_alert],
            "WAZ048": [shared_alert, minor_alert],
        }
    )
    assert len(deduped) == 2
    assert deduped[0].event == "Winter Storm Warning"
    assert deduped[0].zones == ["WAZ048", "WAZ523"]
    assert deduped[0].sent_utc == "2026-12-27T18:00:00Z"
    assert deduped[1].event == "Wind Advisory"
    assert deduped[1].zones == ["WAZ048"]


def test_fetch_nws_fusion_isolates_single_zone_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/alerts/active":
            zone = request.url.params.get("zone")
            if zone == "WAZ523":
                return httpx.Response(
                    200,
                    json={
                        "features": [
                            {
                                "id": "urn:alert:1",
                                "properties": {
                                    "event": "Winter Weather Advisory",
                                    "severity": "Moderate",
                                    "sent": "2026-12-27T16:00:00Z",
                                },
                            }
                        ]
                    },
                )
            return httpx.Response(503, json={"detail": "OTX alerts temporarily unavailable"})

        if request.url.path == "/zones/forecast/WAZ523/forecast":
            return httpx.Response(
                200,
                json={
                    "properties": {
                        "updated": "2026-12-27T15:30:00+00:00",
                        "periods": [
                            {
                                "number": 1,
                                "name": "Tonight",
                                "detailedForecast": "Snow likely above 4500 feet. Snow accumulation of 2 to 4 inches.",
                            }
                        ],
                    }
                },
            )
        if request.url.path == "/zones/forecast/WAZ048/forecast":
            return httpx.Response(404, json={"detail": "Zone forecast not found"})

        return httpx.Response(404)

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="https://api.weather.gov",
            transport=httpx.MockTransport(handler),
        ) as http_client:
            nws = NWSClient("(test, test@example.com)", client=http_client, max_retries=0)
            result = await fetch_nws_fusion(
                nws,
                alert_zones=("WAZ523", "WAZ048"),
                snow_zones=("WAZ523", "WAZ048"),
                now=datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc),
            )

        assert result.status.status == "degraded"
        assert result.status.sub_sources["alerts:WAZ523"].status == "ok"
        assert result.status.sub_sources["alerts:WAZ048"].status == "offline"
        assert result.status.sub_sources["forecast:WAZ523"].status == "ok"
        assert result.status.sub_sources["forecast:WAZ048"].status == "offline"
        assert len(result.alerts) == 1
        assert result.alerts[0].zones == ["WAZ523"]
        assert list(result.zone_forecasts.keys()) == ["WAZ523"]
        assert result.zone_forecasts["WAZ523"].updated_at_utc == "2026-12-27T15:30:00Z"
        assert result.zone_forecasts["WAZ523"].periods[0].snow_level_in_focus is True

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ("Winter Storm Warning", "winter"),
        ("Blizzard Warning", "winter"),
        ("Red Flag Warning", "fire"),
        ("Fire Weather Watch", "fire"),
        ("High Wind Warning", "wind"),
        ("Wind Advisory", "wind"),
        ("Flash Flood Watch", "flood"),
        ("Excessive Heat Warning", "heat"),
        ("Freeze Warning", "cold"),
        ("Severe Thunderstorm Warning", "storm"),
        ("Dense Fog Advisory", "fog"),
        ("Air Quality Alert", "air_quality"),
        ("Special Weather Statement", "other"),
        (None, "other"),
    ],
)
def test_classify_nws_alert_category(event: str | None, expected: str) -> None:
    assert classify_nws_alert_category(event) == expected
