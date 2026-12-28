"""L5 Domain Literature & Business Language Audit Engine (v1.1).

Strictly isolated from L1-L4 artifacts (never modifies vv_report.json, manifest.sha256, or dist/*).
Zero third-party RDF/RAG/vector libraries (Python stdlib + pyyaml + Apache Jena arq only).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lit_reviewer import (  # noqa: E402
    MockReviewer,
    OfflineNoopReviewer,
    OpenAICompatibleReviewer,
    parse_page_numbers,
    validate_l5b_findings,
)
from triage import run_arq_json  # noqa: E402

SCHEMA_VERSION = "1.0.0"
EXIT_OK = 0
EXIT_L5_STRICT = 50
EXIT_SYSTEM = 99

NEGATION_BEFORE_RE = re.compile(
    r"(?:严禁|禁止|不得|不能|切忌|不可|不等于|不同于|区别于|并非|而非|不是|独立于|分离于|"
    r"never\s+conflate|distinct\s+from|separate\s+from|not\s+a\b|must\s+not\s+be\s+confused)",
    re.IGNORECASE,
)
ADVERSATIVE_RE = re.compile(
    r"(?:而是|而应|实为|属于|就是|but\s+rather|instead\s+is)",
    re.IGNORECASE,
)
NEGATION_AFTER_RE = re.compile(
    r"(?:混淆|混为一谈|不同|分离|隔离|解耦|not\s+be\s+confused)",
    re.IGNORECASE,
)


def parse_front_matter(md_path: Path) -> tuple[dict[str, Any] | None, str, str | None]:
    """Parse YAML front-matter from a Markdown file. Returns (meta, body, error)."""
    text = md_path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return None, text, "Missing YAML front-matter delimiter '---'"
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None, text, "Unterminated YAML front-matter"
    try:
        meta = yaml.safe_load(parts[1])
        if not isinstance(meta, dict):
            return None, parts[2], "YAML front-matter must be a mapping"
        return meta, parts[2], None
    except Exception as exc:
        return None, parts[2], f"YAML parse error: {exc}"


def split_paragraphs(md_body: str) -> list[str]:
    """Split markdown body into non-empty paragraphs / list items for page-quote & BM25 matching."""
    paras: list[str] = []
    buf: list[str] = []
    for line in md_body.splitlines():
        s = line.strip()
        if not s:
            if buf:
                paras.append(" ".join(buf))
                buf = []
        elif s.startswith(("- ", "* ")) or re.match(r"^\d+\.\s+", s) or s.startswith("#"):
            if buf:
                paras.append(" ".join(buf))
                buf = []
            paras.append(s)
        else:
            buf.append(s)
    if buf:
        paras.append(" ".join(buf))
    return paras


def tokenize_bilingual(text: str) -> list[str]:
    """Lightweight deterministic bilingual tokenizer (lowercase English words + Chinese 2-grams)."""
    tokens: list[str] = []
    for w in re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{1,}", text.lower()):
        tokens.append(w)
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        for i in range(len(seg) - 1):
            tokens.append(seg[i : i + 2])
    return tokens


def is_negated_in_sentence(sentence: str, term: str) -> bool:
    """
    Directional negation check (C2 fix):
    - Sentence is split ONLY on terminal punctuation / semicolons (NEVER commas).
    - Exempts ONLY when:
      1) An anti-collapse negation cue precedes `term` AND no adversative flip ('而是/属于/but rather')
         appears between that cue and `term`; OR
      2) A close post-negation/confusion cue ('混淆/不同/分离/隔离/解耦') appears within 0..8 chars after `term`.
    """
    for m in re.finditer(re.escape(term), sentence, re.IGNORECASE):
        before = sentence[: m.start()]
        after = sentence[m.end() : m.end() + 12]

        # Check immediate post-negation (e.g., "行政区划混淆")
        if NEGATION_AFTER_RE.search(after):
            continue

        # Check preceding negation cue without adversative flip
        neg_matches = list(NEGATION_BEFORE_RE.finditer(before))
        if neg_matches:
            last_neg = neg_matches[-1]
            between = before[last_neg.end() :]
            if not ADVERSATIVE_RE.search(between):
                continue

        # Found at least one un-negated (affirmative) occurrence
        return False
    return True


def check_term_conflation(text: str, term: str, allow_when_negated: bool) -> bool:
    """Return True if `text` conflates `term` affirmatively (violation)."""
    if not text or not re.search(re.escape(term), text, re.IGNORECASE):
        return False
    if not allow_when_negated:
        return True
    sentences = [s.strip() for s in re.split(r"[。！？；.!?;]+", text) if s.strip()]
    for sent in sentences:
        if re.search(re.escape(term), sent, re.IGNORECASE):
            if not is_negated_in_sentence(sent, term):
                return True
    return False


def resolve_ontology_inputs(root: Path, explicit_input: Path | None) -> tuple[list[Path], str]:
    """3-tier input fallback: --input -> reports/inferred_merged.ttl -> modules/*.ttl."""
    if explicit_input is not None:
        p = explicit_input.resolve() if explicit_input.is_absolute() else (root / explicit_input).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Explicit --input file not found: {p}")
        return [p], p.relative_to(root).as_posix() if p.is_relative_to(root) else str(p)

    inferred = (root / "reports" / "inferred_merged.ttl").resolve()
    if inferred.is_file():
        return [inferred], "reports/inferred_merged.ttl"

    mod_dir = root / "modules"
    mods = sorted(mod_dir.glob("*.ttl")) if mod_dir.is_dir() else []
    if not mods:
        raise FileNotFoundError(f"No ontology TTL inputs found under {mod_dir}")
    return mods, "modules/*.ttl"


def load_ontology_entities(
    input_files: list[Path],
    owned_prefixes: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Query ontology classes & properties with full xml:lang labels, comments, and provenance via Jena arq."""
    q = """
    PREFIX owl: <http://www.w3.org/2002/07/owl#>
    PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
    PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
    PREFIX dcterms: <http://purl.org/dc/terms/>
    PREFIX prov: <http://www.w3.org/ns/prov#>
    SELECT DISTINCT ?iri ?etype ?label ?comment ?source WHERE {
      ?iri a ?etype .
      FILTER(?etype IN (owl:Class, owl:ObjectProperty, owl:DatatypeProperty, owl:AnnotationProperty))
      FILTER(isIRI(?iri) && ?iri != owl:Thing && ?iri != owl:Nothing)
      FILTER NOT EXISTS { ?iri owl:deprecated true }
      OPTIONAL { ?iri rdfs:label ?label }
      OPTIONAL { ?iri rdfs:comment|skos:definition ?comment }
      OPTIONAL { ?iri dcterms:source|rdfs:seeAlso|prov:wasDerivedFrom ?source }
    }
    ORDER BY ?iri
    """
    rows = run_arq_json(input_files, q).get("results", {}).get("bindings", [])
    agg: dict[str, dict[str, Any]] = {}
    for r in rows:
        iri = r["iri"]["value"]
        if owned_prefixes and not iri.startswith(owned_prefixes):
            continue
        etype = r["etype"]["value"].rsplit("#", 1)[-1]
        if iri not in agg:
            local = iri.rsplit("/", 1)[-1].rsplit("#", 1)[-1]
            agg[iri] = {
                "iri": iri,
                "local_name": local,
                "entity_type": etype,
                "labels": [],
                "labels_by_lang": defaultdict(set),
                "comments": set(),
                "sources": set(),
            }
        if "label" in r:
            val = r["label"]["value"]
            lang = r["label"].get("xml:lang", "")
            agg[iri]["labels_by_lang"][lang].add(val)
        if "comment" in r:
            agg[iri]["comments"].add(r["comment"]["value"])
        if "source" in r:
            agg[iri]["sources"].add(r["source"]["value"])

    result: list[dict[str, Any]] = []
    for iri in sorted(agg.keys()):
        e = agg[iri]
        labels_list = []
        for lang in sorted(e["labels_by_lang"].keys()):
            for val in sorted(e["labels_by_lang"][lang]):
                labels_list.append({"value": val, "lang": lang})
        result.append(
            {
                "iri": iri,
                "local_name": e["local_name"],
                "entity_type": e["entity_type"],
                "labels": labels_list,
                "comments": sorted(e["comments"]),
                "sources": sorted(e["sources"]),
            }
        )
    return result


def load_and_check_literature(
    lit_dir: Path,
    glossary_path: Path,
) -> tuple[
    dict[str, Any],
    dict[str, dict[str, Any]],
    dict[str, list[str]],
    list[dict[str, Any]],
    dict[str, list[str]],
    list[dict[str, Any]],
]:
    """Step 0: Whitelist-only Literature Meta-Hygiene on books/*.md, concepts/*.md, glossary.yaml."""
    meta_errors: list[dict[str, str]] = []
    books_meta: dict[str, dict[str, Any]] = {}
    books_paragraphs: dict[str, list[str]] = {}
    concepts_list: list[dict[str, Any]] = []
    concept_paragraphs_by_book: dict[str, list[str]] = defaultdict(list)
    glossary_terms: list[dict[str, Any]] = []

    books_dir = lit_dir / "books"
    concepts_dir = lit_dir / "concepts"

    if not books_dir.is_dir():
        meta_errors.append({"file": str(books_dir), "reason": "Missing literature/books/ directory"})
    else:
        for bp in sorted(books_dir.glob("*.md")):
            fm, body, err = parse_front_matter(bp)
            rel = bp.relative_to(lit_dir).as_posix()
            if err or fm is None:
                meta_errors.append({"file": rel, "reason": err or "Invalid front-matter"})
                continue
            if fm.get("type") != "book":
                meta_errors.append({"file": rel, "reason": f"Expected type: book, got {fm.get('type')!r}"})
            key = fm.get("key")
            if key != bp.stem:
                meta_errors.append({"file": rel, "reason": f"Front-matter key {key!r} != filename stem {bp.stem!r}"})
            if not fm.get("title"):
                meta_errors.append({"file": rel, "reason": "Missing required front-matter field 'title'"})
            pdf_pages = fm.get("pdf_pages")
            if not isinstance(pdf_pages, int) or pdf_pages <= 0:
                meta_errors.append({"file": rel, "reason": f"pdf_pages must be positive int, got {pdf_pages!r}"})
                continue
            books_meta[str(key)] = {
                "key": str(key),
                "title": str(fm.get("title", "")),
                "authors": str(fm.get("authors", "")),
                "year_or_edition": str(fm.get("year_or_edition", "")),
                "pdf_pages": pdf_pages,
                "file": rel,
            }
            books_paragraphs[str(key)] = split_paragraphs(body)

    if concepts_dir.is_dir():
        for cp in sorted(concepts_dir.glob("*.md")):
            fm, body, err = parse_front_matter(cp)
            rel = cp.relative_to(lit_dir).as_posix()
            if err or fm is None:
                meta_errors.append({"file": rel, "reason": err or "Invalid front-matter"})
                continue
            if fm.get("type") != "concept":
                meta_errors.append({"file": rel, "reason": f"Expected type: concept, got {fm.get('type')!r}"})
            title = str(fm.get("title") or "").strip()
            if not title:
                meta_errors.append({"file": rel, "reason": "Missing required front-matter field 'title'"})
            sources = fm.get("sources")
            if not isinstance(sources, list) or not sources:
                meta_errors.append({"file": rel, "reason": "Concept front-matter 'sources' must be a non-empty list"})
                sources = []
            for sk in sources:
                if str(sk) not in books_meta:
                    meta_errors.append({"file": rel, "reason": f"Concept references unknown book key: {sk}"})
            aliases = fm.get("aliases") or []
            if not isinstance(aliases, list):
                aliases = []
            paras = split_paragraphs(body)
            concepts_list.append(
                {
                    "stem": cp.stem,
                    "title": title,
                    "aliases": [str(a) for a in aliases],
                    "sources": [str(s) for s in sources],
                    "file": rel,
                    "paragraphs": paras,
                }
            )
            for sk in sources:
                concept_paragraphs_by_book[str(sk)].extend(paras)

    if glossary_path.is_file():
        g_raw = yaml.safe_load(glossary_path.read_text(encoding="utf-8")) or {}
        terms = g_raw.get("terms") or []
        if not isinstance(terms, list):
            meta_errors.append({"file": glossary_path.name, "reason": "glossary.yaml 'terms' must be a list"})
        else:
            for t in terms:
                if not isinstance(t, dict):
                    continue
                tid = str(t.get("term_id") or "UNKNOWN")
                for cit in t.get("citations") or []:
                    ck = str(cit.get("key") or "")
                    cpages = str(cit.get("pages") or "")
                    if ck not in books_meta:
                        meta_errors.append(
                            {"file": glossary_path.name, "reason": f"Term {tid} cites unknown book key: {ck}"}
                        )
                        continue
                    pnums = parse_page_numbers(cpages)
                    max_p = books_meta[ck]["pdf_pages"]
                    if not pnums or min(pnums) < 1 or max(pnums) > max_p:
                        meta_errors.append(
                            {
                                "file": glossary_path.name,
                                "reason": f"Term {tid} cites out-of-range pages '{cpages}' for {ck} (max {max_p})",
                            }
                        )
                glossary_terms.append(t)

    meta_hygiene = {
        "status": "PASS" if not meta_errors else "FAIL",
        "books_indexed": len(books_meta),
        "concepts_indexed": len(concepts_list),
        "glossary_terms": len(glossary_terms),
        "errors": meta_errors,
    }
    return (
        meta_hygiene,
        books_meta,
        books_paragraphs,
        concepts_list,
        concept_paragraphs_by_book,
        glossary_terms,
    )


def run_l5a_checks(
    entities: list[dict[str, Any]],
    glossary_terms: list[dict[str, Any]],
    concepts_list: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Step 1: Deterministic L5a business-language audit rules (zero LLM)."""
    findings: list[dict[str, Any]] = []

    iri_to_term: dict[str, dict[str, Any]] = {}
    for t in glossary_terms:
        for iri in t.get("mapped_ontology_iris") or []:
            iri_to_term[str(iri)] = t

    for ent in entities:
        iri = ent["iri"]
        etype = ent["entity_type"]
        is_class = etype == "Class"
        labels = ent["labels"]
        comments = ent["comments"]
        sources = ent["sources"]
        joined_comment = " ".join(comments).strip()
        term = iri_to_term.get(iri)
        cits = (term.get("citations") or []) if term else []

        # 1. DEFINITION_QUALITY
        if not joined_comment:
            findings.append(
                {
                    "rule": "DEFINITION_QUALITY",
                    "severity": "ERROR" if is_class else "WARN",
                    "target_iri": iri,
                    "message": f"{etype} 缺失业务定义 (rdfs:comment / skos:definition)",
                    "citations": cits,
                }
            )
        else:
            compact = re.sub(r"\s+", "", joined_comment)
            has_cjk = bool(re.search(r"[\u4e00-\u9fff]", compact))
            too_short = len(compact) < 8 if has_cjk else len(compact) < 20
            label_norms = {re.sub(r"[\s:：()（）]+", "", lb["value"].lower()) for lb in labels}
            comment_norm = re.sub(r"[\s:：()（）.。]+", "", joined_comment.lower())
            is_circular = comment_norm in label_norms
            if too_short or is_circular:
                findings.append(
                    {
                        "rule": "DEFINITION_QUALITY",
                        "severity": "ERROR" if is_class else "WARN",
                        "target_iri": iri,
                        "message": f"{etype} 定义过短或为循环定义: '{joined_comment}'",
                        "citations": cits,
                    }
                )
            elif term:
                for diff_group in term.get("required_differentiators") or []:
                    any_of = diff_group.get("any_of") or []
                    if any_of and not any(k.lower() in joined_comment.lower() for k in any_of):
                        findings.append(
                            {
                                "rule": "DEFINITION_QUALITY",
                                "severity": "WARN",
                                "target_iri": iri,
                                "message": f"定义缺少权威文献强调的核心区分词（建议包含其一: {', '.join(any_of)}）",
                                "citations": cits,
                            }
                        )

        # 2. TERM_CONFLATION (with directional negation exemption)
        if term and joined_comment:
            for fc in term.get("forbidden_conflations") or []:
                bad_term = str(fc.get("term") or "")
                allow_neg = bool(fc.get("allow_when_negated", True))
                if bad_term and check_term_conflation(joined_comment, bad_term, allow_neg):
                    findings.append(
                        {
                            "rule": "TERM_CONFLATION",
                            "severity": "ERROR",
                            "target_iri": iri,
                            "message": f"业务定义疑似与禁止混用概念 '{bad_term}' 发生语义坍缩（未检测到有效反坍缩否定边界）",
                            "citations": cits,
                        }
                    )

        # 3. BILINGUAL_LABEL_GAP
        langs = {lb["lang"].lower() for lb in labels}
        has_zh = any(l.startswith("zh") for l in langs) or any(
            re.search(r"[\u4e00-\u9fff]", lb["value"]) for lb in labels
        )
        has_en = any(l.startswith("en") for l in langs) or any(
            re.search(r"[a-zA-Z]{2,}", lb["value"]) for lb in labels
        )
        if not (has_zh and has_en):
            findings.append(
                {
                    "rule": "BILINGUAL_LABEL_GAP",
                    "severity": "WARN",
                    "target_iri": iri,
                    "message": f"{etype} 缺少完整中英文双语 rdfs:label（当前: {[lb['value'] for lb in labels]}）",
                    "citations": cits,
                }
            )
        elif term:
            label_vals = {lb["value"] for lb in labels}
            can_en = str(term.get("canonical_en") or "")
            can_zh = str(term.get("canonical_zh") or "")
            if can_en and can_en not in label_vals and can_zh and can_zh not in label_vals:
                findings.append(
                    {
                        "rule": "BILINGUAL_LABEL_GAP",
                        "severity": "WARN",
                        "target_iri": iri,
                        "message": f"标签偏离权威术语表推荐名（推荐: {can_zh} / {can_en}）",
                        "citations": cits,
                    }
                )

        # 4. PROVENANCE_GAP (INFO only)
        if is_class and not sources:
            findings.append(
                {
                    "rule": "PROVENANCE_GAP",
                    "severity": "INFO",
                    "target_iri": iri,
                    "message": "Class 缺少 dcterms:source / rdfs:seeAlso / prov:wasDerivedFrom 学术文献溯源注解",
                    "citations": cits,
                }
            )

    # 5. COVERAGE_GAP (literature concepts vs ontology vocabulary)
    ont_corpus = " ".join(
        part
        for ent in entities
        for part in ([ent["local_name"]] + [lb["value"] for lb in ent["labels"]] + ent["comments"])
    ).lower()
    for c in concepts_list:
        probe_terms = [c["title"]] + c["aliases"]
        matched = any(pt.lower() in ont_corpus for pt in probe_terms if len(pt.strip()) >= 2)
        if not matched:
            findings.append(
                {
                    "rule": "COVERAGE_GAP",
                    "severity": "INFO",
                    "target_iri": f"literature://concepts/{c['stem']}",
                    "message": f"权威文献概念页《{c['title']}》（别名: {', '.join(c['aliases'][:5])}）在当前本体中未检出对应建模概念",
                    "citations": [{"key": s, "pages": "concept-card"} for s in c["sources"][:2]],
                }
            )

    return findings


def build_evidence_bundle(
    entities: list[dict[str, Any]],
    glossary_terms: list[dict[str, Any]],
    books_paragraphs: dict[str, list[str]],
    concepts_list: list[dict[str, Any]],
    top_k: int = 3,
) -> dict[str, list[dict[str, Any]]]:
    """Step 2: Deterministic lightweight BM25 + glossary/alias evidence retriever (zero external libs)."""
    docs: list[dict[str, Any]] = []
    for bk, paras in sorted(books_paragraphs.items()):
        for idx, p in enumerate(paras):
            toks = tokenize_bilingual(p)
            if toks:
                docs.append({"doc_key": bk, "source_type": "book", "para_idx": idx, "text": p, "tokens": toks})
    for c in sorted(concepts_list, key=lambda x: x["stem"]):
        for idx, p in enumerate(c["paragraphs"]):
            toks = tokenize_bilingual(p)
            if toks:
                docs.append(
                    {
                        "doc_key": c["sources"][0] if c["sources"] else c["stem"],
                        "concept_stem": c["stem"],
                        "source_type": "concept",
                        "para_idx": idx,
                        "text": p,
                        "tokens": toks,
                    }
                )

    if not docs:
        return {}

    n_docs = len(docs)
    df: Counter[str] = Counter()
    postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
    doc_lens = [len(d["tokens"]) for d in docs]
    avgdl = sum(doc_lens) / n_docs
    for idx, d in enumerate(docs):
        c = Counter(d["tokens"])
        for tok, freq in c.items():
            df[tok] += 1
            postings[tok].append((idx, freq))
    idf_map = {
        tok: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))
        for tok, freq in df.items()
    }

    iri_to_term = {
        str(iri): t for t in glossary_terms for iri in (t.get("mapped_ontology_iris") or [])
    }

    bundle: dict[str, list[dict[str, Any]]] = {}
    k1, b = 1.5, 0.75
    k1_plus_1 = k1 + 1.0
    len_norms = [k1 * (1.0 - b + b * dl / avgdl) for dl in doc_lens]
    for ent in entities:
        q_parts = [ent["local_name"]] + [lb["value"] for lb in ent["labels"]] + ent["comments"]
        preferred_books: set[str] = set()
        if ent["iri"] in iri_to_term:
            t = iri_to_term[ent["iri"]]
            q_parts.extend([str(t.get("canonical_en", "")), str(t.get("canonical_zh", ""))])
            q_parts.extend([str(a) for a in (t.get("aliases") or [])])
            preferred_books.update(str(c.get("key", "")) for c in (t.get("citations") or []))
        q_toks = set(tokenize_bilingual(" ".join(q_parts)))
        if not q_toks:
            continue

        scores: dict[int, float] = {}
        for qt in q_toks:
            post = postings.get(qt)
            if not post:
                continue
            idf = idf_map[qt]
            for idx, f in post:
                scores[idx] = scores.get(idx, 0.0) + idf * (f * k1_plus_1) / (f + len_norms[idx])

        scored: list[tuple[float, str, int, dict[str, Any]]] = []
        for idx, score in scores.items():
            d = docs[idx]
            if d["doc_key"] in preferred_books:
                score *= 1.35
            scored.append((-score, d["doc_key"], d["para_idx"], d))

        scored.sort(key=lambda x: (x[0], x[1], x[2]))
        bundle[ent["iri"]] = [
            {
                "source_key": s[3]["doc_key"],
                "source_type": s[3]["source_type"],
                "score": round(-s[0], 4),
                "snippet": s[3]["text"][:400],
            }
            for s in scored[:top_k]
        ]

    return bundle


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render human-readable Chinese Markdown audit report."""
    mh = report["meta_hygiene"]
    s = report["l5a_summary"]
    lines = [
        "# L5 领域文献与业务语言审计报告",
        "",
        f"- **运行时间 (UTC)**：`{report['run_id']}`",
        f"- **输入本体源**：`{report['input_source']}`",
        f"- **运行模式**：`llm_mode={report['llm_mode']}` · `strict={report['strict']}`",
        f"- **最终状态**：**`{report['status']}`**（`exit_code={report['exit_code']}`）",
        "",
        "## 一、文献库健康度（Meta-Hygiene）",
        f"- 状态：`{mh['status']}` · 索引书籍/论文卡：**{mh['books_indexed']}** · 概念页：**{mh['concepts_indexed']}** · 权威术语表：**{mh['glossary_terms']}** · 断链/越界错：**{len(mh['errors'])}**",
        "",
    ]
    if mh["errors"]:
        lines.append("| 文件 | 错误原因 |")
        lines.append("|---|---|")
        for e in mh["errors"]:
            lines.append(f"| `{e['file']}` | {e['reason']} |")
        lines.append("")

    lines.extend(
        [
            "## 二、L5a 确定性业务语言检查汇总",
            f"- 审计自有实体数：**{s['entities_audited']}** · `ERROR`: **{s['errors']}** · `WARN`: **{s['warnings']}** · `INFO`: **{s['infos']}**",
            "",
        ]
    )

    if report["l5a_findings"]:
        lines.append("| 级别 | 规则 | 目标实体 | 说明 | 文献依据 |")
        lines.append("|---|---|---|---|---|")
        for f in report["l5a_findings"]:
            c_parts = []
            for c in f.get("citations", []):
                pg = str(c.get("pages", ""))
                pg_fmt = f"p.{pg}" if (pg and pg[0].isdigit()) else pg
                c_parts.append(f"[{c['key']} {pg_fmt}]".strip())
            c_str = ", ".join(c_parts) or "—"
            lines.append(f"| `{f['severity']}` | `{f['rule']}` | `{f['target_iri']}` | {f['message']} | {c_str} |")
        lines.append("")

    lines.extend(
        [
            "## 三、L5b 强引用 LLM 深度语审结果",
            f"- 通过强绑定校验门：**{len(report['l5b_findings'])}** 条 · 拦截未落地/幻觉建议：**{len(report['rejected_ungrounded_findings'])}** 条",
            "",
        ]
    )
    if report["l5b_findings"]:
        lines.append("| 严重度 | 维度 | 目标实体 | 审查意见 | 建议修改 | 锚定出处 |")
        lines.append("|---|---|---|---|---|---|")
        for f in report["l5b_findings"]:
            cit = f["citation"]
            lines.append(
                f"| `{f['severity']}` | `{f['dimension']}` | `{f['target_iri']}` | {f['finding']} | "
                f"{f['suggested_revision']} | `{cit['source_key']} {cit['page_anchor']}` (`{f['grounding_level']}`) |"
            )
        lines.append("")

    if report["rejected_ungrounded_findings"]:
        lines.append("### 已拦截的幻觉/未锚定建议（Citation Grounding Gate）")
        lines.append("| 目标实体 | 拒收原因 |")
        lines.append("|---|---|")
        for r in report["rejected_ungrounded_findings"]:
            lines.append(f"| `{r['target_iri']}` | `{r['rejection_reason']}` |")
        lines.append("")

    return "\n".join(lines) + "\n"


def run_lit_audit(
    root: Path,
    input_path: Path | None = None,
    config_path: Path | None = None,
    report_dir: Path | None = None,
    llm_mode: str = "offline",
    mock_file: Path | None = None,
    strict: bool = False,
) -> int:
    root = root.resolve()
    cfg_path = (config_path or (root / "vv_config.yaml")).resolve()
    rep_dir = (report_dir or (root / "reports")).resolve()
    rep_dir.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "llm_mode": llm_mode,
        "strict": strict,
        "status": "FAIL",
        "exit_code": EXIT_SYSTEM,
        "input_source": "",
        "system_error": None,
        "meta_hygiene": {
            "status": "FAIL",
            "books_indexed": 0,
            "concepts_indexed": 0,
            "glossary_terms": 0,
            "errors": [],
        },
        "l5a_summary": {"entities_audited": 0, "errors": 0, "warnings": 0, "infos": 0},
        "l5a_findings": [],
        "l5b_findings": [],
        "rejected_ungrounded_findings": [],
    }

    exit_code = EXIT_SYSTEM
    try:
        if shutil.which("arq") is None:
            raise RuntimeError("Apache Jena 'arq' CLI not found on PATH")

        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        cfg = cfg or {}
        lit_cfg = cfg.get("literature") or {}
        owned_prefixes = tuple(cfg.get("owned_namespace_prefixes") or [])

        lit_dir = (root / lit_cfg.get("literature_dir", "literature")).resolve()
        glossary_path = (root / lit_cfg.get("glossary_path", "literature/glossary.yaml")).resolve()
        raw_dir = lit_dir / "raw"

        # Step 0: Literature Meta-Hygiene
        (
            meta_hygiene,
            books_meta,
            books_paragraphs,
            concepts_list,
            concept_paragraphs_by_book,
            glossary_terms,
        ) = load_and_check_literature(lit_dir, glossary_path)
        report["meta_hygiene"] = meta_hygiene

        # Resolve ontology input with 3-tier fallback
        input_files, input_source = resolve_ontology_inputs(root, input_path)
        report["input_source"] = input_source

        # Load entities via Apache Jena arq
        entities = load_ontology_entities(input_files, owned_prefixes)

        # Step 1: L5a Deterministic Business Language Audit
        l5a_findings = run_l5a_checks(entities, glossary_terms, concepts_list)
        err_cnt = sum(1 for f in l5a_findings if f["severity"] == "ERROR")
        warn_cnt = sum(1 for f in l5a_findings if f["severity"] == "WARN")
        info_cnt = sum(1 for f in l5a_findings if f["severity"] == "INFO")
        report["l5a_findings"] = l5a_findings
        report["l5a_summary"] = {
            "entities_audited": len(entities),
            "errors": err_cnt,
            "warnings": warn_cnt,
            "infos": info_cnt,
        }

        # Step 2: Deterministic Evidence Bundle
        evidence_bundle = build_evidence_bundle(entities, glossary_terms, books_paragraphs, concepts_list)
        (rep_dir / "literature_evidence.json").write_text(
            json.dumps(evidence_bundle, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # Step 3: L5b Reviewer + Page-Quote Strong Binding Gate
        if llm_mode == "offline":
            reviewer: Any = OfflineNoopReviewer()
        elif llm_mode == "mock":
            if mock_file is None:
                raise ValueError("--mock-file is required when --llm-mode mock")
            reviewer = MockReviewer(mock_file)
        elif llm_mode == "live":
            reviewer = OpenAICompatibleReviewer()
        else:
            raise ValueError(f"Unsupported llm_mode: {llm_mode}")

        raw_l5b = reviewer.review(entities, evidence_bundle)
        valid_iris = {e["iri"] for e in entities}
        accepted_l5b, rejected_l5b = validate_l5b_findings(
            raw_findings=raw_l5b,
            valid_target_iris=valid_iris,
            books_meta=books_meta,
            books_paragraphs=books_paragraphs,
            concept_paragraphs_by_book=concept_paragraphs_by_book,
            raw_dir=raw_dir if raw_dir.is_dir() else None,
        )
        report["l5b_findings"] = accepted_l5b
        report["rejected_ungrounded_findings"] = rejected_l5b

        has_hard_error = meta_hygiene["status"] != "PASS" or err_cnt > 0
        if strict and has_hard_error:
            exit_code = EXIT_L5_STRICT
        else:
            exit_code = EXIT_OK
        return exit_code

    except Exception as exc:
        report["system_error"] = f"{type(exc).__name__}: {exc}"
        exit_code = EXIT_SYSTEM
        return exit_code

    finally:
        report["exit_code"] = exit_code
        report["status"] = "PASS" if exit_code == EXIT_OK else "FAIL"
        try:
            (rep_dir / "literature_audit.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            (rep_dir / "literature_audit.md").write_text(
                render_markdown_report(report),
                encoding="utf-8",
            )
        except Exception as persist_exc:
            print(f"[lit_audit] WARNING: Failed writing audit reports: {persist_exc}", file=sys.stderr)


def run_l5_self_tests(repo_root: Path) -> int:
    """Execute all 8 sandboxed L5 red/blue adversarial self-test scenarios."""
    base_book = """---
type: book
key: zoltners1983-territory-alignment
title: "Sales Territory Alignment: A Review and Model"
authors: "Andris A. Zoltners, Prabhakant Sinha"
year_or_edition: "Management Science (1983)"
pdf_pages: 22
---
# Sales Territory Alignment
- p.2-3 销售辖区对齐问题可视为把小的地理销售覆盖单元(SCU)归组为销售辖区，平衡工作量与潜力。
- p.20 结论：最优化结果几乎从不被原样实施，经理会考虑最小化扰动。
"""
    base_concept = """---
type: concept
title: 销售辖区设计（Sales Territory Design）
aliases: [territory alignment, 辖区对齐, SCU]
sources: [zoltners1983-territory-alignment]
---
# 销售辖区设计
- 奠基定义：销售辖区对齐问题可视为把小的地理销售覆盖单元归组为更大的销售辖区（zoltners1983-territory-alignment, p.2-3）。
"""
    base_glossary = """schema_version: "1.0.0"
terms:
  - term_id: "SALES_TERRITORY"
    canonical_en: "SalesTerritory"
    canonical_zh: "销售责任辖区"
    aliases: ["Territory"]
    mapped_ontology_iris:
      - "prism://ontology/outlet/Territory"
    required_differentiators:
      - any_of: ["责任", "工作量", "潜力"]
    forbidden_conflations:
      - term: "行政区划"
        allow_when_negated: true
    citations:
      - key: "zoltners1983-territory-alignment"
        pages: "2-3"
"""
    base_cfg = """owned_namespace_prefixes:
  - "prism://ontology/"
"""
    good_ttl = """@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix prism-outlet: <prism://ontology/outlet/> .

prism-outlet:Territory a owl:Class ;
    rdfs:label "销售责任辖区"@zh , "SalesTerritory"@en ;
    rdfs:comment "企业销售管理责任单元，平衡工作量与潜力，严禁与国家法定行政区划混淆。" .
"""

    def make_sb(tmp: Path, ttl: str = good_ttl, glossary: str = base_glossary, make_inferred: bool = True) -> Path:
        sb = tmp / "ws"
        (sb / "literature" / "books").mkdir(parents=True)
        (sb / "literature" / "concepts").mkdir(parents=True)
        (sb / "modules").mkdir(parents=True)
        (sb / "reports").mkdir(parents=True)
        (sb / "vv_config.yaml").write_text(base_cfg, encoding="utf-8")
        (sb / "literature" / "books" / "zoltners1983-territory-alignment.md").write_text(base_book, encoding="utf-8")
        (sb / "literature" / "concepts" / "sales-territory-design.md").write_text(base_concept, encoding="utf-8")
        (sb / "literature" / "glossary.yaml").write_text(glossary, encoding="utf-8")
        (sb / "modules" / "outlet.ttl").write_text(ttl, encoding="utf-8")
        if make_inferred:
            (sb / "reports" / "inferred_merged.ttl").write_text(ttl, encoding="utf-8")
        return sb

    cases = [
        "l5_positive",
        "l5_negative_conflation",
        "l5_positive_negation_safe",
        "l5_negative_broken_literature",
        "l5_negative_hallucinated_citation",
        "l5_negative_page_quote_mismatch",
        "l5_positive_grounded_llm",
        "l5_clean_repo_fallback",
    ]
    failures: list[str] = []
    print(f"=== Running L5 Literature & Business Language Red/Blue Self-Test Suite ({len(cases)} scenarios) ===", flush=True)

    for name in cases:
        with tempfile.TemporaryDirectory(prefix=f"ovv_l5_{name}_") as td_s:
            td = Path(td_s)
            ok = False
            detail = ""

            if name == "l5_positive":
                sb = make_sb(td)
                rc = run_lit_audit(sb, strict=True)
                rep = json.loads((sb / "reports" / "literature_audit.json").read_text(encoding="utf-8"))
                ok = rc == 0 and rep["l5a_summary"]["errors"] == 0 and (sb / "reports" / "literature_audit.md").is_file()
                detail = f"rc={rc}, errors={rep['l5a_summary']['errors']}"

            elif name == "l5_negative_conflation":
                bad_ttl = """@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix prism-outlet: <prism://ontology/outlet/> .

prism-outlet:Territory a owl:Class ;
    rdfs:label "销售责任辖区"@zh , "SalesTerritory"@en ;
    rdfs:comment "不是普通区域而是国家法定行政区划。属于行政区划而非临时分区。" .
"""
                sb = make_sb(td, ttl=bad_ttl)
                rc = run_lit_audit(sb, strict=True)
                rep = json.loads((sb / "reports" / "literature_audit.json").read_text(encoding="utf-8"))
                rules = [f["rule"] for f in rep["l5a_findings"] if f["severity"] == "ERROR"]
                ok = rc == EXIT_L5_STRICT and "TERM_CONFLATION" in rules
                detail = f"rc={rc}, error_rules={rules}"

            elif name == "l5_positive_negation_safe":
                long_neg_ttl = """@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix prism-outlet: <prism://ontology/outlet/> .

prism-outlet:Territory a owl:Class ;
    rdfs:label "销售责任辖区"@zh , "SalesTerritory"@en ;
    rdfs:comment "企业销售责任单元，严禁将其视为国家法定、省市县级的行政区划。" .
"""
                sb = make_sb(td, ttl=long_neg_ttl)
                rc = run_lit_audit(sb, strict=True)
                rep = json.loads((sb / "reports" / "literature_audit.json").read_text(encoding="utf-8"))
                confl = [f for f in rep["l5a_findings"] if f["rule"] == "TERM_CONFLATION"]
                ok = rc == 0 and len(confl) == 0
                detail = f"rc={rc}, conflations={len(confl)}"

            elif name == "l5_negative_broken_literature":
                bad_g = base_glossary.replace('pages: "2-3"', 'pages: "999"')
                sb = make_sb(td, glossary=bad_g)
                rc = run_lit_audit(sb, strict=True)
                rep = json.loads((sb / "reports" / "literature_audit.json").read_text(encoding="utf-8"))
                ok = rc == EXIT_L5_STRICT and rep["meta_hygiene"]["status"] == "FAIL"
                detail = f"rc={rc}, meta_errors={len(rep['meta_hygiene']['errors'])}"

            elif name == "l5_negative_hallucinated_citation":
                sb = make_sb(td)
                mock_f = td / "mock_bad.json"
                mock_f.write_text(
                    json.dumps(
                        [
                            {
                                "target_iri": "prism://ontology/outlet/Territory",
                                "dimension": "BOUNDARY_FIDELITY",
                                "severity": "HIGH",
                                "finding": "fake book",
                                "suggested_revision": "fix",
                                "citation": {"source_key": "nonexistent-book", "page_anchor": "p.2", "verbatim_quote": "销售辖区对齐问题可视为把小的地理销售覆盖单元"},
                            },
                            {
                                "target_iri": "prism://ontology/outlet/Territory",
                                "dimension": "BOUNDARY_FIDELITY",
                                "severity": "HIGH",
                                "finding": "page out of range",
                                "suggested_revision": "fix",
                                "citation": {"source_key": "zoltners1983-territory-alignment", "page_anchor": "p.999", "verbatim_quote": "销售辖区对齐问题可视为把小的地理销售覆盖单元"},
                            },
                            {
                                "target_iri": "prism://ontology/outlet/Territory",
                                "dimension": "BOUNDARY_FIDELITY",
                                "severity": "HIGH",
                                "finding": "fabricated quote",
                                "suggested_revision": "fix",
                                "citation": {"source_key": "zoltners1983-territory-alignment", "page_anchor": "p.2", "verbatim_quote": "这是一段完全编造出来在文献中根本不存在的假引文"},
                            },
                            {
                                "target_iri": "prism://ontology/outlet/GhostClass",
                                "dimension": "BOUNDARY_FIDELITY",
                                "severity": "HIGH",
                                "finding": "unknown iri",
                                "suggested_revision": "fix",
                                "citation": {"source_key": "zoltners1983-territory-alignment", "page_anchor": "p.2", "verbatim_quote": "销售辖区对齐问题可视为把小的地理销售覆盖单元"},
                            },
                        ],
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                rc = run_lit_audit(sb, llm_mode="mock", mock_file=mock_f)
                rep = json.loads((sb / "reports" / "literature_audit.json").read_text(encoding="utf-8"))
                reasons = {r["rejection_reason"] for r in rep["rejected_ungrounded_findings"]}
                ok = (
                    rc == 0
                    and len(rep["l5b_findings"]) == 0
                    and len(rep["rejected_ungrounded_findings"]) == 4
                    and reasons == {"UNKNOWN_SOURCE_KEY", "PAGE_OUT_OF_RANGE", "QUOTE_NOT_FOUND", "UNKNOWN_TARGET_IRI"}
                )
                detail = f"rc={rc}, accepted={len(rep['l5b_findings'])}, rejected_reasons={sorted(reasons)}"

            elif name == "l5_negative_page_quote_mismatch":
                sb = make_sb(td)
                mock_f = td / "mock_mismatch.json"
                mock_f.write_text(
                    json.dumps(
                        [
                            {
                                "target_iri": "prism://ontology/outlet/Territory",
                                "dimension": "BOUNDARY_FIDELITY",
                                "severity": "HIGH",
                                "finding": "real quote from p.2-3 mislabeled as p.20",
                                "suggested_revision": "fix",
                                "citation": {
                                    "source_key": "zoltners1983-territory-alignment",
                                    "page_anchor": "p.20",
                                    "verbatim_quote": "销售辖区对齐问题可视为把小的地理销售覆盖单元",
                                },
                            }
                        ],
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                rc = run_lit_audit(sb, llm_mode="mock", mock_file=mock_f)
                rep = json.loads((sb / "reports" / "literature_audit.json").read_text(encoding="utf-8"))
                reasons = [r["rejection_reason"] for r in rep["rejected_ungrounded_findings"]]
                ok = rc == 0 and len(rep["l5b_findings"]) == 0 and reasons == ["PAGE_QUOTE_MISMATCH"]
                detail = f"rc={rc}, rejected_reasons={reasons}"

            elif name == "l5_positive_grounded_llm":
                sb = make_sb(td)
                mock_f = td / "mock_good.json"
                mock_f.write_text(
                    json.dumps(
                        [
                            {
                                "target_iri": "prism://ontology/outlet/Territory",
                                "dimension": "BOUNDARY_FIDELITY",
                                "severity": "MEDIUM",
                                "finding": "Territory 语义应显式承载 SCU 聚合与工作量/潜力均衡属性",
                                "suggested_revision": "建议增加 SCU 概念与均衡准则属性",
                                "citation": {
                                    "source_key": "zoltners1983-territory-alignment",
                                    "page_anchor": "p.2-3",
                                    "verbatim_quote": "销售辖区对齐问题可视为把小的地理销售覆盖单元",
                                },
                            }
                        ],
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                rc = run_lit_audit(sb, llm_mode="mock", mock_file=mock_f)
                rep = json.loads((sb / "reports" / "literature_audit.json").read_text(encoding="utf-8"))
                ok = (
                    rc == 0
                    and len(rep["l5b_findings"]) == 1
                    and rep["l5b_findings"][0]["grounding_level"] == "WIKI_CARD"
                    and len(rep["rejected_ungrounded_findings"]) == 0
                )
                detail = f"rc={rc}, accepted={len(rep['l5b_findings'])}, grounding={rep['l5b_findings'][0]['grounding_level'] if rep['l5b_findings'] else None}"

            elif name == "l5_clean_repo_fallback":
                sb = make_sb(td, make_inferred=False)
                rc = run_lit_audit(sb, strict=True)
                rep = json.loads((sb / "reports" / "literature_audit.json").read_text(encoding="utf-8"))
                ok = rc == 0 and rep["input_source"] == "modules/*.ttl" and rep["l5a_summary"]["entities_audited"] == 1
                detail = f"rc={rc}, input_source={rep['input_source']}, entities={rep['l5a_summary']['entities_audited']}"

            tag = "PASS" if ok else "FAIL"
            print(f"  [{tag}] {name:<36s} {detail}", flush=True)
            if not ok:
                failures.append(f"{name}: {detail}")

    print(f"=== L5 Self-Test Summary: {len(cases) - len(failures)}/{len(cases)} passed ===", flush=True)
    return 0 if not failures else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="L5 Domain Literature & Business Language Auditor")
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--input", type=Path, default=None)
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--report-dir", type=Path, default=None)
    parser.add_argument("--llm-mode", choices=["offline", "mock", "live"], default="offline")
    parser.add_argument("--mock-file", type=Path, default=None)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        return run_l5_self_tests(args.root.resolve())

    rc = run_lit_audit(
        root=args.root,
        input_path=args.input,
        config_path=args.config,
        report_dir=args.report_dir,
        llm_mode=args.llm_mode,
        mock_file=args.mock_file,
        strict=args.strict,
    )
    print(f"[lit_audit] Finished llm_mode={args.llm_mode} strict={args.strict} exit_code={rc}", flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
