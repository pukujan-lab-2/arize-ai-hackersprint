"""DuckLake snapshot integrity, row-drift, jurisdiction-coverage, and time-travel audit tool.

Reuses `OctoAnalyticsClient` from `tools/setup_ducklake.py` (zero new dependencies).
Saves audit scorecards to `legal_graph.eval_runs` (`suite='ducklake_audit'`) unless `--no-save` is passed.

Usage:
  python tools/audit_ducklake.py
  python tools/audit_ducklake.py --no-save
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(__file__))
import setup_ducklake as dl  # noqa: E402

REQUIRED_DATASETS = ("precedent-works", "precedent-sync-state", "precedent-folio-concepts")
REQUIRED_JURISDICTIONS = ("us", "us-co", "us-ca", "us-ny", "us-tx", "us-fl", "us-ut", "us-wy", "us-nm", "us-ks", "us-ok")
MIN_WORKS_PER_JURISDICTION = 100
MAX_DROP_RATIO = 0.05


def evaluate_audit(
    snapshots_by_dataset: dict[str, list[dict]],
    jurisdiction_rows: list[dict],
    time_travel_rows: list[dict] | None = None,
) -> dict:
    """Pure objective evaluator for DuckLake snapshot health, drift, coverage floors, and time travel."""
    failures: list[str] = []
    checks: dict[str, dict] = {}

    # 1. Presence & drift across required datasets
    for slug in REQUIRED_DATASETS:
        snaps = sorted(snapshots_by_dataset.get(slug) or [], key=lambda s: int(s.get("snapshotSeq") or 0), reverse=True)
        if not snaps:
            failures.append(f"missing_snapshots:{slug}")
            checks[f"dataset:{slug}"] = {"ok": False, "snapshots": 0}
            continue
        latest = snaps[0]
        latest_rows = int(latest.get("rowCount") or 0)
        ok = latest_rows > 0
        detail: dict = {"ok": ok, "snapshots": len(snaps), "latestSeq": latest.get("snapshotSeq"), "latestRows": latest_rows}
        if not ok:
            failures.append(f"empty_snapshot:{slug}")
        if len(snaps) >= 2:
            prev = snaps[1]
            prev_rows = int(prev.get("rowCount") or 0)
            detail["prevSeq"] = prev.get("snapshotSeq")
            detail["prevRows"] = prev_rows
            if prev_rows > 0 and latest_rows < prev_rows * (1.0 - MAX_DROP_RATIO):
                ok = False
                detail["ok"] = False
                failures.append(f"row_drop:{slug}:{prev_rows}->{latest_rows}")
        checks[f"dataset:{slug}"] = detail

    # 2. Coverage floors & null-jurisdiction check from latest DuckDB query
    totals: dict[str, int] = {}
    null_works = 0
    for row in jurisdiction_rows or []:
        jur = row.get("jurisdiction")
        cnt = int(row.get("works") or 0)
        if not jur:
            null_works += cnt
        else:
            totals[str(jur)] = totals.get(str(jur), 0) + cnt
    missing_floor = [j for j in REQUIRED_JURISDICTIONS if totals.get(j, 0) < MIN_WORKS_PER_JURISDICTION]
    if missing_floor:
        failures.append(f"coverage_floor:{','.join(missing_floor)}")
    if null_works > 0:
        failures.append(f"null_jurisdictions:{null_works}")
    checks["coverage_floors"] = {
        "ok": not missing_floor and null_works == 0,
        "nullWorks": null_works,
        "missing": missing_floor,
        "counts": {j: totals.get(j, 0) for j in REQUIRED_JURISDICTIONS},
    }

    # 3. Time-travel consistency against Snapshot #1
    if time_travel_rows is not None:
        works_snaps = sorted(snapshots_by_dataset.get("precedent-works") or [], key=lambda s: int(s.get("snapshotSeq") or 0))
        snap1 = next((s for s in works_snaps if int(s.get("snapshotSeq") or 0) == 1), None)
        tt_total = sum(int(r.get("works") or 0) for r in time_travel_rows)
        expected = int(snap1.get("rowCount") or 0) if snap1 else -1
        tt_ok = snap1 is not None and tt_total == expected
        if not tt_ok:
            failures.append(f"time_travel_mismatch:expected={expected},got={tt_total}")
        checks["time_travel_snapshot_1"] = {"ok": tt_ok, "expectedRows": expected, "queriedRows": tt_total}

    return {"ok": not failures, "passed": sum(1 for c in checks.values() if c["ok"]), "total": len(checks), "failures": failures, "checks": checks}


def _run_spec(client: dl.OctoAnalyticsClient, spec_slug: str, snapshot_seq: int | None = None) -> list[dict]:
    specs = client.request("GET", f"/workspaces/{client.ws}/analytics/specs").get("specs") or []
    target = next((s for s in specs if s.get("slug") == spec_slug), None)
    if not target:
        raise RuntimeError(f"Spec not found: {spec_slug}")
    ds_by_slug = {s["slug"]: s["dataset"] for s in dl.QUERY_SPECS}
    payload: dict = {
        "idempotencyKey": f"audit-{spec_slug}-{snapshot_seq or 'latest'}-{uuid.uuid4().hex[:8]}",
        "dataset": target.get("dataset") or ds_by_slug[spec_slug],
        "querySpec": target["specId"],
    }
    if snapshot_seq is not None:
        payload["snapshotSeq"] = snapshot_seq
    sub = client.request("POST", f"/workspaces/{client.ws}/analytics/queries", payload)
    job_id = (sub.get("job") or {}).get("id")
    if not job_id:
        raise RuntimeError(f"No job id for {spec_slug}")
    result_id = None
    for _ in range(20):
        dl._drain_jobs(client, attempts=1)
        st = client.request("GET", f"/workspaces/{client.ws}/analytics/queries/{job_id}")
        if st.get("state") == "completed" and st.get("resultId"):
            result_id = st["resultId"]
            break
        if st.get("state") == "failed":
            raise RuntimeError(f"Audit query failed: {st.get('errorSummary') or st.get('errorCode')}")
    if not result_id:
        raise RuntimeError(f"Audit query timed out for {spec_slug}")
    return client.request("GET", f"/workspaces/{client.ws}/analytics/results/{result_id}/rows").get("rows") or []


def save_scorecard(client: dl.OctoAnalyticsClient, report: dict) -> None:
    client.request(
        "POST",
        f"/workspaces/{client.ws}/query",
        {
            "sql": (
                "CREATE TABLE IF NOT EXISTS legal_graph.eval_runs ("
                "eval_id SERIAL PRIMARY KEY, suite TEXT NOT NULL, passed INTEGER NOT NULL, "
                "total INTEGER NOT NULL, summary JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
        },
    )
    client.request(
        "POST",
        f"/workspaces/{client.ws}/query",
        {
            "sql": "INSERT INTO legal_graph.eval_runs (suite, passed, total, summary) VALUES ($1, $2, $3, $4::jsonb)",
            "params": ["ducklake_audit", report["passed"], report["total"], json.dumps(report)],
        },
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Audit DuckLake snapshot health, drift, coverage floors, and time travel.")
    parser.add_argument("--no-save", action="store_true", help="Do not write audit scorecard into legal_graph.eval_runs.")
    args = parser.parse_args(argv)

    api_key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if not api_key:
        raise SystemExit("OCTO_API_KEY is required")
    client = dl.OctoAnalyticsClient(os.environ.get("OCTO_BASE_URL", dl.DEFAULT_BASE), os.environ.get("OCTO_WORKSPACE_ID", dl.DEFAULT_WS), api_key)

    snaps_by_ds = {
        slug: (client.request("GET", f"/workspaces/{client.ws}/datasets/{slug}/snapshots?order=desc").get("snapshots") or []) for slug in REQUIRED_DATASETS
    }
    latest_rows = _run_spec(client, "corpus-by-jurisdiction")
    tt_rows = _run_spec(client, "corpus-by-jurisdiction", snapshot_seq=1) if snaps_by_ds.get("precedent-works") else None
    report = evaluate_audit(snaps_by_ds, latest_rows, tt_rows)
    if not args.no_save:
        save_scorecard(client, report)
        report["saved"] = True
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
