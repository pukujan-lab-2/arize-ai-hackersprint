"""Outside-the-model verification tests: metamorphic invariants and legal-fault mutation checks.

Proves that Precedent's deterministic verification layers catch invented references, fabricated
statutes, altered quotes, reordered ellipses, and dropped citations without relying on any LLM.
"""

import random

from app import agents, jurisdiction

PASSAGE_204 = (
    "C.R.S. § 18-12-204 | Permit contents - validity - carrying requirements. | Colorado Revised Statutes 2024\n"
    "(2) (a) A permittee, in compliance with the terms of a permit, may carry a concealed handgun as allowed by state law. "
    "The permittee shall carry the permit, together with valid photo identification, at all times."
)
PASSAGE_214 = (
    "C.R.S. § 18-12-214 | Authority granted by permit. | Colorado Revised Statutes 2024\n"
    "(3) A permit issued pursuant to this part 2 does not authorize a person to carry a concealed handgun onto the real property, "
    "or into any improvements erected thereon, of a public elementary, middle, junior high, or high school."
)

CITES = [
    {
        "ref": "[1]",
        "id": "C.R.S. § 18-12-204",
        "title": "C.R.S. § 18-12-204",
        "chunk_id": "crs:204:0",
        "passages": [{"chunk_id": "crs:204:0", "text": PASSAGE_204}],
    },
    {
        "ref": "[2]",
        "id": "C.R.S. § 18-12-214",
        "title": "C.R.S. § 18-12-214",
        "chunk_id": "crs:214:0",
        "passages": [{"chunk_id": "crs:214:0", "text": PASSAGE_214}],
    },
]

GOOD_MEMO = (
    "**Short answer:** A permittee may carry a concealed handgun as allowed by state law [1].\n\n"
    "### Key authorities\n"
    '- **C.R.S. § 18-12-204** [1] - "A permittee, in compliance with the terms of a permit, may carry a concealed handgun as allowed by state law."\n'
    '- **C.R.S. § 18-12-214** [2] - "A permit issued pursuant to this part 2 does not authorize a person to carry a concealed handgun onto the real property... of a public elementary, middle, junior high, or high school."'
)


class _DummyRun:
    def claim(self, *a, **k):
        pass

    def event(self, *a, **k):
        pass

    def release(self, *a, **k):
        pass


# --- Metamorphic invariants ---------------------------------------------------------------------


def test_metamorphic_jurisdiction_swap_colorado_vs_florida():
    loaded = {"us-co": 40907, "us": 1677}
    co = jurisdiction.detect("What are the homestead exemption rules in Colorado?")
    fl = jurisdiction.detect("What are the homestead exemption rules in Florida?")
    assert jurisdiction.is_covered(co, loaded) is True
    assert jurisdiction.is_covered(fl, loaded) is False


def test_metamorphic_citation_format_equivalence():
    forms = [
        "What does C.R.S. 18-12-204 say?",
        "What does C.R.S. § 18-12-204 say?",
        "What does Colorado statute 18-12-204 say?",
    ]
    scopes = [jurisdiction.detect(f)["scope"] for f in forms]
    assert all(s == ["us-co", "us", "us-fed-10"] for s in scopes)


def test_metamorphic_passage_order_invariance():
    base_claims, _ = agents.support_claims(GOOD_MEMO, CITES)
    shuffled = list(CITES)
    random.Random(7).shuffle(shuffled)
    shuffled_claims, _ = agents.support_claims(GOOD_MEMO, shuffled)
    assert [(c["citation"], c["verbatim"]) for c in base_claims] == [(c["citation"], c["verbatim"]) for c in shuffled_claims]


def test_metamorphic_removing_supporting_passage_flips_verbatim_and_unchecked():
    claims_full, unchecked_full = agents.support_claims(GOOD_MEMO, CITES)
    assert unchecked_full == []
    assert sum(1 for c in claims_full if c["verbatim"]) == 2
    # Remove authority [2] from retrieved set: claims referencing [2] lose verbatim support.
    claims_drop, unchecked_drop = agents.support_claims(GOOD_MEMO, [CITES[0]])
    assert len(claims_drop) < len(claims_full)
    assert "[2]" in unchecked_drop or all(c["citation"] != "[2]" for c in claims_drop)


# --- Legal-fault mutation tests -----------------------------------------------------------------


def test_mutant_invented_reference_number_is_rejected():
    mutant = GOOD_MEMO.replace("[1]", "[99]", 1)
    out = agents.safeguard(_DummyRun(), "q", {"citations": CITES}, {"text": mutant, "provider": "fake"})
    assert out["regex_pass"] is False
    assert "[99]" in out["invalid"]
    assert out["pass"] is False


def test_mutant_invented_statute_citation_is_rejected():
    mutant = GOOD_MEMO + "\n- **C.R.S. § 18-12-999** [1] - invented statute."
    out = agents.safeguard(_DummyRun(), "q", {"citations": CITES}, {"text": mutant, "provider": "fake"})
    assert out["regex_pass"] is False
    assert any("18-12-999" in u for u in out["unknown_authorities"])
    assert out["pass"] is False


def test_mutant_altered_word_inside_quote_fails_verbatim():
    mutant = GOOD_MEMO.replace("may carry a concealed handgun", "may never carry a concealed handgun")
    claims, _ = agents.support_claims(mutant, CITES)
    quote_claims = [c for c in claims if "C.R.S. § 18-12-204" in c["text"]]
    assert quote_claims and quote_claims[0]["verbatim"] is False


def test_mutant_swapped_ellipsized_quote_segments_fail_verbatim():
    mutant_line = (
        'C.R.S. § 18-12-214 [2] - "of a public elementary, middle, junior high, or high school... A permit issued pursuant to this part 2 does not authorize"'
    )
    assert agents._quote_is_verbatim(mutant_line, PASSAGE_214) is False


def test_mutant_dropped_citation_from_substantive_claim_is_flagged():
    mutant = GOOD_MEMO.replace("as allowed by state law [1].", "as allowed by state law.")
    uncited = agents.uncited_claims(mutant)
    assert any("permittee may carry" in s for s in uncited)


# --- Fleet reranker calibration invariants ------------------------------------------------------


def test_fleet_rerank_calibration_keeps_on_point_and_drops_off_topic(monkeypatch):
    import io
    import json
    import urllib.request
    from app import octo_retriever

    monkeypatch.setenv("OCTO_RERANK_URL", "http://rerank.test/v1")
    monkeypatch.delenv("BGE_RERANK_OFFSET", raising=False)
    sample = [
        {"work_id": "w-exact", "case_name": "Exact statute", "text": "Colorado concealed handgun permit"},
        {"work_id": "w-secondary", "case_name": "Related statute", "text": "Handgun permit renewal requirements"},
        {"work_id": "w-weak", "case_name": "Weak federal ref", "text": "Federal dealer form"},
        {"work_id": "w-off", "case_name": "Water rights", "text": "Administration of waters"},
    ]
    payload = {
        "results": [
            {"index": 0, "relevance_score": -1.73},
            {"index": 1, "relevance_score": -2.99},
            {"index": 2, "relevance_score": -5.87},
            {"index": 3, "relevance_score": -10.5},
        ]
    }
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=8: io.BytesIO(json.dumps(payload).encode("utf-8")))

    ranked = octo_retriever._fleet_rerank("can i carry a gun in colorado without a license?", sample)
    assert ranked is not None
    by_id = {r["work_id"]: r for r in ranked}
    assert by_id["w-exact"]["rerank_raw"] == -1.73
    assert by_id["w-exact"]["score"] >= 1.0
    assert by_id["w-secondary"]["score"] >= 1.0
    assert not agents._below_floor(by_id["w-exact"]["score"])
    assert not agents._below_floor(by_id["w-secondary"]["score"])
    assert agents._below_floor(by_id["w-weak"]["score"])
    assert agents._below_floor(by_id["w-off"]["score"])
    assert by_id["w-exact"]["score_kind"] == "rerank"

    kept = [r for r in ranked if not agents._below_floor(r["score"])]
    assert agents._coverage("can i carry a gun in colorado without a license?", kept, reranked=True) == "on_point"

    # Off-topic query where every passage scores far below the calibrated threshold yields off_corpus.
    off_payload = {
        "results": [
            {"index": 0, "relevance_score": -10.1},
            {"index": 1, "relevance_score": -10.8},
        ]
    }
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=8: io.BytesIO(json.dumps(off_payload).encode("utf-8")))
    off_ranked = octo_retriever._fleet_rerank("best chocolate cake recipe", sample[:2])
    assert off_ranked is not None
    assert all(agents._below_floor(r["score"]) for r in off_ranked)
    assert agents._coverage("best chocolate cake recipe", off_ranked, reranked=True) == "off_corpus"
