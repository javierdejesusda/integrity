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


def is_gene_header(header: object) -> bool:
    """Reports whether a header names a column of gene symbols.

    Real supplements rarely name the column exactly `Gene`, so a header that
    merely contains `gene symbol` or `gene name` also qualifies.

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


def _locate_header(sheet) -> tuple[int, list[int]] | None:
    """Finds the header row of a sheet and its gene-symbol columns.

    Supplementary tables routinely carry a title and blank lines above the real
    header, so row one is not assumed. The search is bounded: a header buried
    below the window is reported as absent rather than hunted for indefinitely.

    Args:
        sheet: An openpyxl worksheet.

    Returns:
        A tuple of the header row index and the gene-symbol column indices, or
        None when no gene-symbol column appears within the search window.
    """
    for row in sheet.iter_rows(min_row=1, max_row=HEADER_SEARCH_ROWS):
        columns = [cell.column for cell in row if is_gene_header(cell.value)]
        if columns:
            return row[0].row, columns
    return None


def sheets_with_gene_columns(path: Path | str) -> list[str]:
    """Names the sheets a scan would actually inspect.

    A workbook whose gene column was never located must not be reported as
    clean. The caller uses this to tell "nothing failed" apart from "nothing
    was checked".

    Args:
        path: Path to an `.xlsx` workbook.

    Returns:
        Titles of sheets carrying a locatable gene-symbol column.
    """
    workbook = load_workbook(path, data_only=True)
    return [sheet.title for sheet in workbook.worksheets if _locate_header(sheet)]


def scan_workbook(path: Path | str) -> list[CorruptionFinding]:
    """Scans every gene-symbol column of a workbook for corrupted cells.

    Args:
        path: Path to an `.xlsx` workbook.

    Returns:
        Findings in sheet then row order. A sheet with no gene-symbol column is
        skipped entirely, so genuine date columns are never reported.
    """
    workbook = load_workbook(path, data_only=True)
    findings: list[CorruptionFinding] = []

    for sheet in workbook.worksheets:
        located = _locate_header(sheet)
        if located is None:
            continue
        header_row, gene_columns = located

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
