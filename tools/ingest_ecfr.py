"""Official Federal eCFR regulation loader for Octo `legal_graph` (zero AI tokens, no API key).

Fetches dated XML from `https://www.ecfr.gov/api/versioner/v1/` and parses `DIV8` sections
deterministically into `legal_graph.work`, `legal_graph.expression` (with bi-temporal `valid_time`),
`legal_graph.chunk` (exact `char_start`/`char_end` + Postgres `tsv`), and `legal_graph.work_alias`.

Usage:
  python tools/ingest_ecfr.py --title 27 --part 478 --dry-run
  python tools/ingest_ecfr.py --title 27 --part 478 --apply
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

ECFR_BASE = "https://www.ecfr.gov/api/versioner/v1"
DEFAULT_OCTO_BASE = "https://octodb.design-bakery.com/api"
DEFAULT_WS = "76d7577b-2274-42b4-a8dc-1ff1c0efa741"
CHUNK_MAX = 1200


def _clean_ws(text: str) -> str:
    return " ".join((text or "").split())


def _split_chunks(text: str, max_chars: int = CHUNK_MAX) -> list[tuple[int, int, str]]:
    """Split text into paragraph/sentence chunks preserving exact (char_start, char_end) offsets."""
    if not text:
        return []
    out: list[tuple[int, int, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        end = min(n, pos + max_chars)
        if end < n:
            cut = text.rfind("\n", pos, end)
            if cut <= pos + max_chars // 3:
                cut = text.rfind(". ", pos, end)
                if cut > pos + max_chars // 3:
                    cut += 1
            if cut > pos + max_chars // 3:
                end = cut
        body = text[pos:end].strip()
        if body:
            lead = text.find(body, pos, end)
            start = lead if lead >= 0 else pos
            out.append((start, start + len(body), body))
        pos = end if end > pos else pos + max_chars
    return out


def parse_ecfr_xml(xml_text: str, title: int, part: str, effective_date: str) -> list[dict]:
    """Deterministically parse eCFR XML `DIV8 TYPE='SECTION'` elements into work/expression/chunk records."""
    root = ET.fromstring(xml_text)
    parent_work_id = f"{title} C.F.R. Part {part}"
    records: list[dict] = []
    for elem in root.iter():
        if elem.tag.split("}")[-1] != "DIV8" or elem.attrib.get("TYPE") != "SECTION":
            continue
        sec = (elem.attrib.get("N") or "").strip().lstrip("§").strip()
        if not sec:
            continue
        head_el = next((child for child in elem if child.tag.split("}")[-1] == "HEAD"), None)
        heading = _clean_ws("".join(head_el.itertext()) if head_el is not None else "")
        body_parts = []
        for child in elem:
            tag = child.tag.split("}")[-1]
            if tag == "HEAD":
                continue
            part_text = _clean_ws("".join(child.itertext()))
            if part_text:
                body_parts.append(part_text)
        header_line = f"{title} C.F.R. § {sec} | {heading or 'Federal Regulation'} | Code of Federal Regulations ({effective_date[:4]})"
        full_text = header_line + ("\n" + "\n".join(body_parts) if body_parts else "")
        work_id = f"{title} C.F.R. § {sec}"
        expr_id = f"ecfr:{title}:{sec}:{effective_date}"
        sha = hashlib.sha256(full_text.encode("utf-8")).hexdigest()
        chunks = [
            {
                "chunk_id": f"{expr_id}:{ord_idx}",
                "ord": ord_idx,
                "char_start": cs,
                "char_end": ce,
                "body": body,
            }
            for ord_idx, (cs, ce, body) in enumerate(_split_chunks(full_text))
        ]
        # Build canonical section URL (e.g. https://www.ecfr.gov/current/title-27/section-478.124)
        url = f"https://www.ecfr.gov/current/title-{title}/section-{sec}"
        aliases = sorted(
            {
                work_id,
                f"{title} CFR {sec}",
                f"{title} CFR § {sec}",
                f"{title} C.F.R. {sec}",
                re.sub(r"\s+", " ", f"{title} cfr {sec}"),
            }
        )
        records.append(
            {
                "work_id": work_id,
                "node_type": "node:regulation",
                "court_id": "Code of Federal Regulations",
                "jurisdiction": "us",
                "authority_level": "regulation",
                "parent_work_id": parent_work_id,
                "citation_canonical": work_id,
                "case_name": heading or work_id,
                "decided_on": effective_date,
                "ext_ids": {"ecfr_title": title, "ecfr_part": str(part), "section": sec, "html": url},
                "expr_id": expr_id,
                "content_sha256": sha,
                "text_ref": url,
                "valid_date": effective_date,
                "chunks": chunks,
                "aliases": aliases,
            }
        )
    return records


def _fetch_text(url: str, timeout: int = 60) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "precedent-ecfr-ingest/1.0", "Accept": "application/xml, application/json, */*", "Accept-Encoding": "gzip"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if (resp.headers.get("Content-Encoding") or "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", "replace")


def latest_title_date(title: int) -> str:
    data = json.loads(_fetch_text(f"{ECFR_BASE}/titles.json", timeout=30))
    for item in data.get("titles") or []:
        if int(item.get("number") or -1) == title:
            return str(item.get("up_to_date_as_of") or item.get("latest_issue_date") or "")
    raise RuntimeError(f"eCFR title {title} not found in titles.json")


def _octo_sql(base: str, ws: str, key: str, sql: str, params=None, timeout: int = 60):
    body: dict = {"sql": sql}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        f"{base.rstrip('/')}/workspaces/{ws}/query",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "precedent-ecfr-ingest/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Octo SQL HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}") from e


def write_records(records: list[dict], base: str, ws: str, key: str) -> tuple[int, int]:
    """Idempotently write parsed eCFR section records into Octo `legal_graph`."""
    _octo_sql(
        base,
        ws,
        key,
        """
        INSERT INTO legal_graph.type_registry (type_key, kind, status, schema_version, definition)
        VALUES ('node:regulation', 'node', 'accepted', '0.1.0', 'An administrative regulation section (official eCFR XML).')
        ON CONFLICT (type_key) DO NOTHING
        """,
    )
    n_chunks = 0
    for rec in records:
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.work (work_id, node_type, court_id, decided_on, case_name, ext_ids, jurisdiction, authority_level, parent_work_id, citation_canonical)
            VALUES ($1, $2, $3, $4::date, $5, $6::jsonb, $7, $8, $9, $10)
            ON CONFLICT (work_id) DO UPDATE SET
              node_type = EXCLUDED.node_type,
              court_id = EXCLUDED.court_id,
              decided_on = EXCLUDED.decided_on,
              case_name = EXCLUDED.case_name,
              ext_ids = EXCLUDED.ext_ids,
              jurisdiction = EXCLUDED.jurisdiction,
              authority_level = EXCLUDED.authority_level,
              parent_work_id = EXCLUDED.parent_work_id,
              citation_canonical = EXCLUDED.citation_canonical
            """,
            [
                rec["work_id"],
                rec["node_type"],
                rec["court_id"],
                rec["decided_on"],
                rec["case_name"],
                json.dumps(rec["ext_ids"]),
                rec["jurisdiction"],
                rec["authority_level"],
                rec["parent_work_id"],
                rec["citation_canonical"],
            ],
        )
        _octo_sql(
            base,
            ws,
            key,
            """
            UPDATE legal_graph.expression
            SET valid_time = tstzrange(lower(valid_time), $2::timestamptz, '[)')
            WHERE work_id = $1 AND expr_id <> $3 AND upper_inf(valid_time)
            """,
            [rec["work_id"], rec["valid_date"], rec["expr_id"]],
        )
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.expression (expr_id, work_id, opinion_type, content_sha256, text_ref, valid_time)
            VALUES ($1, $2, 'regulation', $3, $4, tstzrange($5::timestamptz, NULL, '[)'))
            ON CONFLICT (expr_id) DO UPDATE SET
              content_sha256 = EXCLUDED.content_sha256,
              text_ref = EXCLUDED.text_ref,
              valid_time = EXCLUDED.valid_time
            """,
            [rec["expr_id"], rec["work_id"], rec["content_sha256"], rec["text_ref"], rec["valid_date"]],
        )
        for ch in rec["chunks"]:
            _octo_sql(
                base,
                ws,
                key,
                """
                INSERT INTO legal_graph.chunk (chunk_id, expr_id, ord, char_start, char_end, body, embed_model)
                VALUES ($1, $2, $3, $4, $5, $6, 'none (not embedded)')
                ON CONFLICT (chunk_id) DO UPDATE SET
                  char_start = EXCLUDED.char_start,
                  char_end = EXCLUDED.char_end,
                  body = EXCLUDED.body
                """,
                [ch["chunk_id"], rec["expr_id"], ch["ord"], ch["char_start"], ch["char_end"], ch["body"]],
            )
            n_chunks += 1
        for alias in rec["aliases"]:
            _octo_sql(
                base,
                ws,
                key,
                """
                INSERT INTO legal_graph.work_alias (alias, work_id, alias_kind)
                VALUES ($1, $2, 'reporter')
                ON CONFLICT (alias) DO NOTHING
                """,
                [alias, rec["work_id"]],
            )
    return len(records), n_chunks


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--title", type=int, required=True)
    ap.add_argument("--part", required=True)
    ap.add_argument("--date", default="")
    ap.add_argument("--limit", type=int, default=0, help="optional cap on number of sections")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    date = args.date or latest_title_date(args.title)
    url = f"{ECFR_BASE}/full/{date}/title-{args.title}.xml?part={args.part}"
    print(f"fetching {url} ...", flush=True)
    xml_text = _fetch_text(url, timeout=90)
    records = parse_ecfr_xml(xml_text, args.title, str(args.part), date)
    if args.limit > 0:
        records = records[: args.limit]
    total_chunks = sum(len(r["chunks"]) for r in records)
    print(f"parsed {len(records)} sections, {total_chunks} chunks (effective {date})")
    if args.dry_run:
        for r in records[:5]:
            print(f"  {r['work_id']} | {r['case_name'][:70]} ({len(r['chunks'])} chunks)")
        return 0

    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if not key:
        print("OCTO_API_KEY is required for --apply", file=sys.stderr)
        return 2
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_OCTO_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)
    n_sec, n_ch = write_records(records, base, ws, key)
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
        VALUES ($1, 'us', $2, $3, now())
        ON CONFLICT (source_key) DO UPDATE SET
          release_label = EXCLUDED.release_label,
          record_count = EXCLUDED.record_count,
          last_synced_at = now()
        """,
        [f"ecfr:{args.title}:part{args.part}", date, n_sec],
    )
    print(f"wrote {n_sec} sections and {n_ch} chunks into Octo legal_graph")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
