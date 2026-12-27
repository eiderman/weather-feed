"""Async AWDB client focused on station-triplet workflows."""

from __future__ import annotations

import calendar
import csv
import io
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any

import httpx

from .exceptions import AWDBAPIError

DEFAULT_AWDB_BASE_URL = "https://wcc.sc.egov.usda.gov/awdbRestApi"
# NRCS Report Generator timestamps omit offsets and stay in fixed PST (UTC-8, no DST) year-round.
SNOTEL_FIXED_PST = timezone(timedelta(hours=-8))


def parse_snotel_timestamp(value: str | date | datetime) -> datetime:
    """Parse an NRCS SNOTEL timestamp (fixed PST UTC-8 when naive) into a UTC-aware datetime."""
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=SNOTEL_FIXED_PST)
        return dt.astimezone(timezone.utc).replace(microsecond=0)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=SNOTEL_FIXED_PST).astimezone(timezone.utc)
    text = value.strip()
    if not text:
        raise ValueError("SNOTEL timestamp cannot be empty")
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    if "T" not in normalized and " " in normalized:
        normalized = normalized.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        parsed_date = date.fromisoformat(text)
        dt = datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=SNOTEL_FIXED_PST)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SNOTEL_FIXED_PST)
    return dt.astimezone(timezone.utc).replace(microsecond=0)


def format_utc_timestamp(dt: datetime) -> str:
    """Format a UTC datetime as canonical ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`) for SQLite TEXT storage."""
    utc_dt = parse_snotel_timestamp(dt)
    return utc_dt.isoformat().replace("+00:00", "Z")


class Duration(str, Enum):
    DAILY = "DAILY"
    HOURLY = "HOURLY"
    SEMIMONTHLY = "SEMIMONTHLY"
    MONTHLY = "MONTHLY"
    CALENDAR_YEAR = "CALENDAR_YEAR"
    WATER_YEAR = "WATER_YEAR"


def _normalize_duration(duration: Duration | str) -> Duration:
    if isinstance(duration, Duration):
        return duration
    normalized = duration.strip().upper()
    try:
        return Duration(normalized)
    except ValueError as exc:
        valid = ", ".join(item.value for item in Duration)
        raise ValueError(f"Unsupported duration '{duration}'. Expected one of: {valid}") from exc


def _format_date_param(value: str | date | datetime | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _normalize_elements(elements: list[str]) -> str:
    cleaned = sorted({item.strip().upper() for item in elements if item and item.strip()})
    if not cleaned:
        raise ValueError("elements must contain at least one non-empty element code")
    return ",".join(cleaned)


def _extract_payload_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("stations", "stationMetadataList", "data", "values", "items", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _extract_triplet(station: dict[str, Any]) -> str | None:
    for key in ("stationTriplet", "station_triplet", "triplet", "stationId"):
        value = station.get(key)
        if isinstance(value, str) and value:
            return value
    return None


@dataclass(slots=True)
class SnotelObservation:
    station_triplet: str
    element_code: str
    ordinal: int
    duration: Duration
    start_date: datetime
    end_date: datetime
    value: float | None
    qc_flag: str | None = None
    qa_flag: str | None = None
    orig_value: float | None = None
    orig_qc_flag: str | None = None
    average: float | None = None
    median: float | None = None
    extras: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        self.duration = _normalize_duration(self.duration)
        self.start_date = parse_snotel_timestamp(self.start_date)
        self.end_date = parse_snotel_timestamp(self.end_date)


class AWDBClient:
    """Async client for AWDB REST endpoints."""

    def __init__(
        self,
        user_agent: str,
        *,
        base_url: str = DEFAULT_AWDB_BASE_URL,
        timeout: float = 180.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not user_agent.strip():
            raise ValueError("user_agent must be non-empty")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        parsed = httpx.URL(self.base_url)
        self.report_base_url = f"{parsed.scheme}://{parsed.host}"
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            headers={
                "User-Agent": user_agent,
                "Accept": "application/json",
            },
        )

    async def __aenter__(self) -> "AWDBClient":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    @staticmethod
    def _params(**raw: str | int | bool | None) -> dict[str, str]:
        out: dict[str, str] = {}
        for key, value in raw.items():
            if value is None:
                continue
            if isinstance(value, bool):
                out[key] = "true" if value else "false"
            else:
                out[key] = str(value)
        return out

    async def _request_json(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, str] | None = None,
    ) -> Any:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            url = path_or_url
        else:
            url = f"{self.base_url}{path_or_url}"
        try:
            response = await self.client.request(method=method, url=url, params=params, follow_redirects=True)
        except httpx.HTTPError as exc:
            raise AWDBAPIError(f"Request failed: {exc}") from exc
        if response.status_code >= 400:
            detail: str | None = None
            try:
                json_payload = response.json()
                if isinstance(json_payload, dict):
                    detail = json_payload.get("message") or json_payload.get("detail")
            except ValueError:
                detail = response.text[:500] or None
            raise AWDBAPIError(
                f"AWDB API returned HTTP {response.status_code} for {url}",
                status_code=response.status_code,
                detail=detail,
            )
        try:
            return response.json()
        except ValueError as exc:
            raise AWDBAPIError(f"AWDB API returned non-JSON response for {url}") from exc

    async def _request_text(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, str] | None = None,
    ) -> str:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            url = path_or_url
        else:
            url = f"{self.base_url}{path_or_url}"
        try:
            response = await self.client.request(method=method, url=url, params=params, follow_redirects=True)
        except httpx.HTTPError as exc:
            raise AWDBAPIError(f"Request failed: {exc}") from exc
        if response.status_code >= 400:
            detail = response.text[:500] or None
            raise AWDBAPIError(
                f"AWDB API returned HTTP {response.status_code} for {url}",
                status_code=response.status_code,
                detail=detail,
            )
        return response.text

    async def list_stations(
        self,
        *,
        station_triplets: str | None = None,
        station_names: str | None = None,
        dco_codes: str | None = None,
        county_names: str | None = None,
        elements: str | None = None,
        durations: str | None = None,
        hucs: str | None = None,
        active_only: bool | None = None,
        return_station_elements: bool | None = None,
    ) -> list[dict[str, Any]]:
        params = self._params(
            stationTriplets=station_triplets,
            stationNames=station_names,
            dcoCodes=dco_codes,
            countyNames=county_names,
            elements=elements,
            durations=durations,
            hucs=hucs,
            activeOnly=active_only,
            returnStationElements=return_station_elements,
        )
        payload = await self._request_json("GET", "/services/v1/stations", params=params or None)
        return _extract_payload_list(payload)

    async def find_station_triplets(
        self,
        *,
        station_names: str | None = None,
        dco_codes: str | None = None,
        county_names: str | None = None,
        elements: str | None = None,
        durations: str | None = None,
        hucs: str | None = None,
        active_only: bool | None = None,
    ) -> list[str]:
        stations = await self.list_stations(
            station_names=station_names,
            dco_codes=dco_codes,
            county_names=county_names,
            elements=elements,
            durations=durations,
            hucs=hucs,
            active_only=active_only,
        )
        seen: set[str] = set()
        for station in stations:
            triplet = _extract_triplet(station)
            if triplet:
                seen.add(triplet)
        return sorted(seen)

    async def get_station_metadata(self, station_triplet: str, *, return_station_elements: bool = False) -> dict[str, Any]:
        if not station_triplet.strip():
            raise ValueError("station_triplet must be non-empty")
        payload = await self._request_json(
            "GET",
            "/services/v1/stations",
            params=self._params(
                stationTriplets=station_triplet,
                returnStationElements=return_station_elements,
            ),
        )
        stations = _extract_payload_list(payload)
        if stations:
            return stations[0]
        raise AWDBAPIError(f"Station metadata not found for {station_triplet}")

    async def get_station_elements(self, station_triplet: str) -> list[dict[str, Any]]:
        if not station_triplet.strip():
            raise ValueError("station_triplet must be non-empty")
        metadata = await self.get_station_metadata(station_triplet, return_station_elements=True)
        raw = metadata.get("stationElements")
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        return []

    async def get_data(
        self,
        station_triplet: str,
        *,
        element_code: str = "WTEQ",
        begin_date: str | date | datetime | None = None,
        end_date: str | date | datetime | None = None,
        duration: Duration | str = Duration.DAILY,
        ordinal: int = 1,
        get_flags: bool = True,
    ) -> list[SnotelObservation]:
        return await self.get_data_for_elements(
            station_triplet,
            elements=[element_code],
            begin_date=begin_date,
            end_date=end_date,
            duration=duration,
            ordinal=ordinal,
            get_flags=get_flags,
        )

    async def get_data_for_elements(
        self,
        station_triplet: str,
        *,
        elements: list[str],
        begin_date: str | date | datetime | None = None,
        end_date: str | date | datetime | None = None,
        duration: Duration | str = Duration.DAILY,
        ordinal: int = 1,
        get_flags: bool = True,
    ) -> list[SnotelObservation]:
        if not station_triplet.strip():
            raise ValueError("station_triplet must be non-empty")
        duration_enum = _normalize_duration(duration)
        normalized = sorted({item.strip().upper() for item in elements if item and item.strip()})
        if not normalized:
            raise ValueError("elements must contain at least one non-empty element code")
        begin = _format_date_param(begin_date)
        end = _format_date_param(end_date)
        if not begin or not end:
            raise ValueError("begin_date and end_date are required for reportGenerator CSV")
        fields: tuple[str, ...] = ("value", "qcFlag", "qaFlag") if get_flags else ("value",)
        report_elements = ",".join(f"{code}::{field}" for code in normalized for field in fields)
        path = (
            f"{self.report_base_url}/reportGenerator/view_csv/customSingleStationReport/"
            f"{duration_enum.value.lower()}/{station_triplet}/{begin},{end}/{report_elements}"
        )
        text = await self._request_text("GET", path)
        return self._parse_report_csv(
            text,
            station_triplet=station_triplet,
            element_codes=normalized,
            duration=duration_enum,
            ordinal=ordinal,
            fields=fields,
        )

    @staticmethod
    def _parse_report_csv(
        payload_text: str,
        *,
        station_triplet: str,
        element_codes: list[str],
        duration: Duration | str,
        ordinal: int,
        fields: tuple[str, ...] = ("value",),
    ) -> list[SnotelObservation]:
        duration_enum = _normalize_duration(duration)
        lines = [line for line in payload_text.splitlines() if line and not line.lstrip().startswith("#")]
        if not lines:
            return []
        reader = csv.reader(io.StringIO("\n".join(lines)))
        rows = [row for row in reader if row]
        if not rows:
            return []
        stride = len(fields)
        observations: list[SnotelObservation] = []
        for row in rows:
            timestamp = row[0].strip() if row else ""
            if not timestamp or timestamp.lower() == "date":
                continue
            bounds = AWDBClient._build_date_bounds({"date": timestamp}, duration=duration_enum.value)
            if bounds is None:
                continue
            start_dt = parse_snotel_timestamp(bounds[0])
            end_dt = parse_snotel_timestamp(bounds[1])
            for idx, code in enumerate(element_codes):
                base_col = 1 + idx * stride
                value: float | None = None
                qc_flag: str | None = None
                qa_flag: str | None = None
                for offset, field in enumerate(fields):
                    col_idx = base_col + offset
                    raw = row[col_idx].strip() if col_idx < len(row) else ""
                    if field == "value":
                        value = None if raw == "" else AWDBClient._to_float(raw)
                    elif field == "qcFlag":
                        qc_flag = raw or None
                    elif field == "qaFlag":
                        qa_flag = raw or None
                observations.append(
                    SnotelObservation(
                        station_triplet=station_triplet,
                        element_code=code,
                        ordinal=ordinal,
                        duration=duration_enum,
                        start_date=start_dt,
                        end_date=end_dt,
                        value=value,
                        qc_flag=qc_flag,
                        qa_flag=qa_flag,
                        extras={"source": "reportGenerator_csv"},
                    )
                )
        return observations

    @staticmethod
    def _to_float(value: Any) -> float | None:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _to_int(value: Any) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _build_date_bounds(row: dict[str, Any], *, duration: str) -> tuple[str, str] | None:
        date_value = row.get("date")
        if isinstance(date_value, str) and date_value:
            return date_value, date_value
        collection_date = row.get("collectionDate")
        if isinstance(collection_date, str) and collection_date:
            return collection_date, collection_date
        year = AWDBClient._to_int(row.get("year"))
        month = AWDBClient._to_int(row.get("month"))
        month_part_raw = row.get("monthPart")
        month_part = str(month_part_raw) if month_part_raw is not None else None

        if duration == "SEMIMONTHLY" and year is not None and month is not None and month_part in {"1", "2"}:
            if month_part == "1":
                return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-15"
            last_day = calendar.monthrange(year, month)[1]
            return f"{year:04d}-{month:02d}-16", f"{year:04d}-{month:02d}-{last_day:02d}"

        if duration == "MONTHLY" and year is not None and month is not None:
            last_day = calendar.monthrange(year, month)[1]
            return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"

        if duration == "WATER_YEAR" and year is not None:
            return f"{year - 1:04d}-10-01", f"{year:04d}-09-30"

        if duration == "CALENDAR_YEAR" and year is not None:
            return f"{year:04d}-01-01", f"{year:04d}-12-31"

        if year is not None and month is not None:
            return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-01"
        if year is not None:
            day = f"{year:04d}-01-01"
            return day, day
        return None

    @staticmethod
    def _parse_data_payload(
        payload: Any,
        *,
        station_triplet: str,
        element_code: str,
        ordinal: int,
        duration: str,
    ) -> list[SnotelObservation]:
        observations: list[SnotelObservation] = []
        if not isinstance(payload, list):
            return observations

        for station_block in payload:
            if not isinstance(station_block, dict):
                continue
            resolved_station_triplet = station_block.get("stationTriplet")
            if not isinstance(resolved_station_triplet, str) or not resolved_station_triplet:
                resolved_station_triplet = station_triplet
            data_blocks = station_block.get("data")
            if not isinstance(data_blocks, list):
                continue

            for data_block in data_blocks:
                if not isinstance(data_block, dict):
                    continue
                station_element = data_block.get("stationElement")
                resolved_element_code = element_code
                resolved_ordinal = ordinal
                resolved_duration = duration
                if isinstance(station_element, dict):
                    ec = station_element.get("elementCode")
                    if isinstance(ec, str) and ec:
                        resolved_element_code = ec
                    ord_raw = AWDBClient._to_int(station_element.get("ordinal"))
                    if ord_raw is not None:
                        resolved_ordinal = ord_raw
                    dur_raw = station_element.get("durationName")
                    if isinstance(dur_raw, str) and dur_raw:
                        resolved_duration = dur_raw

                values = data_block.get("values")
                if not isinstance(values, list):
                    continue
                for row in values:
                    if not isinstance(row, dict):
                        continue
                    bounds = AWDBClient._build_date_bounds(row, duration=resolved_duration)
                    if not bounds:
                        continue
                    start_date, end_date = bounds
                    extras = {
                        key: value
                        for key, value in row.items()
                        if key
                        not in {
                            "date",
                            "collectionDate",
                            "year",
                            "month",
                            "monthPart",
                            "value",
                            "qcFlag",
                            "qaFlag",
                            "origValue",
                            "origQcFlag",
                            "average",
                            "median",
                        }
                    }
                    if isinstance(station_element, dict):
                        extras["stationElement"] = station_element
                    observations.append(
                        SnotelObservation(
                            station_triplet=resolved_station_triplet,
                            element_code=resolved_element_code,
                            ordinal=resolved_ordinal,
                            duration=resolved_duration,
                            start_date=start_date,
                            end_date=end_date,
                            value=AWDBClient._to_float(row.get("value")),
                            qc_flag=str(row.get("qcFlag")) if row.get("qcFlag") is not None else None,
                            qa_flag=str(row.get("qaFlag")) if row.get("qaFlag") is not None else None,
                            orig_value=AWDBClient._to_float(row.get("origValue")),
                            orig_qc_flag=str(row.get("origQcFlag")) if row.get("origQcFlag") is not None else None,
                            average=AWDBClient._to_float(row.get("average")),
                            median=AWDBClient._to_float(row.get("median")),
                            extras=json.loads(json.dumps(extras, default=str)) if extras else None,
                        )
                    )
        return observations
