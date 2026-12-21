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
CL_FEED = "https://www.courtlistener.com/feed/search/"

COURT_META: dict[str, tuple[str, str, str]] = {
    "colo": ("us-co", "supreme_court", "Supreme Court of Colorado"),
    "coloctapp": ("us-co", "appellate", "Colorado Court of Appeals"),
    "scotus": ("us", "supreme_court", "Supreme Court of the United States"),
    "ca10": ("us-fed-10", "appellate", "United States Court of Appeals for the Tenth Circuit"),
    "ca1": ("us-fed-1", "appellate", "United States Court of Appeals for the First Circuit"),
    "ca2": ("us-fed-2", "appellate", "United States Court of Appeals for the Second Circuit"),
    "ca3": ("us-fed-3", "appellate", "United States Court of Appeals for the Third Circuit"),
    "ca4": ("us-fed-4", "appellate", "United States Court of Appeals for the Fourth Circuit"),
    "ca5": ("us-fed-5", "appellate", "United States Court of Appeals for the Fifth Circuit"),
    "ca6": ("us-fed-6", "appellate", "United States Court of Appeals for the Sixth Circuit"),
    "ca7": ("us-fed-7", "appellate", "United States Court of Appeals for the Seventh Circuit"),
    "ca8": ("us-fed-8", "appellate", "United States Court of Appeals for the Eighth Circuit"),
    "ca9": ("us-fed-9", "appellate", "United States Court of Appeals for the Ninth Circuit"),
    "ca11": ("us-fed-11", "appellate", "United States Court of Appeals for the Eleventh Circuit"),
    "cadc": ("us-fed-dc", "appellate", "United States Court of Appeals for the District of Columbia Circuit"),
    "cafc": ("us-fed-cafc", "appellate", "United States Court of Appeals for the Federal Circuit"),
    "utah": ("us-ut", "supreme_court", "Utah Supreme Court"),
    "utahctapp": ("us-ut", "appellate", "Court of Appeals of Utah"),
    "wyo": ("us-wy", "supreme_court", "Wyoming Supreme Court"),
    "nm": ("us-nm", "supreme_court", "New Mexico Supreme Court"),
    "nmctapp": ("us-nm", "appellate", "New Mexico Court of Appeals"),
    "kan": ("us-ks", "supreme_court", "Supreme Court of Kansas"),
    "kanctapp": ("us-ks", "appellate", "Court of Appeals of Kansas"),
    "okla": ("us-ok", "supreme_court", "Supreme Court of Oklahoma"),
    "oklacivapp": ("us-ok", "appellate", "Court of Civil Appeals of Oklahoma"),
    "oklacrimapp": ("us-ok", "appellate", "Court of Criminal Appeals of Oklahoma"),
    "cal": ("us-ca", "supreme_court", "California Supreme Court"),
    "calctapp": ("us-ca", "appellate", "California Court of Appeal"),
    "ny": ("us-ny", "supreme_court", "New York Court of Appeals"),
    "nyappdiv": ("us-ny", "appellate", "Appellate Division of the Supreme Court of the State of New York"),
    "tex": ("us-tx", "supreme_court", "Texas Supreme Court"),
    "texcrimapp": ("us-tx", "supreme_court", "Court of Criminal Appeals of Texas"),
    "texapp": ("us-tx", "appellate", "Court of Appeals of Texas"),
    "fla": ("us-fl", "supreme_court", "Supreme Court of Florida"),
    "fladistctapp": ("us-fl", "appellate", "District Court of Appeal of Florida"),
}

_DATE_PAT = re.compile(r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+\d{4}")
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _strip_html(raw: str) -> str:
    import html as _html

    txt = _html.unescape(_TAG_RE.sub(" ", raw or ""))
    return _WS_RE.sub(" ", txt).strip()


def _parse_date(raw: str, fallback: str) -> str:
    import datetime as _dt

    m = _DATE_PAT.search(raw or "")
    if m:
        try:
            return _dt.datetime.strptime(m.group(0), "%B %d, %Y").date().isoformat()
        except ValueError:
            pass
    m_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", raw or "")
    if m_iso:
        return m_iso.group(1)
    m_slash = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", raw or "")
    if m_slash:
        mm, dd, yy = int(m_slash.group(1)), int(m_slash.group(2)), int(m_slash.group(3))
        try:
            return _dt.date(yy, mm, dd).isoformat()
        except ValueError:
            pass
    return fallback


def parse_atom_opinions(xml_text: str, court: str, fallback_date: str = "") -> list[dict]:
    """Parse CourtListener Atom search XML entries into `legal_graph` opinion records."""
    import datetime as _dt
    import hashlib as _hashlib
    import xml.etree.ElementTree as _ET

    if not fallback_date:
        fallback_date = _dt.datetime.now(_dt.timezone.utc).date().isoformat()
    jur, auth, court_name = COURT_META.get(court, ("us", "appellate", court))
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = _ET.fromstring(xml_text)
    out: list[dict] = []
    for entry in root.findall("a:entry", ns):
        title = _strip_html(entry.findtext("a:title", "", ns))
        link_el = entry.find("a:link", ns)
        link = (link_el.attrib.get("href") or "").strip() if link_el is not None else ""
        summary = _strip_html(entry.findtext("a:content", "", ns) or entry.findtext("a:summary", "", ns))
        if not title or not summary:
            continue
        date_src = (entry.findtext("a:published", "", ns) or "") + " " + (entry.findtext("a:updated", "", ns) or "") + " " + summary[:300]
        decided_on = _parse_date(date_src, fallback_date)
        m_id = re.search(r"/opinion/(\d+)/", link)
        cl_id = m_id.group(1) if m_id else _hashlib.sha256(title.encode("utf-8")).hexdigest()[:10]
        clean_title = title.rstrip(":, ").strip()
        work_id = f"{clean_title[:160]} (CL {cl_id})"
        expr_id = f"cl:{court}:{cl_id}:{decided_on}"
        body = f"{clean_title} | {court_name} | {decided_on}\n{summary}"
        out.append(
            {
                "work_id": work_id,
                "expr_id": expr_id,
                "case_name": clean_title[:300],
                "court_id": court_name,
                "decided_on": decided_on,
                "jurisdiction": jur,
                "authority_level": auth,
                "ext_ids": {"source": "courtlistener-atom", "court": court, "cl_opinion_id": cl_id, "html": link},
                "content_sha256": _hashlib.sha256(summary.encode("utf-8")).hexdigest(),
                "text_ref": link or CL_FEED,
                "chunk_id": f"{expr_id}:0",
                "body": body,
                "char_start": 0,
                "char_end": len(body),
            }
        )
    return out


def source_prefix_for(order: str = "dateFiled desc", query: str = "") -> str:
    """Choose a distinct sync_state source prefix so landmark/topic backfills never overwrite recent sync dates."""
    if (query or "").strip():
        return "topic"
    if "citecount" in (order or "").lower():
        return "landmark"
    return "opinions"


_BREAK_TAG_RE = re.compile(r"</?(?:p|div|br|h[1-6]|li|blockquote|section|article|tr)\b[^>]*>", re.I)
_V4_MIN_CHARS = 500
_V4_CHUNK_SIZE = 950
_V4_MAX_CHUNKS = 12


def _strip_html_paragraphs(raw: str) -> str:
    """Strip HTML/XML tags while keeping paragraph boundaries for clean legal chunking."""
    import html as _html

    if not raw:
        return ""
    with_breaks = _BREAK_TAG_RE.sub("\n\n", raw)
    no_tags = _TAG_RE.sub(" ", with_breaks)
    unescaped = _html.unescape(no_tags)
    paras = [_WS_RE.sub(" ", p).strip() for p in re.split(r"\n{2,}", unescaped)]
    return "\n\n".join(p for p in paras if p)


def extract_v4_opinion_text(opinion_json: dict) -> str:
    """Extract full opinion text from a CourtListener v4 opinion payload in best-available priority order."""
    plain = str(opinion_json.get("plain_text") or "").strip()
    if len(plain) >= 400:
        return plain
    for field in ("html_with_citations", "html", "html_lawbox", "html_columbia", "html_anon_2020", "xml_harvard"):
        raw = str(opinion_json.get(field) or "").strip()
        if not raw:
            continue
        cleaned = _strip_html_paragraphs(raw)
        if len(cleaned) >= 400:
            return cleaned
    if plain:
        return plain
    return ""


def chunk_v4_opinion(
    case_name: str,
    cite: str,
    court_name: str,
    decided_on: str,
    opinion_text: str,
    expr_id: str,
    chunk_size: int = _V4_CHUNK_SIZE,
    max_chunks: int = _V4_MAX_CHUNKS,
) -> list[dict]:
    """Split a full CourtListener v4 opinion into header-prefixed paragraph chunks with character offsets."""
    raw = (opinion_text or "").strip()
    if len(raw) < _V4_MIN_CHARS:
        return []
    year = (decided_on or "")[:4] or "undated"
    display_name = f"{case_name} ({cite})" if cite and cite not in case_name else case_name
    header = f"{display_name} | {court_name} | {year}\n"

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", raw) if p.strip()]
    if len(paragraphs) <= 1:
        paragraphs = [p.strip() for p in raw.splitlines() if p.strip()]

    chunks: list[dict] = []
    cur = ""
    cursor = 0
    chunk_start = 0

    def _flush(buf: str, start: int, end: int) -> None:
        clean = _WS_RE.sub(" ", buf).strip()
        if not clean:
            return
        idx = len(chunks)
        chunks.append(
            {
                "chunk_id": f"{expr_id}:{idx}",
                "expr_id": expr_id,
                "ord": idx,
                "char_start": start,
                "char_end": max(start, end),
                "body": f"{header}{clean}",
            }
        )

    for para in paragraphs:
        if len(chunks) >= max_chunks:
            break
        normalized = _WS_RE.sub(" ", para).strip()
        if not normalized:
            continue
        if len(normalized) > chunk_size:
            if cur:
                _flush(cur, chunk_start, cursor)
                cur = ""
            pos = 0
            while pos < len(normalized) and len(chunks) < max_chunks:
                end = min(len(normalized), pos + chunk_size)
                if end < len(normalized):
                    sp = normalized.rfind(" ", pos + chunk_size // 2, end)
                    if sp > pos:
                        end = sp
                piece = normalized[pos:end].strip()
                if piece:
                    _flush(piece, cursor + pos, cursor + end)
                pos = end
            cursor += len(normalized) + 2
            chunk_start = cursor
            continue
        if cur and len(cur) + 1 + len(normalized) > chunk_size:
            _flush(cur, chunk_start, cursor)
            cur = normalized
            chunk_start = cursor
        else:
            cur = f"{cur} {normalized}".strip() if cur else normalized
        cursor += len(normalized) + 2

    if cur and len(chunks) < max_chunks:
        _flush(cur, chunk_start, cursor)
    return chunks


def build_v4_record(search_hit: dict, opinion_json: dict, court: str) -> dict | None:
    """Combine a CourtListener v4 search hit and full opinion payload into a `legal_graph` record bundle."""
    import datetime as _dt
    import hashlib as _hashlib

    op_text = extract_v4_opinion_text(opinion_json)
    if len(op_text) < _V4_MIN_CHARS:
        return None
    jur, auth, meta_court_name = COURT_META.get(court, ("us", "appellate", str(search_hit.get("court") or court)))
    court_name = meta_court_name
    case_name = _WS_RE.sub(" ", str(search_hit.get("caseName") or search_hit.get("case_name") or "")).strip()[:220]
    if not case_name:
        return None
    decided_on = str(search_hit.get("dateFiled") or search_hit.get("date_filed") or "").strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", decided_on):
        decided_on = _dt.datetime.now(_dt.timezone.utc).date().isoformat()
    raw_cites = search_hit.get("citation") or []
    cite = str(raw_cites[0]).strip() if isinstance(raw_cites, list) and raw_cites else ""
    cluster_id = str(search_hit.get("cluster_id") or opinion_json.get("cluster_id") or "")
    opinion_id = str(opinion_json.get("id") or cluster_id or "")
    if not opinion_id:
        opinion_id = _hashlib.sha256(case_name.encode("utf-8")).hexdigest()[:10]
    work_id = (cite if cite else f"{case_name[:140]} (CL {cluster_id or opinion_id})")[:200]
    expr_id = f"clv4:{court}:{opinion_id}:{decided_on}"
    chunks = chunk_v4_opinion(case_name, cite, court_name, decided_on, op_text, expr_id)
    if not chunks:
        return None
    abs_url = str(search_hit.get("absolute_url") or opinion_json.get("absolute_url") or "").strip()
    if abs_url and abs_url.startswith("/"):
        abs_url = f"https://www.courtlistener.com{abs_url}"
    return {
        "work_id": work_id,
        "expr_id": expr_id,
        "case_name": case_name,
        "court_id": court_name,
        "decided_on": decided_on,
        "jurisdiction": jur,
        "authority_level": auth,
        "citation_canonical": work_id,
        "ext_ids": {
            "source": "courtlistener-v4",
            "court": court,
            "cl_cluster_id": cluster_id,
            "cl_opinion_id": opinion_id,
            "html": abs_url,
            "cite_count": search_hit.get("citeCount"),
        },
        "content_sha256": _hashlib.sha256(op_text.encode("utf-8", "replace")).hexdigest(),
        "text_ref": abs_url or f"{CL_API}/opinions/{opinion_id}/",
        "chunks": chunks,
    }


def _cl_get_json(url: str, token: str, timeout: int = 25, retries: int = 2):
    import time as _time

    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Token {token}", "User-Agent": "precedent-sync/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            last_err = e
            retry_after_raw = (e.headers.get("Retry-After") if e.headers else None) or ""
            if e.code == 429:
                try:
                    retry_s = int(float(retry_after_raw))
                except ValueError:
                    retry_s = 0
                if retry_s > 60:
                    raise RuntimeError(f"CourtListener rate limit reached (retry in {retry_s}s)") from e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                _time.sleep(2.0 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < retries:
                _time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise last_err  # type: ignore[misc]


def resolve_filed_after(filed_after: str = "", delta_days: int = 0) -> str:
    """Return ISO YYYY-MM-DD cutoff date from explicit `--filed-after` or `--delta-days`."""
    import datetime as _dt

    if (filed_after or "").strip():
        return filed_after.strip()[:10]
    if delta_days and delta_days > 0:
        return (_dt.datetime.now(_dt.timezone.utc).date() - _dt.timedelta(days=delta_days)).isoformat()
    return ""


def fetch_v4_opinions(
    court: str,
    token: str,
    filed_after: str = "",
    query: str = "",
    order: str = "dateFiled desc",
    limit: int = 15,
    sleep_s: float = 0.15,
) -> list[dict]:
    """Fetch full-text opinions from CourtListener REST v4 for one court and optional date/query filters."""
    import time as _time

    params: dict[str, str] = {
        "type": "o",
        "court": court,
        "order_by": order or "dateFiled desc",
        "page_size": str(max(1, min(20, limit))),
    }
    if filed_after:
        params["filed_after"] = filed_after
    if (query or "").strip():
        params["q"] = query.strip()
    search_url = f"{CL_API}/search/?{urllib.parse.urlencode(params)}"
    payload = _cl_get_json(search_url, token, timeout=30)
    results = payload.get("results") or []
    records: list[dict] = []
    seen_op_ids: set[str] = set()
    for hit in results:
        if len(records) >= limit:
            break
        ops = hit.get("opinions") or []
        op_id = str((ops[0] or {}).get("id") or "").strip() if ops and isinstance(ops[0], dict) else ""
        if not op_id or op_id in seen_op_ids:
            continue
        seen_op_ids.add(op_id)
        if sleep_s > 0:
            _time.sleep(sleep_s)
        try:
            op_json = _cl_get_json(f"{CL_API}/opinions/{op_id}/", token, timeout=25)
        except Exception as exc:
            msg = str(exc)
            print(f"WARN: failed fetching v4 opinion {op_id} ({court}): {msg}", file=sys.stderr, flush=True)
            if "rate limit reached" in msg.lower():
                raise
            continue
        rec = build_v4_record(hit, op_json, court)
        if rec:
            records.append(rec)
    return records


def write_v4_opinions(
    records: list[dict],
    court: str,
    base: str,
    ws: str,
    key: str,
    source_prefix: str = "v4-recent",
    batch_size: int = 20,
) -> tuple[int, int]:
    """Batch-upsert full-text CourtListener v4 records into Octo `legal_graph`."""
    if not records:
        return 0, 0
    ensure_tables(base, ws, key)
    total_works = 0
    total_chunks = 0
    for i in range(0, len(records), batch_size):
        batch = records[i : i + batch_size]
        work_rows = [
            {
                "work_id": r["work_id"],
                "court_id": r["court_id"],
                "decided_on": r["decided_on"],
                "case_name": r["case_name"],
                "ext_ids": r["ext_ids"],
                "jurisdiction": r["jurisdiction"],
                "authority_level": r["authority_level"],
                "citation_canonical": r["citation_canonical"],
            }
            for r in batch
        ]
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.work (work_id, node_type, court_id, decided_on, case_name, ext_ids, jurisdiction, authority_level, citation_canonical)
            SELECT
                item->>'work_id',
                'node:case',
                item->>'court_id',
                (item->>'decided_on')::date,
                item->>'case_name',
                (item->'ext_ids')::jsonb,
                item->>'jurisdiction',
                item->>'authority_level',
                item->>'citation_canonical'
            FROM jsonb_array_elements($1::jsonb) AS item
            ON CONFLICT (work_id) DO UPDATE SET
              court_id = EXCLUDED.court_id,
              decided_on = EXCLUDED.decided_on,
              case_name = EXCLUDED.case_name,
              ext_ids = EXCLUDED.ext_ids,
              jurisdiction = EXCLUDED.jurisdiction,
              authority_level = EXCLUDED.authority_level,
              citation_canonical = EXCLUDED.citation_canonical
            """,
            [json.dumps(work_rows)],
        )
        expr_rows = [
            {
                "expr_id": r["expr_id"],
                "work_id": r["work_id"],
                "content_sha256": r["content_sha256"],
                "text_ref": r["text_ref"],
                "decided_on": r["decided_on"],
            }
            for r in batch
        ]
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.expression (expr_id, work_id, opinion_type, content_sha256, text_ref, valid_time)
            SELECT
                item->>'expr_id',
                item->>'work_id',
                'majority',
                item->>'content_sha256',
                item->>'text_ref',
                tstzrange((item->>'decided_on')::timestamptz, NULL, '[)')
            FROM jsonb_array_elements($1::jsonb) AS item
            ON CONFLICT (expr_id) DO UPDATE SET
              content_sha256 = EXCLUDED.content_sha256,
              text_ref = EXCLUDED.text_ref
            """,
            [json.dumps(expr_rows)],
        )
        chunk_rows = [c for r in batch for c in r["chunks"]]
        for j in range(0, len(chunk_rows), 80):
            c_batch = chunk_rows[j : j + 80]
            _octo_sql(
                base,
                ws,
                key,
                """
                INSERT INTO legal_graph.chunk (chunk_id, expr_id, ord, char_start, char_end, body, embed_model)
                SELECT
                    item->>'chunk_id',
                    item->>'expr_id',
                    (item->>'ord')::int,
                    (item->>'char_start')::int,
                    (item->>'char_end')::int,
                    item->>'body',
                    'none (not embedded)'
                FROM jsonb_array_elements($1::jsonb) AS item
                ON CONFLICT (chunk_id) DO UPDATE SET
                  char_start = EXCLUDED.char_start,
                  char_end = EXCLUDED.char_end,
                  body = EXCLUDED.body
                """,
                [json.dumps(c_batch)],
            )
            total_chunks += len(c_batch)
        total_works += len(batch)
    newest = max((r["decided_on"] for r in records), default="")
    jur = COURT_META.get(court, ("us", "appellate", court))[0]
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
        [f"courtlistener:{source_prefix}:{court}", jur, newest or "latest", total_works],
    )
    return total_works, total_chunks


def build_atom_feed_url(court: str, order: str = "dateFiled desc", query: str = "") -> str:
    params: dict[str, str] = {"type": "o", "court": court, "order_by": order or "dateFiled desc"}
    if (query or "").strip():
        params["q"] = query.strip()
    return f"{CL_FEED}?{urllib.parse.urlencode(params)}"


def _fetch_atom_feed(url: str, timeout: int = 25, retries: int = 2) -> str:
    import time as _time

    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": "precedent-sync/1.0"})
        try:
            return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                _time.sleep(1.5 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < retries:
                _time.sleep(1.0 * (attempt + 1))
                continue
            raise
    raise last_err  # type: ignore[misc]


def write_recent_opinions(
    records: list[dict],
    court: str,
    base: str,
    ws: str,
    key: str,
    source_prefix: str = "opinions",
    allow_snippets: bool = False,
    min_body_len: int = 400,
) -> int:
    """Idempotently write recent CourtListener Atom opinions into Octo `legal_graph`.

    By default skips short search-preview snippets (`< min_body_len` chars) so Atom teasers never overwrite
    or pollute full-length opinions unless `allow_snippets=True`.
    """
    filtered = records if allow_snippets else [r for r in records if len(str(r.get("body") or "")) >= min_body_len]
    if not filtered:
        return 0
    records = filtered
    ensure_tables(base, ws, key)
    newest = max((r["decided_on"] for r in records), default="")
    for rec in records:
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.work (work_id, node_type, court_id, decided_on, case_name, ext_ids, jurisdiction, authority_level, citation_canonical)
            VALUES ($1, 'node:case', $2, $3::date, $4, $5::jsonb, $6, $7, $1)
            ON CONFLICT (work_id) DO UPDATE SET
              court_id = EXCLUDED.court_id,
              decided_on = EXCLUDED.decided_on,
              case_name = EXCLUDED.case_name,
              ext_ids = EXCLUDED.ext_ids,
              jurisdiction = EXCLUDED.jurisdiction,
              authority_level = EXCLUDED.authority_level
            """,
            [rec["work_id"], rec["court_id"], rec["decided_on"], rec["case_name"], json.dumps(rec["ext_ids"]), rec["jurisdiction"], rec["authority_level"]],
        )
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.expression (expr_id, work_id, opinion_type, content_sha256, text_ref, valid_time)
            VALUES ($1, $2, 'majority', $3, $4, tstzrange($5::timestamptz, NULL, '[)'))
            ON CONFLICT (expr_id) DO UPDATE SET
              content_sha256 = EXCLUDED.content_sha256,
              text_ref = EXCLUDED.text_ref
            """,
            [rec["expr_id"], rec["work_id"], rec["content_sha256"], rec["text_ref"], rec["decided_on"]],
        )
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.chunk (chunk_id, expr_id, ord, char_start, char_end, body, embed_model)
            VALUES ($1, $2, 0, $3, $4, $5, 'none (not embedded)')
            ON CONFLICT (chunk_id) DO UPDATE SET
              char_start = EXCLUDED.char_start,
              char_end = EXCLUDED.char_end,
              body = EXCLUDED.body
            """,
            [rec["chunk_id"], rec["expr_id"], rec["char_start"], rec["char_end"], rec["body"]],
        )
    jur = COURT_META.get(court, ("us", "appellate", court))[0]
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
        [f"courtlistener:{source_prefix}:{court}", jur, newest or "latest", len(records)],
    )
    return len(records)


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
    ap.add_argument("--sync-recent-opinions", action="store_true", help="sync recent opinions from public CourtListener Atom feeds (no API key)")
    ap.add_argument("--sync-v4-opinions", action="store_true", help="sync full-text opinions via authenticated CourtListener v4 API")
    ap.add_argument("--courts", default="colo,coloctapp,scotus,ca10", help="comma-separated court IDs for opinion sync")
    ap.add_argument("--order", default="dateFiled desc", help="CourtListener ordering (e.g. 'dateFiled desc' or 'citeCount desc')")
    ap.add_argument("--query", default="", help="optional CourtListener search query filter (e.g. 'search warrant')")
    ap.add_argument("--filed-after", default="", help="optional ISO YYYY-MM-DD lower bound for --sync-v4-opinions")
    ap.add_argument("--delta-days", type=int, default=0, help="optional trailing days window for --sync-v4-opinions")
    ap.add_argument("--per-court", type=int, default=15, help="max full-text opinions to fetch per court for --sync-v4-opinions")
    ap.add_argument("--sleep", type=float, default=0.35, help="seconds to pause between requests")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--allow-snippets", action="store_true", help="allow writing short <400-char Atom preview snippets")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    if not args.sync_courts and not args.sync_recent_opinions and not args.sync_v4_opinions:
        print("Pass --sync-courts, --sync-recent-opinions, and/or --sync-v4-opinions.", file=sys.stderr)
        return 2

    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if args.apply and not key:
        print("OCTO_API_KEY is required for --apply", file=sys.stderr)
        return 2
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_OCTO_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)

    if args.sync_courts:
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
        else:
            n = write_courts(rows, release_label, base, ws, key)
            print(f"synced {n} courts into legal_graph.court_hierarchy ({release_label})")

    if args.sync_recent_opinions:
        import time as _time

        prefix = source_prefix_for(args.order, args.query)
        courts = [c.strip() for c in args.courts.split(",") if c.strip()]
        for idx, court in enumerate(courts):
            if idx > 0 and args.sleep > 0:
                _time.sleep(args.sleep)
            url = build_atom_feed_url(court, order=args.order, query=args.query)
            try:
                xml_text = _fetch_atom_feed(url)
            except Exception as exc:
                print(f"WARN: failed fetching {court} ({prefix}): {exc}", file=sys.stderr, flush=True)
                continue
            recs = parse_atom_opinions(xml_text, court)
            if args.limit > 0:
                recs = recs[: args.limit]
            newest = max((r["decided_on"] for r in recs), default="")
            print(f"parsed {len(recs)} {prefix} opinions for {court} (newest={newest})", flush=True)
            if args.dry_run:
                for r in recs[:3]:
                    print(f"  {r['decided_on']} | {r['case_name'][:72]}")
            else:
                n = write_recent_opinions(recs, court, base, ws, key, source_prefix=prefix, allow_snippets=args.allow_snippets)
                skipped = len(recs) - n
                extra = f" (skipped {skipped} short snippet(s))" if skipped else ""
                print(f"synced {n} {prefix} opinions for {court} (newest={newest}){extra}", flush=True)

    if args.sync_v4_opinions:
        import time as _time

        cl_token = (os.environ.get("COURTLISTENER_API_TOKEN") or "").strip()
        if not cl_token:
            print("COURTLISTENER_API_TOKEN is required for --sync-v4-opinions", file=sys.stderr)
            return 2
        filed_after = resolve_filed_after(args.filed_after, args.delta_days)
        prefix = "v4-" + source_prefix_for(args.order, args.query)
        courts = [c.strip() for c in args.courts.split(",") if c.strip()]
        per_court = args.limit if args.limit > 0 else max(1, args.per_court)
        for idx, court in enumerate(courts):
            if idx > 0 and args.sleep > 0:
                _time.sleep(args.sleep)
            try:
                recs = fetch_v4_opinions(
                    court,
                    cl_token,
                    filed_after=filed_after,
                    query=args.query,
                    order=args.order,
                    limit=per_court,
                    sleep_s=max(0.05, min(1.0, args.sleep)),
                )
            except Exception as exc:
                msg = str(exc)
                print(f"WARN: failed v4 sync for {court} ({prefix}): {msg}", file=sys.stderr, flush=True)
                if "rate limit reached" in msg.lower():
                    print("Stopping v4 sync early to respect CourtListener hourly rate limit.", file=sys.stderr, flush=True)
                    break
                continue
            newest = max((r["decided_on"] for r in recs), default="")
            total_ch = sum(len(r["chunks"]) for r in recs)
            print(f"parsed {len(recs)} {prefix} full-text opinions ({total_ch} chunks) for {court} (newest={newest})", flush=True)
            if args.dry_run:
                for r in recs[:3]:
                    print(f"  {r['decided_on']} | {r['work_id']} | {r['case_name'][:64]} | chunks={len(r['chunks'])}")
            else:
                w_n, c_n = write_v4_opinions(recs, court, base, ws, key, source_prefix=prefix)
                print(f"synced {w_n} {prefix} full-text opinions ({c_n} chunks) for {court} (newest={newest})", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
