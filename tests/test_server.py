"""Tests for the HTTP layer that streams an audit as Server-Sent Events."""

import datetime
import inspect
import json
import threading

import httpx
import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.server import (
    DEFAULT_WORKBOOK,
    HGNC_BASE_URL,
    audit_stream,
    corpus_stream,
    create_app,
    live_fetch,
    run_audit,
    run_corpus_audit,
)
from integrity.corpus import Extraction, ExtractionError, Paper
from integrity.models import (
    CellLineStatus,
    CellLineVerdict,
    RegistryUnavailableError,
    RridStatus,
    RridVerdict,
)

QUOTING_EVENTS = {"cell.read", "registry.hit", "registry.miss"}


def _docs(*docs):
    """Builds an HGNC-shaped response body.

    Args:
        *docs: The documents the registry claims to hold.

    Returns:
        A body shaped like a real `rest.genenames.org` reply.
    """
    return {"response": {"numFound": len(docs), "docs": list(docs)}}


_HGNC_ROUTES = {
    "fetch/prev_symbol/SEPT2": _docs({"symbol": "SEPTIN2", "hgnc_id": "HGNC:7729"}),
    "fetch/symbol/SEPTIN2": _docs({"symbol": "SEPTIN2", "hgnc_id": "HGNC:7729"}),
    "fetch/prev_symbol/MARCH1": _docs({"symbol": "MARCHF1", "hgnc_id": "HGNC:26077"}),
    "fetch/symbol/MARCHF1": _docs({"symbol": "MARCHF1", "hgnc_id": "HGNC:26077"}),
    "fetch/prev_symbol/MARC1": _docs({"symbol": "MTARC1", "hgnc_id": "HGNC:26189"}),
    "fetch/symbol/MTARC1": _docs({"symbol": "MTARC1", "hgnc_id": "HGNC:26189"}),
}


class _Clock:
    """A monotonic clock that advances a fixed step on every reading."""

    def __init__(self, step_ms: int) -> None:
        self._step_ns = step_ms * 1_000_000
        self._now_ns = 0

    def __call__(self) -> int:
        reading = self._now_ns
        self._now_ns += self._step_ns
        return reading


def _status_failure(code=500):
    """Builds the failure httpx raises when a registry answers out of range."""
    request = httpx.Request("GET", "https://rest.genenames.org/fetch/symbol/JUL25")
    response = httpx.Response(code, request=request)
    return httpx.HTTPStatusError("the registry failed", request=request, response=response)


def _fetch(routes=None, *, timeout_on=(), fail_on=None, malformed_on=()):
    """Builds a transport backed by a fixed routing table.

    Args:
        routes: Extra path to body mappings layered over the HGNC defaults.
        timeout_on: Paths for which the registry never answers.
        fail_on: Paths mapped to the failure raised instead of a reply.
        malformed_on: Paths that answer with a body of an unexpected shape.

    Returns:
        A `(fetch, calls)` pair, where `calls` records every requested path.
    """
    table = {**_HGNC_ROUTES, **(routes or {})}
    failures = fail_on or {}
    calls = []

    def fetch(path):
        calls.append(path)
        if path in timeout_on:
            raise httpx.ReadTimeout("the registry did not answer")
        if path in failures:
            raise failures[path]
        if path in malformed_on:
            return 200, {"unexpected": "shape"}
        return 200, table.get(path, _docs())

    return fetch, calls


@pytest.fixture
def workbook(tmp_path):
    """Writes the four epistemic states into a real xlsx file."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "TableS1"
    sheet["A1"] = "Gene symbol"
    sheet["A2"] = "TP53"
    sheet["A3"] = datetime.datetime(2026, 9, 2)
    sheet["A4"] = datetime.datetime(2026, 7, 25)
    sheet["A5"] = datetime.datetime(2026, 3, 1)
    sheet["A6"] = 2.310009e19
    path = tmp_path / "TableS1.xlsx"
    book.save(path)
    return path


def _sheet_of_dates(tmp_path, cells):
    """Writes a gene column holding the given coordinate to value mapping."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "S"
    sheet["A1"] = "Gene symbol"
    for coordinate, value in cells.items():
        sheet[coordinate] = value
    path = tmp_path / "dates.xlsx"
    book.save(path)
    return path


def _events(workbook, fetch, *, step_ms=0):
    """Runs an audit to completion and returns every event it emitted."""
    collected = []
    run_audit(workbook, fetch, collected.append, clock=_Clock(step_ms), audit_id="test-audit")
    return collected


def _terminal(events, coordinate):
    """Returns the single terminal verdict event for one cell."""
    verdicts = [
        event
        for event in events
        if event["type"] in {"cell.confirmed", "cell.declined"}
        and event["coordinate"] == coordinate
    ]
    assert len(verdicts) == 1, f"{coordinate} produced {len(verdicts)} verdicts"
    return verdicts[0]


def test_the_packaged_default_workbook_is_not_disguised_as_real_data():
    """The shipped default workbook is synthetic and must say so by its name.

    The audit exists to catch fabricated cells presented as published data, so
    its own demo file must never borrow the filename of a real supplementary
    table. A viewer reads `source.name` from the stream and is entitled to know
    the sample is synthetic.
    """
    assert DEFAULT_WORKBOOK.exists(), "the default workbook must ship with the app"

    impersonations = {"tables1.xlsx", "13059_2016_1044_moesm1_esm.xlsx"}
    assert DEFAULT_WORKBOOK.name.lower() not in impersonations

    signals = ("demo", "sample", "synthetic")
    assert any(word in DEFAULT_WORKBOOK.stem.lower() for word in signals), (
        "the default workbook name must read as a synthetic sample"
    )


def test_the_audit_announces_itself_before_reading_any_cell(workbook):
    fetch, _ = _fetch()

    events = _events(workbook, fetch)

    assert events[0]["type"] == "audit.started"
    assert events[0]["seq"] == 0
    assert events[0]["t_ms"] == 0
    assert events[0]["mode"] == "live"
    assert events[0]["source"] == {"kind": "workbook", "name": "TableS1.xlsx"}


def test_a_numeric_cell_reaches_its_verdict_without_touching_a_registry(workbook):
    fetch, _ = _fetch()

    events = _events(workbook, fetch)

    spoke_to_a_registry = [
        event
        for event in events
        if event["type"].startswith("registry.") and event.get("coordinate") == "A6"
    ]
    assert spoke_to_a_registry == []

    verdict = _terminal(events, "A6")
    assert verdict["type"] == "cell.declined"
    assert verdict["confirmation"] == "unrecoverable"
    assert verdict["registry"] == "local"
    assert verdict["latency_ms"] == 0


def test_latency_is_reported_as_measured_and_never_floored(workbook):
    fetch, _ = _fetch()

    events = _events(workbook, fetch, step_ms=30)

    measured = [
        event["latency_ms"]
        for event in events
        if event["type"] in {"registry.hit", "registry.miss"}
    ]
    assert measured, "the audit made no registry observations"
    assert set(measured) == {30}


def test_a_registry_that_never_answered_leaves_no_lacuna_and_no_receipt(workbook):
    fetch, _ = _fetch(timeout_on={"fetch/symbol/JUL25"})

    events = _events(workbook, fetch, step_ms=10)

    unreachable = [event for event in events if event["type"] == "registry.unreachable"]
    assert [event["token"] for event in unreachable] == ["JUL25"]
    assert unreachable[0]["registry"] == "hgnc"
    assert unreachable[0]["failure"] == "timeout"
    assert unreachable[0]["after_ms"] == 10

    silent = [
        event
        for event in events
        if event["type"] in {"cell.confirmed", "cell.declined"} and event["coordinate"] == "A4"
    ]
    assert silent == [], "a registry that never answered must not produce a verdict"

    about_a4 = json.dumps([e for e in events if e.get("coordinate") == "A4"])
    assert "receipt" not in about_a4
    assert "Flag for human review" not in about_a4


def test_one_silent_registry_does_not_abandon_the_remaining_cells(workbook):
    fetch, _ = _fetch(timeout_on={"fetch/symbol/JUL25"})

    events = _events(workbook, fetch)

    assert _terminal(events, "A3")["type"] == "cell.confirmed"
    assert _terminal(events, "A6")["type"] == "cell.declined"
    assert events[-1]["type"] == "audit.finished"


def test_a_registry_that_answered_nothing_leaves_a_receipt(workbook):
    fetch, _ = _fetch()

    events = _events(workbook, fetch, step_ms=7)

    verdict = _terminal(events, "A4")
    assert verdict["type"] == "cell.declined"
    assert verdict["confirmation"] == "inconclusive"
    assert verdict["candidates_tried"] == ["JUL25"]
    assert verdict["receipt"] == {
        "registry": "hgnc",
        "http_status": 200,
        "num_found": 0,
        "latency_ms": 7,
    }


def test_a_confirmed_cell_carries_the_summary_that_asdict_would_drop(workbook):
    fetch, _ = _fetch()

    events = _events(workbook, fetch)

    verdict = _terminal(events, "A3")
    assert verdict["type"] == "cell.confirmed"
    assert verdict["recovered_symbol"] == "SEPT2"
    assert verdict["approved_symbol"] == "SEPTIN2"
    assert verdict["hgnc_id"] == "HGNC:7729"
    assert verdict["summary"].endswith("Flag for human review.")


def test_real_ambiguity_is_disclosed_with_both_witnesses(workbook):
    fetch, _ = _fetch()

    events = _events(workbook, fetch)

    verdict = _terminal(events, "A5")
    assert verdict["recovered_symbol"] == "MARCH1"
    assert verdict["approved_symbol"] == "MARCHF1"
    assert verdict["alternatives"] == ["MARC1"]


def test_every_flagged_cell_is_announced_before_it_is_looked_up(workbook):
    fetch, _ = _fetch()

    events = _events(workbook, fetch)

    reads = [event for event in events if event["type"] == "cell.read"]
    assert [event["coordinate"] for event in reads] == ["A3", "A4", "A5", "A6"]

    by_coordinate = {event["coordinate"]: event for event in reads}
    assert by_coordinate["A3"]["is_date"] is True
    assert by_coordinate["A6"]["is_date"] is False
    assert by_coordinate["A6"]["evidence"] == "numeric_coercion"

    first_lookup = min(
        index
        for index, event in enumerate(events)
        if event["type"] == "registry.attempt" and event["coordinate"] == "A3"
    )
    assert events.index(by_coordinate["A3"]) < first_lookup


def test_the_audit_reports_what_it_actually_examined(workbook):
    fetch, _ = _fetch()

    events = _events(workbook, fetch)

    assert events[-1]["type"] == "audit.finished"
    assert events[-1]["checked"] is True
    assert events[-1]["flagged"] == 4


def test_a_gene_column_with_nothing_wrong_is_reported_as_checked(tmp_path):
    """A clean sheet and an unscanned sheet must never look the same."""
    fetch, calls = _fetch()
    path = _sheet_of_dates(tmp_path, {"A2": "TP53", "A3": "BRCA1"})

    events = _events(path, fetch)

    types = [event["type"] for event in events]
    assert "audit.nothing_checked" not in types
    assert not any(name.startswith("cell.") for name in types)
    assert calls == [], "a clean sheet asks the registry nothing"
    assert events[-1]["type"] == "audit.finished"
    assert events[-1]["checked"] is True
    assert events[-1]["flagged"] == 0


def test_a_workbook_with_no_gene_column_is_never_reported_as_clean(tmp_path):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Clinical"
    sheet["A1"] = "Patient"
    sheet["A2"] = "P01"
    path = tmp_path / "no_genes.xlsx"
    book.save(path)
    fetch, _ = _fetch()

    events = _events(path, fetch)

    types = [event["type"] for event in events]
    assert "audit.nothing_checked" in types
    assert not any(name.startswith("cell.") for name in types)
    assert events[-1]["type"] == "audit.finished"
    assert events[-1]["checked"] is False
    assert events[-1]["flagged"] == 0


def test_a_receipt_is_only_ever_proof_that_the_registry_knew_nothing(tmp_path):
    """An ambiguous answer is an answer, so it must never become proof of absence."""
    ambiguous = _docs(
        {"symbol": "AAA", "hgnc_id": "HGNC:1"},
        {"symbol": "BBB", "hgnc_id": "HGNC:2"},
    )
    fetch, _ = _fetch({"fetch/alias_symbol/JUL25": ambiguous})
    path = _sheet_of_dates(tmp_path, {"A2": datetime.datetime(2026, 7, 25)})

    events = _events(path, fetch)

    verdict = _terminal(events, "A2")
    assert verdict["confirmation"] == "inconclusive"
    assert verdict["receipt"] is None, (
        "the registry answered with two documents, so it did not know nothing"
    )


def test_a_repeated_token_keeps_the_receipt_the_registry_already_gave(tmp_path):
    """The oracle memoises, but a cached answer is still an answer that was given."""
    fetch, calls = _fetch()
    path = _sheet_of_dates(
        tmp_path,
        {"A2": datetime.datetime(2026, 7, 25), "A3": datetime.datetime(2026, 7, 25)},
    )

    events = _events(path, fetch, step_ms=5)

    assert calls, "the first cell must actually ask the registry"
    for coordinate in ("A2", "A3"):
        verdict = _terminal(events, coordinate)
        assert verdict["confirmation"] == "inconclusive"
        assert verdict["receipt"] == {
            "registry": "hgnc",
            "http_status": 200,
            "num_found": 0,
            "latency_ms": 5,
        }, f"{coordinate} lost the receipt to the oracle cache"


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (httpx.ReadTimeout("no answer"), "timeout"),
        (httpx.ConnectError("refused"), "no_response"),
        (_status_failure(500), "http_500"),
    ],
)
def test_a_registry_failure_is_never_named_with_a_forbidden_word(tmp_path, failure, expected):
    fetch, _ = _fetch(fail_on={"fetch/symbol/JUL25": failure})
    path = _sheet_of_dates(tmp_path, {"A2": datetime.datetime(2026, 7, 25)})

    events = _events(path, fetch)

    unreachable = [event for event in events if event["type"] == "registry.unreachable"]
    assert len(unreachable) == 1
    assert unreachable[0]["failure"] == expected

    text = json.dumps(unreachable[0]).upper()
    assert "ERROR" not in text
    assert "FRAUD" not in text


def test_an_unreadable_answer_is_a_registry_that_never_answered(tmp_path):
    fetch, _ = _fetch(malformed_on={"fetch/symbol/JUL25"})
    path = _sheet_of_dates(tmp_path, {"A2": datetime.datetime(2026, 7, 25)})

    events = _events(path, fetch)

    unreachable = [event for event in events if event["type"] == "registry.unreachable"]
    assert [event["failure"] for event in unreachable] == ["unreadable_answer"]

    verdicts = [event for event in events if event["type"].startswith("cell.declined")]
    assert verdicts == [], "an unreadable answer must not become a lacuna"
    assert events[-1]["type"] == "audit.finished"


def test_the_audit_distinguishes_what_it_flagged_from_what_it_concluded(workbook):
    fetch, _ = _fetch(timeout_on={"fetch/symbol/JUL25"})

    events = _events(workbook, fetch)

    assert events[-1]["type"] == "audit.finished"
    assert events[-1]["flagged"] == 4
    assert events[-1]["concluded"] == 3, "a cell whose registry went silent was never concluded"


def test_an_audit_that_stops_early_says_so_instead_of_going_quiet(tmp_path):
    def fetch(path):
        raise ValueError("the workbook reader broke")

    path = _sheet_of_dates(tmp_path, {"A2": datetime.datetime(2026, 7, 25)})
    collected = []

    with pytest.raises(ValueError):
        run_audit(path, fetch, collected.append, clock=_Clock(0), audit_id="test-audit")

    assert collected[-1]["type"] == "audit.interrupted"
    assert not any(event["type"] == "audit.finished" for event in collected)


def test_live_fetch_returns_the_status_and_the_body(tmp_path):
    def handler(request):
        assert request.url.path == "/fetch/symbol/TP53"
        return httpx.Response(200, json=_docs({"symbol": "TP53"}))

    with httpx.Client(base_url=HGNC_BASE_URL, transport=httpx.MockTransport(handler)) as client:
        status, body = live_fetch(client)("fetch/symbol/TP53")

    assert status == 200
    assert body["response"]["docs"][0]["symbol"] == "TP53"


def test_live_fetch_treats_a_server_failure_as_no_answer_at_all():
    def handler(request):
        return httpx.Response(500, text="upstream is down")

    with httpx.Client(base_url=HGNC_BASE_URL, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPError):
            live_fetch(client)("fetch/symbol/TP53")


def test_the_audit_endpoint_is_synchronous_so_it_never_stalls_the_event_loop(workbook):
    fetch, _ = _fetch()

    app = create_app(workbook=workbook, fetch=fetch)

    route = next(route for route in app.routes if getattr(route, "path", None) == "/api/audit")
    assert not inspect.iscoroutinefunction(route.endpoint), (
        "the oracles block on a synchronous httpx client, so the endpoint must be `def`"
    )


def test_the_audit_endpoint_streams_the_whole_audit(workbook):
    fetch, _ = _fetch()
    app = create_app(workbook=workbook, fetch=fetch)

    with TestClient(app) as client:
        response = client.get("/api/audit")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = [
            json.loads(line.removeprefix("data: "))
            for line in response.text.splitlines()
            if line.startswith("data: ")
        ]

    assert events[0]["type"] == "audit.started"
    assert events[-1]["type"] == "audit.finished"
    assert [event["seq"] for event in events] == list(range(len(events)))

    verdicts = [event["type"] for event in events if event["type"].startswith("cell.")]
    assert verdicts.count("cell.confirmed") == 2
    assert verdicts.count("cell.declined") == 2


def test_the_server_builds_one_registry_client_for_the_whole_process(workbook):
    app = create_app(workbook=workbook)

    with TestClient(app) as client:
        registry_client = client.app.state.client
        assert isinstance(registry_client, httpx.Client)
        assert client.app.state.client is registry_client

    assert registry_client.is_closed, "the process must not leak its registry client"


def test_the_root_page_describes_the_tool_and_links_the_endpoints(workbook):
    app = create_app(workbook=workbook)

    with TestClient(app) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    body = response.text
    assert "INTEGRITY" in body
    assert "/api/audit" in body
    assert "github.com/javierdejesusda/integrity" in body


def test_the_audit_stops_asking_questions_once_nobody_is_listening(workbook):
    fetch, calls = _fetch()
    cancelled = threading.Event()
    cancelled.set()
    collected = []

    run_audit(
        workbook,
        fetch,
        collected.append,
        clock=_Clock(0),
        audit_id="test-audit",
        cancelled=cancelled,
    )

    assert calls == [], "a cancelled audit must not consult the registry"
    assert [event["type"] for event in collected] == ["audit.started"]


def test_abandoning_the_stream_leaves_no_audit_running(workbook):
    fetch, _ = _fetch()

    stream = audit_stream(workbook, fetch, audit_id="test-audit")
    assert next(stream)["type"] == "audit.started"
    stream.close()

    for thread in threading.enumerate():
        assert "run_audit" not in thread.name


def test_quoted_material_is_confined_to_the_events_that_quote(workbook):
    """Third-party text is exempt from the accusation rule only where it is a quotation."""
    fetch, _ = _fetch()

    events = _events(workbook, fetch)

    own_voice = [event for event in events if event["type"] not in QUOTING_EVENTS]
    assert own_voice, "the audit said nothing in its own voice"
    for event in own_voice:
        assert "raw" not in event, f"{event['type']} carries unquoted third-party text"


@pytest.mark.parametrize("timeout_on", [(), {"fetch/symbol/JUL25"}])
def test_no_event_ever_accuses_the_author(workbook, timeout_on):
    fetch, _ = _fetch(timeout_on=timeout_on)

    events = _events(workbook, fetch)

    for event in events:
        spoken = {key: value for key, value in event.items() if key != "raw"}
        text = json.dumps(spoken).upper()
        assert "ERROR" not in text, event["type"]
        assert "FRAUD" not in text, event["type"]

    levels = {event["level"] for event in events if "level" in event}
    assert levels <= {"PASS", "REVIEW"}


def _extract_fixed(cell_lines=(), rrids=(), input_tokens=100, output_tokens=10):
    """An extractor that always reports the same entities, never touching Claude."""

    def extract(_paper):
        return Extraction(
            cell_lines=tuple(cell_lines),
            rrids=tuple(rrids),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

    return extract


def _cell_resolver(problematic=(), unavailable=()):
    """A Cellosaurus resolver backed by fixed name sets."""

    def resolve(name):
        if name in unavailable:
            raise RegistryUnavailableError("cellosaurus is unreachable")
        if name in problematic:
            return CellLineVerdict(
                query=name,
                status=CellLineStatus.PROBLEMATIC,
                accession="CVCL_0000",
                note="This line is known to be misidentified.",
            )
        return CellLineVerdict(query=name, status=CellLineStatus.OK, accession="CVCL_0001")

    return resolve


def _rrid_resolver(unregistered=(), unavailable=()):
    """A SciCrunch resolver backed by fixed identifier sets."""

    def resolve(identifier):
        if identifier in unavailable:
            raise RegistryUnavailableError("scicrunch is unreachable")
        bare = identifier.removeprefix("RRID:")
        status = RridStatus.UNREGISTERED if identifier in unregistered else RridStatus.REGISTERED
        return RridVerdict(query=identifier, status=status, rrid=bare)

    return resolve


def _corpus_events(paper, extract, cells, rrids, *, step_ms=0):
    """Runs a corpus scan to completion and returns every event it emitted."""
    collected = []
    run_corpus_audit(
        paper, extract, cells, rrids, collected.append, clock=_Clock(step_ms), audit_id="test-corpus"
    )
    return collected


def test_the_corpus_scan_announces_itself_then_reports_the_extraction():
    paper = Paper(paper_id="p1", text="We used HeLa cells (RRID:AB_123).")
    extract = _extract_fixed(("HeLa",), ("RRID:AB_123",), input_tokens=200, output_tokens=20)

    events = _corpus_events(paper, extract, _cell_resolver(), _rrid_resolver())

    assert events[0]["type"] == "corpus.started"
    assert events[0]["seq"] == 0
    assert events[0]["source"] == {"kind": "methods", "paper_id": "p1"}

    extraction = next(event for event in events if event["type"] == "extraction.finished")
    assert extraction["cell_lines"] == 1
    assert extraction["rrids"] == 1
    assert extraction["input_tokens"] == 200
    assert extraction["output_tokens"] == 20


def test_each_named_entity_is_resolved_against_its_registry():
    paper = Paper(paper_id="p1", text="Methods prose.")
    extract = _extract_fixed(("HeLa", "NotACell"), ("RRID:AB_1", "RRID:AB_2"))
    cells = _cell_resolver(problematic=("HeLa",))
    rrids = _rrid_resolver(unregistered=("RRID:AB_2",))

    events = _corpus_events(paper, extract, cells, rrids)

    verdicts = {
        (event["kind"], event["name"]): event
        for event in events
        if event["type"] == "entity.verdict"
    }
    assert verdicts[("cell_line", "HeLa")]["status"] == "problematic"
    assert verdicts[("cell_line", "HeLa")]["level"] == "REVIEW"
    assert verdicts[("cell_line", "NotACell")]["level"] == "PASS"
    assert verdicts[("rrid", "RRID:AB_2")]["status"] == "unregistered"
    assert verdicts[("rrid", "RRID:AB_2")]["level"] == "REVIEW"
    assert verdicts[("rrid", "RRID:AB_1")]["level"] == "PASS"

    finished = events[-1]
    assert finished["type"] == "corpus.finished"
    assert finished["problematic"] == 1
    assert finished["unregistered"] == 1
    assert finished["cell_lines_checked"] == 2
    assert finished["rrids_checked"] == 2


def test_an_unreachable_registry_leaves_no_verdict_and_is_not_counted_as_checked():
    paper = Paper(paper_id="p1", text="Methods prose.")
    extract = _extract_fixed(("HeLa",), ())
    cells = _cell_resolver(unavailable=("HeLa",))

    events = _corpus_events(paper, extract, cells, _rrid_resolver())

    unreachable = [event for event in events if event["type"] == "registry.unreachable"]
    assert [event["name"] for event in unreachable] == ["HeLa"]
    assert unreachable[0]["registry"] == "cellosaurus"
    assert not any(event["type"] == "entity.verdict" for event in events)
    assert events[-1]["type"] == "corpus.finished"
    assert events[-1]["cell_lines_checked"] == 0


def test_a_refused_extraction_ends_the_scan_without_consulting_a_registry():
    paper = Paper(paper_id="p1", text="Methods prose.")

    def extract(_paper):
        raise ExtractionError("the model declined")

    consulted = []

    def cells(name):
        consulted.append(name)
        return CellLineVerdict(query=name, status=CellLineStatus.OK)

    events = _corpus_events(paper, extract, cells, _rrid_resolver())

    assert events[-1]["type"] == "corpus.extraction_failed"
    assert not any(event["type"] == "corpus.finished" for event in events)
    assert consulted == [], "a scan that could not read the paper must ask no registry"


def test_the_corpus_scan_stops_asking_questions_once_nobody_is_listening():
    paper = Paper(paper_id="p1", text="Methods prose.")
    extract = _extract_fixed(("HeLa",), ())
    consulted = []

    def cells(name):
        consulted.append(name)
        return CellLineVerdict(query=name, status=CellLineStatus.OK)

    cancelled = threading.Event()
    cancelled.set()
    collected = []
    run_corpus_audit(
        paper, extract, cells, _rrid_resolver(), collected.append,
        clock=_Clock(0), audit_id="test-corpus", cancelled=cancelled,
    )

    assert consulted == [], "a cancelled scan must not consult the registry"
    assert not any(event["type"] == "entity.verdict" for event in collected)


def test_the_corpus_endpoint_is_synchronous_so_it_never_stalls_the_event_loop():
    app = create_app(extract=_extract_fixed(), cells=_cell_resolver(), rrids=_rrid_resolver())

    route = next(route for route in app.routes if getattr(route, "path", None) == "/api/corpus")
    assert not inspect.iscoroutinefunction(route.endpoint), (
        "the resolvers block on synchronous clients, so the endpoint must be `def`"
    )


def test_the_corpus_endpoint_streams_the_whole_scan():
    app = create_app(
        extract=_extract_fixed(("HeLa",), ("RRID:AB_2",)),
        cells=_cell_resolver(problematic=("HeLa",)),
        rrids=_rrid_resolver(unregistered=("RRID:AB_2",)),
    )

    with TestClient(app) as client:
        response = client.post("/api/corpus", json={"text": "We used HeLa (RRID:AB_2)."})

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = [
            json.loads(line.removeprefix("data: "))
            for line in response.text.splitlines()
            if line.startswith("data: ")
        ]

    assert events[0]["type"] == "corpus.started"
    assert events[-1]["type"] == "corpus.finished"
    assert [event["seq"] for event in events] == list(range(len(events)))
    assert events[-1]["problematic"] == 1
    assert events[-1]["unregistered"] == 1


def test_abandoning_the_corpus_stream_leaves_no_scan_running():
    extract = _extract_fixed(("HeLa",), ("RRID:AB_1",))

    stream = corpus_stream(
        Paper(paper_id="p1", text="Methods prose."),
        extract,
        _cell_resolver(),
        _rrid_resolver(),
        audit_id="test-corpus",
    )
    assert next(stream)["type"] == "corpus.started"
    stream.close()

    for thread in threading.enumerate():
        assert "run_corpus_audit" not in thread.name
