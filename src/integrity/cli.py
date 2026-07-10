"""Command line interface for registry-backed entity checks.

`integrity check` is the command the Stop hook tells a blocked agent to run, so
it accepts the same token shapes the hook reports: gene symbols, Excel-corrupted
date tokens, and RRIDs, mixed freely.

Findings are printed as REVIEW, never as ERROR. The tool reports what a registry
does or does not know. A human decides what that means.
"""

import argparse
import sys
from collections import Counter
from enum import Enum

from integrity.confirm import Confirmation, ConfirmedFinding, confirm_finding
from integrity.extract.spreadsheet import (
    parse_date_text,
    recover_symbols,
    scan_workbook,
    sheets_with_gene_columns,
)
from integrity.models import CellLineStatus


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


def summarise_scan(results: list[ConfirmedFinding]) -> list[str]:
    """Renders a workbook scan as counts rather than as thousands of lines.

    A real supplement can flag over a thousand cells, so per-cell detail is
    reserved for `--all`.

    Args:
        results: Confirmed findings, in sheet then row order.

    Returns:
        Report lines. Reconstructed symbols are ranked by frequency.
    """
    if not results:
        return ["No gene-symbol cell in this workbook failed a registry check."]

    verdicts = Counter(result.confirmation for result in results)
    lines = [f"{len(results)} cells cannot hold a gene symbol", ""]
    for confirmation in Confirmation:
        count = verdicts[confirmation]
        if count:
            lines.append(f"  {count:5}  {confirmation.value:<14} {count / len(results):6.1%}")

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


def _check(tokens: list[str]) -> int:
    """Resolves each token against its authority.

    Args:
        tokens: Gene symbols, date tokens, or RRIDs.

    Returns:
        Process exit status: 1 when any token needs review.
    """
    from integrity.oracles.hgnc import live_oracle
    from integrity.oracles.scicrunch import live_scicrunch

    genes = live_oracle()
    rrids = live_scicrunch()
    flagged = 0

    for token in tokens:
        if route(token) is Route.RRID:
            verdict = rrids.resolve(token)
            ok = verdict.status.value == "registered"
            detail = f"{verdict.status.value} at SciCrunch"
        elif date := parse_date_text(token):
            ok = False
            detail = (
                f"a date, not a gene symbol. Excel rewrites {' or '.join(recover_symbols(*date))}"
            )
        else:
            verdict = genes.resolve(token)
            ok = verdict.is_valid
            detail = (
                f"{verdict.status.value} ({verdict.hgnc_id}, approved as {verdict.resolved_symbol})"
                if ok
                else verdict.note or "not recognised by HGNC"
            )
        flagged += not ok
        print(format_line(token, ok, detail))

    return 1 if flagged else 0


def _cell_lines(names: list[str]) -> int:
    """Resolves cell-line names against Cellosaurus.

    Args:
        names: Cell-line names as written in a manuscript.

    Returns:
        Process exit status: 1 when any line is recorded as problematic.
    """
    from integrity.oracles.cellosaurus import live_cellosaurus

    oracle = live_cellosaurus()
    flagged = 0
    for name in names:
        verdict = oracle.resolve(name)
        ok = verdict.status is CellLineStatus.OK
        detail = f"{verdict.accession or 'unknown'} {verdict.note}".strip()
        flagged += not ok
        print(format_line(name, ok, detail))
    return 1 if flagged else 0


def _scan(path: str, show_all: bool) -> int:
    """Scans a supplementary workbook and confirms each finding against HGNC.

    Args:
        path: Path to an `.xlsx` workbook.
        show_all: Whether to print every flagged cell rather than a summary.

    Returns:
        Process exit status: 1 when any cell needs review.
    """
    from integrity.oracles.hgnc import live_oracle

    if not sheets_with_gene_columns(path):
        print("No gene-symbol column was found in this workbook. Nothing was checked.")
        return 2

    oracle = live_oracle()
    results = [confirm_finding(finding, oracle) for finding in scan_workbook(path)]

    if show_all:
        for result in results:
            print(result.summary)
    else:
        print("\n".join(summarise_scan(results)))

    return 1 if results else 0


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
