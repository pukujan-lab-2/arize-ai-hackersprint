"""Unit tests for authenticated CourtListener v4 full-text opinion extraction, chunking, and CLI guards."""

from __future__ import annotations

import datetime as dt
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import sync_courtlistener  # noqa: E402


def test_extract_v4_opinion_text_prefers_plain_text_then_html_with_paragraphs():
    plain = "Holding one.\n\n" + ("Detailed statutory analysis. " * 25)
    html = "<p>HTML fallback.</p><p>" + ("Older text. " * 40) + "</p>"
    assert sync_courtlistener.extract_v4_opinion_text({"plain_text": plain, "html_with_citations": html}) == plain.strip()

    from_html = sync_courtlistener.extract_v4_opinion_text({"plain_text": "", "html_with_citations": html})
    assert "HTML fallback." in from_html
    assert "\n\n" in from_html
    assert "<p>" not in from_html


def test_build_v4_record_chunks_full_opinion_and_skips_stubs():
    stub_hit = {"caseName": "Short Order", "dateFiled": "2026-12-10", "cluster_id": 1}
    assert sync_courtlistener.build_v4_record(stub_hit, {"id": 1, "plain_text": "Denied."}, "tex") is None

    para = (
        "Under New York law enacted by the Marijuana Regulation and Taxation Act, adults aged twenty-one "
        "and older may lawfully possess and consume cannabis within statutory limits. "
    ) * 5
    full_text = "\n\n".join([para, para, para, para])
    hit = {
        "caseName": "People v. Example",
        "dateFiled": "2026-08-14",
        "citation": ["2026 NY Slip Op 04123"],
        "cluster_id": 998877,
        "absolute_url": "/opinion/998877/people-v-example/",
        "citeCount": 12,
    }
    rec = sync_courtlistener.build_v4_record(hit, {"id": 554433, "plain_text": full_text}, "ny")
    assert rec is not None
    assert rec["jurisdiction"] == "us-ny"
    assert rec["authority_level"] == "supreme_court"
    assert rec["decided_on"] == "2026-08-14"
    assert rec["work_id"] == "2026 NY Slip Op 04123"
    assert rec["ext_ids"]["source"] == "courtlistener-v4"
    assert rec["ext_ids"]["html"] == "https://www.courtlistener.com/opinion/998877/people-v-example/"
    assert len(rec["chunks"]) >= 2
    assert rec["chunks"][0]["body"].startswith("People v. Example (2026 NY Slip Op 04123) | New York Court of Appeals | 2026\n")


def test_resolve_filed_after_and_missing_token_exits_cleanly(monkeypatch):
    assert sync_courtlistener.resolve_filed_after("2024-05-01", 14) == "2024-05-01"
    expected = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=14)).isoformat()
    assert sync_courtlistener.resolve_filed_after("", 14) == expected
    assert sync_courtlistener.resolve_filed_after("", 0) == ""

    monkeypatch.delenv("COURTLISTENER_API_TOKEN", raising=False)
    rc = sync_courtlistener.main(["--sync-v4-opinions", "--dry-run", "--courts", "tex"])
    assert rc == 2
