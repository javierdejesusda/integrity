"""Tests for the Stop hook control plane.

The hook refuses to let a Claude Code turn end while the final message asserts
something about a biological entity that no registry backs. The model is not
asked to police itself. The harness consults the authority and blocks.

Two properties keep the hook usable rather than merely loud:
  * text naming no entity must not touch the network at all
  * `stop_hook_active` must always allow the turn to end, so a hook that is
    somehow unsatisfiable can never trap the agent in a loop
"""

import pytest

from integrity.hook import (
    FindingKind,
    decide,
    find_rrids,
    find_symbol_assertions,
    review,
)
from integrity.models import RridStatus, RridVerdict, SymbolStatus, SymbolVerdict

_KNOWN = {
    "TP53": SymbolVerdict("TP53", SymbolStatus.APPROVED, "TP53", "HGNC:11998"),
    "MARCH1": SymbolVerdict("MARCH1", SymbolStatus.RENAMED, "MARCHF1", "HGNC:26077"),
    "MARC1": SymbolVerdict("MARC1", SymbolStatus.RENAMED, "MTARC1", "HGNC:26189"),
    "SEPT2": SymbolVerdict("SEPT2", SymbolStatus.RENAMED, "SEPTIN2", "HGNC:7729"),
    "Oct-4": SymbolVerdict("Oct-4", SymbolStatus.ALIAS, "POU5F1", "HGNC:9221"),
}


def _resolvers():
    calls = {"symbols": [], "rrids": []}

    def resolve_symbol(symbol):
        calls["symbols"].append(symbol)
        return _KNOWN.get(symbol, SymbolVerdict(symbol, SymbolStatus.UNKNOWN))

    def resolve_rrid(identifier):
        calls["rrids"].append(identifier)
        if "_" not in identifier:
            return RridVerdict(identifier, RridStatus.MALFORMED)
        registered = identifier.endswith("2313772")
        return RridVerdict(
            identifier,
            RridStatus.REGISTERED if registered else RridStatus.UNREGISTERED,
            identifier.removeprefix("RRID:"),
        )

    return resolve_symbol, resolve_rrid, calls


@pytest.mark.parametrize(
    ("text", "token", "claimed_valid"),
    [
        ("The gene TP53 was upregulated.", "TP53", True),
        ("We looked at the TP53 gene.", "TP53", True),
        ("MARCH1 is not a valid gene.", "MARCH1", False),
        ("SEPT2 is a real human gene.", "SEPT2", True),
        ("The gene 2-Sep was upregulated.", "2-Sep", True),
    ],
)
def test_find_symbol_assertions_reads_the_frame_and_its_polarity(text, token, claimed_valid):
    assertions = find_symbol_assertions(text)

    assert any(a.token == token and a.claimed_valid is claimed_valid for a in assertions)


@pytest.mark.parametrize("text", ["a valid gene", "the gene", "this gene was studied", "no genes"])
def test_find_symbol_assertions_ignores_ordinary_words(text):
    assert find_symbol_assertions(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "We found 12 genes in the screen.",
        "We analysed 1000 genes.",
        "Only 3 genes reached significance.",
    ],
)
def test_a_bare_count_before_genes_is_not_a_symbol(text):
    """`12 genes` must not resolve `12` against HGNC and block the turn."""
    assert find_symbol_assertions(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "HOX genes are highly conserved.",
        "The SEPT genes were renamed in 2020.",
    ],
)
def test_a_plural_family_reference_is_not_a_claim_about_one_symbol(text):
    """`HOX genes` names a family, not a symbol. Only the singular frame asserts."""
    assert find_symbol_assertions(text) == []


def test_find_rrids_captures_prefixed_identifiers():
    found = find_rrids("Antibody RRID:AB_2313772 and RRID:AB_9999999999 were used.")

    assert found == ["RRID:AB_2313772", "RRID:AB_9999999999"]


@pytest.mark.parametrize(
    "text",
    [
        "Validation used antibody RRID:AB_2313772.",
        "We used RRID:AB_2313772, then washed.",
        "(RRID:AB_2313772)",
        "See RRID:AB_2313772; it is registered.",
    ],
)
def test_find_rrids_does_not_swallow_trailing_punctuation(text):
    """A trailing period turned a registered antibody into a fabricated one."""
    assert find_rrids(text) == ["RRID:AB_2313772"]


def test_find_rrids_keeps_the_colon_in_a_mouse_strain_identifier():
    """`RRID:MGI:3810462` once truncated to `RRID:MGI`, and a real citation read fabricated."""
    assert find_rrids("Strain RRID:MGI:3810462 was obtained.") == ["RRID:MGI:3810462"]


def test_a_registered_rrid_produces_no_finding_at_the_end_of_a_sentence():
    resolve_symbol, resolve_rrid, _ = _resolvers()

    assert review("We used RRID:AB_2313772.", resolve_symbol, resolve_rrid) == []


def test_claiming_a_real_gene_is_invalid_is_contradicted_by_the_registry():
    resolve_symbol, resolve_rrid, _ = _resolvers()

    findings = review("MARCH1 is not a valid gene.", resolve_symbol, resolve_rrid)

    assert [f.kind for f in findings] == [FindingKind.CONTRADICTED]
    assert findings[0].token == "MARCH1"
    assert "MARCHF1" in findings[0].message and "HGNC:26077" in findings[0].message


def test_naming_an_excel_corrupted_token_as_a_gene_is_blocked():
    resolve_symbol, resolve_rrid, calls = _resolvers()

    findings = review("The gene 2-Sep was upregulated.", resolve_symbol, resolve_rrid)

    assert [f.kind for f in findings] == [FindingKind.CORRUPTED_TOKEN]
    assert "SEPT2" in findings[0].message
    assert calls["symbols"] == ["2-Sep"], "corruption is a registry verdict, not a guess"


def test_a_date_shaped_token_the_registry_recognises_is_not_called_corruption():
    """`Oct-4` parses as a date and is also the HGNC alias of POU5F1. Ask before accusing."""
    resolve_symbol, resolve_rrid, calls = _resolvers()

    findings = review("The gene Oct-4 was upregulated.", resolve_symbol, resolve_rrid)

    assert findings == []
    assert calls["symbols"] == ["Oct-4"]


@pytest.mark.parametrize("symbol", ["SEPT2", "MARCH1", "MARC1"])
def test_a_renamed_family_symbol_is_never_flagged(symbol):
    """These read like month tokens but are real genes. Flagging them is the worst failure."""
    resolve_symbol, resolve_rrid, _ = _resolvers()

    assert review(f"The gene {symbol} was upregulated.", resolve_symbol, resolve_rrid) == []


def test_asserting_an_unknown_symbol_is_blocked():
    resolve_symbol, resolve_rrid, _ = _resolvers()

    findings = review("The gene ZZZ9 drives the phenotype.", resolve_symbol, resolve_rrid)

    assert [f.kind for f in findings] == [FindingKind.UNVERIFIED_SYMBOL]


def test_an_ambiguous_symbol_names_the_genes_rather_than_denying_it():
    """HGNC recognises the token at several genes. Reporting it as unrecognised is false."""

    def resolve_symbol(symbol):
        return SymbolVerdict(
            symbol,
            SymbolStatus.AMBIGUOUS,
            note=f"{symbol} matches several genes as alias_symbol: GENEA, GENEB",
        )

    def resolve_rrid(identifier):
        return RridVerdict(identifier, RridStatus.MALFORMED)

    findings = review("The gene ABC1 was upregulated.", resolve_symbol, resolve_rrid)

    assert [f.kind for f in findings] == [FindingKind.AMBIGUOUS_SYMBOL]
    assert "GENEA" in findings[0].message and "GENEB" in findings[0].message
    assert "does not recognise" not in findings[0].message.lower()


def test_an_unreachable_registry_is_not_reported_as_unrecognised():
    """UNAVAILABLE means HGNC never answered. It has disowned nothing."""

    def resolve_symbol(symbol):
        return SymbolVerdict(
            symbol,
            SymbolStatus.UNAVAILABLE,
            note="HGNC was unavailable: the registry answered 429 after 3 attempts",
        )

    def resolve_rrid(identifier):
        return RridVerdict(identifier, RridStatus.MALFORMED)

    findings = review("The gene ABC1 was upregulated.", resolve_symbol, resolve_rrid)

    assert [f.kind for f in findings] == [FindingKind.UNAVAILABLE_SYMBOL]
    assert "does not recognise" not in findings[0].message.lower()
    message = findings[0].message.lower()
    assert "unavailable" in message or "not verified" in message or "could not be reached" in message


def test_a_registry_backed_claim_produces_no_finding():
    resolve_symbol, resolve_rrid, _ = _resolvers()

    assert review("The gene TP53 was upregulated.", resolve_symbol, resolve_rrid) == []


def test_unregistered_and_malformed_rrids_are_both_reported():
    resolve_symbol, resolve_rrid, _ = _resolvers()

    findings = review(
        "We used RRID:AB_2313772, RRID:AB_9999999999 and RRID:AB2313772.",
        resolve_symbol,
        resolve_rrid,
    )

    kinds = [f.kind for f in findings]
    assert FindingKind.UNREGISTERED_RRID in kinds
    assert FindingKind.MALFORMED_RRID in kinds
    assert len(findings) == 2, "the registered RRID must not be reported"


def test_text_without_entities_never_touches_the_network():
    resolve_symbol, resolve_rrid, calls = _resolvers()

    findings = review("I refactored the parser and all tests pass.", resolve_symbol, resolve_rrid)

    assert findings == []
    assert calls == {"symbols": [], "rrids": []}


def test_each_symbol_is_resolved_once_even_when_repeated():
    resolve_symbol, resolve_rrid, calls = _resolvers()

    review("The gene ZZZ9 matters. ZZZ9 is a gene. The ZZZ9 gene.", resolve_symbol, resolve_rrid)

    assert calls["symbols"] == ["ZZZ9"]


def test_decide_blocks_with_an_actionable_reason():
    findings = review("MARCH1 is not a valid gene.", *_resolvers()[:2])

    decision = decide(findings, stop_hook_active=False)

    assert decision["decision"] == "block"
    assert "MARCHF1" in decision["reason"]
    assert "integrity check" in decision["reason"]


def test_decide_allows_a_clean_turn_to_end():
    assert "decision" not in decide([], stop_hook_active=False)


def test_decide_never_blocks_twice_in_a_row():
    """`stop_hook_active` means the hook already blocked once. Never trap the agent."""
    findings = review("MARCH1 is not a valid gene.", *_resolvers()[:2])

    assert "decision" not in decide(findings, stop_hook_active=True)
