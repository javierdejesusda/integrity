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
from integrity.models import SymbolVerdict


class Resolver(Protocol):
    """Anything that can resolve a symbol against a naming authority."""

    def resolve(self, symbol: str) -> SymbolVerdict:  # pragma: no cover - structural type
        ...


class Confirmation(Enum):
    """How strongly a registry backs a suspected corruption."""

    CONFIRMED = "confirmed"
    INCONCLUSIVE = "inconclusive"
    UNRECOVERABLE = "unrecoverable"


@dataclass(frozen=True)
class ConfirmedFinding:
    """A corruption finding after consulting the naming authority.

    Attributes:
        finding: The originating spreadsheet observation.
        confirmation: Whether a registry backs the reconstruction.
        recovered_symbol: The candidate the registry recognised.
        approved_symbol: That candidate's current approved symbol.
        hgnc_id: The stable accession of the recognised gene.
    """

    finding: CorruptionFinding
    confirmation: Confirmation
    recovered_symbol: str | None = None
    approved_symbol: str | None = None
    hgnc_id: str | None = None
    alternatives: tuple[str, ...] = ()

    @property
    def summary(self) -> str:
        """A one-line, non-accusatory description suitable for a report."""
        where = f"{self.finding.sheet}!{self.finding.coordinate}"
        if self.confirmation is Confirmation.CONFIRMED:
            others = (
                f" It could equally be {' or '.join(self.alternatives)}."
                if self.alternatives
                else ""
            )
            return (
                f"{where} holds {self.finding.raw!r}, which cannot be a gene symbol. "
                f"{self.recovered_symbol} is a human gene ({self.hgnc_id}, approved as "
                f"{self.approved_symbol}).{others} Flag for human review."
            )
        if self.confirmation is Confirmation.UNRECOVERABLE:
            return (
                f"{where} holds the number {self.finding.raw}, which cannot be a gene symbol. "
                "The original identifier is not recoverable. Flag for human review."
            )
        return (
            f"{where} holds {self.finding.raw!r}, which cannot be a gene symbol, but no "
            "registry-backed reconstruction was found. Flag for human review."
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
        form, are not reported as alternatives.
    """
    if finding.evidence is Evidence.NUMERIC_COERCION:
        return ConfirmedFinding(finding=finding, confirmation=Confirmation.UNRECOVERABLE)

    recognised = [
        (candidate, verdict)
        for candidate in finding.candidates
        if (verdict := resolver.resolve(candidate)).is_valid
    ]
    if not recognised:
        return ConfirmedFinding(finding=finding, confirmation=Confirmation.INCONCLUSIVE)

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
