"""Research Resource Identifier resolution against the SciCrunch resolver.

The resolver needs no API key. A registered identifier returns at least one hit,
a fabricated one returns zero. Identifiers are validated syntactically first, so
a typo never reaches the network and never reports as unregistered.
"""

import re
from collections.abc import Callable
from typing import Any

import httpx

from integrity.models import RridStatus, RridVerdict

SCICRUNCH_RESOLVER_URL = "https://scicrunch.org/resolver"

RRID_PATTERN = re.compile(r"^(?:RRID:)?([A-Z]{2,}_[A-Za-z0-9.\-]+)$")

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


def live_scicrunch(timeout: float = 15.0) -> ScicrunchOracle:
    """Builds an oracle bound to the public SciCrunch resolver.

    The resolver answers an unregistered identifier with HTTP 404 and a well
    formed body reporting zero hits. That is an answer, not a transport failure,
    so 404 is passed through and only other error codes raise.

    Args:
        timeout: Per-request timeout in seconds.

    Returns:
        A `ScicrunchOracle` issuing real HTTP requests.
    """
    client = httpx.Client(base_url=SCICRUNCH_RESOLVER_URL, timeout=timeout, follow_redirects=True)

    def get(rrid: str) -> dict[str, Any]:
        response = client.get(f"/RRID:{rrid}.json")
        if response.status_code != httpx.codes.NOT_FOUND:
            response.raise_for_status()
        return response.json()

    return ScicrunchOracle(get=get)
