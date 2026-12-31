"""Async typed client for NOAA SWPC aurora, geomagnetic, and solar wind JSON feeds."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from weatherstation.http import request_with_retry

from .exceptions import SWPCAPIError
from .models import (
    AuroraSnapshot,
    GeomagneticAlert,
    GeomagneticAlertKind,
    KpForecastPoint,
    KpStatus,
    OvationSummary,
    SolarWindSummary,
)

DEFAULT_SWPC_BASE_URL = "https://services.swpc.noaa.gov"

KP_1M_PATH = "/json/planetary_k_index_1m.json"
KP_3H_PATH = "/products/noaa-planetary-k-index.json"
KP_FORECAST_PATH = "/products/noaa-planetary-k-index-forecast.json"
NOAA_SCALES_PATH = "/products/noaa-scales.json"
ALERTS_PATH = "/products/alerts.json"
OVATION_PATH = "/json/ovation_aurora_latest.json"
RTSW_MAG_PATH = "/json/rtsw/rtsw_mag_1m.json"
RTSW_WIND_PATH = "/json/rtsw/rtsw_wind_1m.json"

_VALID_FROM_RE = re.compile(r"Valid From:\s*(\d{4}\s+[A-Za-z]{3}\s+\d{1,2}\s+\d{4}\s+UTC)", re.IGNORECASE)
_VALID_TO_RE = re.compile(r"(?:Valid To|Now Valid Until):\s*(\d{4}\s+[A-Za-z]{3}\s+\d{1,2}\s+\d{4}\s+UTC)", re.IGNORECASE)
_HEADLINE_RE = re.compile(
    r"^(?:CONTINUED\s+)?(?:WARNING|WATCH|ALERT|SUMMARY|EXTENDED WARNING):.*$",
    re.MULTILINE | re.IGNORECASE,
)
_G_SCALE_RE = re.compile(r"G([1-5])", re.IGNORECASE)
_ALERT_G_RE = re.compile(r"\bG([1-5])\b")
_ALERT_K_RE = re.compile(r"K-index of ([0-9])", re.IGNORECASE)
# Watch "Highest Storm Level Predicted by Day:" entries, e.g. "Dec 31:  G2 (Moderate)" or "Jan 01:  None (Below G1)".
_WATCH_DAY_RE = re.compile(r"\b([A-Z][a-z]{2})\s+(\d{1,2}):\s+(?:G([1-5])|None)\b")
_MONTHS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}


def parse_swpc_timestamp(raw: str) -> datetime:
    """Parse SWPC timestamp strings into UTC-aware datetime objects."""
    text = raw.strip()
    if not text:
        raise ValueError("Empty SWPC timestamp")

    if text.upper().endswith(" UTC"):
        parsed = datetime.strptime(text[:-4].strip(), "%Y %b %d %H%M")
        return parsed.replace(tzinfo=timezone.utc)

    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def lon_to_ovation_grid(longitude: float) -> int:
    """Convert signed longitude (-180..180) to integer OVATION 0..359 grid longitude."""
    return round(longitude) % 360


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _normalize_tabular_rows(payload: Any) -> list[dict[str, Any]]:
    """Support both SWPC list-of-dicts payloads and legacy header-row list-of-lists."""
    if not isinstance(payload, list) or not payload:
        return []
    first = payload[0]
    if isinstance(first, dict):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(first, list):
        headers = [str(col) for col in first]
        rows: list[dict[str, Any]] = []
        for raw_row in payload[1:]:
            if isinstance(raw_row, list):
                rows.append(dict(zip(headers, raw_row)))
        return rows
    return []


def _parse_kp_1m(payload: Any) -> tuple[float | None, datetime | None]:
    rows = _normalize_tabular_rows(payload)
    latest_kp: float | None = None
    latest_time: datetime | None = None
    for row in rows:
        time_raw = row.get("time_tag")
        kp_val = _to_float(row.get("estimated_kp"))
        if kp_val is None:
            kp_val = _to_float(row.get("kp_index"))
        if not time_raw or kp_val is None:
            continue
        ts = parse_swpc_timestamp(str(time_raw))
        if latest_time is None or ts >= latest_time:
            latest_time = ts
            latest_kp = kp_val
    return latest_kp, latest_time


def _parse_kp_3h(payload: Any) -> tuple[float | None, datetime | None]:
    rows = _normalize_tabular_rows(payload)
    latest_kp: float | None = None
    latest_time: datetime | None = None
    for row in rows:
        time_raw = row.get("time_tag")
        kp_val = _to_float(row.get("Kp"))
        if kp_val is None:
            kp_val = _to_float(row.get("kp"))
        if not time_raw or kp_val is None:
            continue
        ts = parse_swpc_timestamp(str(time_raw))
        if latest_time is None or ts >= latest_time:
            latest_time = ts
            latest_kp = kp_val
    return latest_kp, latest_time


def _parse_kp_forecast(payload: Any, *, now: datetime) -> tuple[tuple[KpForecastPoint, ...], float | None, int | None]:
    rows = _normalize_tabular_rows(payload)
    window_start = now - timedelta(hours=3)
    window_end = now + timedelta(hours=72)

    points: list[KpForecastPoint] = []
    for row in rows:
        time_raw = row.get("time_tag")
        kp_val = _to_float(row.get("kp"))
        if kp_val is None:
            kp_val = _to_float(row.get("Kp"))
        if not time_raw or kp_val is None:
            continue
        ts = parse_swpc_timestamp(str(time_raw))
        if ts < window_start or ts > window_end:
            continue
        obs_raw = str(row.get("observed") or "predicted").strip().lower()
        status: KpStatus = (
            obs_raw if obs_raw in {"observed", "estimated", "predicted"} else "predicted"
        )  # type: ignore[assignment]
        scale_raw = row.get("noaa_scale")
        noaa_scale = str(scale_raw).strip() if scale_raw not in (None, "") else None
        points.append(KpForecastPoint(time=ts, kp=kp_val, status=status, noaa_scale=noaa_scale))

    points.sort(key=lambda p: p.time)
    forecast_only = [p for p in points if p.status in {"estimated", "predicted"} or p.time >= now]
    peak_kp = max((p.kp for p in forecast_only), default=None)

    peak_g: int | None = None
    for point in forecast_only:
        if point.noaa_scale:
            match = _G_SCALE_RE.search(point.noaa_scale)
            if match:
                val = int(match.group(1))
                peak_g = val if peak_g is None else max(peak_g, val)

    return tuple(points), peak_kp, peak_g


def _parse_noaa_scales(payload: Any) -> tuple[int | None, str | None, int | None]:
    if not isinstance(payload, dict):
        raise ValueError("Expected JSON object for noaa-scales.json")

    current_scale: int | None = None
    current_text: str | None = None
    current_entry = payload.get("0")
    if isinstance(current_entry, dict):
        g_info = current_entry.get("G")
        if isinstance(g_info, dict):
            current_scale = _to_int(g_info.get("Scale"))
            text_val = g_info.get("Text")
            current_text = str(text_val).strip() if text_val not in (None, "") else None

    forecast_max: int | None = None
    for key in ("1", "2", "3"):
        entry = payload.get(key)
        if not isinstance(entry, dict):
            continue
        g_info = entry.get("G")
        if not isinstance(g_info, dict):
            continue
        scale_val = _to_int(g_info.get("Scale"))
        if scale_val is not None:
            forecast_max = scale_val if forecast_max is None else max(forecast_max, scale_val)

    return current_scale, current_text, forecast_max


def _is_geomagnetic_alert(product_id: str, message: str) -> bool:
    pid = product_id.upper()
    if pid.startswith(("K", "A")) and any(ch.isdigit() for ch in pid):
        return True
    lower = message.lower()
    return "geomagnetic" in lower or "aurora" in lower


def _alert_kind(headline: str) -> GeomagneticAlertKind:
    upper = headline.upper()
    for prefix, kind in (
        ("WATCH", "watch"),
        ("WARNING", "warning"),
        ("EXTENDED WARNING", "warning"),
        ("CONTINUED ALERT", "alert"),
        ("ALERT", "alert"),
        ("SUMMARY", "summary"),
    ):
        if upper.startswith(prefix):
            return kind  # type: ignore[return-value]
    return "other"


def _watch_daily_levels(message: str, issue_time: datetime) -> tuple[tuple[date, int], ...]:
    """Parse per-UTC-day predicted G levels from a geomagnetic storm watch."""
    _, sep, tail = message.partition("Highest Storm Level Predicted by Day")
    if not sep:
        return ()
    levels: dict[date, int] = {}
    for month_name, day_raw, g_raw in _WATCH_DAY_RE.findall(tail):
        month = _MONTHS.get(month_name)
        if month is None:
            continue
        # Pick the year that puts the day nearest the issue time (handles Dec -> Jan).
        candidates = []
        for year in (issue_time.year - 1, issue_time.year, issue_time.year + 1):
            try:
                candidates.append(date(year, month, int(day_raw)))
            except ValueError:
                continue
        if not candidates:
            continue
        day = min(candidates, key=lambda d: abs((d - issue_time.date()).days))
        levels[day] = int(g_raw) if g_raw else 0
    return tuple(sorted(levels.items()))


def _alert_g_scale(text: str) -> int | None:
    """Highest NOAA G level stated in alert text (G-category or K-index - 4), else None."""
    levels = [int(m) for m in _ALERT_G_RE.findall(text)]
    levels += [max(0, int(m) - 4) for m in _ALERT_K_RE.findall(text)]
    return max(levels) if levels else None


def _parse_geomagnetic_alerts(payload: Any, *, now: datetime) -> tuple[GeomagneticAlert, ...]:
    if not isinstance(payload, list):
        raise ValueError("Expected JSON list for alerts.json")

    active: list[GeomagneticAlert] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        product_id = str(item.get("product_id") or "").strip()
        message = str(item.get("message") or "").strip()
        issue_raw = item.get("issue_datetime")
        if not product_id or not message or not issue_raw:
            continue
        if not _is_geomagnetic_alert(product_id, message):
            continue

        issue_time = parse_swpc_timestamp(str(issue_raw))
        valid_from_match = _VALID_FROM_RE.search(message)
        valid_to_match = _VALID_TO_RE.search(message)
        valid_from = parse_swpc_timestamp(valid_from_match.group(1)) if valid_from_match else None
        valid_to = parse_swpc_timestamp(valid_to_match.group(1)) if valid_to_match else None

        headline_match = _HEADLINE_RE.search(message)
        headline = headline_match.group(0).strip() if headline_match else f"SWPC {product_id}"
        kind = _alert_kind(headline)
        daily = _watch_daily_levels(message, issue_time) if kind == "watch" else ()
        if daily:
            # Watches carry no Valid From/To; they cover the listed UTC days.
            valid_from = valid_from or datetime.combine(daily[0][0], datetime.min.time(), timezone.utc)
            valid_to = valid_to or datetime.combine(
                daily[-1][0] + timedelta(days=1), datetime.min.time(), timezone.utc
            )
        if daily:
            g_scale: int | None = max(level for _, level in daily)
        else:
            body = message.split("Potential Impacts", 1)[0]
            g_scale = _alert_g_scale(body)

        if valid_to is not None:
            if valid_to < now:
                continue
        elif now - issue_time > timedelta(hours=24):
            continue

        active.append(
            GeomagneticAlert(
                product_id=product_id,
                issue_time=issue_time,
                headline=headline,
                message=message,
                valid_from=valid_from,
                valid_to=valid_to,
                kind=kind,
                g_scale=g_scale,
                daily_g_scale=daily,
            )
        )

    active.sort(key=lambda a: (a.issue_time, a.product_id), reverse=True)
    return tuple(active)


def parse_ovation_aurora(payload: Any, latitude: float, longitude: float) -> OvationSummary:
    """Extract local overhead and northern-horizon max aurora probability in one pass."""
    if not isinstance(payload, dict):
        raise ValueError("Expected JSON object for ovation_aurora_latest.json")
    coords = payload.get("coordinates")
    if not isinstance(coords, list):
        raise ValueError("Missing 'coordinates' list in OVATION payload")

    site_lon = lon_to_ovation_grid(longitude)
    site_lat = max(-90, min(90, round(latitude)))
    north_lat_min = min(90, site_lat + 1)
    north_lat_max = min(90, site_lat + 5)
    north_lons = {(site_lon + delta) % 360 for delta in range(-2, 3)}

    overhead: int | None = None
    north_max: int | None = None

    for point in coords:
        if not isinstance(point, list) or len(point) < 3:
            continue
        lon_i = _to_int(point[0])
        lat_i = _to_int(point[1])
        prob_i = _to_int(point[2])
        if lon_i is None or lat_i is None or prob_i is None:
            continue
        lon_norm = lon_i % 360
        if lon_norm == site_lon and lat_i == site_lat:
            overhead = prob_i
        if lon_norm in north_lons and north_lat_min <= lat_i <= north_lat_max:
            north_max = prob_i if north_max is None else max(north_max, prob_i)

    obs_raw = payload.get("Observation Time")
    fcst_raw = payload.get("Forecast Time")
    obs_time = parse_swpc_timestamp(str(obs_raw)) if obs_raw else None
    fcst_time = parse_swpc_timestamp(str(fcst_raw)) if fcst_raw else None

    return OvationSummary(
        site_lon_360=site_lon,
        site_lat=site_lat,
        observation_time=obs_time,
        forecast_time=fcst_time,
        overhead_probability=overhead,
        north_horizon_max_probability=north_max,
    )


def _select_latest_rtsw_row(rows: list[dict[str, Any]], value_keys: tuple[str, ...]) -> tuple[datetime, dict[str, Any]] | None:
    best_active: tuple[datetime, dict[str, Any]] | None = None
    best_any: tuple[datetime, dict[str, Any]] | None = None

    for row in rows:
        time_raw = row.get("time_tag")
        if not time_raw:
            continue
        if not any(_to_float(row.get(k)) is not None for k in value_keys):
            continue
        ts = parse_swpc_timestamp(str(time_raw))
        if best_any is None or ts > best_any[0]:
            best_any = (ts, row)
        if row.get("active") is True:
            if best_active is None or ts > best_active[0]:
                best_active = (ts, row)

    return best_active or best_any


def parse_solar_wind(mag_payload: Any | None, wind_payload: Any | None) -> SolarWindSummary | None:
    """Parse latest IMF Bz/Bt and solar wind proton speed/density from RTSW feeds."""
    mag_best: tuple[datetime, dict[str, Any]] | None = None
    wind_best: tuple[datetime, dict[str, Any]] | None = None

    if mag_payload is not None:
        mag_best = _select_latest_rtsw_row(_normalize_tabular_rows(mag_payload), ("bz_gsm", "bz_gse", "bt"))
    if wind_payload is not None:
        wind_best = _select_latest_rtsw_row(_normalize_tabular_rows(wind_payload), ("proton_speed", "proton_density"))

    if mag_best is None and wind_best is None:
        return None

    times = [pair[0] for pair in (mag_best, wind_best) if pair is not None]
    observed_at = max(times)

    bz_gsm: float | None = None
    bt: float | None = None
    source: str | None = None
    if mag_best is not None:
        row = mag_best[1]
        bz_gsm = _to_float(row.get("bz_gsm"))
        if bz_gsm is None:
            bz_gsm = _to_float(row.get("bz_gse"))
        bt = _to_float(row.get("bt"))
        if row.get("source"):
            source = str(row["source"])

    speed_kms: float | None = None
    density: float | None = None
    if wind_best is not None:
        row = wind_best[1]
        speed_kms = _to_float(row.get("proton_speed"))
        density = _to_float(row.get("proton_density"))
        if source is None and row.get("source"):
            source = str(row["source"])

    return SolarWindSummary(
        observed_at=observed_at,
        bz_gsm_nt=bz_gsm,
        bt_nt=bt,
        speed_kms=speed_kms,
        density_p_cm3=density,
        source=source,
    )


class SWPCClient:
    """Async typed client for NOAA SWPC space weather and aurora JSON endpoints."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_SWPC_BASE_URL,
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.5,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if retry_backoff_seconds < 0:
            raise ValueError("retry_backoff_seconds must be >= 0")

        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self._sleep = sleep
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            timeout=self.timeout,
            headers={"Accept": "application/json"},
        )

    async def __aenter__(self) -> "SWPCClient":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    async def _request_json(self, path: str) -> Any:
        url = f"{self.base_url}{path}"
        try:
            response = await request_with_retry(
                self.client,
                "GET",
                url,
                max_retries=self.max_retries,
                retry_backoff_seconds=self.retry_backoff_seconds,
                sleep=self._sleep,
            )
        except httpx.HTTPError as exc:
            raise SWPCAPIError(f"Request failed for {path}: {exc}") from exc
        if response.status_code >= 400:
            detail = response.text[:300] or None
            raise SWPCAPIError(
                f"NOAA SWPC returned HTTP {response.status_code} for {path}",
                status_code=response.status_code,
                detail=detail,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise SWPCAPIError(f"NOAA SWPC returned non-JSON response for {path}") from exc

    async def get_aurora_snapshot(
        self,
        latitude: float,
        longitude: float,
        *,
        now: datetime | None = None,
        include_ovation: bool = True,
        include_solar_wind: bool = True,
    ) -> AuroraSnapshot:
        """Fetch core SWPC Kp/scales/alerts plus best-effort OVATION and RTSW solar wind.

        Per-feed failures are recorded in ``AuroraSnapshot.feed_errors`` rather than
        silently swallowed. Raises ``SWPCAPIError`` only if every core feed fails.
        """
        fetched_at = now if now is not None else datetime.now(timezone.utc)
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=timezone.utc)
        else:
            fetched_at = fetched_at.astimezone(timezone.utc)

        feed_paths: list[tuple[str, str]] = [
            ("kp_1m", KP_1M_PATH),
            ("kp_3h", KP_3H_PATH),
            ("kp_forecast", KP_FORECAST_PATH),
            ("scales", NOAA_SCALES_PATH),
            ("alerts", ALERTS_PATH),
        ]
        if include_ovation:
            feed_paths.append(("ovation", OVATION_PATH))
        if include_solar_wind:
            feed_paths.append(("rtsw_mag", RTSW_MAG_PATH))
            feed_paths.append(("rtsw_wind", RTSW_WIND_PATH))

        raw_results = await asyncio.gather(
            *(self._request_json(path) for _, path in feed_paths),
            return_exceptions=True,
        )

        payloads: dict[str, Any] = {}
        feed_errors: dict[str, str] = {}
        for (name, _), result in zip(feed_paths, raw_results):
            if isinstance(result, BaseException):
                feed_errors[name] = str(result)
            else:
                payloads[name] = result

        core_feeds = ("kp_1m", "kp_3h", "kp_forecast", "scales", "alerts")
        if all(name in feed_errors for name in core_feeds):
            summary = "; ".join(f"{name}: {feed_errors[name]}" for name in core_feeds)
            raise SWPCAPIError(f"All core NOAA SWPC feeds failed: {summary}")

        observed_kp: float | None = None
        observed_kp_time: datetime | None = None
        if "kp_1m" in payloads:
            try:
                observed_kp, observed_kp_time = _parse_kp_1m(payloads["kp_1m"])
            except (KeyError, TypeError, ValueError) as exc:
                feed_errors["kp_1m"] = f"Parse error: {exc}"

        if observed_kp is None and "kp_3h" in payloads:
            try:
                observed_kp, observed_kp_time = _parse_kp_3h(payloads["kp_3h"])
            except (KeyError, TypeError, ValueError) as exc:
                feed_errors["kp_3h"] = f"Parse error: {exc}"

        kp_forecast: tuple[KpForecastPoint, ...] = ()
        forecast_kp_max: float | None = None
        forecast_g_from_kp: int | None = None
        if "kp_forecast" in payloads:
            try:
                kp_forecast, forecast_kp_max, forecast_g_from_kp = _parse_kp_forecast(
                    payloads["kp_forecast"],
                    now=fetched_at,
                )
            except (KeyError, TypeError, ValueError) as exc:
                feed_errors["kp_forecast"] = f"Parse error: {exc}"

        current_g_scale: int | None = None
        current_g_text: str | None = None
        forecast_g_scale_max: int | None = None
        if "scales" in payloads:
            try:
                current_g_scale, current_g_text, forecast_g_scale_max = _parse_noaa_scales(payloads["scales"])
            except (KeyError, TypeError, ValueError) as exc:
                feed_errors["scales"] = f"Parse error: {exc}"

        if forecast_g_from_kp is not None:
            forecast_g_scale_max = (
                forecast_g_from_kp
                if forecast_g_scale_max is None
                else max(forecast_g_scale_max, forecast_g_from_kp)
            )

        active_alerts: tuple[GeomagneticAlert, ...] = ()
        if "alerts" in payloads:
            try:
                active_alerts = _parse_geomagnetic_alerts(payloads["alerts"], now=fetched_at)
            except (KeyError, TypeError, ValueError) as exc:
                feed_errors["alerts"] = f"Parse error: {exc}"

        ovation: OvationSummary | None = None
        if "ovation" in payloads:
            try:
                ovation = parse_ovation_aurora(payloads["ovation"], latitude, longitude)
            except (KeyError, TypeError, ValueError) as exc:
                feed_errors["ovation"] = f"Parse error: {exc}"

        solar_wind: SolarWindSummary | None = None
        if "rtsw_mag" in payloads or "rtsw_wind" in payloads:
            try:
                solar_wind = parse_solar_wind(payloads.get("rtsw_mag"), payloads.get("rtsw_wind"))
            except (KeyError, TypeError, ValueError) as exc:
                feed_errors["solar_wind"] = f"Parse error: {exc}"

        return AuroraSnapshot(
            fetched_at=fetched_at,
            observed_kp=observed_kp,
            observed_kp_time=observed_kp_time,
            current_g_scale=current_g_scale,
            current_g_text=current_g_text,
            forecast_g_scale_max=forecast_g_scale_max,
            forecast_kp_max=forecast_kp_max,
            kp_forecast=kp_forecast,
            active_alerts=active_alerts,
            ovation=ovation,
            solar_wind=solar_wind,
            feed_errors=feed_errors,
        )
