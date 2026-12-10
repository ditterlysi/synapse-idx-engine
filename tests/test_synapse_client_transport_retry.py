from __future__ import annotations

import httpx
import pytest

from idx_digest.config import Settings
from idx_digest.synapse_client import SynapseClient
from idx_digest.synapse_contract import (
    AnalysisClaim,
    AnalysisImportantDate,
    AnalysisKeyNumber,
    CommitAnalysisRequest,
    CreateRunRequest,
    DisclosureUpsertItem,
    DisclosureUpsertRequest,
    StructuredAnalysis,
)


RUN_ID = "986b5105-f894-4a69-a733-a4e1bcf2cc62"
DISCLOSURE_ID = "70f28dd7-09f2-4936-92c8-01c22d1a1e95"
FILE_ID = "a15b1438-61b0-4bd9-9cf0-5a831d3f531f"
ANALYSIS_ID = "2cb247cf-9697-4c92-9bcc-075b6c783916"


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        synapse_internal_base_url="https://synapse.example",
        synapse_ingestion_secret="test-secret",
    )


def test_disclosure_upsert_retries_one_transport_timeout() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("synthetic read timeout", request=request)
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "idxAnnouncementId": "SYNTHETIC-1",
                        "disclosureId": DISCLOSURE_ID,
                        "created": True,
                    }
                ]
            },
        )

    request = DisclosureUpsertRequest(
        run_id=RUN_ID,
        items=[
            DisclosureUpsertItem(
                idx_announcement_id="SYNTHETIC-1",
                ticker="BBRI",
                announced_at="2026-08-28T09:00:00Z",
                title="Synthetic disclosure",
                source_url="https://example.com/disclosure",
            )
        ],
    )

    with SynapseClient(_settings(), transport=httpx.MockTransport(handler)) as client:
        response = client.upsert_disclosures(request)

    assert calls == 2
    assert response.items[0].disclosure_id == DISCLOSURE_ID


def test_create_run_does_not_retry_ambiguous_transport_timeout() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("synthetic read timeout", request=request)

    request = CreateRunRequest(
        mode="DAILY",
        requested_from="2026-08-28T08:00:00Z",
        requested_to="2026-08-28T09:00:00Z",
        engine_version="0.16.0",
    )

    with SynapseClient(_settings(), transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.ReadTimeout, match="synthetic read timeout"):
            client.create_run(request)

    assert calls == 1


def _analysis_request() -> CommitAnalysisRequest:
    return CommitAnalysisRequest(
        provider="synthetic",
        model="retry-test",
        schema_version="1.0",
        prompt_version="1.0",
        taxonomy_version="0.1",
        input_hash="c" * 64,
        analysis=StructuredAnalysis(
            ticker="zzzz",
            primary_category="OTHER",
            tags=["OTHER"],
            materiality="ROUTINE",
            impact="NEUTRAL",
            confidence=1.0,
            executive_summary="Synthetic summary",
            why_it_matters="Synthetic transport retry validation",
            material_facts=[
                AnalysisClaim(
                    claim_type="EXPLICIT_FACT",
                    text="Synthetic fact",
                    source_file_id=FILE_ID,
                    source_page=1,
                )
            ],
            key_numbers=[
                AnalysisKeyNumber(
                    metric="Synthetic value",
                    value_numeric=1,
                    source_file_id=FILE_ID,
                    source_page=1,
                )
            ],
            important_dates=[
                AnalysisImportantDate(
                    event_type="TEST",
                    event_date="2026-08-21",
                    description="Synthetic date",
                    source_file_id=FILE_ID,
                    source_page=1,
                )
            ],
        ),
    )


def test_commit_analysis_retries_once_after_connection_drop() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.RemoteProtocolError(
                "Server disconnected without sending a response.", request=request
            )
        return httpx.Response(
            200,
            json={"analysisId": ANALYSIS_ID, "promoted": True},
        )

    with SynapseClient(_settings(), transport=httpx.MockTransport(handler)) as client:
        response = client.commit_analysis(DISCLOSURE_ID, _analysis_request(), run_id=RUN_ID)

    assert calls == 2
    assert response.analysis_id == ANALYSIS_ID
    assert response.promoted is True


def test_commit_analysis_does_not_retry_read_timeout() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("synthetic read timeout", request=request)

    with SynapseClient(_settings(), transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.ReadTimeout, match="synthetic read timeout"):
            client.commit_analysis(DISCLOSURE_ID, _analysis_request(), run_id=RUN_ID)

    assert calls == 1
