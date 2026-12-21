"""Stream full-length published state court opinions from Harvard Case Law Access Project (`static.case.law`).

Zero API key and zero third-party dependencies (stdlib only). Populates Octo `legal_graph.work`,
`legal_graph.expression`, `legal_graph.chunk`, and `legal_graph.sync_state` with balanced, multi-page
state supreme court and appellate opinions across the 9 expanded U.S. states, and optionally prunes
short `< 500`-char `courtlistener-atom` search snippets once a state has full-text coverage.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime as _dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

DEFAULT_OCTO_BASE = "https://octodb.design-bakery.com/api"
DEFAULT_WS = "76d7577b-2274-42b4-a8dc-1ff1c0efa741"
CAP_BASE = "https://static.case.law"
UA = "precedent-cap-ingest/1.0"

# Jurisdiction code -> (CAP jurisdiction.name_long, ordered modern reporters to scan).
STATE_REPORTERS: dict[str, tuple[str, list[str]]] = {
    "us-tx": ("Texas", ["sw3d"]),
    "us-ca": ("California", ["cal-5th", "cal-4th", "cal-app-4th"]),
    "us-ny": ("New York", ["ny3d", "ad3d"]),
    "us-fl": ("Florida", ["so3d"]),
    "us-ok": ("Oklahoma", ["p3d"]),
    "us-nm": ("New Mexico", ["p3d", "nm"]),
    "us-ut": ("Utah", ["p3d"]),
    "us-wy": ("Wyoming", ["p3d"]),
    "us-ks": ("Kansas", ["p3d", "kan-app-2d"]),
}

TOPIC_PATTERNS: dict[str, re.Pattern[str]] = {
    "homestead": re.compile(r"\b(?:homestead|foreclos(?:e|ure)|judgment lien|exemption from execution|creditors?)\b", re.I),
    "employment": re.compile(r"\b(?:wrongful (?:termination|discharge)|at-will employ|unpaid wages|retaliatory discharge|employment discrimination)\b", re.I),
    "consumer": re.compile(r"\b(?:consumer protection|deceptive trade|unfair trade|unfair or deceptive|scam|consumer fraud|debt collection)\b", re.I),
    "search": re.compile(r"\b(?:warrantless|search and seizure|probable cause|traffic stop|fourth amendment|suppress(?:ing|ed)? evidence)\b", re.I),
    "firearms": re.compile(r"\b(?:firearms?|handguns?|concealed (?:weapon|carry|firearm)|second amendment|self-defense|deadly weapon)\b", re.I),
    "housing": re.compile(r"\b(?:landlord|tenant|evict(?:ion|ed)?|security deposit|forcible entry|unlawful detainer|residential lease)\b", re.I),
    "cannabis": re.compile(r"\b(?:marijuana|cannabis|controlled substance|medical marijuana|possession of marijuana|thc)\b", re.I),
    "dui": re.compile(r"\b(?:driving under the influence|driving while intoxicated|\bdui\b|\bdwi\b|breathalyzer|field sobriety|blood alcohol)\b", re.I),
    "family": re.compile(r"\b(?:child custody|best interests? of the child|spousal support|alimony|dissolution of marriage|divorce decree)\b", re.I),
}

_WS_RE = re.compile(r"\s+")
_SUPREME_RE = re.compile(
    r"\bsupreme court\b|\bcourt of appeals of (?:the state of )?new york\b|\bnew york court of appeals\b|\bcourt of criminal appeals\b", re.I
)
_APPELLATE_RE = re.compile(r"\bcourts? of appeals?\b|\bdistrict court of appeal\b|\bappellate division\b|\bcivil appeals\b", re.I)
_MIN_WORD_COUNT = 450
_MIN_OPINION_CHARS = 1800
_CHUNK_SIZE = 950
_MAX_CHUNKS = 12


def classify_authority(court_name: str, jurisdiction_name: str) -> str | None:
    """Classify a state court name as `supreme_court` or `appellate`; return None to skip trial/local entries."""
    c = (court_name or "").strip()
    if not c:
        return None
    low = c.lower()
    if "united states" in low or "u.s." in low or "federal" in low:
        return None
    if jurisdiction_name.lower() == "new york" and "supreme court" in low and "appellate division" not in low:
        # In NY, "Supreme Court" is the trial court; Court of Appeals and Appellate Division are appellate.
        return None
    if "appellate division" in low:
        return "appellate"
    if _SUPREME_RE.search(c):
        return "supreme_court"
    if _APPELLATE_RE.search(c):
        return "appellate"
    return None


def match_topics(text: str) -> list[str]:
    """Return everyday legal topic buckets strongly represented in the opinion text."""
    if not text:
        return []
    hits: list[str] = []
    sample = text[:20000]
    for topic, pat in TOPIC_PATTERNS.items():
        if len(pat.findall(sample)) >= 2:
            hits.append(topic)
    return hits


def passes_metadata_filter(meta: dict, allowed_jurs: set[str]) -> str | None:
    """Return matching state name_long if a CasesMetadata row is a substantive state appellate/supreme opinion."""
    jur = ((meta.get("jurisdiction") or {}).get("name_long") or "").strip()
    if jur not in allowed_jurs:
        return None
    court_name = ((meta.get("court") or {}).get("name") or "").strip()
    if classify_authority(court_name, jur) is None:
        return None
    analysis = meta.get("analysis") or {}
    wc = analysis.get("word_count")
    if isinstance(wc, int) and wc < _MIN_WORD_COUNT:
        return None
    cc = analysis.get("char_count")
    if isinstance(cc, int) and cc < _MIN_OPINION_CHARS:
        return None
    if not meta.get("file_name"):
        return None
    return jur


def extract_opinion_text(case_json: dict) -> str:
    """Extract majority/combined opinion text from a Harvard CAP case JSON record."""
    body = case_json.get("casebody") or {}
    opinions = body.get("opinions") or []
    preferred = [o for o in opinions if str(o.get("type") or "").lower() in ("majority", "combined", "per_curiam", "")]
    if not preferred:
        preferred = opinions
    parts = [str(o.get("text") or "").strip() for o in preferred if str(o.get("text") or "").strip()]
    joined = "\n\n".join(parts)
    if not joined and isinstance(body.get("data"), dict):
        ops = body["data"].get("opinions") or []
        joined = "\n\n".join(str(o.get("text") or "").strip() for o in ops if str(o.get("text") or "").strip())
    return joined.strip()


def chunk_opinion(
    case_name: str,
    cite: str,
    court_name: str,
    decided_on: str,
    opinion_text: str,
    expr_id: str,
    chunk_size: int = _CHUNK_SIZE,
    max_chunks: int = _MAX_CHUNKS,
) -> list[dict]:
    """Split a full opinion on paragraph boundaries into header-prefixed chunks with character offsets."""
    year = (decided_on or "")[:4] or "undated"
    display_name = f"{case_name} ({cite})" if cite and cite not in case_name else case_name
    header = f"{display_name} | {court_name} | {year}\n"
    raw = (opinion_text or "").strip()
    if len(raw) < _MIN_OPINION_CHARS:
        return []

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


def build_case_record(case_json: dict, jur_code: str, jur_name: str, reporter: str) -> dict | None:
    """Convert one Harvard CAP case JSON object into a `legal_graph` work/expression/chunks bundle."""
    op_text = extract_opinion_text(case_json)
    if len(op_text) < _MIN_OPINION_CHARS:
        return None
    case_name = _WS_RE.sub(" ", str(case_json.get("name_abbreviation") or case_json.get("name") or "")).strip()[:220]
    if not case_name:
        return None
    court_name = _WS_RE.sub(" ", str((case_json.get("court") or {}).get("name") or "")).strip()[:180]
    auth = classify_authority(court_name, jur_name)
    if auth is None:
        return None
    decided_on = str(case_json.get("decision_date") or "").strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", decided_on):
        yr = re.match(r"(\d{4})", decided_on)
        decided_on = f"{yr.group(1)}-01-01" if yr else _dt.datetime.now(_dt.timezone.utc).date().isoformat()
    cites = case_json.get("citations") or []
    cite = str((cites[0] or {}).get("cite") or "").strip() if cites else ""
    cap_id = str(case_json.get("id") or "")
    work_id = cite or f"{case_name[:140]} (CAP {cap_id})"
    expr_id = f"cap:{reporter}:{cap_id}:{decided_on}"
    chunks = chunk_opinion(case_name, cite, court_name, decided_on, op_text, expr_id)
    if not chunks:
        return None
    url = str(case_json.get("frontend_url") or "").strip()
    if not url and cite:
        url = f"https://case.law/caselaw/?reporter={reporter}"
    topics = match_topics(op_text)
    return {
        "work_id": work_id[:200],
        "expr_id": expr_id,
        "case_name": case_name,
        "court_id": court_name,
        "decided_on": decided_on,
        "jurisdiction": jur_code,
        "authority_level": auth,
        "citation_canonical": work_id[:200],
        "ext_ids": {
            "source": "harvard-cap",
            "cap_id": cap_id,
            "reporter": reporter,
            "html": url,
            "topics": topics,
        },
        "content_sha256": hashlib.sha256(op_text.encode("utf-8", "replace")).hexdigest(),
        "text_ref": url or f"{CAP_BASE}/{reporter}/",
        "topics": topics,
        "chunks": chunks,
    }


def _fetch_json(url: str, timeout: int = 18, retries: int = 2):
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.8 * (attempt + 1))
                continue
            raise
    raise last_err  # type: ignore[misc]


def _octo_sql(base: str, ws: str, key: str, sql: str, params=None, timeout: int = 60, retries: int = 2):
    body: dict = {"sql": sql}
    if params is not None:
        body["params"] = params
    payload = json.dumps(body).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            f"{base.rstrip('/')}/workspaces/{ws}/query",
            data=payload,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": UA},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            last_err = e
            msg = e.read().decode("utf-8", "replace")[:400]
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"Octo SQL HTTP {e.code}: {msg}") from e
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.2 * (attempt + 1))
                continue
            raise
    raise last_err  # type: ignore[misc]


def _sorted_volumes(reporter: str) -> list[str]:
    vols = _fetch_json(f"{CAP_BASE}/{reporter}/VolumesMetadata.json", timeout=20)
    if not isinstance(vols, list):
        return []

    def _key(v: dict) -> tuple[int, int, str]:
        yr = int(v.get("publication_year") or 0)
        vn = str(v.get("volume_number") or "")
        return (yr, int(vn) if vn.isdigit() else 0, vn)

    ordered = sorted(vols, key=_key, reverse=True)
    return [str(v["volume_number"]) for v in ordered if v.get("volume_number")]


def collect_state_records(
    target_states: list[str],
    per_state: int = 100,
    max_vols: int = 80,
    workers: int = 10,
    min_per_topic: int = 3,
    max_general: int = 18,
    max_per_topic: int = 14,
) -> dict[str, list[dict]]:
    """Stream recent modern Harvard CAP volumes and collect balanced full-text opinions per state."""
    name_to_code = {STATE_REPORTERS[c][0]: c for c in target_states if c in STATE_REPORTERS}
    selected: dict[str, list[dict]] = {c: [] for c in name_to_code.values()}
    seen_work_ids: dict[str, set[str]] = {c: set() for c in name_to_code.values()}
    topic_counts: dict[str, dict[str, int]] = {c: {t: 0 for t in TOPIC_PATTERNS} for c in name_to_code.values()}
    general_counts: dict[str, int] = {c: 0 for c in name_to_code.values()}

    # Build reporter -> target state codes map so shared reporters (like p3d) are scanned only once.
    reporter_states: dict[str, list[str]] = {}
    for code in name_to_code.values():
        for rep in STATE_REPORTERS[code][1]:
            reporter_states.setdefault(rep, []).append(code)

    def _state_complete(code: str) -> bool:
        if len(selected[code]) < per_state:
            return False
        return all(topic_counts[code][t] >= min_per_topic for t in TOPIC_PATTERNS)

    def _wants_record(code: str, rec: dict) -> bool:
        if rec["work_id"] in seen_work_ids[code]:
            return False
        topics = rec["topics"]
        if topics:
            return any(topic_counts[code][t] < max_per_topic for t in topics)
        return general_counts[code] < max_general

    def _accept(code: str, rec: dict) -> None:
        selected[code].append(rec)
        seen_work_ids[code].add(rec["work_id"])
        if rec["topics"]:
            for t in rec["topics"]:
                topic_counts[code][t] += 1
        else:
            general_counts[code] += 1

    def _needed_for_state(code: str) -> int:
        if len(selected[code]) < per_state:
            return max(10, per_state - len(selected[code]))
        missing_topics = sum(1 for t in TOPIC_PATTERNS if topic_counts[code][t] < min_per_topic)
        return missing_topics * 4

    for reporter, codes in reporter_states.items():
        active_codes = [c for c in codes if not _state_complete(c)]
        if not active_codes:
            continue
        try:
            volumes = _sorted_volumes(reporter)
        except Exception as exc:
            print(f"WARN: could not list volumes for {reporter}: {exc}", file=sys.stderr, flush=True)
            continue
        print(f"scanning {reporter} for {','.join(active_codes)} ({min(len(volumes), max_vols)} volumes max)", flush=True)

        for v_idx, vnum in enumerate(volumes[:max_vols]):
            active_codes = [c for c in codes if not _state_complete(c)]
            if not active_codes:
                break
            allowed_names = {STATE_REPORTERS[c][0] for c in active_codes}
            try:
                metas = _fetch_json(f"{CAP_BASE}/{reporter}/{vnum}/CasesMetadata.json", timeout=15)
            except Exception:
                continue
            if not isinstance(metas, list):
                continue

            # Sample candidates per active state from this volume, preferring supreme court cases.
            by_code: dict[str, list[dict]] = {c: [] for c in active_codes}
            for m in metas:
                jname = passes_metadata_filter(m, allowed_names)
                if not jname:
                    continue
                code = name_to_code[jname]
                if code in by_code:
                    by_code[code].append(m)

            tasks: list[tuple[str, str, str, str]] = []
            for code, cands in by_code.items():
                if not cands:
                    continue
                jname = STATE_REPORTERS[code][0]
                cands.sort(
                    key=lambda m: (
                        0 if classify_authority(((m.get("court") or {}).get("name") or ""), jname) == "supreme_court" else 1,
                        -((m.get("analysis") or {}).get("word_count") or 0),
                    )
                )
                cap_take = min(45 if len(selected[code]) < per_state else 35, max(12, _needed_for_state(code) * 2))
                for m in cands[:cap_take]:
                    fname = str(m["file_name"])
                    tasks.append((code, jname, f"{CAP_BASE}/{reporter}/{vnum}/cases/{fname}.json", reporter))

            if not tasks:
                continue

            with ThreadPoolExecutor(max_workers=workers) as ex:
                fut_map = {ex.submit(_fetch_json, url, 15, 1): (code, jname, rep) for code, jname, url, rep in tasks}
                for fut in as_completed(fut_map):
                    code, jname, rep = fut_map[fut]
                    try:
                        case_json = fut.result()
                    except Exception:
                        continue
                    rec = build_case_record(case_json, code, jname, rep)
                    if not rec:
                        continue
                    if len(selected[code]) >= per_state:
                        # Only take cases that fill under-represented topic buckets once base quota is met.
                        if not any(topic_counts[code][t] < min_per_topic for t in rec["topics"]):
                            continue
                    if _wants_record(code, rec):
                        _accept(code, rec)

            if (v_idx + 1) % 10 == 0 or all(_state_complete(c) for c in codes):
                summary = " ".join(
                    f"{c}={len(selected[c])}(cov:{sum(1 for t in TOPIC_PATTERNS if topic_counts[c][t] >= min_per_topic)}/{len(TOPIC_PATTERNS)})" for c in codes
                )
                print(f"  {reporter} vol {v_idx + 1}/{min(len(volumes), max_vols)} ({vnum}): {summary}", flush=True)

    return selected


def write_records_to_octo(records: list[dict], base: str, ws: str, key: str, batch_size: int = 20) -> tuple[int, int]:
    """Batch-upsert works, expressions, and chunks into Octo `legal_graph`."""
    if not records:
        return 0, 0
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
    return total_works, total_chunks


def update_sync_state(jur_code: str, count: int, newest_date: str, base: str, ws: str, key: str) -> None:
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
        [f"harvard-cap:{jur_code}", jur_code, newest_date or "latest", count],
    )


def prune_cl_stubs(jur_code: str, base: str, ws: str, key: str, min_cap_works: int = 40) -> int:
    """Safely remove `< 500`-char `courtlistener-atom` stubs for a state once it has enough full-text CAP works."""
    res = _octo_sql(
        base,
        ws,
        key,
        "SELECT count(*)::int AS n FROM legal_graph.work WHERE jurisdiction = $1 AND ext_ids->>'source' = 'harvard-cap'",
        [jur_code],
    )
    cap_count = int((res.get("rows") or [{"n": 0}])[0].get("n") or 0)
    if cap_count < min_cap_works:
        print(f"  skip prune for {jur_code}: only {cap_count} harvard-cap works (< {min_cap_works})", flush=True)
        return 0
    stub_res = _octo_sql(
        base,
        ws,
        key,
        """
        SELECT w.work_id
        FROM legal_graph.work w
        WHERE w.jurisdiction = $1
          AND w.ext_ids->>'source' = 'courtlistener-atom'
          AND NOT EXISTS (
            SELECT 1
            FROM legal_graph.expression e
            JOIN legal_graph.chunk c USING (expr_id)
            WHERE e.work_id = w.work_id AND length(c.body) >= 500
          )
        """,
        [jur_code],
    )
    stub_ids = [r["work_id"] for r in (stub_res.get("rows") or []) if r.get("work_id")]
    if not stub_ids:
        return 0
    for i in range(0, len(stub_ids), 100):
        batch = stub_ids[i : i + 100]
        _octo_sql(
            base,
            ws,
            key,
            """
            DELETE FROM legal_graph.chunk
            WHERE expr_id IN (SELECT expr_id FROM legal_graph.expression WHERE work_id = ANY($1))
            """,
            [batch],
        )
        _octo_sql(base, ws, key, "DELETE FROM legal_graph.expression WHERE work_id = ANY($1)", [batch])
        _octo_sql(base, ws, key, "DELETE FROM legal_graph.edge WHERE src_work = ANY($1) OR dst_work = ANY($1)", [batch])
        _octo_sql(base, ws, key, "DELETE FROM legal_graph.work WHERE work_id = ANY($1)", [batch])
    return len(stub_ids)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--states", default=",".join(STATE_REPORTERS.keys()), help="comma-separated state jurisdiction codes")
    ap.add_argument("--per-state", type=int, default=100, help="target full-text opinions per state")
    ap.add_argument("--max-vols", type=int, default=80, help="maximum recent volumes to scan per reporter")
    ap.add_argument("--workers", type=int, default=10, help="parallel downloads per volume")
    ap.add_argument("--prune-cl-stubs", action="store_true", help="delete short <500-char CourtListener Atom stubs once CAP >= 40 works")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    states = [s.strip() for s in args.states.split(",") if s.strip() in STATE_REPORTERS]
    if not states:
        print("No valid target states requested.", file=sys.stderr)
        return 2
    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if args.apply and not key:
        print("OCTO_API_KEY is required for --apply", file=sys.stderr)
        return 2
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_OCTO_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)

    collected = collect_state_records(states, per_state=args.per_state, max_vols=args.max_vols, workers=args.workers)
    for code in states:
        recs = collected.get(code) or []
        total_ch = sum(len(r["chunks"]) for r in recs)
        newest = max((r["decided_on"] for r in recs), default="")
        cov = {t: sum(1 for r in recs if t in r["topics"]) for t in TOPIC_PATTERNS}
        print(f"STATE {code}: {len(recs)} full-text opinions, {total_ch} chunks, newest={newest}, topics={cov}", flush=True)
        if args.dry_run:
            for r in recs[:3]:
                print(f"  {r['decided_on']} | {r['work_id']} | {r['case_name'][:60]} | chunks={len(r['chunks'])} | topics={r['topics']}")
            continue
        w_n, c_n = write_records_to_octo(recs, base, ws, key)
        update_sync_state(code, w_n, newest, base, ws, key)
        print(f"  wrote {w_n} works / {c_n} chunks for {code}", flush=True)
        if args.prune_cl_stubs:
            pruned = prune_cl_stubs(code, base, ws, key)
            print(f"  pruned {pruned} short courtlistener-atom stubs for {code}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
