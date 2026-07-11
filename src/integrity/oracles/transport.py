"""Bounded retry around the HTTP calls every registry oracle makes.

A scan of one real supplement issues a registry lookup per distinct symbol, over
a hundred of them. Without a retry a single 429 from a shared rate limiter ends
the scan, and without a typed failure the caller cannot tell an unreachable
registry from a registry that answered "no".
"""

import time
from collections.abc import Callable
from typing import TypeVar

import httpx

from integrity.models import RegistryUnavailableError

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

MAX_ATTEMPTS = 3
BASE_DELAY_SECONDS = 0.5
MAX_DELAY_SECONDS = 8.0

SleepFn = Callable[[float], None]

T = TypeVar("T")


def _backoff_delay(attempt: int, base_delay: float) -> float:
    """Returns the delay in seconds before the attempt following `attempt`."""
    return min(base_delay * 2 ** (attempt - 1), MAX_DELAY_SECONDS)


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Reads a `Retry-After` delay, ignoring the HTTP-date form.

    The value is capped: a registry asking for an hour is asking for longer than
    any scan should block, and waiting is not more honest than reporting.
    """
    header = response.headers.get("Retry-After")
    if header is None:
        return None
    try:
        return min(float(header), MAX_DELAY_SECONDS)
    except ValueError:
        return None


def with_retry(
    call: Callable[[], T],
    *,
    attempts: int = MAX_ATTEMPTS,
    base_delay: float = BASE_DELAY_SECONDS,
    sleep: SleepFn = time.sleep,
) -> T:
    """Calls a registry, retrying transient failures with exponential backoff.

    Args:
        call: The request to issue. Must raise `httpx.HTTPStatusError` or
            `httpx.RequestError` on failure.
        attempts: How many times to call before giving up.
        base_delay: Seconds to wait before the second attempt, doubling after.
        sleep: Blocking sleep, injectable so tests never wait.

    Returns:
        Whatever `call` returns on its first success.

    Raises:
        RegistryUnavailableError: When no attempt succeeded, or the registry
            answered with a status that retrying cannot mend.
    """
    for attempt in range(1, attempts + 1):
        delay = _backoff_delay(attempt, base_delay)
        try:
            return call()
        except httpx.HTTPStatusError as error:
            if error.response.status_code not in RETRYABLE_STATUS_CODES:
                raise RegistryUnavailableError(
                    f"the registry answered {error.response.status_code} for "
                    f"{error.request.url.path}"
                ) from error
            reason = f"the registry answered {error.response.status_code}"
            delay = _retry_after_seconds(error.response) or delay
        except httpx.RequestError as error:
            reason = f"the registry could not be reached ({error.__class__.__name__})"

        if attempt == attempts:
            raise RegistryUnavailableError(f"{reason} after {attempts} attempts")
        sleep(delay)

    raise AssertionError("unreachable: the final attempt either returns or raises")
