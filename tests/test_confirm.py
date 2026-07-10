"""Tests for the corruption proof chain.

A date sitting in a gene column is suspicious, not proven. It becomes evidence
only when an external registry confirms that the recovered token names a real
human gene. The tool never reasons its way to that conclusion, it asks HGNC.
"""

import pytest

from integrity.confirm import Confirmation, confirm_finding
from integrity.extract.spreadsheet import CorruptionFinding, Evidence
from integrity.models import SymbolStatus, SymbolVerdict


def _oracle(table):
    """Builds a stub resolver over a symbol to verdict table.

    Args:
        table: Mapping of symbol to `SymbolVerdict`.

    Returns:
        An object exposing `resolve`, matching `HgncOracle`.
    """

    class _Stub:
        def resolve(self, symbol):
            return table.get(symbol, SymbolVerdict(query=symbol, status=SymbolStatus.UNKNOWN))

    return _Stub()


def _finding(evidence, candidates, raw="2026-09-02 00:00:00"):
    return CorruptionFinding(
        sheet="DE_genes", coordinate="A3", raw=raw, evidence=evidence, candidates=candidates
    )


def test_recovered_symbol_confirmed_by_hgnc_proves_corruption():
    oracle = _oracle(
        {
            "SEPT2": SymbolVerdict(
                query="SEPT2",
                status=SymbolStatus.RENAMED,
                resolved_symbol="SEPTIN2",
                hgnc_id="HGNC:7729",
            )
        }
    )

    result = confirm_finding(_finding(Evidence.DATE_CELL, ("SEPT2", "SEPTIN2")), oracle)

    assert result.confirmation is Confirmation.CONFIRMED
    assert result.recovered_symbol == "SEPT2"
    assert result.approved_symbol == "SEPTIN2"
    assert result.hgnc_id == "HGNC:7729"


def test_every_candidate_is_consulted_so_real_ambiguity_is_surfaced():
    """`1-Mar` is MARCH1 or MARC1. Both are genes. Reporting only the first hides one."""
    oracle = _oracle(
        {
            "MARCH1": SymbolVerdict("MARCH1", SymbolStatus.RENAMED, "MARCHF1", "HGNC:26077"),
            "MARCHF1": SymbolVerdict("MARCHF1", SymbolStatus.APPROVED, "MARCHF1", "HGNC:26077"),
            "MARC1": SymbolVerdict("MARC1", SymbolStatus.RENAMED, "MTARC1", "HGNC:26189"),
            "MTARC1": SymbolVerdict("MTARC1", SymbolStatus.APPROVED, "MTARC1", "HGNC:26189"),
        }
    )

    result = confirm_finding(
        _finding(Evidence.DATE_CELL, ("MARCH1", "MARCHF1", "MARC1", "MTARC1")), oracle
    )

    assert result.confirmation is Confirmation.CONFIRMED
    assert result.recovered_symbol == "MARCH1"
    assert result.alternatives == ("MARC1",)
    assert "MARC1" in result.summary


def test_a_candidate_naming_the_same_gene_is_not_reported_as_an_alternative():
    """MARCHF1 is MARCH1 renamed, not a competing reconstruction."""
    oracle = _oracle(
        {
            "MARCH1": SymbolVerdict("MARCH1", SymbolStatus.RENAMED, "MARCHF1", "HGNC:26077"),
            "MARCHF1": SymbolVerdict("MARCHF1", SymbolStatus.APPROVED, "MARCHF1", "HGNC:26077"),
        }
    )

    result = confirm_finding(_finding(Evidence.DATE_CELL, ("MARCH1", "MARCHF1")), oracle)

    assert result.alternatives == ()


def test_a_later_candidate_confirms_when_earlier_ones_are_unknown():
    """`15-Sep` reconstructs to SEP15 (SELENOF); SEPT15 is not a gene."""
    oracle = _oracle({"SEP15": SymbolVerdict("SEP15", SymbolStatus.ALIAS, "SELENOF", "HGNC:17705")})

    result = confirm_finding(_finding(Evidence.DATE_CELL, ("SEPT15", "SEPTIN15", "SEP15")), oracle)

    assert result.confirmation is Confirmation.CONFIRMED
    assert result.recovered_symbol == "SEP15"
    assert result.approved_symbol == "SELENOF"


def test_date_that_maps_to_no_real_gene_is_inconclusive_not_corruption():
    """A July 25th cell recovers to `JUL25`, which is not a gene. Do not claim corruption."""
    result = confirm_finding(_finding(Evidence.DATE_CELL, ("JUL25",)), _oracle({}))

    assert result.confirmation is Confirmation.INCONCLUSIVE
    assert result.recovered_symbol is None


def test_numeric_coercion_is_reported_as_unrecoverable_never_guessed():
    result = confirm_finding(
        _finding(Evidence.NUMERIC_COERCION, (), raw="2.310009e+19"), _oracle({})
    )

    assert result.confirmation is Confirmation.UNRECOVERABLE
    assert result.recovered_symbol is None
    assert result.approved_symbol is None


def test_ambiguous_candidate_does_not_confirm():
    oracle = _oracle(
        {"PC": SymbolVerdict(query="PC", status=SymbolStatus.AMBIGUOUS, note="PCSK1, PYCARD")}
    )

    result = confirm_finding(_finding(Evidence.DATE_CELL, ("PC",)), oracle)

    assert result.confirmation is Confirmation.INCONCLUSIVE


@pytest.mark.parametrize(
    "confirmation", [Confirmation.CONFIRMED, Confirmation.UNRECOVERABLE, Confirmation.INCONCLUSIVE]
)
def test_no_confirmation_ever_asserts_author_error(confirmation):
    assert "error" not in confirmation.value
    assert "fraud" not in confirmation.value


def test_confirmed_result_carries_review_language_not_accusation():
    oracle = _oracle(
        {
            "SEPT2": SymbolVerdict(
                query="SEPT2",
                status=SymbolStatus.RENAMED,
                resolved_symbol="SEPTIN2",
                hgnc_id="HGNC:7729",
            )
        }
    )

    result = confirm_finding(_finding(Evidence.DATE_CELL, ("SEPT2",)), oracle)

    assert "flag for human review" in result.summary.lower()
    assert "fraud" not in result.summary.lower()
