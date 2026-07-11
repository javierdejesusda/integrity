"""Contract tests for the HGNC gene-symbol oracle.

Every expectation here was verified against the live rest.genenames.org API on
2026-07-10. The waterfall order is load-bearing: `SEPT2` is a *previous* symbol
of SEPTIN2 but *also* an alias of SEPTIN6, so checking aliases before previous
symbols resolves SEPT2 to the wrong gene.
"""

import httpx
import pytest

from integrity.oracles.hgnc import HGNC_TIERS, HgncOracle, _json_fetcher
from integrity.models import SymbolStatus


def _docs(*docs):
    """Builds an HGNC-shaped response body.

    Args:
        *docs: Document dicts to place in the response.

    Returns:
        A dict mirroring the shape rest.genenames.org returns.
    """
    return {"response": {"numFound": len(docs), "docs": list(docs)}}


def _oracle(routes):
    """Builds an oracle backed by a fixed routing table.

    Args:
        routes: Mapping of request path to response body.

    Returns:
        A tuple of (oracle, list that records every requested path).
    """
    seen = []

    def fetch(path):
        seen.append(path)
        return routes.get(path, _docs())

    return HgncOracle(fetch=fetch), seen


def test_approved_symbol_resolves_at_the_first_tier():
    oracle, seen = _oracle(
        {"fetch/symbol/TP53": _docs({"symbol": "TP53", "hgnc_id": "HGNC:11998"})}
    )

    verdict = oracle.resolve("TP53")

    assert verdict.status is SymbolStatus.APPROVED
    assert verdict.resolved_symbol == "TP53"
    assert verdict.hgnc_id == "HGNC:11998"
    assert verdict.is_valid
    assert seen == ["fetch/symbol/TP53"], "an approved hit must not query further tiers"


def test_sept2_resolves_to_septin2_via_previous_symbol_not_to_septin6_via_alias():
    """The 2020 HGNC renaming trap. SEPT2 is prev of SEPTIN2 and alias of SEPTIN6."""
    oracle, _ = _oracle(
        {
            "fetch/prev_symbol/SEPT2": _docs({"symbol": "SEPTIN2", "hgnc_id": "HGNC:7729"}),
            "fetch/alias_symbol/SEPT2": _docs({"symbol": "SEPTIN6", "hgnc_id": "HGNC:15848"}),
        }
    )

    verdict = oracle.resolve("SEPT2")

    assert verdict.status is SymbolStatus.RENAMED
    assert verdict.resolved_symbol == "SEPTIN2"
    assert verdict.hgnc_id == "HGNC:7729"
    assert verdict.is_valid, "SEPT2 is a real gene and must never be flagged"


def test_march1_resolves_to_marchf1_via_previous_symbol():
    oracle, _ = _oracle(
        {"fetch/prev_symbol/MARCH1": _docs({"symbol": "MARCHF1", "hgnc_id": "HGNC:26077"})}
    )

    verdict = oracle.resolve("MARCH1")

    assert verdict.status is SymbolStatus.RENAMED
    assert verdict.resolved_symbol == "MARCHF1"
    assert verdict.is_valid


def test_marc1_resolves_to_mtarc1_via_previous_symbol():
    """`1-Mar` reconstructs to MARCH1 or MARC1. Both are real, so both need an oracle."""
    oracle, seen = _oracle(
        {"fetch/prev_symbol/MARC1": _docs({"symbol": "MTARC1", "hgnc_id": "HGNC:26189"})}
    )

    verdict = oracle.resolve("MARC1")

    assert verdict.status is SymbolStatus.RENAMED
    assert verdict.resolved_symbol == "MTARC1"
    assert verdict.hgnc_id == "HGNC:26189"
    assert verdict.is_valid, "MARC1 is a real gene and must never be flagged"
    assert seen == ["fetch/symbol/MARC1", "fetch/prev_symbol/MARC1"]


def test_alias_only_symbol_resolves_at_the_third_tier():
    oracle, seen = _oracle(
        {"fetch/alias_symbol/OCT4": _docs({"symbol": "POU5F1", "hgnc_id": "HGNC:9221"})}
    )

    verdict = oracle.resolve("OCT4")

    assert verdict.status is SymbolStatus.ALIAS
    assert verdict.resolved_symbol == "POU5F1"
    assert verdict.is_valid
    assert seen == ["fetch/symbol/OCT4", "fetch/prev_symbol/OCT4", "fetch/alias_symbol/OCT4"]


def test_alias_matching_several_genes_is_ambiguous_not_silently_resolved():
    oracle, _ = _oracle(
        {
            "fetch/alias_symbol/PC": _docs(
                {"symbol": "PCSK1", "hgnc_id": "HGNC:8743"},
                {"symbol": "PYCARD", "hgnc_id": "HGNC:16608"},
            )
        }
    )

    verdict = oracle.resolve("PC")

    assert verdict.status is SymbolStatus.AMBIGUOUS
    assert verdict.resolved_symbol is None
    assert not verdict.is_valid
    assert "PCSK1" in verdict.note and "PYCARD" in verdict.note


@pytest.mark.parametrize("corrupted", ["2-Sep", "1-Mar", "4-Oct", "1-Dec"])
def test_excel_corrupted_tokens_resolve_at_no_tier(corrupted):
    oracle, seen = _oracle({})

    verdict = oracle.resolve(corrupted)

    assert verdict.status is SymbolStatus.UNKNOWN
    assert verdict.resolved_symbol is None
    assert not verdict.is_valid
    assert len(seen) == len(HGNC_TIERS), "an unknown symbol must exhaust every tier"


def test_oracle_never_issues_a_fuzzy_search_request():
    """`/search/2-Sep` false-GREENs as PSMB7 (score 25.24). It must never be called."""
    oracle, seen = _oracle({})

    oracle.resolve("2-Sep")

    assert all(path.startswith("fetch/") for path in seen)
    assert not any("search/" in path for path in seen)


def test_symbols_are_url_escaped_before_being_sent():
    oracle, seen = _oracle({})

    oracle.resolve("HLA-DRB1/3")

    assert "HLA-DRB1%2F3" in seen[0]


def test_blank_symbol_is_rejected_without_touching_the_network():
    oracle, seen = _oracle({})

    verdict = oracle.resolve("   ")

    assert verdict.status is SymbolStatus.UNKNOWN
    assert seen == []


def test_a_repeated_symbol_is_fetched_once():
    """A thousand-row supplement holds few distinct symbols. Do not re-ask HGNC."""
    oracle, seen = _oracle(
        {"fetch/symbol/TP53": _docs({"symbol": "TP53", "hgnc_id": "HGNC:11998"})}
    )

    first = oracle.resolve("TP53")
    second = oracle.resolve("TP53")

    assert first == second
    assert seen == ["fetch/symbol/TP53"]


def test_a_repeated_unknown_symbol_is_also_fetched_once():
    oracle, seen = _oracle({})

    oracle.resolve("2-Sep")
    oracle.resolve("2-Sep")

    assert len(seen) == len(HGNC_TIERS), "a negative answer is cached too"


def _transport_oracle(responder):
    """Builds an oracle over the real retrying fetcher and a stubbed transport.

    Args:
        responder: Callable taking an `httpx.Request` and returning a response,
            or raising a transport error.

    Returns:
        A tuple of (oracle, list of requested paths, list of slept durations).
    """
    paths = []
    slept = []

    def handler(request):
        paths.append(request.url.path)
        return responder(request)

    client = httpx.Client(
        base_url="https://rest.genenames.org", transport=httpx.MockTransport(handler)
    )
    return HgncOracle(fetch=_json_fetcher(client, slept.append)), paths, slept


def test_a_rate_limited_request_is_retried_and_then_resolves():
    """One 429 anywhere in a scan must not lose the symbol it was asking about."""
    replies = [
        httpx.Response(429),
        httpx.Response(200, json=_docs({"symbol": "TP53", "hgnc_id": "HGNC:11998"})),
    ]
    oracle, paths, slept = _transport_oracle(lambda request: replies.pop(0))

    verdict = oracle.resolve("TP53")

    assert verdict.status is SymbolStatus.APPROVED
    assert verdict.resolved_symbol == "TP53"
    assert paths == ["/fetch/symbol/TP53", "/fetch/symbol/TP53"], "the 429 must be retried"
    assert slept == [pytest.approx(0.5)], "the retry must back off before re-asking"


def test_a_permanently_rate_limited_symbol_reports_the_registry_unavailable():
    """A 429 that outlives the retries must not abort the scan with a traceback."""
    oracle, paths, slept = _transport_oracle(lambda request: httpx.Response(429))

    verdict = oracle.resolve("SEPT18")

    assert verdict.status is SymbolStatus.UNAVAILABLE
    assert not verdict.is_valid, "an unreachable registry never validates a symbol"
    assert "unavailable" in verdict.note.lower() or "reach" in verdict.note.lower()
    assert len(paths) == 3, "three attempts, then give up"
    assert slept == [pytest.approx(0.5), pytest.approx(1.0)]


def test_an_unreachable_registry_is_not_mistaken_for_an_unknown_symbol():
    """UNKNOWN means HGNC disowned the token. UNAVAILABLE means HGNC never answered."""
    oracle, _, _ = _transport_oracle(lambda request: httpx.Response(429))

    assert oracle.resolve("2-Sep").status is not SymbolStatus.UNKNOWN


def test_a_connection_error_reports_the_registry_unavailable():
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    oracle, paths, _ = _transport_oracle(refuse)

    verdict = oracle.resolve("TP53")

    assert verdict.status is SymbolStatus.UNAVAILABLE
    assert len(paths) == 3


def test_an_unreachable_symbol_stops_at_the_first_tier():
    """A tier that never answered cannot be ruled out, so the next tier proves nothing."""
    oracle, paths, _ = _transport_oracle(lambda request: httpx.Response(503))

    oracle.resolve("SEPT2")

    assert {path for path in paths} == {"/fetch/symbol/SEPT2"}


def test_a_retry_after_header_is_honoured_over_the_backoff():
    replies = [
        httpx.Response(429, headers={"Retry-After": "3"}),
        httpx.Response(200, json=_docs({"symbol": "TP53", "hgnc_id": "HGNC:11998"})),
    ]
    oracle, _, slept = _transport_oracle(lambda request: replies.pop(0))

    oracle.resolve("TP53")

    assert slept == [pytest.approx(3.0)]


def test_an_unreachable_symbol_is_asked_once():
    """A thousand flagged cells must not each re-hammer a registry that is already down."""
    oracle, paths, _ = _transport_oracle(lambda request: httpx.Response(429))

    oracle.resolve("SEPT18")
    oracle.resolve("SEPT18")

    assert len(paths) == 3


@pytest.mark.network
def test_live_hgnc_matches_the_recorded_contract():
    from integrity.oracles.hgnc import live_oracle

    oracle = live_oracle()

    assert oracle.resolve("TP53").status is SymbolStatus.APPROVED
    sept2 = oracle.resolve("SEPT2")
    assert sept2.status is SymbolStatus.RENAMED
    assert sept2.resolved_symbol == "SEPTIN2"
    assert oracle.resolve("MARCH1").resolved_symbol == "MARCHF1"
    assert oracle.resolve("2-Sep").status is SymbolStatus.UNKNOWN
    assert oracle.resolve("1-Mar").status is SymbolStatus.UNKNOWN
