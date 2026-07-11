"""Detection of Excel gene-symbol corruption in supplementary spreadsheets.

Excel silently reinterprets a set of gene symbols as dates or as scientific
notation on entry. `SEPT2` becomes September 2nd, `MARCH1` becomes March 1st,
and a RIKEN clone identifier such as `2310009E13` becomes a float.

The strongest evidence is the stored cell *type*, not the displayed text. A
corrupted symbol is written back as a typed date cell, so the corruption is
provable from the workbook alone. Exporting to CSV, or reading the manuscript
PDF, discards the type and with it the evidence. This is why the tool ingests
spreadsheets rather than prose for the gene claim.

Numeric coercion is reported but never reversed: the original identifier is not
recoverable from the stored double, so no candidate symbol is offered.
"""

import datetime
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from openpyxl import load_workbook

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

_MONTH_INDEX = {name: number for number, name in enumerate(_MONTHS, start=1)}

_LEGACY_PREFIXES = {
    1: ("JAN",),
    2: ("FEB",),
    3: ("MARCH", "MARC"),
    4: ("APR",),
    5: ("MAY",),
    6: ("JUN",),
    7: ("JUL",),
    8: ("AUG",),
    9: ("SEPT", "SEP"),
    10: ("OCT",),
    11: ("NOV",),
    12: ("DEC",),
}

_RENAMED_PREFIX = {"SEPT": "SEPTIN", "MARCH": "MARCHF", "MARC": "MTARC"}

_GENE_HEADERS = frozenset(
    {"gene", "genes", "gene symbol", "gene symbols", "gene name", "symbol", "hgnc symbol"}
)

_GENE_HEADER_PHRASES = ("gene symbol", "gene name")

_CAPTION_OPENING = re.compile(
    r"^\s*(table|figure|fig\.?|supplementary|additional\s+file)\b", re.IGNORECASE
)

_MAX_HEADER_CHARACTERS = 60

_MIN_HEADER_CELLS = 2

HEADER_SEARCH_ROWS = 20

_MONTH_ALTERNATION = "|".join(_MONTHS)
_DAY_FIRST = re.compile(rf"^(\d{{1,2}})[-/ ]({_MONTH_ALTERNATION})$", re.IGNORECASE)
_MONTH_FIRST = re.compile(rf"^({_MONTH_ALTERNATION})[-/ ](\d{{1,2}})$", re.IGNORECASE)


class Evidence(Enum):
    """What kind of proof a finding rests on, strongest first."""

    DATE_CELL = "date_cell"
    DATE_TEXT = "date_text"
    NUMERIC_COERCION = "numeric_coercion"


@dataclass(frozen=True)
class CorruptionFinding:
    """One spreadsheet cell whose value cannot be a gene symbol.

    Attributes:
        sheet: Worksheet title.
        coordinate: Cell reference such as `A3`.
        raw: The stored value rendered for display.
        evidence: The kind of corruption observed.
        candidates: Symbols the cell may have held, most likely first. Empty
            when the original value is unrecoverable.
    """

    sheet: str
    coordinate: str
    raw: str
    evidence: Evidence
    candidates: tuple[str, ...]


def _is_caption(header: str) -> bool:
    """Reports whether a header cell reads as a table caption rather than a column label.

    Supplementary tables title themselves in row one, and those titles routinely
    name genes: `Table S3. Differentially expressed gene names`. Accepting one as
    a header adopts the title's column as the gene column, and the real column is
    then never inspected.

    A caption announces itself: it opens with `Table`, `Figure` or `Additional
    file`, it runs on into a second sentence, or it is longer than any column
    label. Word count is not a signal, because the reference workbook heads its
    gene column `Example Gene Name Conversion`.

    Args:
        header: The header cell value as written.

    Returns:
        True when the value is shaped like a caption.
    """
    if _CAPTION_OPENING.match(header):
        return True
    if ". " in header:
        return True
    return len(header) > _MAX_HEADER_CHARACTERS


def is_gene_header(header: object) -> bool:
    """Reports whether a header names a column of gene symbols.

    Real supplements rarely name the column exactly `Gene`, so a header that
    merely contains `gene symbol` or `gene name` also qualifies, provided it
    still reads as a column label rather than as a caption.

    Columns of numeric gene identifiers, such as Entrez `gene_id`, are excluded
    on purpose: a bare integer there is expected, not evidence of coercion.

    Args:
        header: The header cell value, which may be absent.

    Returns:
        True when the column should be scanned for corrupted symbols.
    """
    if not isinstance(header, str):
        return False
    normalised = re.sub(r"[^a-z0-9]+", " ", header.lower()).strip()
    if normalised in _GENE_HEADERS:
        return True
    if _is_caption(header):
        return False
    return any(phrase in normalised for phrase in _GENE_HEADER_PHRASES)


def parse_date_text(text: object) -> tuple[int, int] | None:
    """Parses a date-shaped token such as `2-Sep` or `Sep-2`.

    Args:
        text: A candidate token.

    Returns:
        A `(month, day)` pair, or None when the token is not a bare day-month
        date. Tokens carrying a year, such as `13-Sep-2019`, are rejected: a
        real gene symbol never round-trips into one.
    """
    if not isinstance(text, str):
        return None

    stripped = text.strip()
    if match := _DAY_FIRST.match(stripped):
        day, month = int(match.group(1)), _MONTH_INDEX[match.group(2).lower()]
    elif match := _MONTH_FIRST.match(stripped):
        month, day = _MONTH_INDEX[match.group(1).lower()], int(match.group(2))
    else:
        return None

    return (month, day) if 1 <= day <= 31 else None


def recover_symbols(month: int, day: int) -> tuple[str, ...]:
    """Reconstructs the gene symbols a date cell could have been typed from.

    The day carries the family member number and the month carries the family
    prefix, because Excel reads `SEPT2` as the second of September. A month can
    stand for more than one family: `15-Sep` is SEP15, now SELENOF, rather than
    a fifteenth septin, and `1-Mar` is MARCH1 or MARC1, both of which are real
    genes. Families renamed by HGNC in 2020 yield the current spelling too.

    Args:
        month: Calendar month, 1 through 12.
        day: Calendar day, which becomes the family member number.

    Returns:
        Candidate symbols, most likely family first, legacy spelling before the
        renamed one. The caller decides which of them a registry recognises.
    """
    candidates = []
    for prefix in _LEGACY_PREFIXES[month]:
        candidates.append(f"{prefix}{day}")
        if renamed := _RENAMED_PREFIX.get(prefix):
            candidates.append(f"{renamed}{day}")
    return tuple(candidates)


def _classify(value: object, is_date: bool) -> tuple[Evidence, tuple[str, ...]] | None:
    """Classifies one gene-column cell.

    Args:
        value: The stored cell value.
        is_date: Whether openpyxl typed the cell as a date.

    Returns:
        An `(evidence, candidates)` pair, or None when the cell looks like a
        plain symbol.
    """
    if is_date and isinstance(value, (datetime.datetime, datetime.date)):
        return Evidence.DATE_CELL, recover_symbols(value.month, value.day)

    if isinstance(value, str):
        if parsed := parse_date_text(value):
            return Evidence.DATE_TEXT, recover_symbols(*parsed)
        return None

    if isinstance(value, bool) or value is None:
        return None

    if isinstance(value, (int, float)):
        return Evidence.NUMERIC_COERCION, ()

    return None


def _populated(row) -> list:
    """Returns the cells of a row that carry a non-blank value."""
    return [cell for cell in row if cell.value is not None and str(cell.value).strip()]


def _minimum_header_cells(sheet) -> int:
    """Returns how many labels a row must carry to be read as a header.

    A header labels the columns it sits above, so on an ordinary sheet a lone
    cell is a caption. A sheet holding one column is the exception: its header
    has a single column to name, and demanding two labels would report a real
    gene list as never checked.

    Args:
        sheet: An openpyxl worksheet.

    Returns:
        The minimum number of labels a candidate header row must hold.
    """
    columns = {cell.column for row in sheet.iter_rows() for cell in _populated(row)}
    return 1 if len(columns) == 1 else _MIN_HEADER_CELLS


def _candidate_header_rows(sheet):
    """Yields the rows of the search window that are shaped like a header row.

    Supplementary tables routinely carry a title and blank lines above the real
    header, so row one is not assumed. The search is bounded: a header buried
    below the window is reported as absent rather than hunted for indefinitely.

    Args:
        sheet: An openpyxl worksheet.

    Yields:
        A `(row index, labels)` pair for each row carrying enough labels.
    """
    minimum = _minimum_header_cells(sheet)
    for row in sheet.iter_rows(min_row=1, max_row=HEADER_SEARCH_ROWS):
        labels = _populated(row)
        if len(labels) >= minimum:
            yield labels[0].row, labels


def _locate_header(sheet) -> tuple[int, list[int]] | None:
    """Finds the header row of a sheet and its gene-symbol columns.

    Args:
        sheet: An openpyxl worksheet.

    Returns:
        A tuple of the header row index and the gene-symbol column indices, or
        None when no gene-symbol column appears within the search window.
    """
    for row_index, labels in _candidate_header_rows(sheet):
        columns = [cell.column for cell in labels if is_gene_header(cell.value)]
        if columns:
            return row_index, columns
    return None


def _gene_header_rows(sheet) -> set[int]:
    """Reports every header-shaped row of the search window holding a gene-column label.

    Rows that are not header-shaped are ignored. A caption is never a rival
    header, so one that reads as a gene label must not cost the sheet its scan.

    Args:
        sheet: An openpyxl worksheet.

    Returns:
        The row indices of the candidate header rows carrying a gene label.
    """
    return {
        row_index
        for row_index, labels in _candidate_header_rows(sheet)
        if any(is_gene_header(cell.value) for cell in labels)
    }


def _scannable_header(sheet) -> tuple[int, list[int]] | None:
    """Locates the gene-symbol columns of a sheet, but only when the choice is unambiguous.

    `_locate_header` returns the first header-shaped row carrying a gene label,
    so on its own it cannot tell that it settled on the wrong one. A gene label
    sitting outside the row it chose means the choice is not trustworthy, and a
    sheet whose gene column may be the wrong column is left unscanned, not scanned
    from a guessed column. Both listing and scanning gate on this one function, so
    a sheet can never be reported unscannable yet still contribute findings.

    Args:
        sheet: An openpyxl worksheet.

    Returns:
        The header row index and gene-symbol column indices, or None when no gene
        column is found or the located row does not account for every gene label.
    """
    located = _locate_header(sheet)
    if located is None:
        return None
    header_row, gene_columns = located
    if _gene_header_rows(sheet) > {header_row}:
        return None
    return header_row, gene_columns


def _gene_columns_are_locatable(sheet) -> bool:
    """Reports whether a sheet has an unambiguously locatable gene-symbol column.

    Args:
        sheet: An openpyxl worksheet.

    Returns:
        True when the sheet can be scanned with confidence.
    """
    return _scannable_header(sheet) is not None


def _scannable_titles(workbook) -> list[str]:
    """Names the sheets of an already-loaded workbook that carry a locatable gene column.

    Args:
        workbook: An openpyxl workbook opened with `data_only=True`.

    Returns:
        Titles of sheets carrying an unambiguously locatable gene-symbol column.
    """
    return [sheet.title for sheet in workbook.worksheets if _gene_columns_are_locatable(sheet)]


def sheets_with_gene_columns(path: Path | str) -> list[str]:
    """Names the sheets a scan would actually inspect.

    A workbook whose gene column was never located, or was located ambiguously,
    must not be reported as clean. The caller uses this to tell "nothing failed"
    apart from "nothing was checked".

    Args:
        path: Path to an `.xlsx` workbook.

    Returns:
        Titles of sheets carrying an unambiguously locatable gene-symbol column.
    """
    return _scannable_titles(load_workbook(path, data_only=True))


def _findings_in(workbook) -> list[CorruptionFinding]:
    """Collects the corrupted-cell findings of an already-loaded workbook.

    Args:
        workbook: An openpyxl workbook opened with `data_only=True`.

    Returns:
        Findings in sheet then row order.
    """
    findings: list[CorruptionFinding] = []

    for sheet in workbook.worksheets:
        scannable = _scannable_header(sheet)
        if scannable is None:
            continue
        header_row, gene_columns = scannable

        for row in sheet.iter_rows(min_row=header_row + 1):
            for cell in row:
                if cell.column not in gene_columns:
                    continue
                classified = _classify(cell.value, cell.is_date)
                if classified is None:
                    continue
                evidence, candidates = classified
                findings.append(
                    CorruptionFinding(
                        sheet=sheet.title,
                        coordinate=cell.coordinate,
                        raw=str(cell.value),
                        evidence=evidence,
                        candidates=candidates,
                    )
                )

    return findings


def scan_workbook(path: Path | str) -> list[CorruptionFinding]:
    """Scans every gene-symbol column of a workbook for corrupted cells.

    Args:
        path: Path to an `.xlsx` workbook.

    Returns:
        Findings in sheet then row order. A sheet with no gene-symbol column is
        skipped entirely, so genuine date columns are never reported.
    """
    return _findings_in(load_workbook(path, data_only=True))


def scan_and_locate(path: Path | str) -> tuple[list[str], list[CorruptionFinding]]:
    """Loads a workbook once, returning both its scannable sheets and its findings.

    `sheets_with_gene_columns` and `scan_workbook` each open the workbook. A real
    supplement runs to tens of thousands of rows, so a caller that needs both, as
    the scan command does, parses it twice. This parses it once.

    Args:
        path: Path to an `.xlsx` workbook.

    Returns:
        A tuple of the titles of sheets carrying an unambiguously locatable
        gene-symbol column and the corruption findings, identical to calling
        `sheets_with_gene_columns` and `scan_workbook` in turn.
    """
    workbook = load_workbook(path, data_only=True)
    return _scannable_titles(workbook), _findings_in(workbook)
