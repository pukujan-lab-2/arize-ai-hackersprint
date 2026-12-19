"""Idempotent batch sync of `legal_graph.work` and `legal_graph.citation_edges` into Octo ArcadeDB.

Uses Octo's app-owned `legal` namespace (never touches the reserved `ledger` namespace) via
`POST /api/graph/upsert`.

Usage:
  python tools/sync_octo_graph.py --limit-works 500 --limit-edges 2000 --dry-run
  python tools/sync_octo_graph.py --limit-works 500 --limit-edges 2000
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


def _req(method: str, url: str, key: str, body=None, timeout: int = 60):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "precedent-graph-sync/1.0",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {url} HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}") from e


def _chunked(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--namespace", default="legal")
    ap.add_argument("--limit-works", type=int, default=500)
    ap.add_argument("--limit-edges", type=int, default=2000)
    ap.add_argument("--batch-size", type=int, default=100)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    if args.namespace == "ledger":
        print("Refusing to write to reserved 'ledger' namespace", file=sys.stderr)
        return 2

    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if not key:
        print("OCTO_API_KEY is required", file=sys.stderr)
        return 2
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_BASE).rstrip("/")
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)

    works = (
        _req(
            "POST",
            f"{base}/workspaces/{ws}/query",
            key,
            {
                "sql": (
                    "SELECT work_id, node_type, court_id, jurisdiction, authority_level, case_name, decided_on "
                    "FROM legal_graph.work ORDER BY decided_on DESC NULLS LAST, work_id LIMIT $1"
                ),
                "params": [args.limit_works],
                "rowLimit": args.limit_works,
            },
        ).get("rows")
        or []
    )

    work_ids = [w["work_id"] for w in works]
    edges = []
    if args.limit_edges > 0 and work_ids:
        edges = (
            _req(
                "POST",
                f"{base}/workspaces/{ws}/query",
                key,
                {
                    "sql": ("SELECT source_id, target_id, edge_key FROM legal_graph.citation_edges WHERE source_id = ANY($1) OR target_id = ANY($1) LIMIT $2"),
                    "params": [work_ids, args.limit_edges],
                    "rowLimit": args.limit_edges,
                },
            ).get("rows")
            or []
        )

    nodes = [
        {
            "type": "LegalWork",
            "key": w["work_id"],
            "properties": {
                "case_name": str(w.get("case_name") or w["work_id"])[:300],
                "node_type": str(w.get("node_type") or "node:case"),
                "court_id": str(w.get("court_id") or ""),
                "jurisdiction": str(w.get("jurisdiction") or ""),
                "authority_level": str(w.get("authority_level") or ""),
                "decided_on": str(w.get("decided_on") or "")[:10],
            },
        }
        for w in works
    ]
    edge_docs = [
        {
            "type": "CITES",
            "key": str(e.get("edge_key") or f"{e['source_id']}->{e['target_id']}"),
            "fromType": "LegalWork",
            "fromKey": e["source_id"],
            "toType": "LegalWork",
            "toKey": e["target_id"],
            "properties": {"source": "citation_edges"},
        }
        for e in edges
        if e.get("source_id") and e.get("target_id")
    ]
    # Ensure edge endpoints exist as LegalWork nodes before upserting edges.
    known_keys = {n["key"] for n in nodes}
    for e in edge_docs:
        for k in (e["fromKey"], e["toKey"]):
            if k not in known_keys:
                known_keys.add(k)
                nodes.append({"type": "LegalWork", "key": k, "properties": {"case_name": k[:300], "node_type": "node:stub"}})

    print(f"prepared {len(nodes)} LegalWork nodes and {len(edge_docs)} CITES edges for namespace '{args.namespace}'")
    if args.dry_run:
        return 0

    for batch in _chunked(nodes, args.batch_size):
        _req("POST", f"{base}/graph/upsert", key, {"workspaceId": ws, "namespace": args.namespace, "nodes": batch})
    for batch in _chunked(edge_docs, args.batch_size):
        _req("POST", f"{base}/graph/upsert", key, {"workspaceId": ws, "namespace": args.namespace, "edges": batch})

    print(f"synced {len(nodes)} nodes and {len(edge_docs)} edges into ArcadeDB namespace '{args.namespace}'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
