"""Corpus-scale entity scanning driven by headless Claude Code fan-out.

The division of labour is deliberate. Claude reads Methods prose and reports the
entity names it finds, which is a language task. It is never asked whether an
entity is real: that question goes to HGNC, Cellosaurus and SciCrunch, which
answer deterministically. Scaling the language step across a corpus turns a
per-paper report card into a prevalence measurement, without ever asking a model
to adjudicate biology.

Each invocation reports `total_cost_usd`, so a scan carries its own price tag.

Two behaviours of `claude -p` are load-bearing:
  * a failed invocation still reports `subtype: "success"`. Only `is_error`
    distinguishes a real answer from a failure, so a scanner that trusts
    `subtype` silently counts broken calls as clean papers.
  * `--bare` skips the settings sources that carry authentication, so every
    call returns "Not logged in". It must not be used.
"""

import json
import subprocess
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from integrity.models import CellLineStatus, CellLineVerdict, RridStatus, RridVerdict

EXTRACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "cell_lines": {"type": "array", "items": {"type": "string"}},
        "rrids": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["cell_lines", "rrids"],
    "additionalProperties": False,
}

EXTRACTION_PROMPT = (
    "List every cell line name and every RRID that appears in this Methods text, "
    "verbatim. Report only what the text says. Do not judge whether any entity is "
    "valid, real, or contaminated: that is decided elsewhere.\n\n"
)

ResolveCellLine = Callable[[str], CellLineVerdict]
ResolveRrid = Callable[[str], RridVerdict]


class HeadlessError(RuntimeError):
    """A `claude -p` invocation did not return a usable answer."""


@dataclass(frozen=True)
class Paper:
    """One corpus member.

    Attributes:
        paper_id: A stable identifier used in the report.
        text: Methods prose to extract entities from.
    """

    paper_id: str
    text: str


@dataclass(frozen=True)
class CorpusReport:
    """Aggregate prevalence across a scanned corpus.

    Attributes:
        papers: Papers whose extraction succeeded.
        papers_with_problematic_line: Papers naming at least one problematic line.
        problematic_mentions: Total problematic cell-line mentions.
        unregistered_rrids: Total RRIDs that no registry resolves.
        total_cost_usd: Summed cost of every successful invocation.
        failed: Identifiers of papers whose extraction failed.
    """

    papers: int
    papers_with_problematic_line: int
    problematic_mentions: int
    unregistered_rrids: int
    total_cost_usd: float
    failed: tuple[str, ...] = field(default=())

    @property
    def prevalence(self) -> float:
        """Fraction of scanned papers naming a problematic cell line."""
        return self.papers_with_problematic_line / self.papers if self.papers else 0.0


def build_command(prompt: str, schema: dict, model: str = "haiku") -> list[str]:
    """Builds a headless Claude Code invocation.

    Args:
        prompt: The extraction prompt.
        schema: A JSON Schema constraining the structured output.
        model: Model alias. Extraction is mechanical, so the cheapest tier fits.

    Returns:
        An argument vector. `--bare` is deliberately absent: it strips the
        settings sources that carry authentication.
    """
    return [
        "claude",
        "-p",
        prompt,
        "--model",
        model,
        "--allowedTools",
        "",
        "--exclude-dynamic-system-prompt-sections",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(schema),
    ]


def parse_headless(raw: dict) -> tuple[dict, float]:
    """Extracts the structured output and cost from a headless result.

    Args:
        raw: The parsed JSON body written by `claude -p --output-format json`.

    Returns:
        A tuple of the structured output and the invocation cost in USD.

    Raises:
        HeadlessError: When the invocation failed, or returned no structured
            output. `is_error` is authoritative; `subtype` reports success even
            for a call that never reached the model.
    """
    if raw.get("is_error"):
        raise HeadlessError(raw.get("result", "headless invocation failed"))

    structured = raw.get("structured_output")
    if structured is None:
        raise HeadlessError("headless invocation returned no structured_output")

    return structured, float(raw.get("total_cost_usd", 0.0))


def run_headless(paper: Paper) -> dict:
    """Invokes `claude -p` to extract entities from one paper.

    Args:
        paper: The paper whose Methods prose should be read.

    Returns:
        The parsed JSON body of the invocation.

    Raises:
        HeadlessError: When the subprocess fails or writes unparsable output.
    """
    command = build_command(EXTRACTION_PROMPT + paper.text, EXTRACTION_SCHEMA)
    completed = subprocess.run(
        command, capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False
    )
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise HeadlessError(f"{paper.paper_id}: unparsable output: {completed.stderr}") from error


def scan_corpus(
    papers: Iterable[Paper],
    run: Callable[[Paper], dict] = run_headless,
    cells: ResolveCellLine | None = None,
    rrids: ResolveRrid | None = None,
) -> CorpusReport:
    """Extracts entities across a corpus and adjudicates them against registries.

    Args:
        papers: The corpus.
        run: Invokes the extractor for one paper. Injectable for testing.
        cells: Cell-line resolver. Defaults to the live Cellosaurus oracle.
        rrids: RRID resolver. Defaults to the live SciCrunch oracle.

    Returns:
        Aggregate prevalence. Papers whose extraction failed are listed in
        `failed` and excluded from the denominator, never counted as clean.
    """
    if cells is None:
        from integrity.oracles.cellosaurus import live_cellosaurus

        cells = live_cellosaurus().resolve
    if rrids is None:
        from integrity.oracles.scicrunch import live_scicrunch

        rrids = live_scicrunch().resolve

    scanned = 0
    flagged_papers = 0
    mentions = 0
    unregistered = 0
    cost = 0.0
    failed: list[str] = []

    for paper in papers:
        try:
            structured, paper_cost = parse_headless(run(paper))
        except HeadlessError:
            failed.append(paper.paper_id)
            continue

        scanned += 1
        cost += paper_cost

        problematic = [
            name
            for name in _unique(structured.get("cell_lines", ()))
            if cells(name).status is CellLineStatus.PROBLEMATIC
        ]
        mentions += len(problematic)
        flagged_papers += bool(problematic)

        unregistered += sum(
            rrids(identifier).status is RridStatus.UNREGISTERED
            for identifier in _unique(structured.get("rrids", ()))
        )

    return CorpusReport(
        papers=scanned,
        papers_with_problematic_line=flagged_papers,
        problematic_mentions=mentions,
        unregistered_rrids=unregistered,
        total_cost_usd=cost,
        failed=tuple(failed),
    )


def _unique(values: Sequence[str]) -> list[str]:
    """Removes duplicates while preserving order."""
    return list(dict.fromkeys(values))
