"""Provider seam E6: the LLM -> ``BatchProposalResponse`` path driven from wire bytes.

WHY THIS FILE EXISTS
--------------------
``TestGenerateBatch`` in ``test_proposal.py`` builds its fixture as
``BatchProposalResponse(proposals=[...]).model_dump_json()`` and hands it back to
``BatchProposalResponse.model_validate_json``. The consumer generates its own input, so the test
proves only that the model can parse what the model emitted -- the purest instance of the ADR-0012 (verification fidelity and operator attribution)
rule 3 defect ("verify with the artifact's real consumer, not with the tool that produced it") in
the ``phaze-d2hgv.6`` seam inventory, where it is row E6.

WHAT THESE TESTS DO INSTEAD
---------------------------
They never construct the JSON string. They construct the **raw provider HTTP response body** and
let the **real, installed litellm** transform it, calling the real ``litellm.acompletion`` over an
``httpx.MockTransport``. The bytes that reach the parser are therefore produced by litellm's own
provider transformation code, not by phaze's pydantic model. Only the socket is faked.

That matters concretely, and not just in principle: two of the five failure modes behave
differently from what the bead predicted, and BOTH corrections come from litellm's transform rather
than from the JSON.

EVIDENTIARY CLASS -- read this before citing these tests (AC 1)
--------------------------------------------------------------
**No real completion was captured.** This environment has no ``ANTHROPIC_API_KEY`` /
``OPENAI_API_KEY``, so no live provider was reachable. The wire payloads below are hand-constructed
to the documented Anthropic Messages API and OpenAI Chat Completions response schemas.

So the chain is: *hand-built wire bytes* -> **real litellm 1.98.0 transform** -> **real
``ProposalService.generate_batch``** -> **real pydantic 2.13.4**. Three of the four links are the
production article; the first is not. That is strictly stronger than a ``model_dump_json()`` fixture
(which has zero production links) and strictly weaker than a captured live completion. Treat the
*shape* of each payload as the assumption under test and everything downstream of it as measured.

**Do not let a later summary upgrade that to "tested against real provider output".**

WHICH litellm THESE VERDICTS WERE MEASURED AGAINST (phaze-o6wg7)
----------------------------------------------------------------
**Originally measured against litellm 1.97.0; RE-MEASURED against litellm 1.98.0 on 2026-08-23 and
found identical in every cell.** Recording both is the point -- a verdict that survived a minor
version change is better evidence than one taken once, and the file should say which it is.

The minor line these verdicts were measured against is the file's own provenance and is held in
``MEASURED_LITELLM_MINOR`` at the foot of this file -- that constant is what the guards read, and it
is what a re-measurement updates. The versions named in the prose above are the historical record of
when each measurement was taken and are deliberately NOT maintained against it.

The re-measurement happened because it was *forced*: ``test_litellm_pin_is_unchanged`` below turned
main red when the aiobotocore 3.x upgrade moved the pin (litellm 1.98 requires boto3 >=1.43.1). The
cheap response was to edit the assertion string, which would have re-baselined all six verdicts onto
an unmeasured version -- the ADR-0012 (verification fidelity and operator attribution) defect this repo has paid for three times. Instead all six
were re-run: the whole module passed unmodified except the pin string itself, and, independently,
each mode was re-driven through real litellm 1.98 with phaze's own ``response_format`` to capture
the exact content reaching the parser and re-derive the BEFORE column from the unmodified
``model_validate_json``. Same content, same error types, same exception, same frame.

Mode 4 was the one at risk and was checked at the mechanism rather than the outcome: litellm 1.98.0
still raises ``InternalServerError`` from ``exception_mapping_utils.py`` **inside ``acompletion``**,
so ``response.choices[0]`` is still never evaluated and there is still no ``IndexError``. The
"already handled by the library" claim holds -- and still holds only because of the pin.

*A caution for whoever re-measures next.* A first pass here called litellm with
``response_format={"type": "json_object"}`` and the Anthropic tool-call rows came back
``content=None`` -- which reads exactly like "1.98 stopped unwrapping the forced tool call". It had
not. phaze passes ``response_format=BatchProposalResponse`` (a pydantic model), and it is *that*
which makes litellm map the schema to the forced ``json_tool_call`` and unwrap ``input["values"]``
into ``message.content``. Re-measure with the production kwargs or you will measure a different
code path and report it as a regression.

THE MEASURED TABLE (AC 3) -- BEFORE and AFTER the half-2 defences
------------------------------------------------------------------
"Before" was measured 2026-08-22 against the unmodified parser and is the finding the operator
decision on bead ``phaze-02v1s`` was taken on (that decision is quoted in full in
``services/proposal.py``); it is kept here as the historical record, not as current behaviour.
Originally litellm 1.97.0; every cell below re-measured unchanged against **litellm 1.98.0** /
pydantic 2.13.4 / openai 2.54.0 / httpx 0.28.1 (phaze-o6wg7, 2026-08-23).
"Anthropic" in this table means ``claude-sonnet-4-20250514`` (``ANTHROPIC_TOOL_CALL_MODEL``) --
every row was measured through the mocks in ``anthropic_tool_use()``, and litellm forces a
``json_tool_call`` tool for THAT model (see the paragraph below). **It is not the configured
default.** ``config.llm_model`` -- ``CONFIGURED_DEFAULT_MODEL``, ``claude-sonnet-5`` -- takes a
different litellm code path entirely: native Anthropic structured outputs (``output_format``, no
tool at all), verified separately in ``TestConfiguredDefaultWireShape`` and the native happy-path
case in ``TestWellFormedProviderResponse``. This split was discovered by the dispatcher's review of
``phaze-hqa6y`` (2026-09-22): an earlier pass of this bead swapped the model string bound to
``ANTHROPIC_MODEL`` from ``claude-sonnet-4-20250514`` to ``claude-sonnet-5`` without re-measuring
which litellm mechanism the new string actually takes, silently reverting every claim in this table
and in the surrounding prose to being ABOUT the fallback model while being LABELLED as the
configured one.
"OpenAI" is ``gpt-4o``, reachable by changing that one setting.

| # | Mode | BEFORE (both providers unless noted) | AFTER |
|---|------|--------------------------------------|-------|
| 1 | markdown fences | ValidationError (`json_invalid`) -- kills batch | **parsed**, fence stripped |
| 2 | prose preamble | ValidationError (`json_invalid`) -- kills batch | **parsed**, span extracted |
| 3 | `content=None` | ValidationError (**`json_type`**) -- kills batch | `MalformedCompletionError(mode="content_none")`, logged |
| 4 | empty `choices` | `litellm.InternalServerError` -- already handled | unchanged (litellm, not phaze) |
| 5a | truncation, Anthropic (missing fields) | ValidationError (`missing`) -- kills batch | **salvaged**, bad items discarded |
| 5b | truncation, OpenAI (invalid JSON) | ValidationError (`json_invalid`) -- kills batch | `MalformedCompletionError(mode="truncated")`, logged -- **NOT repaired** |

Mode 5b is deliberately still fatal: it is ``phaze-km2x6`` [P3], which does not block this bead and
is gated on reading the logs added here. See ``TestModeFiveBIsNotRepaired``.

TWO CORRECTIONS TO THE BEAD'S OWN PREMISE, both measured here:

* **``content=None`` raises ``pydantic.ValidationError``, NOT ``TypeError``.** The bead, the
  dispatcher's brief and inventory row E6 all state TypeError and draw the conclusion that it
  "does not even land in the same except clause". Against pydantic 2.13.4 it does:
  ``model_validate_json(None)`` raises ``ValidationError`` with error type ``json_type`` and message
  "JSON input should be string, bytes or bytearray". ``ValidationError`` subclasses ``ValueError``,
  and ``isinstance(exc, TypeError)`` is False -- so a test written to the bead's expectation would
  have FAILED, and the ``except TypeError`` guard it implied would never have fired.
  ``test_content_none_raises_validation_error_not_type_error`` pins both halves.

* **The empty-``choices`` list never reaches phaze's code at all.** litellm (1.97.0, and re-measured
  at 1.98.0) raises ``litellm.InternalServerError`` ("provider returned a response with no
  'choices'") inside ``acompletion``, so ``response.choices[0]`` is never evaluated and there is no
  ``IndexError``.
  This mode is already handled -- by the library, not by phaze -- and needs no guard. It is pinned
  anyway, because that guarantee lives entirely in a pinned dependency.

On ``claude-sonnet-4-20250514`` (``ANTHROPIC_TOOL_CALL_MODEL``) modes 1 and 2 arrive only via a
**text-only** response. litellm converts ``response_format`` into a forced ``json_tool_call`` tool
call for that model (``AnthropicConfig.map_response_format_to_anthropic_tool`` + ``tool_choice``),
and when that tool call comes back it replaces ``message.content`` with ``json.dumps(args)`` --
clean JSON, no fence possible. See ``TestWhyFenceStrippingLooksDeadOnTheToolCallModel`` for what
makes them reachable anyway; the defence is not dead code.

On the CONFIGURED DEFAULT, ``claude-sonnet-5``, litellm takes a different path for the same
``response_format=BatchProposalResponse`` kwarg: native Anthropic structured outputs
(``optional_params["output_format"]``, a ``json_schema``-typed grammar), with no tool and no
``tool_choice`` at all -- measured directly against installed litellm 1.100.1 via
``litellm.get_optional_params(model="claude-sonnet-5", custom_llm_provider="anthropic",
response_format=BatchProposalResponse)``, which returns ``{"json_mode", "output_format"}`` and no
``tools``/``tool_choice`` key. Every response on this path -- success or not -- is therefore a plain
Anthropic **text** content block (there is no tool_use block to unwrap), so the reasoning above
about fences being reachable only via refusal/early-stop bypassing a forced tool does not carry over
unmodified; see ``TestConfiguredDefaultWireShape`` and the native happy-path case in
``TestWellFormedProviderResponse`` for what is actually verified about this model's wire shape.

BLAST RADIUS (CLAUDE.md rule 4, population measured -- AC 5)
------------------------------------------------------------
**This changes the parse path for every proposal phaze generates** -- one ``generate_batch`` call
per ``generate_proposals`` SAQ job (``tasks/proposal.py``), ``config.llm_batch_size`` files each,
default **10**, across the whole archive on every pipeline drain. There is no flag and no partial
rollout.

*What currently works that this could break:* well-formed completions, which are the overwhelming
majority. The defences are a LADDER -- rung 1 is the unmodified ``model_validate_json`` and every
later rung runs only after it has already raised -- so a valid completion cannot reach any new code.
*The tests that prove it still works:* ``TestWellFormedProviderResponse`` (both provider paths,
end-to-end through real litellm) and ``test_a_well_formed_completion_never_reaches_the_ladder``,
which asserts the fast path is taken by proving no extraction or salvage helper is consulted.

The second hazard is the opposite one: a defence that recovers too eagerly and returns a batch the
model never emitted. ``TestSalvageDiscardsNeverInfers`` is the guard on that, and the design rule
behind it is stated in ``_salvage_proposals``.

Before the change, a single malformed completion cost **5 LLM round trips** (``worker_max_retries``
= 4) and left all 10 files proposal-less until a re-click. After it, modes 1, 2 and 5a cost none of
that; modes 3 and 5b still do, and now say why in the log.
"""

from __future__ import annotations

import functools
import importlib.metadata
import json
from pathlib import Path
import re
import tomllib
from typing import Any, ClassVar
from unittest.mock import patch

import httpx
import litellm
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
import openai
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version
import pydantic
import pytest
from structlog.testing import capture_logs

from phaze.config_control import ControlSettings


# litellm starts a per-event-loop background logging worker on every ``acompletion``. pytest-asyncio
# tears the loop down before that worker drains, so litellm's own teardown emits a "coroutine ...
# was never awaited" RuntimeWarning per call. It is an artifact of litellm's internals meeting a
# per-test event loop, not of anything under test, and there is no public knob to disable it.
pytestmark = pytest.mark.filterwarnings("ignore:coroutine 'Logging.async_success_handler' was never awaited:RuntimeWarning")


# Three models, three different litellm code paths for the identical
# ``response_format=BatchProposalResponse`` kwarg phaze always sends -- named explicitly because the
# TESTS below split along exactly this boundary, not along "Anthropic vs OpenAI".
#
# CONFIGURED_DEFAULT_MODEL is read from ``ControlSettings`` itself, not restated as a literal here --
# restating it would let this file drift from the value it is supposed to be testing, which is
# exactly the defect phaze-hqa6y's dispatcher review found (the model string changed in
# ``config_control.py`` without the mocks in this file changing to match its real wire mechanism).
# Measured against installed litellm 1.100.1 (``MEASURED_LITELLM_MINOR`` below):
# ``litellm.get_optional_params(model=<model>, custom_llm_provider="anthropic",
# response_format=BatchProposalResponse)`` returns:
#   * ANTHROPIC_TOOL_CALL_MODEL  -> {"json_mode", "tool_choice", "tools"}, tool_choice a forced
#     ``json_tool_call``. This is the FALLBACK mechanism -- reachable if ``config.llm_model`` is ever
#     changed back to a Sonnet-4-family id -- and is what every pre-existing mock in this file below
#     actually exercises.
#   * CONFIGURED_DEFAULT_MODEL   -> {"json_mode", "output_format"}, no tool at all. This is native
#     Anthropic structured outputs, and is what ``config.llm_model`` actually takes today.
ANTHROPIC_TOOL_CALL_MODEL = "claude-sonnet-4-20250514"
CONFIGURED_DEFAULT_MODEL = ControlSettings.model_fields["llm_model"].default
OPENAI_MODEL = "gpt-4o"

# One valid proposal, as a plain dict. NEVER built from BatchProposalResponse: that is the whole
# defect this file exists to close. It is embedded into provider wire payloads below and only ever
# reaches the parser through litellm.
VALID_PROPOSALS: dict[str, Any] = {
    "proposals": [
        {
            "file_index": 0,
            "proposed_filename": "Artist - Event 2024 - Set (2024).mp3",
            "proposed_path": "Live/Artist/2024",
            "confidence": 0.91,
            "artist": "Artist",
            "event_name": "Event 2024",
            "reasoning": "Filename and tags agree on artist and event.",
        }
    ]
}
VALID_JSON = json.dumps(VALID_PROPOSALS)


# Provider wire payloads -- the Anthropic Messages API and OpenAI Chat Completions
# response schemas, hand-constructed (see EVIDENTIARY CLASS in the module docstring).


def anthropic_response(content: list[dict[str, Any]], *, model: str, stop_reason: str = "tool_use") -> dict[str, Any]:
    """A raw Anthropic ``/v1/messages`` response body.

    ``model`` is required (no default) so every call site below states, explicitly, which litellm
    code path it means to exercise -- ``ANTHROPIC_TOOL_CALL_MODEL`` or ``CONFIGURED_DEFAULT_MODEL``.
    """
    return {
        "id": "msg_01SeamE6",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 512, "output_tokens": 128},
    }


def anthropic_tool_use(payload: dict[str, Any], *, model: str = ANTHROPIC_TOOL_CALL_MODEL, stop_reason: str = "tool_use") -> dict[str, Any]:
    """The HAPPY provider shape for ``response_format`` on ``ANTHROPIC_TOOL_CALL_MODEL``: a forced ``json_tool_call``.

    litellm names the tool ``json_tool_call`` and forces it via ``tool_choice``; on the way back it
    unwraps ``input["values"]`` into ``message.content``. Reproducing that name and nesting is what
    makes this a provider payload rather than a phaze one. This shape is reachable ONLY on
    ``ANTHROPIC_TOOL_CALL_MODEL`` -- litellm never builds a forced tool for ``CONFIGURED_DEFAULT_MODEL``
    (see the constants comment above), so ``model`` defaults here rather than on ``anthropic_text``.
    """
    return anthropic_response(
        [{"type": "tool_use", "id": "toolu_01SeamE6", "name": "json_tool_call", "input": {"values": payload}}],
        model=model,
        stop_reason=stop_reason,
    )


def anthropic_text(text: str, *, model: str, stop_reason: str = "end_turn") -> dict[str, Any]:
    """A TEXT-only Anthropic response.

    On ``ANTHROPIC_TOOL_CALL_MODEL`` this is the shape that reopens fences and preambles (reachable
    via refusal/early-stop bypassing the forced tool). On ``CONFIGURED_DEFAULT_MODEL`` this is the
    ONLY shape a response ever takes, success or not, because native structured outputs never uses a
    tool at all. ``model`` has no default here precisely because which of those two meanings applies
    is the entire point of each call site.
    """
    return anthropic_response([{"type": "text", "text": text}], model=model, stop_reason=stop_reason)


def openai_response(choices: list[dict[str, Any]]) -> dict[str, Any]:
    """A raw OpenAI ``/v1/chat/completions`` response body."""
    return {
        "id": "chatcmpl-SeamE6",
        "object": "chat.completion",
        "created": 1_755_820_800,
        "model": OPENAI_MODEL,
        "choices": choices,
        "usage": {"prompt_tokens": 512, "completion_tokens": 128, "total_tokens": 640},
    }


def openai_message(content: str | None, *, finish_reason: str = "stop") -> dict[str, Any]:
    return openai_response([{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}])


# Driving the REAL litellm over a mocked socket


def _mock_transport(payload: dict[str, Any], status_code: int = 200, *, captured_requests: list[httpx.Request] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if captured_requests is not None:
            captured_requests.append(request)
        return httpx.Response(status_code, json=payload, headers={"content-type": "application/json"})

    return httpx.MockTransport(handler)


def _client_for(model: str, payload: dict[str, Any], *, captured_requests: list[httpx.Request] | None = None) -> Any:
    """The provider client litellm will use, wired to a transport that returns *payload*.

    Two client types, because litellm reaches the two providers through different stacks: Anthropic
    goes through litellm's own ``AsyncHTTPHandler``, OpenAI through the ``openai`` SDK. Both accept
    an httpx transport, so in each case everything above the socket is the production code path.

    ``captured_requests``, when given, receives every ``httpx.Request`` the transport actually saw --
    i.e. the real outgoing HTTP body litellm built, after its own request-transformation code has run
    (``AnthropicConfig.transform_request`` maps ``optional_params`` -- ``output_format`` included --
    straight into the JSON body). This is what item 1 of the phaze-hqa6y dispatcher review requires:
    pinning the wire body, not a litellm internal like ``get_optional_params``.
    """
    transport = _mock_transport(payload, captured_requests=captured_requests)
    if model == OPENAI_MODEL:
        return openai.AsyncOpenAI(api_key="sk-test-not-a-real-key", http_client=httpx.AsyncClient(transport=transport))
    handler = AsyncHTTPHandler()
    handler.client = httpx.AsyncClient(transport=transport)
    return handler


async def call_generate_batch(model: str, payload: dict[str, Any], *, captured_requests: list[httpx.Request] | None = None) -> Any:
    """Run ``ProposalService.generate_batch`` against a provider that returns *payload*.

    ``acompletion`` is patched only to bind ``client=`` -- it remains the real
    ``litellm.acompletion``, so litellm's request building, provider routing, response
    transformation and error mapping all execute exactly as in production.
    """
    from phaze.services.proposal import ProposalService

    service = ProposalService(model=model, prompt_template="Files:\n{files_json}", max_rpm=30)
    bound = functools.partial(litellm.acompletion, client=_client_for(model, payload, captured_requests=captured_requests))
    with patch("phaze.services.proposal.acompletion", bound):
        return await service.generate_batch([{"index": 0, "original_filename": "track.mp3"}])


@pytest.fixture(autouse=True)
def _provider_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """litellm refuses to build a request without a key, and the transport is mocked anyway.

    These are syntactically valid, semantically meaningless placeholders -- no request leaves the
    process (every call goes through ``httpx.MockTransport``).
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-a-real-key")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")


def _error_types(exc: pydantic.ValidationError) -> list[str]:
    return [error["type"] for error in exc.errors()]


def _parse_modes(captured: list[dict[str, Any]]) -> list[str]:
    """The ``parse_mode`` of every log event that carried one -- the field phaze-km2x6 counts."""
    return [event["parse_mode"] for event in captured if "parse_mode" in event]


# Baseline: the happy provider shape, on both paths


class TestWellFormedProviderResponse:
    """The control case. Without it, every failing assertion below could be a broken harness."""

    async def test_anthropic_forced_tool_call_parses(self) -> None:
        """The FALLBACK model's happy path: ``ANTHROPIC_TOOL_CALL_MODEL`` forces a ``json_tool_call``."""
        result = await call_generate_batch(ANTHROPIC_TOOL_CALL_MODEL, anthropic_tool_use(VALID_PROPOSALS, model=ANTHROPIC_TOOL_CALL_MODEL))

        assert len(result.proposals) == 1
        assert result.proposals[0].proposed_filename == "Artist - Event 2024 - Set (2024).mp3"
        assert result.proposals[0].confidence == pytest.approx(0.91)

    async def test_configured_default_native_structured_output_parses(self) -> None:
        """The CONFIGURED DEFAULT's actual happy path (phaze-hqa6y dispatcher review, item 2).

        ``CONFIGURED_DEFAULT_MODEL`` (``claude-sonnet-5``) never gets a forced tool call --
        litellm's ``get_optional_params`` returns only ``{"json_mode", "output_format"}`` for it
        (measured against installed litellm 1.100.1; no ``tools``/``tool_choice`` key at all). Its
        native-structured-output response is therefore a plain Anthropic **text** content block
        whose text IS the JSON, not a ``tool_use`` block -- the shape ``anthropic_text`` builds.
        This is the mock that was missing: every other happy-path test in this class exercises the
        fallback tool-call model or OpenAI, and neither is what production actually calls today.
        """
        result = await call_generate_batch(CONFIGURED_DEFAULT_MODEL, anthropic_text(VALID_JSON, model=CONFIGURED_DEFAULT_MODEL))

        assert len(result.proposals) == 1
        assert result.proposals[0].proposed_filename == "Artist - Event 2024 - Set (2024).mp3"
        assert result.proposals[0].confidence == pytest.approx(0.91)

    async def test_openai_json_content_parses(self) -> None:
        result = await call_generate_batch(OPENAI_MODEL, openai_message(VALID_JSON))

        assert len(result.proposals) == 1
        assert result.proposals[0].artist == "Artist"

    async def test_a_well_formed_completion_never_reaches_the_ladder(self) -> None:
        """The blast-radius guard: the fast path must stay the unmodified fast path.

        Asserted by proving the recovery helpers are never consulted, rather than by observing that
        the result happens to be right -- a defence that silently ran and happened to agree would
        pass the weaker check while still having changed the path for every proposal phaze makes.
        """
        from phaze.services import proposal as module

        with (
            patch.object(module, "_extract_json_span", side_effect=AssertionError("fast path must not extract")) as extract,
            patch.object(module, "_salvage_proposals", side_effect=AssertionError("fast path must not salvage")) as salvage,
        ):
            result = await call_generate_batch(OPENAI_MODEL, openai_message(VALID_JSON))

        assert len(result.proposals) == 1
        assert extract.call_count == 0
        assert salvage.call_count == 0

    async def test_a_clean_batch_is_not_marked_salvaged(self) -> None:
        from phaze.services.proposal import SalvagedBatchProposalResponse

        result = await call_generate_batch(OPENAI_MODEL, openai_message(VALID_JSON))

        assert not isinstance(result, SalvagedBatchProposalResponse)

    async def test_the_fixture_never_round_trips_through_the_consumer(self) -> None:
        """Guard on the guard: the bytes litellm hands the parser must not be phaze's own dump.

        This is what row E6 is about, so it is asserted rather than left to convention -- if someone
        later "simplifies" ``VALID_PROPOSALS`` into ``BatchProposalResponse(...).model_dump_json()``
        the whole file silently reverts to the defect it was written to close.
        """
        from phaze.services.proposal import BatchProposalResponse

        consumer_generated = BatchProposalResponse.model_validate(VALID_PROPOSALS).model_dump_json()

        assert isinstance(VALID_PROPOSALS, dict)
        assert consumer_generated != VALID_JSON


# The configured default's own wire shape (phaze-hqa6y dispatcher review, items 1 and 5)


class TestConfiguredDefaultWireShape:
    """What litellm actually sends over the wire for ``CONFIGURED_DEFAULT_MODEL``, captured whole.

    Item 1 of the dispatcher review: pin the OUTGOING request body, not a litellm internal.
    ``get_optional_params`` (used in the module docstring and the constants comment above to
    DECIDE which mechanism a model takes) is one hop upstream of the JSON that actually reaches
    Anthropic -- ``AnthropicConfig.transform_request`` still has to fold ``optional_params`` into
    the request body, and a defect there would be invisible to a test that only inspects
    ``get_optional_params``'s return value. These tests capture the real ``httpx.Request`` the
    mocked transport receives, via ``call_generate_batch(..., captured_requests=...)``, so the
    assertion is against what litellm actually built to send -- one layer closer to production than
    anywhere else in this file gets for this model.
    """

    async def test_the_outgoing_request_carries_native_output_format_and_no_forced_tool(self) -> None:
        captured: list[httpx.Request] = []

        await call_generate_batch(CONFIGURED_DEFAULT_MODEL, anthropic_text(VALID_JSON, model=CONFIGURED_DEFAULT_MODEL), captured_requests=captured)

        assert len(captured) == 1
        body = json.loads(captured[0].content)
        assert body["model"] == CONFIGURED_DEFAULT_MODEL
        assert "tools" not in body
        assert "tool_choice" not in body
        output_format = body["output_format"]
        assert output_format["type"] == "json_schema"
        assert output_format["schema"]["additionalProperties"] is False

    async def test_the_emitted_schema_uses_none_of_the_features_anthropic_structured_outputs_rejects(self) -> None:
        """Anthropic's ``output_format`` API 400s on several ordinary JSON Schema features.

        litellm's own ``AnthropicConfig.filter_anthropic_output_schema`` (installed litellm
        1.100.1) strips ``minimum``/``maximum``/``exclusiveMinimum``/``exclusiveMaximum``/
        ``multipleOf`` and several others before the schema ever reaches the wire -- so this test
        is not asserting phaze wrote a clean schema by hand, it is pinning that the SENT schema
        (post-filter, exactly what ``test_the_outgoing_request_carries_native_output_format_and_no_forced_tool``
        above also captures) stays clean. ``FileProposalResponse``'s own docstring on ``confidence``
        already records why no numeric constraint is declared in the first place: "constrained
        floats are not compatible with every supported LiteLLM provider."

        Recursive/external refs are checked by walking for ``$ref``/``$defs`` entirely -- phaze's
        schema nests ``FileProposalResponse`` inline rather than through a ``$defs`` indirection
        (measured directly against the emitted schema, not assumed), so a future self-referential or
        external ``$ref`` would be a real structural change this test is meant to catch, not a
        pre-existing shape it has to special-case around.
        """
        captured: list[httpx.Request] = []

        await call_generate_batch(CONFIGURED_DEFAULT_MODEL, anthropic_text(VALID_JSON, model=CONFIGURED_DEFAULT_MODEL), captured_requests=captured)

        schema = json.loads(captured[0].content)["output_format"]["schema"]

        forbidden_keys = {
            "$ref",
            "$defs",
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
            "multipleOf",
        }

        def _walk(node: Any) -> None:
            if isinstance(node, dict):
                present = forbidden_keys & node.keys()
                assert not present, f"schema node uses a feature Anthropic structured outputs rejects: {present} in {node}"
                for value in node.values():
                    _walk(value)
            elif isinstance(node, list):
                for item in node:
                    _walk(item)

        _walk(schema)


# Mode 1 -- markdown fences (now defended)


class TestMarkdownFences:
    """```json ... ``` around the payload. The single most common LLM JSON deviation."""

    FENCED = f"```json\n{VALID_JSON}\n```"

    async def test_anthropic_text_only_fenced_response_is_recovered(self) -> None:
        result = await call_generate_batch(ANTHROPIC_TOOL_CALL_MODEL, anthropic_text(self.FENCED, model=ANTHROPIC_TOOL_CALL_MODEL))

        assert len(result.proposals) == 1
        assert result.proposals[0].proposed_filename == "Artist - Event 2024 - Set (2024).mp3"

    async def test_openai_fenced_response_is_recovered(self) -> None:
        result = await call_generate_batch(OPENAI_MODEL, openai_message(self.FENCED))

        assert len(result.proposals) == 1

    async def test_bare_fence_without_a_language_tag_is_recovered(self) -> None:
        """``` with no ``json`` tag -- the other half of the fence family."""
        result = await call_generate_batch(OPENAI_MODEL, openai_message(f"```\n{VALID_JSON}\n```"))

        assert len(result.proposals) == 1

    async def test_recovery_is_logged_as_fenced_not_silently(self) -> None:
        """A recovered batch is still an abnormal completion and must leave a trace.

        Recovering silently would hide a prompt or model problem behind a green pipeline, which is
        the objection the "fail loudly" option was built on -- the defence answers it by recovering
        AND reporting, not by recovering quietly.
        """
        with capture_logs() as captured:
            await call_generate_batch(OPENAI_MODEL, openai_message(self.FENCED))

        assert "fenced" in _parse_modes(captured)

    async def test_a_fence_is_never_recovered_by_inventing_content(self) -> None:
        """Fence stripping is substring selection, so a fence around GARBAGE stays fatal."""
        from phaze.services.proposal import MalformedCompletionError

        with pytest.raises(MalformedCompletionError):
            await call_generate_batch(OPENAI_MODEL, openai_message("```json\nnot json at all\n```"))


# Mode 2 -- prose preamble (now defended)


class TestProsePreamble:
    """A conversational lead-in before the JSON -- "Here is the JSON you requested:" and friends."""

    PREAMBLED = f"Here is the JSON you requested:\n\n{VALID_JSON}"

    async def test_anthropic_text_only_preamble_is_recovered(self) -> None:
        result = await call_generate_batch(ANTHROPIC_TOOL_CALL_MODEL, anthropic_text(self.PREAMBLED, model=ANTHROPIC_TOOL_CALL_MODEL))

        assert len(result.proposals) == 1

    async def test_openai_preamble_is_recovered(self) -> None:
        result = await call_generate_batch(OPENAI_MODEL, openai_message(self.PREAMBLED))

        assert len(result.proposals) == 1

    async def test_trailing_prose_after_valid_json_is_recovered(self) -> None:
        """The mirror image -- valid JSON followed by commentary."""
        result = await call_generate_batch(OPENAI_MODEL, openai_message(f"{VALID_JSON}\n\nLet me know if you would like these adjusted."))

        assert len(result.proposals) == 1

    async def test_recovery_is_logged_as_preamble(self) -> None:
        with capture_logs() as captured:
            await call_generate_batch(OPENAI_MODEL, openai_message(self.PREAMBLED))

        assert "preamble" in _parse_modes(captured)


class TestWhyFenceStrippingLooksDeadOnTheConfiguredModel:
    """Why modes 1/2 are near-unreachable on ``ANTHROPIC_TOOL_CALL_MODEL``, so nobody deletes the defence.

    **The class name is now inaccurate and is kept anyway** -- it is a pinned node id in
    ``tests/review/capabilities/scenario_node_map.tsv``, which a change-selected gate run
    (``just check-fast`` / ``scripts/select_impacted_tests.py``) resolves by exact path, so
    renaming it here without also updating that map risks silently dropping this class from
    selected runs. Read "the configured model" below as ``ANTHROPIC_TOOL_CALL_MODEL``
    (``claude-sonnet-4-20250514``) -- **NOT** ``config.llm_model`` / ``CONFIGURED_DEFAULT_MODEL``
    (``claude-sonnet-5``), which this class does not exercise at all.

    Measured in half 1, and true of ``ANTHROPIC_TOOL_CALL_MODEL`` only: litellm turns
    ``response_format`` into a FORCED ``json_tool_call`` and unwraps the tool arguments into
    ``message.content`` as ``json.dumps(args)``. A fence cannot survive that, so on
    ``ANTHROPIC_TOOL_CALL_MODEL`` the stripping rung will essentially never fire.

    Three things reopen it, and each is ordinary rather than exotic:

    1. a **refusal or a safety stop**, which returns a text block and no tool call;
    2. an **early stop** before the tool block is emitted, same shape;
    3. a **model switch** -- ``config.llm_model`` is one setting, and every non-Anthropic path
       carries raw string content where a fence survives intact. As of phaze-hqa6y a switch to the
       CONFIGURED DEFAULT is also such a case, though by an entirely different mechanism: on
       ``CONFIGURED_DEFAULT_MODEL`` there is no tool call to bypass, because litellm never builds
       one for that model -- every response, success or not, is already the text shape. See
       ``TestConfiguredDefaultWireShape`` and ``TestWellFormedProviderResponse`` for what is
       actually verified there; this class says nothing about it.

    The test below pins mechanism (1)/(2) on ``ANTHROPIC_TOOL_CALL_MODEL``: a text-only Anthropic
    reply really does arrive with the fence intact, so the defence has live work to do whenever
    ``config.llm_model`` names that model.
    """

    async def test_a_text_only_anthropic_reply_delivers_the_fence_intact(self) -> None:
        with capture_logs() as captured:
            result = await call_generate_batch(
                ANTHROPIC_TOOL_CALL_MODEL, anthropic_text(f"```json\n{VALID_JSON}\n```", model=ANTHROPIC_TOOL_CALL_MODEL)
            )

        assert len(result.proposals) == 1
        assert "fenced" in _parse_modes(captured)

    async def test_the_forced_tool_call_path_never_carries_a_fence(self) -> None:
        """The complement: on the tool-call path the content is already clean, so no rung fires."""
        with capture_logs() as captured:
            result = await call_generate_batch(ANTHROPIC_TOOL_CALL_MODEL, anthropic_tool_use(VALID_PROPOSALS, model=ANTHROPIC_TOOL_CALL_MODEL))

        assert len(result.proposals) == 1
        assert _parse_modes(captured) == []


# Mode 3 -- content is None (now a legible error)


class TestContentIsNone:
    """The mode whose stated exception type was wrong. See the module docstring's corrections."""

    async def test_content_none_raises_validation_error_not_type_error(self) -> None:
        """The TypeError claim was a PROPAGATED INFERENCE, and measurement refuted it.

        "``content=None`` raises TypeError, not ValidationError -- a different except clause
        entirely" travelled from the ``phaze-d2hgv.6`` seam inventory into the phaze-02v1s bead
        description and from there into the dispatcher's brief, gaining apparent authority at every
        hop, and nobody ran it. Measured against pydantic 2.13.4 it is false:
        ``model_validate_json(None)`` raises ``pydantic.ValidationError`` with error type
        ``json_type``, which subclasses ``ValueError`` and is NOT a ``TypeError``.

        Both halves are asserted, and the negative half is the load-bearing one -- an ``except
        TypeError`` guard written to the inventory's claim would never have fired, and this test is
        what stands between the next reader and repeating the mistake.

        This asserts the raw pydantic behaviour deliberately, not phaze's wrapper: it is the
        DEPENDENCY's contract that was mis-stated, so a pydantic upgrade that reintroduced TypeError
        must fail here even though ``_parse_completion`` no longer relies on the distinction.
        """
        from phaze.services.proposal import BatchProposalResponse

        with pytest.raises(pydantic.ValidationError) as exc_info:
            BatchProposalResponse.model_validate_json(None)  # type: ignore[arg-type]

        assert _error_types(exc_info.value) == ["json_type"]
        assert not isinstance(exc_info.value, TypeError)
        assert isinstance(exc_info.value, ValueError)

    async def test_anthropic_empty_content_array_raises_a_legible_error(self) -> None:
        """``max_tokens`` reached before any block was emitted.

        litellm builds ``content=merged_text or None``, so an empty ``content`` array with no tool
        call becomes ``None`` -- not ``""``.
        """
        from phaze.services.proposal import MalformedCompletionError

        with pytest.raises(MalformedCompletionError) as exc_info:
            await call_generate_batch(ANTHROPIC_TOOL_CALL_MODEL, anthropic_response([], model=ANTHROPIC_TOOL_CALL_MODEL, stop_reason="max_tokens"))

        assert exc_info.value.mode == "content_none"

    async def test_openai_null_content_raises_a_legible_error(self) -> None:
        """``"content": null`` is in-contract for OpenAI (it is how a pure tool-call reply looks)."""
        from phaze.services.proposal import MalformedCompletionError

        with pytest.raises(MalformedCompletionError) as exc_info:
            await call_generate_batch(OPENAI_MODEL, openai_message(None))

        assert exc_info.value.mode == "content_none"

    async def test_empty_string_content_is_reported_as_its_own_mode(self) -> None:
        """``""`` is a different provider event from ``null`` and stays distinguishable in the log."""
        from phaze.services.proposal import MalformedCompletionError

        with pytest.raises(MalformedCompletionError) as exc_info:
            await call_generate_batch(OPENAI_MODEL, openai_message(""))

        assert exc_info.value.mode == "content_empty"

    async def test_absent_content_is_never_turned_into_an_empty_batch(self) -> None:
        """The silent-success hazard, asserted directly.

        Returning ``BatchProposalResponse(proposals=[])`` here would let the SAQ job report
        ``status: ok, count: 0`` and hide a broken prompt behind a green pipeline. It must raise.
        """
        from phaze.services.proposal import MalformedCompletionError

        with pytest.raises(MalformedCompletionError):
            await call_generate_batch(OPENAI_MODEL, openai_message(None))

    async def test_the_failure_is_logged_with_the_mode(self) -> None:
        from phaze.services.proposal import MalformedCompletionError

        with capture_logs() as captured, pytest.raises(MalformedCompletionError):
            await call_generate_batch(OPENAI_MODEL, openai_message(None))

        assert "content_none" in _parse_modes(captured)


# Mode 4 -- empty choices list (handled by litellm, unchanged)


class TestEmptyChoices:
    """The one mode already handled -- by litellm, which is a pinned dependency, so pin it here."""

    async def test_openai_empty_choices_is_raised_by_litellm_before_phaze_indexes_it(self) -> None:
        """No ``IndexError``: litellm refuses the response inside ``acompletion``.

        Asserted at the type litellm actually raises rather than at ``Exception``, because the whole
        value of this case is that ``response.choices[0]`` is never reached. If a future litellm
        stopped guarding this, the raise would become ``IndexError`` from ``proposal.py`` and this
        test would go red -- which is precisely the notification wanted.

        Measured at 1.97.0 and **re-measured at 1.98.0** (phaze-o6wg7), the latter at the mechanism
        rather than the outcome: the traceback's deepest frame is litellm's own
        ``exception_mapping_utils.py``, confirming the raise happens inside ``acompletion`` and not
        at phaze's indexing. That distinction is the entire content of this test -- an
        ``InternalServerError`` raised anywhere else would satisfy the assertion below while
        invalidating the claim, so re-verify the frame, not just the type, on the next bump.
        """
        with pytest.raises(litellm.InternalServerError) as exc_info:
            await call_generate_batch(OPENAI_MODEL, openai_response([]))

        assert "choices" in str(exc_info.value)

    async def test_the_guard_lives_in_litellm_not_in_phaze(self) -> None:
        """The complement: phaze's own code has no length check, so it depends on the pin holding."""
        import inspect

        from phaze.services.proposal import ProposalService

        source = inspect.getsource(ProposalService.generate_batch)
        assert "response.choices[0]" in source
        assert "len(response.choices)" not in source


# Mode 5a -- truncation costing FIELDS: salvaged


class TestModeFiveASalvage:
    """Anthropic's tool ``input`` is a parsed object, so truncation costs fields, not syntax."""

    PARTIAL_ITEM: ClassVar[dict[str, Any]] = {
        "file_index": 9,
        "proposed_filename": "Artist - Event 2024 - Truncated.mp3",
        "confidence": 0.4,
    }

    def _mixed_batch(self, good_count: int = 9) -> dict[str, Any]:
        good = VALID_PROPOSALS["proposals"][0]
        items: list[dict[str, Any]] = [{**good, "file_index": index} for index in range(good_count)]
        items.append(self.PARTIAL_ITEM)
        return {"proposals": items}

    async def test_anthropic_truncated_tool_input_keeps_the_complete_items(self) -> None:
        result = await call_generate_batch(
            ANTHROPIC_TOOL_CALL_MODEL, anthropic_tool_use(self._mixed_batch(), model=ANTHROPIC_TOOL_CALL_MODEL, stop_reason="max_tokens")
        )

        assert len(result.proposals) == 9
        assert [proposal.file_index for proposal in result.proposals] == list(range(9))

    async def test_the_batch_is_marked_salvaged_not_left_looking_clean(self) -> None:
        """A salvaged batch must be distinguishable from a clean one BY THE CALLER, not only in a log.

        This is the "discard, never infer" corollary: nine good proposals returned as though the
        model had emitted exactly nine is a plausible-looking result produced from a reply it never
        finished. ``store_proposals`` tolerates the gap, so nothing downstream errors -- which is
        exactly why the marking has to be structural.
        """
        from phaze.services.proposal import BatchProposalResponse, SalvagedBatchProposalResponse

        result = await call_generate_batch(
            ANTHROPIC_TOOL_CALL_MODEL, anthropic_tool_use(self._mixed_batch(), model=ANTHROPIC_TOOL_CALL_MODEL, stop_reason="max_tokens")
        )

        assert isinstance(result, SalvagedBatchProposalResponse)
        assert isinstance(result, BatchProposalResponse)
        assert result.discarded_positions == [9]

    async def test_salvage_is_logged_with_what_it_discarded(self) -> None:
        with capture_logs() as captured:
            await call_generate_batch(
                ANTHROPIC_TOOL_CALL_MODEL, anthropic_tool_use(self._mixed_batch(), model=ANTHROPIC_TOOL_CALL_MODEL, stop_reason="max_tokens")
            )

        assert "item_invalid" in _parse_modes(captured)
        salvage_events = [event for event in captured if event.get("parse_mode") == "item_invalid"]
        assert salvage_events[0]["discarded_positions"] == [9]
        assert salvage_events[0]["kept"] == 9

    async def test_the_salvage_marker_does_not_change_the_request_schema(self) -> None:
        """``BatchProposalResponse`` doubles as the ``response_format`` schema sent to the provider.

        The salvage marker is a SUBCLASS for exactly this reason: a field added to the parent would
        alter the JSON schema in every prompt phaze sends -- a change to the LLM INPUT smuggled in
        under a change to output handling.
        """
        from phaze.services.proposal import BatchProposalResponse

        assert set(BatchProposalResponse.model_fields) == {"proposals"}


class TestSalvageDiscardsNeverInfers:
    """The guard against the failure mode that is worse than losing a proposal."""

    async def test_a_discarded_item_is_dropped_whole_never_defaulted(self) -> None:
        """No field of a bad item may reappear -- not defaulted, not carried from a sibling.

        The batch below has one complete proposal and one missing ``reasoning`` and ``confidence``.
        A salvage that filled those in would produce a proposal the operator could approve for a
        rename the model never actually justified.
        """
        good = VALID_PROPOSALS["proposals"][0]
        batch = {"proposals": [{**good, "file_index": 0}, {"file_index": 1, "proposed_filename": "Invented.mp3"}]}

        result = await call_generate_batch(OPENAI_MODEL, openai_message(json.dumps(batch)))

        assert [proposal.file_index for proposal in result.proposals] == [0]
        assert "Invented.mp3" not in [proposal.proposed_filename for proposal in result.proposals]

    async def test_kept_items_are_byte_for_byte_what_the_model_emitted(self) -> None:
        """Salvage must not rewrite the survivors while removing their neighbour."""
        good = VALID_PROPOSALS["proposals"][0]
        batch = {"proposals": [{**good, "file_index": 0}, {"file_index": 1}]}

        result = await call_generate_batch(OPENAI_MODEL, openai_message(json.dumps(batch)))

        kept = result.proposals[0]
        assert kept.proposed_filename == good["proposed_filename"]
        assert kept.proposed_path == good["proposed_path"]
        assert kept.confidence == pytest.approx(good["confidence"])
        assert kept.reasoning == good["reasoning"]
        assert kept.artist == good["artist"]

    async def test_an_all_bad_batch_raises_rather_than_returning_nothing(self) -> None:
        """Salvaging zero items is not a success and must not read as an empty batch."""
        from phaze.services.proposal import MalformedCompletionError

        batch = {"proposals": [{"file_index": 0}, {"file_index": 1}]}

        with pytest.raises(MalformedCompletionError) as exc_info:
            await call_generate_batch(OPENAI_MODEL, openai_message(json.dumps(batch)))

        assert exc_info.value.mode == "schema_invalid"

    async def test_an_empty_proposals_list_is_left_alone_not_reported_as_salvage(self) -> None:
        """``{"proposals": []}`` is VALID output -- the model saying it proposes nothing.

        It parses on rung 1 and must never be relabelled as a salvage; mislabelling it would put a
        false ``item_invalid`` into the very log phaze-km2x6 is gated on counting.
        """
        from phaze.services.proposal import SalvagedBatchProposalResponse

        with capture_logs() as captured:
            result = await call_generate_batch(OPENAI_MODEL, openai_message(json.dumps({"proposals": []})))

        assert result.proposals == []
        assert not isinstance(result, SalvagedBatchProposalResponse)
        assert _parse_modes(captured) == []


# Mode 5b -- truncation costing SYNTAX: deliberately NOT repaired (phaze-km2x6)


class TestModeFiveBIsNotRepaired:
    """Mode 5b stays fatal BY OPERATOR SCOPE, and this file is what keeps it that way.

    The operator's note, verbatim and entire: "let's create a new bead for 5b, bump that to P3, but
    don't block closure of this bead on that work." That bead is ``phaze-km2x6`` [P3].

    These cases assert the CURRENT behaviour so phaze-km2x6 has a baseline to change, and they are
    deliberately not weakened. Two reasons a partial repairer must not creep in here:

    * phaze-km2x6 is gated on reading these logs to answer "has 5b ever actually fired?". A
      repairer landed here would silently make that question unanswerable.
    * A wrong repair produces a plausible VALID document with WRONG content -- a silent bad proposal
      an operator might approve, which is the one outcome worse than losing the batch.
    """

    TRUNCATED = VALID_JSON[: len(VALID_JSON) // 2]

    async def test_openai_truncated_content_still_fails_the_batch(self) -> None:
        from phaze.services.proposal import MalformedCompletionError

        with pytest.raises(MalformedCompletionError) as exc_info:
            await call_generate_batch(OPENAI_MODEL, openai_message(self.TRUNCATED, finish_reason="length"))

        assert exc_info.value.mode == "truncated"

    async def test_the_underlying_pydantic_error_is_preserved_on_the_cause(self) -> None:
        """The wrapper adds a mode; it must not destroy the diagnosis underneath it."""
        from phaze.services.proposal import MalformedCompletionError

        with pytest.raises(MalformedCompletionError) as exc_info:
            await call_generate_batch(OPENAI_MODEL, openai_message(self.TRUNCATED, finish_reason="length"))

        cause = exc_info.value.__cause__
        assert isinstance(cause, pydantic.ValidationError)
        assert _error_types(cause) == ["json_invalid"]

    async def test_truncation_is_detected_without_a_finish_reason(self) -> None:
        """Not every provider reports ``finish_reason`` faithfully, so the EOF signal backs it up."""
        from phaze.services.proposal import MalformedCompletionError

        with pytest.raises(MalformedCompletionError) as exc_info:
            await call_generate_batch(OPENAI_MODEL, openai_message(self.TRUNCATED, finish_reason="stop"))

        assert exc_info.value.mode == "truncated"

    async def test_mode_5b_is_distinguishable_from_5a_and_from_a_fence_in_the_log(self) -> None:
        """phaze-km2x6's gating question must be answerable from the logs without guessing.

        The three modes are asserted TOGETHER rather than in separate tests, because the property
        that matters is that they differ from one another -- three passing tests that each accept
        the same string would not catch a collapse.
        """
        from phaze.services.proposal import MalformedCompletionError

        good = VALID_PROPOSALS["proposals"][0]
        mixed = {"proposals": [{**good, "file_index": 0}, {"file_index": 1}]}

        with capture_logs() as truncated_logs, pytest.raises(MalformedCompletionError):
            await call_generate_batch(OPENAI_MODEL, openai_message(self.TRUNCATED, finish_reason="length"))
        with capture_logs() as salvage_logs:
            await call_generate_batch(OPENAI_MODEL, openai_message(json.dumps(mixed)))
        with capture_logs() as fence_logs:
            await call_generate_batch(OPENAI_MODEL, openai_message(f"```json\n{VALID_JSON}\n```"))

        modes = (_parse_modes(truncated_logs)[0], _parse_modes(salvage_logs)[0], _parse_modes(fence_logs)[0])

        assert modes == ("truncated", "item_invalid", "fenced")
        assert len(set(modes)) == 3

    async def test_the_log_carries_a_tail_preview_so_truncation_is_visible(self) -> None:
        """A head-only preview of a long reply cut at ``max_tokens`` looks identical to a healthy one."""
        from phaze.services.proposal import MalformedCompletionError

        long_truncated = json.dumps({"proposals": [VALID_PROPOSALS["proposals"][0]] * 12})[:900]

        with capture_logs() as captured, pytest.raises(MalformedCompletionError):
            await call_generate_batch(OPENAI_MODEL, openai_message(long_truncated, finish_reason="length"))

        event = next(item for item in captured if item.get("parse_mode") == "truncated")
        assert event["content_preview"].endswith(long_truncated[-40:])
        assert event["content_len"] == len(long_truncated)

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param([VALID_PROPOSALS["proposals"][0]], id="array-of-objects"),
            pytest.param(["Artist - Event 2024 - Set (2024).mp3"], id="array-of-filenames"),
        ],
    )
    async def test_a_bare_array_instead_of_the_object_is_not_salvaged(self, payload: Any) -> None:
        """The model returning a LIST rather than ``{"proposals": [...]}`` -- a real schema slip.

        Salvage requires the outer document to be the shape it claims to be. Reaching into a bare
        array and treating it AS the proposals list would be inferring the model's intent, so it is
        refused: the batch fails and the log says ``schema_invalid``, not ``item_invalid``.

        Both array shapes are exercised because they take DIFFERENT routes to the same refusal. The
        array of objects contains braces, so span extraction pulls out the first object and salvage
        rejects it for having no ``proposals`` key; the array of bare strings has no braces at all,
        so extraction declines and salvage rejects the top-level list itself.
        """
        from phaze.services.proposal import MalformedCompletionError

        with pytest.raises(MalformedCompletionError) as exc_info:
            await call_generate_batch(OPENAI_MODEL, openai_message(json.dumps(payload)))

        assert exc_info.value.mode == "schema_invalid"

    async def test_a_proposals_key_that_is_not_a_list_is_not_salvaged(self) -> None:
        """``{"proposals": "..."}`` -- the right key, the wrong type. Nothing to iterate, so refuse."""
        from phaze.services.proposal import MalformedCompletionError

        with pytest.raises(MalformedCompletionError) as exc_info:
            await call_generate_batch(OPENAI_MODEL, openai_message(json.dumps({"proposals": "one proposal, actually"})))

        assert exc_info.value.mode == "schema_invalid"

    async def test_an_empty_fence_recovers_nothing_and_stays_fatal(self) -> None:
        """A fence containing nothing at all -- extraction must decline rather than return ``""``."""
        from phaze.services.proposal import MalformedCompletionError

        with pytest.raises(MalformedCompletionError):
            await call_generate_batch(OPENAI_MODEL, openai_message("```json\n\n```"))

    async def test_no_json_repair_helper_exists_in_the_module(self) -> None:
        """A structural guard on the scope boundary, not a style preference.

        If someone adds a repairer while phaze-km2x6 is still open, this fails and forces the
        conversation about that bead's gating question rather than letting the capability arrive
        unannounced.
        """
        import inspect

        from phaze.services import proposal as module

        source = inspect.getsource(module)
        for forbidden in ("json_repair", "repair_json", "_repair_truncated"):
            assert forbidden not in source


# The pin the whole file rests on


# The litellm minor line every verdict in this module was measured against -- originally 1.97
# (``phaze-02v1s``), re-measured at 1.98 on 2026-08-23 (``phaze-o6wg7``), re-measured at 1.100 on
# 2026-09-11 (``phaze-dkqor``, all 48 verdict tests re-run unmodified against real litellm 1.100.1
# and found identical), re-measured at 1.101 on 2026-12-23 (PR #856, the CVE-2026-89032 raise: all 51
# verdict tests re-run unmodified against real litellm 1.101.3 and found identical; mode 4 re-checked
# at the frame -- the deepest frame is still litellm's ``exception_mapping_utils.py`` with
# ``acompletion`` on the stack -- and ``get_optional_params`` still returns the forced
# ``json_tool_call`` for ANTHROPIC_TOOL_CALL_MODEL and ``output_format`` with no tool for
# CONFIGURED_DEFAULT_MODEL); see the module docstring's version note. **This is THIS FILE'S OWN
# provenance, not a copy of pyproject's pin string.** Editing it is the act of claiming a
# re-measurement, which is why it is a hand-maintained literal and why it is not derived from
# anything. Never "fix" a failure below by bumping it without re-running the verdicts.
MEASURED_LITELLM_MINOR = (1, 101)

# The compromised litellm releases (March 2026 supply-chain attack; CLAUDE.md, and the comment on the
# pin in pyproject.toml). The floor must stay clear of these forever.
COMPROMISED_LITELLM_RELEASES = (Version("1.82.7"), Version("1.82.8"))


def _litellm_requirement(dependencies: list[str]) -> Requirement:
    """The single ``litellm`` entry in a ``[project] dependencies`` list, parsed."""
    litellm_reqs = [req for req in (Requirement(dep) for dep in dependencies) if canonicalize_name(req.name) == "litellm"]
    assert len(litellm_reqs) == 1, f"expected exactly one litellm entry in [project] dependencies, found {litellm_reqs!r}"
    return litellm_reqs[0]


def _project_dependencies() -> list[str]:
    pyproject = next(parent / "pyproject.toml" for parent in Path(__file__).resolve().parents if (parent / "pyproject.toml").is_file())
    deps: list[str] = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["dependencies"]
    return deps


def _assert_pin_confines_one_vetted_minor(requirement: Requirement) -> None:
    """The supply-chain POLICY, as a shape. Shared by the guard and by its discrimination test.

    Extracted so the discrimination test below can drive **this exact code** with a deliberately
    broken pin instead of re-implementing the checks inline -- a discrimination test that restates
    the loop it is meant to discriminate proves only that it agrees with itself.
    """
    bounds = {spec.operator: Version(spec.version) for spec in requirement.specifier}

    assert ">=" in bounds, f"litellm must keep a `>=` floor; got {str(requirement.specifier)!r} (CLAUDE.md: pin the exact minor line)"
    assert "<" in bounds, (
        f"litellm must keep a `<` ceiling; got {str(requirement.specifier)!r}. A floor with no ceiling lets uv resolve any "
        "future minor, and pyproject records that this cap is the ONLY control on this package since the exclude-newer "
        "cooldown was removed (2026-08-04)."
    )

    floor, ceiling = bounds[">="], bounds["<"]
    assert (ceiling.major, ceiling.minor) == (floor.major, floor.minor + 1), (
        f"the litellm cap must be the NEXT minor after the floor, confining uv to one vetted line; got "
        f"{str(requirement.specifier)!r}. A cap spanning several minors re-admits unvetted releases, which is the control "
        "CLAUDE.md mandates after the March 2026 attack on 1.82.7/1.82.8."
    )
    assert all(floor > bad for bad in COMPROMISED_LITELLM_RELEASES), (
        f"the litellm floor {floor} is not clear of the compromised releases {[str(v) for v in COMPROMISED_LITELLM_RELEASES]} "
        "(March 2026 supply-chain attack)."
    )


def _assert_is_the_measured_minor(requirement: Requirement, installed: Version) -> None:
    """The TRIPWIRE. Shared by the guard and by its discrimination test, for the same reason."""
    pinned_floor = next(Version(spec.version) for spec in requirement.specifier if spec.operator == ">=")
    measured = ".".join(str(part) for part in MEASURED_LITELLM_MINOR)

    diagnosis = (
        "\n\nIF THIS FILE IS NOT IN YOUR DIFF, THIS IS NOT YOUR BEAD (phaze-yqcgv). The litellm pin moved and this module's "
        "guard has not been re-measured yet; `git log -1 --format=%h -- pyproject.toml` names who moved it.\n"
        f"The verdicts in this module were measured against litellm {measured}.x and are NOT known to hold on any other "
        "minor -- mode 4 in particular ('an empty `choices` list is already handled') is true only because litellm raises "
        "InternalServerError inside `acompletion`, which is a property of the pinned version.\n"
        "The fix is to RE-MEASURE the verdicts against the new minor and then update MEASURED_LITELLM_MINOR, exactly as "
        "phaze-o6wg7 did. Bumping the constant alone banks an unverified claim (ADR-0012 (verification fidelity and operator attribution))."
    )

    assert (pinned_floor.major, pinned_floor.minor) == MEASURED_LITELLM_MINOR, (
        f"pyproject pins litellm at {pinned_floor}, but this module's verdicts were measured against {measured}.x.{diagnosis}"
    )
    assert (installed.major, installed.minor) == MEASURED_LITELLM_MINOR, (
        f"the installed litellm is {installed}, but this module's verdicts were measured against {measured}.x. The pin says "
        f"{str(requirement.specifier)!r}, so either the environment has drifted from the lockfile (`uv sync`) or the lock "
        f"has drifted from pyproject.{diagnosis}"
    )


def test_the_litellm_pin_confines_uv_to_one_vetted_minor_line() -> None:
    """The supply-chain POLICY, asserted as a shape so it cannot go stale.

    litellm had a supply-chain attack (malicious 1.82.7/1.82.8, March 2026) and ships frequent
    breaking minors, so CLAUDE.md mandates pinning the exact minor line and raising the cap only
    after vetting. pyproject's own comment records that this cap is now the **only** control on this
    package -- the repo-wide ``exclude-newer`` cooldown was removed on 2026-08-04, so there is no
    waiting window behind it.

    Every assertion here is about the pin's SHAPE, so a deliberate, vetted bump passes this test
    without editing it. What fails is the shape actually going wrong: the ceiling being dropped
    (``litellm>=1.98.0``), the cap being widened to span several minors, the pin being deleted, or
    the floor sliding back onto the compromised line. None of those is detectable by a test that
    knows only one hard-coded version string -- which is why this test exists alongside
    ``test_litellm_pin_is_unchanged`` rather than inside it.
    """
    _assert_pin_confines_one_vetted_minor(_litellm_requirement(_project_dependencies()))


def test_litellm_pin_is_unchanged() -> None:
    """AC 6, and load-bearing for mode 4 -- the TRIPWIRE half.

    The pin is separately what makes "empty ``choices`` is already handled" true: that guarantee
    lives in litellm, not in phaze. Moving the pin invalidates several of this file's verdicts, so it
    fails here rather than silently.

    **This test has already done its job once, and the record of that is the reason to keep it.** It
    was written against ``>=1.97.0,<1.98.0``; the aiobotocore 3.x upgrade moved the pin to
    ``>=1.98.0,<1.99.0`` (litellm 1.98 requires boto3 >=1.43.1) and this assertion turned main red
    rather than letting five measured verdicts be re-baselined onto a version none of them had been
    measured against. ``phaze-o6wg7`` then re-measured all five and found them identical -- see the
    module docstring's version note.

    So the correct response to this test failing is **re-measure, then update
    ``MEASURED_LITELLM_MINOR``** -- never relax it to a substring match, a range spanning minors, or
    a floor with no ceiling. Each of those turns a forcing question into a silent assumption, and the
    pin's *shape* is guarded independently by
    ``test_the_litellm_pin_confines_uv_to_one_vetted_minor_line``, so relaxing this one would not
    even buy the silence it was reaching for.

    **What phaze-85zxu changed, and why a literal is still here.** This used to assert
    ``"litellm>=1.98.0,<1.99.0" in dependencies`` -- a verbatim copy of pyproject's pin string. That
    made the guard a second copy of the value it guarded, so it could go stale, and did: it spent a
    23-minute gate slot of a seat whose diff was one ADR plus three comment-only edits. The literal
    that remains is a different kind of thing. ``MEASURED_LITELLM_MINOR`` is this file's record of
    *which litellm its own evidence was taken against* -- a fact no other file states, so there is
    nothing to derive it from and nothing for it to drift against. The pin itself is now read and
    parsed rather than restated. The tripwire is also strictly wider than the string comparison was:
    it fires on the INSTALLED distribution too, catching a lockfile or an environment that has
    drifted off the pinned line, which a comparison against pyproject text never could.
    """
    _assert_is_the_measured_minor(
        _litellm_requirement(_project_dependencies()),
        Version(importlib.metadata.version("litellm")),
    )


@pytest.mark.parametrize(
    ("dependency", "expected_message"),
    [
        ("litellm>=1.98.0", "must keep a `<` ceiling"),
        ("litellm>=1.98.0,<2.0.0", "must be the NEXT minor after the floor"),
        ("litellm<1.99.0", "must keep a `>=` floor"),
        ("litellm>=1.82.7,<1.83.0", "not clear of the compromised releases"),
    ],
)
def test_the_pin_shape_guard_rejects_every_way_the_pin_can_be_widened(dependency: str, expected_message: str) -> None:
    """The pin-shape guard actually discriminates -- it is not vacuously green.

    A guard is worth only what it rejects, and a shape assertion is much easier to write vacuously
    than a string comparison is: ``str(specifier)`` is truthy for every pin ever written, so a guard
    that merely *parsed* the specifier would pass on all four rows below. Each row is a real way this
    pin has been or could be loosened, and each must fail for its OWN reason -- hence asserting on
    the message, not just on the raise.

    This drives ``_assert_pin_confines_one_vetted_minor`` directly rather than re-deriving the checks
    here. Re-implementing them would make this test agree with a copy of the guard instead of with
    the guard, which is the same defect the guard itself was fixed for (phaze-85zxu), one level up.
    """
    requirement = _litellm_requirement([dependency, "fastapi>=0.141.1"])
    with pytest.raises(AssertionError, match=re.escape(expected_message)):
        _assert_pin_confines_one_vetted_minor(requirement)


def test_the_pin_shape_guard_accepts_a_deliberate_vetted_bump() -> None:
    """The other half of discrimination: the guard must not fire on the change it exists to allow.

    This is the property the old string comparison did NOT have and the whole reason it drifted. A
    future vetted raise to 1.99 needs no edit to the shape guard -- only to
    ``MEASURED_LITELLM_MINOR``, which is a deliberate claim that the verdicts were re-measured.
    """
    _assert_pin_confines_one_vetted_minor(_litellm_requirement(["litellm>=1.99.0,<1.100.0"]))
    _assert_pin_confines_one_vetted_minor(_litellm_requirement(["litellm>=2.4.0,<2.5.0"]))


def test_the_tripwire_fires_when_the_installed_litellm_leaves_the_measured_line() -> None:
    """The INSTALLED half of the tripwire discriminates too.

    The pyproject half is exercised every time the pin moves; this half only fires when the lock or
    the environment drifts off it, which no gate run will produce on its own. Without this test that
    assertion would be permanently un-exercised -- present, plausible, and unmeasured, which is the
    evidentiary class CLAUDE.md's M/I convention exists to keep apart.
    """
    requirement = _litellm_requirement(_project_dependencies())
    drifted = Version(f"{MEASURED_LITELLM_MINOR[0]}.{MEASURED_LITELLM_MINOR[1] + 1}.0")

    with pytest.raises(AssertionError, match=re.escape("the installed litellm is")):
        _assert_is_the_measured_minor(requirement, drifted)
