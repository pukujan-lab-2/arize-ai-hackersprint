"""Incremental ELT vector sync from Octo Postgres `legal_graph.chunk` into Qdrant.

Follows the CocoIndex incremental-delta pattern using zero extra dependencies:
- Tracks per-chunk content SHA-256 hashes in `legal_graph.vector_sync_state`.
- Embeds ONLY new or changed chunks via `OCTO_EMBED_URL` (`qwen3-embedding:0.6b`, 1024d).
- Upserts points into a clean, versioned Qdrant collection (`legal_graph_chunks_qwen3_v1`)
  with payload indexes on `jurisdiction`, `authority_level`, `work_id`, and `chunk_id`.
- Re-running on unchanged data skips 100% of rows (`0 re-embedded`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
import uuid

DEFAULT_OCTO_BASE = "https://octodb.design-bakery.com/api"
DEFAULT_WS = "76d7577b-2274-42b4-a8dc-1ff1c0efa741"
DEFAULT_COLLECTION = "legal_graph_chunks_qwen3_v1"
DEFAULT_MODEL = "qwen3-embedding:0.6b"
DEFAULT_DIM = 1024


def chunk_sha256(body: str) -> str:
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


def point_id_for_chunk(chunk_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"precedent:chunk:{chunk_id}"))


def filter_changed_chunks(chunks: list[dict], existing_hashes: dict[str, str], model: str) -> list[dict]:
    """Return only chunks whose content hash changed (or were never embedded with `model`)."""
    out: list[dict] = []
    for ch in chunks:
        cid = ch["chunk_id"]
        h = chunk_sha256(ch.get("body") or "")
        key = f"{model}:{h}"
        if existing_hashes.get(cid) == key:
            continue
        item = dict(ch)
        item["content_sha256"] = h
        out.append(item)
    return out


def _octo_sql(base: str, ws: str, key: str, sql: str, params=None, timeout: int = 60):
    body: dict = {"sql": sql, "rowLimit": 5000}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        f"{base.rstrip('/')}/workspaces/{ws}/query",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "precedent-vector-sync/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Octo SQL HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}") from e


def ensure_state_table(base: str, ws: str, key: str) -> None:
    _octo_sql(
        base,
        ws,
        key,
        """
        CREATE TABLE IF NOT EXISTS legal_graph.vector_sync_state (
            chunk_id TEXT PRIMARY KEY,
            collection_name TEXT NOT NULL,
            embed_model TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            synced_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """,
    )


def ensure_qdrant_collection(qdrant_url: str, collection: str, dim: int = DEFAULT_DIM) -> None:
    base = qdrant_url.rstrip("/")
    req = urllib.request.Request(f"{base}/collections/{collection}")
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        body = json.dumps({"vectors": {"size": dim, "distance": "Cosine", "on_disk": True}}).encode("utf-8")
        create = urllib.request.Request(f"{base}/collections/{collection}", data=body, headers={"Content-Type": "application/json"}, method="PUT")
        urllib.request.urlopen(create, timeout=20).read()
    for field in ("jurisdiction", "authority_level", "work_id", "chunk_id"):
        idx_body = json.dumps({"field_name": field, "field_schema": "keyword"}).encode("utf-8")
        idx_req = urllib.request.Request(
            f"{base}/collections/{collection}/index",
            data=idx_body,
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        try:
            urllib.request.urlopen(idx_req, timeout=15).read()
        except urllib.error.HTTPError:
            pass


def embed_batch(embed_url: str, model: str, texts: list[str], timeout: int = 120) -> list[list[float]]:
    body = json.dumps({"model": model, "input": texts}).encode("utf-8")
    req = urllib.request.Request(
        f"{embed_url.rstrip('/')}/api/embed",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    data = json.load(urllib.request.urlopen(req, timeout=timeout))
    vecs = data.get("embeddings") or []
    if len(vecs) != len(texts):
        raise RuntimeError(f"Expected {len(texts)} embeddings, got {len(vecs)}")
    return vecs


def upsert_qdrant(qdrant_url: str, collection: str, points: list[dict], timeout: int = 60) -> None:
    body = json.dumps({"points": points}).encode("utf-8")
    req = urllib.request.Request(
        f"{qdrant_url.rstrip('/')}/collections/{collection}/points?wait=true",
        data=body,
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    urllib.request.urlopen(req, timeout=timeout).read()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--jurisdictions", default="us,us-co")
    ap.add_argument("--node-types", default="node:regulation,node:statute")
    ap.add_argument("--limit", type=int, default=1000)
    ap.add_argument("--batch-size", type=int, default=16)
    ap.add_argument("--workers", type=int, default=2, help="parallel embedding requests (matches OLLAMA_NUM_PARALLEL)")
    ap.add_argument("--collection", default=os.environ.get("OCTO_QDRANT_COLLECTION", DEFAULT_COLLECTION))
    ap.add_argument("--model", default=os.environ.get("OCTO_EMBED_MODEL", DEFAULT_MODEL))
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if not key:
        print("OCTO_API_KEY is required", file=sys.stderr)
        return 2
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_OCTO_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)
    jurs = [x.strip() for x in args.jurisdictions.split(",") if x.strip()]
    ntypes = [x.strip() for x in args.node_types.split(",") if x.strip()]

    ensure_state_table(base, ws, key)
    rows = (
        _octo_sql(
            base,
            ws,
            key,
            """
            SELECT c.chunk_id, e.work_id, w.case_name, w.court_id, w.decided_on,
                   w.jurisdiction, w.authority_level, w.node_type, w.ext_ids,
                   c.char_start, c.char_end, left(c.body, 2000) AS body
            FROM legal_graph.chunk c
            JOIN legal_graph.expression e USING (expr_id)
            JOIN legal_graph.work w ON w.work_id = e.work_id
            WHERE w.jurisdiction = ANY($1) AND w.node_type = ANY($2)
            ORDER BY w.decided_on DESC NULLS LAST, c.chunk_id
            LIMIT $3
            """,
            [jurs, ntypes, args.limit],
        ).get("rows")
        or []
    )
    ids = [r["chunk_id"] for r in rows]
    existing_hashes: dict[str, str] = {}
    if ids:
        st_rows = (
            _octo_sql(
                base,
                ws,
                key,
                "SELECT chunk_id, embed_model, content_sha256 FROM legal_graph.vector_sync_state WHERE chunk_id = ANY($1) AND collection_name = $2",
                [ids, args.collection],
            ).get("rows")
            or []
        )
        for sr in st_rows:
            existing_hashes[sr["chunk_id"]] = f"{sr['embed_model']}:{sr['content_sha256']}"

    changed = filter_changed_chunks(rows, existing_hashes, args.model)
    print(f"scanned {len(rows)} chunks; {len(rows) - len(changed)} unchanged (skipped); {len(changed)} to embed")
    if args.dry_run or not changed:
        return 0

    qdrant_url = os.environ.get("OCTO_QDRANT_URL", "http://172.24.0.9:6333")
    embed_url = os.environ.get("OCTO_EMBED_URL", "http://172.24.0.5:11434")
    ensure_qdrant_collection(qdrant_url, args.collection, DEFAULT_DIM)

    batches = [changed[i : i + args.batch_size] for i in range(0, len(changed), args.batch_size)]
    synced = 0

    def _run_batch(batch: list[dict]) -> int:
        texts = [f"{r.get('case_name') or r['work_id']}\n{r['body']}" for r in batch]
        vecs = embed_batch(embed_url, args.model, texts)
        points = []
        state_items = []
        for r, vec in zip(batch, vecs):
            ext = r.get("ext_ids") or {}
            points.append(
                {
                    "id": point_id_for_chunk(r["chunk_id"]),
                    "vector": vec,
                    "payload": {
                        "chunk_id": r["chunk_id"],
                        "work_id": r["work_id"],
                        "case_name": r.get("case_name") or r["work_id"],
                        "court_id": r.get("court_id") or "",
                        "decided_on": (r.get("decided_on") or "")[:10],
                        "jurisdiction": r.get("jurisdiction"),
                        "authority_level": r.get("authority_level"),
                        "node_type": r.get("node_type"),
                        "char_start": r.get("char_start"),
                        "char_end": r.get("char_end"),
                        "url": ext.get("html") or "",
                        "body": (r.get("body") or "")[:1100],
                    },
                }
            )
            state_items.append(
                {
                    "chunk_id": r["chunk_id"],
                    "collection_name": args.collection,
                    "embed_model": args.model,
                    "content_sha256": r["content_sha256"],
                }
            )
        upsert_qdrant(qdrant_url, args.collection, points)
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.vector_sync_state (chunk_id, collection_name, embed_model, content_sha256, synced_at)
            SELECT item->>'chunk_id', item->>'collection_name', item->>'embed_model', item->>'content_sha256', now()
            FROM jsonb_array_elements($1::jsonb) AS item
            ON CONFLICT (chunk_id) DO UPDATE SET
              collection_name = EXCLUDED.collection_name,
              embed_model = EXCLUDED.embed_model,
              content_sha256 = EXCLUDED.content_sha256,
              synced_at = now()
            """,
            [json.dumps(state_items)],
        )
        return len(batch)

    if args.workers > 1 and len(batches) > 1:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for fut in as_completed(pool.submit(_run_batch, b) for b in batches):
                synced += fut.result()
                print(f"  synced {synced}/{len(changed)}", flush=True)
    else:
        for b in batches:
            synced += _run_batch(b)
            print(f"  synced {synced}/{len(changed)}", flush=True)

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
    _octo_sql(
        base,
        ws,
        key,
        """
        INSERT INTO legal_graph.sync_state (source_key, jurisdiction, release_label, record_count, last_synced_at)
        VALUES ($1, 'us,us-co', $2, $3, now())
        ON CONFLICT (source_key) DO UPDATE SET
          release_label = EXCLUDED.release_label,
          record_count = EXCLUDED.record_count,
          last_synced_at = now()
        """,
        [f"qdrant:{args.collection}", args.model, synced],
    )
    print(f"done: {synced} vectors upserted into {args.collection}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
