"""Gene-symbol resolution against HGNC, the naming authority for human genes.

Two properties of this module are load-bearing and were both verified against
the live API:

1. Only exact `/fetch/...` endpoints are used. The fuzzy `/search` endpoint
   resolves the Excel-corrupted token `2-Sep` to PSMB7 with a score of 25.24,
   which would silently turn a corrupted cell green.
2. Tiers are tried in the order approved, previous, alias. `SEPT2` is a
   previous symbol of SEPTIN2 and simultaneously an alias of SEPTIN6, so any
   other order resolves it to the wrong gene.
"""

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

from integrity.models import SymbolStatus, SymbolVerdict

HGNC_BASE_URL = "https://rest.genenames.org"

HGNC_TIERS: tuple[tuple[str, SymbolStatus], ...] = (
    ("symbol", SymbolStatus.APPROVED),
    ("prev_symbol", SymbolStatus.RENAMED),
    ("alias_symbol", SymbolStatus.ALIAS),
)

FetchFn = Callable[[str], dict[str, Any]]


class HgncOracle:
    """Resolves gene symbols through the HGNC exact-match tiers."""

    def __init__(self, fetch: FetchFn) -> None:
        """Initialises the oracle.

        Args:
            fetch: Callable taking an HGNC path such as `fetch/symbol/TP53` and
                returning the parsed JSON body.
        """
        self._fetch = fetch
        self._cache: dict[str, SymbolVerdict] = {}

    def resolve(self, symbol: str) -> SymbolVerdict:
        """Resolves one token against HGNC.

        Results are memoised for the life of the oracle, including negative
        answers. A thousand-row supplement holds few distinct symbols, and a
        corrupted column holds even fewer distinct dates.

        Args:
            symbol: A candidate gene symbol taken verbatim from a document.

        Returns:
            A verdict naming the tier that recognised the token, or UNKNOWN when
            no tier did. Never raises on an unrecognised token.
        """
        query = symbol.strip()
        if not query:
            return SymbolVerdict(query=symbol, status=SymbolStatus.UNKNOWN)
        if cached := self._cache.get(query):
            return cached

        verdict = self._resolve_uncached(query)
        self._cache[query] = verdict
        return verdict

    def _resolve_uncached(self, query: str) -> SymbolVerdict:
        """Walks the HGNC tiers for a symbol that is not yet cached."""
        escaped = quote(query, safe="")
        for tier, status in HGNC_TIERS:
            docs = self._fetch(f"fetch/{tier}/{escaped}")["response"]["docs"]
            if not docs:
                continue
            if len(docs) > 1:
                matches = ", ".join(sorted(doc["symbol"] for doc in docs))
                return SymbolVerdict(
                    query=query,
                    status=SymbolStatus.AMBIGUOUS,
                    note=f"{query} matches several genes as {tier}: {matches}",
                )
            return SymbolVerdict(
                query=query,
                status=status,
                resolved_symbol=docs[0]["symbol"],
                hgnc_id=docs[0].get("hgnc_id"),
            )

        return SymbolVerdict(query=query, status=SymbolStatus.UNKNOWN)


def live_oracle(timeout: float = 10.0) -> HgncOracle:
    """Builds an oracle bound to the public HGNC REST service.

    Args:
        timeout: Per-request timeout in seconds.

    Returns:
        An `HgncOracle` issuing real HTTP requests.
    """
    client = httpx.Client(
        base_url=HGNC_BASE_URL,
        headers={"Accept": "application/json"},
        timeout=timeout,
    )

    def fetch(path: str) -> dict[str, Any]:
        response = client.get(f"/{path}")
        response.raise_for_status()
        return response.json()

    return HgncOracle(fetch=fetch)
