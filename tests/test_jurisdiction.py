"""Unit tests for multi-jurisdiction routing, honest unloaded-state refusals, and eCFR XML parsing."""

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from app import agents, jurisdiction  # noqa: E402
import ingest_ecfr  # noqa: E402

SAMPLE_ECFR_XML = """<?xml version="1.0" encoding="UTF-8"?>
<DLPSTEXTCLASS>
  <DIV5 N="478" TYPE="PART">
    <HEAD>PART 478—COMMERCE IN FIREARMS AND AMMUNITION</HEAD>
    <DIV8 N="478.124" TYPE="SECTION">
      <HEAD>§ 478.124 Firearms transaction record.</HEAD>
      <P>(a) A licensed importer, licensed manufacturer, or licensed dealer shall not sell or otherwise dispose of any firearm to any person, other than another licensee, unless the licensee records the transaction on a firearms transaction record, Form 4473.</P>
      <P>(b) The licensee shall retain each Form 4473 in alphabetical or chronological order.</P>
    </DIV8>
  </DIV5>
</DLPSTEXTCLASS>
"""


@pytest.mark.parametrize(
    "question,expected_code,expected_explicit",
    [
        ("Can I carry a gun in Colorado without a license?", "us-co", True),
        ("What does C.R.S. § 18-12-204 require?", "us-co", True),
        ("What does Cal. Civ. Code § 1946.2 require?", "us-ca", True),
        ("What does N.Y. Penal Law § 265.01 prohibit?", "us-ny", True),
        ("What does Tex. Penal Code § 46.02 say?", "us-tx", True),
        ("What does Fla. Stat. § 222.01 cover?", "us-fl", True),
        ("What does Utah Code § 78B-5-503 exempt?", "us-ut", True),
        ("What does Wyo. Stat. § 1-20-101 cover?", "us-wy", True),
        ("What does N.M. Stat. § 42-10-9 cover?", "us-nm", True),
        ("What does Kan. Stat. § 60-2301 cover?", "us-ks", True),
        ("What does Okla. Stat. tit. 31 § 1 cover?", "us-ok", True),
        ("What are the homestead rules in Florida?", "us-fl", True),
        ("Can police search my car in New York without a warrant?", "us-ny", True),
        ("What are the federal requirements under 27 CFR Part 478?", "us", True),
        ("How did SCOTUS rule on qualified immunity?", "us", True),
        ("When can police search me in or ok to do it?", None, False),
        ("Is it ok if a friend holds my id or de facto property?", None, False),
    ],
)
def test_detect_jurisdiction_and_avoid_two_letter_false_positives(question, expected_code, expected_explicit):
    got = jurisdiction.detect(question)
    assert got["jurisdiction"] == expected_code
    assert got["explicit"] is expected_explicit


def test_scope_for_includes_state_federal_and_circuit():
    assert jurisdiction.scope_for("us-co") == ["us-co", "us", "us-fed-10"]
    assert jurisdiction.scope_for("us-ny") == ["us-ny", "us", "us-fed-2"]
    assert "us" in jurisdiction.scope_for("us")
    assert "us-fed-10" in jurisdiction.scope_for("us")


def test_is_covered_refuses_only_explicit_unloaded_jurisdiction():
    loaded = {"us-co": 40907, "us": 1677, "us-fed-10": 125}
    assert jurisdiction.is_covered(jurisdiction.detect("gun carry in Colorado"), loaded) is True
    assert jurisdiction.is_covered(jurisdiction.detect("27 CFR Part 478"), loaded) is True
    assert jurisdiction.is_covered(jurisdiction.detect("search warrant rules"), loaded) is True
    assert jurisdiction.is_covered(jurisdiction.detect("homestead exemption in Florida"), loaded) is False


def test_unloaded_jurisdiction_refusal_passes_safeguard(monkeypatch, tmp_path):
    from app import coord

    monkeypatch.setenv("RETRIEVAL_MODE", "octo")
    monkeypatch.setattr(jurisdiction, "loaded_jurisdictions", lambda: {"us-co": 40907, "us": 1677})
    monkeypatch.setattr(coord, "ROOT", tmp_path)
    monkeypatch.setattr(coord, "CLAIM", tmp_path / ".coord" / "assignment.json")
    res = agents.run_pipeline("What is the homestead exemption in Florida?", run_id="test-fl-refusal")
    assert res["coverage"] == "unloaded_jurisdiction"
    assert res["provider"] == "scope:unloaded-jurisdiction"
    assert res["safeguard"]["pass"] is True
    assert "Florida" in res["answer"]
    assert "Colorado" in res["answer"]
    assert "currently covered jurisdiction" in res["answer"]


def test_parse_ecfr_xml_preserves_hierarchy_spans_and_aliases():
    records = ingest_ecfr.parse_ecfr_xml(SAMPLE_ECFR_XML, 27, "478", "2026-12-17")
    assert len(records) == 1
    rec = records[0]
    assert rec["work_id"] == "27 C.F.R. § 478.124"
    assert rec["node_type"] == "node:regulation"
    assert rec["jurisdiction"] == "us"
    assert rec["authority_level"] == "regulation"
    assert rec["parent_work_id"] == "27 C.F.R. Part 478"
    assert rec["valid_date"] == "2026-12-17"
    assert "27 CFR 478.124" in rec["aliases"]
    assert len(rec["chunks"]) == 1
    ch = rec["chunks"][0]
    assert "Form 4473" in ch["body"]
    assert ch["char_end"] - ch["char_start"] == len(ch["body"])


def test_fts_terms_strips_scoped_state_and_noise_words():
    from app import octo_retriever

    co_terms = octo_retriever._fts_terms(
        "can i carry a gun in colorado without a gun license? (firearm, concealed handgun, permit)",
        ["us-co", "us", "us-fed-10"],
    )
    assert "colorado" not in co_terms
    for word in ("carry", "gun", "license", "firearm", "concealed", "handgun", "permit"):
        assert word in co_terms

    fed_terms = octo_retriever._fts_terms("federal recordkeeping requirements under 27 CFR Part 478", ["us"])
    for noise in ("federal", "requirements", "cfr", "part"):
        assert noise not in fed_terms
    for keep in ("recordkeeping", "478"):
        assert keep in fed_terms


def test_scoped_sql_uses_fast_ts_rank():
    from app import octo_retriever

    assert "ts_rank(" in octo_retriever._SCOPED_SQL
    assert "ts_rank_cd(" not in octo_retriever._SCOPED_SQL


def test_state_scoped_retrieval_queries_target_state_first(monkeypatch):
    from app import octo_retriever

    monkeypatch.setenv("OCTO_API_KEY", "test-key")
    monkeypatch.setenv("OCTO_MODE", "live")
    monkeypatch.setattr(octo_retriever, "_truth_warnings", lambda _ids: {})
    calls = []

    def fake_sql(sql, params=None, timeout=8):
        calls.append((sql, params))
        if "w.jurisdiction = $2" in sql:
            return [
                {
                    "chunk_id": "ut:1:0",
                    "work_id": "State v. Valdez (CL 9452101)",
                    "case_name": "State v. Valdez",
                    "court_id": "Utah Supreme Court",
                    "decided_on": "2026-12-20",
                    "ext_ids": {},
                    "jurisdiction": "us-ut",
                    "authority_level": "supreme_court",
                    "node_type": "node:case",
                    "char_start": 0,
                    "char_end": 40,
                    "score": 0.12,
                    "body": "officers obtained a search warrant",
                }
            ]
        return [
            {
                "chunk_id": "us:1:0",
                "work_id": "Marron v. United States, 275 U.S. 192",
                "case_name": "Marron v. United States",
                "court_id": "Supreme Court of the United States",
                "decided_on": "1927-11-21",
                "ext_ids": {},
                "jurisdiction": "us",
                "authority_level": "supreme_court",
                "node_type": "node:case",
                "char_start": 0,
                "char_end": 40,
                "score": 0.20,
                "body": "search warrant requirement",
            }
        ]

    monkeypatch.setattr(octo_retriever, "_octo_sql", fake_sql)
    terms = octo_retriever._fts_terms("What do Utah Supreme Court decisions say about search warrant disputes?", ["us-ut", "us", "us-fed-10"])
    for noise in ("decisions", "say", "about", "disputes", "utah"):
        assert noise not in terms
    res = octo_retriever._live_scoped("Utah search warrant decisions", ["us-ut", "us", "us-fed-10"])
    assert any("w.jurisdiction = $2" in sql for sql, _ in calls)
    assert res and res[0]["jurisdiction"] == "us-ut"
    assert "covered U.S. state and federal" in agents.NO_AUTHORITY


@pytest.mark.parametrize(
    "question,expected_code,expected_inferred_fed",
    [
        ("What happens to my home if I file for bankruptcy?", "us", True),
        ("What are the four fair use factors for copyright?", "us", True),
        ("What does COPPA require for websites?", "us", True),
        ("Can a debt collector call me at work under FDCPA?", "us", True),
        ("Can police search my car in Los Angeles?", "us-ca", False),
        ("What are the eviction notice rules in Austin?", "us-tx", False),
        ("Is weed legal in NYC?", "us-ny", False),
        ("Can I carry a firearm in Miami?", "us-fl", False),
        ("Search warrant rules in Salt Lake City", "us-ut", False),
        ("Traffic stop rules in Boulder County", "us-co", False),
    ],
)
def test_detect_federal_topics_and_city_county_hints(question, expected_code, expected_inferred_fed):
    got = jurisdiction.detect(question)
    assert got["jurisdiction"] == expected_code
    assert bool(got.get("inferred_federal")) is expected_inferred_fed


def test_resolve_precedence_and_county_handling():
    # 1. Explicit location in question overrides dropdown
    r1 = jurisdiction.resolve("What about in New York?", selected_jurisdiction="us-tx", selected_county="Travis")
    assert r1["jurisdiction"] == "us-ny"
    assert r1["source"] == "question"
    assert r1["county"] is None

    # 2. Selected jurisdiction wins over topic-inferred federal (so TX homestead bankruptcy stays TX-scoped)
    r2 = jurisdiction.resolve("What happens to my home if I file for bankruptcy?", selected_jurisdiction="us-tx", selected_county="Travis")
    assert r2["jurisdiction"] == "us-tx"
    assert r2["source"] == "selected"
    assert r2["county"] == "Travis"

    # 3. Topic-inferred federal applies when chooser is Auto
    r3 = jurisdiction.resolve("What happens to my home if I file for bankruptcy?", selected_jurisdiction="auto")
    assert r3["jurisdiction"] == "us"
    assert r3["source"] == "inferred_federal"
    assert r3["county"] is None

    # 4. City/county hint extracts county cleanly
    r4 = jurisdiction.resolve("Warrantless car search in Boulder County", selected_jurisdiction="auto")
    assert r4["jurisdiction"] == "us-co"
    assert r4["county"] == "Boulder"

    # 5. Plain auto when nothing matches
    r5 = jurisdiction.resolve("Explain negligence", selected_jurisdiction=None)
    assert r5["jurisdiction"] is None
    assert r5["source"] == "auto"


def test_api_ask_passes_jurisdiction_and_county_and_dedupes_separately(monkeypatch, tmp_path):
    import json
    import time

    from fastapi.testclient import TestClient

    from app import server

    calls = []
    (tmp_path / "runs").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "ROOT", tmp_path)
    server._recent_q.clear()

    def fake_run_and_log(question, rid, prev=None, jurisdiction=None, county=None):
        calls.append((question, rid, jurisdiction, county))
        d = tmp_path / "runs" / rid
        d.mkdir(parents=True, exist_ok=True)
        (d / "result.json").write_text(
            json.dumps({"run_id": rid, "question": question, "elapsed_s": 0.1, "provider": "fake", "citations": [], "safeguard": {"pass": True}})
        )

    monkeypatch.setattr(server, "_run_and_log", fake_run_and_log)
    client = TestClient(server.app)

    r_tx = client.post("/api/ask", json={"question": "homestead foreclosure protections unique-t1", "jurisdiction": "us-tx", "county": "Travis"})
    assert r_tx.status_code == 200
    for _ in range(40):
        if len(calls) >= 1 and not server.limits.run_lock.locked():
            break
        time.sleep(0.05)
    r_co = client.post("/api/ask", json={"question": "homestead foreclosure protections unique-t1", "jurisdiction": "us-co", "county": "Boulder"})
    assert r_co.status_code == 200
    assert r_tx.json()["run_id"] != r_co.json()["run_id"]
    for _ in range(40):
        if len(calls) >= 2:
            break
        time.sleep(0.05)
    assert any(c[2] == "us-tx" and c[3] == "Travis" for c in calls)
    assert any(c[2] == "us-co" and c[3] == "Boulder" for c in calls)


def test_live_scoped_prepends_statute_lead_subsection_and_preserves_both_passages(monkeypatch):
    from app import octo_retriever

    monkeypatch.setenv("OCTO_API_KEY", "test-key")
    monkeypatch.setenv("OCTO_MODE", "live")
    monkeypatch.setattr(octo_retriever, "_truth_warnings", lambda _ids: {})

    lead_text = (
        "C.R.S. § 18-12-105 | Unlawfully carrying a concealed weapon - unlawful possession of weapons. | "
        "Colorado Revised Statutes 2024 (1) A person commits a class 1 misdemeanor if such person knowingly carries a concealed firearm."
    )
    matched_text = (
        "C.R.S. § 18-12-105 | Unlawfully carrying a concealed weapon - unlawful possession of weapons. | "
        "Colorado Revised Statutes 2024 (2) It is not an offense if the defendant was in his or her own dwelling."
    )

    def fake_sql(sql, params=None, timeout=8):
        if "c.ord = 0" in sql:
            assert params == [["C.R.S. § 18-12-105"]]
            return [{"work_id": "C.R.S. § 18-12-105", "chunk_id": "crs:2024:18-12-105:0", "body": lead_text}]
        return [
            {
                "chunk_id": "crs:2024:18-12-105:1",
                "ord": 1,
                "work_id": "C.R.S. § 18-12-105",
                "case_name": "Unlawfully carrying a concealed weapon",
                "court_id": "Colorado",
                "decided_on": "2024-01-01",
                "ext_ids": {},
                "jurisdiction": "us-co",
                "authority_level": "statute",
                "node_type": "node:statute",
                "char_start": None,
                "char_end": None,
                "score": 0.15,
                "body": matched_text,
            },
            {
                "chunk_id": "case:1:2",
                "ord": 2,
                "work_id": "People v. Sample, 100 P.3d 1",
                "case_name": "People v. Sample",
                "court_id": "Supreme Court of Colorado",
                "decided_on": "2005-01-01",
                "ext_ids": {},
                "jurisdiction": "us-co",
                "authority_level": "supreme_court",
                "node_type": "node:case",
                "char_start": 0,
                "char_end": 40,
                "score": 0.08,
                "body": "later paragraph from an opinion",
            },
        ]

    monkeypatch.setattr(octo_retriever, "_octo_sql", fake_sql)
    res = octo_retriever._live_scoped("carry gun without license", ["us-co", "us", "us-fed-10"])
    statute = next(item for item in res if item["work_id"] == "C.R.S. § 18-12-105")
    case = next(item for item in res if item["work_id"] == "People v. Sample, 100 P.3d 1")

    assert "(1) A person commits a class 1 misdemeanor" in statute["text"]
    assert "(2) It is not an offense" in statute["text"]
    assert "[Matched subsection]" in statute["text"]
    assert [p["chunk_id"] for p in statute["passages"]] == ["crs:2024:18-12-105:0", "crs:2024:18-12-105:1"]
    assert "passages" not in case


def test_drafter_and_repair_prompts_avoid_robotic_unknown_label(monkeypatch, tmp_path):
    from app import coord, llm

    monkeypatch.setattr(coord, "ROOT", tmp_path)
    monkeypatch.setattr(coord, "CLAIM", tmp_path / ".coord" / "assignment.json")
    seen_sys = []

    def fake_stream(sys_p, umsg, max_tokens, on_delta=None, fallback=None):
        seen_sys.append(sys_p)
        return "**Short answer:** ok [1].", "fake"

    def fake_complete(sys_p, prompt, max_tokens):
        seen_sys.append(sys_p)
        return "**Short answer:** fixed [1].", "fake"

    monkeypatch.setattr(llm, "complete_stream", fake_stream)
    monkeypatch.setattr(llm, "complete", fake_complete)
    run = coord.Run("test-natural-gaps")
    cites = [{"ref": "[1]", "id": "C.R.S. § 18-12-105", "title": "Unlawful carry", "type": "statute", "passage": "test passage"}]
    agents.answer(run, "carry gun?", {"citations": cites, "jurisdiction": {"label": "Colorado"}})
    agents._repair_answer(run, "carry gun?", {"citations": cites}, {"text": "bad"}, {"unsupported_claims": ["missing"]})

    assert len(seen_sys) == 2
    assert "UNKNOWN/unsupported" not in seen_sys[0]
    assert "natural English" in seen_sys[0]
    assert "state UNKNOWN if unsupported" not in seen_sys[1]
    assert "plain English" in seen_sys[1]


def test_live_scoped_fetches_internal_exception_subsection_and_cross_ref_work(monkeypatch):
    from app import octo_retriever

    monkeypatch.setenv("OCTO_API_KEY", "test-key")
    monkeypatch.setenv("OCTO_MODE", "live")
    monkeypatch.setattr(octo_retriever, "_truth_warnings", lambda _ids: {})

    stay_a = (
        "11 U.S.C. § 362 | Automatic stay | U.S. Code (2026-12-20) (a) Except as provided in subsection (b) of this section, a petition operates as a stay."
    )
    stay_b = "11 U.S.C. § 362 | Automatic stay | U.S. Code (2026-12-20) (b) The filing of a petition does not operate as a stay of a criminal action."
    fair_use = "17 U.S.C. § 107 | Fair use | U.S. Code (2026-12-20) Notwithstanding the provisions of sections 106 and 106A, fair use is not an infringement."
    sec_106 = "17 U.S.C. § 106 | Exclusive rights | U.S. Code (2026-12-20) Subject to sections 107 through 122, the owner has exclusive rights."

    def fake_sql(sql, params=None, timeout=8):
        if "c.ord BETWEEN 1 AND 3" in sql:
            return [{"work_id": "11 U.S.C. § 362", "chunk_id": "usc:11:362:1", "ord": 1, "body": stay_b}]
        if "WHERE e.work_id = ANY($1) AND c.ord = 0" in sql and "w.case_name" in sql:
            return [
                {
                    "work_id": "17 U.S.C. § 106",
                    "case_name": "Exclusive rights",
                    "court_id": "U.S. Congress",
                    "decided_on": "2026-12-20",
                    "ext_ids": {},
                    "jurisdiction": "us",
                    "authority_level": "statute",
                    "node_type": "node:statute",
                    "chunk_id": "usc:17:106:0",
                    "ord": 0,
                    "char_start": 0,
                    "char_end": 80,
                    "body": sec_106,
                }
            ]
        return [
            {
                "chunk_id": "usc:11:362:0",
                "ord": 0,
                "work_id": "11 U.S.C. § 362",
                "case_name": "Automatic stay",
                "court_id": "U.S. Congress",
                "decided_on": "2026-12-20",
                "ext_ids": {},
                "jurisdiction": "us",
                "authority_level": "statute",
                "node_type": "node:statute",
                "char_start": 0,
                "char_end": 90,
                "score": 0.20,
                "body": stay_a,
            },
            {
                "chunk_id": "usc:17:107:0",
                "ord": 0,
                "work_id": "17 U.S.C. § 107",
                "case_name": "Fair use",
                "court_id": "U.S. Congress",
                "decided_on": "2026-12-20",
                "ext_ids": {},
                "jurisdiction": "us",
                "authority_level": "statute",
                "node_type": "node:statute",
                "char_start": 0,
                "char_end": 90,
                "score": 0.15,
                "body": fair_use,
            },
        ]

    monkeypatch.setattr(octo_retriever, "_octo_sql", fake_sql)
    res = octo_retriever._live_scoped("bankruptcy fair use", ["us"])
    stay = next(item for item in res if item["work_id"] == "11 U.S.C. § 362")
    assert "[Cross-referenced exception]" in stay["text"]
    assert "does not operate as a stay" in stay["text"]
    assert [p["chunk_id"] for p in stay["passages"]] == ["usc:11:362:0", "usc:11:362:1"]

    xref = next((item for item in res if item["work_id"] == "17 U.S.C. § 106"), None)
    assert xref is not None
    assert xref["provenance"] == "cross-reference"


def test_setup_ducklake_idempotent_exports_and_specs():
    import setup_ducklake

    class FakeClient:
        ws = "ws-1"

        def __init__(self):
            self.exports = [{"id": "e1", "dataset": "precedent-works"}]
            self.specs = [{"specId": "s1", "slug": "corpus-by-jurisdiction"}]
            self.created_exports = []
            self.created_specs = []

        def request(self, method, path, body=None, timeout=20):
            if method == "GET" and path.endswith("/analytics/exports"):
                return {"exports": self.exports}
            if method == "POST" and path.endswith("/analytics/exports"):
                self.created_exports.append(body["dataset"])
                return {"export": {"id": f"e-{body['dataset']}", "dataset": body["dataset"]}}
            if method == "GET" and path.endswith("/analytics/specs"):
                return {"specs": self.specs}
            if method == "POST" and path.endswith("/analytics/specs"):
                self.created_specs.append(body["slug"])
                return {"spec": {"specId": f"s-{body['slug']}", "slug": body["slug"]}}
            raise AssertionError(f"unexpected {method} {path}")

    fake = FakeClient()
    exps = setup_ducklake.ensure_exports(fake)
    specs = setup_ducklake.ensure_specs(fake)
    assert len(exps) == 3
    assert fake.created_exports == ["precedent-sync-state", "precedent-folio-concepts"]
    assert len(specs) == 2
    assert fake.created_specs == ["sync-freshness-summary"]
