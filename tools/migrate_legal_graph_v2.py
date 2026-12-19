"""Idempotent, additive multi-jurisdiction schema migration for Octo `legal_graph`.

Adds jurisdiction, authority_level, parent_work_id, and citation_canonical to `legal_graph.work`,
bitemporal `valid_time` to `legal_graph.expression`, and `legal_graph.concept_tag` for governed
FOLIO concept IRIs. Backfills existing Colorado and Federal works deterministically.

Usage:
  python tools/migrate_legal_graph_v2.py --dry-run
  python tools/migrate_legal_graph_v2.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_BASE = "https://octodb.design-bakery.com/api"
DEFAULT_WS = "76d7577b-2274-42b4-a8dc-1ff1c0efa741"

DDL_STATEMENTS = [
    "ALTER TABLE legal_graph.work ADD COLUMN IF NOT EXISTS jurisdiction TEXT",
    "ALTER TABLE legal_graph.work ADD COLUMN IF NOT EXISTS authority_level TEXT",
    "ALTER TABLE legal_graph.work ADD COLUMN IF NOT EXISTS parent_work_id TEXT",
    "ALTER TABLE legal_graph.work ADD COLUMN IF NOT EXISTS citation_canonical TEXT",
    "CREATE INDEX IF NOT EXISTS work_jurisdiction_idx ON legal_graph.work (jurisdiction, node_type, decided_on DESC)",
    "CREATE INDEX IF NOT EXISTS work_parent_idx ON legal_graph.work (parent_work_id) WHERE parent_work_id IS NOT NULL",
    "ALTER TABLE legal_graph.expression ADD COLUMN IF NOT EXISTS valid_time TSTZRANGE",
    "CREATE INDEX IF NOT EXISTS expression_valid_time_idx ON legal_graph.expression USING gist (valid_time) WHERE valid_time IS NOT NULL",
    (
        "CREATE TABLE IF NOT EXISTS legal_graph.concept_tag ("
        "work_id TEXT NOT NULL REFERENCES legal_graph.work(work_id) ON DELETE CASCADE, "
        "concept_iri TEXT NOT NULL, "
        "label TEXT NOT NULL, "
        "source TEXT NOT NULL DEFAULT 'folio', "
        "confidence REAL NOT NULL DEFAULT 1.0, "
        "recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
        "PRIMARY KEY (work_id, concept_iri))"
    ),
    "CREATE INDEX IF NOT EXISTS concept_tag_iri_idx ON legal_graph.concept_tag (concept_iri)",
]

BACKFILL_STATEMENTS = [
    """
    UPDATE legal_graph.work
    SET
      jurisdiction = CASE
        WHEN court_id = 'Supreme Court of the United States' THEN 'us'
        WHEN court_id = 'United States Court of Appeals for the First Circuit' THEN 'us-fed-1'
        WHEN court_id = 'United States Court of Appeals for the Second Circuit' THEN 'us-fed-2'
        WHEN court_id = 'United States Court of Appeals for the Third Circuit' THEN 'us-fed-3'
        WHEN court_id = 'United States Court of Appeals for the Fourth Circuit' THEN 'us-fed-4'
        WHEN court_id = 'United States Court of Appeals for the Fifth Circuit' THEN 'us-fed-5'
        WHEN court_id = 'United States Court of Appeals for the Sixth Circuit' THEN 'us-fed-6'
        WHEN court_id = 'United States Court of Appeals for the Seventh Circuit' THEN 'us-fed-7'
        WHEN court_id = 'United States Court of Appeals for the Eighth Circuit' THEN 'us-fed-8'
        WHEN court_id = 'United States Court of Appeals for the Ninth Circuit' THEN 'us-fed-9'
        WHEN court_id = 'United States Court of Appeals for the Tenth Circuit' THEN 'us-fed-10'
        WHEN court_id = 'United States Court of Appeals for the Eleventh Circuit' THEN 'us-fed-11'
        WHEN court_id = 'United States Court of Appeals for the District of Columbia Circuit' THEN 'us-fed-dc'
        WHEN court_id = 'United States Court of Appeals for the Federal Circuit' THEN 'us-fed-cafc'
        WHEN court_id = 'United States Code' THEN 'us'
        WHEN court_id = 'Code of Federal Regulations' THEN 'us'
        WHEN court_id ILIKE 'United States %' THEN 'us'
        WHEN court_id = 'Supreme Court of Colorado' THEN 'us-co'
        WHEN court_id = 'Colorado Court of Appeals' THEN 'us-co'
        WHEN court_id = 'Colorado Revised Statutes' THEN 'us-co'
        WHEN court_id ILIKE '%Colorado%' OR court_id ILIKE 'Colo.%' OR court_id LIKE '%Cty. Dist. Ct.' OR court_id = 'Denver Super. Ct.' OR work_id LIKE 'C.R.S.%' THEN 'us-co'
        ELSE jurisdiction
      END,
      authority_level = CASE
        WHEN node_type = 'node:statute' OR court_id IN ('Colorado Revised Statutes', 'United States Code') THEN 'statute'
        WHEN node_type = 'node:regulation' OR court_id = 'Code of Federal Regulations' THEN 'regulation'
        WHEN court_id IN ('Supreme Court of the United States', 'Supreme Court of Colorado') THEN 'supreme_court'
        WHEN court_id LIKE 'United States Court of Appeals%' OR court_id = 'Colorado Court of Appeals' THEN 'appellate'
        WHEN court_id ILIKE 'United States %District%' OR court_id ILIKE '%Bankruptcy%' OR court_id LIKE '%Cty. Dist. Ct.' OR court_id = 'Denver Super. Ct.' THEN 'trial'
        WHEN court_id ILIKE '%Colorado%' OR court_id ILIKE 'Colo.%' THEN 'other'
        WHEN court_id ILIKE 'United States %' THEN 'other'
        ELSE authority_level
      END,
      citation_canonical = COALESCE(citation_canonical, work_id)
    WHERE jurisdiction IS NULL OR authority_level IS NULL OR citation_canonical IS NULL
    """.strip()
]

VERIFY_SQL = (
    "SELECT COALESCE(jurisdiction, '<null>') AS jurisdiction, COALESCE(authority_level, '<null>') AS authority_level, "
    "count(*) AS cnt FROM legal_graph.work GROUP BY 1, 2 ORDER BY cnt DESC LIMIT 40"
)

UNMAPPED_SQL = "SELECT court_id, count(*) AS cnt FROM legal_graph.work WHERE jurisdiction IS NULL GROUP BY court_id ORDER BY cnt DESC LIMIT 20"


def octo_query(base: str, ws: str, key: str, sql: str, params=None, timeout: int = 120):
    body: dict = {"sql": sql}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        f"{base.rstrip('/')}/workspaces/{ws}/query",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "precedent-migrate/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"Octo SQL HTTP {e.code}: {detail}") from e


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    stmts = DDL_STATEMENTS + BACKFILL_STATEMENTS
    if args.dry_run:
        for i, s in enumerate(stmts, 1):
            print(f"[{i}/{len(stmts)}] {s[:160]}")
        return 0

    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if not key:
        print("OCTO_API_KEY is required for --apply", file=sys.stderr)
        return 2
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)

    for i, s in enumerate(stmts, 1):
        print(f"applying [{i}/{len(stmts)}]: {s.splitlines()[0][:100]}...", flush=True)
        octo_query(base, ws, key, s)

    dist = octo_query(base, ws, key, VERIFY_SQL).get("rows") or []
    print("\n=== JURISDICTION / AUTHORITY DISTRIBUTION ===")
    for r in dist:
        print(f"  {r['jurisdiction']:14s} {r['authority_level']:16s} {r['cnt']}")

    unmapped = octo_query(base, ws, key, UNMAPPED_SQL).get("rows") or []
    if unmapped:
        print("\n=== UNMAPPED COURT IDS ===")
        for r in unmapped:
            print(f"  {r['court_id']!r}: {r['cnt']}")
    else:
        print("\nAll works mapped to a jurisdiction.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
