"""Multi-jurisdiction detection, hierarchy scoping, and live Octo coverage lookup.

Pure Python with zero extra dependencies. Matches full US state names (never two-letter words like
'in', 'or', 'me', 'ok') plus unambiguous statutory/court markers (`C.R.S.`, `U.S.C.`, `C.F.R.`,
`federal`, `SCOTUS`).
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request

BASE = os.environ.get("OCTO_BASE_URL", "https://octodb.design-bakery.com/api")
WS = os.environ.get("OCTO_WORKSPACE_ID", "76d7577b-2274-42b4-a8dc-1ff1c0efa741")
LOADED_TTL_S = 300.0

# code -> human label
STATE_CODES: dict[str, str] = {
    "us-al": "Alabama",
    "us-ak": "Alaska",
    "us-az": "Arizona",
    "us-ar": "Arkansas",
    "us-ca": "California",
    "us-co": "Colorado",
    "us-ct": "Connecticut",
    "us-de": "Delaware",
    "us-dc": "District of Columbia",
    "us-fl": "Florida",
    "us-ga": "Georgia",
    "us-hi": "Hawaii",
    "us-id": "Idaho",
    "us-il": "Illinois",
    "us-in": "Indiana",
    "us-ia": "Iowa",
    "us-ks": "Kansas",
    "us-ky": "Kentucky",
    "us-la": "Louisiana",
    "us-me": "Maine",
    "us-md": "Maryland",
    "us-ma": "Massachusetts",
    "us-mi": "Michigan",
    "us-mn": "Minnesota",
    "us-ms": "Mississippi",
    "us-mo": "Missouri",
    "us-mt": "Montana",
    "us-ne": "Nebraska",
    "us-nv": "Nevada",
    "us-nh": "New Hampshire",
    "us-nj": "New Jersey",
    "us-nm": "New Mexico",
    "us-ny": "New York",
    "us-nc": "North Carolina",
    "us-nd": "North Dakota",
    "us-oh": "Ohio",
    "us-ok": "Oklahoma",
    "us-or": "Oregon",
    "us-pa": "Pennsylvania",
    "us-ri": "Rhode Island",
    "us-sc": "South Carolina",
    "us-sd": "South Dakota",
    "us-tn": "Tennessee",
    "us-tx": "Texas",
    "us-ut": "Utah",
    "us-vt": "Vermont",
    "us-va": "Virginia",
    "us-wa": "Washington",
    "us-wv": "West Virginia",
    "us-wi": "Wisconsin",
    "us-wy": "Wyoming",
}

STATE_TO_CIRCUIT: dict[str, str] = {
    "us-me": "us-fed-1",
    "us-ma": "us-fed-1",
    "us-nh": "us-fed-1",
    "us-ri": "us-fed-1",
    "us-ct": "us-fed-2",
    "us-ny": "us-fed-2",
    "us-vt": "us-fed-2",
    "us-de": "us-fed-3",
    "us-nj": "us-fed-3",
    "us-pa": "us-fed-3",
    "us-md": "us-fed-4",
    "us-nc": "us-fed-4",
    "us-sc": "us-fed-4",
    "us-va": "us-fed-4",
    "us-wv": "us-fed-4",
    "us-la": "us-fed-5",
    "us-ms": "us-fed-5",
    "us-tx": "us-fed-5",
    "us-ky": "us-fed-6",
    "us-mi": "us-fed-6",
    "us-oh": "us-fed-6",
    "us-tn": "us-fed-6",
    "us-il": "us-fed-7",
    "us-in": "us-fed-7",
    "us-wi": "us-fed-7",
    "us-ar": "us-fed-8",
    "us-ia": "us-fed-8",
    "us-mn": "us-fed-8",
    "us-mo": "us-fed-8",
    "us-ne": "us-fed-8",
    "us-nd": "us-fed-8",
    "us-sd": "us-fed-8",
    "us-ak": "us-fed-9",
    "us-az": "us-fed-9",
    "us-ca": "us-fed-9",
    "us-hi": "us-fed-9",
    "us-id": "us-fed-9",
    "us-mt": "us-fed-9",
    "us-nv": "us-fed-9",
    "us-or": "us-fed-9",
    "us-wa": "us-fed-9",
    "us-co": "us-fed-10",
    "us-ks": "us-fed-10",
    "us-nm": "us-fed-10",
    "us-ok": "us-fed-10",
    "us-ut": "us-fed-10",
    "us-wy": "us-fed-10",
    "us-al": "us-fed-11",
    "us-fl": "us-fed-11",
    "us-ga": "us-fed-11",
    "us-dc": "us-fed-dc",
}

ALL_FEDERAL_CIRCUITS = [f"us-fed-{i}" for i in range(1, 12)] + ["us-fed-dc", "us-fed-cafc"]

# Longest state names first so "West Virginia" matches before "Virginia" and "New York" as a unit.
_STATE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(rf"\b{re.escape(name)}\b", re.I), code) for code, name in sorted(STATE_CODES.items(), key=lambda item: -len(item[1]))
]
_STATE_PATTERNS.append((re.compile(r"\bC\.?\s*R\.?\s*S\.?\b"), "us-co"))
_STATE_PATTERNS.extend(
    [
        (re.compile(r"\bCal\.?\s*(?:Civ|Penal|Bus\.?\s*&\s*Prof|Lab|Gov'?t|Evid)\.?\s*Code\b", re.I), "us-ca"),
        (re.compile(r"\bN\.?\s*Y\.?\s*(?:Penal|Civ|Gen\.?\s*Bus|Lab|Real\s+Prop)\.?\s*Law\b|\bN\.?\s*Y\.?\s*C\.?P\.?L\.?R\.?\b", re.I), "us-ny"),
        (re.compile(r"\bTex\.?\s*(?:Penal|Civ\.?\s*Prac|Prop|Fam|Gov'?t|Bus)\.?\s*Code\b", re.I), "us-tx"),
        (re.compile(r"\bFla\.?\s*Stat\.?(?=\s|$|§|\d)", re.I), "us-fl"),
        (re.compile(r"\bUtah\s+Code\b", re.I), "us-ut"),
        (re.compile(r"\bWyo\.?\s*Stat\.?(?=\s|$|§|\d)", re.I), "us-wy"),
        (re.compile(r"\bN\.?\s*M\.?\s*Stat\.?(?=\s|$|§|\d)", re.I), "us-nm"),
        (re.compile(r"\bKan\.?\s*Stat\.?(?=\s|$|§|\d)", re.I), "us-ks"),
        (re.compile(r"\bOkla\.?\s*Stat\.?(?=\s|$|§|\d)", re.I), "us-ok"),
    ]
)
_FEDERAL_RE = re.compile(
    r"\b(?:federal|u\.s\.c\.?|c\.f\.r\.?|cfr|scotus|u\.s\.\s+supreme\s+court|united\s+states\s+code|atf|ecfr|"
    r"(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|d\.c\.|federal)\s+circuit)\b",
    re.I,
)

# Unambiguous federal-first legal topics: when no state is named or selected, route to Federal
# so Colorado's large historical case archive cannot drown out U.S. Code / eCFR / SCOTUS authority.
_FEDERAL_TOPICS_RE = re.compile(
    r"\b(?:bankruptcy|chapter\s+(?:7|11|13)|automatic\s+stay|copyrights?|fair\s+use|dmca|coppa|fdcpa|"
    r"fair\s+debt\s+collection|fcra|title\s+vii|flsa|fmla|sherman\s+act|antitrust|foia|"
    r"freedom\s+of\s+information|diversity\s+jurisdiction|federal\s+question|habeas\s+corpus|"
    r"section\s+1983|wiretap\s+act|cfaa)\b",
    re.I,
)

# Unambiguous major cities and counties mapped to the 10 covered states.
CITY_COUNTY_HINTS: dict[str, tuple[str, ...]] = {
    "us-co": (
        "colorado springs",
        "fort collins",
        "grand junction",
        "steamboat springs",
        "boulder county",
        "eagle county",
        "mesa county",
        "garfield county",
        "boulder",
        "denver",
        "pueblo",
        "aspen",
        "arapahoe",
        "larimer",
        "broomfield",
        "pitkin",
    ),
    "us-ca": (
        "los angeles",
        "san francisco",
        "san diego",
        "san jose",
        "sacramento",
        "oakland",
        "fresno",
        "long beach",
        "santa monica",
        "beverly hills",
        "alameda county",
        "santa clara",
        "marin county",
    ),
    "us-ny": (
        "new york city",
        "staten island",
        "suffolk county",
        "nassau county",
        "kings county",
        "manhattan",
        "brooklyn",
        "queens",
        "bronx",
        "nyc",
        "buffalo",
        "albany",
        "syracuse",
        "yonkers",
        "westchester",
    ),
    "us-tx": (
        "san antonio",
        "fort worth",
        "harris county",
        "travis county",
        "bexar county",
        "tarrant county",
        "collin county",
        "houston",
        "dallas",
        "austin",
    ),
    "us-fl": (
        "fort lauderdale",
        "st. petersburg",
        "boca raton",
        "palm beach",
        "hillsborough county",
        "duval county",
        "miami-dade",
        "jacksonville",
        "tallahassee",
        "miami",
        "orlando",
        "tampa",
        "broward",
        "pinellas",
    ),
    "us-ut": (
        "salt lake city",
        "salt lake",
        "park city",
        "st. george",
        "utah county",
        "davis county",
        "weber county",
        "provo",
        "ogden",
    ),
    "us-wy": (
        "jackson hole",
        "rock springs",
        "teton county",
        "sheridan county",
        "cheyenne",
        "casper",
        "laramie",
        "gillette",
        "natrona",
    ),
    "us-nm": (
        "albuquerque",
        "santa fe",
        "las cruces",
        "sandoval county",
        "bernalillo",
        "dona ana",
        "doña ana",
    ),
    "us-ks": (
        "overland park",
        "kansas city, ks",
        "johnson county, ks",
        "sedgwick county",
        "shawnee county",
        "wichita",
        "topeka",
        "olathe",
    ),
    "us-ok": (
        "oklahoma city",
        "broken arrow",
        "tulsa county",
        "cleveland county",
        "oklahoma county",
        "tulsa",
        "edmond",
    ),
}

_CITY_COUNTY_PATTERNS: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(rf"\b{re.escape(place)}\b", re.I), code, place) for code, places in CITY_COUNTY_HINTS.items() for place in places
]
_CITY_COUNTY_PATTERNS.sort(key=lambda item: -len(item[2]))

_loaded_cache: dict = {"at": 0.0, "counts": {}}


def scope_for(code: str | None) -> list[str] | None:
    """Return the hierarchical jurisdiction codes to search for a detected jurisdiction."""
    if not code:
        return None
    if code == "us":
        return ["us"] + ALL_FEDERAL_CIRCUITS
    if code.startswith("us-fed-"):
        return [code, "us"]
    circuit = STATE_TO_CIRCUIT.get(code)
    return [code, "us", circuit] if circuit else [code, "us"]


def label_for(code: str | None) -> str:
    if not code:
        return "Federal and loaded state"
    if code == "us":
        return "Federal"
    if code.startswith("us-fed-"):
        return f"Federal ({code.removeprefix('us-fed-').upper()} Circuit)"
    return STATE_CODES.get(code, code)


def _valid_code(code: str | None) -> str | None:
    cleaned = (code or "").strip().lower()
    if not cleaned or cleaned == "auto":
        return None
    if cleaned == "us" or cleaned in STATE_CODES or cleaned in ALL_FEDERAL_CIRCUITS:
        return cleaned
    return None


def detect(question: str) -> dict:
    """Detect an explicit US state, federal reference, city/county hint, or federal-first topic in a question."""
    text = question or ""
    for pat, code in _STATE_PATTERNS:
        if pat.search(text):
            return {"jurisdiction": code, "label": label_for(code), "scope": scope_for(code), "explicit": True}
    if _FEDERAL_RE.search(text):
        return {"jurisdiction": "us", "label": "Federal", "scope": scope_for("us"), "explicit": True}
    for pat, code, place in _CITY_COUNTY_PATTERNS:
        if pat.search(text):
            out = {"jurisdiction": code, "label": label_for(code), "scope": scope_for(code), "explicit": True, "matched_place": place}
            if place.endswith(" county"):
                out["matched_county"] = place.removesuffix(" county").title()
            return out
    if _FEDERAL_TOPICS_RE.search(text):
        return {
            "jurisdiction": "us",
            "label": "Federal",
            "scope": scope_for("us"),
            "explicit": True,
            "inferred_federal": True,
        }
    return {"jurisdiction": None, "label": "Federal and loaded state", "scope": None, "explicit": False}


def resolve(question: str, selected_jurisdiction: str | None = None, selected_county: str | None = None) -> dict:
    """Combine question detection with optional user-selected jurisdiction and county.

    Precedence:
    1. Explicit state / statute prefix / city or county / federal keyword in the question (auto-switch).
    2. Explicit jurisdiction selected by the user in the chooser.
    3. Topic-inferred federal (e.g. bankruptcy, copyright, fair use, COPPA, FDCPA).
    4. Auto (search across all loaded jurisdictions).
    """
    sel_jur = _valid_code(selected_jurisdiction)
    sel_county = " ".join((selected_county or "").strip().split()) or None
    det = detect(question)
    if det.get("explicit") and not det.get("inferred_federal"):
        county = det.get("matched_county") or (sel_county if sel_jur == det.get("jurisdiction") else None)
        return {**det, "source": "question", "county": county}
    if sel_jur:
        return {
            "jurisdiction": sel_jur,
            "label": label_for(sel_jur),
            "scope": scope_for(sel_jur),
            "explicit": True,
            "source": "selected",
            "county": sel_county if sel_jur in STATE_CODES else None,
        }
    if det.get("explicit"):
        return {**det, "source": "inferred_federal", "county": None}
    return {**det, "source": "auto", "county": None}


def _octo_counts() -> dict[str, int]:
    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal")
    if not key or os.environ.get("LLM_MODE") == "fake":
        return {}
    base = os.environ.get("OCTO_BASE_URL", BASE).rstrip("/")
    ws = os.environ.get("OCTO_WORKSPACE_ID", WS)
    sql = "SELECT jurisdiction, count(*) AS cnt FROM legal_graph.work WHERE jurisdiction IS NOT NULL GROUP BY jurisdiction"
    req = urllib.request.Request(
        f"{base}/workspaces/{ws}/query",
        data=json.dumps({"sql": sql}).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "precedent/1"},
        method="POST",
    )
    try:
        rows = json.load(urllib.request.urlopen(req, timeout=5)).get("rows") or []
    except Exception:
        return {}
    return {str(r["jurisdiction"]): int(r["cnt"]) for r in rows if r.get("jurisdiction")}


def loaded_jurisdictions(query_fn=None) -> dict[str, int]:
    """Cached map of jurisdiction code -> work count in Octo Postgres."""
    if query_fn is not None:
        return query_fn()
    now = time.time()
    if _loaded_cache["counts"] and now - _loaded_cache["at"] < LOADED_TTL_S:
        return dict(_loaded_cache["counts"])
    counts = _octo_counts()
    if counts:
        _loaded_cache.update(at=now, counts=counts)
    return dict(counts)


def is_covered(detected: dict, loaded: dict[str, int]) -> bool:
    """False only when the user explicitly asked for a jurisdiction that has zero works loaded."""
    if not detected or not detected.get("explicit") or not loaded:
        return True
    code = detected.get("jurisdiction")
    if not code:
        return True
    return loaded.get(code, 0) > 0


def coverage_summary(loaded: dict[str, int]) -> str:
    """Human-readable summary of jurisdictions currently loaded in Precedent."""
    parts = []
    fed = sum(v for k, v in loaded.items() if k == "us" or k.startswith("us-fed-"))
    if fed:
        parts.append(f"Federal ({fed:,} authorities)")
    states = sorted((label_for(k), v) for k, v in loaded.items() if k in STATE_CODES)
    for name, count in states:
        parts.append(f"{name} ({count:,} authorities)")
    return ", ".join(parts) if parts else "Federal and Colorado"


def coverage_note(detected: dict, loaded: dict[str, int]) -> str:
    """Plain-English refusal message when an explicitly requested state is not loaded yet."""
    target = detected.get("label") or "that jurisdiction"
    have = coverage_summary(loaded)
    return (
        f"**Short answer:** Precedent does not yet have {target} state statutes or court opinions loaded, "
        f"so I cannot answer a {target}-specific legal question from verified sources. "
        f"Right now Precedent covers {have}.\n\n"
        f"### Key authorities\nNone: no {target} state authorities are indexed in this workspace yet.\n\n"
        f"### Caveat\nAsk about any currently covered jurisdiction—or let the owner know if you'd like {target} added next. "
        "Nothing here is legal advice."
    )


def freshness_summary(query_fn=None) -> list[dict]:
    """Return per-source freshness metadata from `legal_graph.sync_state` (best effort, never raises)."""
    if query_fn is not None:
        return query_fn()
    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal")
    if not key or os.environ.get("OCTO_MODE") == "snapshot":
        return []
    req = urllib.request.Request(
        f"{BASE}/workspaces/{WS}/query",
        data=json.dumps(
            {
                "sql": "SELECT source_key, jurisdiction, release_label, record_count, last_synced_at FROM legal_graph.sync_state ORDER BY last_synced_at DESC LIMIT 30",
                "rowLimit": 30,
            }
        ).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": "legal-graph/0.2"},
    )
    try:
        return json.load(urllib.request.urlopen(req, timeout=4)).get("rows") or []
    except Exception:
        return []
