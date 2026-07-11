"""Value types shared by every registry oracle.

A verdict never asserts that a paper is wrong. It records what an external
authority does or does not know about a token, so a human can review it.
"""

from dataclasses import dataclass
from enum import Enum


class RegistryUnavailableError(Exception):
    """A naming authority could not be reached, or refused to answer.

    Distinct from a registry that answered and did not recognise a token. The
    first leaves a token unchecked, the second is a result.
    """


class SymbolStatus(Enum):
    """How an authoritative registry recognises a submitted gene symbol."""

    APPROVED = "approved"
    RENAMED = "renamed"
    ALIAS = "alias"
    AMBIGUOUS = "ambiguous"
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"


_VALID_STATUSES = frozenset({SymbolStatus.APPROVED, SymbolStatus.RENAMED, SymbolStatus.ALIAS})


@dataclass(frozen=True)
class SymbolVerdict:
    """The outcome of resolving one token against HGNC.

    Attributes:
        query: The token exactly as it appeared in the source document.
        status: Which tier of the registry recognised the token, if any.
        resolved_symbol: The current approved symbol, when resolution succeeded.
        hgnc_id: The stable HGNC accession of the resolved gene.
        note: Human-readable detail, used to explain ambiguity or unavailability.
    """

    query: str
    status: SymbolStatus
    resolved_symbol: str | None = None
    hgnc_id: str | None = None
    note: str = ""

    @property
    def is_valid(self) -> bool:
        """Whether HGNC recognises the token as naming a real human gene."""
        return self.status in _VALID_STATUSES


class CellLineStatus(Enum):
    """What Cellosaurus knows about a named cell line."""

    OK = "ok"
    PROBLEMATIC = "problematic"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class CellLineVerdict:
    """The outcome of resolving a cell-line name against Cellosaurus.

    Attributes:
        query: The name as written in the source document.
        status: Whether the registry records the line as problematic.
        accession: The stable Cellosaurus accession, such as `CVCL_0372`.
        note: The registry's own explanation, quoted rather than paraphrased.
    """

    query: str
    status: CellLineStatus
    accession: str | None = None
    note: str = ""


class RridStatus(Enum):
    """Whether a Research Resource Identifier resolves at SciCrunch."""

    REGISTERED = "registered"
    UNREGISTERED = "unregistered"
    MALFORMED = "malformed"


@dataclass(frozen=True)
class RridVerdict:
    """The outcome of resolving one RRID.

    Attributes:
        query: The identifier as written, possibly carrying an `RRID:` prefix.
        status: Whether SciCrunch resolves it.
        rrid: The bare identifier actually submitted to the resolver.
    """

    query: str
    status: RridStatus
    rrid: str | None = None
