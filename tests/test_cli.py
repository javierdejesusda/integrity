"""Tests for the command line entry point.

The Stop hook tells a blocked agent to run `integrity check <tokens>`. That
command must therefore accept exactly the token shapes the hook emits: gene
symbols, Excel-corrupted date tokens, and RRIDs, mixed in one invocation.

`integrity scan` reports counts by default. A real supplement flags over a
thousand cells, and a wall of a thousand lines is not a report.
"""

import pytest

from integrity.cli import Route, format_line, route, summarise_scan
from integrity.confirm import Confirmation, ConfirmedFinding
from integrity.extract.spreadsheet import CorruptionFinding, Evidence


def _result(confirmation, recovered=None, approved=None, hgnc_id=None):
    """Builds a confirmed finding for report rendering.

    Args:
        confirmation: The verdict to render.
        recovered: The reconstructed symbol, when confirmed.
        approved: That symbol's current approved name.
        hgnc_id: The gene's stable accession.

    Returns:
        A `ConfirmedFinding`.
    """
    finding = CorruptionFinding(
        sheet="S", coordinate="A2", raw="x", evidence=Evidence.DATE_CELL, candidates=()
    )
    return ConfirmedFinding(
        finding=finding,
        confirmation=confirmation,
        recovered_symbol=recovered,
        approved_symbol=approved,
        hgnc_id=hgnc_id,
    )


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("RRID:AB_2313772", Route.RRID),
        ("rrid:ab_2313772", Route.RRID),
        ("TP53", Route.GENE),
        ("2-Sep", Route.GENE),
        ("MARCH1", Route.GENE),
    ],
)
def test_route_sends_each_token_to_its_authority(token, expected):
    assert route(token) is expected


def test_format_line_marks_a_recognised_gene_as_passing():
    line = format_line("TP53", ok=True, detail="approved (HGNC:11998)")

    assert line.startswith("PASS")
    assert "TP53" in line and "HGNC:11998" in line


def test_format_line_marks_an_unrecognised_token_for_review():
    line = format_line("2-Sep", ok=False, detail="not a gene symbol")

    assert line.startswith("REVIEW")
    assert "2-Sep" in line


def test_format_line_never_calls_a_finding_an_error():
    line = format_line("2-Sep", ok=False, detail="not a gene symbol")

    assert "ERROR" not in line.upper()
    assert "FRAUD" not in line.upper()


def test_summarise_scan_counts_each_verdict_and_ranks_recovered_symbols():
    results = [
        _result(Confirmation.CONFIRMED, "SEPT1", "SEPTIN1", "HGNC:2879"),
        _result(Confirmation.CONFIRMED, "SEPT1", "SEPTIN1", "HGNC:2879"),
        _result(Confirmation.CONFIRMED, "MARCH1", "MARCHF1", "HGNC:26077"),
        _result(Confirmation.INCONCLUSIVE),
        _result(Confirmation.UNRECOVERABLE),
    ]

    text = "\n".join(summarise_scan(results))

    assert "5 cells cannot hold a gene symbol" in text
    assert "confirmed" in text and "inconclusive" in text and "unrecoverable" in text
    assert "SEPT1" in text and "SEPTIN1" in text and "x2" in text
    assert text.index("SEPT1") < text.index("MARCH1"), "most frequent symbol first"


def test_summarise_scan_omits_a_verdict_nobody_reached():
    results = [_result(Confirmation.CONFIRMED, "SEPT1", "SEPTIN1", "HGNC:2879")]

    text = "\n".join(summarise_scan(results))

    assert "inconclusive" not in text


def test_summarise_scan_reports_a_clean_workbook_plainly():
    text = "\n".join(summarise_scan([]))

    assert "No gene-symbol cell" in text


def test_summarise_scan_never_uses_accusatory_language():
    results = [_result(Confirmation.CONFIRMED, "SEPT1", "SEPTIN1", "HGNC:2879")]

    text = "\n".join(summarise_scan(results)).upper()

    assert "ERROR" not in text and "FRAUD" not in text
