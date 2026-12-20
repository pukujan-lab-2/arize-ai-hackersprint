"""Official FOLIO legal concept taxonomy loader for Octo `legal_graph`.

Downloads `alea-institute/FOLIO` (`FOLIO.owl`, Apache/CC open legal ontology with 18,000+ concepts),
stores concept classes into `legal_graph.folio_concept`, and deterministically tags matching works
in `legal_graph.concept_tag` across Precedent's core domains.

Usage:
  python tools/ingest_folio.py --dry-run
  python tools/ingest_folio.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

DEFAULT_OCTO_BASE = "https://octodb.design-bakery.com/api"
DEFAULT_WS = "76d7577b-2274-42b4-a8dc-1ff1c0efa741"
FOLIO_OWL_URL = "https://raw.githubusercontent.com/alea-institute/FOLIO/main/FOLIO.owl"

_DOMAIN_PATTERNS: list[tuple[str, str]] = [
    ("firearms", r"\b(?:firearm|handgun|gun|weapon|nfa|ammunition|rifle)\b"),
    ("search_and_seizure", r"\b(?:search|seizure|warrant|fourth amendment|probable cause)\b"),
    ("homestead", r"\b(?:homestead|mineral estate|execution and attachment)\b"),
    ("water_rights", r"\b(?:water|appropriat|ditch|riparian|stream|groundwater)\b"),
    ("civil_rights", r"\b(?:civil rights|1983|constitutional|equal protection|due process)\b"),
    ("employment_wage", r"\b(?:overtime|flsa|541|wage|employer|employee)\b"),
    ("debt_collection", r"\b(?:debt collect|fair debt|1006|creditor|collection)\b"),
    ("federal_jurisdiction", r"\b(?:federal question|diversity jurisdiction|1331|1332|removal)\b"),
]

_RDF_ABOUT = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about"
_RDFS_LABEL = "{http://www.w3.org/2000/01/rdf-schema#}label"
_SKOS_DEF = "{http://www.w3.org/2004/02/skos/core#}definition"
_OWL_CLASS = "{http://www.w3.org/2002/07/owl#}Class"


def parse_folio_owl(owl_text: str, limit: int = 0) -> list[dict]:
    """Extract `(concept_iri, label, definition)` rows from official FOLIO OWL XML."""
    root = ET.fromstring(owl_text)
    concepts: list[dict] = []
    seen: set[str] = set()
    for elem in root.iter(_OWL_CLASS):
        iri = (elem.attrib.get(_RDF_ABOUT) or "").strip()
        if not iri or iri in seen:
            continue
        label_el = elem.find(_RDFS_LABEL)
        label = (label_el.text or "").strip() if label_el is not None else ""
        if not label:
            continue
        def_el = elem.find(_SKOS_DEF)
        definition = " ".join((def_el.text or "").split())[:600] if def_el is not None else ""
        seen.add(iri)
        concepts.append({"concept_iri": iri, "label": label[:240], "definition": definition})
        if limit > 0 and len(concepts) >= limit:
            break
    return concepts


def _octo_sql(base: str, ws: str, key: str, sql: str, params=None, timeout: int = 60) -> dict:
    body: dict = {"sql": sql, "rowLimit": 2000}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        f"{base.rstrip('/')}/workspaces/{ws}/query",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "precedent-folio-ingest/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Octo SQL HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}") from e


def write_folio(concepts: list[dict], base: str, ws: str, key: str, batch_size: int = 250) -> tuple[int, int]:
    _octo_sql(
        base,
        ws,
        key,
        """
        CREATE TABLE IF NOT EXISTS legal_graph.folio_concept (
            concept_iri TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            definition TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """,
    )
    saved = 0
    for i in range(0, len(concepts), batch_size):
        chunk = concepts[i : i + batch_size]
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.folio_concept (concept_iri, label, definition, updated_at)
            SELECT item->>'concept_iri', item->>'label', NULLIF(item->>'definition', ''), now()
            FROM jsonb_array_elements($1::jsonb) AS item
            ON CONFLICT (concept_iri) DO UPDATE SET
              label = EXCLUDED.label,
              definition = EXCLUDED.definition,
              updated_at = now()
            """,
            [json.dumps(chunk)],
        )
        saved += len(chunk)

    # Deterministically tag matching works using FOLIO concepts across Precedent's core domains.
    tagged = 0
    for domain, regex in _DOMAIN_PATTERNS:
        match_rows = [c for c in concepts if re.search(regex, c["label"], re.I)]
        if not match_rows:
            continue
        canonical = match_rows[0]
        res = _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.concept_tag (work_id, concept_iri, label, source, confidence)
            SELECT w.work_id, $1, $2, 'folio', 0.9
            FROM legal_graph.work w
            WHERE (w.case_name ~* $3 OR w.work_id ~* $3)
            ON CONFLICT (work_id, concept_iri) DO NOTHING
            RETURNING work_id
            """,
            [canonical["concept_iri"], f"{domain}: {canonical['label']}", regex],
        )
        tagged += len(res.get("rows") or [])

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
        VALUES ('folio:taxonomy', 'us', 'alea-institute/FOLIO', $1, now())
        ON CONFLICT (source_key) DO UPDATE SET
          record_count = EXCLUDED.record_count,
          last_synced_at = now()
        """,
        [saved],
    )
    return saved, tagged


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--limit", type=int, default=0, help="optional cap on ontology classes")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    print(f"fetching {FOLIO_OWL_URL} ...", flush=True)
    req = urllib.request.Request(FOLIO_OWL_URL, headers={"User-Agent": "precedent-folio-ingest/1.0"})
    owl_text = urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")
    concepts = parse_folio_owl(owl_text, args.limit)
    print(f"parsed {len(concepts)} FOLIO legal concepts")
    if args.dry_run:
        for c in concepts[:8]:
            print(f"  {c['label']} | {c['concept_iri']}")
        return 0

    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if not key:
        print("OCTO_API_KEY is required for --apply", file=sys.stderr)
        return 2
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_OCTO_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)
    saved, tagged = write_folio(concepts, base, ws, key)
    print(f"stored {saved} FOLIO concepts and added {tagged} work concept tags in Octo legal_graph")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
