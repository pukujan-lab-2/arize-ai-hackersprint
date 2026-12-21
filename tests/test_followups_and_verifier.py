"""Tests for multi-state follow-up rewrites, plain-English explain mode, and multi-citation verifier budgeting."""

from app import agents


def test_rewrite_system_is_not_colorado_only():
    assert "Colorado" not in agents._REWRITE_SYSTEM
    assert "federal and state" in agents._REWRITE_SYSTEM.lower()


def test_standalone_query_includes_jurisdiction_hint(monkeypatch):
    seen = {}

    def fake_complete(system, prompt, max_tokens, **kwargs):
        seen["prompt"] = prompt
        return "Oklahoma homestead exemption against creditors", "fake/model"

    from app import llm

    monkeypatch.setattr(llm, "complete", fake_complete)
    out = agents.standalone_query(
        "What about farm land?",
        ("How does Oklahoma protect a family homestead?", "Title 31 governs homesteads."),
        jurisdiction_label="Oklahoma",
    )
    assert out == "Oklahoma homestead exemption against creditors"
    assert "Jurisdiction: Oklahoma" in seen["prompt"]


def test_explain_followup_reuses_prior_authorities_and_memo(monkeypatch):
    called = {"retrieve": False, "explain_prior": None}

    def fail_retriever(*args, **kwargs):
        called["retrieve"] = True
        raise AssertionError("explain follow-up should reuse prior authorities instead of searching again")

    def fake_answer(run, question, ret, prior=None, explain_full_prior=None):
        called["explain_prior"] = explain_full_prior
        called["cites"] = ret["citations"]
        return {"text": "**Short answer:** Explained plainly [1].", "provider": "fake/explain"}

    def fake_safeguard(run, question, ret, ans):
        return {
            "pass": True,
            "regex_pass": True,
            "used": ["[1]"],
            "invalid": [],
            "unknown_authorities": [],
            "unsupported_claims": [],
            "support": {"ran": True, "abstain": False, "answer_confidence": 1.0},
            "disclaimer": agents.DISCLAIMER,
        }

    monkeypatch.setattr(agents, "retriever", fail_retriever)
    monkeypatch.setattr(agents, "answer", fake_answer)
    monkeypatch.setattr(agents, "safeguard", fake_safeguard)

    prev = {
        "run_id": "prev-1",
        "session_id": "sess-1",
        "question": "How does Oklahoma protect a family homestead?",
        "answer": "**Short answer:** Oklahoma protects homesteads [1].",
        "citations": [{"ref": "[1]", "id": "ok-1", "title": "Adams v. State", "passage": "Full homestead rule."}],
        "edges": [],
        "seeds": [],
        "passage_source": "octo-hybrid",
        "documents": [],
        "retrieval": {"source": "octo-hybrid", "stages": []},
        "jurisdiction": {"jurisdiction": "us-ok", "label": "Oklahoma"},
    }
    res = agents.run_pipeline("explain", prev=prev)
    assert called["retrieve"] is False
    assert called["explain_prior"] == prev["answer"]
    assert called["cites"] == prev["citations"]
    assert res["jurisdiction"]["jurisdiction"] == "us-ok"
    assert res["safeguard"]["pass"] is True


def test_support_claims_budgets_all_refs_when_multiple_citations_are_long():
    cites = []
    for i in range(1, 6):
        marker = f"UNIQUE_RULE_MARKER_{i}"
        passage = f"{marker} " + ("x" * 1950)
        cites.append(
            {
                "ref": f"[{i}]",
                "id": f"doc-{i}",
                "chunk_id": f"doc-{i}:0",
                "passages": [{"chunk_id": f"doc-{i}:0", "text": passage}],
            }
        )
    memo = "**Short answer:** Federal rules bar deceptive acts and preserve stricter state laws [1][2][3][4][5]."
    claims, unchecked = agents.support_claims(memo, cites)
    assert not unchecked
    assert len(claims) == 1
    cited_window = claims[0]["cited_text"][:4800]
    for i in range(1, 6):
        assert f"[{i}]:" in cited_window
        assert f"UNIQUE_RULE_MARKER_{i}" in cited_window
