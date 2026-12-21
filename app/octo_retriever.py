"""Passage retrieval. Primary: the retrieval engine on this host (lexical + dense + citation graph +
reranker, over 804,646 passages), through `app.engine`. Fallback, only when the engine is not configured
or does not answer: Octo workspace SQL full-text search, then the local SQLite FTS5 snapshot. Responses
are cached by query hash: local cache/octo/<key>.json first, shared Octo `retrieval` table second.

`search()` returns (passages, source) as it always has. The stage record behind that call is available
from `last_retrieval()` for the run that asked, so a saved run can report the stages it actually took.
"""

import os, json, re, time, hashlib, sqlite3, pathlib, threading, urllib.request
from app import octocache, engine
from schema.store import loads

ROOT = pathlib.Path(__file__).resolve().parent.parent
CACHE = ROOT / "cache" / "octo"
CACHE.mkdir(parents=True, exist_ok=True)
SNAP = ROOT / "data" / "octo_snapshot.sqlite"
BASE = os.environ.get("OCTO_BASE_URL", "https://octodb.design-bakery.com/api")
WS = os.environ.get("OCTO_WORKSPACE_ID", "76d7577b-2274-42b4-a8dc-1ff1c0efa741")
_live_ok = {"t": 0, "ok": None}
# A fallback answer (engine asleep or failing) is kept only this long, so the question reaches the engine again
# once it is awake. Engine answers stay cached for good.
FALLBACK_TTL_S = float(os.environ.get("RETRIEVAL_FALLBACK_TTL_S", "600"))
LIVE_SQL = (
    "SELECT c.chunk_id, e.work_id, w.case_name, w.court_id, w.decided_on, w.ext_ids, ts_rank(c.tsv, q) AS score, left(c.body, 900) AS body "
    "FROM legal_graph.chunk c JOIN legal_graph.expression e USING (expr_id) JOIN legal_graph.work w ON w.work_id = e.work_id, "
    "websearch_to_tsquery('english', $1) q WHERE c.tsv @@ q ORDER BY score DESC LIMIT 40"
)
STOP = set(
    "a an the of to in on for and or is are was be by with what when how does do can could would should under law legal court who which my i if it that this from as at without".split()
)

# The record of the call that just happened, per thread: the pipeline runs one question per thread.
_local = threading.local()


def _terms(q):
    return [t for t in re.findall(r"[a-z0-9]+", q.lower()) if t not in STOP and len(t) > 2]


def _live(question):
    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal")
    if not key or os.environ.get("OCTO_MODE") == "snapshot":
        return None
    if _live_ok["ok"] is False and time.time() - _live_ok["t"] < 300:
        return None
    body = {"sql": LIVE_SQL, "params": [" OR ".join(_terms(question)) or question], "rowLimit": 40}
    req = urllib.request.Request(
        f"{BASE}/workspaces/{WS}/query",
        data=json.dumps(body, ensure_ascii=True).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": "legal-graph/0.1"},
    )
    try:
        rows = json.load(urllib.request.urlopen(req, timeout=5))["rows"]
        _live_ok.update(ok=True, t=time.time())
    except Exception:
        _live_ok.update(ok=False, t=time.time())
        return None
    out = []
    for r in rows:
        ext = r.get("ext_ids") or {}
        out.append(
            {
                "chunk_id": r["chunk_id"],
                "ord": r.get("ord"),
                "work_id": r["work_id"],
                "case_name": r.get("case_name") or r["work_id"],
                "court": r.get("court_id") or "",
                "date": (r.get("decided_on") or "")[:10],
                "url": ext.get("html") or "",
                "score": float(r["score"]),
                "text": r["body"],
            }
        )
    return out


def _snapshot(question):
    if not SNAP.exists():
        return None
    db = sqlite3.connect(SNAP)
    terms = _terms(question)
    if not terms:
        return []
    rows = db.execute(
        "SELECT p.chunk_id, p.work_id, w.case_name, w.court, w.date, w.url, bm25(fts) AS s, substr(p.body,1,900) FROM fts JOIN p ON p.rowid = fts.rowid "
        "LEFT JOIN w ON w.work_id = p.work_id WHERE fts MATCH ? ORDER BY s LIMIT 40",
        (" OR ".join(terms),),
    ).fetchall()
    return [
        {"chunk_id": a, "work_id": b, "case_name": c or b, "court": d or "", "date": (e or "")[:10], "url": f or "", "score": round(-s, 3), "text": t}
        for a, b, c, d, e, f, s, t in rows
    ]


def _is_engine(source):
    return str(source or "").startswith("engine:")


def _is_primary(source):
    s = str(source or "")
    return s.startswith("engine:") or s.startswith("octo-hybrid")


def _retrieval_mode():
    return (os.environ.get("RETRIEVAL_MODE") or "auto").strip().lower()


_AUTHORITY_BOOST = {
    "statute": 0.12,
    "regulation": 0.12,
    "supreme_court": 0.08,
    "appellate": 0.04,
    "trial": 0.0,
    "other": 0.0,
}

_SCOPED_SQL = (
    "SELECT c.chunk_id, c.ord, e.work_id, w.case_name, w.court_id, w.decided_on, w.ext_ids, "
    "w.jurisdiction, w.authority_level, w.node_type, c.char_start, c.char_end, "
    "ts_rank(c.tsv, q) AS score, left(c.body, 1600) AS body "
    "FROM legal_graph.chunk c JOIN legal_graph.expression e USING (expr_id) JOIN legal_graph.work w ON w.work_id = e.work_id, "
    "websearch_to_tsquery('english', $1) q WHERE c.tsv @@ q"
)

_STATUTE_LEAD_SQL = (
    "SELECT DISTINCT ON (e.work_id) e.work_id, c.chunk_id, left(c.body, 1100) AS body "
    "FROM legal_graph.chunk c JOIN legal_graph.expression e USING (expr_id) "
    "WHERE e.work_id = ANY($1) AND c.ord = 0 "
    "ORDER BY e.work_id, c.chunk_id"
)

_STATUTE_SUBS_SQL = (
    "SELECT e.work_id, c.chunk_id, c.ord, left(c.body, 1100) AS body "
    "FROM legal_graph.chunk c JOIN legal_graph.expression e USING (expr_id) "
    "WHERE e.work_id = ANY($1) AND c.ord BETWEEN 1 AND 3 "
    "ORDER BY e.work_id, c.ord"
)

_CROSS_REF_WORKS_SQL = (
    "SELECT DISTINCT ON (e.work_id) e.work_id, w.case_name, w.court_id, w.decided_on, w.ext_ids, "
    "w.jurisdiction, w.authority_level, w.node_type, c.chunk_id, c.ord, c.char_start, c.char_end, "
    "left(c.body, 1200) AS body "
    "FROM legal_graph.work w JOIN legal_graph.expression e ON e.work_id = w.work_id "
    "JOIN legal_graph.chunk c USING (expr_id) "
    "WHERE e.work_id = ANY($1) AND c.ord = 0 "
    "ORDER BY e.work_id, c.chunk_id"
)

# High-frequency structural/legal words that blow up full-text OR scans when jurisdiction is already filtered in SQL.
_FTS_NOISE = frozenset(
    "federal state states part section sections rule rules requirement requirements code statute statutes cfr usc crs "
    "decisions decision opinions opinion rulings ruling cases case say about treat analyze held holds disputes dispute".split()
)


def _fts_terms(question, jurisdiction_scope=None):
    """Deduplicated content terms stripped of structural noise and state names already enforced by jurisdiction_scope."""
    raw = list(dict.fromkeys(_terms(question)))
    drop = set(_FTS_NOISE)
    if jurisdiction_scope:
        from app.jurisdiction import STATE_CODES

        for code in jurisdiction_scope:
            label = STATE_CODES.get(str(code))
            if label:
                drop.update(re.findall(r"[a-z0-9]+", label.lower()))
    filtered = [t for t in raw if t not in drop]
    return filtered or raw


_TRUTH_EDGES_SQL = (
    "SELECT src_work, dst_work, edge_type, props FROM legal_graph.edge "
    "WHERE upper_inf(sys_time) AND edge_type IN ('OVERRULES','SUPERSEDES','EXCEPTION_IN','CONTRADICTS') "
    "AND (src_work = ANY($1) OR dst_work = ANY($1)) LIMIT 60"
)


def _octo_sql(sql, params=None, timeout=8):
    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal")
    if not key or os.environ.get("OCTO_MODE") == "snapshot":
        return None
    body = {"sql": sql, "rowLimit": 60}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        f"{BASE}/workspaces/{WS}/query",
        data=json.dumps(body, ensure_ascii=True).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": "legal-graph/0.2"},
    )
    return json.load(urllib.request.urlopen(req, timeout=timeout))["rows"]


def _truth_warnings(work_ids):
    if not work_ids:
        return {}
    try:
        rows = _octo_sql(_TRUTH_EDGES_SQL, [work_ids], timeout=4) or []
    except Exception:
        return {}
    out: dict[str, list[dict]] = {}
    for r in rows:
        edge = {"edge_type": r["edge_type"], "src_work": r["src_work"], "dst_work": r["dst_work"], "props": r.get("props") or {}}
        out.setdefault(r["src_work"], []).append(edge)
        out.setdefault(r["dst_work"], []).append(edge)
    return out


def _statute_leads(work_ids):
    """Fetch the opening subsection (ord = 0) for statutes/regulations matched on a later subsection."""
    if not work_ids:
        return {}
    try:
        rows = _octo_sql(_STATUTE_LEAD_SQL, [work_ids], timeout=4) or []
    except Exception:
        return {}
    return {str(r["work_id"]): {"chunk_id": r["chunk_id"], "body": r["body"]} for r in rows if r.get("work_id") and r.get("chunk_id") and r.get("body")}


def _merge_statute_lead(lead_body, orig_body):
    """Prepend a statute's opening rule before a later matched subsection without duplicating the title header."""
    lead = (lead_body or "").rstrip()
    orig = (orig_body or "").lstrip()
    if not lead:
        return orig
    if not orig:
        return lead
    m = re.match(r"^([^|\n]+\|[^|\n]+\|\s*(?:[^\n(]+(?:\([^)]*\))?|[A-Za-z0-9 .\-]+?\b\d{4})\s*)", orig)
    if m and lead.startswith(m.group(1).rstrip()):
        orig = orig[len(m.group(1)) :].lstrip()
    return f"{lead}\n\n[Matched subsection]\n{orig}" if orig else lead


def _is_statute_or_reg(item):
    return item.get("authority_level") in ("statute", "regulation") or item.get("node_type") in ("node:statute", "node:regulation")


def _strip_shared_header(ref_body, target_body):
    orig = (target_body or "").lstrip()
    m = re.match(r"^([^|\n]+\|[^|\n]+\|\s*(?:[^\n(]+(?:\([^)]*\))?|[A-Za-z0-9 .\-]+?\b\d{4})\s*)", orig)
    if m and (ref_body or "").startswith(m.group(1).rstrip()):
        orig = orig[len(m.group(1)) :].lstrip()
    return orig


def _statute_internal_exceptions(reqs):
    """Fetch later chunks (ord 1..3) matching internal exception cues like 'except as provided in subsection (b)'."""
    if not reqs:
        return {}
    work_ids = list(dict.fromkeys(wid for wid, _ in reqs))
    try:
        rows = _octo_sql(_STATUTE_SUBS_SQL, [work_ids], timeout=4) or []
    except Exception:
        return {}
    by_work: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("work_id") and r.get("chunk_id") and r.get("body"):
            by_work.setdefault(str(r["work_id"]), []).append(r)
    out: dict[str, dict] = {}
    for wid, marker in reqs:
        if wid in out:
            continue
        pat = re.compile(rf"(?<!subsection )(?<!paragraph )(?<!clause )(?:^|[\s\n]){re.escape(marker)}(?:[\s(])", re.I)
        for ch in by_work.get(wid, []):
            stripped = _strip_shared_header(ch["body"], ch["body"])
            if pat.search(ch["body"]) or pat.search(stripped):
                out[wid] = {"chunk_id": ch["chunk_id"], "body": ch["body"], "marker": marker}
                break
    return out


def _fetch_cross_ref_works(dst_ids, floor_score):
    """Fetch opening chunks for cross-referenced statutory/regulatory sections (bounded, best-effort)."""
    if not dst_ids:
        return []
    try:
        rows = _octo_sql(_CROSS_REF_WORKS_SQL, [dst_ids[:4]], timeout=4) or []
    except Exception:
        return []
    out = []
    for idx, r in enumerate(rows[:3]):
        ext = r.get("ext_ids") or {}
        out.append(
            {
                "chunk_id": r["chunk_id"],
                "ord": r.get("ord", 0),
                "work_id": r["work_id"],
                "case_name": r.get("case_name") or r["work_id"],
                "court": r.get("court_id") or "",
                "date": (r.get("decided_on") or "")[:10],
                "url": ext.get("html") or "",
                "jurisdiction": r.get("jurisdiction"),
                "authority_level": r.get("authority_level"),
                "node_type": r.get("node_type"),
                "char_start": r.get("char_start"),
                "char_end": r.get("char_end"),
                "score": round(max(0.01, floor_score - 0.01 * (idx + 1)), 6),
                "bm25": 0.0,
                "provenance": "cross-reference",
                "text": r["body"],
            }
        )
    return out


def _live_scoped(question, jurisdiction_scope=None):
    """Precision-first AND -> OR Octo full-text search with optional jurisdiction filtering and truth warnings."""
    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal")
    if not key or os.environ.get("OCTO_MODE") == "snapshot":
        return None
    if _live_ok["ok"] is False and time.time() - _live_ok["t"] < 30:
        return None
    terms = _fts_terms(question, jurisdiction_scope)
    if not terms:
        return []
    if len(terms) <= 4:
        queries = [" ".join(terms)]
        if len(terms) > 1:
            queries.append(" OR ".join(terms))
    else:
        queries = [" OR ".join(terms)]
    target_jur = jurisdiction_scope[0] if jurisdiction_scope else None
    is_state_scope = bool(target_jur and target_jur.startswith("us-") and not target_jur.startswith("us-fed-"))
    rows = []
    try:
        if is_state_scope:
            # Fetch target-state authorities directly first so long SCOTUS opinions cannot crowd them out of LIMIT 40.
            state_sql = _SCOPED_SQL + " AND w.jurisdiction = $2 ORDER BY score DESC LIMIT 25"
            for qtext in queries:
                state_batch = _octo_sql(state_sql, [qtext, target_jur], timeout=12) or []
                seen_ids = {r["chunk_id"] for r in rows}
                rows.extend(r for r in state_batch if r["chunk_id"] not in seen_ids)
                if len(rows) >= 8:
                    break
        for qtext in queries:
            if jurisdiction_scope:
                sql = _SCOPED_SQL + " AND (w.jurisdiction = ANY($2) OR w.jurisdiction IS NULL) ORDER BY score DESC LIMIT 40"
                batch = _octo_sql(sql, [qtext, jurisdiction_scope], timeout=12) or []
            else:
                sql = _SCOPED_SQL + " ORDER BY score DESC LIMIT 40"
                batch = _octo_sql(sql, [qtext], timeout=12) or []
            seen_ids = {r["chunk_id"] for r in rows}
            rows.extend(r for r in batch if r["chunk_id"] not in seen_ids)
            if len(rows) >= (20 if is_state_scope else 5):
                break
        _live_ok.update(ok=True, t=time.time())
    except TimeoutError:
        return None
    except Exception:
        _live_ok.update(ok=False, t=time.time())
        return None
    if not rows:
        return []
    out = []
    for r in rows:
        ext = r.get("ext_ids") or {}
        base_score = float(r.get("score") or 0.0)
        boost = _AUTHORITY_BOOST.get(str(r.get("authority_level") or ""), 0.0)
        if target_jur and r.get("jurisdiction") == target_jur:
            boost += 0.18 if is_state_scope else 0.06
        out.append(
            {
                "chunk_id": r["chunk_id"],
                "ord": r.get("ord"),
                "work_id": r["work_id"],
                "case_name": r.get("case_name") or r["work_id"],
                "court": r.get("court_id") or "",
                "date": (r.get("decided_on") or "")[:10],
                "url": ext.get("html") or "",
                "jurisdiction": r.get("jurisdiction"),
                "authority_level": r.get("authority_level"),
                "node_type": r.get("node_type"),
                "char_start": r.get("char_start"),
                "char_end": r.get("char_end"),
                "score": round(base_score + boost, 6),
                "bm25": round(base_score, 6),
                "text": r["body"],
            }
        )
    out.sort(key=lambda item: item["score"], reverse=True)
    # Deduplicate by work_id first (keeping best passage per authority), attach truth warnings.
    seen_w, uniq = set(), []
    for p in out:
        if p["work_id"] not in seen_w:
            seen_w.add(p["work_id"])
            uniq.append(p)
    warnings = _truth_warnings([p["work_id"] for p in uniq[:12]])
    lead_ids = [p["work_id"] for p in uniq[:14] if _is_statute_or_reg(p) and p.get("ord") not in (None, 0)]
    leads = _statute_leads(lead_ids) if lead_ids else {}
    for p in uniq:
        if p["work_id"] in warnings:
            p["truth_warnings"] = warnings[p["work_id"]]
        lead = leads.get(p["work_id"])
        if lead and lead["chunk_id"] != p["chunk_id"] and lead.get("body"):
            orig_body = p.get("text") or ""
            p["text"] = _merge_statute_lead(lead["body"], orig_body)
            p["passages"] = [
                {"chunk_id": lead["chunk_id"], "text": lead["body"]},
                {"chunk_id": p["chunk_id"], "text": orig_body},
            ]
    # Fetch referenced internal exception subsections (e.g. "except as provided in subsection (b)") for top statutes.
    from app import grounding as _grounding

    sub_reqs = []
    for p in uniq[:5]:
        if not _is_statute_or_reg(p):
            continue
        txt = p.get("text") or ""
        for marker in _grounding.extract_internal_exception_subsections(txt):
            # Skip if this subsection heading already appears in the merged text.
            already = re.search(rf"(?<!subsection )(?<!paragraph )(?<!clause )(?:\n|\]\n|\d{{4}}\s|\)\s){re.escape(marker)}(?:[\s(])", txt, re.I)
            if not already:
                sub_reqs.append((p["work_id"], marker))
                break
    sub_hits = _statute_internal_exceptions(sub_reqs) if sub_reqs else {}
    for p in uniq[:5]:
        hit = sub_hits.get(p["work_id"])
        if not hit:
            continue
        existing_cids = {ch.get("chunk_id") for ch in (p.get("passages") or [])}
        if hit["chunk_id"] in existing_cids:
            continue
        orig_body = p.get("text") or ""
        if not p.get("passages"):
            p["passages"] = [{"chunk_id": p["chunk_id"], "text": orig_body}]
        p["passages"].append({"chunk_id": hit["chunk_id"], "text": hit["body"]})
        trimmed = _strip_shared_header(orig_body, hit["body"])[:750].rstrip()
        p["text"] = f"{orig_body.rstrip()}\n\n[Cross-referenced exception]\n{trimmed}"

    # Fetch cross-referenced statutory sections (e.g. "sections 106 and 106A", "§ 478.94") not already retrieved.
    xref_ids: list[str] = []
    for p in uniq[:5]:
        if not _is_statute_or_reg(p):
            continue
        for edge in _grounding.extract_cross_references(p.get("text") or "", p["work_id"]):
            dst = edge["dst_work"]
            if dst not in seen_w and dst not in xref_ids:
                xref_ids.append(dst)
    if xref_ids:
        top5_floor = min((float(p.get("score") or 0.0) for p in uniq[:5]), default=0.1)
        extras = _fetch_cross_ref_works(xref_ids, top5_floor)
        for ex in extras:
            if ex["work_id"] not in seen_w:
                seen_w.add(ex["work_id"])
                uniq.append(ex)
    return uniq


def _fleet_rerank(question, passages, top_n=24, target_jur=None):
    """Optional failover rerank via existing dual-host llama-swap `bge-reranker` (zero VPS RAM)."""
    raw_urls = (os.environ.get("OCTO_RERANK_URL") or "").strip()
    if not raw_urls or not passages:
        return None
    subset = passages[:top_n]
    docs = [f"{p.get('case_name') or p.get('work_id')}\n{(p.get('text') or '')[:1500]}" for p in subset]
    payload = json.dumps({"model": "bge-reranker", "query": question, "documents": docs}).encode("utf-8")
    is_state_target = bool(target_jur and target_jur.startswith("us-") and not target_jur.startswith("us-fed-"))
    for base in [u.strip().rstrip("/") for u in raw_urls.split(",") if u.strip()]:
        url = base + "/rerank"
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json", "User-Agent": "precedent/1"}, method="POST")
        try:
            data = json.load(urllib.request.urlopen(req, timeout=8))
            results = data.get("results") or []
            if not results:
                continue
            scored = []
            offset = float(os.environ.get("BGE_RERANK_OFFSET", "5.5"))
            for item in results:
                idx = item.get("index")
                if isinstance(idx, int) and 0 <= idx < len(subset):
                    row = dict(subset[idx])
                    raw = float(item.get("relevance_score", row.get("score") or 0.0))
                    state_bonus = 0.75 if (is_state_target and row.get("jurisdiction") == target_jur and raw + offset > 0) else 0.0
                    row["rerank_raw"] = round(raw, 4)
                    row["score"] = round(raw + offset + state_bonus, 4)
                    row["score_kind"] = "rerank"
                    scored.append(row)
            if scored:
                scored.sort(key=lambda r: r["score"], reverse=True)
                return scored
        except Exception:
            continue
    return None


def _cache_get(h):
    f = CACHE / f"{h}.json"
    if f.exists():
        try:
            d = json.loads(f.read_text())
        except Exception:
            d = {}
        fresh = _is_primary(d.get("source")) or time.time() - float(d.get("cached_at") or f.stat().st_mtime) < FALLBACK_TTL_S
        if d.get("passages") and fresh:
            octocache.link("retrieval", h, True)
            return d
    for r in octocache.query("SELECT source, passages FROM retrieval WHERE key = $1", [h]):
        ps = loads(r.get("passages")) or []
        if ps and _is_primary(r.get("source")):  # older rows may hold a fallback answer; never reuse those
            d = {"passages": ps, "source": r["source"]}
            f.write_text(json.dumps(d))  # sync back to the local layer
            octocache.link("retrieval", h, True)
            return d
    return None


def _cache_put(h, question, source, passages, retrieval=None):
    (CACHE / f"{h}.json").write_text(json.dumps({"passages": passages, "source": source, "retrieval": retrieval, "cached_at": time.time()}))
    if not _is_primary(source):
        return  # a fallback answer stays in the short-lived local layer only
    octocache.write(
        "INSERT INTO retrieval(key, query, source, passages, n, run_id, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (key) DO NOTHING",
        [h, question[:500], source, json.dumps(passages), len(passages), octocache.RUN.get() or None, octocache.now()],
    )
    octocache.link("retrieval", h, False)


# --- the engine's answer, as passages -------------------------------------------------------------------


def passage_header(text):
    """The line a passage begins with: `Case Name | Court of X | YYYY`. Empty when it carries none."""
    head = str(text or "").split("\n")[0]
    parts = [part.strip() for part in head.split("|")]
    if len(parts) < 2:
        return {}
    out = {"name": parts[0]}
    if parts[1]:
        out["court"] = parts[1]
    if len(parts) > 2:
        year = re.search(r"\d{4}", parts[2])
        if year:
            out["year"] = year.group(0)
    return out


def _passage(p):
    return {
        "chunk_id": p.get("chunk_id") or "",
        "ord": p.get("ord"),
        "text": p.get("text") or "",
        "bm25": p.get("bm25"),
        "spans": [s for s in (p.get("spans") or []) if isinstance(s, dict)],
    }


def _from_engine(doc):
    """The engine's results, in its order, as passages the rest of the app already understands."""
    result = doc.get("result") or {}
    stages = [engine.stage_record(raw) for raw in doc.get("stages") or [] if isinstance(raw, dict)]
    passages = []
    for r in result.get("results") or []:
        if not isinstance(r, dict):
            continue
        case = r.get("case") if isinstance(r.get("case"), dict) else {}
        nid = str(case.get("id") or "").strip()
        name = str(case.get("name") or "").strip()
        # The rest of the app keys an authority by its own name (the graph nodes, the citation list); an
        # opaque row id is kept as `cap_id` instead of replacing the name a reader can check.
        if name and (not nid or re.fullmatch(r"[0-9:._-]+", nid)):
            nid = name
        if not nid:
            continue
        found = [p for p in (r.get("passages") or []) if isinstance(p, dict)]
        first = found[0] if found else {}
        head = passage_header(first.get("text"))
        year = case.get("year")
        passages.append(
            {
                "chunk_id": first.get("chunk_id") or "",
                "work_id": nid,
                "case_name": case.get("name") or head.get("name") or nid,
                "court": case.get("court") or head.get("court") or "",
                "date": str(year) if year else (head.get("year") or ""),
                "url": case.get("link") or "",
                "score": r.get("score"),
                "text": first.get("text") or "",
                "rank": r.get("rank"),
                "score_kind": r.get("score_kind"),
                "rrf": r.get("rrf"),
                "bm25": r.get("bm25"),
                "dense": r.get("dense"),
                "cap_id": case.get("cap_id"),
                "provenance": [p.get("source") for p in (r.get("provenance") or []) if isinstance(p, dict) and p.get("source")],
                "passages": [_passage(p) for p in found],
            }
        )
    graph_stage = next((stage for stage in stages if stage.get("name") == "graph"), None)
    if graph_stage is not None and not graph_stage.get("skipped"):
        graph_source = "engine:graph"
    elif graph_stage is not None:
        graph_source = "engine:graph (skipped)"
    else:
        graph_source = "not reported by the engine"
    record = {
        "source": engine.stage_source(stages),
        "stages": stages,
        "graph": {"source": graph_source, "revision": result.get("graph_revision")},
        "engine": {
            "configured": True,
            "ok": True,
            "reason": None,
            "corpus_revision": result.get("corpus_revision"),
            "elapsed_ms": result.get("elapsed_ms"),
        },
    }
    return passages, record


def _fallback_record(source, reason, waking=False):
    """What a run reports when the engine did not supply the passages."""
    block = {"configured": engine.configured(), "ok": False, "reason": reason or "not configured"}
    if waking:
        block["waking"] = True
    return {"source": source, "stages": [], "graph": {"source": "local-citation-edges", "revision": None}, "engine": block}


def last_retrieval():
    """The stage record behind the `search()` call this thread just made, or None."""
    return getattr(_local, "record", None)


def _backup(h, question, k, engine_error, waking):
    """The backup search (live Octo, then the snapshot), recorded as the path this run took. None if neither answers."""
    from app import stats

    for name, fn in (("octo-live", _live), ("octo-snapshot", _snapshot)):
        res = fn(question)
        if res:
            seen, uniq = set(), []  # one best passage per case first, then extras
            for p in res:
                if p["work_id"] not in seen:
                    seen.add(p["work_id"])
                    uniq.append(p)
            record = _fallback_record(name, engine_error, waking)
            _cache_put(h, question, name, uniq, record)
            stats.bump("octo_live" if name == "octo-live" else "octo_snapshot")
            stats.put("octo_last_source", name)
            _local.record = record
            return uniq[:k], name
    return None


def _rrf_fuse(lexical_rows, vector_rows, k=60):
    """Reciprocal Rank Fusion combining lexical exact-citation hits and semantic vector hits."""
    scores = {}
    by_work = {}
    for rank, row in enumerate(lexical_rows or [], start=1):
        wid = str(row.get("work_id") or "").strip()
        if not wid:
            continue
        scores[wid] = scores.get(wid, 0.0) + 1.0 / (k + rank)
        by_work.setdefault(wid, dict(row))
    for rank, row in enumerate(vector_rows or [], start=1):
        wid = str(row.get("work_id") or "").strip()
        if not wid:
            continue
        scores[wid] = scores.get(wid, 0.0) + 1.0 / (k + rank)
        if wid not in by_work:
            by_work[wid] = dict(row)
        else:
            by_work[wid].setdefault("dense", row.get("dense"))
    fused = []
    for wid, rrf in sorted(scores.items(), key=lambda item: item[1], reverse=True):
        entry = dict(by_work[wid])
        entry["rrf"] = round(rrf, 6)
        entry["score"] = round(rrf, 6)
        fused.append(entry)
    return fused


def _qdrant_search(question, jurisdiction_scope=None, limit=24):
    """Optional semantic search against versioned Qdrant collection (`OCTO_QDRANT_URL` + `OCTO_EMBED_URL`)."""
    qdrant_url = (os.environ.get("OCTO_QDRANT_URL") or "").strip().rstrip("/")
    embed_url = (os.environ.get("OCTO_EMBED_URL") or "").strip().rstrip("/")
    collection = (os.environ.get("OCTO_QDRANT_COLLECTION") or "legal_graph_chunks_qwen3_v1").strip()
    model = (os.environ.get("OCTO_EMBED_MODEL") or "qwen3-embedding:0.6b").strip()
    if not qdrant_url or not embed_url:
        return None
    try:
        emb_req = urllib.request.Request(
            f"{embed_url}/api/embed",
            data=json.dumps({"model": model, "input": [question]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        vecs = json.load(urllib.request.urlopen(emb_req, timeout=8)).get("embeddings") or []
        if not vecs:
            return None
        body = {"vector": vecs[0], "limit": limit, "with_payload": True}
        if jurisdiction_scope:
            body["filter"] = {"must": [{"key": "jurisdiction", "match": {"any": list(jurisdiction_scope)}}]}
        s_req = urllib.request.Request(
            f"{qdrant_url}/collections/{collection}/points/search",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        hits = json.load(urllib.request.urlopen(s_req, timeout=8)).get("result") or []
    except Exception:
        return None
    out = []
    seen = set()
    for h in hits:
        p = h.get("payload") or {}
        wid = str(p.get("work_id") or "").strip()
        if not wid or wid in seen:
            continue
        seen.add(wid)
        out.append(
            {
                "chunk_id": p.get("chunk_id") or "",
                "work_id": wid,
                "case_name": p.get("case_name") or wid,
                "court": p.get("court_id") or "",
                "date": (p.get("decided_on") or "")[:10],
                "url": p.get("url") or "",
                "jurisdiction": p.get("jurisdiction"),
                "authority_level": p.get("authority_level"),
                "node_type": p.get("node_type"),
                "char_start": p.get("char_start"),
                "char_end": p.get("char_end"),
                "dense": round(float(h.get("score") or 0.0), 6),
                "score": round(float(h.get("score") or 0.0), 6),
                "text": p.get("body") or "",
            }
        )
    return out


def _octo_hybrid_search(h, question, k, jurisdiction_scope):
    from app import stats

    res = _live_scoped(question, jurisdiction_scope)
    if res is None:
        return None
    stages = [{"name": "bm25", "skipped": False}]
    tv = time.time()
    vec_hits = _qdrant_search(question, jurisdiction_scope)
    has_vec = bool(vec_hits)
    if has_vec:
        res = _rrf_fuse(res, vec_hits)
        stages.append({"name": "vector", "duration_ms": round((time.time() - tv) * 1000, 1), "skipped": False})
    else:
        stages.append({"name": "vector", "skipped": True})
    if not res:
        record = {
            "source": "octo-hybrid",
            "stages": stages,
            "graph": {"source": "octo-truth-edges", "revision": None},
            "engine": {"configured": False, "ok": True, "reason": "always-on octo retrieval mode"},
        }
        _local.record = record
        return [], "octo-hybrid"
    t0 = time.time()
    target_jur = jurisdiction_scope[0] if jurisdiction_scope else None
    reranked = _fleet_rerank(question, res, target_jur=target_jur)
    source = "octo-hybrid+vector" if has_vec else "octo-hybrid"
    if reranked:
        res = reranked
        source += "+rerank"
        stages.append({"name": "rerank", "duration_ms": round((time.time() - t0) * 1000, 1), "skipped": False})
    else:
        stages.append({"name": "rerank", "skipped": True})
    record = {
        "source": source,
        "stages": stages,
        "graph": {"source": "octo-truth-edges", "revision": None},
        "engine": {"configured": False, "ok": True, "reason": "always-on octo retrieval mode"},
    }
    _cache_put(h, question, source, res, record)
    stats.bump("octo_live")
    stats.put("octo_last_source", source)
    _local.record = record
    return res[:k], source


def search(question, k=12, jurisdiction_scope=None):
    """Returns (passages, source). Source: `engine:<stages>` | 'octo-hybrid[+rerank]' | 'octo-live' | 'octo-snapshot' | None."""
    from app import stats

    _local.record = None
    mode = _retrieval_mode()
    scope_key = ",".join(sorted(jurisdiction_scope)) if jurisdiction_scope else ""
    key_input = question.strip().lower() + (f"|{scope_key}" if scope_key else "")
    h = hashlib.sha256(key_input.encode()).hexdigest()[:24]
    stats.bump("octo_searches")
    d = _cache_get(h)
    if d and not _is_primary(d.get("source")) and engine.configured() and engine.awake():
        d = None  # the engine is up now: a cached backup answer must not stand in for the full search
    if d and mode == "octo" and _is_engine(d.get("source")):
        d = None  # explicit octo mode stays on the always-on Octo index
    if d:
        stats.bump("octo_cache_hits")
        source = d["source"] + " (cached)"
        stats.put("octo_last_source", source)
        if d.get("retrieval"):
            record = dict(d["retrieval"])
        elif str(d.get("source") or "").startswith("octo-hybrid"):
            record = {
                "source": d["source"],
                "stages": [],
                "graph": {"source": "octo-truth-edges", "revision": None},
                "engine": {"configured": False, "ok": True, "reason": "always-on octo retrieval mode"},
            }
        else:
            record = dict(_fallback_record(d["source"], "the stage record for this cached retrieval was not saved"))
        record["cached"] = True
        _local.record = record
        return d["passages"][:k], source
    if mode == "octo":
        hybrid = _octo_hybrid_search(h, question, k, jurisdiction_scope)
        if hybrid is not None:
            return hybrid
        quick = _backup(h, question, k, "octo mode fallback", False)
        if quick:
            return quick
        _local.record = _fallback_record(None, "no retrieval path answered", False)
        return [], None
    engine_error, waking = None, False
    auto_warm = os.environ.get("ENGINE_AUTO_WARM", "1") != "0"
    asleep = engine.configured() and engine.sleeping()
    if asleep:
        if auto_warm:
            # A sleeping engine takes a minute or two to load, and the first question used to wait for all of it.
            # Start it loading and answer from the backup search now; with no backup result, fall through and wait.
            engine.warm()
            engine_error, waking = engine.WAKING_REASON, True
            stats.put("octo_last_source", "engine waking")
        else:
            engine_error, waking = "engine asleep (auto-warm disabled)", False
        quick = _backup(h, question, k, engine_error, waking)
        if quick:
            return quick
    if engine.configured() and (auto_warm or not asleep):
        try:
            doc = engine.retrieve(question, k=k)
        except engine.EngineError as failure:
            waking = failure.waking
            engine_error = engine.WAKING_REASON if waking else failure.reason
            stats.put("octo_last_source", "engine waking" if failure.waking else "engine unreachable")
        else:
            passages, record = _from_engine(doc)
            if passages:
                _cache_put(h, question, record["source"], passages, record)
                stats.bump("octo_engine")
                stats.put("octo_last_source", record["source"])
                _local.record = record
                return passages[:k], record["source"]
            engine_error = "the engine returned no authority"
    quick = _backup(h, question, k, engine_error, waking)
    if quick:
        return quick
    _local.record = _fallback_record(None, engine_error or "no retrieval path answered", waking)
    return [], None


def first_chunks(work_ids):
    """County-bearing text per case from the Octo snapshot (sentences mentioning a County in its first passages)."""
    if not SNAP.exists() or not work_ids:
        return {}
    db = sqlite3.connect(SNAP)
    out = {}
    for w in work_ids:
        txt = " ".join(r[0] for r in db.execute("SELECT body FROM p WHERE work_id=? ORDER BY ord", (w,)))
        hits = re.findall(r"[^.|\n]{0,80}\bCounty\b[^.|\n]{0,40}", txt)
        if hits:
            out[w] = " | ".join(hits[:6])
    return out
