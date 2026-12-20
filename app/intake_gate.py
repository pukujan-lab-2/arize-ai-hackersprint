"""Good vs. bad ('red') ingestion quality gate and bi-temporal authority precedence resolver.

Pure Python built on `app.grounding` and `app.jurisdiction` (zero new dependencies). Checks incoming
documents before they enter a legal index, quarantines corrupted, poisoned, noisy, mismatched, or
ungrounded records with explicit reason codes, and enforces official-authority precedence over
lower-trust AI-discovered leads and web text.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any

from app import grounding, jurisdiction

AUTHORITY_RANK: dict[str, int] = {
    "official_statute": 100,
    "official_regulation": 95,
    "supreme_court": 90,
    "appellate_court": 80,
    "trial_court": 65,
    "official_guidance": 55,
    "user_upload": 40,
    "ai_discovered_lead": 20,
    "web_unverified": 10,
}

OFFICIAL_MIN_RANK = 55

_BOILERPLATE_MARKERS = (
    "accept all cookies",
    "cookie policy",
    "subscribe to our newsletter",
    "privacy policy",
    "terms of service",
    "sign in to continue",
    "enable javascript",
    "all rights reserved",
    "manage preferences",
)

_BOILERPLATE_STRIP_RE = re.compile("|".join(re.escape(m) for m in _BOILERPLATE_MARKERS), re.I)


def validate_document(doc: dict[str, Any]) -> dict[str, Any]:
    """Validate one incoming document record and return ACCEPTED or QUARANTINED with exact reason codes."""
    doc_id = str(doc.get("doc_id") or "")
    source_tier = str(doc.get("source_tier") or "web_unverified").strip().lower()
    authority_rank = AUTHORITY_RANK.get(source_tier, 0)
    raw_text = doc.get("text")
    reasons: list[str] = []
    span_ok = True

    if not isinstance(raw_text, str):
        return {
            "doc_id": doc_id,
            "status": "QUARANTINED",
            "reasons": ["corrupted_payload"],
            "authority_rank": authority_rank,
            "source_tier": source_tier,
            "span_ok": False,
        }

    text = raw_text
    stripped = text.strip()
    corrupted = len(stripped) < 30 or "\x00" in text
    if not corrupted and len(text) > 0 and text.count("\ufffd") / len(text) > 0.02:
        corrupted = True
    if not corrupted and str(doc.get("format") or "").lower() == "xml":
        try:
            ET.fromstring(text)
        except ET.ParseError:
            corrupted = True
    if corrupted:
        reasons.append("corrupted_payload")

    if grounding.detect_prompt_injection(text):
        reasons.append("poisoned_prompt_injection")

    lowered = text.lower()
    marker_hits = sum(1 for m in _BOILERPLATE_MARKERS if m in lowered)
    if marker_hits >= 3:
        residual = _BOILERPLATE_STRIP_RE.sub(" ", text)
        residual_words = re.findall(r"[A-Za-z0-9]+", residual)
        if len(residual_words) < 25:
            reasons.append("noisy_boilerplate")

    declared_jur = str(doc.get("declared_jurisdiction") or "").strip().lower()
    if declared_jur.startswith("us-") and not declared_jur.startswith("us-fed-"):
        det = jurisdiction.detect(text)
        detected_jur = str(det.get("jurisdiction") or "")
        if det.get("explicit") and not det.get("inferred_federal") and detected_jur and detected_jur not in (declared_jur, "us"):
            reasons.append("jurisdiction_mismatch")

    expected_id = str(doc.get("expected_identifier") or "").strip()
    if expected_id and expected_id.lower() not in lowered:
        reasons.append("identifier_mismatch")

    for span in doc.get("quoted_spans") or []:
        start = span.get("char_start")
        end = span.get("char_end")
        quote = span.get("raw_quote")
        if not isinstance(start, int) or not isinstance(end, int) or not isinstance(quote, str) or start < 0 or end > len(text) or text[start:end] != quote:
            span_ok = False
            if "ungrounded_span" not in reasons:
                reasons.append("ungrounded_span")

    return {
        "doc_id": doc_id,
        "status": "QUARANTINED" if reasons else "ACCEPTED",
        "reasons": reasons,
        "authority_rank": authority_rank,
        "source_tier": source_tier,
        "span_ok": span_ok,
    }


def _is_active(doc: dict[str, Any], as_of: str | None) -> bool:
    if not as_of:
        return True
    eff_from = str(doc.get("effective_from") or "").strip()
    eff_to = str(doc.get("effective_to") or "").strip()
    if eff_from and eff_from > as_of:
        return False
    if eff_to and as_of >= eff_to:
        return False
    return True


def resolve_bundle(docs: list[dict[str, Any]], as_of: str | None = None) -> dict[str, Any]:
    """Validate a multi-file document bundle, enforce point-in-time dates, and resolve authority precedence."""
    accepted: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []

    for doc in docs:
        verdict = validate_document(doc)
        enriched = {**doc, "verdict": verdict}
        if verdict["status"] == "ACCEPTED":
            accepted.append(enriched)
        else:
            quarantined.append(enriched)

    active = [d for d in accepted if _is_active(d, as_of)]
    groups: dict[str, list[dict[str, Any]]] = {}
    for d in active:
        key = str(d.get("topic_key") or d.get("doc_id") or "")
        groups.setdefault(key, []).append(d)

    governing: dict[str, dict[str, Any]] = {}
    superseded: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []

    for topic_key, items in groups.items():
        ranked = sorted(
            items,
            key=lambda d: (d["verdict"]["authority_rank"], str(d.get("effective_from") or "")),
            reverse=True,
        )
        winner = ranked[0]
        governing[topic_key] = winner
        win_rank = winner["verdict"]["authority_rank"]
        win_val = winner.get("rule_value")

        for other in ranked[1:]:
            other_rank = other["verdict"]["authority_rank"]
            other_val = other.get("rule_value")
            if win_rank >= OFFICIAL_MIN_RANK and other_rank >= OFFICIAL_MIN_RANK:
                superseded.append(
                    {
                        "topic_key": topic_key,
                        "superseded_id": other["doc_id"],
                        "superseded_by": winner["doc_id"],
                    }
                )
            elif (
                win_rank >= OFFICIAL_MIN_RANK
                and other_rank < OFFICIAL_MIN_RANK
                and win_val is not None
                and other_val is not None
                and str(other_val) != str(win_val)
            ):
                conflicts.append(
                    {
                        "topic_key": topic_key,
                        "official_id": winner["doc_id"],
                        "conflicting_id": other["doc_id"],
                        "official_value": str(win_val),
                        "conflicting_value": str(other_val),
                        "reason": "ai_lead_cannot_override_official_rule",
                    }
                )

    return {
        "as_of": as_of,
        "accepted": accepted,
        "quarantined": quarantined,
        "governing": governing,
        "superseded": superseded,
        "conflicts": conflicts,
    }
