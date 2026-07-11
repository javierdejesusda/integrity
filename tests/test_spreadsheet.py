"""Tests for Excel gene-symbol corruption detection.

The corruption these tests describe cannot be observed in a PDF or a CSV. When
Excel silently reinterprets `SEPT2`, it does not store the string `2-Sep`, it
stores a typed date cell. That type is the forensic evidence, and exporting to
any flat format destroys it.
"""

import datetime

import pytest
from openpyxl import Workbook, load_workbook

from integrity.extract import spreadsheet
from integrity.extract.spreadsheet import (
    HEADER_SEARCH_ROWS,
    Evidence,
    _classify,
    is_gene_header,
    parse_date_text,
    recover_symbols,
    scan_and_locate,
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
    [
        "Example Gene Name Conversion",
        "Approved gene symbol (HGNC)",
        "Gene Symbol (HGNC)",
        "converted gene name",
        "gene_symbol",
        "Approved gene symbol",
    ],
)
def test_is_gene_header_accepts_a_qualified_gene_column(header):
    """Real supplements rarely name the column exactly `Gene`.

    `Example Gene Name Conversion` is the verbatim header of the gene column in
    Ziemann 2016 Additional File 1, the workbook this tool was built to scan. A
    header is never rejected for being long or multi-word.
    """
    assert is_gene_header(header)


@pytest.mark.parametrize(
    "header",
    ["logFC", "collection_date", "p_value", "", None, "gene_id", "Entrez Gene ID", "NCBI GeneID"],
)
def test_is_gene_header_rejects_other_columns(header):
    """An identifier column holds integers by design, so it must never be scanned."""
    assert not is_gene_header(header)


@pytest.mark.parametrize(
    "header",
    [
        "Table S3. Differentially expressed gene names",
        "Supplementary Table S1: gene names and fold changes",
        "Additional file 2: gene symbols per contrast",
        "Figure 1. Gene names affected by autocorrect",
        "This sheet lists the gene symbols measured on each array in this study",
    ],
)
def test_is_gene_header_rejects_a_caption(header):
    """A caption mentioning genes is not a column of them. Matching it hides the real column.

    A caption announces itself: it opens with `Table`, `Figure` or `Additional
    file`, or it runs on into a sentence. Length alone is not the signal, since
    real headers are routinely four words long.
    """
    assert not is_gene_header(header)


def test_a_date_value_alone_is_not_typed_date_evidence():
    """DATE_CELL rests on the stored type. Without it there is a value, not a proof."""
    assert _classify(datetime.datetime(2026, 9, 2), is_date=False) is None


def test_a_date_formatted_number_is_never_read_as_a_typed_date_cell():
    """`is_date` is true for a numeric cell carrying a date number format.

    Dropping the `isinstance` half of the guard would report a legitimately
    date-formatted numeric column as gene corruption.
    """
    assert _classify(2310009e13, is_date=True) == (Evidence.NUMERIC_COERCION, ())


def test_the_corrupted_cell_is_stored_as_a_typed_date_cell(corrupted_workbook):
    """The forensic claim, pinned against openpyxl: the type is what survives, and only in xlsx."""
    sheet = load_workbook(corrupted_workbook)["DE_genes"]

    assert sheet["A3"].data_type == "d", "the corrupted symbol is a typed date cell"
    assert sheet["A4"].data_type == "s", "the same corruption exported to text is only a string"
    assert sheet["A2"].data_type == "s", "an intact symbol stays a string"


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


@pytest.fixture
def reference_shaped_workbook(tmp_path):
    """Writes a sheet shaped like the workbook this tool was built to scan.

    Ziemann 2016 Additional File 1 heads its gene column `Example Gene Name
    Conversion`, on a row of six further labels, and stores the corrupted
    symbols beneath it as typed date cells.

    Args:
        tmp_path: pytest temporary directory.

    Returns:
        Path to the saved workbook.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "JournalArticles"
    sheet.append(
        [
            "Supplementary file URL",
            "Example Gene Name Conversion",
            "Journal",
            "Year Published",
            "Confirmed",
            "PubmedID",
        ]
    )
    sheet.append(
        ["http://example.org/a.xls", datetime.datetime(2004, 10, 1), "GenesDev", 2005, "Yes", 1]
    )
    sheet.append(
        ["http://example.org/b.xls", datetime.datetime(2005, 9, 1), "GenesDev", 2006, "Yes", 2]
    )

    path = tmp_path / "reference.xlsx"
    workbook.save(path)
    return path


def test_scan_reads_the_header_of_the_reference_workbook(reference_shaped_workbook):
    """The gene column of Ziemann 2016 Additional File 1 must be scanned, not skipped."""
    findings = scan_workbook(reference_shaped_workbook)

    assert [f.coordinate for f in findings] == ["B2", "B3"]
    assert findings[0].candidates[0] == "OCT1"
    assert findings[1].candidates[0] == "SEPT1"


def test_the_reference_workbook_is_reported_as_scanned(reference_shaped_workbook):
    assert sheets_with_gene_columns(reference_shaped_workbook) == ["JournalArticles"]


@pytest.fixture
def titled_workbook(tmp_path):
    """Writes a supplement whose row 1 is a prose title naming gene names.

    The title is the shape that made the scanner adopt column A as the gene
    column and never look at the real one in column C.

    Args:
        tmp_path: pytest temporary directory.

    Returns:
        Path to the saved workbook.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TableS3"
    sheet.append(["Table S3. Differentially expressed gene names"])
    sheet.append([])
    sheet.append(["probe_id", "logFC", "Gene symbol"])
    sheet.append(["1007_s_at", 1.4, datetime.datetime(2026, 9, 2)])
    sheet.append(["1053_at", -0.8, datetime.datetime(2026, 3, 1)])

    path = tmp_path / "titled.xlsx"
    workbook.save(path)
    return path


def test_scan_looks_past_a_prose_title_to_the_real_gene_column(titled_workbook):
    """A title in A1 must not be adopted as the header. That reports corruption as clean."""
    findings = scan_workbook(titled_workbook)

    assert [f.coordinate for f in findings] == ["C4", "C5"]
    assert findings[0].candidates[0] == "SEPT2"
    assert findings[1].candidates[0] == "MARCH1"


def test_a_titled_workbook_is_reported_as_scanned(titled_workbook):
    assert sheets_with_gene_columns(titled_workbook) == ["TableS3"]


def test_a_single_cell_row_is_not_a_header_of_a_multi_column_sheet(tmp_path):
    """A header row labels the columns it sits above, so a lone label is a caption."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Gene symbol"])
    sheet.append(["probe_id", "logFC"])
    sheet.append(["1007_s_at", 1.2])
    path = tmp_path / "stray_label.xlsx"
    workbook.save(path)

    assert sheets_with_gene_columns(path) == []


def test_a_single_column_sheet_scans_its_only_column(tmp_path):
    """A one-column gene list has one column to label, so its header holds one cell.

    Demanding two labels reports a real, corrupted gene list as never checked.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Genes"
    sheet.append(["Gene symbol"])
    sheet.append([datetime.datetime(2026, 9, 2)])
    path = tmp_path / "one_column.xlsx"
    workbook.save(path)

    assert sheets_with_gene_columns(path) == ["Genes"]
    assert [f.coordinate for f in scan_workbook(path)] == ["A2"]


def test_a_caption_the_patterns_miss_still_leaves_the_sheet_scannable(tmp_path):
    """A caption is not header-shaped, so it cannot make the real header ambiguous.

    Weighing every cell of the window, header-shaped or not, let one caption that
    slipped through as a gene label downgrade a scannable sheet to unchecked.
    """
    caption = "Differentially expressed gene names, S3"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TableS3"
    sheet.append([caption])
    sheet.append([])
    sheet.append(["probe_id", "logFC", "Gene symbol"])
    sheet.append(["1007_s_at", 1.4, datetime.datetime(2026, 9, 2)])
    path = tmp_path / "stray_caption.xlsx"
    workbook.save(path)

    assert is_gene_header(caption), "the caption escapes the caption patterns"
    assert sheets_with_gene_columns(path) == ["TableS3"]
    assert [f.coordinate for f in scan_workbook(path)] == ["C4"]


def test_a_gene_header_outside_the_located_row_leaves_the_sheet_unscanned(tmp_path):
    """Two candidate header rows means the located one may be wrong. Never claim clean."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Gene", "note"])
    sheet.append([])
    sheet.append(["probe_id", "Gene symbol"])
    sheet.append(["1007_s_at", datetime.datetime(2026, 9, 2)])
    path = tmp_path / "ambiguous.xlsx"
    workbook.save(path)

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


def test_scan_and_locate_matches_the_separate_queries(corrupted_workbook):
    """The combined call must return exactly what the two single-purpose calls do."""
    sheets, findings = scan_and_locate(corrupted_workbook)

    assert sheets == sheets_with_gene_columns(corrupted_workbook)
    assert [f.coordinate for f in findings] == [
        f.coordinate for f in scan_workbook(corrupted_workbook)
    ]


def test_scan_and_locate_reads_the_workbook_once(corrupted_workbook, monkeypatch):
    """`_scan` opened the file twice: once to locate the columns, once to scan them."""
    real = spreadsheet.load_workbook
    calls = {"count": 0}

    def counting(*args, **kwargs):
        calls["count"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(spreadsheet, "load_workbook", counting)

    spreadsheet.scan_and_locate(corrupted_workbook)

    assert calls["count"] == 1, "the workbook is opened once, not once per query"


def test_scan_workbook_does_not_scan_an_unlocatable_sheet(tmp_path):
    """`sheets_with_gene_columns` calls this sheet unscannable, so scanning it anyway and
    flagging its mis-located column both fabricates a finding and misses the real column."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Gene", "note"])
    sheet.append([])
    sheet.append(["probe_id", "Gene symbol"])
    sheet.append([2310009013, datetime.datetime(2026, 9, 2)])
    path = tmp_path / "ambiguous.xlsx"
    workbook.save(path)

    assert sheets_with_gene_columns(path) == []
    assert scan_workbook(path) == [], "scan must not emit findings from a sheet it cannot locate"


def test_scan_and_locate_does_not_leak_an_unlocatable_sheets_findings(tmp_path):
    """A clean locatable sheet plus an ambiguous one once flipped a clean workbook to flagged."""
    workbook = Workbook()
    good = workbook.active
    good.title = "Good"
    good.append(["Gene symbol", "logFC"])
    good.append(["TP53", 1.0])
    ambiguous = workbook.create_sheet("Ambig")
    ambiguous.append(["Gene", "note"])
    ambiguous.append([])
    ambiguous.append(["probe_id", "Gene symbol"])
    ambiguous.append([1001, datetime.datetime(2026, 9, 2)])
    path = tmp_path / "multisheet.xlsx"
    workbook.save(path)

    sheets, findings = scan_and_locate(path)

    assert sheets == ["Good"]
    assert findings == [], "the ambiguous sheet's findings must not leak into the report"
