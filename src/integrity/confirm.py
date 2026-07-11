"""Turns a suspicious spreadsheet cell into a registry-backed observation.

The rule this module enforces: the tool may report that a cell cannot hold the
symbol it appears to hold, but only an external authority may establish that the
recovered token names a real gene. Nothing here reasons about biology.

Output language is deliberately non-accusatory. A finding is a flag for human
review, never an assertion that an author made an error.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from integrity.extract.spreadsheet import CorruptionFinding, Evidence
from integrity.models import SymbolStatus, SymbolVerdict


class Resolver(Protocol):
    """Anything that can resolve a symbol against a naming authority."""

    def resolve(self, symbol: str) -> SymbolVerdict:  # pragma: no cover - structural type
        ...


class Confirmation(Enum):
    """How strongly a registry backs a suspected corruption."""

    CONFIRMED = "confirmed"
    INCONCLUSIVE = "inconclusive"
    UNRECOVERABLE = "unrecoverable"


class InconclusiveReason(Enum):
    """Why a flagged cell was not tied to a named gene.

    A registry that answered and matched nothing is a result. A registry that
    never answered is an absence of one. Collapsing the two would let a rate
    limited scan read as a scan that found less corruption.
    """

    NO_REGISTRY_MATCH = "no_registry_match"
    REGISTRY_UNAVAILABLE = "registry_unavailable"


@dataclass(frozen=True)
class ConfirmedFinding:
    """A corruption finding after consulting the naming authority.

    Attributes:
        finding: The originating spreadsheet observation.
        confirmation: Whether a registry backs the reconstruction.
        recovered_symbol: The candidate the registry recognised.
        approved_symbol: That candidate's current approved symbol.
        hgnc_id: The stable accession of the recognised gene.
        reason: Why an inconclusive finding stayed inconclusive.
    """

    finding: CorruptionFinding
    confirmation: Confirmation
    recovered_symbol: str | None = None
    approved_symbol: str | None = None
    hgnc_id: str | None = None
    alternatives: tuple[str, ...] = ()
    reason: InconclusiveReason | None = None

    @property
    def is_unverified(self) -> bool:
        """Whether this cell was left unchecked because a registry never answered."""
        return self.reason is InconclusiveReason.REGISTRY_UNAVAILABLE

    @property
    def _observation(self) -> str:
        """States how the cell fails to hold a symbol, at the strength of its evidence.

        A typed date cell is proof: the workbook stores a date where a symbol
        belongs, and no gene symbol is a date. Date-shaped text is a resemblance
        that survives CSV export, where the type does not, so it is described as
        a reading rather than asserted as a fact.
        """
        where = f"{self.finding.sheet}!{self.finding.coordinate}"
        if self.finding.evidence is Evidence.DATE_CELL:
            return (
                f"{where} stores {self.finding.raw!r} as a typed date cell, so it "
                "cannot be a gene symbol"
            )
        if self.finding.evidence is Evidence.NUMERIC_COERCION:
            return f"{where} stores the number {self.finding.raw}, so it cannot be a gene symbol"
        return (
            f"{where} holds the text {self.finding.raw!r}, which reads as a date rather "
            "than a gene symbol"
        )

    @property
    def summary(self) -> str:
        """A one-line, non-accusatory description suitable for a report."""
        if self.confirmation is Confirmation.CONFIRMED:
            others = (
                f" It could equally be {' or '.join(self.alternatives)}."
                if self.alternatives
                else ""
            )
            return (
                f"{self._observation}. {self.recovered_symbol} is a human gene "
                f"({self.hgnc_id}, approved as {self.approved_symbol}).{others} "
                "Flag for human review."
            )
        if self.confirmation is Confirmation.UNRECOVERABLE:
            return (
                f"{self._observation}. The original identifier is not recoverable. "
                "Flag for human review."
            )
        if self.is_unverified:
            return (
                f"{self._observation}, but the registry could not be reached, so the "
                "reconstruction was not verified. The symbol was not disproved. "
                "Flag for human review."
            )
        return (
            f"{self._observation}, but no registry-backed reconstruction was found. "
            "Flag for human review."
        )


def confirm_finding(finding: CorruptionFinding, resolver: Resolver) -> ConfirmedFinding:
    """Asks a naming authority whether a reconstructed symbol names a real gene.

    Args:
        finding: A cell whose stored value cannot be a gene symbol.
        resolver: The naming authority to consult, typically `HgncOracle`.

    Returns:
        The finding annotated with the authority's answer. Every candidate is
        consulted rather than stopping at the first hit, because a date can
        reconstruct to two genuinely different genes. Candidates naming the same
        gene as the primary reconstruction, such as a symbol and its renamed
        form, are not reported as alternatives. A cell the authority never
        answered for stays flagged and is marked unverified, never cleared.
    """
    if finding.evidence is Evidence.NUMERIC_COERCION:
        return ConfirmedFinding(finding=finding, confirmation=Confirmation.UNRECOVERABLE)

    answers = [(candidate, resolver.resolve(candidate)) for candidate in finding.candidates]
    recognised = [(candidate, verdict) for candidate, verdict in answers if verdict.is_valid]
    if not recognised:
        unreachable = any(
            verdict.status is SymbolStatus.UNAVAILABLE for _, verdict in answers
        )
        return ConfirmedFinding(
            finding=finding,
            confirmation=Confirmation.INCONCLUSIVE,
            reason=(
                InconclusiveReason.REGISTRY_UNAVAILABLE
                if unreachable
                else InconclusiveReason.NO_REGISTRY_MATCH
            ),
        )

    primary, verdict = recognised[0]
    seen_genes = {verdict.hgnc_id}
    alternatives = []
    for candidate, other in recognised[1:]:
        if other.hgnc_id not in seen_genes:
            seen_genes.add(other.hgnc_id)
            alternatives.append(candidate)

    return ConfirmedFinding(
        finding=finding,
        confirmation=Confirmation.CONFIRMED,
        recovered_symbol=primary,
        approved_symbol=verdict.resolved_symbol,
        hgnc_id=verdict.hgnc_id,
        alternatives=tuple(alternatives),
    )
