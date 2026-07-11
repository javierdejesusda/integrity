"""Tests for the headless corpus scanner.

The division of labour is the point. Claude reads prose, which is a language
task it is good at. Claude is never asked whether an entity is real, which is a
lookup it is bad at. Registries adjudicate.

Two facts about `claude -p` are encoded here because both cost real debugging:
  * a failed invocation still reports `subtype: "success"`; only `is_error` is
    authoritative, so a naive scanner counts failures as clean papers
  * `--bare` strips the authentication settings and every call returns
    "Not logged in", so it must not appear in the command
"""

import pytest

from integrity.corpus import (
    HeadlessError,
    Paper,
    build_command,
    parse_headless,
    run_headless,
    scan_corpus,
)
from integrity.models import (
    CellLineStatus,
    CellLineVerdict,
    RegistryUnavailableError,
    RridStatus,
    RridVerdict,
)


def _ok(structured, cost=0.01):
    return {
        "subtype": "success",
        "is_error": False,
        "structured_output": structured,
        "total_cost_usd": cost,
    }


def test_build_command_pins_a_cheap_model_and_inline_schema():
    argv = build_command("find entities", schema={"type": "object"}, model="haiku")

    assert argv[0] == "claude"
    assert "-p" in argv
    assert argv[argv.index("--model") + 1] == "haiku"
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--json-schema") + 1] == '{"type": "object"}'


def test_build_command_never_uses_bare_which_breaks_authentication():
    assert "--bare" not in build_command("x", schema={}, model="haiku")


def test_parse_headless_returns_output_and_cost():
    structured, cost = parse_headless(_ok({"cell_lines": ["HeLa"], "rrids": []}, cost=0.07))

    assert structured == {"cell_lines": ["HeLa"], "rrids": []}
    assert cost == 0.07


def test_parse_headless_rejects_a_failed_call_that_still_claims_success():
    """`is_error` is authoritative. `subtype` says success even when auth failed."""
    raw = {"subtype": "success", "is_error": True, "result": "Not logged in", "total_cost_usd": 0}

    with pytest.raises(HeadlessError, match="Not logged in"):
        parse_headless(raw)


def test_parse_headless_rejects_a_missing_structured_output():
    with pytest.raises(HeadlessError):
        parse_headless({"subtype": "success", "is_error": False, "total_cost_usd": 0})


def _oracles():
    problematic = {
        "SGC-7901": CellLineVerdict("SGC-7901", CellLineStatus.PROBLEMATIC, "CVCL_0520", "HeLa"),
        "BGC-823": CellLineVerdict("BGC-823", CellLineStatus.PROBLEMATIC, "CVCL_3360", "HeLa"),
    }

    def cells(name):
        return problematic.get(name, CellLineVerdict(name, CellLineStatus.OK, "CVCL_0030"))

    def rrids(identifier):
        registered = identifier.endswith("2313772")
        return RridVerdict(
            identifier,
            RridStatus.REGISTERED if registered else RridStatus.UNREGISTERED,
            identifier,
        )

    return cells, rrids


def test_scan_corpus_measures_prevalence_and_sums_real_cost():
    papers = [
        Paper(paper_id="p1", text="We used SGC-7901 and HeLa. RRID:AB_2313772."),
        Paper(paper_id="p2", text="We used HeLa only."),
        Paper(paper_id="p3", text="We used BGC-823. RRID:AB_0000000."),
    ]
    outputs = {
        "p1": _ok({"cell_lines": ["SGC-7901", "HeLa"], "rrids": ["RRID:AB_2313772"]}, cost=0.02),
        "p2": _ok({"cell_lines": ["HeLa"], "rrids": []}, cost=0.01),
        "p3": _ok({"cell_lines": ["BGC-823"], "rrids": ["RRID:AB_0000000"]}, cost=0.03),
    }
    cells, rrids = _oracles()

    report = scan_corpus(
        papers, run=lambda paper: outputs[paper.paper_id], cells=cells, rrids=rrids
    )

    assert report.papers == 3
    assert report.papers_with_problematic_line == 2
    assert report.problematic_mentions == 2
    assert report.unregistered_rrids == 1
    assert report.total_cost_usd == pytest.approx(0.06)
    assert report.prevalence == pytest.approx(2 / 3)


def test_scan_corpus_records_a_failed_paper_without_counting_it_clean():
    papers = [Paper(paper_id="ok", text="HeLa"), Paper(paper_id="bad", text="HeLa")]

    def run(paper):
        if paper.paper_id == "bad":
            return {"subtype": "success", "is_error": True, "result": "boom"}
        return _ok({"cell_lines": ["SGC-7901"], "rrids": []})

    cells, rrids = _oracles()
    report = scan_corpus(papers, run=run, cells=cells, rrids=rrids)

    assert report.papers == 1, "a failed extraction is not a scanned paper"
    assert report.failed == ("bad",)
    assert report.prevalence == pytest.approx(1.0)


def test_prevalence_of_an_empty_corpus_is_none_not_a_misleading_zero():
    """0.0 reads as `scanned everything, found nothing`. Nothing was scanned."""
    cells, rrids = _oracles()

    report = scan_corpus([], run=lambda p: _ok({}), cells=cells, rrids=rrids)

    assert report.papers == 0
    assert report.prevalence is None


def test_parse_headless_treats_a_null_cost_as_zero():
    """`claude -p` can report `total_cost_usd: null`; float(None) once crashed the scan."""
    structured, cost = parse_headless(_ok({"cell_lines": [], "rrids": []}, cost=None))

    assert structured == {"cell_lines": [], "rrids": []}
    assert cost == 0.0


@pytest.mark.parametrize(
    "structured",
    [
        {"cell_lines": None, "rrids": []},
        {"cell_lines": ["HeLa", 5], "rrids": []},
        {"cell_lines": [], "rrids": "RRID:AB_1"},
        ["HeLa"],
    ],
)
def test_parse_headless_rejects_a_structured_output_that_violates_the_schema(structured):
    """A malformed extraction must fail one paper as HeadlessError, not raise an uncaught
    TypeError that aborts the whole corpus once the per-paper except was narrowed."""
    with pytest.raises(HeadlessError):
        parse_headless(_ok(structured))


def test_run_headless_converts_a_missing_binary_to_a_headless_error(monkeypatch):
    """A missing `claude` binary raises FileNotFoundError. Uncaught, it lost the whole run."""

    def boom(*args, **kwargs):
        raise FileNotFoundError("[Errno 2] No such file or directory: 'claude'")

    monkeypatch.setattr("integrity.corpus.subprocess.run", boom)

    with pytest.raises(HeadlessError):
        run_headless(Paper(paper_id="p1", text="text"))


def test_scan_corpus_survives_a_registry_failure_on_one_paper():
    """A registry outage on one paper once aborted the run and lost every scanned paper."""
    papers = [Paper(paper_id="ok", text="We used HeLa."), Paper(paper_id="bad", text="We used KB.")]
    outputs = {
        "ok": _ok({"cell_lines": ["HeLa"], "rrids": []}),
        "bad": _ok({"cell_lines": ["KB"], "rrids": []}),
    }

    def cells(name):
        if name == "KB":
            raise RegistryUnavailableError("the registry answered 503 after 3 attempts")
        return CellLineVerdict(name, CellLineStatus.OK, "CVCL_0030")

    def rrids(identifier):
        return RridVerdict(identifier, RridStatus.UNREGISTERED, identifier)

    report = scan_corpus(papers, run=lambda p: outputs[p.paper_id], cells=cells, rrids=rrids)

    assert report.papers == 1, "the paper we could fully adjudicate is still scanned"
    assert report.failed == ("bad",), "a registry failure loses one paper, not the corpus"
