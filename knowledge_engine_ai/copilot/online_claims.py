"""Opt-in drawing of claims from verified online excerpts with a local model.

Core's online research returns sources and verbatim excerpts but, by design, no
claims: "drawing claims from excerpts is analysis, which belongs to the report
layer". Without this step a real single-request report always says "Core supplied
no claims" and cites nothing. This module is that analysis step.

A local model proposes claims, each citing excerpt IDs with a stance. Nothing the
model says is trusted: every citation must name an excerpt that exists in the
retrieved evidence, every stance must be a known one, the claim text is bounded,
and its words must be present in the excerpts it cites. Anything else is dropped
and recorded. Claim status is computed from the surviving citations by the same
rule Core's contract uses, never taken from the model. Claims are still not
independently verified science; callers must say so.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from knowledge_engine_ai.copilot.online_evidence_adapter import (
    ContentCheckedOnlineEvidence,
    OnlineCitation,
    OnlineClaim,
)
from knowledge_engine_ai.llm import LocalLLM

MAX_DRAWN_CLAIMS = 5
MAX_CLAIM_CHARS = 400
MAX_PROMPT_EXCERPTS = 12
MAX_PROMPT_EXCERPT_CHARS = 600
MIN_GROUNDING_OVERLAP = 0.5
MODEL_OUTPUT_TOKENS = 900
DRAWN_CLAIMS_LIMITATION = (
    "Claims were drawn by a local language model from retrieved excerpts and checked only "
    "for valid citations and word overlap with the cited text; they are not independently "
    "verified."
)
_STANCES = frozenset({"supports", "contradicts", "inconclusive"})
_WORD = re.compile(r"[a-z0-9]{4,}")
_STOPWORDS = frozenset(
    {
        "that", "this", "with", "from", "have", "been", "were", "which", "their", "there",
        "than", "then", "also", "such", "into", "more", "most", "some", "does", "when",
        "while", "about", "these", "those", "other", "being", "would", "could", "should",
        "can", "may", "will", "shown", "show", "shows", "study", "studies", "found",
    }
)  # fmt: skip


class ClaimDrawingError(ValueError):
    """The model's output could not be read as a list of claims."""


@dataclass(frozen=True)
class DrawnClaims:
    """Evidence with the surviving drawn claims, and one reason per rejected proposal."""

    evidence: ContentCheckedOnlineEvidence
    dropped: tuple[str, ...]


def build_claim_prompt(evidence: ContentCheckedOnlineEvidence) -> str:
    blocks = [
        f"[{excerpt.excerpt_id}] {excerpt.text[:MAX_PROMPT_EXCERPT_CHARS]}"
        for excerpt in evidence.excerpts[:MAX_PROMPT_EXCERPTS]
    ]
    return (
        "You read excerpts retrieved for a research question and state what they say.\n"
        f"Question: {evidence.question}\n\n"
        "Excerpts (each starts with its ID in square brackets):\n"
        + "\n".join(blocks)
        + "\n\nWrite up to "
        f"{MAX_DRAWN_CLAIMS} short factual claims that answer the question and are stated "
        "in the excerpts. Use only what the excerpts say. For every claim list the excerpt "
        'IDs that bear on it with a stance: "supports", "contradicts" or "inconclusive".\n'
        "Reply with a JSON array only, no other text, in exactly this form:\n"
        '[{"claim": "...", "citations": [{"excerpt_id": "...", "stance": "supports"}]}]'
    )


def _json_list(output: str) -> list[Any]:
    start, end = output.find("["), output.rfind("]")
    if start < 0 or end <= start:
        raise ClaimDrawingError("The model did not return a JSON list of claims.")
    try:
        parsed = json.loads(output[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ClaimDrawingError("The model did not return a JSON list of claims.") from exc
    if not isinstance(parsed, list):
        raise ClaimDrawingError("The model did not return a JSON list of claims.")
    return parsed


def _content_words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOPWORDS}


def _status(citations: tuple[OnlineCitation, ...]) -> str:
    stances = {c.stance for c in citations}
    if {"supports", "contradicts"} <= stances:
        return "contested"
    if "supports" in stances:
        return "supported"
    if "contradicts" in stances:
        return "contradicted"
    return "insufficient_evidence"


def draw_online_claims(
    evidence: ContentCheckedOnlineEvidence,
    llm: LocalLLM,
    *,
    max_claims: int = MAX_DRAWN_CLAIMS,
) -> DrawnClaims:
    """Ask the local model for claims and keep only those that survive every check.

    Core-supplied claims are never replaced, and the model is not called when there is
    nothing to read. Model transport failures propagate as `LocalLLMError`; unreadable
    output raises `ClaimDrawingError`. Neither is turned into a fabricated report.
    """
    if evidence.claims or not evidence.excerpts:
        return DrawnClaims(evidence, ())
    texts = {excerpt.excerpt_id: excerpt.text for excerpt in evidence.excerpts}
    raw_claims = _json_list(
        llm.generate(build_claim_prompt(evidence), max_tokens=MODEL_OUTPUT_TOKENS)
    )

    kept: list[OnlineClaim] = []
    dropped: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_claims, start=1):
        label = f"proposal {index}"
        if len(kept) >= max_claims:
            dropped.append(f"{label}: over the {max_claims}-claim bound")
            continue
        if not isinstance(raw, Mapping) or not isinstance(raw.get("claim"), str):
            dropped.append(f"{label}: not a claim object")
            continue
        text = " ".join(raw["claim"].split())
        if not text or len(text) > MAX_CLAIM_CHARS:
            dropped.append(f"{label}: empty or longer than {MAX_CLAIM_CHARS} characters")
            continue
        if text.lower() in seen:
            dropped.append(f"{label}: duplicate claim")
            continue
        citations: dict[str, str] = {}
        raw_citations = raw.get("citations")
        for item in raw_citations if isinstance(raw_citations, list) else []:
            if not isinstance(item, Mapping):
                continue
            excerpt_id, stance = item.get("excerpt_id"), item.get("stance")
            # Model output is untrusted: lists or objects here are unhashable, so check
            # the type before any membership test and drop only the malformed citation.
            if (
                isinstance(excerpt_id, str)
                and isinstance(stance, str)
                and excerpt_id in texts
                and stance in _STANCES
            ):
                citations.setdefault(excerpt_id, stance)
        if not citations:
            dropped.append(f"{label}: no citation names a retrieved excerpt")
            continue
        words = _content_words(text)
        cited_words = _content_words(" ".join(texts[i] for i in citations))
        if not words or len(words & cited_words) / len(words) < MIN_GROUNDING_OVERLAP:
            dropped.append(f"{label}: wording is not found in the excerpts it cites")
            continue
        seen.add(text.lower())
        cites = tuple(OnlineCitation(i, s) for i, s in citations.items())
        kept.append(OnlineClaim(f"drawn-{len(kept) + 1}", text, _status(cites), cites))
    return DrawnClaims(replace(evidence, claims=tuple(kept)), tuple(dropped))
