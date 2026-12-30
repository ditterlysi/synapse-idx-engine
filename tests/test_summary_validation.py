import pytest

from idx_digest.summarizer import OpenRouterSummarizer
from idx_digest.summary_schemas import (
    ANALYTICAL_ITEM_SCHEMA,
    DATE_EVENT_SCHEMA,
    SummaryError,
    validate_against_schema,
)


def test_invalid_cached_document_summary_is_rejected() -> None:
    assert not OpenRouterSummarizer.is_valid_document_summary({})
    assert not OpenRouterSummarizer.is_valid_document_summary({"": ""})


def test_invalid_cached_announcement_summary_is_rejected() -> None:
    assert not OpenRouterSummarizer.is_valid_announcement_summary({})
    assert not OpenRouterSummarizer.is_valid_announcement_summary({"": ""})


def test_date_event_schema_accepts_nullable_fields() -> None:
    validate_against_schema({"date": None, "event": "Rapat Umum Pemegang Saham"}, DATE_EVENT_SCHEMA)
    validate_against_schema({"date": None, "event": None}, DATE_EVENT_SCHEMA)


def test_date_event_schema_rejects_non_string_fields() -> None:
    with pytest.raises(SummaryError):
        validate_against_schema({"date": 123, "event": "Rapat Umum Pemegang Saham"}, DATE_EVENT_SCHEMA)
    with pytest.raises(SummaryError):
        validate_against_schema({"date": "2026-12-28", "event": 456}, DATE_EVENT_SCHEMA)


def test_analytical_item_schema_drops_unknown_keys() -> None:
    value = {
        "classification": "explicit_fact",
        "topic": "t",
        "analysis": "a",
        "basis": [],
        "assumptions": [],
        "confidence": "high",
        "caveats": [],
        "confidence_note": "x",
    }
    validate_against_schema(value, ANALYTICAL_ITEM_SCHEMA)
    assert "confidence_note" not in value
    assert value["topic"] == "t"


def test_analytical_item_schema_still_rejects_missing_and_invalid_values() -> None:
    base = {
        "classification": "explicit_fact",
        "topic": "t",
        "analysis": "a",
        "basis": [],
        "assumptions": [],
        "confidence": "high",
        "caveats": [],
    }
    missing = {key: val for key, val in base.items() if key != "caveats"}
    with pytest.raises(SummaryError):
        validate_against_schema(missing, ANALYTICAL_ITEM_SCHEMA)
    with pytest.raises(SummaryError):
        validate_against_schema({**base, "classification": "opinion"}, ANALYTICAL_ITEM_SCHEMA)
    with pytest.raises(SummaryError):
        validate_against_schema({**base, "basis": "not-a-list"}, ANALYTICAL_ITEM_SCHEMA)
