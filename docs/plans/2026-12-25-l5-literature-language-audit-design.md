# L5 领域文献与业务语言审查层（Literature & Business Language Audit）架构设计规范 v1.1

- **所属系统**：`ontology-vv-system`（v2.1 扩展规划，衔接 v2.0 L1–L4）
- **状态**：已通过 Superpowers 独立对抗评审修订定稿（待拍板实施）
- **基线语料**：兼容 TopPrism [`prism-ontology/docs/reviews/book-wiki/`](https://github.com/topprismdata/prism-ontology)（21 份销售管理经典图书/顶刊论文卡片 + 12 份带页码锚点概念页）及后续扩展的本地论文/专业图书切片

---

## 1. 设计目标与硬性边界（Non-Negotiable Guardrails）

### 1.1 要解决的问题
v2.0（L1–L4）已解决本体的**形式化正确性**（语法、OWL 2 DL 逻辑一致性、CQ 行为、SHACL 闭世界约束），但无法自动回答以下**业务语言与领域权威性问题**：
1. 本体中某类的中英文名称、定义边界，是否与行业经典教材/顶刊论文（如 Zoltners 1983、Johnston & Marshall、Farris *Marketing Metrics*）保持一致？
2. 是否出现了隐蔽的**业务术语混用/语义坍缩**（例如把 `Territory` 描述成法定行政区、把 `Outlet` 和 `CustomerAccount` 混为一谈）？
3. 业务定义（`rdfs:comment` / `skos:definition`）是否空洞、循环定义或缺少关键业务区分维度？
4. 对照权威文献全图，本体是否存在**关键领域概念覆盖缺口**（如 `SCU`、`CoverageAssignment`、`Quota`、`DisruptionCost`）？

### 1.2 架构红线与 v2.0 隔离条款（绝不妥协）
1. **绝不破坏 L1–L4 确定性门禁与发版链**：
   - L1–L4 保持 100% 离线、单 JVM、Fail-Closed（退出码 `0 / 10 / 20 / 30 / 40 / 99`）；
   - L5 作为独立扩展层运行，默认 Advisory（返回 `0`，不阻断 `verify-pr`），仅在显式 `--strict` 模式下对 L5a `ERROR` 级违例返回专用退出码 **`50`**；
   - **产物严格隔离**：L5 配置写入 `vv_config.yaml` 的可选 `literature:` 静态节（运行期只读），L5 运行产物严格限定在 `reports/literature_*`，**绝不触碰** `reports/vv_report.json`、`reports/manifest.sha256`、`reports/inferred_merged.ttl` 与 `dist/*`，确保不干扰 `build_release.py` 的 SHA-256 防篡改复验。
2. **零独立 RAG / 向量数据库运维**：沿用 `book-wiki/ARCHITECTURE.md` 决策——采用 **静态 Markdown Wiki + YAML Front-matter + 确定性别名/轻量 BM25 检索 + 页码-引文强绑定回溯**，零外部服务依赖、天然 Git 版本化。
3. **无出处或页码错配即丢弃（Citation-Grounded Guardrail）**：任何由 LLM 产出的修改建议必须通过机械化的 **页码-引文强绑定校验门**，未通过一律移入 `rejected_ungrounded_findings` 剔除，杜绝学术幻觉与张冠李戴。
4. **单解析器与零重型依赖**：仅使用 Python 3.12 标准库 + `pyyaml` + Apache Jena `arq`，**不引入 `rdflib` / `langchain` / `jieba` / 向量库**。
5. **零前置依赖的三级输入回退**：`--input` 显式路径 → `reports/inferred_merged.ttl`（若存在）→ 直接 `arq --data modules/*.ttl`，保证在干净仓库中开箱直接运行 `make docker-audit-lit`。

---

## 2. 目录结构、文献基线与 JSON Schema 契约

```text
ontology-vv-system/
├── literature/                      # 本地只读文献库与权威术语基线（Git 版本化）
│   ├── INDEX.md                     # 人类可读文献总索引（不参与机器页码强校验）
│   ├── books/                       # 书籍/论文精读卡片（YAML front-matter + 页码锚点）
│   │   ├── zoltners1983-territory-alignment.md
│   │   └── ...
│   ├── concepts/                    # 跨文献聚合概念页（aliases + sources + 多来源定义）
│   │   ├── sales-territory-design.md
│   │   └── ...
│   ├── glossary.yaml                # 机器可读权威术语基线（L5a 核心输入）
│   └── raw/                         # [可选，通常因版权不入 Git] 按 \f 分页的纯文本原文
├── pipeline/
│   ├── lit_audit.py                 # L5 主入口（Meta-Hygiene + L5a + 检索 + L5b + 报告生成）
│   └── lit_reviewer.py              # 可插拔 LLMReviewer 接口（OfflineNoop / Mock / OpenAICompatible）
└── reports/
    ├── literature_audit.json        # 机器可读审计报告（Schema v1.0.0）
    ├── literature_audit.md          # 面向业务与评审委员会的中文可读报告
    └── literature_evidence.json     # 确定性实体-文献证据包（供外部 Agent/人工复审）
```

### 2.1 `literature/glossary.yaml` 与新增文献最小模板
```yaml
schema_version: "1.0.0"
terms:
  - term_id: "SALES_TERRITORY"
    canonical_en: "SalesTerritory"
    canonical_zh: "销售责任辖区"
    aliases: ["Territory", "Sales Territory", "辖区", "销售辖区"]
    mapped_ontology_iris:
      - "prism://ontology/outlet/Territory"
    authoritative_definition: "将客户账户/SCU及其关联销售活动指派给销售人员或团队的管理责任单元，核心目标是平衡工作量与销售潜力。"
    required_differentiators:
      - any_of: ["责任", "管理", "指派", "覆盖", "工作量", "潜力"]
    forbidden_conflations:
      - term: "行政区划"
        allow_when_negated: true
      - term: "AdministrativeRegion"
        allow_when_negated: true
    citations:
      - key: "zoltners1983-territory-alignment"
        pages: "2-3"   # 支持单页 "3"、闭区间 "2-3"、逗号列表 "25,31,39"
```

**新增书籍/论文卡片最小模板（防漂移约定）**：新增文件放入 `literature/books/<key>.md`，front-matter 必须包含 `type: book`、`key`（与文件名一致）、`title`、`pdf_pages`（以 PDF 实际页数为唯一权威正整数上界）。

### 2.2 `reports/literature_audit.json`（严格 Schema v1.0.0）
```json
{
  "schema_version": "1.0.0",
  "run_id": "ISO8601-UTC-timestamp",
  "llm_mode": "offline | mock | live",
  "strict": false,
  "status": "PASS | FAIL",
  "exit_code": 0,
  "input_source": "reports/inferred_merged.ttl | modules/*.ttl",
  "system_error": null,
  "meta_hygiene": {
    "status": "PASS | FAIL",
    "books_indexed": 21,
    "concepts_indexed": 12,
    "glossary_terms": 0,
    "errors": [{"file": "...", "reason": "..."}]
  },
  "l5a_summary": {
    "entities_audited": 0,
    "errors": 0,
    "warnings": 0,
    "infos": 0
  },
  "l5a_findings": [
    {
      "rule": "TERM_CONFLATION | BILINGUAL_LABEL_GAP | DEFINITION_QUALITY | PROVENANCE_GAP | COVERAGE_GAP",
      "severity": "ERROR | WARN | INFO",
      "target_iri": "prism://ontology/outlet/Territory",
      "message": "...",
      "citations": [{"key": "zoltners1983-territory-alignment", "pages": "2-3"}]
    }
  ],
  "l5b_findings": [
    {
      "target_iri": "prism://ontology/outlet/Territory",
      "dimension": "BOUNDARY_FIDELITY | TERMINOLOGY | OPERATIONAL_CLARITY | COVERAGE_GAP | DISJOINTNESS",
      "severity": "HIGH | MEDIUM | LOW",
      "finding": "...",
      "suggested_revision": "...",
      "grounding_level": "RAW_PAGE | WIKI_CARD",
      "citation": {
        "source_key": "zoltners1983-territory-alignment",
        "page_anchor": "p.2-3",
        "verbatim_quote": "..."
      }
    }
  ],
  "rejected_ungrounded_findings": [
    {
      "target_iri": "...",
      "rejection_reason": "UNKNOWN_SOURCE_KEY | PAGE_OUT_OF_RANGE | QUOTE_NOT_FOUND | PAGE_QUOTE_MISMATCH | UNKNOWN_TARGET_IRI",
      "raw_item": {}
    }
  ]
}
```

---

## 3. 双轨审查流程与分级严重度（L5a + L5b）

### Step 0: 文献库自身卫生检查（Meta-Hygiene · 白名单扫描）
- **仅扫描** `literature/books/*.md`、`literature/concepts/*.md`、`literature/glossary.yaml`（明确忽略 `literature/` 根目录说明文档如 `ontology-fundamentals-study-notes.md` 与 `INDEX.md`，不因历史 `INDEX.md` 页码差 1 报错）；
- `books/*.md` 校验必填：`type: book`、`key`（与文件名 stem 一致）、`title`、`pdf_pages`（正整数，作为页码上界唯一权威）；
- `concepts/*.md` 校验必填：`type: concept`、`title`、`sources`（非空列表且每项命中 `books/<key>.md`）；`aliases` 可选；不强制 `slug`；
- `glossary.yaml` 校验每条 `citations[].key` 存在于 `books/` 且解析后的每个页码满足 `1 <= p <= books[key].pdf_pages`。

### Step 1: L5a 确定性业务语言审计（零 LLM · `--network none`）
通过 1 次 `arq --results=JSON` 提取自有命名空间（`owned_namespace_prefixes`）类与属性的带 `xml:lang` 标签、`rdfs:comment`/`skos:definition` 及 `dcterms:source`/`rdfs:seeAlso`，按清晰三级严重度执行 5 项检查：

| 规则 | 严重度 | `--strict` 阻断 | 检查逻辑 |
| :--- | :---: | :---: | :--- |
| **Meta-Hygiene 失败** | `ERROR` | 是（`50`） | 文献卡片/术语表引文断链或页码越界 |
| **`TERM_CONFLATION`** | `ERROR` | 是（`50`） | 类/属性定义触犯 `forbidden_conflations` 且不满足有方向否定豁免 |
| **`DEFINITION_QUALITY`（Class）** | `ERROR` | 是（`50`） | **Class** 缺失定义、过短（中文 `<8` 字 / 英文 `<20` 字符）或循环定义（仅重复 label） |
| **`DEFINITION_QUALITY`（Property / 区分词）** | `WARN` | 否 | **Property** 缺定义，或缺失 `glossary.yaml` 的 `required_differentiators` |
| **`BILINGUAL_LABEL_GAP`** | `WARN` | 否 | 缺少 `@zh` 或 `@en` 双语 `rdfs:label`，或与 `glossary.yaml` 权威译名偏离 |
| **`PROVENANCE_GAP`** | `INFO` | 否 | 缺少 `dcterms:source` / `rdfs:seeAlso` / `prov:wasDerivedFrom` 文献溯源注解 |
| **`COVERAGE_GAP`** | `INFO` | 否 | `concepts/*.md` 主题与别名在本体中无对应类/属性，输出候选缺口清单供 `proposals/` 参考 |

---

## 4. 关键机制细节（评审加固版）

### 4.1 有方向否定上下文豁免（修复 C2 漏报与误报）
- **切分粒度**：仅按句末标点与分号切句（`[。！？；.!?;]`），**严禁按逗号切分**，防止长句（如 `"严禁将其视为国家法定、省市县级的行政区划"`）被切断导致误报；
- **有方向豁免条件**（满足任一才豁免，否则判 `TERM_CONFLATION`）：
  1. **前置否定且无转折反转**：同一句内 `term` 之前存在反坍缩否定标记（`严禁|禁止|不得|不能|切忌|不可|不等于|不同于|区别于|并非|而非|独立于|分离于|never conflate|distinct from|separate from|not a`），且该否定标记与 `term` 之间**不含**转折肯定词（`而是|而应|实为|属于|就是|but rather|instead`）——从而拦截 `"不是普通区域而是国家法定行政区划"` 与 `"属于行政区划而非临时分区"` 两类漏报；
  2. **紧邻后置否定/混淆声明**：`term` 后 0–8 字符内紧接 `混淆|混为一谈|不同|分离|隔离|解耦`。

### 4.2 轻量确定性检索（去冗余词干器）
- 优先级：① `glossary.yaml` `mapped_ontology_iris` 精确绑定；② `concepts/*.md` `aliases` 命中；③ 极简 ~40 行 BM25（纯正则英文小写 token + 中文 2-gram，零外部词干库），按 `(score DESC, doc_key ASC, para_idx ASC)` 确定性输出 Top-3 片段至 `reports/literature_evidence.json`。

### 4.3 L5b 页码-引文强绑定校验门（修复 C1 页码乱写漏洞）
LLM 输出的每条建议必须同时通过以下 4 条硬规则，任一失败即移入 `rejected_ungrounded_findings`：
1. `target_iri` ∈ 本次审计的自有本体 IRI 集合（否则 `UNKNOWN_TARGET_IRI`）；
2. `citation.source_key` ∈ `literature/books/` 已索引集合（否则 `UNKNOWN_SOURCE_KEY`）；
3. `citation.page_anchor` 解析出的页码集合满足 `1 <= p <= books[key].pdf_pages`（否则 `PAGE_OUT_OF_RANGE`）；
4. **页码-引文强绑定（分层 Grounding）**：
   - 最小引文长度：去空白后含中文 `>= 10` 字符，纯拉丁 `>= 20` 字符；
   - **若 `literature/raw/<key>.txt` 存在**：按 `\f` 切分出 `[max(1, min_p-1) .. min(pdf_pages, max_p+1)]` 页窗，要求 `verbatim_quote` 命中该页窗（标记 `grounding_level: "RAW_PAGE"`）；
   - **若 `raw/` 不存在（默认 Git 仓模式）**：在 `books/<key>.md` 或 `sources` 含 `<key>` 的 `concepts/*.md` 中定位命中 `verbatim_quote` 的**所在段落/列表项**，且**该段落自身必须显式包含与 `page_anchor` 交集非空的页码标注**（如 `p.2-3` / `PDF p.2` / `p.2`），标记 `grounding_level: "WIKI_CARD"`；若引文命中但段落页码与 `page_anchor` 无交集，以 **`PAGE_QUOTE_MISMATCH`** 拒收！

---

## 5. CLI、Makefile、CI 与退出码契约

| 命令 | 模式 | 网络 | 退出码 |
| :--- | :--- | :---: | :--- |
| `make docker-audit-lit` | L5 Meta-Hygiene + L5a + 证据包（Advisory） | `--network none` | `0`（异常 `99`） |
| `make docker-audit-lit-strict` | L5 Meta-Hygiene + L5a（严格模式） | `--network none` | 存在 `ERROR` 返 `50`，否则 `0` |
| `python3 pipeline/lit_audit.py --llm-mode live` | L5a + L5b 线上 LLM 审查 + 强绑定校验门 | 显式宿主机联网 | 默认 `0`（`--strict` 遇 L5a `ERROR` 返 `50`） |
| `make docker-test-lit` | L5 专属 8 组红蓝对抗自测 | `--network none` | 全部通过 `0`，否则 `1` |

- **CI 集成**：在 `.github/workflows/ontology-vv.yml` 中作为独立 Advisory step 执行 `make docker-audit-lit` 与 `make docker-test-lit`，并将 `reports/literature_audit.json`、`reports/literature_audit.md` 纳入 Artifact 归档；`Makefile clean` 同步清理 `reports/literature_*`。

---

## 6. 验收自测矩阵（8 组红蓝对抗用例）

1. `l5_positive`：术语一致、定义完整、文献有效 → `rc=0`，`l5a_summary.errors == 0`。
2. `l5_negative_conflation`：`Territory` 定义写 `"属于国家法定行政区划"`，以及**对抗子句 `"不是普通区域而是国家法定行政区划"` 与 `"属于行政区划而非临时分区"`** → 全部精准拦截 `TERM_CONFLATION`（`--strict` 返 `50`）。
3. `l5_positive_negation_safe`：`Territory` 定义写 `"严禁将其视为国家法定、省市县级的行政区划"`（含逗号长句）→ 有方向否定豁免，**0 误报**，`rc=0`。
4. `l5_negative_broken_literature`：`glossary.yaml` 引用不存在的 `book_key` 或页码 `999 > pdf_pages` → Meta-Hygiene 阻断（`--strict` 返 `50`）。
5. `l5_negative_hallucinated_citation`：`MockReviewer` 输出 4 种幻觉（假 `source_key`、越界页码、假引文、不存在的 `target_iri`）→ **4/4 全部拦截**入 `rejected_ungrounded_findings`。
6. `l5_negative_page_quote_mismatch`：`MockReviewer` 将 `p.2-3` 的真实引文张冠李戴标成 `p.20` → 精准触发 **`PAGE_QUOTE_MISMATCH`** 拒收，`l5b_findings` 为空。
7. `l5_positive_grounded_llm`：`MockReviewer` 输出带真实 `[zoltners1983-territory-alignment p.2-3]` 引文的合法建议 → 通过强绑定校验门（`grounding_level: "WIKI_CARD"`）进入 `l5b_findings` 并渲染到 `reports/literature_audit.md`。
8. `l5_clean_repo_fallback`：无 `reports/inferred_merged.ttl` 的干净目录直接运行 L5 → 自动回退至 `modules/*.ttl` 成功产出报告，`rc=0`。
