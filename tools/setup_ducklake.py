"""Idempotent setup and verification for Precedent's Octo DuckLake archive (Zstd Parquet snapshots + DuckDB SQL).

Uses only Python's standard library against Octo's existing analytics HTTP API:
  - Registers 3 daily snapshot exports (`precedent-works`, `precedent-sync-state`, `precedent-folio-concepts`)
  - Registers 2 saved DuckDB analytics query specs (`corpus-by-jurisdiction`, `sync-freshness-summary`)
  - Optionally triggers an immediate export run and executes a live verification query over Parquet.

Usage:
  python tools/setup_ducklake.py --status
  python tools/setup_ducklake.py --run-now --verify
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.request
import uuid

DEFAULT_BASE = "https://octodb.design-bakery.com/api"
DEFAULT_WS = "76d7577b-2274-42b4-a8dc-1ff1c0efa741"

EXPORT_SPECS = [
    {"dataset": "precedent-works", "sourceSchema": "legal_graph", "sourceTable": "work", "mode": "snapshot", "everyMinutes": 1440},
    {"dataset": "precedent-sync-state", "sourceSchema": "legal_graph", "sourceTable": "sync_state", "mode": "snapshot", "everyMinutes": 1440},
    {"dataset": "precedent-folio-concepts", "sourceSchema": "legal_graph", "sourceTable": "folio_concept", "mode": "snapshot", "everyMinutes": 1440},
]

QUERY_SPECS = [
    {
        "slug": "corpus-by-jurisdiction",
        "dataset": "precedent-works",
        "sql": "SELECT jurisdiction, authority_level, count(*)::BIGINT AS works FROM data GROUP BY 1, 2 ORDER BY works DESC",
        "params": [],
    },
    {
        "slug": "sync-freshness-summary",
        "dataset": "precedent-sync-state",
        "sql": (
            "SELECT jurisdiction, count(*)::BIGINT AS sources, sum(record_count)::BIGINT AS total_records, "
            "max(last_synced_at) AS latest_sync FROM data GROUP BY 1 ORDER BY total_records DESC"
        ),
        "params": [],
    },
]


class OctoAnalyticsClient:
    def __init__(self, base_url: str, workspace_id: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.ws = workspace_id
        self.api_key = api_key

    def request(self, method: str, path: str, body: dict | None = None, timeout: int = 20) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Authorization": f"Bearer {self.api_key}", "User-Agent": "precedent-ducklake/1"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}


def ensure_exports(client: OctoAnalyticsClient) -> list[dict]:
    existing = client.request("GET", f"/workspaces/{client.ws}/analytics/exports").get("exports") or []
    by_dataset = {e.get("dataset"): e for e in existing if e.get("dataset")}
    results = []
    for cfg in EXPORT_SPECS:
        ds = cfg["dataset"]
        if ds in by_dataset:
            results.append(by_dataset[ds])
        else:
            created = client.request("POST", f"/workspaces/{client.ws}/analytics/exports", cfg).get("export") or {}
            results.append(created)
    return results


def ensure_specs(client: OctoAnalyticsClient) -> list[dict]:
    existing = client.request("GET", f"/workspaces/{client.ws}/analytics/specs").get("specs") or []
    by_slug = {s.get("slug"): s for s in existing if s.get("slug")}
    results = []
    for spec in QUERY_SPECS:
        slug = spec["slug"]
        if slug in by_slug:
            results.append(by_slug[slug])
        else:
            created = client.request("POST", f"/workspaces/{client.ws}/analytics/specs", spec).get("spec") or {}
            results.append(created)
    return results


def _drain_jobs(client: OctoAnalyticsClient, attempts: int = 10) -> None:
    for _ in range(attempts):
        client.request("POST", f"/jobs/run?workspaceId={client.ws}", {}, timeout=60)
        time.sleep(0.4)


def run_exports(client: OctoAnalyticsClient, exports: list[dict]) -> list[dict]:
    for exp in exports:
        eid = exp.get("id")
        if not eid:
            continue
        client.request(
            "POST",
            f"/workspaces/{client.ws}/analytics/exports/{eid}/run",
            {"idempotencyKey": f"precedent-ducklake-{exp.get('dataset')}-{int(time.time())}"},
        )
    _drain_jobs(client, attempts=8)
    summaries = []
    for cfg in EXPORT_SPECS:
        slug = cfg["dataset"]
        snaps = client.request("GET", f"/workspaces/{client.ws}/datasets/{slug}/snapshots?order=desc").get("snapshots") or []
        latest = snaps[0] if snaps else None
        summaries.append(
            {
                "dataset": slug,
                "snapshots": len(snaps),
                "latestSeq": latest.get("snapshotSeq") if latest else None,
                "rowCount": latest.get("rowCount") if latest else None,
            }
        )
    return summaries


def verify_query(client: OctoAnalyticsClient, spec_slug: str = "corpus-by-jurisdiction") -> dict:
    specs = client.request("GET", f"/workspaces/{client.ws}/analytics/specs").get("specs") or []
    target = next((s for s in specs if s.get("slug") == spec_slug), None)
    if not target:
        raise RuntimeError(f"Spec not found: {spec_slug}")
    ds_by_slug = {s["slug"]: s["dataset"] for s in QUERY_SPECS}
    submitted = client.request(
        "POST",
        f"/workspaces/{client.ws}/analytics/queries",
        {
            "idempotencyKey": f"verify-{spec_slug}-{uuid.uuid4().hex[:8]}",
            "dataset": target.get("dataset") or ds_by_slug[spec_slug],
            "querySpec": target["specId"],
        },
    )
    job_id = (submitted.get("job") or {}).get("id")
    if not job_id:
        raise RuntimeError(f"No job id returned for spec {spec_slug}")
    result_id = None
    for _ in range(15):
        _drain_jobs(client, attempts=1)
        st = client.request("GET", f"/workspaces/{client.ws}/analytics/queries/{job_id}")
        if st.get("state") == "completed" and st.get("resultId"):
            result_id = st["resultId"]
            break
        if st.get("state") == "failed":
            raise RuntimeError(f"Query failed: {st.get('errorSummary') or st.get('errorCode')}")
    if not result_id:
        raise RuntimeError(f"Timed out waiting for query job {job_id}")
    rows = client.request("GET", f"/workspaces/{client.ws}/analytics/results/{result_id}/rows").get("rows") or []
    return {"spec": spec_slug, "rowCount": len(rows), "sample": rows[:10]}


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up and verify Precedent DuckLake archives in Octo.")
    parser.add_argument("--run-now", action="store_true", help="Trigger all DuckLake snapshot exports immediately.")
    parser.add_argument("--verify", action="store_true", help="Run DuckDB verification query over Parquet snapshot.")
    parser.add_argument("--status", action="store_true", help="Print current datasets, exports, and specs read-only.")
    args = parser.parse_args()

    api_key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if not api_key:
        raise SystemExit("OCTO_API_KEY is required")
    client = OctoAnalyticsClient(os.environ.get("OCTO_BASE_URL", DEFAULT_BASE), os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS), api_key)

    if args.status and not (args.run_now or args.verify):
        datasets = client.request("GET", f"/workspaces/{client.ws}/datasets").get("datasets") or []
        exports = client.request("GET", f"/workspaces/{client.ws}/analytics/exports").get("exports") or []
        specs = client.request("GET", f"/workspaces/{client.ws}/analytics/specs").get("specs") or []
        print(json.dumps({"datasets": datasets, "exports": len(exports), "specs": len(specs)}, indent=2))
        return 0

    exports = ensure_exports(client)
    out: dict = {"exports": [e.get("dataset") for e in exports]}
    if args.run_now:
        out["snapshots"] = run_exports(client, exports)
    specs = ensure_specs(client)
    out["specs"] = [s.get("slug") for s in specs]
    if args.verify:
        out["verify"] = verify_query(client, "corpus-by-jurisdiction")
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
