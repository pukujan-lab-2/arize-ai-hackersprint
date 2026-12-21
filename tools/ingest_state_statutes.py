"""Official keyless 2025/2026 written state statute loader for Precedent (`legal_graph`).

Loads high-demand active statutory sections from official state legislature sources (zero API keys,
stdlib only):
  - Oklahoma (`us-ok`): Oklahoma State Courts Network (`oscn.net`)
  - Florida (`us-fl`): Online Sunshine Florida Statutes (`leg.state.fl.us`)
  - Utah (`us-ut`): Utah State Legislature XML (`le.utah.gov`)
  - Kansas (`us-ks`): Kansas Office of Revisor of Statutes (`ksrevisor.org`)
  - California (`us-ca`): California Legislature bulk archive (`downloads.leginfo.legislature.ca.gov`)
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import html as _html
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

DEFAULT_OCTO_BASE = "https://octodb.design-bakery.com/api"
DEFAULT_WS = "76d7577b-2274-42b4-a8dc-1ff1c0efa741"
UA = "Mozilla/5.0 precedent-statutes/1.0"

_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)[^>]*>.*?</(?:script|style)>", re.I | re.S)
_BREAK_TAG_RE = re.compile(r"</?(?:p|div|br|h[1-6]|li|tr|section|article)\b[^>]*>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_CHUNK_SIZE = 950
_MAX_CHUNKS = 8


def html_to_text(raw_html: str) -> str:
    """Convert statutory HTML to clean paragraph-separated plain text."""
    cleaned = _SCRIPT_STYLE_RE.sub(" ", raw_html or "")
    cleaned = _BREAK_TAG_RE.sub("\n\n", cleaned)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = _html.unescape(cleaned).replace("\xa0", " ").replace("\u2003", " ")
    paras = [_WS_RE.sub(" ", p).strip() for p in re.split(r"\n{2,}", cleaned)]
    return "\n\n".join(p for p in paras if p)


def _fetch_bytes(url: str, timeout: int = 20, retries: int = 2) -> bytes:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
    raise last_err  # type: ignore[misc]


def _fetch_text(url: str, encoding: str = "utf-8", timeout: int = 20) -> str:
    return _fetch_bytes(url, timeout=timeout).decode(encoding, "replace")


def chunk_statute(
    citation: str,
    title: str,
    state_label: str,
    year: str,
    body_text: str,
    expr_id: str,
    chunk_size: int = _CHUNK_SIZE,
    max_chunks: int = _MAX_CHUNKS,
) -> list[dict]:
    """Split a statutory section into header-prefixed chunks starting at `ord = 0`."""
    raw = (body_text or "").strip()
    if len(raw) < 60:
        return []
    header = f"{citation} | {title} | {state_label} Statutes ({year})\n"
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", raw) if p.strip()]
    if not paragraphs:
        return []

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


def make_statute_record(
    work_id: str,
    title: str,
    jur_code: str,
    state_label: str,
    year: str,
    url: str,
    body_text: str,
    source_name: str,
) -> dict | None:
    """Build a normalized `legal_graph` statute bundle ready for Octo upsert."""
    clean_body = (body_text or "").strip()
    if len(clean_body) < 80:
        return None
    short_title = _WS_RE.sub(" ", title or work_id).strip()[:200]
    slug = re.sub(r"[^a-z0-9]+", "-", work_id.lower()).strip("-")[:80]
    expr_id = f"stat:{jur_code}:{slug}:{year}"
    chunks = chunk_statute(work_id, short_title, state_label, year, clean_body, expr_id)
    if not chunks:
        return None
    return {
        "work_id": work_id[:200],
        "expr_id": expr_id,
        "case_name": short_title,
        "court_id": f"{state_label} Legislature ({year})",
        "decided_on": f"{year}-01-01" if re.fullmatch(r"\d{4}", year) else _dt.datetime.now(_dt.timezone.utc).date().isoformat(),
        "jurisdiction": jur_code,
        "authority_level": "statute",
        "citation_canonical": work_id[:200],
        "ext_ids": {"source": source_name, "html": url, "year": year},
        "content_sha256": hashlib.sha256(clean_body.encode("utf-8", "replace")).hexdigest(),
        "text_ref": url,
        "chunks": chunks,
    }


# --- Oklahoma (`oscn.net`) -----------------------------------------------------------------------


def parse_ok_index_links(index_html: str) -> list[tuple[str, str, str]]:
    """Return `(sec_num, title, cite_url)` entries from an OSCN Title index HTML page."""
    out: list[tuple[str, str, str]] = []
    for href, raw_label in re.findall(r'<a[^>]+href="(DeliverDocument\.asp\?CiteID=\d+)"[^>]*>([^<]{3,180})', index_html, re.I):
        label = _WS_RE.sub(" ", _html.unescape(raw_label)).strip()
        if "repealed" in label.lower():
            continue
        m = re.search(r"§?\s*([0-9]+(?:\.[0-9]+)?[A-Za-z]?)\.\s*(.+)", label)
        if not m:
            continue
        sec, title = m.group(1), m.group(2).strip(" -–—.")
        out.append((sec, title, f"https://www.oscn.net/applications/oscn/{href}"))
    return out


def fetch_oklahoma_statutes(year: str = "2025") -> list[dict]:
    titles = [
        ("31", "STOKST31", 25, None),  # Homestead and Exemptions
        ("41", "STOKST41", 40, None),  # Landlord and Tenant
        ("21", "STOKST21", 15, re.compile(r"firearm|handgun|concealed|self-defense|carry|weapon", re.I)),
        ("63", "STOKST63", 15, re.compile(r"marijuana|cannabis|medical marijuana", re.I)),
    ]
    records: list[dict] = []
    for tnum, ftdb, cap, kw in titles:
        idx_url = f"https://www.oscn.net/applications/oscn/Index.asp?ftdb={ftdb}&level=1"
        try:
            idx_html = _fetch_bytes(idx_url, timeout=20).decode("cp1252", "replace")
        except Exception as exc:
            print(f"WARN: OK title {tnum} index failed: {exc}", file=sys.stderr, flush=True)
            continue
        links = parse_ok_index_links(idx_html)
        if kw is not None:
            links = [item for item in links if kw.search(item[1])]
        for sec, title, sec_url in links[:cap]:
            try:
                sec_html = _fetch_bytes(sec_url, timeout=20).decode("cp1252", "replace")
            except Exception:
                continue
            plain = html_to_text(sec_html)
            # Trim OSCN navigation boilerplate before the main document marker if present.
            for marker in ("Previous Section", "Found Document:"):
                at = plain.find(marker)
                if at >= 0:
                    plain = plain[at + len(marker) :].strip()
            for tail in ("Citationizer", "Previous Section", "Back to Top"):
                at = plain.find(tail)
                if at > 150:
                    plain = plain[:at].strip()
            rec = make_statute_record(f"{tnum} O.S. § {sec}", title, "us-ok", "Oklahoma", year, sec_url, plain, "ok-oscn")
            if rec:
                records.append(rec)
            time.sleep(0.15)
    return records


# --- Florida (`leg.state.fl.us`) -----------------------------------------------------------------


def parse_florida_chapter_html(chapter_html: str, chapter: str, url: str, year: str = "2025", max_sections: int = 35) -> list[dict]:
    """Parse an Online Sunshine full-chapter HTML page into individual `Fla. Stat. § X.Y` records."""
    plain = html_to_text(chapter_html)
    pat = re.compile(rf"(?:^|\n\n)({re.escape(chapter)}\.\d{{2,4}}[A-Za-z]?)\s+([A-Z][^\n]{{3,140}}?)(?:\.—|--|\n\n)")
    matches = list(pat.finditer(plain))
    records: list[dict] = []
    seen: set[str] = set()
    for i, m in enumerate(matches):
        sec_num = m.group(1)
        if sec_num in seen:
            continue
        title = m.group(2).strip(" .—-")
        if "repealed" in title.lower():
            continue
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(plain)
        body = plain[start:end].strip()
        if len(body) < 120:
            continue
        seen.add(sec_num)
        sec_url = f"https://www.leg.state.fl.us/statutes/index.cfm?App_mode=Display_Statute&Search_String=&URL={int(chapter) // 100 * 100:04d}-{int(chapter) // 100 * 100 + 99:04d}/{int(chapter):04d}/Sections/{int(chapter):04d}.{sec_num.split('.', 1)[1]}.html"
        rec = make_statute_record(f"Fla. Stat. § {sec_num}", title, "us-fl", "Florida", year, sec_url or url, body, "fl-statutes")
        if rec:
            records.append(rec)
        if len(records) >= max_sections:
            break
    return records


def fetch_florida_statutes(year: str = "2025") -> list[dict]:
    chapters = [
        ("0000-0099", "0083", "83", 35),  # Landlord & Tenant (eviction, deposits)
        ("0200-0299", "0222", "222", 20),  # Homestead & Exemptions
        ("0700-0799", "0790", "790", 25),  # Weapons & Firearms
        ("0500-0599", "0501", "501", 20),  # Consumer Protection / FDUTPA
        ("0300-0399", "0316", "316", 15),  # DUI (includes 316.193 if present)
    ]
    records: list[dict] = []
    for rng, padded, ch_num, cap in chapters:
        url = f"https://www.leg.state.fl.us/statutes/index.cfm?App_mode=Display_Statute&URL={rng}/{padded}/{padded}.html"
        try:
            html_text = _fetch_text(url, timeout=25)
        except Exception as exc:
            print(f"WARN: FL chapter {ch_num} failed: {exc}", file=sys.stderr, flush=True)
            continue
        records.extend(parse_florida_chapter_html(html_text, ch_num, url, year=year, max_sections=cap))
        time.sleep(0.2)
    return records


# --- Utah (`le.utah.gov` official XML) -----------------------------------------------------------


def parse_utah_xml(xml_text: str, page_url: str, default_year: str = "2025", max_sections: int = 35) -> list[dict]:
    """Parse an official Utah Legislature chapter/part XML document into `Utah Code § ...` records."""
    root = ET.fromstring(xml_text)
    records: list[dict] = []
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1].lower()
        if tag != "section":
            continue
        sec_num = (el.attrib.get("number") or "").strip()
        if not sec_num:
            continue
        catch = ""
        for child in el.iter():
            ctag = child.tag.rsplit("}", 1)[-1].lower()
            if ctag == "catchline" and not catch:
                catch = _WS_RE.sub(" ", "".join(child.itertext())).strip(" .")
                break
        full_text = _WS_RE.sub(" ", "".join(el.itertext())).strip()
        if not catch:
            catch = f"Utah Code § {sec_num}"
        if "repealed" in catch.lower() or len(full_text) < 100:
            continue
        yr_m = re.findall(r"\b(202[0-6])\b", full_text)
        year = max(yr_m) if yr_m else default_year
        rec = make_statute_record(f"Utah Code § {sec_num}", catch, "us-ut", "Utah", year, page_url, full_text, "ut-le-xml")
        if rec:
            records.append(rec)
        if len(records) >= max_sections:
            break
    return records


def fetch_utah_statutes(year: str = "2025") -> list[dict]:
    pages = [
        ("https://le.utah.gov/xcode/Title78B/Chapter5/78B-5-P5.html", 20),  # Homestead / Exemptions
        ("https://le.utah.gov/xcode/Title76/Chapter11/76-11.html", 25),  # 2025 Recodified Weapons
        ("https://le.utah.gov/xcode/Title41/Chapter6a/41-6a-P5.html", 20),  # DUI
        ("https://le.utah.gov/xcode/Title13/Chapter11/13-11.html", 20),  # Consumer Sales Practices Act
        ("https://le.utah.gov/xcode/Title57/Chapter22/57-22.html", 15),  # Landlord-Tenant (Fit Premises)
    ]
    records: list[dict] = []
    for page_url, cap in pages:
        try:
            page_html = _fetch_text(page_url, timeout=20)
        except Exception as exc:
            print(f"WARN: UT page {page_url} failed: {exc}", file=sys.stderr, flush=True)
            continue
        matches = re.findall(r"(C[0-9A-Za-z\-]+_\d+)\.html", page_html)
        if not matches:
            continue
        base_dir = page_url.rsplit("/", 1)[0]
        xml_url = f"{base_dir}/{matches[0]}.xml"
        try:
            xml_text = _fetch_text(xml_url, timeout=25)
            records.extend(parse_utah_xml(xml_text, page_url, default_year=year, max_sections=cap))
        except Exception as exc:
            print(f"WARN: UT XML {xml_url} failed: {exc}", file=sys.stderr, flush=True)
        time.sleep(0.2)
    return records


# --- Kansas (`ksrevisor.org`) --------------------------------------------------------------------


def fetch_kansas_statutes(year: str = "2025") -> list[dict]:
    sections: list[tuple[str, str, str, str]] = []
    for s in range(3201, 3223):  # Child custody & parenting plans
        sections.append((f"23-{s}", "ch23", f"023_032_{s - 3200 + 3200:04d}.html", f"Kan. Stat. § 23-{s}"))
    for s in range(2540, 2566):  # Residential landlord & tenant
        sections.append((f"58-{s}", "ch58", f"058_025_{s - 2500 + 2500:04d}.html", f"Kan. Stat. § 58-{s}"))
    for s in range(2301, 2305):  # Homestead exemption
        sections.append((f"60-{s}", "ch60", f"060_023_{s - 2300 + 2300:04d}.html", f"Kan. Stat. § 60-{s}"))
    sections.append(("8-1567", "ch08", "008_015_0067.html", "Kan. Stat. § 8-1567"))  # DUI
    for s in range(623, 636):  # Kansas Consumer Protection Act
        sections.append((f"50-{s}", "ch50", f"050_006_0{s:03d}.html", f"Kan. Stat. § 50-{s}"))

    records: list[dict] = []
    for code, ch, _unused_fname, cite in sections:
        ch_num, sec_part = code.split("-")
        art = f"{int(sec_part) // 100:03d}"
        sec_tail = f"{int(sec_part) % 100:04d}"
        url = f"https://www.ksrevisor.org/statutes/chapters/{ch}/{int(ch_num):03d}_{art}_{sec_tail}.html"
        try:
            raw_html = _fetch_text(url, timeout=15)
        except Exception:
            continue
        plain = html_to_text(raw_html)
        m_start = re.search(rf"{re.escape(code)}\.", plain)
        if m_start:
            plain = plain[m_start.start() :].strip()
        for tail in ("History:", "Law Review"):
            at = plain.find(tail)
            if at > 120:
                plain = plain[:at].strip()
        title_m = re.match(rf"{re.escape(code)}\.\s+([^.\n]{{4,140}})", plain)
        title = title_m.group(1).strip() if title_m else cite
        rec = make_statute_record(cite, title, "us-ks", "Kansas", year, url, plain, "ks-revisor")
        if rec:
            records.append(rec)
        time.sleep(0.08)
    return records


# --- California (`downloads.leginfo.legislature.ca.gov/pubinfo_2025.zip`) ------------------------

_CA_CODE_NAMES: dict[str, str] = {
    "CIV": "Cal. Civ. Code",
    "CCP": "Cal. Civ. Proc. Code",
    "LAB": "Cal. Lab. Code",
    "HSC": "Cal. Health & Safety Code",
    "PEN": "Cal. Penal Code",
    "VEH": "Cal. Veh. Code",
}

_CA_TARGET_SECTIONS: dict[str, set[str]] = {
    "CIV": {"1750", "1770", "1780", "1940", "1941", "1941.1", "1942", "1942.5", "1946", "1946.1", "1946.2", "1947.12", "1950.5", "1954"},
    "CCP": {"704.710", "704.720", "704.730", "704.740", "704.780", "704.800", "704.910", "704.950"},
    "LAB": {"201", "202", "203", "204", "226", "226.7", "227.3", "510", "1102.5", "2922"},
    "HSC": {"11357", "11362.1", "11362.2", "11362.3", "11362.4", "11362.45"},
    "PEN": {"1523", "1524", "1525", "1538.5", "25400", "25610", "25850", "26150", "26155", "26230"},
    "VEH": {"23152", "23153", "23154", "23536", "23540", "23612"},
}


def parse_ca_law_section_line(line: str, year: str = "2025") -> dict | None:
    """Parse one tab-delimited row from California `LAW_SECTION_TBL.dat` if it matches our target active sections."""
    parts = line.split("\t")
    if len(parts) < 12:
        return None
    law_code = parts[1].strip().strip("`")
    section_num = parts[2].strip().strip("`").rstrip(".")
    active_flg = parts[10].strip().strip("`") if len(parts) > 10 else ""
    if active_flg != "Y":
        return None
    targets = _CA_TARGET_SECTIONS.get(law_code)
    if not targets or section_num not in targets:
        return None
    # Locate the longest field containing statutory text (XML/HTML).
    content_xml = max((p for p in parts[8:] if len(p) > 60), key=len, default="")
    plain = html_to_text(content_xml)
    if len(plain) < 80:
        return None
    cite_prefix = _CA_CODE_NAMES.get(law_code, f"Cal. {law_code} Code")
    cite = f"{cite_prefix} § {section_num}"
    url = f"https://leginfo.legislature.ca.gov/faces/codes_displaySection.xhtml?lawCode={law_code}&sectionNum={section_num}."
    title = f"{cite} ({plain[:80].split('.')[0].strip()})"
    return make_statute_record(cite, title[:180], "us-ca", "California", year, url, plain, "ca-leginfo-bulk")


def fetch_california_statutes(year: str = "2025") -> list[dict]:
    url = f"https://downloads.leginfo.legislature.ca.gov/pubinfo_{year}.zip"
    fd, tmp_path = tempfile.mkstemp(prefix="ca_pubinfo_", suffix=".zip")
    os.close(fd)
    records: list[dict] = []
    try:
        print(f"downloading CA official bulk archive {url} ...", flush=True)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp_path, "wb") as out_f:
            while True:
                buf = resp.read(1024 * 1024)
                if not buf:
                    break
                out_f.write(buf)
        with zipfile.ZipFile(tmp_path) as zf:
            dat_name = next((n for n in zf.namelist() if n.endswith("LAW_SECTION_TBL.dat")), None)
            if not dat_name:
                print("WARN: LAW_SECTION_TBL.dat not found in CA zip", file=sys.stderr, flush=True)
                return []
            with zf.open(dat_name) as fh:
                for raw_line in fh:
                    rec = parse_ca_law_section_line(raw_line.decode("utf-8", "replace"), year=year)
                    if rec:
                        records.append(rec)
    finally:
        try:
            pathlib.Path(tmp_path).unlink(missing_ok=True)
        except OSError:
            pass
    return records


def _octo_sql(base: str, ws: str, key: str, sql: str, params=None, timeout: int = 60):
    body: dict = {"sql": sql}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        f"{base.rstrip('/')}/workspaces/{ws}/query",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "precedent-statutes/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def write_statutes_to_octo(records: list[dict], jur_code: str, base: str, ws: str, key: str, batch_size: int = 20) -> tuple[int, int]:
    """Batch-upsert `node:statute` records into Octo `legal_graph`."""
    if not records:
        return 0, 0
    # Deduplicate by work_id (keep newest decided_on) so PostgreSQL ON CONFLICT never hits one row twice in a batch.
    by_wid: dict[str, dict] = {}
    for rec in records:
        wid = rec["work_id"]
        if wid not in by_wid or str(rec.get("decided_on") or "") >= str(by_wid[wid].get("decided_on") or ""):
            by_wid[wid] = rec
    records = list(by_wid.values())
    total_w = 0
    total_c = 0
    for i in range(0, len(records), batch_size):
        batch = records[i : i + batch_size]
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.work (work_id, node_type, court_id, decided_on, case_name, ext_ids, jurisdiction, authority_level, citation_canonical)
            SELECT
                item->>'work_id',
                'node:statute',
                item->>'court_id',
                (item->>'decided_on')::date,
                item->>'case_name',
                (item->'ext_ids')::jsonb,
                item->>'jurisdiction',
                'statute',
                item->>'citation_canonical'
            FROM jsonb_array_elements($1::jsonb) AS item
            ON CONFLICT (work_id) DO UPDATE SET
              node_type = 'node:statute',
              court_id = EXCLUDED.court_id,
              decided_on = EXCLUDED.decided_on,
              case_name = EXCLUDED.case_name,
              ext_ids = EXCLUDED.ext_ids,
              jurisdiction = EXCLUDED.jurisdiction,
              authority_level = 'statute',
              citation_canonical = EXCLUDED.citation_canonical
            """,
            [
                json.dumps(
                    [{k: r[k] for k in ("work_id", "court_id", "decided_on", "case_name", "ext_ids", "jurisdiction", "citation_canonical")} for r in batch]
                )
            ],
        )
        _octo_sql(
            base,
            ws,
            key,
            """
            INSERT INTO legal_graph.expression (expr_id, work_id, opinion_type, content_sha256, text_ref, valid_time)
            SELECT
                item->>'expr_id',
                item->>'work_id',
                'statute',
                item->>'content_sha256',
                item->>'text_ref',
                tstzrange((item->>'decided_on')::timestamptz, NULL, '[)')
            FROM jsonb_array_elements($1::jsonb) AS item
            ON CONFLICT (expr_id) DO UPDATE SET
              content_sha256 = EXCLUDED.content_sha256,
              text_ref = EXCLUDED.text_ref
            """,
            [json.dumps([{k: r[k] for k in ("expr_id", "work_id", "content_sha256", "text_ref", "decided_on")} for r in batch])],
        )
        chunk_rows = [c for r in batch for c in r["chunks"]]
        for j in range(0, len(chunk_rows), 80):
            cb = chunk_rows[j : j + 80]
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
                [json.dumps(cb)],
            )
            total_c += len(cb)
        total_w += len(batch)
    newest = max((r["decided_on"] for r in records), default="2025-01-01")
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
        [f"state-statutes:{jur_code}", jur_code, newest, total_w],
    )
    return total_w, total_c


FETCHERS = {
    "us-ok": fetch_oklahoma_statutes,
    "us-fl": fetch_florida_statutes,
    "us-ut": fetch_utah_statutes,
    "us-ks": fetch_kansas_statutes,
    "us-ca": fetch_california_statutes,
}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--states", default="us-ok,us-fl,us-ut,us-ks,us-ca", help="comma-separated state codes to load")
    ap.add_argument("--year", default="2025", help="statute release year label")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    states = [s.strip() for s in args.states.split(",") if s.strip() in FETCHERS]
    if not states:
        print("No valid states requested.", file=sys.stderr)
        return 2
    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if args.apply and not key:
        print("OCTO_API_KEY is required for --apply", file=sys.stderr)
        return 2
    base = os.environ.get("OCTO_BASE_URL", DEFAULT_OCTO_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", DEFAULT_WS)

    for code in states:
        recs = FETCHERS[code](year=args.year)
        chunks = sum(len(r["chunks"]) for r in recs)
        print(f"STATUTES {code}: parsed {len(recs)} sections ({chunks} chunks)", flush=True)
        if args.dry_run:
            for r in recs[:4]:
                print(f"  {r['work_id']} | {r['case_name'][:64]} | chunks={len(r['chunks'])}")
        else:
            w_n, c_n = write_statutes_to_octo(recs, code, base, ws, key)
            print(f"  wrote {w_n} statute sections / {c_n} chunks for {code}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
