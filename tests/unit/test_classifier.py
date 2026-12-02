import json

import httpx
import pytest
from pydantic import ValidationError

from app.agents import classifier
from app.agents.classification_schemas import ClassificationRequest
from app.agents.classifier import (
    CLASSIFICATION_MODEL,
    ClassificationError,
    OllamaClassifier,
)


def valid_content():
    return {
        "category": "product_guidance",
        "priority": "normal",
        "route_suggestion": "knowledge",
        "escalation_flags": [],
        "rationale": "The customer asks how to invite a teammate.",
    }


def envelope(content=None):
    return {
        "model": CLASSIFICATION_MODEL,
        "done": True,
        "done_reason": "stop",
        "message": {
            "role": "assistant",
            "content": json.dumps(valid_content() if content is None else content),
        },
    }


def run_with_response(payload):
    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=payload)
        ),
    ) as client:
        return OllamaClassifier(client).classify(
            ClassificationRequest(message="How do I invite a teammate?")
        )


def test_valid_classification_uses_structured_output_and_one_request():
    calls = []

    def handler(request):
        calls.append(request)
        body = json.loads(request.content)

        assert request.url.path == "/api/chat"
        assert body["model"] == CLASSIFICATION_MODEL
        assert body["stream"] is False
        assert body["format"]["type"] == "object"
        assert body["options"]["temperature"] == 0
        assert body["messages"][0]["role"] == "system"
        assert json.loads(body["messages"][1]["content"]) == {
            "customer_message": "How do I invite a teammate?"
        }
        assert request.extensions["timeout"]["read"] == 120.0

        return httpx.Response(200, json=envelope())

    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        result = OllamaClassifier(client).classify(
            ClassificationRequest(message="How do I invite a teammate?")
        )

    assert len(calls) == 1
    assert result.category.value == "product_guidance"
    assert result.escalation_flags == ()


@pytest.mark.parametrize(
    "problem",
    [
        "wrong_model",
        "not_done",
        "truncated",
        "wrong_role",
        "tool_call",
        "missing_content",
        "server_error",
    ],
)
def test_invalid_envelopes_are_rejected(problem):
    payload = envelope()

    if problem == "wrong_model":
        payload["model"] = "another-model"
    elif problem == "not_done":
        payload["done"] = False
    elif problem == "truncated":
        payload["done_reason"] = "length"
    elif problem == "wrong_role":
        payload["message"]["role"] = "user"
    elif problem == "tool_call":
        payload["message"]["tool_calls"] = [{"function": {"name": "refund"}}]
    elif problem == "missing_content":
        del payload["message"]["content"]
    else:
        payload["error"] = "Private upstream details"

    with pytest.raises(ClassificationError) as exc:
        run_with_response(payload)

    assert exc.value.code == "invalid_response"
    assert "Private upstream details" not in str(exc.value)


@pytest.mark.parametrize(
    "problem",
    ["bad_json", "unknown_category", "contradictory_flags", "extra_field"],
)
def test_invalid_model_output_does_not_become_a_default_classification(
    problem,
):
    content = valid_content()

    if problem == "unknown_category":
        content["category"] = "sales"
    elif problem == "contradictory_flags":
        content["escalation_flags"] = ["refund_action"]
    elif problem == "extra_field":
        content["approved"] = True

    payload = envelope(content)
    if problem == "bad_json":
        payload["message"]["content"] = "not JSON"

    with pytest.raises(ClassificationError) as exc:
        run_with_response(payload)

    assert exc.value.code == "invalid_classification"


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        ("timeout", "dependency_timeout"),
        ("connection", "dependency_unavailable"),
        ("http_error", "dependency_unavailable"),
    ],
)
def test_dependency_failures_are_not_retried(failure, expected_code):
    calls = []

    def handler(request):
        calls.append(request)

        if failure == "timeout":
            raise httpx.ReadTimeout("Private details", request=request)
        if failure == "connection":
            raise httpx.ConnectError("Private details", request=request)
        return httpx.Response(503, text="Private details")

    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(ClassificationError) as exc:
            OllamaClassifier(client).classify(
                ClassificationRequest(message="Help with my project.")
            )

    assert exc.value.code == expected_code
    assert "Private details" not in str(exc.value)
    assert len(calls) == 1


def test_invalid_request_never_calls_ollama():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=envelope())

    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(ValidationError):
            OllamaClassifier(client).classify({"message": "   "})

    assert calls == []


def test_prompt_budget_is_checked_before_request(monkeypatch):
    monkeypatch.setattr(classifier, "MAX_PROMPT_BYTES", 1)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=envelope())

    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(ClassificationError) as exc:
            OllamaClassifier(client).classify(
                ClassificationRequest(message="Help with my project.")
            )

    assert exc.value.code == "input_budget_exceeded"
    assert calls == []


def test_oversized_response_is_rejected(monkeypatch):
    monkeypatch.setattr(classifier, "MAX_RESPONSE_BYTES", 1)

    with pytest.raises(ClassificationError) as exc:
        run_with_response(envelope())

    assert exc.value.code == "response_budget_exceeded"


def test_non_json_http_response_is_rejected():
    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text="<html>Error</html>")
        ),
    ) as client:
        with pytest.raises(ClassificationError) as exc:
            OllamaClassifier(client).classify(
                ClassificationRequest(message="Help with my project.")
            )

    assert exc.value.code == "invalid_response"
