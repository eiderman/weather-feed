"""Custom exceptions for the astronomy package."""

from __future__ import annotations


class AstronomyError(Exception):
    """Base exception for astronomy and space weather errors."""


class SWPCAPIError(AstronomyError):
    """Raised for HTTP or payload errors from NOAA SWPC endpoints."""

    def __init__(self, message: str, *, status_code: int | None = None, detail: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
