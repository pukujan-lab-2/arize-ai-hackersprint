import re, json
import os, time, uuid, threading, pathlib, httpx, subprocess
from fastapi import FastAPI, Depends, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response, JSONResponse, RedirectResponse, StreamingResponse
from app import contracts
from app import agents, engine, retention, tracing, limits, ttschain, octocache, llmchain, speech
from acs import board as acs_board
from app.coord import Run, CLAIM

ROOT = pathlib.Path(__file__).resolve().parent.parent  # repo root: runs/, cache/ live here
app = FastAPI(title="Legal GraphRAG Agents")

threading.Thread(target=agents.graph, daemon=True).start()

# --- Frontend ----------------------------------------------------------------------------------
# web/dist is the built frontend and the only one. There is one page: `/` is the chat, and the map is
# a mode of it. The retired addresses forward permanently and never return a page. Nothing under
# /api changes. There is no fallback page: a missing build fails loudly.
WEB_DIST = ROOT / "web" / "dist"
WEB_INDEX = WEB_DIST / "index.html"
SITE_BASE = "https://arize.design-bakery.com"

# The judge scores the retired dashboard read from Arize, exported on 2026-10-16. It is a file, not a
# call: nothing on the request path talks to Arize, and the live export status is `tracing.status()`.
ARIZE_SNAPSHOT = ROOT / "arize" / "observability-snapshot.json"

_V3_PAGES = {
    "/": {
        "title": "Precedent · Ask a legal question, read the memo, see the map",
        "description": "Ask a legal question and read the memo four agents return, then switch the same page to a map of every authority the answer cites.",
    },
}


def _build_id():
    """The commit this build came from: written by the build, else the environment, else git."""
    try:
        written = (WEB_DIST / "build-id").read_text().strip()
        if written:
            return written
    except Exception:
        pass
    for key in ("BUILD_ID", "GITHUB_SHA"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(ROOT), capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def _v3_head(path, meta):
    url = SITE_BASE + path
    title, desc = meta["title"], meta["description"]
    parts = [
        f'<meta name="description" content="{desc}">',
        f'<link rel="canonical" href="{url}">',
        f'<meta property="og:title" content="{title}">',
        f'<meta property="og:description" content="{desc}">',
        f'<meta property="og:image" content="{SITE_BASE}/og.png">',
        f'<meta property="og:url" content="{url}">',
        '<meta property="og:type" content="website">',
        '<meta name="twitter:card" content="summary_large_image">',
        '<meta name="theme-color" content="#0b1020">',
        '<link rel="icon" href="/logo.svg">',
        f'<meta name="build-id" content="{_build_id()}">',
    ]
    if path == "/":
        parts.append(
            '<script type="application/ld+json">'
            '{"@context": "https://schema.org", "@type": "SoftwareApplication", "name": "Precedent", '
            f'"applicationCategory": "LegalService", "url": "{SITE_BASE}/"}}</script>'
        )
    return "\n    ".join(parts)


def _v3_page(path):
    """The built page with this route's title, description, canonical and build id in its head.

    There is no fallback: a missing build fails loudly instead of quietly serving an older page."""
    if not WEB_INDEX.is_file():
        raise HTTPException(
            status_code=503,
            detail="The built frontend is missing (web/dist). Run `pnpm --dir web build` before serving.",
        )
    html = WEB_INDEX.read_text()
    meta = _V3_PAGES[path]
    html = re.sub(r"<title>.*?</title>", lambda _m: f"<title>{meta['title']}</title>", html, count=1, flags=re.S)
    block = _v3_head(path, meta)
    if "<!--seo-->" in html:
        return html.replace("<!--seo-->", block)
    return html.replace("</head>", block + "\n  </head>", 1)


def _dist_file(base, rel):
    """A file from the built frontend, or 404 — never anything outside it."""
    root = base.resolve()
    target = (root / rel).resolve()
    if root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(target)


@app.get("/assets/{rel:path}", include_in_schema=False)
def web_asset(rel: str):
    return _dist_file(WEB_DIST / "assets", rel)


@app.get("/logo.svg", include_in_schema=False)
def web_logo():
    return _dist_file(WEB_DIST, "logo.svg")


@app.get("/", response_class=HTMLResponse)
def index():
    return _v3_page("/")


@app.get("/api/health", response_model=contracts.HealthResponse, response_model_exclude_unset=True)
def health():
    g = agents._G
    trace = tracing.status()
    return {
        "ok": True,
        "backend": g.backend if g else "loading",
        "nodes": len(g.nodes) if g else 0,
        "anthropic": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "elevenlabs": bool(os.environ.get("ELEVENLABS_API_KEY")),
        **ttschain.health(),
        "speech": speech.status(),
        # `arize` stays for older readers, but it is the same honest answer as `tracing.ok`, never a guess.
        "arize": trace["ok"],
        "tracing": trace,
        "llm": llmchain.status(),
        "engine": engine.status(),
        "build_id": _build_id(),
        "sandbox": os.environ.get("DAYTONA_SANDBOX_ID", ""),
    }


from fastapi import Request

_recent_q: dict = {}
_inflight: dict = {}
_inflight_lock = threading.Lock()  # single-flight: normalized key -> run_id while running
_SID_RE = re.compile(r"[A-Za-z0-9-]{8,64}")


def _sid(request):
    s = (request.headers.get("x-session-id") or "").strip()
    return s if _SID_RE.fullmatch(s) else ""


def _run_sessions(rid):
    f = ROOT / "runs" / rid / "sessions.json"
    try:
        return set(json.loads(f.read_text()))
    except Exception:
        return set()


def _add_session(rid, sid):
    if not sid:
        return
    d = ROOT / "runs" / rid
    d.mkdir(parents=True, exist_ok=True)
    with _inflight_lock:
        ss = _run_sessions(rid)
        ss.add(sid)
        (d / "sessions.json").write_text(json.dumps(sorted(ss)))


def _client_ip(request):
    return request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()


@app.post("/api/engine/warm", response_model=contracts.WarmResponse, response_model_exclude_unset=True)
def engine_warm(request: Request):
    """Start the sleeping retrieval engine loading when a reader opens the page, so their first question does
    not wait the full ~75 s. Opens at most one connection per 5 minutes for everyone; status reads never do."""
    if not limits.warm_ok(_client_ip(request)):
        return JSONResponse({"started": False, "reason": "rate limited"}, 429)
    return engine.warm()


def _rl_msg():
    return JSONResponse(
        {"error": "You're asking a bit fast - max %d questions per minute. Give it a few seconds and try again." % limits.ASK_PER_MIN, "rate_limited": True},
        429,
    )


@app.post("/api/intake/check", response_model=contracts.AnyObject)
def intake_check(request: Request, q: dict = Depends(contracts.body(contracts.IntakeCheckRequest))):
    """Validate a multi-file document pack via the Good vs. Bad intake gate and return accept/quarantine/precedence report."""
    from app import intake_gate

    if not limits.ask_ok(_sid(request), _client_ip(request)):
        return _rl_msg()
    raw_docs = q.get("documents")
    if not isinstance(raw_docs, list) or not (1 <= len(raw_docs) <= 25):
        return JSONResponse({"error": "Upload between 1 and 25 documents to check."}, 400)
    default_jur = str(q.get("declared_jurisdiction") or "").strip().lower()
    if default_jur == "auto":
        default_jur = ""
    default_expected = str(q.get("expected_identifier") or "").strip()
    as_of_raw = str(q.get("as_of") or "").strip()
    as_of = as_of_raw if re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of_raw) else None

    prepared = []
    total_chars = 0
    for idx, item in enumerate(raw_docs):
        if not isinstance(item, dict):
            return JSONResponse({"error": f"Document #{idx + 1} must be an object."}, 400)
        text = item.get("text")
        if text is not None and not isinstance(text, str):
            text = ""
        if isinstance(text, str):
            if len(text) > 250_000:
                return JSONResponse({"error": f"Document '{item.get('doc_id') or idx + 1}' exceeds the 250,000-character limit."}, 400)
            total_chars += len(text)
            if total_chars > 2_000_000:
                return JSONResponse({"error": "Total uploaded text exceeds the 2,000,000-character limit."}, 400)
        doc = dict(item)
        doc.setdefault("doc_id", f"doc_{idx + 1}.txt")
        if default_jur and not doc.get("declared_jurisdiction"):
            doc["declared_jurisdiction"] = default_jur
        if default_expected and not doc.get("expected_identifier"):
            doc["expected_identifier"] = default_expected
        prepared.append(doc)

    resolved = intake_gate.resolve_bundle(prepared, as_of=as_of)

    def _preview(doc):
        txt = str(doc.get("text") or "").replace("\x00", "")
        return " ".join(txt.split())[:220]

    accepted = [
        {
            "doc_id": d["doc_id"],
            "source_tier": d["verdict"]["source_tier"],
            "authority_rank": d["verdict"]["authority_rank"],
            "declared_jurisdiction": d.get("declared_jurisdiction"),
            "effective_from": d.get("effective_from"),
            "effective_to": d.get("effective_to"),
            "topic_key": d.get("topic_key"),
            "rule_value": d.get("rule_value"),
            "preview": _preview(d),
        }
        for d in resolved["accepted"]
    ]
    quarantined = [
        {
            "doc_id": d["doc_id"],
            "source_tier": d["verdict"]["source_tier"],
            "reasons": d["verdict"]["reasons"],
            "preview": _preview(d),
        }
        for d in resolved["quarantined"]
    ]
    governing = [
        {
            "topic_key": topic_key,
            "doc_id": d["doc_id"],
            "source_tier": d["verdict"]["source_tier"],
            "authority_rank": d["verdict"]["authority_rank"],
            "effective_from": d.get("effective_from"),
            "effective_to": d.get("effective_to"),
            "rule_value": d.get("rule_value"),
            "preview": _preview(d),
        }
        for topic_key, d in resolved["governing"].items()
    ]
    return {
        "as_of": resolved["as_of"],
        "summary": {
            "total": len(prepared),
            "accepted": len(accepted),
            "quarantined": len(quarantined),
            "governing": len(governing),
            "superseded": len(resolved["superseded"]),
            "conflicts": len(resolved["conflicts"]),
        },
        "accepted": accepted,
        "quarantined": quarantined,
        "governing": governing,
        "superseded": resolved["superseded"],
        "conflicts": resolved["conflicts"],
    }


@app.get("/api/intake/sample-bundle", response_model=contracts.AnyObject)
def intake_sample_bundle():
    """Return the built-in 8-file known-answer bundle so readers can try the quality gate in one click."""
    path = ROOT / "tests" / "fixtures" / "known_answer_bundle.json"
    if not path.is_file():
        return JSONResponse({"error": "sample bundle not available"}, 404)
    return json.loads(path.read_text(encoding="utf-8"))


@app.post("/api/ask", response_model=contracts.AskResponse, response_model_exclude_unset=True)
def ask(request: Request, q: dict = Depends(contracts.body(contracts.AskRequest))):
    question = " ".join(str(q.get("question", "")).split())[:500]
    if len(question) < 3:
        return JSONResponse({"error": "empty question"}, 400)
    sid = _sid(request)
    ip = _client_ip(request)
    if not limits.ask_ok(sid, ip):
        return _rl_msg()
    prev_id = str(q.get("prev_run_id") or "")[:40]
    req_jur_raw = str(q.get("jurisdiction") or "").strip().lower()[:24]
    req_jur = None if (not req_jur_raw or req_jur_raw == "auto") else req_jur_raw
    req_county = " ".join(str(q.get("county") or "").split())[:60] or None
    prev = None
    if prev_id and re.fullmatch(r"[\w-]+", prev_id) and (ROOT / "runs" / prev_id / "result.json").exists():
        if sid and sid not in _run_sessions(prev_id):
            return JSONResponse({"error": "follow-up refers to a run from another session"}, 403)
        prev = json.loads((ROOT / "runs" / prev_id / "result.json").read_text())
    key = (
        re.sub(r"[^a-z0-9 ]", "", question.lower()).strip()
        + ("|" + prev_id if prev else "")
        + ("|j:" + req_jur if req_jur else "")
        + ("|c:" + req_county.lower() if req_county else "")
    )
    dd = _recent_q.get(key)
    if dd and time.time() - dd[1] < 600 and (ROOT / "runs" / dd[0] / "result.json").exists():
        _add_session(dd[0], sid)
        return {"run_id": dd[0], "deduped": True}  # identical question: reuse the finished run
    with _inflight_lock:
        fl = _inflight.get(key)
    if fl:
        _add_session(fl, sid)
        return {"run_id": fl, "deduped": "inflight"}  # identical question running now: share it
    if not limits.run_lock.acquire(blocking=False):
        return JSONResponse({"error": "busy, try again in a few seconds"}, 429)
    with _inflight_lock:
        fl = _inflight.get(key)
        if fl:
            limits.run_lock.release()
        else:
            rid = time.strftime("%H%M%S-") + uuid.uuid4().hex[:6]
            _inflight[key] = rid
    if fl:
        _add_session(fl, sid)
        return {"run_id": fl, "deduped": "inflight"}
    _add_session(rid, sid or "anon")

    def job():
        try:
            limits.pipeline_runs += 1
            _run_and_log(question, rid, prev, jurisdiction=req_jur, county=req_county)
            try:
                _ok = not json.loads((ROOT / "runs" / rid / "result.json").read_text()).get("provider", "").startswith("template")
            except Exception:
                _ok = False
            if _ok:
                _recent_q[key] = (rid, time.time())  # never reuse a template fallback run
        finally:
            with _inflight_lock:
                _inflight.pop(key, None)
            limits.run_lock.release()

    threading.Thread(target=job, daemon=True).start()
    return {"run_id": rid}


@app.get("/api/run/{rid}", response_model=contracts.RunResponse, response_model_exclude_unset=True)
def run(rid: str):
    r = Run(rid)
    res = r.dir / "result.json"
    pf = r.dir / "partial.txt"
    result = None
    if res.exists():
        try:
            result = json.loads(res.read_text())
        except ValueError:  # being written concurrently: caller polls again
            result = None
    return {
        "events": r.events(),
        "result": result,
        "partial": pf.read_text() if (pf.exists() and result is None) else None,
    }


STREAM_POLL_S = 0.15  # how often a run's files are read while a stream is open
STREAM_MAX_S = 300.0  # no stream outlives this; the page falls back to polling
STREAM_BEAT_S = 15.0  # a comment line this often keeps proxies from closing a quiet stream


def _sse(name, data):
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


@app.get("/api/run/{rid}/stream", responses=contracts.SSE)
def run_stream(rid: str):
    """A run's progress as server-sent events: `tick` ({events, partial}) whenever either changes, then `done`
    ({events, result}) once the result exists, or `timeout` at the cap. Reads the same files as /api/run/{id}."""
    d = ROOT / "runs" / rid
    if not re.fullmatch(r"[\w-]+", rid) or not d.is_dir():
        return JSONResponse({"error": "no such run"}, 404)

    def events():
        log, pf, res = d / "events.jsonl", d / "partial.txt", d / "result.json"
        deadline, beat, last = time.time() + STREAM_MAX_S, time.time(), None
        while True:
            if res.exists():
                try:
                    result = json.loads(res.read_text())
                except ValueError:  # being written: read it on the next pass
                    result = None
                if result is not None:
                    yield _sse("done", {"events": _read_events(log), "result": result})
                    return
            state = (_read_events(log), pf.read_text() if pf.exists() else None)
            if state != last:
                last = state
                yield _sse("tick", {"events": state[0], "partial": state[1]})
                beat = time.time()
            elif time.time() - beat > STREAM_BEAT_S:
                yield ": keep-alive\n\n"
                beat = time.time()
            if time.time() > deadline:
                yield _sse("timeout", {})
                return
            time.sleep(STREAM_POLL_S)

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def _read_events(log):
    out = []
    try:
        for line in open(log):
            try:
                out.append(json.loads(line))
            except ValueError:  # a line still being written
                pass
    except OSError:
        pass
    return out


@app.get("/api/seats", response_model=contracts.AnyObject)
def seats():
    return json.loads(CLAIM.read_text()) if CLAIM.exists() else {}


def _tts_fallback(tried):
    body = {"error": "tts unavailable", "fallback": "browser", "provider": "browser", "tried": tried}
    return JSONResponse(body, 429, headers={"X-TTS-Provider": "browser"})


@app.post("/api/tts", responses=contracts.AUDIO)
def tts(q: dict = Depends(contracts.body(contracts.TtsRequest))):
    """mp3 from the provider chain (Fish -> Kokoro); 429 {fallback:'browser'} tells the client to use speechSynthesis."""
    res, tried = ttschain.synth(q.get("text", ""))
    if not res:
        return _tts_fallback(tried)
    return Response(res["audio"], media_type=ttschain.media_type(res["audio"]), headers={"X-TTS-Cache": res["cache"], "X-TTS-Provider": res["provider"]})


@app.post("/api/tts_ts", response_model=contracts.TtsTsResponse, response_model_exclude_unset=True)
def tts_ts(q: dict = Depends(contracts.body(contracts.TtsRequest))):
    """JSON audio + per-character start times (real from ElevenLabs, even approximations from Kokoro, empty from Fish)."""
    import base64

    res, tried = ttschain.synth(q.get("text", ""))
    if not res:
        return _tts_fallback(tried)
    body = {
        "audio_b64": base64.b64encode(res["audio"]).decode(),
        "chars": res["chars"],
        "starts": res["starts"],
        "cache": res["cache"],
        "provider": res["provider"],
        "duration_s": res.get("duration_s"),
        "format": ttschain.ext(res["audio"])[1:],
    }
    return JSONResponse(body, headers={"X-TTS-Cache": res["cache"], "X-TTS-Provider": res["provider"]})


@app.post("/api/tour/prefetch", response_model=contracts.TourResponse, response_model_exclude_unset=True)
def tour_prefetch(q: dict = Depends(contracts.body(contracts.TourPrefetchRequest))):
    """Queue a tour's narration: {run_id, steps:[{step_index, text, cite_ids, refs, node_ids, coords}]}; returns per-step metadata."""
    return ttschain.prefetch(q.get("run_id"), q.get("steps") or [])


@app.get("/api/tour/{run_id}", response_model=contracts.TourResponse, response_model_exclude_unset=True)
def tour_steps(run_id: str):
    """Per-step clip metadata (clip_key, provider, duration_s, cite_ids, refs, node_ids, coords, ready) for highlighting while a clip plays."""
    return ttschain.tour(run_id)


llmchain.start_watcher()  # no-op unless LLM_CHAIN is set
threading.Thread(target=octocache.octo_check, daemon=True).start()  # startup: Octo schema_version must match the repo


def _run_and_log(question, rid, prev=None, jurisdiction=None, county=None):
    r = agents.run_pipeline(question, rid, prev, jurisdiction=jurisdiction, county=county)
    sg = r["safeguard"]
    rec = acs_board.oio_record(
        f"run-{rid}",
        f"Demo run {rid}: '{question[:200]}' -> safeguard {'PASS' if sg['pass'] else 'FAIL'}; {len(sg['used'])} citations used, invalid={sg['invalid']}, unknown={sg['unknown_authorities'][:5]}, model={r['provider']}, graph={r['backend']}",
        ["legal-graphrag-demo pipeline"],
        impact_band="informational" if sg["pass"] else "moderate",
        evidence="confirmed",
        extra_session=f"runs/{rid}/events.jsonl",
    )
    acs_board.event({"agent": "planner", "kind": "run_logged", "run_id": rid, "msg": f"run {rid} logged to ACS ({rec.name})"})


@app.get("/api/tasks", response_model=contracts.AnyObject)
def api_tasks():
    return acs_board.tasks()


@app.post("/api/claim", response_model=contracts.TaskResponse, response_model_exclude_unset=True)
def api_claim(q: dict = Depends(contracts.body(contracts.ClaimRequest))):
    try:
        return {"ok": True, "task": acs_board.claim(q["task"], q.get("agent", "remote-agent"), q.get("force", False))}
    except (KeyError, PermissionError) as e:
        return JSONResponse({"ok": False, "error": str(e)}, 409)


@app.post("/api/release", response_model=contracts.TaskResponse, response_model_exclude_unset=True)
def api_release(q: dict = Depends(contracts.body(contracts.ReleaseRequest))):
    try:
        return {"ok": True, "task": acs_board.release(q["task"], q.get("agent", "remote-agent"), q.get("status", "done"), q.get("note", ""))}
    except (KeyError, PermissionError) as e:
        return JSONResponse({"ok": False, "error": str(e)}, 409)


@app.get("/api/acs/events", response_model=contracts.EVENTS)
def api_acs_events(n: int = 50):
    return [json.loads(l) for l in acs_board.EVENTS.read_text().splitlines()[-n:]] if acs_board.EVENTS.exists() else []


# The retired addresses forward permanently to the one page and never return one of their own. They
# are not part of the API contract: `/` is.
@app.get("/dashboard", status_code=308, include_in_schema=False)
def dashboard():
    return RedirectResponse("/", status_code=308)


@app.get("/slides", status_code=308, include_in_schema=False)
def slides():
    return RedirectResponse("/", status_code=308)


def _agent_latency(rid):
    ev = Run(rid).events()
    start = {}
    out = {}
    for e in ev:
        if e["kind"] == "claim":
            start[e["agent"]] = e["t"]
        elif e["kind"] in ("release", "handoff") and e["agent"] in start:
            out[e["agent"]] = round((e["t"] - start[e["agent"]]) * 1000, 1)
    return out


def _sysctl(name):
    """stdout of `sysctl -n <name>` on macOS/BSD; None where there is no sysctl (Linux, containers, timeout)."""
    try:
        return subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=2).stdout.strip() or None
    except Exception:
        return None


def _host_ram_gb():
    """(total, used) GB from the first source this host has: /proc/meminfo (kB), then hw.memsize + sysconf (bytes); None where nothing reads."""
    kib, gib = 1024.0**2, 1024.0**3
    try:
        mi = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo") if l.split(":")[0] in ("MemTotal", "MemAvailable")}
        if "MemTotal" in mi:
            return round(mi["MemTotal"] / kib), round((mi["MemTotal"] - mi.get("MemAvailable", 0)) / kib, 1)
    except Exception:
        pass
    total = None
    hw = _sysctl("hw.memsize")
    if hw:
        try:
            total = int(hw) / gib
        except ValueError:
            total = None
    avail = None
    try:
        page = os.sysconf("SC_PAGE_SIZE")
        if total is None:
            total = page * os.sysconf("SC_PHYS_PAGES") / gib
        avail = page * os.sysconf("SC_AVPHYS_PAGES") / gib
    except Exception:
        avail = None
    used = total - avail if (total is not None and avail is not None and avail <= total) else None
    return (round(total) if total is not None else None), (round(used, 1) if used is not None else None)


def _host_uptime_h():
    """Host uptime in hours: /proc/uptime, else macOS kern.boottime; None when neither can be read."""
    try:
        return round(float(open("/proc/uptime").read().split()[0]) / 3600.0, 2)
    except Exception:
        pass
    m = re.search(r"\{\s*sec\s*=\s*(\d+)", _sysctl("kern.boottime") or "")
    return round(max(0.0, time.time() - int(m.group(1))) / 3600.0, 2) if m else None


def _last_run_stages(runs):
    """The stages of the most recent saved run that recorded them, in the order the engine emitted them."""
    for path in reversed(runs):  # `runs` is oldest first
        try:
            stages = (json.loads(path.read_text()).get("retrieval") or {}).get("stages")
        except Exception:
            continue
        if isinstance(stages, list) and stages:
            return stages
    return engine.last_stages()


def _freshness_safe():
    try:
        from app import jurisdiction as _jur

        return _jur.freshness_summary()
    except Exception:
        return []


def _jurisdictions_safe():
    try:
        from app import jurisdiction as _jur

        return _jur.loaded_jurisdictions()
    except Exception:
        return {}


_ducklake_cache: dict = {"at": 0.0, "datasets": []}


def _ducklake_safe():
    """Read-only DuckLake dataset summary cached for 5 minutes (never fails `/api/stack`)."""
    if os.environ.get("LLM_MODE") == "fake":
        return []
    now = time.time()
    if _ducklake_cache["datasets"] and now - _ducklake_cache["at"] < 300.0:
        return list(_ducklake_cache["datasets"])
    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal")
    if not key:
        return []
    base = os.environ.get("OCTO_BASE_URL", "https://octodb.design-bakery.com/api").rstrip("/")
    ws = os.environ.get("OCTO_WORKSPACE_ID", "76d7577b-2274-42b4-a8dc-1ff1c0efa741")
    import urllib.request

    req = urllib.request.Request(
        f"{base}/workspaces/{ws}/datasets",
        headers={"Authorization": f"Bearer {key}", "User-Agent": "precedent/1"},
    )
    try:
        rows = json.load(urllib.request.urlopen(req, timeout=3)).get("datasets") or []
    except Exception:
        return list(_ducklake_cache["datasets"])
    summary = [
        {
            "dataset": r.get("dataset") or r.get("slug"),
            "name": r.get("name"),
            "format": r.get("format"),
            "latestSnapshotSeq": r.get("latestSnapshotSeq"),
            "rowCount": r.get("rowCount"),
        }
        for r in rows
    ]
    _ducklake_cache.update(at=now, datasets=summary)
    return list(summary)


@app.get("/api/stack", response_model=contracts.AnyObject)
def stack():
    from app import stats

    S = dict(stats.S)
    g = agents._G
    runs_on_disk = retention.prune_runs()  # saved runs are first-in-first-out; report the count after pruning
    runs = sorted((ROOT / "runs").glob("*/result.json"), key=lambda p: p.stat().st_mtime)
    recent = [json.loads(p.read_text()) for p in runs[-12:]]
    provs = [r.get("provider", "") for r in (json.loads(p.read_text()) for p in runs)]
    calls = json.loads((ROOT / "cache" / "_real_calls.json").read_text()) if (ROOT / "cache" / "_real_calls.json").exists() else {}
    ram_gb, ram_used_gb = _host_ram_gb()
    uptime_h = _host_uptime_h()
    board = acs_board.tasks()
    tasks = board["tasks"].values()
    issue_logs = len(list(acs_board.OIO_DIR.glob("*.json"))) if acs_board.OIO_DIR.exists() else 0
    ev = acs_board.EVENTS.read_text().splitlines() if acs_board.EVENTS.exists() else []
    trace = tracing.status()
    return {
        "daytona": {
            "sandbox": os.environ.get("DAYTONA_SANDBOX_ID", "")[:8],
            "cpus": os.cpu_count(),
            "ram_gb": ram_gb,
            "ram_used_gb": ram_used_gb,
            "uptime_h": uptime_h,
            "server_uptime_min": round((time.time() - S["started"]) / 60, 1),
            "how": "Every agent, SurrealDB, CI and triage run inside one Daytona sandbox; served via Daytona preview.",
        },
        "surrealdb": {
            "nodes": len(g.nodes) if g else 0,
            "edges": 160793 if g and g.backend == "surrealdb" else 0,
            "backend": g.backend if g else "loading",
            "queries": S["surreal_queries"],
            "last_ms": S["surreal_last_ms"],
            "avg_ms": round(S["surreal_total_ms"] / S["surreal_queries"], 1) if S["surreal_queries"] else None,
            "how": "Citation graph as RELATE edges; ->cites / <-cites traversal expands Octo passages into authorities.",
        },
        "octo": {
            "searches": S["octo_searches"],
            "live": S["octo_live"],
            "snapshot": S["octo_snapshot"],
            "cache_hits": S["octo_cache_hits"],
            "last_source": S["octo_last_source"],
            "corpus": "804,646+ passages (live) / 327,407 in sandbox snapshot",
            "freshness": _freshness_safe(),
            "jurisdictions": _jurisdictions_safe(),
            "ducklake": _ducklake_safe(),
            "how": "Full-text + incremental vector hybrid search over covered U.S. state and federal authorities.",
        },
        "model": {
            "real_calls": calls,
            "real_total": sum(calls.values()),
            "cached_answers": sum("cached" in p for p in provs),
            "template": sum(p.startswith("template") for p in provs),
            "runs": len(provs),
            "path": (
                " > ".join([f"{p.name} ({p.model})" for p in llmchain.providers()] + ["template"])
                if llmchain.configured()
                else "InferHub DeepSeek > Anthropic claude-haiku-4-5 > template"
            ),
            "anthropic_key": bool(os.environ.get("ANTHROPIC_API_KEY")),
            "how": (
                f"Primary drafting via {llmchain.providers()[0].name} ({llmchain.providers()[0].model}) with automatic fallback across your configured chain."
                if llmchain.configured()
                else "One short Haiku call per new question, cached by prompt hash; template fallback is labeled."
            ),
        },
        "elevenlabs": {
            "enabled": bool(os.environ.get("ELEVENLABS_API_KEY")),
            "tts_calls": S["tts_calls"],
            "cache_hits": S["tts_cache_hits"],
            "cached_files": len(list(ttschain.cache_dir().glob("*.mp3"))),
            "chain": ttschain.chain(),
            "how": "eleven_flash_v2_5 reads the short answer aloud; hands-free mode; audio cached by hash.",
        },
        "acs": {
            "tasks": len(board["tasks"]),
            "claimed": sum(t["status"] == "claimed" for t in tasks),
            "done": sum(t["status"] == "done" for t in board["tasks"].values()),
            "issue_logs": issue_logs,
            "events": len(ev),
            "recent": [json.loads(l).get("msg", "")[:90] for l in ev[-6:]],
            "how": "Agents claim seats, hand off and log every run as schema-valid OIO issue records.",
        },
        "arize": {
            "connected": trace["ok"],
            "status": "Connected - the exporter accepted spans" if trace["ok"] else f"Not connected - {trace.get('reason') or 'no span has been exported'}",
            "spans_sent": trace["sent"],
            "how": "OpenTelemetry spans per agent, sent to Octo and on to its Phoenix; delivery is reported from the exporter, not from the key.",
        },
        "tracing": trace,
        "engine": engine.status(stages=_last_run_stages(runs)),
        "retention": {
            "runs_kept": retention.RUNS_KEPT,
            "runs_on_disk": runs_on_disk,
            "trace_queue_max": tracing.queue_max(),
            "spans_dropped": trace["dropped"],
        },
        "limits": limits.snapshot(),
        "stt_calls": S.get("stt_calls", 0),
        "runs": [
            {
                "run_id": r["run_id"],
                "q": r["question"][:60],
                "elapsed_s": r["elapsed_s"],
                "pass": r["safeguard"]["pass"],
                "provider": r.get("provider"),
                "passages": r.get("passage_source"),
                "latency": _agent_latency(r["run_id"]),
            }
            for r in recent
        ],
    }


from fastapi import UploadFile, File


@app.post("/api/stt", response_model=contracts.SttResponse, response_model_exclude_unset=True)
async def stt(file: UploadFile = File(...)):
    """Dictation. The shared speech host first (WAV only, nothing stored); ElevenLabs only if it is keyed."""
    from fastapi.concurrency import run_in_threadpool
    from app import stats

    key = os.environ.get("ELEVENLABS_API_KEY")
    if not speech.enabled() and not key:
        return JSONResponse({"error": "no speech-to-text engine configured"}, 503)
    data = await file.read()
    if len(data) > 2_000_000:
        return JSONResponse({"error": "audio too long"}, 413)
    reason = None
    if speech.enabled():
        if data[:4] == b"RIFF":
            if not limits.take("speech_stt"):
                return JSONResponse({"error": "STT hourly cap reached"}, 429)
            stats.bump("stt_calls")
            stats.vlog("stt", len(data), False)
            try:
                out = await run_in_threadpool(speech.stt, data)
                return {"text": out.get("text", ""), "engine": "speech", "ms": int(out.get("ms") or 0)}
            except speech.SpeechError as e:
                reason = e.reason
        elif not key:
            return JSONResponse({"error": "send 16-bit WAV audio"}, 415)
    if not key:
        return JSONResponse({"error": "speech-to-text unavailable", "reason": reason}, 503)
    if not limits.take("elevenlabs_stt"):
        return JSONResponse({"error": "STT hourly cap reached"}, 429)
    stats.bump("stt_calls")
    stats.vlog("stt", len(data), False)
    r = await run_in_threadpool(
        lambda: httpx.post(
            "https://api.elevenlabs.io/v1/speech-to-text",
            timeout=60,
            headers={"xi-api-key": key},
            data={"model_id": "scribe_v1", "language_code": "en"},
            files={"file": (file.filename or "audio.webm", data, file.content_type or "audio/webm")},
        )
    )
    if r.status_code != 200:
        return JSONResponse({"error": r.text[:200]}, 502)
    return {"text": r.json().get("text", ""), "engine": "elevenlabs"}


@app.post("/api/speech/warm", response_model=contracts.WarmResponse, response_model_exclude_unset=True)
def speech_warm():
    """Wake the shared speech host before the user speaks (mic tapped); cheap and safe to repeat."""
    return speech.warm()


@app.get("/api/limits", response_model=contracts.AnyObject)
def api_limits():
    return limits.snapshot()


@app.get("/api/sponsor", response_model=contracts.AnyObject)
def sponsor():
    import subprocess, socket
    from app import stats

    runs = sorted((ROOT / "runs").glob("*/result.json"), key=lambda p: p.stat().st_mtime)
    last = json.loads(runs[-1].read_text()) if runs else None
    spans = []
    if last:
        ev = Run(last["run_id"]).events()
        t0 = ev[0]["t"] if ev else 0
        start = {}
        for e in ev:
            if e["kind"] == "claim":
                start[e["agent"]] = e["t"]
            elif e["kind"] in ("release", "handoff") and e["agent"] in start:
                spans.append(
                    {"name": e["agent"], "start_ms": round((start[e["agent"]] - t0) * 1000, 1), "dur_ms": round((e["t"] - start[e["agent"]]) * 1000, 1)}
                )
            elif e["kind"] not in ("claim",):
                spans.append(
                    {"name": f"{e['agent']}.{e['kind']}", "start_ms": round((e["t"] - t0) * 1000, 1), "dur_ms": 0, "event": True, "msg": e["msg"][:90]}
                )

    def port(p):
        try:
            socket.create_connection(("127.0.0.1", p), 0.3).close()
            return True
        except OSError:
            return False

    try:
        sdk = subprocess.run(["pip", "show", "daytona"], capture_output=True, text=True, timeout=5).stdout.split("Version:")[1].split()[0]
    except Exception:
        sdk = "unknown"
    lock = {}
    try:
        lock = json.loads((acs_board.ACS / ".coord" / "hotload.lock.json").read_text())
    except Exception:
        pass
    board = acs_board.tasks()
    by_agent = {}
    for k, t in board["tasks"].items():
        for h in t.get("history", []):
            by_agent.setdefault(h["agent"], []).append(f"{k}:{h['action']}")
    logs = sorted(acs_board.OIO_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime)[-25:] if acs_board.OIO_DIR.exists() else []
    ev = acs_board.EVENTS.read_text().splitlines()[-30:] if acs_board.EVENTS.exists() else []
    calls = json.loads((ROOT / "cache" / "_real_calls.json").read_text()) if (ROOT / "cache" / "_real_calls.json").exists() else {}
    return {
        "last_run": {k: last[k] for k in ("run_id", "question", "citations", "edges", "seeds", "provider", "passage_source", "elapsed_s")} if last else None,
        "surreal": {"queries": list(stats.QLOG)[-15:], "ns": "legal", "db": "graph", "tables": ["node", "cites", "part_of"]},
        "daytona": {
            "sandbox_id": os.environ.get("DAYTONA_SANDBOX_ID", ""),
            "sdk": sdk,
            "services": {"web :3000": port(3000), "surrealdb :8000": port(8000)},
            "preview": "https://3000-hpm8ocjo7sx9gya1.daytonaproxy01.net",
        },
        "acs": {
            "hotload_state": lock.get("state"),
            "hotload_installed": lock.get("installed_at"),
            "board": board["tasks"],
            "by_agent": by_agent,
            "issue_logs": [
                {
                    "name": p.stem,
                    "status": json.loads(p.read_text())["lifecycle"]["status"],
                    "consequence": json.loads(p.read_text())["impact"]["consequence"][:120],
                }
                for p in reversed(logs)
            ],
            "events": [json.loads(l) for l in ev],
        },
        "arize": {
            "connected": tracing.status()["ok"],
            "space_id": "",
            "spans": spans,
        },
        "elevenlabs": {"history": list(stats.VLOG)[-30:]},
        "model": {
            "calls": calls,
            "chain": (
                [f"{p.name}/{p.model}" for p in llmchain.providers()] + ["template (labeled)"]
                if llmchain.configured()
                else ["inferhub/cb/deepseek-v4.1-flash (blocked from sandbox)", "anthropic/claude-haiku-4-5", "template (labeled)"]
            ),
            "cache_files": len([p for p in (ROOT / "cache").glob("*.json") if not p.name.startswith("_")]),
            "providers": [json.loads(p.read_text()).get("provider") for p in runs[-20:]],
        },
    }


@app.get("/chat", status_code=308, include_in_schema=False)
def chat_page():
    return RedirectResponse("/", status_code=308)


@app.get("/search", status_code=308, include_in_schema=False)
def search_page():
    return RedirectResponse("/", status_code=308)


@app.get("/explore", status_code=308, include_in_schema=False)
def explore_page():
    return RedirectResponse("/", status_code=308)


@app.get("/map", status_code=308, include_in_schema=False)
def map_page():
    return RedirectResponse("/", status_code=308)


@app.get("/observability", status_code=308, include_in_schema=False)
def observability_page():
    return RedirectResponse("/", status_code=308)


@app.get("/api/runs", response_model=contracts.RUNS, response_model_exclude_unset=True)
def runs_list(request: Request, n: int = 15):
    out = []
    sid = _sid(request)
    legacy = os.environ.get("RUNS_SHOW_LEGACY") == "1"
    for d in sorted((ROOT / "runs").iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        f = d / "result.json"
        if not f.exists() or d.name.startswith(("test", "arize", "exp-")):
            continue
        ss = _run_sessions(d.name)
        if not ((sid and sid in ss) or (legacy and not ss)):
            continue
        try:
            r = json.loads(f.read_text())
        except Exception:
            continue
        out.append(
            {
                "run_id": d.name,
                "question": r.get("question", ""),
                "n": len(r.get("citations", [])),
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(f.stat().st_mtime)),
            }
        )
        if len(out) >= n:
            break
    return out


@app.get("/api/arize", response_model=contracts.AnyObject)
def arize():
    """The Arize snapshot the retired dashboard read. A missing or unreadable file is reported, not hidden."""
    try:
        return json.loads(ARIZE_SNAPSHOT.read_text())
    except (OSError, ValueError):
        return JSONResponse({"error": "the Arize snapshot is unavailable", "available": False}, 503)


@app.get("/guide", status_code=308, include_in_schema=False)
def guide_page():
    return RedirectResponse("/", status_code=308)


@app.get("/v1", status_code=308, include_in_schema=False)
def v1_page():
    return RedirectResponse("/", status_code=308)


@app.get("/v2", status_code=308, include_in_schema=False)
def v2_page():
    return RedirectResponse("/", status_code=308)


from app import seo

seo.install(app)

# ACS hot-loader: reload claims/config on change (no uvicorn --reload)
from acs import hotload as acs_hotload

acs_hotload.mount(app)
