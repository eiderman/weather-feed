"""Custom exceptions for the NWS client."""

from __future__ import annotations


class NWSAPIError(Exception):
    """Raised for HTTP or payload errors from api.weather.gov."""

    def __init__(self, message: str, *, status_code: int | None = None, detail: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
