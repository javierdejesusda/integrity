"""Cell-line resolution against Cellosaurus, the cell-line naming authority.

Cellosaurus exposes no top-level `problematic` boolean, despite the term
appearing throughout its documentation. The misidentification signal is a
comment whose category is exactly `Problematic cell line`, carrying the
registry's own prose explanation. A tool that reads a `problematic` field gets
`None` for every line, contaminated or not, and silently passes them all.
"""

from collections.abc import Callable
from typing import Any

import httpx

from integrity.models import CellLineStatus, CellLineVerdict

CELLOSAURUS_BASE_URL = "https://api.cellosaurus.org"

PROBLEMATIC_CATEGORY = "Problematic cell line"

GetFn = Callable[[str, dict[str, Any]], dict[str, Any]]


def _lines(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Extracts the cell-line records from a Cellosaurus response body."""
    return body.get("Cellosaurus", {}).get("cell-line-list", [])


def _primary_accession(line: dict[str, Any]) -> str | None:
    """Returns the primary accession of a cell-line record, if present."""
    for entry in line.get("accession-list", []):
        if entry.get("type") == "primary":
            return entry.get("value")
    return None


class CellosaurusOracle:
    """Reports whether Cellosaurus records a named cell line as problematic."""

    def __init__(self, get: GetFn) -> None:
        """Initialises the oracle.

        Args:
            get: Callable taking a path and query parameters, returning parsed JSON.
        """
        self._get = get

    def resolve(self, name: str) -> CellLineVerdict:
        """Resolves a cell-line name to a Cellosaurus verdict.

        Args:
            name: The cell-line name as written in the source document.

        Returns:
            A verdict quoting the registry's explanation when the line is
            recorded as problematic.
        """
        query = name.strip()
        if not query:
            return CellLineVerdict(query=name, status=CellLineStatus.UNKNOWN)

        found = _lines(
            self._get(
                "/search/cell-line",
                {"q": f"id:{query}", "format": "json", "fields": "ac,id", "rows": 1},
            )
        )
        if not found:
            return CellLineVerdict(query=query, status=CellLineStatus.UNKNOWN)

        accession = _primary_accession(found[0])
        if accession is None:
            return CellLineVerdict(query=query, status=CellLineStatus.UNKNOWN)

        records = _lines(self._get(f"/cell-line/{accession}", {"format": "json"}))
        comments = records[0].get("comment-list", []) if records else []
        for comment in comments:
            if comment.get("category") == PROBLEMATIC_CATEGORY:
                return CellLineVerdict(
                    query=query,
                    status=CellLineStatus.PROBLEMATIC,
                    accession=accession,
                    note=comment.get("value", ""),
                )

        return CellLineVerdict(query=query, status=CellLineStatus.OK, accession=accession)


def live_cellosaurus(timeout: float = 10.0) -> CellosaurusOracle:
    """Builds an oracle bound to the public Cellosaurus API.

    Args:
        timeout: Per-request timeout in seconds.

    Returns:
        A `CellosaurusOracle` issuing real HTTP requests.
    """
    client = httpx.Client(base_url=CELLOSAURUS_BASE_URL, timeout=timeout)

    def get(path: str, params: dict[str, Any]) -> dict[str, Any]:
        response = client.get(path, params=params)
        response.raise_for_status()
        return response.json()

    return CellosaurusOracle(get=get)
