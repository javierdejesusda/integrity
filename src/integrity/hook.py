"""A Claude Code Stop hook that refuses to let unverified biology through.

Most agent-verification patterns ask the model to check itself. This does not.
When a turn is about to end, the harness reads the final message, extracts every
biological entity the model *asserted* something about, and resolves each one
against an external registry. If the registry disagrees, or has never heard of
the entity, the turn is blocked and the model is told exactly what to run.

The model is never trusted to adjudicate. The registry is.

Two properties keep this usable in a real session:
  * text asserting nothing about an entity performs no network calls
  * `stop_hook_active` always permits the turn to end, so the agent can never be
    trapped in a block loop, and any internal failure fails open
"""

import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from integrity.extract.spreadsheet import parse_date_text, recover_symbols
from integrity.models import RridStatus, RridVerdict, SymbolStatus, SymbolVerdict

_TOKEN = r"[A-Za-z0-9][A-Za-z0-9\-]{1,14}"

_GENE_PREFIX = re.compile(rf"\bgenes?\s+({_TOKEN})\b", re.IGNORECASE)
_GENE_SUFFIX = re.compile(rf"\b({_TOKEN})\s+gene\b", re.IGNORECASE)
_GENE_COPULA = re.compile(
    rf"\b({_TOKEN})\s+is\s+(not\s+)?(?:an?\s+)?(?:valid\s+|real\s+|human\s+|approved\s+)*gene\b",
    re.IGNORECASE,
)
_RRID = re.compile(r"RRID:\s*([A-Za-z0-9_](?:[A-Za-z0-9_.:\-]*[A-Za-z0-9_])?)")

_NOT_SYMBOLS = frozenset(
    {
        "DNA",
        "RNA",
        "MRNA",
        "CDNA",
        "PCR",
        "QPCR",
        "RT",
        "WT",
        "KO",
        "KD",
        "SIRNA",
        "SHRNA",
        "CRISPR",
        "GFP",
        "RFP",
        "YFP",
        "ELISA",
        "FACS",
        "ATCC",
        "NCBI",
        "HGNC",
        "ICLAC",
        "RRID",
        "CVCL",
        "PDF",
        "CSV",
        "XLSX",
        "ID",
        "IDS",
        "USA",
        "OK",
    }
)

ResolveSymbol = Callable[[str], SymbolVerdict]
ResolveRrid = Callable[[str], RridVerdict]


class FindingKind(Enum):
    """Why the harness refuses to let the turn end."""

    CONTRADICTED = "contradicted"
    CORRUPTED_TOKEN = "corrupted_token"
    UNVERIFIED_SYMBOL = "unverified_symbol"
    AMBIGUOUS_SYMBOL = "ambiguous_symbol"
    UNAVAILABLE_SYMBOL = "unavailable_symbol"
    UNREGISTERED_RRID = "unregistered_rrid"
    MALFORMED_RRID = "malformed_rrid"


@dataclass(frozen=True)
class Assertion:
    """A claim the final message makes about a token.

    Attributes:
        token: The entity named, verbatim.
        claimed_valid: True when the message presents it as a real gene.
    """

    token: str
    claimed_valid: bool


@dataclass(frozen=True)
class HookFinding:
    """One unverified or contradicted claim."""

    kind: FindingKind
    token: str
    message: str


def _is_symbol_like(token: str) -> bool:
    """Reports whether a token could plausibly be a gene symbol.

    A symbol contains at least one letter, and either carries a digit, as in
    `TP53`, or is written in full upper case, as in `MYC`. Ordinary prose words
    such as `valid`, `human` or `Our` satisfy neither, and a bare count such as
    the `12` in `12 genes` carries no letter. All are discarded before any
    lookup is attempted, because a Stop hook that fires on ordinary prose is a
    Stop hook nobody keeps installed.

    Args:
        token: A candidate captured from a sentence frame.

    Returns:
        True when the token is worth resolving against a registry.
    """
    if token.upper() in _NOT_SYMBOLS:
        return False
    body = token.replace("-", "")
    if not any(character.isalpha() for character in body):
        return False
    return any(character.isdigit() for character in body) or body.isupper()


def find_symbol_assertions(text: str) -> list[Assertion]:
    """Extracts gene-symbol claims from three unambiguous sentence frames.

    The frames are `gene X`, `X gene`, and `X is (not) a gene`. Only the last
    carries polarity, so a message denying that a real gene exists is caught.

    Args:
        text: The final assistant message.

    Returns:
        Assertions in order of first appearance, one per distinct token.
    """
    found: dict[str, Assertion] = {}

    for match in _GENE_COPULA.finditer(text):
        token, negated = match.group(1), match.group(2)
        if _is_symbol_like(token):
            found.setdefault(token, Assertion(token=token, claimed_valid=not negated))

    for pattern in (_GENE_PREFIX, _GENE_SUFFIX):
        for match in pattern.finditer(text):
            token = match.group(1)
            if _is_symbol_like(token):
                found.setdefault(token, Assertion(token=token, claimed_valid=True))

    return list(found.values())


def find_rrids(text: str) -> list[str]:
    """Extracts every Research Resource Identifier named in the text.

    Args:
        text: The final assistant message.

    Returns:
        Distinct identifiers, each carrying its `RRID:` prefix, in order.
    """
    seen: dict[str, None] = {}
    for match in _RRID.finditer(text):
        seen.setdefault(f"RRID:{match.group(1)}", None)
    return list(seen)


def _review_symbol(assertion: Assertion, resolve_symbol: ResolveSymbol) -> HookFinding | None:
    """Checks one gene-symbol assertion against the naming authority.

    The registry is consulted on the literal token before any date reasoning.
    `Oct-4` parses as the fourth of October and is simultaneously the HGNC alias
    of POU5F1, so a tool that reads the shape first denies a gene it can name.
    Corruption is reported only for a token the registry does not recognise. A
    token HGNC knows as several genes is reported as ambiguous, not unrecognised;
    a token HGNC never answered for is reported as unverified, not disowned.
    """
    verdict = resolve_symbol(assertion.token)
    if verdict.is_valid:
        if assertion.claimed_valid:
            return None
        return HookFinding(
            kind=FindingKind.CONTRADICTED,
            token=assertion.token,
            message=(
                f"You stated {assertion.token!r} is not a gene, but HGNC records it as "
                f"{verdict.resolved_symbol} ({verdict.hgnc_id})."
            ),
        )

    if not assertion.claimed_valid:
        return None

    if verdict.status is SymbolStatus.UNAVAILABLE:
        return HookFinding(
            kind=FindingKind.UNAVAILABLE_SYMBOL,
            token=assertion.token,
            message=(
                f"HGNC could not be reached, so {assertion.token!r} was not verified: "
                f"{verdict.note}"
            ),
        )

    if verdict.status is SymbolStatus.AMBIGUOUS:
        return HookFinding(
            kind=FindingKind.AMBIGUOUS_SYMBOL,
            token=assertion.token,
            message=f"{verdict.note}. Name the specific gene you mean.",
        )

    if parsed := parse_date_text(assertion.token):
        candidates = " or ".join(recover_symbols(*parsed))
        return HookFinding(
            kind=FindingKind.CORRUPTED_TOKEN,
            token=assertion.token,
            message=(
                f"{assertion.token!r} is a date, not a gene symbol. Excel rewrites "
                f"{candidates} into this value. Report the recovered symbol instead."
            ),
        )

    return HookFinding(
        kind=FindingKind.UNVERIFIED_SYMBOL,
        token=assertion.token,
        message=f"HGNC does not recognise {assertion.token!r} as a human gene symbol.",
    )


def review(
    text: str, resolve_symbol: ResolveSymbol, resolve_rrid: ResolveRrid
) -> list[HookFinding]:
    """Resolves every entity claim in a message against its registry.

    Args:
        text: The final assistant message.
        resolve_symbol: Gene-symbol resolver, typically `HgncOracle.resolve`.
        resolve_rrid: RRID resolver, typically `ScicrunchOracle.resolve`.

    Returns:
        A finding per unverified or contradicted claim. Empty when every claim
        is registry-backed, in which case no network call was made for prose
        that named no entity.
    """
    findings = []

    for assertion in find_symbol_assertions(text):
        if finding := _review_symbol(assertion, resolve_symbol):
            findings.append(finding)

    for identifier in find_rrids(text):
        verdict = resolve_rrid(identifier)
        if verdict.status is RridStatus.UNREGISTERED:
            findings.append(
                HookFinding(
                    kind=FindingKind.UNREGISTERED_RRID,
                    token=identifier,
                    message=f"{identifier} does not resolve at SciCrunch.",
                )
            )
        elif verdict.status is RridStatus.MALFORMED:
            findings.append(
                HookFinding(
                    kind=FindingKind.MALFORMED_RRID,
                    token=identifier,
                    message=f"{identifier} is not a well formed RRID.",
                )
            )

    return findings


def decide(findings: list[HookFinding], stop_hook_active: bool) -> dict[str, Any]:
    """Turns findings into a Claude Code Stop hook decision.

    Args:
        findings: Unverified claims found in the final message.
        stop_hook_active: True when this hook already blocked the previous turn.

    Returns:
        A hook response. Blocking is suppressed when the hook has already fired,
        so the agent can never be trapped.
    """
    if not findings or stop_hook_active:
        return {"continue": True}

    lines = "\n".join(f"  - {finding.message}" for finding in findings)
    tokens = " ".join(finding.token for finding in findings)
    return {
        "decision": "block",
        "reason": (
            "Your answer asserts biology that no external registry backs:\n"
            f"{lines}\n\n"
            f"Verify against the authorities and correct your answer. Run: integrity check {tokens}"
        ),
    }


def _final_assistant_text(transcript_path: str) -> str:
    """Reads the text of the last assistant message in a transcript.

    Args:
        transcript_path: Path to the session JSONL transcript.

    Returns:
        Concatenated text blocks of the final assistant message, or an empty
        string when none is present.
    """
    with open(transcript_path, encoding="utf-8") as handle:
        events = [json.loads(line) for line in handle if line.strip()]

    for event in reversed(events):
        if event.get("type") != "assistant":
            continue
        content = event.get("message", {}).get("content", [])
        blocks = [
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        ]
        if any(blocks):
            return "\n".join(blocks)
    return ""


def main() -> int:
    """Entry point for the Stop hook.

    Reads the hook payload on stdin and writes a decision on stdout. Any internal
    failure permits the turn to end: a verification hook must never brick a
    session it cannot evaluate.

    Returns:
        Always 0. Blocking is expressed in the JSON payload, not the exit code.
    """
    try:
        payload = json.load(sys.stdin)
        if payload.get("stop_hook_active"):
            json.dump({"continue": True}, sys.stdout)
            return 0

        text = _final_assistant_text(payload["transcript_path"])
        if not find_symbol_assertions(text) and not find_rrids(text):
            json.dump({"continue": True}, sys.stdout)
            return 0

        from integrity.oracles.hgnc import live_oracle
        from integrity.oracles.scicrunch import live_scicrunch

        findings = review(text, live_oracle().resolve, live_scicrunch().resolve)
        json.dump(decide(findings, stop_hook_active=False), sys.stdout)
    except Exception as error:  # noqa: BLE001
        print(f"integrity hook skipped: {error}", file=sys.stderr)
        json.dump({"continue": True}, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
