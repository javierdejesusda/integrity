"""Command line interface for registry-backed entity checks.

`integrity check` is the command the Stop hook tells a blocked agent to run, so
it accepts the same token shapes the hook reports: gene symbols, Excel-corrupted
date tokens, and RRIDs, mixed freely.

Findings are printed as REVIEW, never as ERROR. The tool reports what a registry
does or does not know. A human decides what that means.

Exit status is part of the contract, because a wrapper reads it as a verdict:

    0  a gene column was found, scanned, and nothing was flagged
    1  cells were flagged, and every registry lookup succeeded
    2  nothing was checked: no gene column was located, or the workbook could
       not be read
    3  the scan ran, but one or more registry lookups failed, so the results are
       incomplete

Status 3 exists so that a crashed scan can never be mistaken for a completed one.
An uncaught exception also exits non-zero, and the tool has no standing to assert
a verdict it never earned.
"""

import argparse
import sys
from collections import Counter
from enum import Enum

from integrity.confirm import Confirmation, ConfirmedFinding, confirm_finding
from integrity.extract.spreadsheet import (
    Evidence,
    parse_date_text,
    recover_symbols,
    scan_and_locate,
)
from integrity.models import CellLineStatus, RegistryUnavailableError, SymbolStatus

EXIT_CLEAN = 0
EXIT_FLAGGED = 1
EXIT_NOTHING_CHECKED = 2
EXIT_REGISTRY_FAILURE = 3

_EVIDENCE_LABELS = {
    Evidence.DATE_CELL: "typed date cell, provable from the workbook alone",
    Evidence.DATE_TEXT: "date-shaped text, weaker: the stored type is gone",
    Evidence.NUMERIC_COERCION: "numeric coercion, the identifier is unrecoverable",
}


class Route(Enum):
    """Which authority owns a token."""

    GENE = "gene"
    RRID = "rrid"


def route(token: str) -> Route:
    """Chooses the authority for a token.

    Args:
        token: A token as printed by the Stop hook or typed by a user.

    Returns:
        The route to the owning registry.
    """
    return Route.RRID if token.strip().lower().startswith("rrid:") else Route.GENE


def format_line(token: str, ok: bool, detail: str) -> str:
    """Renders one verdict line.

    Args:
        token: The token checked.
        ok: Whether the registry recognised it.
        detail: The registry's answer, quoted rather than interpreted.

    Returns:
        A line beginning with PASS or REVIEW. Never with ERROR: the tool has no
        standing to call a scientist's work wrong.
    """
    return f"{'PASS  ' if ok else 'REVIEW'}  {token:<22} {detail}"


def _incomplete_notice(unchecked: int, total: int, noun: str) -> str:
    """States plainly that a run did not finish, in the run's own units.

    Args:
        unchecked: How many items no registry answered for.
        total: How many items the run covered.
        noun: What the items are, such as `cells` or `tokens`.

    Returns:
        A one-line warning that the results must not be read as complete.
    """
    return (
        f"Results are INCOMPLETE: {unchecked} of {total} {noun} could not be checked "
        "against a registry. They remain flagged and unverified, not cleared."
    )


def summarise_scan(results: list[ConfirmedFinding]) -> list[str]:
    """Renders a workbook scan as counts rather than as thousands of lines.

    A real supplement can flag over a thousand cells, so per-cell detail is
    reserved for `--all`.

    A registry verdict and the evidence behind it are different axes. Reporting
    only the verdict lets a date-shaped string, which any CSV export produces,
    reach the reviewer with the confidence of a typed date cell, which only an
    original workbook can carry.

    Cells the registry never answered for are counted on their own line and
    withheld from the verdict shares. Folding them into `inconclusive` would
    print a lower `confirmed` percentage that reads as a finding about the
    workbook, when it is a finding about the network.

    Args:
        results: Confirmed findings, in sheet then row order.

    Returns:
        Report lines. Reconstructed symbols are ranked by frequency.
    """
    if not results:
        return ["No gene-symbol cell in this workbook failed a registry check."]

    total = len(results)
    unverified = sum(result.is_unverified for result in results)
    verdicts = Counter(result.confirmation for result in results if not result.is_unverified)

    lines = [f"{total} cells cannot hold a gene symbol", ""]
    for confirmation in Confirmation:
        count = verdicts[confirmation]
        if count:
            share = "" if unverified else f" {count / total:6.1%}"
            lines.append(f"  {count:5}  {confirmation.value:<14}{share}")
    if unverified:
        lines.append(f"  {unverified:5}  {'unverified':<14} the registry could not be reached")
        lines += ["", _incomplete_notice(unverified, total, "cells")]

    tiers = Counter(result.finding.evidence for result in results)
    lines += ["", "evidence:"]
    for evidence in Evidence:
        count = tiers[evidence]
        if count:
            lines.append(f"  {count:5}  {_EVIDENCE_LABELS[evidence]}")

    confirmed = [r for r in results if r.confirmation is Confirmation.CONFIRMED]
    if confirmed:
        approved = {r.recovered_symbol: (r.approved_symbol, r.hgnc_id) for r in confirmed}
        ranked = Counter(r.recovered_symbol for r in confirmed)
        lines += ["", "reconstructed symbols, confirmed by HGNC:"]
        for symbol, count in ranked.most_common(8):
            name, accession = approved[symbol]
            lines.append(f"  {symbol:<9} x{count:<5} {name} ({accession})")

    lines += ["", "Every line above is a flag for human review. Nothing here asserts fault."]
    return lines


def _gene_detail(token: str, verdict) -> str:
    """Explains a gene verdict, calling a token corrupted only when HGNC disowns it.

    `Oct-4` is a date on its face and the HGNC alias of POU5F1 in fact. The
    registry answers first, so the tool never denies a gene it can name.

    Args:
        token: The token as typed.
        verdict: HGNC's answer for that literal token.

    Returns:
        The detail column of the verdict line.
    """
    if verdict.is_valid:
        return f"{verdict.status.value} ({verdict.hgnc_id}, approved as {verdict.resolved_symbol})"
    if verdict.status is SymbolStatus.UNAVAILABLE:
        return f"not checked: {verdict.note}"
    if date := parse_date_text(token):
        return f"a date, not a gene symbol. Excel rewrites {' or '.join(recover_symbols(*date))}"
    return verdict.note or "not recognised by HGNC"


def _check(tokens: list[str]) -> int:
    """Resolves each token against its authority.

    Args:
        tokens: Gene symbols, date tokens, or RRIDs.

    Returns:
        Process exit status: 3 when a registry never answered, 1 when every
        token was checked and any needs review, 0 otherwise.
    """
    from integrity.oracles.hgnc import live_oracle
    from integrity.oracles.scicrunch import live_scicrunch

    genes = live_oracle()
    rrids = live_scicrunch()
    flagged = 0
    unchecked = 0

    for token in tokens:
        try:
            if route(token) is Route.RRID:
                verdict = rrids.resolve(token)
                ok = verdict.status.value == "registered"
                detail = f"{verdict.status.value} at SciCrunch"
            else:
                verdict = genes.resolve(token)
                ok = verdict.is_valid
                detail = _gene_detail(token, verdict)
                unchecked += verdict.status is SymbolStatus.UNAVAILABLE
        except RegistryUnavailableError as error:
            ok = False
            unchecked += 1
            detail = f"not checked: {error}"
        flagged += not ok
        print(format_line(token, ok, detail))

    if unchecked:
        print(_incomplete_notice(unchecked, len(tokens), "tokens"))
        return EXIT_REGISTRY_FAILURE
    return EXIT_FLAGGED if flagged else EXIT_CLEAN


def _cell_lines(names: list[str]) -> int:
    """Resolves cell-line names against Cellosaurus.

    Args:
        names: Cell-line names as written in a manuscript.

    Returns:
        Process exit status: 3 when the registry never answered, 1 when every
        name was checked and any is recorded as problematic, 0 otherwise.
    """
    from integrity.oracles.cellosaurus import live_cellosaurus

    oracle = live_cellosaurus()
    flagged = 0
    unchecked = 0
    for name in names:
        try:
            verdict = oracle.resolve(name)
            ok = verdict.status is CellLineStatus.OK
            detail = f"{verdict.accession or 'unknown'} {verdict.note}".strip()
        except RegistryUnavailableError as error:
            ok = False
            unchecked += 1
            detail = f"not checked: {error}"
        flagged += not ok
        print(format_line(name, ok, detail))

    if unchecked:
        print(_incomplete_notice(unchecked, len(names), "cell lines"))
        return EXIT_REGISTRY_FAILURE
    return EXIT_FLAGGED if flagged else EXIT_CLEAN


def _scan(path: str, show_all: bool) -> int:
    """Scans a supplementary workbook and confirms each finding against HGNC.

    Args:
        path: Path to an `.xlsx` workbook.
        show_all: Whether to print every flagged cell rather than a summary.

    Returns:
        Process exit status: 2 when nothing was checked, 3 when a registry
        lookup failed, 1 when every lookup succeeded and any cell was flagged,
        0 otherwise.
    """
    from integrity.oracles.hgnc import live_oracle

    try:
        sheets, findings = scan_and_locate(path)
    except Exception as error:  # noqa: BLE001 - any read failure means nothing was checked
        print(f"This workbook could not be read ({error}). Nothing was checked.")
        return EXIT_NOTHING_CHECKED

    if not sheets:
        print("No gene-symbol column was found in this workbook. Nothing was checked.")
        return EXIT_NOTHING_CHECKED

    oracle = live_oracle()
    results = [confirm_finding(finding, oracle) for finding in findings]

    if show_all:
        for result in results:
            print(result.summary)
    else:
        print("\n".join(summarise_scan(results)))

    if any(result.is_unverified for result in results):
        return EXIT_REGISTRY_FAILURE
    return EXIT_FLAGGED if results else EXIT_CLEAN


def main(argv: list[str] | None = None) -> int:
    """Parses arguments and dispatches to a subcommand.

    Args:
        argv: Argument vector, defaulting to `sys.argv[1:]`.

    Returns:
        Process exit status.
    """
    parser = argparse.ArgumentParser(prog="integrity", description=__doc__.splitlines()[0])
    subcommands = parser.add_subparsers(dest="command", required=True)

    check = subcommands.add_parser("check", help="resolve gene symbols and RRIDs")
    check.add_argument("tokens", nargs="+")

    cells = subcommands.add_parser("cell-line", help="resolve cell-line names against Cellosaurus")
    cells.add_argument("names", nargs="+")

    scan = subcommands.add_parser("scan", help="scan a supplementary .xlsx for corrupted symbols")
    scan.add_argument("workbook")
    scan.add_argument("--all", action="store_true", help="print every flagged cell")

    args = parser.parse_args(argv)
    if args.command == "check":
        return _check(args.tokens)
    if args.command == "cell-line":
        return _cell_lines(args.names)
    return _scan(args.workbook, show_all=args.all)


if __name__ == "__main__":
    sys.exit(main())
