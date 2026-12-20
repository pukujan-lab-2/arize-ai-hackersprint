"""Tests for live CourtListener Atom feeds, FOLIO ontology parsing, and caveat-disclaimer skipping in support_claims()."""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from app import agents  # noqa: E402
import ingest_folio  # noqa: E402
import sync_courtlistener  # noqa: E402

SAMPLE_ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>CourtListener.com Custom Search Feed</title>
  <entry>
    <title>Jones v. People</title>
    <link href="https://www.courtlistener.com/opinion/11436173/jones-v-people/" />
    <summary>&lt;p&gt;2026 CO 75 Supreme Court of Colorado, En Banc December 14, 2026. The court held permits require photo ID.&lt;/p&gt;</summary>
  </entry>
</feed>
"""

SAMPLE_FOLIO_OWL = """<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns:owl="http://www.w3.org/2002/07/owl#"
         xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#"
         xmlns:skos="http://www.w3.org/2004/02/skos/core#">
  <owl:Class rdf:about="https://folio.openlegalstandard.org/R123">
    <rdfs:label>Firearms Law</rdfs:label>
    <skos:definition>Laws governing possession, transfer, and carrying of firearms.</skos:definition>
  </owl:Class>
  <owl:Class rdf:about="https://folio.openlegalstandard.org/R456">
    <rdfs:label>Search and Seizure</rdfs:label>
    <skos:definition>Fourth Amendment rules governing government searches.</skos:definition>
  </owl:Class>
</rdf:RDF>
"""


def test_parse_atom_opinions_extracts_date_court_and_clean_text():
    recs = sync_courtlistener.parse_atom_opinions(SAMPLE_ATOM, "colo", fallback_date="2026-12-19")
    assert len(recs) == 1
    r = recs[0]
    assert r["decided_on"] == "2026-12-14"
    assert r["jurisdiction"] == "us-co"
    assert r["authority_level"] == "supreme_court"
    assert r["court_id"] == "Supreme Court of Colorado"
    assert "<p>" not in r["body"]
    assert "photo ID" in r["body"]
    assert r["ext_ids"]["cl_opinion_id"] == "11436173"


def test_parse_folio_owl_extracts_classes_and_definitions():
    concepts = ingest_folio.parse_folio_owl(SAMPLE_FOLIO_OWL)
    assert len(concepts) == 2
    labels = {c["label"] for c in concepts}
    assert labels == {"Firearms Law", "Search and Seizure"}
    assert "Fourth Amendment" in concepts[1]["definition"]


def test_support_claims_skips_pure_caveat_disclaimer_note():
    cites = [
        {
            "ref": "[1]",
            "id": "C.R.S. § 18-12-204",
            "chunk_id": "crs:204:0",
            "passages": [{"chunk_id": "crs:204:0", "text": "The permittee shall carry the permit with valid photo identification."}],
        }
    ]
    memo = (
        '**Short answer:** "The permittee shall carry the permit with valid photo identification." [1]\n\n'
        "### Caveat\nVerify current text and jurisdiction limits before relying on this summary; not legal advice [1]."
    )
    claims, _ = agents.support_claims(memo, cites)
    assert len(claims) == 1
    assert claims[0]["verbatim"] is True
