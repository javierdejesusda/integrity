"""Tests for the command line entry point.

The Stop hook tells a blocked agent to run `integrity check <tokens>`. That
command must therefore accept exactly the token shapes the hook emits: gene
symbols, Excel-corrupted date tokens, and RRIDs, mixed in one invocation.
"""

import pytest

from integrity.cli import Route, format_line, route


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
