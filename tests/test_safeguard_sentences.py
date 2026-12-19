"""A citation belongs to the sentence it follows, even when the writer puts it after the full stop."""

from app import agents

LONG = "Generally no because Colorado requires a warrant before searching a car once probable cause exists"


def test_a_citation_after_the_full_stop_counts_for_that_sentence():
    text = f"**Short answer:** {LONG}, absent a recognized exception. [1][4]\n\nMore words follow here and are cited [2]."
    assert agents.uncited_claims(text) == []


def test_a_citation_before_the_full_stop_still_counts():
    assert agents.uncited_claims(f"{LONG} [1].") == []


def test_a_sentence_with_no_citation_is_still_flagged():
    text = f"{LONG}, absent a recognized exception. [1][4] This second sentence makes a claim with no source at all."
    flagged = agents.uncited_claims(text)
    assert len(flagged) == 1
    assert flagged[0].startswith("This second sentence")


def test_a_lone_citation_group_is_never_a_sentence_of_its_own():
    assert agents.split_sentences("One thing is true here for sure. [1][4] Another is true too. [2]") == [
        "One thing is true here for sure. [1][4]",
        "Another is true too. [2]",
    ]


def test_support_claims_take_the_whole_sentence_when_the_citation_follows_the_stop(monkeypatch):
    monkeypatch.setattr(agents, "_cited_span", lambda cite, sentence: ("chunk-1", "the cited passage"))
    cites = [{"ref": "[1]", "id": "case-1"}]
    claims, unchecked = agents.support_claims(f"{LONG}, absent a recognized exception. [1]", cites)
    assert unchecked == []
    assert len(claims) == 1
    assert claims[0]["text"].startswith("Generally no because")
    assert claims[0]["citation"] == "[1]"


def test_a_quoted_claim_checks_the_passage_not_just_the_quote():
    # Returning only the quoted words asked the checker whether six words entail the claim, which it
    # answered by abstaining, so every answer failed the support gate.
    passage = (
        "Under the automobile exception, an officer may search a vehicle without a warrant when "
        "there is probable cause to believe it contains evidence of a crime. The scope of the search "
        "is limited by the object of the search."
    )
    cite = {"ref": "[1]", "chunk_id": "c1", "passages": [{"chunk_id": "c1", "text": passage}]}
    sentence = 'The court held that "an officer may search a vehicle without a warrant" when cause exists [1].'
    chunk_id, cited = agents._cited_span(cite, sentence)
    assert chunk_id == "c1"
    assert len(cited) > len("an officer may search a vehicle without a warrant")
    assert "automobile exception" in cited


def test_a_claim_without_a_quote_still_checks_the_passage():
    passage = "Probable cause to search a car requires specific facts, not a hunch."
    cite = {"ref": "[2]", "chunk_id": "c2", "passages": [{"chunk_id": "c2", "text": passage}]}
    chunk_id, cited = agents._cited_span(cite, "A hunch is not enough to search a car [2].")
    assert (chunk_id, cited) == ("c2", passage)


def test_a_quotation_verbatim_in_its_passage_needs_no_model_check(monkeypatch):
    passage = 'Under the automobile exception, "an officer may search a vehicle without a warrant" when there is probable cause to believe it holds evidence.'
    cite = {"ref": "[1]", "chunk_id": "c1", "passages": [{"chunk_id": "c1", "text": passage}]}
    text = 'The court held that "an officer may search a vehicle without a warrant" in that situation [1].'

    def boom(*args, **kwargs):
        raise AssertionError("a verbatim quotation should not be sent to the checker")

    monkeypatch.setattr(agents.engine, "check", boom)
    support = agents._support(text, [cite])
    assert support["ran"] is True
    assert support["abstain"] is False
    assert support["verbatim_claims"] == 1
    assert support["claims"] == 0


def test_a_claim_that_is_not_a_quotation_still_goes_to_the_checker(monkeypatch):
    cite = {"ref": "[2]", "chunk_id": "c2", "passages": [{"chunk_id": "c2", "text": "Probable cause requires specific facts."}]}
    seen = {}

    def fake(claims):
        seen["claims"] = claims
        return {"abstain": False, "answer_confidence": 0.9}

    monkeypatch.setattr(agents.engine, "check", fake)
    support = agents._support("A hunch is not enough to search a car here [2].", [cite])
    assert support["verbatim_claims"] == 0
    assert seen["claims"] == [{"text": "A hunch is not enough to search a car here.", "cited_text": "Probable cause requires specific facts."}]


def test_a_quote_that_differs_only_by_curly_punctuation_is_still_verbatim():
    # The source prints vehicle’s with a curly apostrophe; the model wrote it straight. The words are the
    # same, so the claim is the evidence and must not be sent to the checker (stored run 224353-1b3398).
    passage = "Thus, “the police may conduct a warrantless search if the vehicle’s unavailability is a risk.” Meyer."
    cite = {"ref": "[1]", "chunk_id": "c1", "passages": [{"chunk_id": "c1", "text": passage}]}
    text = 'Thiret [1] - "the police may conduct a warrantless search if the vehicle\'s unavailability is a risk".'
    claims, _ = agents.support_claims(text, [cite])
    assert [c["verbatim"] for c in claims] == [True]


def _cites(*scores):
    return [{"title": f"Case {i}", "passage": "some text", "score": x} for i, x in enumerate(scores)]


def test_a_reranked_retrieval_with_low_scores_is_off_corpus():
    # 'I meant a gun license' retrieved driver's, liquor and contract licence cases; the reranker scored the best at -1.57.
    assert agents._coverage("I meant a gun license", _cites(-1.57, -3.96, -4.76), reranked=True) == "off_corpus"
    assert agents._coverage("Hello", _cites(0.06, 0.06, 0.05), reranked=True) == "off_corpus"


def test_a_reranked_retrieval_with_high_scores_is_on_point():
    assert agents._coverage("Where is it illegal to carry a firearm in Colorado?", _cites(5.26, 5.16, 4.01), reranked=True) == "on_point"


def test_without_a_rerank_stage_the_old_test_stands():
    assert agents._coverage("gun license", _cites(0.08, 0.08), reranked=False) == "on_point"


def test_the_no_authority_answer_is_not_a_failed_check():
    class _Run:
        def claim(self, *a, **k):
            pass

        def event(self, *a, **k):
            pass

        def release(self, *a, **k):
            pass

    out = agents.safeguard(_Run(), "q", {"citations": []}, {"text": agents.NO_AUTHORITY, "provider": "scope:no-authority"})
    assert out["pass"] is True and out["used"] == []


def test_a_cached_retrieval_is_recognised_as_reranked_by_its_source_label():
    # The shared retrieval cache returns passages without a stage list; its source still says 'rerank'.
    assert agents._was_reranked({"stages": [], "source": "engine:parse+bm25+dense+hybrid+graph+rerank"})
    assert agents._was_reranked({"stages": [{"name": "rerank", "skipped": False}], "source": "x"})
    assert not agents._was_reranked({"stages": [{"name": "rerank", "skipped": True}], "source": "engine:parse+bm25"})
    assert not agents._was_reranked({"stages": [], "source": "octo-live"})


def test_a_reranked_passage_below_the_floor_is_not_offered():
    assert agents._below_floor(-1.2) and not agents._below_floor(0.4)
    assert not agents._below_floor(None) and not agents._below_floor(True)


def test_the_checked_claim_is_plain_prose():
    claim = agents._claim_text("**Short answer:** Police may search a car with probable cause [1][4].")
    assert claim == "Police may search a car with probable cause."


def test_a_sentence_citing_two_authorities_is_checked_against_both_passages():
    cites = [
        {"ref": "[1]", "chunk_id": "c1", "passages": [{"chunk_id": "c1", "text": "Probable cause is required."}]},
        {"ref": "[4]", "chunk_id": "c4", "passages": [{"chunk_id": "c4", "text": "A warrant is preferred where practicable."}]},
    ]
    claims, unchecked = agents.support_claims("Police need probable cause and should get a warrant where practicable [1][4].", cites)
    assert unchecked == [] and len(claims) == 1
    assert "Probable cause is required." in claims[0]["cited_text"] and "A warrant is preferred" in claims[0]["cited_text"]


def test_split_sentences_preserves_legal_abbreviations_bullets_and_skips_headings():
    memo = (
        "**Short answer:** No—carrying a concealed handgun in Colorado requires a valid permit [1].\n\n"
        "### Key authorities\n"
        '- **C.R.S. § 18-12-214** [3] - "A permit issued pursuant to this part 2 does not authorize a person to carry a concealed handgun onto the real property... of a public elementary, middle, junior high, or high..."\n'
        '- **Regents of the University of Colorado v. Students for Concealed Carry on Campus, LLC** [6] - criteria "should be consistent throughout the state..."\n\n'
        "### Caveat\n"
        "Colorado-only authority; verify current statutes and facts."
    )
    sents = agents.split_sentences(memo)
    assert not any(s.startswith("#") for s in sents)
    assert any(s.startswith("**C.R.S. § 18-12-214** [3]") and "public elementary" in s for s in sents)
    assert any("v. Students for Concealed Carry" in s and s.endswith('state..."') for s in sents)
    assert len(sents) == 4


def test_ellipsized_and_bracketed_case_quotes_count_as_verbatim_in_order():
    passage_214 = (
        "A permit issued pursuant to this part 2 does not authorize a person to carry a concealed handgun onto the real property, "
        "or into any improvements erected thereon, of a public elementary, middle, junior high, or high school."
    )
    passage_213 = (
        "18-12-213. Reciprocity. (1) A permit to carry a concealed handgun or a concealed weapon that is issued by a state "
        "that recognizes the validity of permits issued pursuant to this part 2 shall be valid in this state in all respects."
    )
    cites = [
        {"ref": "[3]", "chunk_id": "c3", "passages": [{"chunk_id": "c3", "text": passage_214}]},
        {"ref": "[4]", "chunk_id": "c4", "passages": [{"chunk_id": "c4", "text": passage_213}]},
    ]
    memo = (
        "### Key authorities\n"
        '- **C.R.S. § 18-12-214** [3] - "A permit issued pursuant to this part 2 does not authorize a person to carry a concealed handgun onto the real property... of a public elementary, middle, junior high, or high..."\n'
        '- **C.R.S. § 18-12-213** [4] - "[a] permit to carry a concealed handgun... issued by a state that recognizes the validity of permits issued pursuant to this part 2 shall be valid in this state..."'
    )
    claims, unchecked = agents.support_claims(memo, cites)
    assert unchecked == []
    assert len(claims) == 2
    assert all(c["verbatim"] for c in claims)
    # Fabricated or out-of-order segments must NOT count as verbatim.
    assert not agents._quote_is_verbatim(
        'Statute [3] - "A permit issued pursuant to this part 2... completely invented clause here."',
        passage_214,
    )
    assert not agents._quote_is_verbatim(
        'Statute [3] - "of a public elementary, middle, junior high, or high... does not authorize a person to carry a concealed handgun."',
        passage_214,
    )
