import json

import httpx

from idx_digest.ai_fallback import is_retryable_provider_failure
from idx_digest.config import Settings
from idx_digest.summarizer import (
    ANNOUNCEMENT_SCHEMA,
    OpenRouterSummarizer,
    SummaryError,
)


def valid_announcement() -> dict[str, object]:
    return {
        "ticker": "ANTM",
        "announcement_id": "abc",
        "announced_at": "2026-08-05T21:51:10+07:00",
        "title": "Perubahan Anggaran Dasar",
        "executive_summary": "Perseroan menyampaikan perubahan anggaran dasar.",
        "category": "corporate_governance",
        "material_facts": [],
        "financial_figures": [],
        "corporate_actions": [],
        "expansion_projects": [],
        "management_or_control_changes": [],
        "capital_structure_events": [],
        "listing_or_regulatory_events": [],
        "analytical_scenarios": [],
        "dates_and_deadlines": [],
        "risks_or_uncertainties": [],
        "possible_investor_relevance": [],
        "source_files": [],
        "limitations": [],
    }


def test_completion_pins_provider_and_uses_json_schema() -> None:
    captured: dict[str, object] = {}
    result_payload = valid_announcement()

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(result_payload)}}]},
        )

    client = httpx.Client(
        base_url="https://openrouter.ai/api/v1/",
        transport=httpx.MockTransport(handler),
    )
    settings = Settings(
        _env_file=None,
        openrouter_api_key="sk-or-v1-test",
        openrouter_provider="deepinfra",
    )
    summarizer = OpenRouterSummarizer(settings, client=client)

    result = summarizer._json_completion(
        "test",
        schema_name="idx_announcement_summary",
        schema=ANNOUNCEMENT_SCHEMA,
        max_tokens=123,
    )

    assert result == result_payload
    assert captured["url"] == "https://openrouter.ai/api/v1/chat/completions"
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["model"] == "deepseek/deepseek-v4-flash-0731"
    assert body["provider"] == {
        "only": ["deepinfra"],
        "allow_fallbacks": False,
        "require_parameters": True,
    }
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["reasoning"] == {"enabled": False}
    assert body["stream"] is False


def test_streaming_body_keeps_stream_true_and_usage_option() -> None:
    """_request_streaming overrides the non-streaming default; it must stay True."""
    captured: dict[str, object] = {}
    payload = valid_announcement()
    sse = (
        'data: {"choices":[{"delta":{"content":'
        + json.dumps(json.dumps(payload))
        + "}}]}\n\n"
        + "data: [DONE]\n\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    client = httpx.Client(
        base_url="https://openrouter.ai/api/v1/",
        transport=httpx.MockTransport(handler),
    )
    settings = Settings(_env_file=None, openrouter_api_key="sk-or-v1-test")
    summarizer = OpenRouterSummarizer(settings, client=client)

    result = summarizer._json_completion(
        "test",
        schema_name="idx_announcement_summary",
        schema=ANNOUNCEMENT_SCHEMA,
        max_tokens=123,
        stream=True,
    )

    assert result == payload
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}


def _captured_request_body(settings: Settings) -> dict[str, object]:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(valid_announcement())}}]},
        )

    client = httpx.Client(
        base_url="https://openrouter.ai/api/v1/",
        transport=httpx.MockTransport(handler),
    )
    summarizer = OpenRouterSummarizer(settings, client=client)
    summarizer._json_completion(
        "test",
        schema_name="idx_announcement_summary",
        schema=ANNOUNCEMENT_SCHEMA,
        max_tokens=123,
    )

    body = captured["body"]
    assert isinstance(body, dict)
    return body


def test_reasoning_omitted_when_send_reasoning_disabled_is_false() -> None:
    """AppSheetRouter rejects the `reasoning` field with HTTP 400."""
    settings = Settings(
        _env_file=None,
        openrouter_api_key="sk-or-v1-test",
        openrouter_send_reasoning_disabled=False,
    )

    body = _captured_request_body(settings)

    assert "reasoning" not in body


def test_reasoning_disabled_sent_by_default() -> None:
    settings = Settings(_env_file=None, openrouter_api_key="sk-or-v1-test")

    body = _captured_request_body(settings)

    assert body["reasoning"] == {"enabled": False}


def _single_attempt(tmp_path, handler) -> SummaryError | None:
    client = httpx.Client(
        base_url="https://openrouter.ai/api/v1/",
        transport=httpx.MockTransport(handler),
    )
    settings = Settings(_env_file=None, data_dir=tmp_path, openrouter_api_key="sk-or-v1-test")
    summarizer = OpenRouterSummarizer(settings, client=client)
    try:
        summarizer._completion_once(
            "test",
            schema_name="idx_announcement_summary",
            schema=ANNOUNCEMENT_SCHEMA,
            max_tokens=123,
        )
    except SummaryError as exc:
        return exc
    return None


def test_http_status_failure_keeps_status_code_on_wrapped_error(tmp_path) -> None:
    """The fallback chain routes on status_code; the wrapper must not drop it."""
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "model not found"}})

    exc = _single_attempt(tmp_path, handler)

    assert exc is not None
    assert exc.status_code == 404
    assert is_retryable_provider_failure(exc) is False


def test_transport_failure_is_marked_retryable(tmp_path) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection reset")

    exc = _single_attempt(tmp_path, handler)

    assert exc is not None
    assert is_retryable_provider_failure(exc) is True


def test_empty_object_is_rejected() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    client = httpx.Client(
        base_url="https://openrouter.ai/api/v1/",
        transport=httpx.MockTransport(handler),
    )
    settings = Settings(_env_file=None, openrouter_api_key="sk-or-v1-test")
    summarizer = OpenRouterSummarizer(settings, client=client)

    try:
        summarizer._json_completion(
            "test",
            schema_name="idx_announcement_summary",
            schema=ANNOUNCEMENT_SCHEMA,
        )
    except SummaryError as exc:
        assert "missing keys" in str(exc)
    else:
        raise AssertionError("empty JSON object must not be accepted")
