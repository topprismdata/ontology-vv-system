"""Pluggable L5b LLM Reviewer interfaces and Page-Quote Strong Binding Citation Grounding Gate.

Zero third-party HTTP/LLM libraries required (uses Python stdlib urllib.request only when --llm-mode live).
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Protocol


ALLOWED_DIMENSIONS = {
    "BOUNDARY_FIDELITY",
    "TERMINOLOGY",
    "OPERATIONAL_CLARITY",
    "COVERAGE_GAP",
    "DISJOINTNESS",
}
ALLOWED_SEVERITIES = {"HIGH", "MEDIUM", "LOW"}


class LLMReviewer(Protocol):
    """Protocol for pluggable L5b business-language reviewers."""

    def review(
        self,
        entities: list[dict[str, Any]],
        evidence_bundle: dict[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        ...


class OfflineNoopReviewer:
    """Default offline reviewer: emits zero LLM findings (L5a + evidence bundle only)."""

    def review(
        self,
        entities: list[dict[str, Any]],
        evidence_bundle: dict[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        return []


class MockReviewer:
    """Deterministic reviewer loaded from a JSON file for red/blue adversarial self-tests."""

    def __init__(self, mock_file: Path) -> None:
        self.mock_file = mock_file

    def review(
        self,
        entities: list[dict[str, Any]],
        evidence_bundle: dict[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        if not self.mock_file.is_file():
            return []
        data = json.loads(self.mock_file.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else data.get("findings", [])


class OpenAICompatibleReviewer:
    """Optional live reviewer using stdlib urllib (only invoked when --llm-mode live)."""

    def __init__(
        self,
        api_base: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout_sec: int = 60,
    ) -> None:
        self.api_base = (api_base or os.environ.get("OVV_LLM_API_BASE", "https://api.openai.com/v1")).rstrip("/")
        parsed_url = urllib.parse.urlparse(self.api_base)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            raise ValueError(f"Invalid OVV_LLM_API_BASE URL (only http/https allowed): {self.api_base!r}")
        self.api_key = api_key or os.environ.get("OVV_LLM_API_KEY", "")
        self.model = model or os.environ.get("OVV_LLM_MODEL", "gpt-4o-mini")
        self.timeout_sec = timeout_sec
        if not self.api_key:
            raise RuntimeError("OVV_LLM_API_KEY must be set when running --llm-mode live")

    def review(
        self,
        entities: list[dict[str, Any]],
        evidence_bundle: dict[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        prompt_payload = []
        for ent in entities:
            ev = evidence_bundle.get(ent["iri"], [])
            if not ev:
                continue
            prompt_payload.append({"entity": ent, "literature_evidence": ev})
        if not prompt_payload:
            return []

        system_msg = (
            "You are an ontology business-language auditor. Review each ontology entity strictly against "
            "the provided literature_evidence snippets. Return ONLY a JSON object {\"findings\": [...]}. "
            "Every finding MUST include: target_iri, dimension (BOUNDARY_FIDELITY|TERMINOLOGY|OPERATIONAL_CLARITY|"
            "COVERAGE_GAP|DISJOINTNESS), severity (HIGH|MEDIUM|LOW), finding, suggested_revision, and citation "
            "{source_key, page_anchor, verbatim_quote}. verbatim_quote MUST be copied verbatim from the provided "
            "snippet and page_anchor MUST match the page number cited in that same paragraph."
        )
        body = json.dumps(
            {
                "model": self.model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": json.dumps(prompt_payload, ensure_ascii=False)},
                ],
            }
        ).encode("utf-8")

        req = urllib.request.Request(
            f"{self.api_base}/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        content = raw["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        return parsed.get("findings", []) if isinstance(parsed, dict) else []


_WS_RE = re.compile(r"\s+")
_PP_PREFIX_RE = re.compile(r"(?i)\b(?:pdf\s*)?pp?\.?\s*")
_PAGE_SPLIT_RE = re.compile(r"[,;/、\s]+")
_PAGE_RANGE_RE = re.compile(r"(\d+)\s*[-–—]\s*(\d+)")
_DIGITS_RE = re.compile(r"\d+")
_PARA_PP_RE = re.compile(r"(?i)(?:pdf\s*)?pp?\.\s*(\d+(?:\s*[-–—]\s*\d+)?(?:\s*[,/]\s*\d+)*)")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def normalize_text(text: str) -> str:
    """Normalize whitespace and punctuation variance for deterministic quote matching."""
    t = text.replace("\u3000", " ").replace("\u00a0", " ")
    return _WS_RE.sub(" ", t).strip()


def parse_page_numbers(page_spec: str) -> set[int]:
    """Parse page anchors such as 'p.2-3', 'PDF p.18-25', '25,31,39', '3' into a set of ints."""
    if not page_spec:
        return set()
    cleaned = _PP_PREFIX_RE.sub("", str(page_spec))
    pages: set[int] = set()
    for part in _PAGE_SPLIT_RE.split(cleaned):
        part = part.strip()
        if not part:
            continue
        m_range = _PAGE_RANGE_RE.fullmatch(part)
        if m_range:
            s, e = int(m_range.group(1)), int(m_range.group(2))
            if s <= e and (e - s) <= 200:
                pages.update(range(s, e + 1))
        elif _DIGITS_RE.fullmatch(part):
            pages.add(int(part))
    return pages


def extract_paragraph_pages(paragraph: str) -> set[int]:
    """Extract all page numbers referenced inside a wiki paragraph (p.N, p.N-M, PDF p.N)."""
    pages: set[int] = set()
    for m in _PARA_PP_RE.finditer(paragraph):
        pages.update(parse_page_numbers(m.group(1)))
    return pages


def quote_meets_min_length(quote: str) -> bool:
    compact = _WS_RE.sub("", quote)
    has_cjk = bool(_CJK_RE.search(compact))
    return len(compact) >= 10 if has_cjk else len(compact) >= 20


def validate_l5b_findings(
    raw_findings: list[dict[str, Any]],
    valid_target_iris: set[str],
    books_meta: dict[str, dict[str, Any]],
    books_paragraphs: dict[str, list[str]],
    concept_paragraphs_by_book: dict[str, list[str]],
    raw_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    4-Gate Page-Quote Strong Binding Citation Grounding Validator.

    Returns (accepted_findings, rejected_ungrounded_findings).
    """
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    raw_pages_cache: dict[str, list[str] | None] = {}
    norm_pages_cache: dict[str, list[str] | None] = {}
    norm_full_cache: dict[str, str] = {}
    norm_paras_cache: dict[str, list[tuple[str, set[int]]]] = {}

    def _get_raw_pages(sk: str) -> tuple[list[str] | None, list[str] | None]:
        if sk not in raw_pages_cache:
            fp = raw_dir / f"{sk}.txt" if raw_dir else None
            if fp and fp.is_file():
                pages = fp.read_text(encoding="utf-8", errors="ignore").split("\f")
                raw_pages_cache[sk] = pages
                norm_pages_cache[sk] = [normalize_text(p) for p in pages]
            else:
                raw_pages_cache[sk] = None
                norm_pages_cache[sk] = None
        return raw_pages_cache[sk], norm_pages_cache[sk]

    def _get_norm_paras(sk: str) -> list[tuple[str, set[int]]]:
        if sk not in norm_paras_cache:
            cand = list(books_paragraphs.get(sk, [])) + list(concept_paragraphs_by_book.get(sk, []))
            norm_paras_cache[sk] = [(normalize_text(p), extract_paragraph_pages(p)) for p in cand]
        return norm_paras_cache[sk]

    for item in raw_findings:
        if not isinstance(item, dict):
            rejected.append({"target_iri": None, "rejection_reason": "MALFORMED_ITEM", "raw_item": item})
            continue

        target_iri = str(item.get("target_iri") or "")
        dim = str(item.get("dimension") or "")
        sev = str(item.get("severity") or "")
        cit = item.get("citation")

        if target_iri not in valid_target_iris:
            rejected.append({"target_iri": target_iri, "rejection_reason": "UNKNOWN_TARGET_IRI", "raw_item": item})
            continue
        if dim not in ALLOWED_DIMENSIONS or sev not in ALLOWED_SEVERITIES or not isinstance(cit, dict):
            rejected.append({"target_iri": target_iri, "rejection_reason": "INVALID_SCHEMA", "raw_item": item})
            continue

        source_key = str(cit.get("source_key") or "")
        page_anchor = str(cit.get("page_anchor") or "")
        quote = str(cit.get("verbatim_quote") or "")

        # Gate 2: source_key must exist in literature/books/
        if source_key not in books_meta:
            rejected.append({"target_iri": target_iri, "rejection_reason": "UNKNOWN_SOURCE_KEY", "raw_item": item})
            continue

        # Gate 3: page_anchor must parse to valid page numbers within 1..pdf_pages
        req_pages = parse_page_numbers(page_anchor)
        pdf_pages = int(books_meta[source_key]["pdf_pages"])
        if not req_pages or min(req_pages) < 1 or max(req_pages) > pdf_pages:
            rejected.append({"target_iri": target_iri, "rejection_reason": "PAGE_OUT_OF_RANGE", "raw_item": item})
            continue

        # Gate 4: Strong Page-Quote Binding (RAW_PAGE or WIKI_CARD paragraph co-occurrence)
        if not quote_meets_min_length(quote):
            rejected.append({"target_iri": target_iri, "rejection_reason": "QUOTE_TOO_SHORT", "raw_item": item})
            continue

        norm_quote = normalize_text(quote)
        grounding_level: str | None = None
        quote_found_anywhere = False

        # 4a. Check raw/<key>.txt page window if available (cached per book)
        raw_pages, norm_pages = _get_raw_pages(source_key)
        if raw_pages is not None and norm_pages is not None:
            lo = max(1, min(req_pages) - 1)
            hi = min(len(raw_pages), max(req_pages) + 1)
            window_text = " ".join(norm_pages[lo - 1 : hi])
            if norm_quote in window_text:
                grounding_level = "RAW_PAGE"
            else:
                if source_key not in norm_full_cache:
                    norm_full_cache[source_key] = " ".join(norm_pages)
                if norm_quote in norm_full_cache[source_key]:
                    quote_found_anywhere = True

        # 4b. Check books/<key>.md and concepts/*.md citing <key> at paragraph level (cached per book)
        if grounding_level is None:
            for norm_para, para_pages in _get_norm_paras(source_key):
                if norm_quote in norm_para:
                    quote_found_anywhere = True
                    if para_pages and (para_pages & req_pages):
                        grounding_level = "WIKI_CARD"
                        break

        if grounding_level is None:
            reason = "PAGE_QUOTE_MISMATCH" if quote_found_anywhere else "QUOTE_NOT_FOUND"
            rejected.append({"target_iri": target_iri, "rejection_reason": reason, "raw_item": item})
            continue

        accepted.append(
            {
                "target_iri": target_iri,
                "dimension": dim,
                "severity": sev,
                "finding": str(item.get("finding") or ""),
                "suggested_revision": str(item.get("suggested_revision") or ""),
                "grounding_level": grounding_level,
                "citation": {
                    "source_key": source_key,
                    "page_anchor": page_anchor,
                    "verbatim_quote": quote,
                },
            }
        )

    return accepted, rejected
