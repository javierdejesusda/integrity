"""Tests for Excel gene-symbol corruption detection.

The corruption these tests describe cannot be observed in a PDF or a CSV. When
Excel silently reinterprets `SEPT2`, it does not store the string `2-Sep`, it
stores a typed date cell. That type is the forensic evidence, and exporting to
any flat format destroys it.
"""

import datetime

import pytest
from openpyxl import Workbook

from integrity.extract.spreadsheet import (
    HEADER_SEARCH_ROWS,
    Evidence,
    is_gene_header,
    parse_date_text,
    recover_symbols,
    scan_workbook,
    sheets_with_gene_columns,
)


@pytest.fixture
def corrupted_workbook(tmp_path):
    """Writes a workbook mixing corrupted gene cells with legitimate data.

    Args:
        tmp_path: pytest temporary directory.

    Returns:
        Path to the saved workbook.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "DE_genes"
    sheet.append(["Gene symbol", "logFC", "collection_date"])
    sheet.append(["TP53", 1.2, datetime.datetime(2019, 3, 1)])
    sheet.append([datetime.datetime(2026, 9, 2), -0.4, datetime.datetime(2019, 3, 2)])
    sheet.append(["2-Sep", 0.1, datetime.datetime(2019, 3, 3)])
    sheet.append([datetime.datetime(2026, 3, 1), 0.7, datetime.datetime(2019, 3, 4)])
    sheet.append(["SEPTIN2", 0.3, datetime.datetime(2019, 3, 5)])
    sheet.append([2310009e13, 0.9, datetime.datetime(2019, 3, 6)])

    path = tmp_path / "supplementary.xlsx"
    workbook.save(path)
    return path


@pytest.mark.parametrize(
    ("month", "day", "expected"),
    [
        (9, 2, ("SEPT2", "SEPTIN2", "SEP2")),
        (3, 1, ("MARCH1", "MARCHF1", "MARC1", "MTARC1")),
        (9, 15, ("SEPT15", "SEPTIN15", "SEP15")),
        (10, 4, ("OCT4",)),
        (12, 1, ("DEC1",)),
    ],
)
def test_recover_symbols_offers_every_family_a_month_can_stand_for(month, day, expected):
    """`15-Sep` is SEP15 (SELENOF), not SEPT15. `1-Mar` may be MARCH1 or MARC1."""
    assert recover_symbols(month, day) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2-Sep", (9, 2)),
        ("1-Mar", (3, 1)),
        ("Sep-2", (9, 2)),
        ("04-Oct", (10, 4)),
        ("2 Sep", (9, 2)),
    ],
)
def test_parse_date_text_reads_both_orderings(text, expected):
    assert parse_date_text(text) == expected


@pytest.mark.parametrize("text", ["TP53", "SEPTIN2", "MARCH", "Sept", "2-Sepx", "13-Sep-2019", ""])
def test_parse_date_text_rejects_non_dates(text):
    assert parse_date_text(text) is None


@pytest.mark.parametrize("header", ["Gene", "gene symbol", "GENE_SYMBOL", " symbol ", "Gene name"])
def test_is_gene_header_accepts_common_spellings(header):
    assert is_gene_header(header)


@pytest.mark.parametrize(
    "header",
    ["Example Gene Name Conversion", "Gene Symbol (HGNC)", "converted gene name"],
)
def test_is_gene_header_accepts_a_qualified_gene_column(header):
    """Real supplements rarely name the column exactly `Gene`."""
    assert is_gene_header(header)


@pytest.mark.parametrize(
    "header",
    ["logFC", "collection_date", "p_value", "", None, "gene_id", "Entrez Gene ID", "NCBI GeneID"],
)
def test_is_gene_header_rejects_other_columns(header):
    """An identifier column holds integers by design, so it must never be scanned."""
    assert not is_gene_header(header)


def test_scan_finds_typed_date_cells_and_recovers_the_symbol(corrupted_workbook):
    findings = scan_workbook(corrupted_workbook)
    by_coord = {f.coordinate: f for f in findings}

    typed = by_coord["A3"]
    assert typed.evidence is Evidence.DATE_CELL
    assert typed.candidates == ("SEPT2", "SEPTIN2", "SEP2")
    assert typed.sheet == "DE_genes"

    march = by_coord["A5"]
    assert march.evidence is Evidence.DATE_CELL
    assert march.candidates == ("MARCH1", "MARCHF1", "MARC1", "MTARC1")


def test_scan_finds_date_shaped_text(corrupted_workbook):
    finding = {f.coordinate: f for f in scan_workbook(corrupted_workbook)}["A4"]

    assert finding.evidence is Evidence.DATE_TEXT
    assert finding.candidates == ("SEPT2", "SEPTIN2", "SEP2")


def test_scan_flags_numeric_coercion_without_inventing_a_symbol(corrupted_workbook):
    finding = {f.coordinate: f for f in scan_workbook(corrupted_workbook)}["A7"]

    assert finding.evidence is Evidence.NUMERIC_COERCION
    assert finding.candidates == (), "a coerced number destroys the symbol; never guess it"


def test_scan_never_flags_a_legitimate_date_column(corrupted_workbook):
    findings = scan_workbook(corrupted_workbook)

    assert all(not f.coordinate.startswith("C") for f in findings), (
        "collection_date holds real dates and must not be reported"
    )


def test_scan_never_flags_valid_symbols(corrupted_workbook):
    flagged = {f.coordinate for f in scan_workbook(corrupted_workbook)}

    assert "A2" not in flagged, "TP53 is a real symbol"
    assert "A6" not in flagged, "SEPTIN2 is a real symbol"


def test_scan_returns_nothing_for_a_clean_sheet(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Gene", "logFC"])
    sheet.append(["TP53", 1.0])
    sheet.append(["SEPTIN2", 2.0])
    path = tmp_path / "clean.xlsx"
    workbook.save(path)

    assert scan_workbook(path) == []


def test_scan_ignores_sheets_without_a_gene_column(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["sample_id", "collection_date"])
    sheet.append(["S1", datetime.datetime(2026, 9, 2)])
    path = tmp_path / "samples.xlsx"
    workbook.save(path)

    assert scan_workbook(path) == []
    assert sheets_with_gene_columns(path) == []


def _with_preamble(tmp_path, preamble_rows, name="preamble.xlsx"):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TableS2"
    for _ in range(preamble_rows):
        sheet.append(["Supplementary Table S2. Differential expression"])
    sheet.append(["Gene symbol", "logFC"])
    sheet.append([datetime.datetime(2026, 9, 2), -0.4])
    sheet.append(["TP53", 1.1])
    path = tmp_path / name
    workbook.save(path)
    return path


def test_scan_finds_a_header_below_preamble_rows(tmp_path):
    """A supplement titled in row 1 must not scan as clean. That is a silent miss."""
    findings = scan_workbook(_with_preamble(tmp_path, preamble_rows=2))

    assert [f.coordinate for f in findings] == ["A4"]
    assert findings[0].candidates[0] == "SEPT2"


def test_scan_finds_a_header_at_the_edge_of_the_search_window(tmp_path):
    findings = scan_workbook(_with_preamble(tmp_path, preamble_rows=HEADER_SEARCH_ROWS - 1))

    assert len(findings) == 1


def test_scan_gives_up_beyond_the_search_window(tmp_path):
    """Bounded search. A header buried past the window is reported as no gene column."""
    path = _with_preamble(tmp_path, preamble_rows=HEADER_SEARCH_ROWS + 1)

    assert scan_workbook(path) == []
    assert sheets_with_gene_columns(path) == []


def test_sheets_with_gene_columns_distinguishes_clean_from_unscanned(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Genes"
    sheet.append(["Gene", "logFC"])
    sheet.append(["TP53", 1.0])
    path = tmp_path / "clean.xlsx"
    workbook.save(path)

    assert scan_workbook(path) == []
    assert sheets_with_gene_columns(path) == ["Genes"], "clean is not the same as unscanned"
