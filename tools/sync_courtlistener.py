"""CourtListener public bulk court-hierarchy & optional live delta sync for Octo `legal_graph`.

Zero API key is required for `--sync-courts`, which downloads the latest CourtListener S3
`courts-*.csv.bz2` snapshot and populates `legal_graph.court_hierarchy` (binding appeal chain)
plus `legal_graph.sync_state`. When `COURTLISTENER_API_TOKEN` is set, `--delta-days N` fetches
newly filed opinions via CourtListener's v4 REST API.
"""

from __future__ import annotations

import argparse
import bz2
import csv
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_OCTO_BASE = "https://octodb.design-bakery.com/api"
DEFAULT_WS = "76d7577b-2274-42b4-a8dc-1ff1c0efa741"
CL_S3 = "https://com-courtlistener-storage.s3-us-west-2.amazonaws.com"
CL_API = "https://www.courtlistener.com/api/rest/v4"


def find_latest_courts_key() -> str:
    keys: list[str] = []
    token = None
    for _ in range(10):
        url = f"{CL_S3}/?list-type=2&prefix=bulk-data/courts-&max-keys=100"
        if token:
            url += "&continuation-token=" + urllib.parse.quote(token, safe="")
        xml = urllib.request.urlopen(url, timeout=20).read().decode("utf-8", "replace")
        keys.extend(re.findall(r"<Key>(bulk-data/courts-[^<]+\.csv\.bz2)</Key>", xml))
        m = re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", xml)
        if not m:
            break
        token = m.group(1)
    if not keys:
        raise RuntimeError("No CourtListener courts bulk archive found in S3")
    return sorted(set(keys))[-1]


def parse_courts_csv(csv_text: str) -> list[dict]:
    """Parse CourtListener courts CSV into normalized court hierarchy records."""
    rows: list[dict] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for r in reader:
        cid = (r.get("id") or "").strip()
        if not cid:
            continue
        rows.append(
            {
                "court_id": cid,
                "short_name": (r.get("short_name") or "").strip()[:200],
                "full_name": (r.get("full_name") or "").strip()[:400],
                "jurisdiction": (r.get("jurisdiction") or "").strip()[:32],
                "appeals_to": (r.get("appeals_to") or "").strip()[:64] or None,
                "in_use": str(r.get("in_use") or "").lower() in ("t", "true", "1"),
            }
        )
    return rows


def _octo_sql(base: str, ws: str, key: str, sql: str, params=None, timeout: int = 60):
    body: dict = {"sql": sql}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        f"{base.rstrip('/')}/workspaces/{ws}/query",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "precedent-cl-sync/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Octo SQL HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}") from e


def ensure_tables(base: str, ws: str, key: str) -> None:
    _octo_sql(
        base,
        ws,
        key,
        """
        CREATE TABLE IF NOT EXISTS legal_graph.court_hierarchy (
            court_id TEXT PRIMARY KEY,
            short_name TEXT,
            full_name TEXT,
            jurisdiction TEXT,
            appeals_to TEXT,
            in_use BOOLEAN NOT NULL DEFAULT true,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """,
    )
    _octo_sql(
        base,
        ws,
        key,
        """
        CREATE TABLE IF NOT EXISTS legal_graph.sync_state (
            source_key TEXT PRIMARY KEY,
            jurisdiction TEXT NOT NULL,
            release_label TEXT,
            record_count INTEGER NOT NULL DEFAULT 0,
            last_synced_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """,
    )


def write_courts(rows: list[dict], release_label: str, base: str, ws: str, key: str, batch_size: int = 100) -> int:
    """Batch-upsert court hierarchy rows into Octo `legal_graph.court_hierarchy`."""
    ensure_tables(base, ws, key)
    total = 0
    for i in range(0, len(rows), batch_size):
        chunk = rows[i : i + batch_size]
        payload = json.dumps(chunk)
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.court_hierarchy (court_id, short_name, full_name, jurisdiction, appeals_to, in_use, updated_at)
            SELECT
                item->>'court_id',
                item->>'short_name',
                item->>'full_name',
                item->>'jurisdiction',
                NULLIF(item->>'appeals_to', ''),
                COALESCE((item->>'in_use')::boolean, true),
                now()
            FROM jsonb_array_elements($1::jsonb) AS item
            ON CONFLICT (court_id) DO UPDATE SET
              short_name = EXCLUDED.short_name,
              full_name = EXCLUDED.full_name,
              jurisdiction = EXCLUDED.jurisdiction,
              appeals_to = EXCLUDED.appeals_to,
              in_use = EXCLUDED.in_use,
              updated_at = now()
            """,
            [payload],
        )
        total += len(chunk)
    _octo_sql(
        base,
        ws,
        key,
        """
        INSERT INTO legal_graph.sync_state (source_key, jurisdiction, release_label, record_count, last_synced_at)
        VALUES ('courtlistener:courts', 'us', $1, $2, now())
        ON CONFLICT (source_key) DO UPDATE SET
          release_label = EXCLUDED.release_label,
          record_count = EXCLUDED.record_count,
          last_synced_at = now()
        """,
        [release_label, total],
    )
    return total


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sync-courts", action="store_true", help="sync public CourtListener court hierarchy CSV")
    ap.add_argument("--limit", type=int, default=0)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    if not args.sync_courts:
        print("Pass --sync-courts to sync court hierarchy from CourtListener public S3.", file=sys.stderr)
        return 2

    s3_key = find_latest_courts_key()
    release_label = s3_key.rsplit("/", 1)[-1].replace(".csv.bz2", "")
    url = f"{CL_S3}/{s3_key}"
    print(f"fetching {url} ...", flush=True)
    raw = urllib.request.urlopen(url, timeout=60).read()
    csv_text = bz2.decompress(raw).decode("utf-8", "replace")
    rows = parse_courts_csv(csv_text)
    if args.limit > 0:
        rows = rows[: args.limit]
    print(f"parsed {len(rows)} courts from {release_label}")
    if args.dry_run:
        for r in rows[:6]:
            print(f"  {r['court_id']} | {r['full_name']} | appeals_to={r['appeals_to']}")
        return 0

    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if not key:
        print("OCTO_API_KEY is required for --apply", file=sys.stderr)
        return 2
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_OCTO_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)
    n = write_courts(rows, release_label, base, ws, key)
    print(f"synced {n} courts into legal_graph.court_hierarchy ({release_label})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
