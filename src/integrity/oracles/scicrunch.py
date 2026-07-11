"""Research Resource Identifier resolution against the SciCrunch resolver.

The resolver needs no API key. A registered identifier returns at least one hit,
a fabricated one returns zero. Identifiers are validated syntactically first, so
a typo never reaches the network and never reports as unregistered.
"""

import re
import time
from collections.abc import Callable
from typing import Any

import httpx

from integrity.models import RridStatus, RridVerdict
from integrity.oracles.transport import SleepFn, with_retry

SCICRUNCH_RESOLVER_URL = "https://scicrunch.org/resolver"

# A source prefix, then a separator that is `_` (AB_2313772) or `:` (MGI:3810462
# for mouse strains), then the identifier. Requiring the separator rejects a bare
# typo before it reaches the network; allowing `:` stops a real strain citation
# from being called malformed.
RRID_PATTERN = re.compile(r"^(?:RRID:)?([A-Z]{2,}[_:][A-Za-z0-9._:\-]*[A-Za-z0-9])$")

GetFn = Callable[[str], dict[str, Any]]


class ScicrunchOracle:
    """Reports whether an RRID resolves at SciCrunch."""

    def __init__(self, get: GetFn) -> None:
        """Initialises the oracle.

        Args:
            get: Callable taking a bare RRID and returning the parsed resolver body.
        """
        self._get = get

    def resolve(self, identifier: str) -> RridVerdict:
        """Resolves one Research Resource Identifier.

        Args:
            identifier: An RRID, with or without the `RRID:` prefix.

        Returns:
            A verdict. A syntactically invalid identifier reports MALFORMED and
            is never submitted, so a typo is not mistaken for a fabrication.
        """
        match = RRID_PATTERN.match(identifier.strip())
        if not match:
            return RridVerdict(query=identifier, status=RridStatus.MALFORMED)

        rrid = match.group(1)
        total = self._get(rrid).get("hits", {}).get("total", 0)
        status = RridStatus.REGISTERED if total else RridStatus.UNREGISTERED
        return RridVerdict(query=identifier, status=status, rrid=rrid)


def _resolver_getter(client: httpx.Client, sleep: SleepFn) -> GetFn:
    """Builds a resolver getter that retries transient failures and degrades to a typed error.

    The resolver answers an unregistered identifier with HTTP 404 and a well
    formed body reporting zero hits. That is an answer, not a transport failure,
    so 404 is passed through; only other error codes are retried and, if they
    persist, raised as `RegistryUnavailableError`.

    Args:
        client: The HTTP client to issue requests through.
        sleep: Blocking sleep used between retries, injectable for tests.

    Returns:
        A callable taking a bare RRID and returning the parsed resolver body.
    """

    def get(rrid: str) -> dict[str, Any]:
        def call() -> dict[str, Any]:
            response = client.get(f"/RRID:{rrid}.json")
            if response.status_code != httpx.codes.NOT_FOUND:
                response.raise_for_status()
            return response.json()

        return with_retry(call, sleep=sleep)

    return get


def live_scicrunch(timeout: float = 15.0, sleep: SleepFn = time.sleep) -> ScicrunchOracle:
    """Builds an oracle bound to the public SciCrunch resolver.

    Args:
        timeout: Per-request timeout in seconds.
        sleep: Blocking sleep used between retries.

    Returns:
        A `ScicrunchOracle` issuing real HTTP requests that degrade to a typed
        `RegistryUnavailableError` when the resolver cannot be reached, so an
        outage is never mistaken for an unregistered identifier.
    """
    client = httpx.Client(base_url=SCICRUNCH_RESOLVER_URL, timeout=timeout, follow_redirects=True)
    return ScicrunchOracle(get=_resolver_getter(client, sleep))
