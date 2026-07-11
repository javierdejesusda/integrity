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
from typing import Any

from integrity.models import (
    CellLineStatus,
    CellLineVerdict,
    RegistryUnavailableError,
    RridStatus,
    RridVerdict,
)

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


MAX_EXTRACTION_TOKENS = 4096
DEFAULT_MODEL = "claude-haiku-4-5"


class HeadlessError(RuntimeError):
    """A `claude -p` invocation did not return a usable answer."""


class ExtractionError(RuntimeError):
    """An Anthropic Messages extraction did not return a usable answer."""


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
class Extraction:
    """The entities one paper named, and the token cost of reading them.

    Attributes:
        cell_lines: Every cell-line name found, verbatim, in the order seen.
        rrids: Every RRID found, verbatim, in the order seen.
        input_tokens: Tokens the model read.
        output_tokens: Tokens the model wrote.
    """

    cell_lines: tuple[str, ...]
    rrids: tuple[str, ...]
    input_tokens: int
    output_tokens: int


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
    def prevalence(self) -> float | None:
        """Fraction of scanned papers naming a problematic cell line.

        None when no paper was scanned: an empty run has no rate to report, and a
        zero would be indistinguishable from scanning a full corpus and finding
        nothing wrong.
        """
        if not self.papers:
            return None
        return self.papers_with_problematic_line / self.papers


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
        HeadlessError: When the invocation failed, returned no structured output,
            or returned one that violates the extraction schema. `is_error` is
            authoritative; `subtype` reports success even for a call that never
            reached the model. Validating the shape here keeps a single malformed
            extraction from raising an uncaught error that aborts the whole scan.
    """
    if raw.get("is_error"):
        raise HeadlessError(raw.get("result", "headless invocation failed"))

    structured = raw.get("structured_output")
    if structured is None:
        raise HeadlessError("headless invocation returned no structured_output")
    if not isinstance(structured, dict):
        raise HeadlessError(f"structured_output was not an object: {structured!r}")
    for field_name in ("cell_lines", "rrids"):
        values = structured.get(field_name, [])
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise HeadlessError(f"structured_output.{field_name} was not a list of strings")

    raw_cost = raw.get("total_cost_usd")
    cost = float(raw_cost) if raw_cost is not None else 0.0
    return structured, cost


def run_headless(paper: Paper) -> dict:
    """Invokes `claude -p` to extract entities from one paper.

    Args:
        paper: The paper whose Methods prose should be read.

    Returns:
        The parsed JSON body of the invocation.

    Raises:
        HeadlessError: When the subprocess cannot be launched, fails, or writes
            unparsable output. A missing `claude` binary raises `FileNotFoundError`
            from `subprocess.run`; left uncaught it aborts the whole corpus run.
    """
    command = build_command(EXTRACTION_PROMPT + paper.text, EXTRACTION_SCHEMA)
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False
        )
    except OSError as error:
        raise HeadlessError(f"{paper.paper_id}: could not launch claude: {error}") from error
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise HeadlessError(f"{paper.paper_id}: unparsable output: {completed.stderr}") from error


def extract_via_api(paper: Paper, *, client: Any | None = None, model: str = DEFAULT_MODEL) -> Extraction:
    """Extracts the entities a paper names using the Anthropic Messages API.

    Claude reads the Methods prose and reports the cell-line and RRID names it
    finds. It is never asked whether an entity is valid: that is decided by the
    registries. A structured-output schema constrains the reply to two lists of
    strings, so a well-formed answer never needs parsing heuristics.

    Args:
        paper: The paper whose Methods prose should be read.
        client: An Anthropic client. Built from the environment when omitted, so
            production reads `ANTHROPIC_API_KEY` while tests inject a fake and
            never touch the network. The `anthropic` package is imported only on
            that fallback, so the CLI path never loads it.
        model: The model alias. Extraction is mechanical, so the cheapest tier
            fits, matching the deliberate choice of the subprocess path.

    Returns:
        The entities found and the token usage of the call.

    Raises:
        ExtractionError: When the model declined, returned no text, or returned
            text that is not the two lists of strings the schema requires. A
            failure on one paper is a result to record, never an answer to trust.
    """
    if client is None:
        import anthropic

        client = anthropic.Anthropic()

    response = client.messages.create(
        model=model,
        max_tokens=MAX_EXTRACTION_TOKENS,
        messages=[{"role": "user", "content": EXTRACTION_PROMPT + paper.text}],
        output_config={"format": {"type": "json_schema", "schema": EXTRACTION_SCHEMA}},
    )

    if getattr(response, "stop_reason", None) == "refusal":
        raise ExtractionError(f"{paper.paper_id}: the model declined to answer")

    text = next((block.text for block in response.content if block.type == "text"), None)
    if text is None:
        raise ExtractionError(f"{paper.paper_id}: the model returned no text")

    try:
        structured = json.loads(text)
    except json.JSONDecodeError as error:
        raise ExtractionError(f"{paper.paper_id}: unparsable output") from error

    if not isinstance(structured, dict):
        raise ExtractionError(f"{paper.paper_id}: output was not an object")
    for field_name in ("cell_lines", "rrids"):
        values = structured.get(field_name, [])
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise ExtractionError(f"{paper.paper_id}: {field_name} was not a list of strings")

    return Extraction(
        cell_lines=tuple(structured.get("cell_lines", ())),
        rrids=tuple(structured.get("rrids", ())),
        input_tokens=response.usage.input_tokens,
        output_tokens=response.usage.output_tokens,
    )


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
        Aggregate prevalence. A paper whose extraction or registry adjudication
        fails is listed in `failed` and excluded from the denominator, never
        counted as clean; a failure on one paper never loses the rest of the run.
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
            problematic = [
                name
                for name in _unique(structured.get("cell_lines", ()))
                if cells(name).status is CellLineStatus.PROBLEMATIC
            ]
            unregistered_here = sum(
                rrids(identifier).status is RridStatus.UNREGISTERED
                for identifier in _unique(structured.get("rrids", ()))
            )
        except (HeadlessError, RegistryUnavailableError):
            failed.append(paper.paper_id)
            continue

        scanned += 1
        cost += paper_cost
        mentions += len(problematic)
        flagged_papers += bool(problematic)
        unregistered += unregistered_here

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
