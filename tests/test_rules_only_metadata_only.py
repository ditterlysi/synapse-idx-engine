"""Regression tests for the lightweight (metadata-only) rules-only collector.

The 2026-11-20 incident: the daily cron ran with ``--rules-only`` but
``IdxWebsiteSource`` still downloaded every selected attachment. The 100-request
budget was spent on PDFs nobody reads, ``requestBudgetDeferred`` became true,
and ``SelectiveMemoryCheckpointStore`` refused to advance ``latestAnnouncedAt``.
The watermark froze at 2026-11-20 for over a week.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from idx_digest.durable_checkpoint import SelectiveMemoryCheckpointStore
from idx_digest.idx_polite_http import PoliteFetchClient
from idx_digest.sources.idx_website import (
    IDX_WEBSITE_EXTERNAL_ID_PREFIX,
    FileCheckpointStore,
    IdxWebsiteCheckpoint,
    IdxWebsiteSource,
)

JAKARTA = ZoneInfo("Asia/Jakarta")


def _attachment(filename: str) -> dict[str, object]:
    return {
        "PDFFilename": filename,
        "OriginalFilename": filename,
        "FullSavePath": f"https://www.idx.co.id/StaticData/NewsAndAnnouncement/{filename}",
        "IsAttachment": True,
    }


def _announcement(index: int, stamp: str) -> dict[str, object]:
    return {
        "pengumuman": {
            "Id2": stamp,
            "NoPengumuman": f"TEST/{index:03d}/VIII/2026",
            "TglPengumuman": stamp[:4] + "-" + stamp[4:6] + "-" + stamp[6:8]
            + "T" + stamp[8:10] + ":" + stamp[10:12] + ":" + stamp[12:14],
            "JudulPengumuman": f"Pemberitahuan perubahan direksi {index}",
            "JenisPengumuman": "STOCK",
            "Kode_Emiten": "BBRI   ",
            "PerihalPengumuman": "fixture",
        },
        "attachments": [_attachment(f"fixture-{index}.pdf")],
    }


def _payload() -> dict[str, object]:
    return {"ResultCount": 0, "Replies": []}


class RecordingClient:
    """Fake polite client that records how many times it downloads."""

    base_url = "https://www.idx.co.id"

    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows
        self.request_count = 0
        self.downloaded_bytes = 0
        self.download_calls: list[str] = []

    def get_json(self, path, *, params):
        self.request_count += 1
        return {"ResultCount": len(self._rows), "Replies": list(self._rows)}

    def download(self, url: str, destination: Path) -> int:
        self.request_count += 1
        self.download_calls.append(url)
        body = b"%PDF-1.4\nfixture\n"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(body)
        self.downloaded_bytes += len(body)
        return len(body)


def _source(client: PoliteFetchClient, tmp_path: Path, *, metadata_only: bool, checkpoint: IdxWebsiteCheckpoint | None = None):
    store: object = (
        SelectiveMemoryCheckpointStore(
            checkpoint or IdxWebsiteCheckpoint(),
            eligible_external_ids=set(),
        )
        if checkpoint is not None
        else FileCheckpointStore(tmp_path / "ckpt.json")
    )
    return IdxWebsiteSource(
        client,
        checkpoint_store=store,
        staging_dir=tmp_path / "stage",
        page_size=50,
        max_pages=10,
        timezone_name="Asia/Jakarta",
        metadata_only=metadata_only,
    )


def _stamp(base: datetime, hours: int) -> str:
    return (base + timedelta(hours=hours)).strftime("%Y%m%d%H%M%S")


def test_metadata_only_source_never_downloads_attachments(tmp_path) -> None:
    base = datetime(2026, 11, 25, 1, 0, 0, tzinfo=JAKARTA)
    rows = [_announcement(i, _stamp(base, i)) for i in range(4)]
    client = RecordingClient(rows)

    _source(client, tmp_path, metadata_only=True).collect_window(
        start_at=base, end_at=base + timedelta(hours=8)
    )

    assert client.download_calls == [], "rules-only source must not download attachments"
    assert client.request_count == 1, (
        f"metadata-only window should cost listing requests only, used {client.request_count}"
    )


def test_full_source_still_downloads_attachments(tmp_path) -> None:
    """Guard the guardrail: the download path must not be removed by accident."""
    base = datetime(2026, 11, 25, 1, 0, 0, tzinfo=JAKARTA)
    rows = [_announcement(i, _stamp(base, i)) for i in range(4)]
    client = RecordingClient(rows)

    _source(client, tmp_path, metadata_only=False).collect_window(
        start_at=base, end_at=base + timedelta(hours=8)
    )

    assert len(client.download_calls) == 4


def test_metadata_only_watermark_advances(tmp_path) -> None:
    """A metadata-only run must move the time watermark forward."""
    frozen = "2026-11-20T22:31:18+07:00"
    base = datetime(2026, 11, 27, 1, 0, 0, tzinfo=JAKARTA)
    rows = [_announcement(i, _stamp(base, i)) for i in range(3)]
    client = RecordingClient(rows)
    # Simulate a successful rules-only commit for every collected ID, the way
    # commit_analysis populates the live eligibility set (prefixed external IDs).
    eligible = {
        IDX_WEBSITE_EXTERNAL_ID_PREFIX + row["pengumuman"]["Id2"] for row in rows
    }
    store = SelectiveMemoryCheckpointStore(
        IdxWebsiteCheckpoint((), frozen),
        eligible_external_ids=eligible,
    )

    source = IdxWebsiteSource(
        client,
        checkpoint_store=store,
        staging_dir=tmp_path / "stage",
        page_size=50,
        max_pages=10,
        timezone_name="Asia/Jakarta",
        metadata_only=True,
    )
    result = source.collect_window(start_at=base, end_at=base + timedelta(hours=8))
    source.commit_checkpoint()

    saved = store.saved
    assert saved is not None
    assert saved.latest_announced_at is not None
    assert saved.latest_announced_at > frozen, (
        f"watermark did not advance past {frozen}: {saved.latest_announced_at}"
    )
    assert result.diagnostics["metadataOnly"] is True
    assert result.diagnostics["attachmentsMetadataOnly"] == 3
    assert result.diagnostics["requestBudgetDeferred"] is False


def test_metadata_only_marks_download_status_skipped(tmp_path) -> None:
    base = datetime(2026, 11, 25, 1, 0, 0, tzinfo=JAKARTA)
    rows = [_announcement(0, _stamp(base, 0))]
    client = RecordingClient(rows)

    result = _source(client, tmp_path, metadata_only=True).collect_window(
        start_at=base, end_at=base + timedelta(hours=8)
    )

    assert len(result.disclosures) == 1
    attachments = result.disclosures[0].attachments
    assert attachments, "metadata-only must still keep the official PDF URL"
    assert all(a.local_path is None for a in attachments)
    assert all(a.source_url for a in attachments)
    assert all(a.metadata.get("downloadStatus") == "SKIPPED" for a in attachments)

def test_metadata_only_wide_probe_window_stays_under_ten_requests(tmp_path) -> None:
    """A 200-row metadata-only window must cost far fewer than 10 requests.

    The 2026-11-20 incident burned 98 of 100 requests per window on attachment
    downloads. The listing itself costs 1-2 requests regardless of row count.
    """
    base = datetime(2026, 11, 25, 1, 0, 0, tzinfo=JAKARTA)
    rows = [
        _announcement(i, (base + timedelta(minutes=i)).strftime("%Y%m%d%H%M%S"))
        for i in range(200)
    ]
    client = RecordingClient(rows)

    result = _source(client, tmp_path, metadata_only=True).collect_window(
        start_at=base, end_at=base + timedelta(hours=48)
    )

    assert client.request_count < 10, (
        f"metadata-only 200-row window used {client.request_count} requests; "
        "attachment downloads must not have returned"
    )
    assert len(result.disclosures) == 200
    assert client.download_calls == []


def _invoke_cli(args: list[str], captured: dict[str, dict]) -> tuple[int, str]:
    """Run a CLI command with every network/AI collaborator patched out.

    Returns (exit_code, output). ``captured`` receives the keyword arguments that
    reached IdxWebsiteSource ("source") and SourceIngestionRunner ("runner").
    """
    from types import SimpleNamespace
    from unittest.mock import patch

    from typer.testing import CliRunner

    from idx_digest import idx_website_cli
    from idx_digest.config import Settings

    class _Source:
        def __init__(self, _client, **kwargs) -> None:
            captured["source"] = kwargs

        def commit_checkpoint(self) -> None:
            return None

    class _Runner:
        def __init__(self, _settings, _source, **kwargs) -> None:
            captured["runner"] = kwargs

        def run_window(self, *, start_at, end_at):
            # processing_ok=False keeps both checkpoint backends on their
            # no-commit branch; this test only cares about constructor wiring.
            return SimpleNamespace(
                processing_ok=False, run_id="run-1", source_complete=False, coverage_committed=False
            )

    class _StateClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get_source_state(self) -> dict[str, object]:
            return {"checkpoint": None}

        def commit_source_state(self, **_kwargs) -> None:
            return None

    settings = Settings(
        _env_file=None,
        synapse_daily_enabled=True,
        synapse_internal_base_url="https://synapse.example",
        synapse_ingestion_secret="test-secret",
    )
    with (
        patch.object(idx_website_cli, "Settings", return_value=settings),
        patch.object(idx_website_cli, "_manual_import_issues", return_value=[]),
        patch.object(idx_website_cli, "_source_state_client", return_value=_StateClient()),
        patch.object(idx_website_cli, "IdxWebsiteSource", _Source),
        patch.object(idx_website_cli, "SourceIngestionRunner", _Runner),
        patch.object(idx_website_cli, "_build_manual_import_report", return_value={"ok": True}),
    ):
        result = CliRunner().invoke(idx_website_cli.app, args)
    return result.exit_code, result.output


def _collect_args(tmp_path: Path, *flags: str) -> list[str]:
    start = datetime(2026, 11, 25, 1, 0, 0, tzinfo=JAKARTA)
    return [
        "collect",
        "--start", start.isoformat(),
        "--end", (start + timedelta(hours=8)).isoformat(),
        "--checkpoint", str(tmp_path / "ckpt.json"),
        "--enable-source", "--confirm-publish", *flags,
    ]


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], False),
        (["--metadata-only"], True),
        (["--rules-only"], True),
        (["--rules-only", "--no-metadata-only"], False),
        (["--rules-only", "--metadata-only"], True),
    ],
    ids=["default", "metadata-only", "rules-only", "rules-only+no-metadata-only", "rules-only+metadata-only"],
)
def test_metadata_only_tri_state_reaches_source_and_runner(tmp_path, flags, expected) -> None:
    """`--metadata-only` defaults to the value of `--rules-only`.

    `--rules-only` alone keeps the lightweight cron behavior (no downloads, the
    2026-11-20 fix). `--rules-only --no-metadata-only` downloads attachments with
    AI still off. `--metadata-only` alone is Jalur B: AI on, no attachments.
    """
    captured: dict[str, dict] = {}
    exit_code, output = _invoke_cli(_collect_args(tmp_path, *flags), captured)

    assert exit_code == 0, output
    assert captured["source"]["metadata_only"] is expected
    assert captured["runner"]["metadata_only"] is expected
    if "--rules-only" in flags:
        assert captured["runner"]["rules_only"] is True
        assert captured["runner"]["summarizer_factory"] is None


def test_daily_rules_only_forwards_metadata_only_true() -> None:
    """`daily --confirm-schedule --rules-only` must stay metadata-only (cron shape)."""
    captured: dict[str, dict] = {}
    exit_code, output = _invoke_cli(["daily", "--confirm-schedule", "--rules-only"], captured)

    assert exit_code == 0, output
    assert captured["source"]["metadata_only"] is True
    assert captured["runner"]["metadata_only"] is True
    assert captured["runner"]["rules_only"] is True
    assert captured["runner"]["summarizer_factory"] is None
    assert captured["runner"]["relevance"] is not None
