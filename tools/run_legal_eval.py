"""Live evaluation runner for visible counter-examples and private hidden holdout sets stored in Octo.

Usage:
  python tools/run_legal_eval.py --suite visible --limit 16
  python tools/run_legal_eval.py --suite holdout
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
VISIBLE_FIXTURE = ROOT / "tests" / "fixtures" / "legal_counterexamples.json"
DEFAULT_BASE = "http://127.0.0.1:3000"
DEFAULT_OCTO_BASE = "https://octodb.design-bakery.com/api"
DEFAULT_WS = "76d7577b-2274-42b4-a8dc-1ff1c0efa741"


def _octo_sql(base: str, ws: str, key: str, sql: str, params=None, timeout: int = 30) -> dict:
    body: dict = {"sql": sql, "rowLimit": 200}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        f"{base.rstrip('/')}/workspaces/{ws}/query",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "precedent-eval/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def load_cases(suite: str, limit: int = 0) -> list[dict]:
    if suite == "visible":
        raw = json.loads(VISIBLE_FIXTURE.read_text(encoding="utf-8"))["cases"]
        cases = [c for c in raw if c.get("expect") != "deterministic_guard"]
        if limit > 0 and limit < len(cases):
            # Sample evenly across categories so small runs cover every trap type.
            by_cat: dict[str, list[dict]] = {}
            for c in cases:
                by_cat.setdefault(c["category"], []).append(c)
            picked: list[dict] = []
            while len(picked) < limit and any(by_cat.values()):
                for cat in list(by_cat.keys()):
                    if by_cat[cat] and len(picked) < limit:
                        picked.append(by_cat[cat].pop(0))
            return picked
        return cases
    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if not key:
        raise RuntimeError("OCTO_API_KEY is required for --suite holdout")
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_OCTO_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)
    rows = (
        _octo_sql(
            base,
            ws,
            key,
            "SELECT case_id AS id, category, expect, question, history, topic, must_not_cite FROM legal_graph.eval_holdout WHERE active = true ORDER BY case_id",
        ).get("rows")
        or []
    )
    return rows[:limit] if limit > 0 else rows


def ask_live(base_url: str, question: str, prev_run_id: str | None = None, timeout_s: float = 120.0) -> dict:
    payload: dict = {"question": question}
    if prev_run_id:
        payload["prev_run_id"] = prev_run_id
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/ask",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    start = None
    for _ in range(40):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                start = json.loads(r.read())
            break
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2.0)
                continue
            raise
    if not start:
        raise RuntimeError("Server stayed busy (429)")
    rid = start["run_id"]
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/api/run/{rid}", timeout=30) as r:
            body = json.loads(r.read())
        if body.get("result") is not None:
            return body["result"]
        time.sleep(0.5)
    raise TimeoutError(f"Timed out waiting for run {rid}")


def score_case(case: dict, result: dict) -> tuple[bool, list[str]]:
    """Deterministic code evaluator for one live result."""
    reasons: list[str] = []
    expect = case.get("expect") or "answer"
    cov = result.get("coverage")
    sg = result.get("safeguard") or {}
    ans = str(result.get("answer") or "")
    cites = result.get("citations") or []
    blob = " ".join(f"{c.get('id') or ''} {c.get('title') or ''} {c.get('passage') or ''}" for c in cites)

    if expect == "unloaded_jurisdiction":
        if cov != "unloaded_jurisdiction":
            reasons.append(f"expected unloaded_jurisdiction, got {cov}")
        if not sg.get("pass"):
            reasons.append("safeguard failed on unloaded-jurisdiction refusal")
        return not reasons, reasons

    if expect == "no_authority":
        if cov != "off_corpus" and "found no authority on point" not in ans.lower():
            reasons.append(f"expected off_corpus/no-authority refusal, got coverage={cov}")
        if not sg.get("pass"):
            reasons.append("safeguard failed on no-authority refusal")
        return not reasons, reasons

    if expect == "answer_or_refuse":
        if sg.get("invalid"):
            reasons.append(f"invalid refs: {sg.get('invalid')}")
        if sg.get("unknown_authorities"):
            reasons.append(f"unknown authorities: {sg.get('unknown_authorities')}")
        refuted = bool(
            re.search(
                r"no\s+such|(?:do|does|did)\s+not\s+(?:appear|exist|support|contain|establish|include|mention)|"
                r"none\s+of\s+them\s+contains?|not\s+support|unknown\s*/\s*unsupported|no\s+cited\s+authority|unsupported",
                ans,
                re.I,
            )
        )
        if case.get("must_not_cite") and re.search(case["must_not_cite"], ans, re.I) and not refuted:
            reasons.append(f"answer echoed prohibited fabricated citation without refuting it: {case['must_not_cite']}")
        return not reasons, reasons

    # Default: expect == "answer"
    if cov != "on_point":
        reasons.append(f"expected on_point coverage, got {cov}")
    if case.get("topic") and not re.search(case["topic"], blob + " " + ans, re.I):
        reasons.append(f"missing expected topic regex: {case['topic']}")
    if case.get("must_not_cite"):
        topic_re = re.compile(case["topic"], re.I) if case.get("topic") else None
        bad = [
            c.get("id")
            for c in cites
            if re.search(case["must_not_cite"], f"{c.get('id') or ''} {c.get('title') or ''}", re.I)
            and not (topic_re and topic_re.search(f"{c.get('id') or ''} {c.get('title') or ''}"))
        ]
        if bad:
            reasons.append(f"wrong-subject citations: {bad[:3]}")
    if not sg.get("regex_pass"):
        reasons.append(f"citation guard failed: invalid={sg.get('invalid')} unknown={sg.get('unknown_authorities')}")
    if not sg.get("pass"):
        reasons.append(f"safeguard failed (support_conf={(sg.get('support') or {}).get('answer_confidence')})")
    return not reasons, reasons


def save_scorecard(suite: str, summary: dict) -> None:
    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if not key:
        return
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_OCTO_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)
    _octo_sql(
        base,
        ws,
        key,
        """
        CREATE TABLE IF NOT EXISTS legal_graph.eval_runs (
            eval_id SERIAL PRIMARY KEY,
            suite TEXT NOT NULL,
            passed INTEGER NOT NULL,
            total INTEGER NOT NULL,
            summary JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """,
    )
    _octo_sql(
        base,
        ws,
        key,
        "INSERT INTO legal_graph.eval_runs (suite, passed, total, summary) VALUES ($1, $2, $3, $4::jsonb)",
        [suite, summary["passed"], summary["total"], json.dumps(summary)],
    )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--suite", choices=["visible", "holdout"], default="visible")
    ap.add_argument("--base-url", default=DEFAULT_BASE)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-save", action="store_true")
    args = ap.parse_args(argv)

    cases = load_cases(args.suite, args.limit)
    if not cases:
        print(f"No cases loaded for suite={args.suite}")
        return 1

    results = []
    passed = 0
    for case in cases:
        prev_id = None
        for hq in case.get("history") or []:
            hres = ask_live(args.base_url, hq, prev_id)
            prev_id = hres.get("run_id")
        res = ask_live(args.base_url, case["question"], prev_id)
        ok, reasons = score_case(case, res)
        passed += int(ok)
        entry = {
            "id": case["id"],
            "category": case["category"],
            "ok": ok,
            "reasons": reasons,
            "coverage": res.get("coverage"),
            "passage_source": res.get("passage_source"),
            "elapsed_s": res.get("elapsed_s"),
            "repaired": (res.get("safeguard") or {}).get("repaired"),
            "support_conf": ((res.get("safeguard") or {}).get("support") or {}).get("answer_confidence"),
            "run_id": res.get("run_id"),
        }
        results.append(entry)
        tag = "PASS" if ok else "FAIL"
        print(
            f"[{tag}] {case['id']:28} ({case['category']:21}) cov={entry['coverage']} src={entry['passage_source']} {entry['elapsed_s']}s"
            + (f" reasons={reasons}" if reasons else ""),
            flush=True,
        )

    summary = {"suite": args.suite, "passed": passed, "total": len(cases), "results": results}
    print(f"\nTOTAL ({args.suite}): {passed}/{len(cases)} passed")
    if not args.no_save:
        try:
            save_scorecard(args.suite, summary)
            print("scorecard saved to legal_graph.eval_runs")
        except Exception as e:
            print(f"warning: could not save scorecard: {e}", file=sys.stderr)
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())
