"""Contract tests for the cell-line and RRID oracles.

Both contracts were verified against the live APIs on 2026-07-10.

Cellosaurus exposes no top-level `problematic` boolean. The misidentification
signal lives in `comment-list` under the category `Problematic cell line`, so a
tool that reads a `problematic` field silently passes every contaminated line.
"""

import pytest

from integrity.models import CellLineStatus, RridStatus
from integrity.oracles.cellosaurus import CellosaurusOracle
from integrity.oracles.scicrunch import ScicrunchOracle


def _cell_line(accession, name, comments=()):
    return {
        "accession-list": [{"type": "primary", "value": accession}],
        "name-list": [{"type": "identifier", "value": name}],
        "comment-list": list(comments),
    }


def _body(*lines):
    return {"Cellosaurus": {"cell-line-list": list(lines)}}


def _cellosaurus(routes):
    seen = []

    def get(path, params):
        seen.append((path, params))
        return routes.get(path, _body())

    return CellosaurusOracle(get=get), seen


PROBLEMATIC_KB = _cell_line(
    "CVCL_0372",
    "KB",
    [
        {"category": "Population", "value": "African American"},
        {
            "category": "Problematic cell line",
            "value": "Contaminated. Shown to be a HeLa derivative (PubMed=4864103).",
        },
    ],
)


def test_contaminated_line_is_flagged_with_the_registry_explanation():
    oracle, _ = _cellosaurus(
        {
            "/search/cell-line": _body(_cell_line("CVCL_0372", "KB")),
            "/cell-line/CVCL_0372": _body(PROBLEMATIC_KB),
        }
    )

    verdict = oracle.resolve("KB")

    assert verdict.status is CellLineStatus.PROBLEMATIC
    assert verdict.accession == "CVCL_0372"
    assert "HeLa derivative" in verdict.note


def test_legitimate_line_is_not_flagged():
    oracle, _ = _cellosaurus(
        {
            "/search/cell-line": _body(_cell_line("CVCL_0030", "HeLa")),
            "/cell-line/CVCL_0030": _body(
                _cell_line("CVCL_0030", "HeLa", [{"category": "Population", "value": "Black"}])
            ),
        }
    )

    verdict = oracle.resolve("HeLa")

    assert verdict.status is CellLineStatus.OK
    assert verdict.accession == "CVCL_0030"


def test_a_problematic_field_is_never_consulted():
    """Cellosaurus returns no such field. Trusting it would pass every bad line."""
    oracle, _ = _cellosaurus(
        {
            "/search/cell-line": _body(_cell_line("CVCL_0372", "KB")),
            "/cell-line/CVCL_0372": _body({**PROBLEMATIC_KB, "problematic": False}),
        }
    )

    assert oracle.resolve("KB").status is CellLineStatus.PROBLEMATIC


def test_unknown_line_reports_unknown_and_does_not_fetch():
    oracle, seen = _cellosaurus({"/search/cell-line": _body()})

    verdict = oracle.resolve("NOT-A-CELL-LINE")

    assert verdict.status is CellLineStatus.UNKNOWN
    assert verdict.accession is None
    assert [path for path, _ in seen] == ["/search/cell-line"]


def test_search_queries_the_identifier_field_exactly():
    oracle, seen = _cellosaurus({"/search/cell-line": _body()})

    oracle.resolve("HEp-2")

    _, params = seen[0]
    assert params["q"] == "id:HEp-2"


def test_blank_cell_line_name_short_circuits():
    oracle, seen = _cellosaurus({})

    assert oracle.resolve("  ").status is CellLineStatus.UNKNOWN
    assert seen == []


def _scicrunch(totals):
    seen = []

    def get(rrid):
        seen.append(rrid)
        return {"hits": {"total": totals.get(rrid, 0)}}

    return ScicrunchOracle(get=get), seen


def test_registered_rrid_resolves():
    oracle, seen = _scicrunch({"AB_2313772": 1})

    verdict = oracle.resolve("RRID:AB_2313772")

    assert verdict.status is RridStatus.REGISTERED
    assert verdict.rrid == "AB_2313772"
    assert seen == ["AB_2313772"], "the RRID: prefix must be stripped before resolving"


def test_unregistered_rrid_is_flagged():
    oracle, _ = _scicrunch({})

    verdict = oracle.resolve("AB_9999999999")

    assert verdict.status is RridStatus.UNREGISTERED


@pytest.mark.parametrize("malformed", ["AB2313772", "RRID:", "", "  ", "not an rrid"])
def test_malformed_rrid_is_rejected_before_the_network(malformed):
    oracle, seen = _scicrunch({})

    assert oracle.resolve(malformed).status is RridStatus.MALFORMED
    assert seen == []


@pytest.mark.network
def test_live_registries_match_the_recorded_contract():
    from integrity.oracles.cellosaurus import live_cellosaurus
    from integrity.oracles.scicrunch import live_scicrunch

    cells = live_cellosaurus()
    assert cells.resolve("HeLa").status is CellLineStatus.OK
    kb = cells.resolve("KB")
    assert kb.status is CellLineStatus.PROBLEMATIC
    assert kb.accession == "CVCL_0372"

    rrids = live_scicrunch()
    assert rrids.resolve("RRID:AB_2313772").status is RridStatus.REGISTERED
    assert rrids.resolve("RRID:AB_9999999999").status is RridStatus.UNREGISTERED
