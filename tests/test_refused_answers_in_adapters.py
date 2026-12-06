"""Every provider adapter: an answer that is not JSON is returned as written (so the runtime
refuses it as invalid output, keeps it and, where the pack allows, asks once more), and a second
try after a refusal tells the provider why. A first try's request is unchanged."""

import json
from collections.abc import Callable

import httpx
import pytest

from conclave.reviewers.anthropic import AnthropicMessagesProvider
from conclave.reviewers.gemini import GeminiInteractionsProvider
from conclave.reviewers.openai import OpenAIResponsesProvider
from conclave.reviewers.runtime import ProviderRegistryRuntime, ReviewerOutputRejectedError
from conclave.reviewers.vercel_gateway import VercelGatewayProvider
from tests import test_anthropic_provider as anthropic_tests
from tests import test_gemini_provider as gemini_tests
from tests import test_openai_provider as openai_tests

NOT_JSON = 'Here is my brief: {"category": "collect_more_data", oops'


def _with_text(document: object, text: str) -> object:
    """The provider document with the model's JSON text replaced by ``text``."""
    if isinstance(document, dict):
        return {key: _with_text(value, text) for key, value in document.items()}
    if isinstance(document, list):
        return [_with_text(value, text) for value in document]
    if isinstance(document, str) and document.startswith('{"category"'):
        return text
    return document


ADAPTERS: dict[str, tuple[str, Callable, Callable, Callable]] = {
    "openai": (
        "openai",
        lambda client: OpenAIResponsesProvider(api_key="k", client=client),
        openai_tests._call,
        openai_tests._completed_response,
    ),
    "vercel_gateway": (
        "vercel_gateway",
        lambda client: VercelGatewayProvider(api_key="k", client=client),
        lambda: openai_tests._call().model_copy(
            update={"provider": "vercel_gateway", "model": "openai/gpt-5-mini"}
        ),
        openai_tests._completed_response,
    ),
    "anthropic": (
        "anthropic",
        lambda client: AnthropicMessagesProvider(api_key="k", client=client),
        anthropic_tests._call,
        anthropic_tests._completed_response,
    ),
    "gemini": (
        "google",
        lambda client: GeminiInteractionsProvider(api_key="k", client=client),
        gemini_tests._call,
        gemini_tests._completed_response,
    ),
}


@pytest.mark.parametrize("adapter", sorted(ADAPTERS))
def test_an_answer_that_is_not_json_is_refused_as_written_not_lost(adapter: str) -> None:
    provider_name, build, call, response = ADAPTERS[adapter]
    replaced = _with_text(response(), NOT_JSON)
    assert replaced != response()                    # the helper found the model's text

    provider = build(httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=replaced)
    )))
    with pytest.raises(ReviewerOutputRejectedError) as raised:
        ProviderRegistryRuntime({provider_name: provider}, max_attempts=2).review(call())
    assert raised.value.output == NOT_JSON           # kept exactly as written
    [attempt] = raised.value.attempts                # refused, never retried inside the runtime
    assert attempt.status == "invalid_output"
    assert attempt.usage.total_tokens > 0            # its tokens are still accounted


@pytest.mark.parametrize("adapter", sorted(ADAPTERS))
def test_a_second_try_tells_the_provider_why_and_a_first_try_is_unchanged(adapter: str) -> None:
    provider_name, build, call, response = ADAPTERS[adapter]
    bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content.decode())
        return httpx.Response(200, json=response())

    provider = build(httpx.Client(transport=httpx.MockTransport(handler)))
    runtime = ProviderRegistryRuntime({provider_name: provider}, max_attempts=2)
    runtime.review(call())
    runtime.review(call().model_copy(update={
        "rejected_answer_reason": "finding 'clm_x' is an inference and must say how else",
    }))
    first, second = bodies
    assert "previous_answer_refused" not in first
    assert "previous_answer_refused" in second
    assert "must say how else" in second and "corrected answer" in second
    assert json.loads(first).keys() == json.loads(second).keys()
