"""Tests for Phase 3 live official sourcing (USLM XML, CourtListener courts CSV), incremental vector sync, and RRF hybrid fusion."""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from app import jurisdiction, octo_retriever  # noqa: E402
import ingest_uscode  # noqa: E402
import sync_courtlistener  # noqa: E402
import sync_vectors  # noqa: E402

SAMPLE_USLM = """<?xml version="1.0" encoding="UTF-8"?>
<uscDoc xmlns="http://xml.house.gov/schemas/uslm/1.0">
  <main>
    <title identifier="/us/usc/t18">
      <chapter identifier="/us/usc/t18/ch44">
        <num value="44">CHAPTER 44—</num>
        <heading>FIREARMS</heading>
        <section identifier="/us/usc/t18/s922">
          <num value="922">§ 922.</num>
          <heading>Unlawful acts</heading>
          <subsection identifier="/us/usc/t18/s922/a">
            <num value="a">(a)</num>
            <content>It shall be unlawful for any person except a licensed importer, licensed manufacturer, or licensed dealer to engage in the business of importing, manufacturing, or dealing in firearms.</content>
          </subsection>
        </section>
      </chapter>
      <chapter identifier="/us/usc/t18/ch1">
        <num value="1">CHAPTER 1—</num>
        <section identifier="/us/usc/t18/s1">
          <num value="1">§ 1.</num>
          <heading>Other chapter</heading>
          <content>Not firearms.</content>
        </section>
      </chapter>
    </title>
  </main>
</uscDoc>
"""

SAMPLE_COURTS_CSV = """id,short_name,full_name,jurisdiction,appeals_to,in_use
scotus,Supreme Court,Supreme Court of the United States,F,,t
ca10,10th Cir.,United States Court of Appeals for the Tenth Circuit,F,scotus,t
colo,Colo.,Colorado Supreme Court,S,scotus,t
coloctapp,Colo. App.,Colorado Court of Appeals,S,colo,t
"""


def test_parse_uslm_xml_filters_chapter_and_preserves_spans():
    recs = ingest_uscode.parse_uslm_xml(SAMPLE_USLM, 18, "2026-12-19", chapter_filter="44")
    assert len(recs) == 1
    r = recs[0]
    assert r["work_id"] == "18 U.S.C. § 922"
    assert r["node_type"] == "node:statute"
    assert r["jurisdiction"] == "us"
    assert r["authority_level"] == "statute"
    assert "18 USC 922" in r["aliases"]
    assert "licensed dealer" in r["chunks"][0]["body"]
    assert r["chunks"][0]["char_end"] - r["chunks"][0]["char_start"] == len(r["chunks"][0]["body"])


def test_parse_courts_csv_keeps_binding_hierarchy():
    rows = sync_courtlistener.parse_courts_csv(SAMPLE_COURTS_CSV)
    by_id = {r["court_id"]: r for r in rows}
    assert by_id["ca10"]["appeals_to"] == "scotus"
    assert by_id["coloctapp"]["appeals_to"] == "colo"
    assert by_id["scotus"]["appeals_to"] is None
    assert by_id["colo"]["in_use"] is True


def test_vector_sync_skips_unchanged_chunks_and_detects_edits():
    chunks = [
        {"chunk_id": "c1", "body": "Firearms transaction record Form 4473."},
        {"chunk_id": "c2", "body": "Updated retention period."},
    ]
    h1 = sync_vectors.chunk_sha256(chunks[0]["body"])
    h2_old = sync_vectors.chunk_sha256("Old retention period.")
    existing = {
        "c1": f"{sync_vectors.DEFAULT_MODEL}:{h1}",
        "c2": f"{sync_vectors.DEFAULT_MODEL}:{h2_old}",
    }
    changed = sync_vectors.filter_changed_chunks(chunks, existing, sync_vectors.DEFAULT_MODEL)
    assert [c["chunk_id"] for c in changed] == ["c2"]
    assert sync_vectors.point_id_for_chunk("c1") == sync_vectors.point_id_for_chunk("c1")
    assert sync_vectors.point_id_for_chunk("c1") != sync_vectors.point_id_for_chunk("c2")


def test_rrf_fuse_boosts_items_appearing_in_both_lexical_and_vector():
    lex = [{"work_id": "A", "score": 0.9}, {"work_id": "B", "score": 0.5}]
    vec = [{"work_id": "C", "dense": 0.92}, {"work_id": "B", "dense": 0.85}]
    fused = octo_retriever._rrf_fuse(lex, vec, k=60)
    assert fused[0]["work_id"] == "B"
    assert {r["work_id"] for r in fused} == {"A", "B", "C"}
    assert "rrf" in fused[0]


def test_qdrant_search_gracefully_returns_none_when_unconfigured(monkeypatch):
    monkeypatch.delenv("OCTO_QDRANT_URL", raising=False)
    monkeypatch.delenv("OCTO_EMBED_URL", raising=False)
    assert octo_retriever._qdrant_search("gun permit", ["us-co"]) is None


def test_freshness_summary_uses_injected_query_fn():
    sample = [{"source_key": "ecfr:27:part478", "jurisdiction": "us", "release_label": "2026-12-17", "record_count": 111}]
    assert jurisdiction.freshness_summary(query_fn=lambda: sample) == sample


def test_courtlistener_expanded_courts_and_atom_feed_options():
    expected_courts = {
        "utah": "us-ut",
        "utahctapp": "us-ut",
        "wyo": "us-wy",
        "nm": "us-nm",
        "nmctapp": "us-nm",
        "kan": "us-ks",
        "kanctapp": "us-ks",
        "okla": "us-ok",
        "oklacivapp": "us-ok",
        "oklacrimapp": "us-ok",
        "cal": "us-ca",
        "calctapp": "us-ca",
        "ny": "us-ny",
        "nyappdiv": "us-ny",
        "tex": "us-tx",
        "texcrimapp": "us-tx",
        "texapp": "us-tx",
        "fla": "us-fl",
        "fladistctapp": "us-fl",
    }
    for cid, jur in expected_courts.items():
        assert cid in sync_courtlistener.COURT_META, cid
        assert sync_courtlistener.COURT_META[cid][0] == jur

    assert sync_courtlistener.source_prefix_for("dateFiled desc", "") == "opinions"
    assert sync_courtlistener.source_prefix_for("citeCount desc", "") == "landmark"
    assert sync_courtlistener.source_prefix_for("citeCount desc", "homestead") == "topic"

    url = sync_courtlistener.build_atom_feed_url("cal", order="citeCount desc", query="search warrant")
    assert "court=cal" in url
    assert "order_by=citeCount+desc" in url
    assert "q=search+warrant" in url
