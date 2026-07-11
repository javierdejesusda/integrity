"""Tests for the Anthropic-API extractor that replaces the `claude -p` path.

The extractor is a language step: it reads Methods prose and reports the entity
names it finds. It never judges whether an entity is real. Every test injects a
fake client, so the suite never needs a network or an API key.
"""

import json
import types

import pytest

from integrity.corpus import (
    EXTRACTION_PROMPT,
    EXTRACTION_SCHEMA,
    Extraction,
    ExtractionError,
    Paper,
    extract_via_api,
)


def _response(text, *, stop_reason="end_turn", input_tokens=120, output_tokens=15):
    """Builds a stand-in for an Anthropic Messages response."""
    return types.SimpleNamespace(
        content=[types.SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason,
        usage=types.SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens),
    )


class _FakeMessages:
    """Records every request and returns one fixed response."""

    def __init__(self, response):
        self._response = response
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._response


class _FakeClient:
    """A client shaped like `anthropic.Anthropic`, backed by a fixed response."""

    def __init__(self, response):
        self.messages = _FakeMessages(response)


def test_extraction_returns_the_named_entities_and_the_token_usage():
    body = json.dumps({"cell_lines": ["HeLa", "HEK293"], "rrids": ["RRID:CVCL_0030"]})
    client = _FakeClient(_response(body, input_tokens=200, output_tokens=20))

    result = extract_via_api(
        Paper(paper_id="p1", text="We used HeLa and HEK293 (RRID:CVCL_0030)."),
        client=client,
    )

    assert isinstance(result, Extraction)
    assert result.cell_lines == ("HeLa", "HEK293")
    assert result.rrids == ("RRID:CVCL_0030",)
    assert result.input_tokens == 200
    assert result.output_tokens == 20


def test_extraction_asks_the_configured_model_with_the_schema_and_the_prose():
    client = _FakeClient(_response(json.dumps({"cell_lines": [], "rrids": []})))
    paper = Paper(paper_id="p1", text="Cells were maintained in DMEM.")

    extract_via_api(paper, client=client, model="claude-haiku-4-5")

    call = client.messages.calls[0]
    assert call["model"] == "claude-haiku-4-5"
    assert call["output_config"]["format"]["schema"] == EXTRACTION_SCHEMA
    prompt = call["messages"][0]["content"]
    assert prompt.startswith(EXTRACTION_PROMPT)
    assert paper.text in prompt


def test_a_refused_extraction_is_reported_never_read_as_an_empty_paper():
    client = _FakeClient(_response("", stop_reason="refusal"))

    with pytest.raises(ExtractionError):
        extract_via_api(Paper(paper_id="p1", text="..."), client=client)


def test_unparsable_output_is_an_extraction_error():
    client = _FakeClient(_response("this is not json {"))

    with pytest.raises(ExtractionError):
        extract_via_api(Paper(paper_id="p1", text="..."), client=client)


def test_a_result_that_violates_the_schema_is_rejected():
    client = _FakeClient(_response(json.dumps({"cell_lines": [1, 2], "rrids": []})))

    with pytest.raises(ExtractionError):
        extract_via_api(Paper(paper_id="p1", text="..."), client=client)


def test_a_response_carrying_no_text_is_an_extraction_error():
    empty = types.SimpleNamespace(
        content=[],
        stop_reason="end_turn",
        usage=types.SimpleNamespace(input_tokens=1, output_tokens=1),
    )
    client = _FakeClient(empty)

    with pytest.raises(ExtractionError):
        extract_via_api(Paper(paper_id="p1", text="..."), client=client)
