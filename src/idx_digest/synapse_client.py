from __future__ import annotations

from urllib.parse import urlparse

import httpx

from .config import Settings
from .synapse_contract import (
    CommitAnalysisRequest,
    CommitAnalysisResponse,
    CoverageCommitRequest,
    CoverageCommitResponse,
    CreateRunRequest,
    CreateRunResponse,
    DisclosureFilesUpsertRequest,
    DisclosureFilesUpsertResponse,
    DisclosureUpsertRequest,
    DisclosureUpsertResponse,
    RelevanceRequest,
    RelevanceResponse,
    SynapseModel,
    UpdateProcessingStatusRequest,
    UpdateProcessingStatusResponse,
    UpdateRunRequest,
    UpdateRunResponse,
)


def create_synapse_internal_http_client(
    settings: Settings,
    *,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    base_url = settings.synapse_internal_base_url.strip().rstrip("/")
    secret = settings.synapse_ingestion_secret.get_secret_value().strip()
    SynapseClient._validate_base_url(base_url)
    if not secret:
        raise SynapseClientConfigurationError("SYNAPSE_INGESTION_SECRET is required")

    return httpx.Client(
        base_url=base_url,
        headers={
            "Authorization": f"Bearer {secret}",
            "Accept": "application/json",
            "User-Agent": "SynapseIDXEngine/0.16.0",
        },
        timeout=httpx.Timeout(30.0),
        transport=transport,
    )


class SynapseClientConfigurationError(ValueError):
    pass


# Failures raised before any response bytes arrive: the request never reached a
# handler, or the connection died mid-exchange. Retrying these cannot duplicate a
# write that the server already completed.
_CONNECTION_DROP_ERRORS = (
    httpx.RemoteProtocolError,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.CloseError,
)


class SynapseClient:
    """Narrow engine-to-Synapse client.

    The engine intentionally receives only an ingestion secret. It never needs a
    Supabase service-role key or direct write access to arbitrary product tables.
    """

    def __init__(self, settings: Settings, *, transport: httpx.BaseTransport | None = None) -> None:
        base_url = settings.synapse_internal_base_url.strip().rstrip("/")
        secret = settings.synapse_ingestion_secret.get_secret_value().strip()
        self._validate_base_url(base_url)
        if not secret:
            raise SynapseClientConfigurationError("SYNAPSE_INGESTION_SECRET is required")

        self._client = create_synapse_internal_http_client(settings, transport=transport)

    @staticmethod
    def _validate_base_url(base_url: str) -> None:
        if not base_url:
            raise SynapseClientConfigurationError("SYNAPSE_INTERNAL_BASE_URL is required")
        parsed = urlparse(base_url)
        if not parsed.hostname:
            raise SynapseClientConfigurationError("SYNAPSE_INTERNAL_BASE_URL must include a hostname")
        if parsed.scheme == "https":
            return
        if parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
            return
        raise SynapseClientConfigurationError("Synapse internal API must use HTTPS outside local development")

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "SynapseClient":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    @staticmethod
    def _payload(request: SynapseModel) -> dict[str, object]:
        return request.model_dump(mode="json", by_alias=True, exclude_unset=True)

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, object],
        *,
        retry_transport: bool = False,
        retry_on_disconnect: bool = False,
    ) -> dict[str, object]:
        attempts = 2 if (retry_transport or retry_on_disconnect) else 1
        for attempt in range(attempts):
            try:
                response = self._client.request(method, path, json=payload)
            except httpx.TransportError as exc:
                retryable = retry_transport or (
                    retry_on_disconnect and isinstance(exc, _CONNECTION_DROP_ERRORS)
                )
                if attempt + 1 >= attempts or not retryable:
                    raise
                continue
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Synapse API returned a non-object JSON response")
            return data
        raise AssertionError("unreachable")

    def create_run(self, request: CreateRunRequest) -> CreateRunResponse:
        # Do not retry create_run after a read timeout: the server may already
        # have created the run and a second POST could create a duplicate row.
        payload = self._payload(request)
        # The default factory intentionally stays out of `fields_set`; force the
        # key into every wire request so the database uniqueness guard applies.
        payload["idempotencyKey"] = request.idempotency_key
        data = self._request_json("POST", "/api/internal/idx/runs", payload)
        return CreateRunResponse.model_validate(data)

    def update_run(self, run_id: str, request: UpdateRunRequest) -> UpdateRunResponse:
        data = self._request_json(
            "PATCH",
            f"/api/internal/idx/runs/{run_id}",
            self._payload(request),
            retry_transport=True,
        )
        return UpdateRunResponse.model_validate(data)

    def resolve_relevance(self, tickers: list[str]) -> RelevanceResponse:
        request = RelevanceRequest(tickers=tickers)
        data = self._request_json(
            "POST",
            "/api/internal/idx/relevance",
            self._payload(request),
            retry_transport=True,
        )
        return RelevanceResponse.model_validate(data)

    def upsert_disclosures(self, request: DisclosureUpsertRequest) -> DisclosureUpsertResponse:
        data = self._request_json(
            "POST",
            "/api/internal/idx/disclosures/upsert",
            self._payload(request),
            retry_transport=True,
        )
        return DisclosureUpsertResponse.model_validate(data)

    def upsert_files(
        self,
        disclosure_id: str,
        request: DisclosureFilesUpsertRequest,
        *,
        run_id: str | None = None,
    ) -> DisclosureFilesUpsertResponse:
        payload = self._payload(request)
        if run_id is not None:
            payload["runId"] = run_id
        data = self._request_json(
            "POST",
            f"/api/internal/idx/disclosures/{disclosure_id}/files/upsert",
            payload,
            retry_transport=True,
        )
        return DisclosureFilesUpsertResponse.model_validate(data)

    def commit_analysis(
        self,
        disclosure_id: str,
        request: CommitAnalysisRequest,
        *,
        run_id: str | None = None,
    ) -> CommitAnalysisResponse:
        # Safe to retry once when the connection dies before the response: the
        # commit_idx_disclosure_analysis RPC dedupes on disclosure_id, model,
        # prompt_version, schema_version and input_hash, so a replay returns the
        # same analysis_id instead of creating a second row. Timeouts and HTTP
        # errors are still raised so the caller can classify them.
        payload = self._payload(request)
        if run_id is not None:
            payload["runId"] = run_id
        data = self._request_json(
            "POST",
            f"/api/internal/idx/disclosures/{disclosure_id}/analysis",
            payload,
            retry_on_disconnect=True,
        )
        return CommitAnalysisResponse.model_validate(data)

    def update_processing_status(
        self,
        disclosure_id: str,
        request: UpdateProcessingStatusRequest,
        *,
        run_id: str | None = None,
    ) -> UpdateProcessingStatusResponse:
        payload = self._payload(request)
        if run_id is not None:
            payload["runId"] = run_id
        data = self._request_json(
            "POST",
            f"/api/internal/idx/disclosures/{disclosure_id}/status",
            payload,
            retry_transport=True,
        )
        return UpdateProcessingStatusResponse.model_validate(data)

    def commit_coverage(self, request: CoverageCommitRequest) -> CoverageCommitResponse:
        # Coverage commits may create a new row; leave duplicate handling to the
        # existing durable checkpoint flow instead of retrying an ambiguous POST.
        data = self._request_json("POST", "/api/internal/idx/coverage/commit", self._payload(request))
        return CoverageCommitResponse.model_validate(data)
