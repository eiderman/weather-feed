"""Shared async HTTP retry, backoff, and timeout helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Mapping

import httpx


def is_retryable_status(status_code: int) -> bool:
    """Return True for transient HTTP status codes worth retrying."""
    return status_code == 429 or 500 <= status_code < 600


def retry_delay(
    attempt: int,
    retry_backoff_seconds: float,
    response: httpx.Response | None = None,
    *,
    max_retry_after: float = 10.0,
) -> float:
    """Compute exponential backoff delay, honoring numeric HTTP 429 Retry-After headers."""
    if retry_backoff_seconds == 0.0:
        return 0.0
    if response is not None and response.status_code == 429:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                parsed = float(retry_after.strip())
                if parsed >= 0:
                    return min(parsed, max_retry_after)
            except ValueError:
                pass
    return retry_backoff_seconds * (2**attempt)


def per_attempt_timeout(outer_timeout: float) -> float:
    """Choose a per-request HTTP timeout shorter than `outer_timeout` so retries can run."""
    if outer_timeout <= 5.0:
        return outer_timeout
    return min(15.0, max(5.0, outer_timeout / 2.5))


async def request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    params: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
    max_retries: int = 2,
    retry_backoff_seconds: float = 0.5,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    follow_redirects: bool = True,
) -> httpx.Response:
    """Execute an HTTP request with bounded retries on transport errors and 429/5xx statuses."""
    response: httpx.Response | None = None
    for attempt in range(max_retries + 1):
        try:
            response = await client.request(
                method=method,
                url=url,
                params=params,
                headers=headers,
                follow_redirects=follow_redirects,
            )
        except httpx.TransportError:
            if attempt < max_retries:
                await sleep(retry_delay(attempt, retry_backoff_seconds))
                continue
            raise

        if is_retryable_status(response.status_code) and attempt < max_retries:
            await sleep(retry_delay(attempt, retry_backoff_seconds, response))
            continue
        break

    assert response is not None
    return response
