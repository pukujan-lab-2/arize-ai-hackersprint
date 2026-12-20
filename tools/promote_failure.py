"""Promote a failed live run (`runs/<id>/result.json`) into a regression counter-example case."""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "legal_counterexamples.json"


def build_case(result: dict, case_id: str | None = None, category: str = "promoted_failure", expect: str = "answer") -> dict:
    question = str(result.get("question") or "").strip()
    if not question:
        raise ValueError("result.json has no question field")
    slug = re.sub(r"[^a-z0-9]+", "-", question.lower()).strip("-")[:36] or str(result.get("run_id") or "case")
    cid = case_id or f"promoted-{slug}"
    case: dict = {"id": cid, "category": category, "expect": expect, "question": question}
    sg = result.get("safeguard") or {}
    if sg.get("unknown_authorities"):
        case["must_not_cite"] = "|".join(re.escape(str(u)) for u in sg["unknown_authorities"][:3])
    return case


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("result_json", help="Path to runs/<id>/result.json")
    ap.add_argument("--id", default="")
    ap.add_argument("--category", default="promoted_failure")
    ap.add_argument("--expect", default="answer")
    ap.add_argument("--write", action="store_true", help="Append directly to tests/fixtures/legal_counterexamples.json")
    args = ap.parse_args(argv)

    result = json.loads(pathlib.Path(args.result_json).read_text(encoding="utf-8"))
    case = build_case(result, args.id or None, args.category, args.expect)
    if args.write:
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        if any(c["id"] == case["id"] for c in data["cases"]):
            print(f"Case {case['id']} already exists in {FIXTURE}", file=sys.stderr)
            return 1
        data["cases"].append(case)
        FIXTURE.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(f"Added {case['id']} to {FIXTURE}")
    else:
        print(json.dumps(case, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
