"""Custom exceptions for AWDB/SNOTEL APIs."""

from __future__ import annotations


class AWDBAPIError(Exception):
    """Raised for HTTP or payload errors from the NRCS AWDB APIs."""

    def __init__(self, message: str, *, status_code: int | None = None, detail: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
