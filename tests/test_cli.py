"""Tests for the command line entry point.

The Stop hook tells a blocked agent to run `integrity check <tokens>`. That
command must therefore accept exactly the token shapes the hook emits: gene
symbols, Excel-corrupted date tokens, and RRIDs, mixed in one invocation.

`integrity scan` reports counts by default. A real supplement flags over a
thousand cells, and a wall of a thousand lines is not a report.
"""

import datetime

import pytest
from openpyxl import Workbook

from integrity.cli import Route, format_line, main, route, summarise_scan
from integrity.confirm import Confirmation, ConfirmedFinding, InconclusiveReason
from integrity.extract.spreadsheet import CorruptionFinding, Evidence
from integrity.models import SymbolStatus, SymbolVerdict

_HGNC = {
    "TP53": SymbolVerdict("TP53", SymbolStatus.APPROVED, "TP53", "HGNC:11998"),
    "SEPT2": SymbolVerdict("SEPT2", SymbolStatus.RENAMED, "SEPTIN2", "HGNC:7729"),
    "SEPTIN2": SymbolVerdict("SEPTIN2", SymbolStatus.APPROVED, "SEPTIN2", "HGNC:7729"),
    "MARCH1": SymbolVerdict("MARCH1", SymbolStatus.RENAMED, "MARCHF1", "HGNC:26077"),
    "MARCHF1": SymbolVerdict("MARCHF1", SymbolStatus.APPROVED, "MARCHF1", "HGNC:26077"),
    "MARC1": SymbolVerdict("MARC1", SymbolStatus.RENAMED, "MTARC1", "HGNC:26189"),
    "MTARC1": SymbolVerdict("MTARC1", SymbolStatus.APPROVED, "MTARC1", "HGNC:26189"),
    "Oct-4": SymbolVerdict("Oct-4", SymbolStatus.ALIAS, "POU5F1", "HGNC:9221"),
}


class _StubOracle:
    """An HGNC stand-in backed by the verdicts recorded from the live API."""

    def resolve(self, symbol):
        return _HGNC.get(symbol, SymbolVerdict(symbol, SymbolStatus.UNKNOWN))


class _UnavailableOracle:
    """An HGNC stand-in for a registry that never answers."""

    def resolve(self, symbol):
        return SymbolVerdict(
            symbol,
            SymbolStatus.UNAVAILABLE,
            note="HGNC was unavailable: the registry answered 429 after 3 attempts",
        )


@pytest.fixture
def offline_hgnc(monkeypatch):
    """Replaces the live HGNC oracle so the CLI can be driven without a network.

    Args:
        monkeypatch: pytest monkeypatch fixture.
    """
    monkeypatch.setattr("integrity.oracles.hgnc.live_oracle", lambda *a, **k: _StubOracle())


@pytest.fixture
def unavailable_hgnc(monkeypatch):
    """Replaces the live HGNC oracle with one whose every lookup fails.

    Args:
        monkeypatch: pytest monkeypatch fixture.
    """
    monkeypatch.setattr("integrity.oracles.hgnc.live_oracle", lambda *a, **k: _UnavailableOracle())


def _result(
    confirmation,
    recovered=None,
    approved=None,
    hgnc_id=None,
    evidence=Evidence.DATE_CELL,
    reason=None,
):
    """Builds a confirmed finding for report rendering.

    Args:
        confirmation: The verdict to render.
        recovered: The reconstructed symbol, when confirmed.
        approved: That symbol's current approved name.
        hgnc_id: The gene's stable accession.
        evidence: The tier of proof the finding rests on.
        reason: Why an inconclusive finding stayed inconclusive.

    Returns:
        A `ConfirmedFinding`.
    """
    finding = CorruptionFinding(
        sheet="S", coordinate="A2", raw="x", evidence=evidence, candidates=()
    )
    return ConfirmedFinding(
        finding=finding,
        confirmation=confirmation,
        recovered_symbol=recovered,
        approved_symbol=approved,
        hgnc_id=hgnc_id,
        reason=reason,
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


def test_summarise_scan_counts_the_evidence_tiers_separately():
    """A typed date cell proves corruption. Date-shaped text merely resembles it."""
    results = [
        _result(Confirmation.CONFIRMED, "SEPT1", "SEPTIN1", "HGNC:2879"),
        _result(Confirmation.CONFIRMED, "SEPT1", "SEPTIN1", "HGNC:2879"),
        _result(Confirmation.CONFIRMED, "SEPT2", "SEPTIN2", "HGNC:7729", Evidence.DATE_TEXT),
        _result(Confirmation.UNRECOVERABLE, evidence=Evidence.NUMERIC_COERCION),
    ]

    lines = summarise_scan(results)
    text = "\n".join(lines)

    assert "typed date cell" in text
    assert "date-shaped text" in text
    assert "numeric coercion" in text
    assert any(line.strip().startswith("2") and "typed date cell" in line for line in lines)
    assert any(line.strip().startswith("1") and "date-shaped text" in line for line in lines)


def test_summarise_scan_omits_an_evidence_tier_nobody_reached():
    results = [_result(Confirmation.CONFIRMED, "SEPT1", "SEPTIN1", "HGNC:2879")]

    text = "\n".join(summarise_scan(results))

    assert "date-shaped text" not in text
    assert "numeric coercion" not in text


def test_check_asks_the_registry_before_calling_a_date_shaped_token_corrupted(offline_hgnc, capsys):
    """`Oct-4` is the HGNC alias of POU5F1. The tool must not deny the gene it names."""
    status = main(["check", "Oct-4"])

    output = capsys.readouterr().out
    assert status == 0
    assert output.startswith("PASS")
    assert "POU5F1" in output
    assert "a date, not a gene symbol" not in output


def test_check_reports_a_token_no_registry_recognises_as_corrupted(offline_hgnc, capsys):
    status = main(["check", "2-Sep"])

    output = capsys.readouterr().out
    assert status == 1
    assert output.startswith("REVIEW")
    assert "a date, not a gene symbol" in output
    assert "SEPT2" in output


@pytest.mark.parametrize("symbol", ["SEPT2", "MARCH1", "MARC1"])
def test_check_never_flags_a_renamed_family_symbol(offline_hgnc, capsys, symbol):
    status = main(["check", symbol])

    assert status == 0
    assert capsys.readouterr().out.startswith("PASS")


def _workbook(tmp_path, name, rows, title="Sheet1"):
    """Saves a one-sheet workbook from a list of rows.

    Args:
        tmp_path: pytest temporary directory.
        name: File name to save under.
        rows: Rows to append in order.
        title: Worksheet title.

    Returns:
        Path to the saved workbook.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    for row in rows:
        sheet.append(row)
    path = tmp_path / name
    workbook.save(path)
    return path


def test_scan_reports_a_corrupted_workbook_and_exits_nonzero(offline_hgnc, capsys, tmp_path):
    path = _workbook(
        tmp_path,
        "corrupted.xlsx",
        [
            ["Gene symbol", "logFC"],
            ["TP53", 1.2],
            [datetime.datetime(2026, 9, 2), -0.4],
        ],
    )

    status = main(["scan", str(path)])

    output = capsys.readouterr().out
    assert status == 1
    assert "1 cells cannot hold a gene symbol" in output
    assert "SEPT2" in output and "SEPTIN2" in output


def test_scan_reports_a_clean_workbook_as_clean(offline_hgnc, capsys, tmp_path):
    path = _workbook(
        tmp_path, "clean.xlsx", [["Gene symbol", "logFC"], ["TP53", 1.2], ["SEPTIN2", 0.3]]
    )

    status = main(["scan", str(path)])

    output = capsys.readouterr().out
    assert status == 0
    assert "No gene-symbol cell in this workbook failed a registry check." in output


def test_scan_separates_nothing_checked_from_nothing_wrong(offline_hgnc, capsys, tmp_path):
    """A workbook with no gene column is unscanned. Exit 0 would call it clean."""
    path = _workbook(
        tmp_path,
        "samples.xlsx",
        [["sample_id", "collection_date"], ["S1", datetime.datetime(2026, 9, 2)]],
    )

    status = main(["scan", str(path)])

    output = capsys.readouterr().out
    assert status == 2
    assert "Nothing was checked." in output


def test_scan_does_not_call_a_titled_workbook_clean(offline_hgnc, capsys, tmp_path):
    """Regression: a prose title in A1 once became the header, hiding the real column."""
    path = _workbook(
        tmp_path,
        "titled.xlsx",
        [
            ["Table S3. Differentially expressed gene names"],
            [],
            ["probe_id", "logFC", "Gene symbol"],
            ["1007_s_at", 1.4, datetime.datetime(2026, 9, 2)],
            ["1053_at", -0.8, datetime.datetime(2026, 3, 1)],
        ],
        title="TableS3",
    )

    status = main(["scan", str(path)])

    output = capsys.readouterr().out
    assert status == 1, "the workbook holds two corrupted cells and must not exit clean"
    assert "No gene-symbol cell" not in output
    assert "2 cells cannot hold a gene symbol" in output


def _unverified(count):
    """Builds `count` findings left unchecked by a registry failure."""
    return [
        _result(Confirmation.INCONCLUSIVE, reason=InconclusiveReason.REGISTRY_UNAVAILABLE)
        for _ in range(count)
    ]


def test_summarise_scan_gives_registry_failures_their_own_line():
    results = [_result(Confirmation.CONFIRMED, "SEPT1", "SEPTIN1", "HGNC:2879")] + _unverified(40)

    text = "\n".join(summarise_scan(results))

    assert "40" in text
    assert "unverified" in text
    assert "registry" in text


def test_summarise_scan_never_prints_a_percentage_it_cannot_stand_behind():
    """40 failed lookups do not make a quietly lower confirmed count. They make it incomplete."""
    results = [_result(Confirmation.CONFIRMED, "SEPT1", "SEPTIN1", "HGNC:2879")] + _unverified(40)

    text = "\n".join(summarise_scan(results))

    assert "%" not in text
    assert "INCOMPLETE" in text


def test_summarise_scan_keeps_percentages_when_every_lookup_succeeded():
    results = [
        _result(Confirmation.CONFIRMED, "SEPT1", "SEPTIN1", "HGNC:2879"),
        _result(Confirmation.INCONCLUSIVE, reason=InconclusiveReason.NO_REGISTRY_MATCH),
    ]

    text = "\n".join(summarise_scan(results))

    assert "%" in text
    assert "INCOMPLETE" not in text


def test_summarise_scan_does_not_count_an_unverified_cell_as_inconclusive():
    """Inconclusive means HGNC answered and matched nothing. These cells were never asked."""
    results = _unverified(3)

    lines = summarise_scan(results)

    assert not any(line.strip().startswith("3") and "inconclusive" in line for line in lines)
    assert any("unverified" in line for line in lines)


def test_scan_exits_three_when_a_registry_lookup_fails(unavailable_hgnc, capsys, tmp_path):
    """A crash once exited 1, which reads as `cells were flagged`. It must not."""
    path = _workbook(
        tmp_path,
        "corrupted.xlsx",
        [["Gene symbol", "logFC"], [datetime.datetime(2026, 9, 2), -0.4]],
    )

    status = main(["scan", str(path)])

    output = capsys.readouterr().out
    assert status == 3
    assert "INCOMPLETE" in output
    assert "1 cells cannot hold a gene symbol" in output, "a flagged cell is never dropped"


def test_scan_never_exits_one_when_a_lookup_failed(unavailable_hgnc, capsys, tmp_path):
    path = _workbook(
        tmp_path,
        "corrupted.xlsx",
        [["Gene symbol", "logFC"], [datetime.datetime(2026, 9, 2), -0.4]],
    )

    assert main(["scan", str(path)]) != 1


def test_scan_never_exits_three_when_every_lookup_succeeded(offline_hgnc, capsys, tmp_path):
    path = _workbook(
        tmp_path,
        "corrupted.xlsx",
        [["Gene symbol", "logFC"], [datetime.datetime(2026, 9, 2), -0.4]],
    )

    status = main(["scan", str(path)])

    assert status == 1
    assert "INCOMPLETE" not in capsys.readouterr().out


def test_scan_of_an_unreadable_workbook_reports_nothing_was_checked(offline_hgnc, capsys, tmp_path):
    """An unreadable workbook once raised, and Python exited 1: `cells were flagged`."""
    path = tmp_path / "truncated.xlsx"
    path.write_bytes(b"PK\x03\x04 not really a workbook")

    status = main(["scan", str(path)])

    output = capsys.readouterr().out
    assert status == 2
    assert "Nothing was checked." in output


def test_scan_of_a_missing_workbook_reports_nothing_was_checked(offline_hgnc, capsys, tmp_path):
    """A path that does not exist must fail safe as nothing-was-checked, never as a finding."""
    status = main(["scan", str(tmp_path / "does_not_exist.xlsx")])

    output = capsys.readouterr().out
    assert status == 2
    assert "Nothing was checked." in output


def test_check_exits_three_when_the_gene_registry_is_unreachable(unavailable_hgnc, capsys):
    status = main(["check", "2-Sep"])

    output = capsys.readouterr().out
    assert status == 3
    assert "INCOMPLETE" in output
    assert "a date, not a gene symbol" not in output, "an unasked registry disowns nothing"


def test_check_exits_three_when_the_rrid_resolver_is_unreachable(offline_hgnc, capsys, monkeypatch):
    """A real SciCrunch outage raises httpx; unwrapped it crashed to exit 1 (cells flagged).
    Through the retry wiring it degrades to a typed error and must reach the contractual exit 3."""
    import httpx

    from integrity.oracles.scicrunch import (
        SCICRUNCH_RESOLVER_URL,
        ScicrunchOracle,
        _resolver_getter,
    )

    client = httpx.Client(
        base_url=SCICRUNCH_RESOLVER_URL,
        transport=httpx.MockTransport(lambda request: httpx.Response(503)),
    )
    oracle = ScicrunchOracle(get=_resolver_getter(client, sleep=lambda _: None))
    monkeypatch.setattr("integrity.oracles.scicrunch.live_scicrunch", lambda *a, **k: oracle)

    status = main(["check", "RRID:AB_2313772"])

    output = capsys.readouterr().out
    assert status == 3
    assert "REVIEW" in output
    assert "INCOMPLETE" in output


def test_cell_line_exits_three_when_cellosaurus_is_unreachable(capsys, monkeypatch):
    """A real Cellosaurus outage raises httpx; through the retry wiring it must reach exit 3."""
    import httpx

    from integrity.oracles.cellosaurus import (
        CELLOSAURUS_BASE_URL,
        CellosaurusOracle,
        _json_getter,
    )

    client = httpx.Client(
        base_url=CELLOSAURUS_BASE_URL,
        transport=httpx.MockTransport(lambda request: httpx.Response(503)),
    )
    oracle = CellosaurusOracle(get=_json_getter(client, sleep=lambda _: None))
    monkeypatch.setattr("integrity.oracles.cellosaurus.live_cellosaurus", lambda *a, **k: oracle)

    status = main(["cell-line", "HeLa"])

    output = capsys.readouterr().out
    assert status == 3
    assert "INCOMPLETE" in output


def test_scan_all_prints_every_unverified_cell_as_unverified(unavailable_hgnc, capsys, tmp_path):
    path = _workbook(
        tmp_path,
        "corrupted.xlsx",
        [["Gene symbol", "logFC"], [datetime.datetime(2026, 9, 2), -0.4]],
    )

    status = main(["scan", str(path), "--all"])

    output = capsys.readouterr().out
    assert status == 3
    assert "not verified" in output.lower()


def test_scan_all_prints_every_flagged_cell(offline_hgnc, capsys, tmp_path):
    path = _workbook(
        tmp_path,
        "corrupted.xlsx",
        [
            ["Gene symbol", "logFC"],
            [datetime.datetime(2026, 9, 2), -0.4],
            [datetime.datetime(2026, 3, 1), 0.7],
        ],
    )

    status = main(["scan", str(path), "--all"])

    lines = capsys.readouterr().out.strip().splitlines()
    assert status == 1
    assert len(lines) == 2
    assert "Sheet1!A2" in lines[0] and "Sheet1!A3" in lines[1]
