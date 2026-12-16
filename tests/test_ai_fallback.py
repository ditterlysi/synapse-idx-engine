from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from idx_digest.ai_fallback import (
    GeminiCloudflareFallbackSummarizer,
    OpenRouterFallbackChainSummarizer,
    RetryableAIProviderError,
)
from idx_digest.cloudflare_summarizer import (
    CLOUDFLARE_PROVIDER,
    CloudflareRateLimitError,
    CloudflareWorkersAISummarizer,
    build_cloudflare_request,
)
from idx_digest.config import Settings
from idx_digest.extractors import ExtractionResult
from idx_digest.source_contract import SourceAttachment, SourceDisclosure, SourceWindowResult
from idx_digest.source_ingestion import SourceIngestionRunner
from idx_digest.summarizer import OpenRouterSummarizer
from idx_digest.summary_schemas import SummaryError


def _settings(tmp_path=None) -> Settings:
    data_dir = (tmp_path / "data") if tmp_path is not None else "./data-test-ai-fallback"
    return Settings(
        _env_file=None,
        data_dir=data_dir,
        gemini_api_key="gemini-test-key",
        gemini_model="gemini-3.5-flash-lite",
        cloudflare_ai_account_id="account-id",
        cloudflare_ai_api_token="cf-test-token",
        cloudflare_ai_model="@cf/zai-org/glm-4.7-flash",
        synapse_internal_base_url="https://synapse.example",
        synapse_ingestion_secret="test-secret",
        synapse_daily_request_delay_seconds=0.5,
        synapse_daily_request_jitter_seconds=0.0,
    )


def _payload() -> dict[str, object]:
    return {
        "model": "gemini-3.5-flash-lite",
        "messages": [
            {"role": "system", "content": "Return structured facts only."},
            {"role": "user", "content": "Summarize the filing."},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "test_schema",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {"summary": {"type": "string"}},
                    "required": ["summary"],
                    "additionalProperties": False,
                },
            },
        },
        "max_tokens": 1000,
        "temperature": 0.1,
        "provider": {"only": ["google-gemini"]},
        "reasoning": {"enabled": False},
    }


def test_cloudflare_request_removes_openrouter_routing_and_flattens_schema() -> None:
    request = build_cloudflare_request(_payload())

    assert "provider" not in request
    assert "reasoning" not in request
    assert request["model"] == "gemini-3.5-flash-lite"
    response_format = request["response_format"]
    assert isinstance(response_format, dict)
    assert response_format["type"] == "json_schema"
    schema = response_format["json_schema"]
    assert isinstance(schema, dict)
    assert schema["required"] == ["summary"]
    assert "name" not in schema
    assert "strict" not in schema


def test_cloudflare_openai_response_maps_to_summarizer_contract(tmp_path) -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["authorization"] = request.headers.get("Authorization")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": '{"summary":"ok"}'},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 4,
                    "total_tokens": 14,
                },
            },
        )

    client = httpx.Client(
        base_url="https://api.cloudflare.com/client/v4/accounts/account-id/ai/v1/",
        headers={"Authorization": "Bearer cf-test-token"},
        transport=httpx.MockTransport(handler),
    )
    summarizer = CloudflareWorkersAISummarizer(_settings(tmp_path), client=client)

    content, usage = summarizer._request_non_streaming(_payload())

    assert content == '{"summary":"ok"}'
    assert captured["path"].endswith("/ai/v1/chat/completions")
    assert captured["authorization"] == "Bearer cf-test-token"
    assert usage["prompt_tokens"] == 10
    assert usage["completion_tokens"] == 4
    assert usage["total_tokens"] == 14
    assert usage["finish_reason"] == "stop"
    summarizer.close()
    client.close()


class _StubProvider:
    def __init__(self, settings, observer=None, *, result=None, error=None, model="stub-model"):
        self.settings = settings
        self.observer = observer
        self.result = result
        self.error = error
        self.api_model = model
        self.calls: list[str] = []
        self.closed = False
        self.announcement_prompt_version = "announcement-v3"

    def _run(self, method: str):
        self.calls.append(method)
        if self.error is not None:
            raise self.error
        return self.result

    def summarize_document(self, **_kwargs):
        return self._run("document")

    def summarize_announcement(self, **_kwargs):
        return self._run("announcement")

    def summarize_routine_announcement(self, **_kwargs):
        return self._run("routine")

    def summarize_company_window(self, **_kwargs):
        return self._run("company")

    def close(self):
        self.closed = True


def _wrapper(settings, *, primary_error=None, fallback_error=None):
    primary_holder: dict[str, _StubProvider] = {}
    fallback_holder: dict[str, _StubProvider] = {}

    def primary_factory(runtime_settings, observer=None):
        provider = _StubProvider(
            runtime_settings,
            observer,
            result={"provider": "gemini"},
            error=primary_error,
            model="gemini-3.5-flash-lite",
        )
        primary_holder["provider"] = provider
        return provider

    def fallback_factory(runtime_settings, observer=None):
        provider = _StubProvider(
            runtime_settings,
            observer,
            result={"provider": "cloudflare"},
            error=fallback_error,
            model="@cf/zai-org/glm-4.7-flash",
        )
        fallback_holder["provider"] = provider
        return provider

    wrapper = GeminiCloudflareFallbackSummarizer(
        settings,
        primary_factory=primary_factory,
        fallback_factory=fallback_factory,
    )
    return wrapper, primary_holder["provider"], fallback_holder["provider"]


def test_primary_success_does_not_call_cloudflare(tmp_path) -> None:
    settings = _settings(tmp_path)
    wrapper, primary, fallback = _wrapper(settings)

    result = wrapper.summarize_document()

    assert result == {"provider": "gemini"}
    assert primary.calls == ["document"]
    assert fallback.calls == []
    assert wrapper.fallback_used is False
    assert settings.openrouter_provider != CLOUDFLARE_PROVIDER
    wrapper.close()


def test_retryable_primary_failure_switches_once_and_stays_on_cloudflare(tmp_path) -> None:
    settings = _settings(tmp_path)
    wrapper, primary, fallback = _wrapper(
        settings,
        primary_error=RetryableAIProviderError("Gemini unavailable", status_code=503),
    )

    first = wrapper.summarize_document()
    second = wrapper.summarize_announcement()

    assert first == {"provider": "cloudflare"}
    assert second == {"provider": "cloudflare"}
    assert primary.calls == ["document"]
    assert fallback.calls == ["document", "announcement"]
    assert wrapper.fallback_used is True
    assert wrapper.fallback_count == 1
    assert wrapper.effective_provider == CLOUDFLARE_PROVIDER
    assert wrapper.effective_model == "@cf/zai-org/glm-4.7-flash"
    assert settings.openrouter_provider == CLOUDFLARE_PROVIDER
    assert settings.openrouter_model == "@cf/zai-org/glm-4.7-flash"
    wrapper.close()


def test_quality_or_schema_failure_does_not_fallback(tmp_path) -> None:
    settings = _settings(tmp_path)
    wrapper, primary, fallback = _wrapper(
        settings,
        primary_error=SummaryError("structured output failed local schema validation"),
    )

    with pytest.raises(SummaryError, match="schema validation"):
        wrapper.summarize_document()

    assert primary.calls == ["document"]
    assert fallback.calls == []
    assert wrapper.fallback_used is False
    wrapper.close()


def test_cloudflare_rate_limit_propagates_for_existing_partial_defer_logic(tmp_path) -> None:
    settings = _settings(tmp_path)
    wrapper, primary, fallback = _wrapper(
        settings,
        primary_error=RetryableAIProviderError("Gemini quota", status_code=429),
        fallback_error=CloudflareRateLimitError("Cloudflare free quota exhausted"),
    )

    with pytest.raises(CloudflareRateLimitError) as exc_info:
        wrapper.summarize_document()

    assert exc_info.value.status_code == 429
    assert primary.calls == ["document"]
    assert fallback.calls == ["document"]
    assert wrapper.fallback_used is True
    wrapper.close()


RUN_ID = "986b5105-f894-4a69-a733-a4e1bcf2cc62"
DISCLOSURE_ID = "70f28dd7-09f2-4936-92c8-01c22d1a1e95"


class _Source:
    source_id = "manual-manifest"

    def __init__(self, result):
        self.result = result

    def collect_window(self, *, start_at, end_at):
        assert start_at == self.result.requested_start
        assert end_at == self.result.requested_end
        return self.result


class _Client:
    latest = None

    def __init__(self, settings):
        self.settings = settings
        self.analysis_requests = []
        self.final_error_code = None
        _Client.latest = self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def create_run(self, _request):
        return SimpleNamespace(run_id=RUN_ID)

    def upsert_disclosures(self, request):
        return SimpleNamespace(
            items=[
                SimpleNamespace(
                    idx_announcement_id=item.idx_announcement_id,
                    disclosure_id=DISCLOSURE_ID,
                    created=True,
                    processing_status="DISCOVERED",
                )
                for item in request.items
            ]
        )

    def upsert_files(self, _disclosure_id, request, **_kwargs):
        return SimpleNamespace(files=[] if not request.files else [SimpleNamespace()] * len(request.files))

    def update_processing_status(self, disclosure_id, request, **_kwargs):
        return SimpleNamespace(disclosure_id=disclosure_id, processing_status=request.processing_status)

    def commit_analysis(self, _disclosure_id, request, **_kwargs):
        self.analysis_requests.append(request)
        return SimpleNamespace(analysis_id="analysis-id", promoted=True)

    def update_run(self, run_id, request):
        self.final_error_code = request.error_code
        return SimpleNamespace(run_id=run_id, status=request.status, completed_at=request.completed_at)

    def commit_coverage(self, _request):
        raise AssertionError("non-authoritative test source must not commit coverage")


def _extractor(_path, _content_type, _settings):
    return ExtractionResult(text="Synthetic disclosure text", method="text")


def _announcement_summary(announcement):
    return {
        "ticker": announcement["ticker"],
        "announcement_id": announcement["id2"],
        "announced_at": announcement["announced_at"],
        "title": announcement["title"],
        "executive_summary": "Perusahaan menyampaikan informasi material.",
        "category": "other",
        "material_facts": ["Informasi material disampaikan."],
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


def test_source_ingestion_commits_cloudflare_provenance_once_after_fallback(tmp_path) -> None:
    settings = _settings(tmp_path).model_copy(
        update={
            "openrouter_model": "gemini-3.5-flash-lite",
            "openrouter_provider": "google-gemini",
        }
    )
    primary_holder = {}
    fallback_holder = {}

    class Primary(_StubProvider):
        def summarize_document(self, **_kwargs):
            self.calls.append("document")
            raise RetryableAIProviderError("Gemini unavailable", status_code=503)

    class Fallback(_StubProvider):
        def summarize_document(self, **_kwargs):
            self.calls.append("document")
            return {"summary": "fallback document", "chunk_count": 1}

        def summarize_announcement(self, *, announcement, **_kwargs):
            self.calls.append("announcement")
            return _announcement_summary(announcement)

    def primary_factory(runtime_settings, observer=None):
        provider = Primary(runtime_settings, observer, model="gemini-3.5-flash-lite")
        primary_holder["provider"] = provider
        return provider

    def fallback_factory(runtime_settings, observer=None):
        provider = Fallback(runtime_settings, observer, model="@cf/zai-org/glm-4.7-flash")
        fallback_holder["provider"] = provider
        return provider

    def summarizer_factory(runtime_settings):
        return GeminiCloudflareFallbackSummarizer(
            runtime_settings,
            primary_factory=primary_factory,
            fallback_factory=fallback_factory,
        )

    start = datetime.fromisoformat("2026-08-21T09:00:00+07:00")
    end = datetime.fromisoformat("2026-08-21T11:00:00+07:00")
    attachment_path = tmp_path / "disclosure.txt"
    attachment_path.write_text("Synthetic disclosure body", encoding="utf-8")
    disclosure = SourceDisclosure(
        external_id="manual-example-1",
        ticker="BBRI",
        announced_at=datetime.fromisoformat("2026-08-21T10:00:00+07:00"),
        title="Informasi material",
        source_url="https://example.com/disclosure/1",
        attachments=(
            SourceAttachment(
                filename="disclosure.txt",
                local_path=attachment_path,
                content_type="text/plain",
            ),
        ),
    )
    source = _Source(
        SourceWindowResult(
            source_id="manual-manifest",
            requested_start=start,
            requested_end=end,
            disclosures=(disclosure,),
            complete=False,
            diagnostics={"networkAccess": False},
        )
    )

    result = SourceIngestionRunner(
        settings,
        source,
        client_factory=_Client,
        summarizer_factory=summarizer_factory,
        extractor=_extractor,
        allow_coverage_commit=False,
        require_external_id_prefix="manual-",
    ).run_window(start_at=start, end_at=end)

    client = _Client.latest
    assert client is not None
    assert result.processing_ok is True
    assert result.publish.analyses_completed == 1
    assert len(client.analysis_requests) == 1
    request = client.analysis_requests[0]
    assert request.provider == CLOUDFLARE_PROVIDER
    assert request.model == "@cf/zai-org/glm-4.7-flash"
    assert primary_holder["provider"].calls == ["document"]
    assert fallback_holder["provider"].calls == ["document", "announcement"]


def _openrouter_settings(tmp_path=None, **overrides) -> Settings:
    values = dict(
        _env_file=None,
        data_dir=(tmp_path / "data") if tmp_path is not None else "./data-test-ai-fallback",
        ai_provider="openrouter",
        openrouter_api_key="openrouter-test-key",
        openrouter_model="primary-model",
        openrouter_provider="provider-a",
        ai_fallback_models="fallback-model",
    )
    values.update(overrides)
    return Settings(**values)


def _http_error(status_code: int) -> SummaryError:
    error = SummaryError(f"OpenRouter request failed: HTTP {status_code}")
    error.status_code = status_code
    return error


def _openrouter_chain(settings, *, primary_error=None, fallback_error=None):
    holders: dict[str, _StubProvider] = {}

    def primary_factory(runtime_settings, observer=None):
        provider = _StubProvider(
            runtime_settings,
            observer,
            result={"provider": "primary"},
            error=primary_error,
            model=runtime_settings.openrouter_model,
        )
        holders["primary"] = provider
        return provider

    def fallback_factory(runtime_settings, observer=None):
        provider = _StubProvider(
            runtime_settings,
            observer,
            result={"provider": "fallback"},
            error=fallback_error,
            model=runtime_settings.openrouter_model,
        )
        holders["fallback"] = provider
        return provider

    wrapper = OpenRouterFallbackChainSummarizer(
        settings, primary_factory=primary_factory, fallback_factory=fallback_factory
    )
    return wrapper, holders["primary"], holders["fallback"]


def test_openrouter_chain_switches_on_retryable_failure_and_sticks(tmp_path) -> None:
    settings = _openrouter_settings(tmp_path)
    wrapper, primary, fallback = _openrouter_chain(
        settings, primary_error=RetryableAIProviderError("upstream unavailable", status_code=503)
    )

    first = wrapper.summarize_document()
    second = wrapper.summarize_announcement()

    assert first == {"provider": "fallback"}
    assert second == {"provider": "fallback"}
    assert primary.calls == ["document"]
    assert fallback.calls == ["document", "announcement"]
    assert fallback.api_model == "fallback-model"
    assert wrapper.fallback_used is True
    assert wrapper.fallback_count == 1
    assert wrapper.effective_provider == "provider-a"
    assert wrapper.effective_model == "fallback-model"
    # Provenance for the commit request: model switches, pinned provider does not.
    assert settings.openrouter_model == "fallback-model"
    assert settings.openrouter_provider == "provider-a"
    wrapper.close()


def test_openrouter_chain_switches_on_404(tmp_path) -> None:
    settings = _openrouter_settings(tmp_path)
    wrapper, primary, fallback = _openrouter_chain(settings, primary_error=_http_error(404))

    assert wrapper.summarize_document() == {"provider": "fallback"}
    assert primary.calls == ["document"]
    assert fallback.calls == ["document"]
    assert settings.openrouter_model == "fallback-model"
    wrapper.close()


@pytest.mark.parametrize(
    "error",
    [
        _http_error(400),
        _http_error(401),
        SummaryError("structured output failed local schema validation"),
        json.JSONDecodeError("Expecting value", "doc", 0),
    ],
    ids=["http-400", "http-401", "schema", "malformed-json"],
)
def test_openrouter_chain_does_not_switch_on_400_or_quality_errors(tmp_path, error) -> None:
    settings = _openrouter_settings(tmp_path)
    wrapper, primary, fallback = _openrouter_chain(settings, primary_error=error)

    with pytest.raises(type(error)) as exc_info:
        wrapper.summarize_document()

    assert exc_info.value is error
    assert primary.calls == ["document"]
    assert fallback.calls == []
    assert wrapper.fallback_used is False
    assert settings.openrouter_model == "primary-model"
    wrapper.close()


def test_openrouter_chain_fallback_failure_propagates_without_ping_pong(tmp_path) -> None:
    settings = _openrouter_settings(tmp_path)
    wrapper, primary, fallback = _openrouter_chain(
        settings,
        primary_error=RetryableAIProviderError("upstream unavailable", status_code=503),
        fallback_error=RetryableAIProviderError("fallback rate limited", status_code=429),
    )

    with pytest.raises(RetryableAIProviderError, match="fallback rate limited"):
        wrapper.summarize_document()

    assert primary.calls == ["document"]
    assert fallback.calls == ["document"]
    wrapper.close()


def test_openrouter_chain_switches_real_summarizer_on_http_404(tmp_path) -> None:
    """HTTP status must survive the OpenRouterSummarizer wrapper and reach the chain."""
    from unittest.mock import patch

    seen_models: list[str] = []
    clients: list[httpx.Client] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        seen_models.append(model)
        if model == "primary-model":
            return httpx.Response(404, json={"error": {"message": "model not found"}})
        summary = _announcement_summary(
            {"ticker": "ANTM", "id2": "abc", "announced_at": "2026-12-15T09:00:00+07:00", "title": "Pengumuman"}
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(summary)}}]})

    def factory(runtime_settings, observer=None):
        client = httpx.Client(
            base_url="https://openrouter.ai/api/v1/", transport=httpx.MockTransport(handler)
        )
        clients.append(client)
        return OpenRouterSummarizer(runtime_settings, client=client, observer=observer)

    settings = _openrouter_settings(tmp_path)
    wrapper = OpenRouterFallbackChainSummarizer(settings, primary_factory=factory, fallback_factory=factory)
    try:
        with patch("idx_digest.summarizer.time.sleep"):
            result = wrapper.summarize_announcement(
                announcement={"ticker": "ANTM", "id2": "abc", "announced_at": "2026-12-15T09:00:00+07:00", "title": "Pengumuman"},
                documents=[],
            )
    finally:
        wrapper.close()
        for client in clients:
            client.close()

    assert result["ticker"] == "ANTM"
    assert seen_models[0] == "primary-model"
    assert seen_models[-1] == "fallback-model"
    assert "primary-model" not in seen_models[seen_models.index("fallback-model"):]
    assert settings.openrouter_model == "fallback-model"
    assert settings.openrouter_provider == "provider-a"
