"""Custom exceptions for the CWOP surface observation client."""

from __future__ import annotations


class CWOPAPIError(Exception):
    """Raised for transport, HTTP, or upstream API errors when fetching CWOP observations."""

    def __init__(self, message: str, *, status_code: int | None = None, detail: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
