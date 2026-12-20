"""Official U.S. Code USLM XML loader for Octo `legal_graph` (zero AI tokens, no API key).

Fetches the latest Office of the Law Revision Counsel (OLRC) USLM XML title zip from
`https://uscode.house.gov/download.html`, parses `<section>` nodes (optionally filtered by
`--chapter` or `--sections`), and writes idempotent `work`, `expression`, `chunk`, `work_alias`,
and `sync_state` rows into Octo `legal_graph`.

Usage:
  python tools/ingest_uscode.py --title 18 --chapter 44 --dry-run
  python tools/ingest_uscode.py --title 18 --chapter 44 --apply
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

DEFAULT_OCTO_BASE = "https://octodb.design-bakery.com/api"
DEFAULT_WS = "76d7577b-2274-42b4-a8dc-1ff1c0efa741"
OLRC_BASE = "https://uscode.house.gov"
CHUNK_CHARS = 1800
WS_RE = re.compile(r"\s+")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _clean_text(elem: ET.Element | None) -> str:
    if elem is None:
        return ""
    return WS_RE.sub(" ", "".join(elem.itertext())).strip()


def _chunk_text(header: str, paragraphs: list[str], max_chars: int = CHUNK_CHARS) -> list[dict]:
    chunks: list[dict] = []
    full_offset = len(header) + 1
    buf: list[str] = []
    buf_start = full_offset
    cursor = full_offset
    for para in paragraphs:
        p = para.strip()
        if not p:
            continue
        p_len = len(p) + 1
        if buf and sum(len(x) + 1 for x in buf) + len(header) + p_len > max_chars:
            body = header + "\n" + "\n".join(buf)
            chunks.append({"ord": len(chunks), "char_start": buf_start, "char_end": buf_start + len(body), "body": body})
            buf = [p]
            buf_start = cursor
        else:
            if not buf:
                buf_start = cursor
            buf.append(p)
        cursor += p_len
    if buf:
        body = header + "\n" + "\n".join(buf)
        chunks.append({"ord": len(chunks), "char_start": buf_start, "char_end": buf_start + len(body), "body": body})
    return chunks


def parse_uslm_xml(
    xml_text: str,
    title: int,
    effective_date: str,
    chapter_filter: str | None = None,
    section_filter: set[str] | None = None,
) -> list[dict]:
    """Deterministically parse OLRC USLM XML `<section>` elements into `legal_graph` records."""
    root = ET.fromstring(xml_text)
    records: list[dict] = []

    def _walk(node: ET.Element, current_chapter: str = "") -> None:
        tag = _local(node.tag)
        if tag == "chapter":
            num_el = next((c for c in node if _local(c.tag) == "num"), None)
            val = (num_el.attrib.get("value") if num_el is not None else "") or _clean_text(num_el)
            current_chapter = re.sub(r"[^0-9A-Za-z\-]+", "", val or "")
        if tag == "section":
            if chapter_filter and current_chapter.lower() != chapter_filter.lower():
                return
            num_el = next((c for c in node if _local(c.tag) == "num"), None)
            head_el = next((c for c in node if _local(c.tag) == "heading"), None)
            sec = ((num_el.attrib.get("value") if num_el is not None else "") or _clean_text(num_el)).strip(" .§")
            sec = re.sub(r"\s+", "", sec)
            if not sec:
                return
            if section_filter and sec not in section_filter:
                return
            heading = _clean_text(head_el)
            work_id = f"{title} U.S.C. § {sec}"
            expr_id = f"uscode:{title}:{sec}:{effective_date}"
            paras: list[str] = []
            for child in node:
                ctag = _local(child.tag)
                if ctag in ("num", "heading", "sourceCredit", "notes"):
                    continue
                t = _clean_text(child)
                if t:
                    paras.append(t)
            if not paras:
                full = _clean_text(node)
                if full:
                    paras = [full]
            if not paras:
                return
            header = f"{work_id} | {heading or 'United States Code'} | U.S. Code ({effective_date})"
            raw_joined = "\n".join(paras)
            chunks = []
            for ch in _chunk_text(header, paras):
                chunks.append(
                    {
                        "chunk_id": f"{expr_id}:{ch['ord']}",
                        "ord": ch["ord"],
                        "char_start": ch["char_start"],
                        "char_end": ch["char_end"],
                        "body": ch["body"],
                    }
                )
            url = f"https://uscode.house.gov/view.xhtml?req=granuleid:USC-prelim-title{title}-section{sec}&num=0&edition=prelim"
            records.append(
                {
                    "work_id": work_id,
                    "expr_id": expr_id,
                    "node_type": "node:statute",
                    "court_id": "U.S. Congress",
                    "decided_on": effective_date,
                    "case_name": f"{title} U.S.C. § {sec} — {heading}" if heading else work_id,
                    "ext_ids": {
                        "source": "olrc-uslm",
                        "uscode_title": title,
                        "uscode_chapter": current_chapter,
                        "section": sec,
                        "html": url,
                    },
                    "jurisdiction": "us",
                    "authority_level": "statute",
                    "parent_work_id": f"{title} U.S.C. Ch. {current_chapter}" if current_chapter else f"{title} U.S.C.",
                    "citation_canonical": work_id,
                    "content_sha256": hashlib.sha256(raw_joined.encode("utf-8")).hexdigest(),
                    "text_ref": url,
                    "valid_date": effective_date,
                    "aliases": [f"{title} USC {sec}", f"{title} U.S.C. {sec}", f"{title} USC § {sec}"],
                    "chunks": chunks,
                }
            )
            return
        for child in node:
            _walk(child, current_chapter)

    _walk(root)
    return records


def find_latest_title_zip(title: int) -> tuple[str, str]:
    """Return (zip_url, release_label) for the latest OLRC USLM XML release of `title`."""
    req = urllib.request.Request(f"{OLRC_BASE}/download.html", headers={"User-Agent": "precedent-uscode-ingest/1.0"})
    html = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")
    pat = re.compile(rf'href="([^"]*xml_usc{title:02d}@([^"]+)\.zip)"')
    m = pat.search(html)
    if not m:
        raise RuntimeError(f"Could not find USLM XML release zip for U.S. Code Title {title}")
    rel = m.group(1)
    url = rel if rel.startswith("http") else f"{OLRC_BASE}/{rel.lstrip('/')}"
    return url, m.group(2)


def fetch_title_xml(zip_url: str) -> str:
    req = urllib.request.Request(zip_url, headers={"User-Agent": "precedent-uscode-ingest/1.0"})
    raw = urllib.request.urlopen(req, timeout=90).read()
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        xml_names = [n for n in zf.namelist() if n.endswith(".xml")]
        if not xml_names:
            raise RuntimeError(f"No XML file inside {zip_url}")
        return zf.read(xml_names[0]).decode("utf-8", "replace")


def _octo_sql(base: str, ws: str, key: str, sql: str, params=None, timeout: int = 60):
    body: dict = {"sql": sql}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        f"{base.rstrip('/')}/workspaces/{ws}/query",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "precedent-uscode-ingest/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Octo SQL HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}") from e


def ensure_sync_state(base: str, ws: str, key: str) -> None:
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


def record_sync_state(base: str, ws: str, key: str, source_key: str, jurisdiction: str, release_label: str, count: int) -> None:
    ensure_sync_state(base, ws, key)
    _octo_sql(
        base,
        ws,
        key,
        """
        INSERT INTO legal_graph.sync_state (source_key, jurisdiction, release_label, record_count, last_synced_at)
        VALUES ($1, $2, $3, $4, now())
        ON CONFLICT (source_key) DO UPDATE SET
          jurisdiction = EXCLUDED.jurisdiction,
          release_label = EXCLUDED.release_label,
          record_count = EXCLUDED.record_count,
          last_synced_at = now()
        """,
        [source_key, jurisdiction, release_label, count],
    )


def write_records(records: list[dict], base: str, ws: str, key: str, source_key: str, release_label: str) -> tuple[int, int]:
    """Idempotently write parsed U.S. Code sections into Octo `legal_graph`."""
    _octo_sql(
        base,
        ws,
        key,
        """
        INSERT INTO legal_graph.type_registry (type_key, kind, status, schema_version, definition)
        VALUES ('node:statute', 'node', 'accepted', '0.1.0', 'A statutory section.')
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
        # Close any earlier open-ended expression valid_time if a new effective date replaces it.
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
            VALUES ($1, $2, 'statute', $3, $4, tstzrange($5::timestamptz, NULL, '[)'))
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
    record_sync_state(base, ws, key, source_key, "us", release_label, len(records))
    return len(records), n_chunks


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--title", type=int, required=True)
    ap.add_argument("--chapter", default="", help="optional chapter filter (e.g. 44)")
    ap.add_argument("--sections", default="", help="optional comma-separated section list (e.g. 921,922,924)")
    ap.add_argument("--date", default="", help="effective date ISO (defaults to today UTC)")
    ap.add_argument("--limit", type=int, default=0)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    eff_date = args.date or dt.datetime.now(dt.timezone.utc).date().isoformat()
    zip_url, release_label = find_latest_title_zip(args.title)
    print(f"fetching {zip_url} (release {release_label}) ...", flush=True)
    xml_text = fetch_title_xml(zip_url)
    sec_filter = {s.strip() for s in args.sections.split(",") if s.strip()} if args.sections else None
    records = parse_uslm_xml(xml_text, args.title, eff_date, args.chapter or None, sec_filter)
    if args.limit > 0:
        records = records[: args.limit]
    total_chunks = sum(len(r["chunks"]) for r in records)
    print(f"parsed {len(records)} sections, {total_chunks} chunks")
    if args.dry_run:
        for r in records[:8]:
            print(f"  {r['work_id']} | {r['case_name'][:72]} ({len(r['chunks'])} chunks)")
        return 0

    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if not key:
        print("OCTO_API_KEY is required for --apply", file=sys.stderr)
        return 2
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_OCTO_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)
    source_key = f"uscode:{args.title}" + (f":ch{args.chapter}" if args.chapter else "")
    n_sec, n_ch = write_records(records, base, ws, key, source_key, release_label)
    print(f"wrote {n_sec} sections and {n_ch} chunks into Octo legal_graph ({source_key}, release {release_label})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
