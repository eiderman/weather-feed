"""Custom exceptions for the Open-Meteo client."""

from __future__ import annotations


class OpenMeteoAPIError(Exception):
    """Raised for HTTP or payload errors from Open-Meteo APIs."""

    def __init__(self, message: str, *, status_code: int | None = None, detail: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
