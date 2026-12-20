"""Everyday words are searched together with the statute's own words (never instead of them)."""

from app import agents


def test_a_gun_licence_question_gains_the_statutory_words():
    q = "Is it legal to carry a gun without a license in Colorado?"
    assert agents.expand_query(q) == q + " (firearm, concealed handgun, permit)"


def test_a_gun_question_without_a_licence_does_not_gain_permit():
    assert agents.expand_query("Can I keep a pistol at home?") == "Can I keep a pistol at home? (firearm, concealed handgun)"


def test_other_questions_are_untouched():
    for q in ("When can police search a car without a warrant in Colorado?", "A license to practise law", "hello"):
        assert agents.expand_query(q) == q


def test_the_original_wording_is_kept_so_nothing_is_lost():
    q = "Do I need a gun license?"
    assert agents.expand_query(q).startswith(q)


def test_everyday_legal_synonyms_expand_cleanly():
    weed = agents.expand_query("is it legal to smoke weed in new york")
    assert weed.startswith("is it legal to smoke weed in new york (")
    for term in ("marijuana", "cannabis", "controlled substance"):
        assert term in weed

    fired = agents.expand_query("I got fired in Texas")
    for term in ("wrongful termination", "employment", "wages", "discrimination"):
        assert term in fired

    evict = agents.expand_query("What happens if I get evicted in Florida?")
    for term in ("landlord", "tenant", "lease"):
        assert term in evict

    dui = agents.expand_query("Can I get a DUI in Utah?")
    for term in ("driving under the influence", "intoxication"):
        assert term in dui


def test_stack_reports_configured_llm_chain_dynamically(monkeypatch):
    import json

    from fastapi.testclient import TestClient

    from app import llmchain, server

    monkeypatch.setenv(
        "LLM_CHAIN",
        json.dumps([{"name": "litellm-deepseek", "base_url": "http://lite-llm/v1", "model": "vibe/deepseek-v4.1-flash", "key_env": "LITELLM_API_KEY"}]),
    )
    llmchain._reset()
    try:
        data = TestClient(server.app).get("/api/stack").json()
        assert "litellm-deepseek (vibe/deepseek-v4.1-flash)" in data["model"]["path"]
        assert "InferHub" not in data["model"]["path"]
        assert "vibe/deepseek-v4.1-flash" in data["model"]["how"]
    finally:
        llmchain._reset()
