"""Unit tests for Harvard CAP full-text state case ingestion and CourtListener snippet guard."""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import ingest_cap_cases  # noqa: E402
import sync_courtlistener  # noqa: E402


def test_classify_authority_skips_ny_trial_supreme_and_federal_courts():
    assert ingest_cap_cases.classify_authority("Oklahoma Supreme Court", "Oklahoma") == "supreme_court"
    assert ingest_cap_cases.classify_authority("Texas Courts of Appeals", "Texas") == "appellate"
    assert ingest_cap_cases.classify_authority("New York Court of Appeals", "New York") == "supreme_court"
    assert ingest_cap_cases.classify_authority("Appellate Division of the Supreme Court of New York", "New York") == "appellate"
    assert ingest_cap_cases.classify_authority("New York Supreme Court", "New York") is None
    assert ingest_cap_cases.classify_authority("United States District Court", "Texas") is None


def test_passes_metadata_filter_rejects_short_stubs():
    stub = {
        "jurisdiction": {"name_long": "Texas"},
        "court": {"name": "Texas Supreme Court"},
        "analysis": {"word_count": 45, "char_count": 249},
        "file_name": "0001-01",
    }
    assert ingest_cap_cases.passes_metadata_filter(stub, {"Texas"}) is None

    full = {
        "jurisdiction": {"name_long": "Oklahoma"},
        "court": {"name": "Oklahoma Supreme Court"},
        "analysis": {"word_count": 2400, "char_count": 14000},
        "file_name": "0169-01",
    }
    assert ingest_cap_cases.passes_metadata_filter(full, {"Oklahoma"}) == "Oklahoma"


def test_build_case_record_chunks_full_opinion_with_headers_and_topics():
    para = (
        "Under Oklahoma law, a family homestead exemption shields the principal residence from most creditors "
        "and prevents forced sale to satisfy an ordinary judgment lien, subject to statutory exceptions. "
    ) * 4
    op_text = "\n\n".join(para for _ in range(8))
    case_json = {
        "id": 999111,
        "name_abbreviation": "Adams v. Creditor Bank",
        "court": {"name": "Oklahoma Supreme Court"},
        "decision_date": "2017-06-27",
        "citations": [{"cite": "408 P.3d 169"}],
        "frontend_url": "https://case.law/caselaw/?reporter=p3d&volume=408&case=0169-01",
        "casebody": {"opinions": [{"type": "majority", "text": op_text}]},
    }
    rec = ingest_cap_cases.build_case_record(case_json, "us-ok", "Oklahoma", "p3d")
    assert rec is not None
    assert rec["jurisdiction"] == "us-ok"
    assert rec["authority_level"] == "supreme_court"
    assert rec["work_id"] == "408 P.3d 169"
    assert "homestead" in rec["topics"]
    assert len(rec["chunks"]) >= 3
    for idx, ch in enumerate(rec["chunks"]):
        assert ch["ord"] == idx
        assert ch["body"].startswith("Adams v. Creditor Bank (408 P.3d 169) | Oklahoma Supreme Court | 2017\n")
        assert ch["char_end"] > ch["char_start"]


def test_sync_courtlistener_skips_short_snippets_by_default(monkeypatch):
    calls = []
    monkeypatch.setattr(sync_courtlistener, "ensure_tables", lambda *a, **k: None)
    monkeypatch.setattr(sync_courtlistener, "_octo_sql", lambda *a, **k: calls.append(a))

    short_rec = {
        "work_id": "Stub (CL 1)",
        "expr_id": "cl:tex:1:2026-12-20",
        "case_name": "Stub",
        "court_id": "Texas Supreme Court",
        "decided_on": "2026-12-20",
        "jurisdiction": "us-tx",
        "authority_level": "supreme_court",
        "ext_ids": {},
        "content_sha256": "abc",
        "text_ref": "https://www.courtlistener.com/opinion/1/",
        "chunk_id": "cl:tex:1:2026-12-20:0",
        "body": "Short 20-word teaser snippet Original document",
        "char_start": 0,
        "char_end": 46,
    }
    written = sync_courtlistener.write_recent_opinions([short_rec], "tex", "https://example", "ws", "key")
    assert written == 0
    assert calls == []

    written_allowed = sync_courtlistener.write_recent_opinions([short_rec], "tex", "https://example", "ws", "key", allow_snippets=True)
    assert written_allowed == 1
    assert calls
