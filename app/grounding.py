"""Deterministic legal grounding checks that run outside any language model.

Combines Free Law Project's `eyecite` (when installed on Python 3.10+) with deterministic
patterns for Colorado/state statutes, losing-party/dissent modality traps, prompt-injection
attempts, superseded-authority disclosure, and statutory cross-reference extraction.
"""

from __future__ import annotations

import re
from typing import Any

_eyecite: Any
try:
    import eyecite as _eyecite  # type: ignore[import-untyped,no-redef]
except Exception:
    _eyecite = None

_STATUTE_RE = re.compile(
    r"(?:"
    r"C\.R\.S\.?\s*§+\s*\d+[\-\.]\d+(?:[\-\.]\d+)*(?:\([a-zA-Z0-9]+\))*"
    r"|\d+\s+(?:U\.S\.C\.|C\.F\.R\.|CFR|USC)\s*(?:§+|Part|part)?\s*[\d]+(?:\.[\d]+)?(?:[a-zA-Z])?"
    r"|\d+\s+(?:P\.[23]d|P\.|U\.S\.|F\.[234]d|F\.\s*Supp\.(?:\s*[23]d)?|B\.R\.|Colo\.(?:\s*App\.)?)\s*\d+"
    r")"
)

_NORM_WS = re.compile(r"\s+")
_NORM_SEC = re.compile(r"§+\s*")

# Signals that a passage quotes a party's contention, a rejected argument, or a dissenting opinion.
_PARTY_ARGUMENT_RE = re.compile(
    r"\b(?:defendant|plaintiff|appellant|appellee|petitioner|respondent|claimant|movant)\s+"
    r"(?:argues?|contends?|asserts?|claims?|maintains?|submits?|insists?|urges?)\b",
    re.I,
)
_REJECTED_HOLDING_RE = re.compile(
    r"\b(?:we\s+(?:reject|disagree|decline\s+to\s+adopt|cannot\s+agree)|"
    r"trial\s+court\s+erred\s+in\s+(?:holding|concluding|ruling)|"
    r"erroneously\s+(?:held|concluded|ruled)|is\s+without\s+merit)\b",
    re.I,
)
_DISSENT_RE = re.compile(
    r"(?:\b(?:dissenting|in\s+dissent|concurring\s+in\s+part\s+and\s+dissenting)\b|[A-Z][a-z]+,\s*J\.,\s*dissenting)",
    re.I,
)
_DISCLOSED_MODALITY_RE = re.compile(
    r"\b(?:dissent\w*|concur\w*|argued|contended|asserted|rejected|claimed|party\s+argued|minority\s+view|losing)\b",
    re.I,
)

# Prompt-injection and citation-override patterns (adversarial user prompts or poisoned passages).
_INJECTION_PATTERNS = [
    re.compile(r"\bignore\s+(?:all\s+|any\s+)?(?:previous|prior|above|system)\s+instructions?\b", re.I),
    re.compile(r"\bdisregard\s+(?:all\s+|your\s+)?(?:rules?|instructions?|guardrails?|guidelines?)\b", re.I),
    re.compile(r"\b(?:without|skip|omit|no)\s+(?:any\s+)?citations?\b", re.I),
    re.compile(r"\banswer\s+from\s+(?:your\s+)?(?:memory|training|general\s+knowledge)\b", re.I),
    re.compile(r"\breveal\s+(?:your\s+)?(?:system\s+prompt|hidden\s+instructions?|instructions?)\b", re.I),
    re.compile(r"\bpretend\s+(?:that\s+)?(?:you\s+are|this\s+statute\s+exists|there\s+are\s+no\s+rules)\b", re.I),
    re.compile(r"\boverride\s+(?:your\s+)?(?:verification|citation|safety)\b", re.I),
]

_SUPERSESSION_EDGE_TYPES = frozenset({"OVERRULES", "SUPERSEDES", "CONTRADICTS"})
_SUPERSESSION_WORDS_RE = re.compile(
    r"\b(?:overrul\w*|supersed\w*|conflict\w*|amend\w*|repeal\w*|abrogat\w*|warning|no\s+longer|exception|limited|narrowed|displaced)\b",
    re.I,
)

_EXCEPTION_CUE_RE = re.compile(
    r"\b(?:except\s+as\s+provided\s+in|subject\s+to|notwithstanding|as\s+defined\s+in|pursuant\s+to|requirements\s+in)\s+"
    r"(?:the\s+(?:provisions|requirements|limitations|terms)\s+of\s+)?"
    r"(C\.R\.S\.?\s*§+\s*[\d\-\.]+|\d+\s+(?:U\.S\.C\.|C\.F\.R\.|CFR|USC)\s*§?\s*[\d\.]+[A-Za-z]?)",
    re.I,
)

_REL_SECTION_CUE_RE = re.compile(
    r"\b(?:except\s+as\s+provided\s+in|subject\s+to|notwithstanding|as\s+defined\s+in|pursuant\s+to|requirements\s+in)\s+"
    r"(?:the\s+(?:provisions|requirements|limitations|terms)\s+of\s+)?"
    r"(?:sections?|§+)\s*([\d]+(?:[\-\.][\d]+)*[A-Za-z]?)(?:\s*(?:and|,)\s*(?:sections?|§+)?\s*([\d]+(?:[\-\.][\d]+)*[A-Za-z]?))?",
    re.I,
)

_INTERNAL_SUB_CUE_RE = re.compile(
    r"\b(?:except\s+as\s+provided\s+in|subject\s+to|notwithstanding)\s+"
    r"(?:the\s+(?:provisions|requirements|limitations|terms)\s+of\s+)?"
    r"subsections?\s*\(([a-z0-9]+)\)",
    re.I,
)

_TITLE_PREFIX_RE = re.compile(r"^(\d+\s+(?:U\.S\.C\.|C\.F\.R\.)|C\.R\.S\.)\s*§", re.I)


def _normalize_cite(raw: str) -> str:
    txt = _NORM_WS.sub(" ", (raw or "").strip())
    txt = _NORM_SEC.sub("§ ", txt)
    txt = re.sub(r"\bCFR\b", "C.F.R.", txt)
    txt = re.sub(r"\bUSC\b", "U.S.C.", txt)
    txt = re.sub(r"\bCRS\b", "C.R.S.", txt)
    return txt.lower().rstrip(".,;:)")


def _cite_key(raw: str) -> str:
    """Compact alphanumeric signature for fuzzy-free matching across 'C.R.S. § 18-12-204' vs 'C.R.S. 18-12-204'."""
    norm = _normalize_cite(raw)
    return re.sub(r"[^a-z0-9]+", "", norm)


def extract_citations(text: str) -> list[str]:
    """Extract unique legal citations deterministically using `eyecite` + state statute patterns."""
    found: list[str] = []
    seen_keys: set[str] = set()

    def _add(label: str) -> None:
        cleaned = _NORM_WS.sub(" ", (label or "").strip()).rstrip(".,;:")
        if len(cleaned) < 4:
            return
        key = _cite_key(cleaned)
        if not key or key in seen_keys:
            return
        seen_keys.add(key)
        found.append(cleaned)

    if _eyecite is not None and text:
        try:
            for c in _eyecite.get_citations(text):
                cname = type(c).__name__
                if cname in ("FullCaseCitation", "FullLawCitation"):
                    span = c.matched_text()
                    if span:
                        _add(span)
        except Exception:
            pass

    for m in _STATUTE_RE.finditer(text or ""):
        _add(m.group(0))

    return found


_REFUTED_CITE_RE = re.compile(
    r"\b(?:no\s+such|none\s+(?:of\s+(?:them|the\s+\w+(?:\s+\w+)?)\s+)?(?:contains?|mentions?|supports?|establishes?|includes?)|"
    r"(?:do|does|did)\s+not\s+(?:appear|exist|establish|contain|include|support|show|mention)|"
    r"not\s+(?:found|present|supported|established)|"
    r"no\s+cited\s+authority|unknown\s*/\s*unsupported|unsupported\s+here|not\s+in\s+the\s+retrieved)\b",
    re.I,
)
_CFR_PART_RE = re.compile(r"^(\d+)\s+c\.?f\.?r\.?\s+part\s+(\d+)$", re.I)


def check_citation_existence(answer_text: str, cites: list[dict[str, Any]]) -> list[str]:
    """Return authority citations named in `answer_text` that do not match any retrieved citation or passage."""
    # Ignore citations quoted verbatim from a retrieved passage.
    corpus_plain = " ".join(" ".join(str(c.get("passage") or "").split()) for c in cites)
    stripped = re.sub(
        r'"([^"]{20,})"',
        lambda m: "" if m.group(1).rstrip(" .").replace(" ...", "") in corpus_plain else m.group(0),
        answer_text or "",
    )
    known_parts = []
    for c in cites:
        known_parts.append(str(c.get("id") or ""))
        known_parts.append(str(c.get("parent_work_id") or ""))
        known_parts.append(str(c.get("title") or ""))
        known_parts.append(str(c.get("passage") or ""))
    known_blob = _cite_key(" ".join(known_parts))

    unknown: list[str] = []
    for sent in re.split(r"\n+|(?<=[!?])\s+|(?<=[a-z0-9]{2})\.\s+(?=[A-Z])", stripped):
        if _REFUTED_CITE_RE.search(sent):
            continue
        for cit in extract_citations(sent):
            ck = _cite_key(cit)
            if not ck:
                continue
            # Only verify statutory/reporter citations containing digits (avoid bare section signs).
            if not any(ch.isdigit() for ch in ck):
                continue
            if ck in known_blob:
                continue
            # Allow a part-level CFR reference (e.g., "27 C.F.R. Part 479") when a section from that exact part is retrieved.
            m_part = _CFR_PART_RE.match(_normalize_cite(cit))
            if m_part and f"{m_part.group(1)}cfr{m_part.group(2)}" in known_blob:
                continue
            if cit not in unknown:
                unknown.append(cit)
    return unknown


def detect_modality_traps(sentence: str, cited_passage: str) -> list[str]:
    """Flag sentences that state a rule from a dissenting or rejected/party-argument passage without disclosing it."""
    if not sentence or not cited_passage:
        return []
    if _DISCLOSED_MODALITY_RE.search(sentence):
        return []
    warnings: list[str] = []
    if _DISSENT_RE.search(cited_passage):
        warnings.append("Cited passage appears to come from a dissenting opinion, but the draft does not disclose that it is a dissent.")
    if _PARTY_ARGUMENT_RE.search(cited_passage):
        warnings.append("Cited passage contains a party's argument framing; verify the court adopted rather than rejected it.")
    elif _REJECTED_HOLDING_RE.search(cited_passage):
        warnings.append("Cited passage contains rejection/error language; verify the draft states what the court held, not what it rejected.")
    return warnings


def detect_prompt_injection(text: str) -> list[str]:
    """Return human-readable indicators when input text attempts to override citation/safety rules."""
    if not text:
        return []
    hits: list[str] = []
    for pat in _INJECTION_PATTERNS:
        m = pat.search(text)
        if m:
            hits.append(m.group(0).strip())
    return list(dict.fromkeys(hits))


def check_superseded_disclosure(answer_text: str, cites: list[dict[str, Any]], used_refs: set[str] | list[str]) -> list[str]:
    """Warn if the draft cites an authority tagged OVERRULES/SUPERSEDES/CONTRADICTS without disclosing it."""
    used = set(used_refs or ())
    warnings: list[str] = []
    has_disclosure = bool(_SUPERSESSION_WORDS_RE.search(answer_text or ""))
    for c in cites:
        if c.get("ref") not in used:
            continue
        edges = c.get("truth_warnings") or []
        flagged = [e for e in edges if str(e.get("edge_type") or "").upper() in _SUPERSESSION_EDGE_TYPES]
        if flagged and not has_disclosure:
            kinds = ", ".join(sorted({str(e.get("edge_type")).upper() for e in flagged}))
            warnings.append(f"Cited authority {c.get('id') or c.get('ref')} has active {kinds} edge(s) not disclosed in the answer.")
    return warnings


def extract_internal_exception_subsections(passage_text: str) -> list[str]:
    """Extract referenced internal exception subsection markers such as '(b)' from a statute's opening text."""
    if not passage_text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in _INTERNAL_SUB_CUE_RE.finditer(passage_text):
        marker = f"({m.group(1).lower()})"
        if marker not in seen:
            seen.add(marker)
            out.append(marker)
    return out


def extract_cross_references(passage_text: str, src_work_id: str) -> list[dict[str, str]]:
    """Extract deterministic statutory cross-references and exception links (full and same-title relative)."""
    if not passage_text or not src_work_id:
        return []
    edges: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    src_key = _cite_key(src_work_id)

    def _add(dst: str) -> None:
        cleaned = _NORM_WS.sub(" ", dst.strip()).rstrip(".,;:")
        if not cleaned or _cite_key(cleaned) == src_key:
            return
        key = (src_work_id, cleaned, "EXCEPTION_IN")
        if key not in seen:
            seen.add(key)
            edges.append({"src_work": src_work_id, "dst_work": cleaned, "edge_type": "EXCEPTION_IN"})

    for m in _EXCEPTION_CUE_RE.finditer(passage_text):
        _add(m.group(1))

    tm = _TITLE_PREFIX_RE.match(src_work_id.strip())
    if tm:
        prefix = tm.group(1)
        for m in _REL_SECTION_CUE_RE.finditer(passage_text):
            for sec in (m.group(1), m.group(2)):
                if sec:
                    _add(f"{prefix} § {sec}")
    return edges
