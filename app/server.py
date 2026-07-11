"""Streams an INTEGRITY audit as Server-Sent Events.

The forensic core is not rewritten here. Every oracle accepts an injected
transport callable, so this module wraps that seam to record what each registry
was asked, how long it took to answer, and what it said.
"""

from __future__ import annotations

import contextlib
import json
import queue
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from integrity.confirm import Confirmation, ConfirmedFinding, confirm_finding
from integrity.corpus import (
    Extraction,
    ExtractionError,
    Paper,
    ResolveCellLine,
    ResolveRrid,
    extract_via_api,
)
from integrity.extract.spreadsheet import (
    CorruptionFinding,
    Evidence,
    scan_workbook,
    sheets_with_gene_columns,
)
from integrity.models import CellLineStatus, RegistryUnavailableError, RridStatus
from integrity.oracles.cellosaurus import live_cellosaurus
from integrity.oracles.hgnc import HGNC_BASE_URL, HgncOracle
from integrity.oracles.scicrunch import live_scicrunch

NOTHING_CHECKED = "No gene-symbol column was found in this workbook. Nothing was checked."
INTERRUPTED = "The audit stopped before it had examined every cell."
EXTRACTION_FAILED = "The manuscript's Methods could not be read into a list of entities."
REGISTRY_TIMEOUT_SECONDS = 10.0
DEFAULT_WORKBOOK = Path(__file__).parent / "fixtures" / "synthetic_demo.xlsx"

LANDING_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>INTEGRITY</title>
<style>
  :root { color-scheme: dark; }
  body { margin: 0; min-height: 100vh; display: flex; align-items: center;
         justify-content: center; background: #0b0b0f; color: #e7e7ea;
         font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace; }
  main { max-width: 46rem; padding: 2.5rem 1.5rem; }
  h1 { font-size: 2rem; letter-spacing: 0.04em; margin: 0 0 0.75rem; }
  p { line-height: 1.65; color: #b9b9c2; }
  a { color: #8fd0c8; text-decoration: none; border-bottom: 1px solid #2c3a38; }
  a:hover { border-bottom-color: #8fd0c8; }
  code { background: #15151b; padding: 0.15rem 0.4rem; border-radius: 4px; }
  ul { list-style: none; padding: 0; margin: 1.5rem 0 0; }
  li { margin: 0.55rem 0; }
  .muted { color: #6b6b76; font-size: 0.85rem; margin-top: 2rem; }
</style>
</head>
<body>
<main>
  <h1>INTEGRITY</h1>
  <p>Forensic validation of the biological entities a manuscript names, checked
     against authoritative registries (HGNC, Cellosaurus, SciCrunch). It reports
     what the registries know and never accuses an author.</p>
  <ul>
    <li>Live workbook audit (streams): <a href="/api/audit">/api/audit</a></li>
    <li>Methods-prose scan: <code>POST /api/corpus</code> with <code>{"text": "..."}</code></li>
    <li>API reference: <a href="/docs">/docs</a></li>
    <li>Source: <a href="https://github.com/javierdejesusda/integrity">github.com/javierdejesusda/integrity</a></li>
  </ul>
  <p class="muted">Every finding is a flag for human review. Nothing here asserts fault.</p>
</main>
</body>
</html>"""

Event = dict[str, Any]
Emit = Callable[[Event], None]
Fetch = Callable[[str], tuple[int, dict[str, Any]]]
Clock = Callable[[], int]
Extract = Callable[[Paper], Extraction]


class RegistryDidNotAnswer(Exception):
    """Raised when a registry gave no readable answer to a question.

    The audit decides what to do about a silent registry, and that decision
    must not depend on which HTTP client carried the failure.
    """


class _Stream:
    """Stamps every event with a sequence number and an elapsed time."""

    def __init__(self, emit: Emit, clock: Clock) -> None:
        self._emit = emit
        self._clock = clock
        self._seq = 0
        self._origin_ns = clock()

    def emit(self, event_type: str, **fields: Any) -> None:
        """Emits one event, stamped with its position in the audit."""
        event: Event = {"type": event_type, "seq": self._seq, "t_ms": self.elapsed_ms()}
        event.update(fields)
        self._seq += 1
        self._emit(event)

    def elapsed_ms(self) -> int:
        """Returns the milliseconds since the audit began."""
        return (self._clock() - self._origin_ns) // 1_000_000


def _parse_hgnc_path(path: str) -> tuple[str, str]:
    """Recovers the tier and the token from an HGNC request path.

    Args:
        path: A path such as `fetch/prev_symbol/SEPT2`.

    Returns:
        The tier queried and the token asked about.
    """
    _, tier, escaped = path.split("/", 2)
    return tier, unquote(escaped)


def _failure_label(failure: httpx.HTTPError) -> str:
    """Names a transport failure without ever using an accusatory word.

    The exception class names httpx raises contain the substring `Error`, which
    this project forbids in output. A registry that failed is described by what
    the client observed, not by the name of the class that carried it.

    Args:
        failure: The failure raised while asking the registry.

    Returns:
        A neutral label for the failure.
    """
    if isinstance(failure, httpx.TimeoutException):
        return "timeout"
    if isinstance(failure, httpx.HTTPStatusError):
        return f"http_{failure.response.status_code}"
    return "no_response"


class _InstrumentedHgnc:
    """Wraps the HGNC transport so that every lookup leaves a record.

    The oracle memoises its resolutions, so a token asked about twice reaches
    the transport only once. Every miss is therefore remembered here, keyed by
    token, for as long as the oracle that shares this transport lives.
    """

    def __init__(self, fetch: Fetch, stream: _Stream, clock: Clock) -> None:
        self._fetch = fetch
        self._stream = stream
        self._clock = clock
        self._misses: dict[str, Event] = {}
        self.coordinate: str | None = None

    def receipt_for(self, candidates: tuple[str, ...]) -> Event | None:
        """Returns proof that a registry was asked about a token and knew nothing.

        Args:
            candidates: The reconstructions attempted for one cell, most
                plausible first.

        Returns:
            The observation of the first candidate the registry answered with no
            documents, or None when no candidate was ever denied. An answer that
            named documents, however ambiguous, is an answer and never a receipt.
        """
        for token in candidates:
            observation = self._misses.get(token)
            if observation is not None:
                return observation
        return None

    def _report_unreachable(self, token: str, tier: str, label: str, after_ms: int) -> None:
        """Records that the registry did not answer this question."""
        self._stream.emit(
            "registry.unreachable",
            coordinate=self.coordinate,
            token=token,
            registry="hgnc",
            tier=tier,
            failure=label,
            after_ms=after_ms,
        )

    def __call__(self, path: str) -> dict[str, Any]:
        tier, token = _parse_hgnc_path(path)
        self._stream.emit(
            "registry.attempt",
            coordinate=self.coordinate,
            token=token,
            registry="hgnc",
            tier=tier,
            url=f"{HGNC_BASE_URL}/{path}",
        )

        started_ns = self._clock()
        try:
            http_status, body = self._fetch(path)
        except httpx.HTTPError as failure:
            label = _failure_label(failure)
            elapsed_ms = (self._clock() - started_ns) // 1_000_000
            self._report_unreachable(token, tier, label, elapsed_ms)
            raise RegistryDidNotAnswer(label) from failure
        latency_ms = (self._clock() - started_ns) // 1_000_000

        try:
            docs = body["response"]["docs"]
        except (KeyError, TypeError) as unreadable:
            self._report_unreachable(token, tier, "unreadable_answer", latency_ms)
            raise RegistryDidNotAnswer("unreadable_answer") from unreadable

        if docs:
            self._misses.pop(token, None)
        else:
            self._misses[token] = {
                "registry": "hgnc",
                "http_status": http_status,
                "num_found": len(docs),
                "latency_ms": latency_ms,
            }

        self._stream.emit(
            "registry.hit" if docs else "registry.miss",
            coordinate=self.coordinate,
            token=token,
            registry="hgnc",
            tier=tier,
            latency_ms=latency_ms,
            http_status=http_status,
            num_found=len(docs),
            raw=body,
        )
        return body


def _emit_verdict(
    stream: _Stream,
    finding: CorruptionFinding,
    result: ConfirmedFinding,
    receipt: Event | None,
) -> None:
    """Emits the single terminal event a cell is entitled to.

    Args:
        stream: Receives the event.
        finding: The corrupted cell that was examined.
        result: What the proof chain concluded about it.
        receipt: Proof that a registry answered and knew nothing, or None when
            no registry ever denied one of the candidates.
    """
    common = {
        "sheet": finding.sheet,
        "coordinate": finding.coordinate,
        "level": "REVIEW",
        "confirmation": result.confirmation.value,
        "summary": result.summary,
    }

    if result.confirmation is Confirmation.CONFIRMED:
        stream.emit(
            "cell.confirmed",
            **common,
            recovered_symbol=result.recovered_symbol,
            approved_symbol=result.approved_symbol,
            hgnc_id=result.hgnc_id,
            alternatives=list(result.alternatives),
        )
        return

    if result.confirmation is Confirmation.UNRECOVERABLE:
        stream.emit(
            "cell.declined",
            **common,
            candidates_tried=[],
            registry="local",
            latency_ms=0,
        )
        return

    stream.emit(
        "cell.declined",
        **common,
        candidates_tried=list(finding.candidates),
        receipt=receipt,
    )


def run_audit(
    workbook: Path | str,
    fetch: Fetch,
    emit: Emit,
    *,
    clock: Clock = time.perf_counter_ns,
    audit_id: str,
    cancelled: threading.Event | None = None,
) -> None:
    """Audits a workbook live, emitting one event for every observable step.

    Args:
        workbook: The spreadsheet to read.
        fetch: The HGNC transport, returning an `(http_status, body)` pair.
        emit: Receives each event as it happens.
        clock: A monotonic clock, in nanoseconds.
        audit_id: Identifies this audit to the client.
        cancelled: Set when nobody is listening, so the registry stops being
            asked questions whose answers no one will read.

    Raises:
        Exception: Whatever the workbook reader or the transport raised, after
            announcing that the audit stopped early.
    """
    path = Path(workbook)
    stream = _Stream(emit, clock)
    stream.emit(
        "audit.started",
        audit_id=audit_id,
        mode="live",
        source={"kind": "workbook", "name": path.name},
    )

    try:
        # Reading the workbook is the dominant cost, so the sheets are only
        # consulted when nothing was found, to tell a clean sheet from an
        # unscanned one.
        findings = scan_workbook(path)
        if not findings and not sheets_with_gene_columns(path):
            stream.emit("audit.nothing_checked", reason=NOTHING_CHECKED)
            stream.emit("audit.finished", checked=False, flagged=0, concluded=0)
            return

        transport = _InstrumentedHgnc(fetch, stream, clock)
        oracle = HgncOracle(fetch=transport)

        concluded = 0
        for finding in findings:
            if cancelled is not None and cancelled.is_set():
                return
            transport.coordinate = finding.coordinate
            stream.emit(
                "cell.read",
                sheet=finding.sheet,
                coordinate=finding.coordinate,
                raw=finding.raw,
                evidence=finding.evidence.value,
                is_date=finding.evidence is Evidence.DATE_CELL,
            )
            try:
                result = confirm_finding(finding, oracle)
            except RegistryDidNotAnswer:
                continue
            _emit_verdict(stream, finding, result, transport.receipt_for(finding.candidates))
            concluded += 1

        stream.emit("audit.finished", checked=True, flagged=len(findings), concluded=concluded)
    except Exception:
        stream.emit("audit.interrupted", reason=INTERRUPTED)
        raise


def run_corpus_audit(
    paper: Paper,
    extract: Extract,
    cells: ResolveCellLine,
    rrids: ResolveRrid,
    emit: Emit,
    *,
    clock: Clock = time.perf_counter_ns,
    audit_id: str,
    cancelled: threading.Event | None = None,
) -> None:
    """Scans one paper live: Claude names the entities, the registries judge them.

    Claude reads the Methods prose and reports the cell-line and RRID names it
    finds, which is a language task. Each name is then adjudicated against its
    naming authority, which alone decides whether the entity is real. Every
    observable step becomes one event.

    Args:
        paper: The manuscript whose Methods prose is read.
        extract: Reads the prose into the entities it names.
        cells: Resolves a cell-line name against Cellosaurus.
        rrids: Resolves an identifier against SciCrunch.
        emit: Receives each event as it happens.
        clock: A monotonic clock, in nanoseconds.
        audit_id: Identifies this scan to the client.
        cancelled: Set when nobody is listening, so a registry stops being asked
            questions whose answers no one will read.

    Raises:
        Exception: Whatever a resolver raised, after announcing that the scan
            stopped early. A refused extraction is a terminal result, not a raise.
    """
    stream = _Stream(emit, clock)
    stream.emit(
        "corpus.started",
        audit_id=audit_id,
        mode="live",
        source={"kind": "methods", "paper_id": paper.paper_id},
    )

    try:
        extraction = extract(paper)
        stream.emit(
            "extraction.finished",
            cell_lines=len(extraction.cell_lines),
            rrids=len(extraction.rrids),
            input_tokens=extraction.input_tokens,
            output_tokens=extraction.output_tokens,
        )

        cell_lines_checked = 0
        problematic = 0
        for name in extraction.cell_lines:
            if cancelled is not None and cancelled.is_set():
                return
            stream.emit("entity.read", kind="cell_line", name=name)
            stream.emit("registry.attempt", registry="cellosaurus", name=name)
            try:
                cell_verdict = cells(name)
            except RegistryUnavailableError:
                stream.emit(
                    "registry.unreachable",
                    registry="cellosaurus",
                    name=name,
                    failure="no_answer",
                )
                continue
            cell_lines_checked += 1
            is_problematic = cell_verdict.status is CellLineStatus.PROBLEMATIC
            problematic += is_problematic
            stream.emit(
                "entity.verdict",
                kind="cell_line",
                name=cell_verdict.query,
                registry="cellosaurus",
                status=cell_verdict.status.value,
                accession=cell_verdict.accession,
                note=cell_verdict.note,
                level="REVIEW" if is_problematic else "PASS",
            )

        rrids_checked = 0
        unregistered = 0
        for identifier in extraction.rrids:
            if cancelled is not None and cancelled.is_set():
                return
            stream.emit("entity.read", kind="rrid", name=identifier)
            stream.emit("registry.attempt", registry="scicrunch", name=identifier)
            try:
                rrid_verdict = rrids(identifier)
            except RegistryUnavailableError:
                stream.emit(
                    "registry.unreachable",
                    registry="scicrunch",
                    name=identifier,
                    failure="no_answer",
                )
                continue
            rrids_checked += 1
            unregistered += rrid_verdict.status is RridStatus.UNREGISTERED
            stream.emit(
                "entity.verdict",
                kind="rrid",
                name=rrid_verdict.query,
                registry="scicrunch",
                status=rrid_verdict.status.value,
                rrid=rrid_verdict.rrid,
                level="PASS" if rrid_verdict.status is RridStatus.REGISTERED else "REVIEW",
            )

        stream.emit(
            "corpus.finished",
            cell_lines_checked=cell_lines_checked,
            problematic=problematic,
            rrids_checked=rrids_checked,
            unregistered=unregistered,
        )
    except ExtractionError:
        stream.emit("corpus.extraction_failed", reason=EXTRACTION_FAILED)
        return
    except Exception:
        stream.emit("corpus.interrupted", reason=INTERRUPTED)
        raise


def _stream_events(run: Callable[[Emit, threading.Event], None]) -> Iterator[Event]:
    """Drains a synchronous audit's events off a worker thread as they land.

    The oracles block on a synchronous client, so the audit runs on a worker
    thread and this generator yields its events the moment they arrive. Running
    the audit inline would deliver the whole stream at once, and every measured
    latency would then be a number the client had no way to observe.

    Args:
        run: Runs the audit to completion, given a sink for its events and the
            flag that is set when the reader has abandoned the stream.

    Yields:
        Each event, in the order the audit produced it.
    """
    events: queue.Queue[Any] = queue.Queue()
    finished = object()
    failures: list[BaseException] = []
    cancelled = threading.Event()

    def worker() -> None:
        try:
            run(events.put, cancelled)
        except BaseException as failure:
            failures.append(failure)
        finally:
            events.put(finished)

    threading.Thread(target=worker, daemon=True).start()

    try:
        while True:
            event = events.get()
            if event is finished:
                if failures:
                    raise failures[0]
                return
            yield event
    finally:
        cancelled.set()


def audit_stream(
    workbook: Path | str,
    fetch: Fetch,
    *,
    audit_id: str,
) -> Iterator[Event]:
    """Yields each audit event the moment it happens.

    Args:
        workbook: The spreadsheet to read.
        fetch: The HGNC transport.
        audit_id: Identifies this audit to the client.

    Returns:
        An iterator over each event, in the order the audit produced it.
    """
    return _stream_events(
        lambda emit, cancelled: run_audit(
            workbook, fetch, emit, audit_id=audit_id, cancelled=cancelled
        )
    )


def corpus_stream(
    paper: Paper,
    extract: Extract,
    cells: ResolveCellLine,
    rrids: ResolveRrid,
    *,
    audit_id: str,
) -> Iterator[Event]:
    """Yields each corpus-scan event the moment it happens.

    Args:
        paper: The manuscript whose Methods prose is read.
        extract: Reads the prose into the entities it names.
        cells: Resolves a cell-line name against Cellosaurus.
        rrids: Resolves an identifier against SciCrunch.
        audit_id: Identifies this scan to the client.

    Returns:
        An iterator over each event, in the order the scan produced it.
    """
    return _stream_events(
        lambda emit, cancelled: run_corpus_audit(
            paper, extract, cells, rrids, emit, audit_id=audit_id, cancelled=cancelled
        )
    )


def live_fetch(client: httpx.Client) -> Fetch:
    """Binds an HGNC transport to one long-lived client.

    A status outside the 2xx range is not an answer about biology, so it is
    raised and reported as a registry that never answered.

    Args:
        client: The client every lookup in this process shares.

    Returns:
        A transport returning the `(http_status, body)` pair of one lookup.
    """

    def fetch(path: str) -> tuple[int, dict[str, Any]]:
        response = client.get(f"/{path}")
        response.raise_for_status()
        return response.status_code, response.json()

    return fetch


def live_extract() -> Extract:
    """Binds the entity extractor to one Anthropic client for the process.

    The `anthropic` package is imported here rather than at module load, so a
    caller that injects its own extractor never needs the SDK or an API key.

    Returns:
        An extractor that reads `ANTHROPIC_API_KEY` from the environment.
    """
    import anthropic

    client = anthropic.Anthropic()
    return lambda paper: extract_via_api(paper, client=client)


class CorpusRequest(BaseModel):
    """The body a client posts to scan one paper's Methods prose.

    Attributes:
        text: The Methods prose to read entities from.
        paper_id: A stable identifier for the report. Assigned when omitted.
    """

    text: str
    paper_id: str | None = None


def create_app(
    *,
    workbook: Path | str = DEFAULT_WORKBOOK,
    fetch: Fetch | None = None,
    extract: Extract | None = None,
    cells: ResolveCellLine | None = None,
    rrids: ResolveRrid | None = None,
) -> FastAPI:
    """Builds the application that streams an audit or a corpus scan.

    Args:
        workbook: The spreadsheet every audit reads.
        fetch: An HGNC transport. When omitted, one client is built per process.
        extract: Reads a paper's prose into named entities. When omitted, one
            Anthropic client is built per process and reads `ANTHROPIC_API_KEY`.
        cells: Resolves a cell-line name. Defaults to the live Cellosaurus oracle.
        rrids: Resolves an identifier. Defaults to the live SciCrunch oracle.

    Returns:
        The configured application.
    """

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        client = (
            None
            if fetch is not None
            else httpx.Client(
                base_url=HGNC_BASE_URL,
                headers={"Accept": "application/json"},
                timeout=REGISTRY_TIMEOUT_SECONDS,
            )
        )
        app.state.client = client
        app.state.fetch = fetch if fetch is not None else live_fetch(client)
        app.state.cells = cells if cells is not None else live_cellosaurus().resolve
        app.state.rrids = rrids if rrids is not None else live_scicrunch().resolve
        app.state.extract = extract if extract is not None else live_extract()
        try:
            yield
        finally:
            if client is not None:
                client.close()

    app = FastAPI(title="INTEGRITY", lifespan=lifespan)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        """Serves a static landing page that points to the live endpoints."""
        return LANDING_HTML

    @app.get("/api/audit")
    def audit(request: Request) -> EventSourceResponse:
        """Streams one audit of the configured workbook."""
        stream = audit_stream(workbook, request.app.state.fetch, audit_id=str(uuid.uuid4()))
        return EventSourceResponse({"data": json.dumps(event)} for event in stream)

    @app.post("/api/corpus")
    def corpus(request: Request, body: CorpusRequest) -> EventSourceResponse:
        """Streams one scan of a paper's Methods prose."""
        paper = Paper(paper_id=body.paper_id or str(uuid.uuid4()), text=body.text)
        stream = corpus_stream(
            paper,
            request.app.state.extract,
            request.app.state.cells,
            request.app.state.rrids,
            audit_id=str(uuid.uuid4()),
        )
        return EventSourceResponse({"data": json.dumps(event)} for event in stream)

    return app


app = create_app()
