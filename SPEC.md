# Ontology V&V Engine (本体自动化验证与治理系统) — 工程实施规范 v2.1

## 1. 任务目标
构建一个离线优先、确定性、Fail-Closed 的 OWL 本体自动化验证与发版流水线（Phase 1 & Phase 2），并内置 **TopPrism `prism-ontology` (`0.1.0-rc4`)** 作为真实业务本体与验证基线。
系统需支持模块化本体管理、四级自动化门禁（L1–L4）、多形态发版产物构建，并输出机器可读的审计报告与 SHA-256 哈希清单。

## 2. 技术栈约束（严禁随意替换）
- **核心验证引擎**：`ROBOT` (v1.9.7) + `Apache Jena CLI` (`riot`, `arq`, `shacl`, v5.2.0)，封装在统一 Dockerfile 中（基础镜像 `eclipse-temurin:17-jre-noble` + Python 3.12，满足 Python 3.11+ 契约）。
- **编排层**：Python 3.11+（仅使用标准库 + `pyyaml` 读取 `vv_config.yaml`，严禁引入 `pyshacl`/`rdflib`/`owlrl` 等重复 RDF 解析库，所有 RDF/OWL/SHACL 计算必须通过 Jena/ROBOT CLI 执行）。
- **本体格式**：所有源码模块统一使用 Turtle (`.ttl`) 格式。

## 3. 标准目录结构
```text
ontology-vv-system/
├── Dockerfile                # Java 17 (Ubuntu 24.04 Noble) + Python 3.12 + Jena 5.2.0 + ROBOT 1.9.7
├── Makefile                  # 本地/容器与 CI 统一入口（docker-*, test-self, verify-pr, verify-full, build-release）
├── vv_config.yaml            # 集中声明核心/扩展模块分层、命名空间前缀、超时阈值、SHACL 归因阈值与推理生成器
├── modules/                  # 自研本体模块（内置 prism-ontology 0.1.0-rc4 4 个模块）
│   ├── core.ttl
│   ├── outlet.ttl
│   ├── insight-artifact.ttl
│   └── sales-visit.ttl
├── imports/
│   ├── catalog-v001.xml      # 离线 IRI 本地映射表（相对路径基准为 imports/ 目录）
│   └── mirrors/              # 外部本体只读镜像目录，严禁手工修改
├── shapes/                   # W3C SHACL 闭世界约束（内置 prism-ontology 5 份 SHACL）
├── data/
│   └── snapshot.ttl          # L4 默认实例快照（--mode full 默认输入）
├── literature/               # L5 本地只读文献库（21 份书/论文卡 + 12 份概念页 + glossary.yaml）
├── tests/
│   ├── hygiene/              # 仿 FIBO 的 SPARQL 卫生测试（error_*.rq, warn_*.rq）
│   ├── cq/                   # Competency Questions（golden_facts.ttl + *.rq + *.expected.json）
│   └── self_test_fixtures/   # 流水线红蓝对抗自证夹具（全沙箱隔离，共 12 项场景）
├── pipeline/
│   ├── run_vv.py             # L1-L4 主调度入口 + 离线导入白名单门控 + 12 项自测沙箱调度
│   ├── triage.py             # SHACL 违例归因器（兼容具名与匿名 sh:PropertyShape）
│   ├── build_release.py      # 完整性复验 + 生成 base / full / simple.jsonld + dist/manifest.sha256
│   ├── lit_audit.py          # L5 领域文献与业务语言审计主入口（Meta-Hygiene + L5a + BM25 + 8 项自测）
│   └── lit_reviewer.py       # L5b 可插拔 LLM 审查接口与 4 重强绑定页码-引文校验门
├── reports/                  # 运行审计输出目录（L1-L4 产物与 L5 literature_* 严格隔离）
└── dist/                     # 确定性发版产物目录（仅允许通过 L4 Full 门禁后生成）
```

## 4. CLI 接口契约
- `pipeline/run_vv.py`:
  - `--mode {pr,full}`：运行模式（默认 `pr`）
  - `--root <dir>`：工作区根目录（默认 `.`，供 `--self-test` 沙箱隔离）
  - `--config <path>`：配置文件路径（默认 `<root>/vv_config.yaml`）
  - `--data <path>`：L4 数据快照 `.ttl` 路径（`full` 模式下若未显式传入则读取 `vv_config.yaml` 的 `default_data_snapshot`；文件缺失须 Fail-Closed 返回 `99`）
  - `--report-dir <dir>`：审计报告输出目录（默认 `<root>/reports`）
  - `--self-test`：在独立临时沙箱目录中执行全部红蓝对抗自证场景，绝不污染主工作区 `reports/` 与 `dist/`
- `pipeline/build_release.py`:
  - `--root <dir>`、`--config <path>`、`--report-dir <dir>`、`--dist-dir <dir>`（支持工作区外输出路径）
- `pipeline/lit_audit.py`（L5 独立扩展层，详见 `docs/plans/2026-12-25-l5-literature-language-audit-design.md`）:
  - `--root <dir>`、`--input <path>`（三级回退：`--input` → `reports/inferred_merged.ttl` → `modules/*.ttl`）、`--llm-mode {offline,mock,live}`、`--strict`（遇 L5a `ERROR` 返回退出码 `50`）、`--self-test`（8 组红蓝自测）

## 5. 四级验证流水线、短路策略与退出码契约（Fail-Closed）

任一阻断层失败即短路停止后续阶段（未执行阶段状态标为 `"SKIPPED"`），并在 `finally` 中**无条件落盘** `vv_report.json` 与已存在输入/输出文件的 `manifest.sha256`（写报告过程绝不覆盖已判定的 `10/20/30/40` 退出码）。

| 层级 | 执行工具与精确动作 | 阻断条件 | 退出码 |
| :--- | :--- | :--- | :--- |
| **L1 静态层** | 1. 仅扫描白名单路径（`modules/*.ttl`、`shapes/*.ttl`、`imports/mirrors/*.ttl`、CQ 夹具、`--data`），严禁扫入 `tests/self_test_fixtures/`；若 `modules/` 为空立即阻断<br>2. 单 JVM 白名单批量 `riot --validate` 校验语法并统计 `ERROR` 数<br>3. 静态 `owl:imports` 离线白名单预检：用 `arq` 抽出所有模块、镜像与夹具中的 `owl:imports` IRI，校验全部映射于 `imports/catalog-v001.xml` 且本地文件存在<br>4. 将所有 `modules/*.ttl` 合并传入单个 `arq --data ...` 调用（严格在 L2 推理前执行），依次运行 `tests/hygiene/error_*.rq` 与 `warn_*.rq`（若配置 `owned_namespace_prefixes`，非循环规则仅过滤归属自有命名空间的实体） | 任意语法 `ERROR`、空 `modules/`、未映射 `owl:imports` 或任意 `error_*.rq` 返回非空结果 | `10` |
| **L2 逻辑层** | 1. 核心模块强检：对 `core_modules` 强制执行 `robot --catalog <cat> merge --include-annotations true` + `robot reason --reasoner HermiT`（绝不降级）<br>2. 全量模块合并：`robot --catalog <cat> merge --include-annotations true` 合并全部 `modules/*.ttl`<br>3. 全量推理：默认 `HermiT`；若 `--mode pr` 超时（`pr_hermit_timeout_sec`），降级 `ELK` 并调用 `robot validate-profile --profile EL` 精确统计 `ignored_axioms_count`<br>4. 按 `l2_axiom_generators` 与 `--include-indirect true` 物化输出 `reports/inferred_merged.ttl`，并以 `robot measure --metrics essential --format json` 采集实时指标；若发现不可满足类，额外提取具体 IRI 列表 | 逻辑不一致 或 不可满足类数量 `> 0` | `20` |
| **L3 业务层** | 1. 将 `inferred_merged.ttl` 与 `cq_fixture` 合并，执行 `robot reason`（`abox_axiom_generators` + `--include-indirect true`）物化 ABox 推理闭包<br>2. `arq --results=JSON` 执行 `tests/cq/*.rq`：`ASK` 校验 `{"boolean": ...}`；`SELECT` 必须含 `ORDER BY`、严禁返回 Blank Node（`type == "bnode"` 直接判失败），并与 `*.expected.json`（规范化 W3C SPARQL JSON Results）精确比对 | 任意 CQ 断言失败、缺少 `ORDER BY` 或返回 Blank Node | `30` |
| **L4 数据层** | （`--mode full` 或显式传入 `--data` 时执行；`--mode full` 缺失数据文件返回 `99`）<br>1. `riot --output=TURTLE` 将 `shapes/*.ttl` 合并为单文件；将 `inferred_merged.ttl` + `--data` 合并并物化 ABox 推理闭包（保障 `rdfs:subPropertyOf` / `rdfs:subClassOf` 在 SHACL 校验前生效）<br>2. 执行 `shacl validate --shapes <merged_shapes> --data <reasoned_data> > reports/shacl_report.ttl`（不依赖 Jena 5.2.0 退出码，仅非 0 且无合法报告时判工具崩溃 `99`）<br>3. `triage.py` 用 `arq --results=JSON` 解析 `shacl_report.ttl`（联合 `merged_shapes` + `reasoned_data` 同时兼容具名与匿名 `sh:PropertyShape`），按 `(shape, target_class)` 分组统计 `COUNT(DISTINCT focusNode where sh:Violation) / COUNT(DISTINCT inst where rdf:type/rdfs:subClassOf* target_class)`：`total == 0` 标 `DATA_QUALITY_OR_ETL`，否则 `> 0.15` 标 `SUSPECT_SCHEMA_TOO_STRICT`，`<= 0.15` 标 `DATA_QUALITY_OR_ETL` | 存在 `sh:Violation` 级别违例（仅 `sh:Warning` / `sh:Info` 时记录告警、不阻断，返回 `0`） | `40` |
| **系统异常** | 依赖缺失、配置文件/输入文件缺失、子进程崩溃、JSON/XML 解析失败 | 任何未捕获异常或工具崩溃 | `99` |
| **全部通过** | L1–L4 均无阻断项 | 无 | `0` |

## 6. 确定性输出契约

### 6.1 `reports/vv_report.json`（严格 Schema v2.0.0）
```json
{
  "schema_version": "2.0.0",
  "run_id": "ISO8601-UTC-timestamp",
  "mode": "pr | full",
  "status": "PASS | FAIL",
  "exit_code": 0,
  "system_error": null,
  "metrics": {
    "classes_count": 0,
    "properties_count": 0,
    "axioms_count": 0
  },
  "stages": {
    "L1_static": {
      "status": "PASS | FAIL | SKIPPED",
      "syntax_errors": 0,
      "unmapped_imports": [],
      "hygiene_errors": [{"rule": "error_missing_label.rq", "entities": []}],
      "hygiene_warnings": [{"rule": "warn_orphan_class.rq", "entities": []}]
    },
    "L2_reason": {
      "status": "PASS | FAIL | SKIPPED",
      "reasoner": "HermiT | ELK",
      "consistent": true,
      "elk_fallback": false,
      "ignored_axioms_count": 0,
      "duration_ms": 0,
      "unsatisfiable_classes": []
    },
    "L3_cq": {
      "status": "PASS | FAIL | SKIPPED",
      "total": 0,
      "passed": 0,
      "failed_cases": [{"case": "cq_001.rq", "reason": "..."}]
    },
    "L4_shacl": {
      "status": "SKIPPED | PASS | FAIL",
      "violations": 0,
      "warnings": 0,
      "triage_summary": [
        {
          "shape": "IRI",
          "target_class": "IRI",
          "violating_instances": 0,
          "total_instances": 0,
          "violation_ratio": 0.0,
          "attribution": "SUSPECT_SCHEMA_TOO_STRICT | DATA_QUALITY_OR_ETL"
        }
      ]
    }
  }
}
```

### 6.2 `reports/manifest.sha256` 与 `dist/manifest.sha256`
- 格式：标准 `sha256sum`（`<hex>  <relative_path>`，按路径字典序排列）。
- `reports/manifest.sha256`（由 `run_vv.py` 生成）：覆盖 `vv_config.yaml`、`modules/*.ttl`、`imports/catalog-v001.xml`、`imports/mirrors/*`、`shapes/*.ttl`、`tests/hygiene/*.rq`、`tests/cq/*`、`--data` 快照，以及本次实际生成的 `reports/inferred_merged.ttl`、`reports/shacl_report.ttl`、`reports/vv_report.json`。
- `dist/manifest.sha256`（由 `build_release.py` 生成）：覆盖 `dist/ontology-base.ttl`、`dist/ontology-full.ttl`、`dist/ontology-simple.jsonld` 以及来源 `reports/manifest.sha256` 校验记录。

## 7. 多形态发版产物（`pipeline/build_release.py`）
防绕过门禁：仅当 `vv_report.json` 中 **`exit_code == 0` 且 `mode == "full"` 且 `L2_reason.elk_fallback == false` 且 `reports/manifest.sha256` 中全部源码/报告哈希重验通过** 时才允许执行（否则拒绝发版并返回退出码 `99`）。输出至 `dist/`：
1. `ontology-base.ttl`：`robot --catalog <cat> merge --collapse-import-closure false --include-annotations true` 仅合并自有 `modules/*.ttl` 原生公理，并通过 `riot --formatted=TURTLE` 规范化输出。
2. `ontology-full.ttl`：基于通过校验的 `reports/inferred_merged.ttl` 经 `riot --formatted=TURTLE` 规范化输出（供 GraphDB / Fuseki 加载）。
3. `ontology-simple.jsonld`：带标准 W3C `@context` 与排序后 `@graph` 数组的合法 JSON-LD（必须通过 `riot --validate`），以 `@type` 区分 `owl:Class`（含 `@id`, `@type`, `label`, `comment`, `parent`）与属性（含 `@id`, `@type`, `label`, `comment`, `domain`, `range`, `subPropertyOf`，过滤 `owl:topObjectProperty`/`owl:topDataProperty`），并按 `owned_namespace_prefixes` 过滤掉外部桩类，供前端与 AI Agent Prompt 直接消费。

## 8. 验收标准（`make docker-test-self` 12 项红蓝对抗自证）
交付前必须在 `--network none` 断网容器内跑通 `make docker-test-self`，覆盖以下 12 项沙箱隔离场景且全部通过：
1. `positive_case` → 退出码 `0`，成功生成 `vv_report.json`、`reports/manifest.sha256` 及 `dist/` 下 3 套经 `riot --validate` 通过的发版产物 + `dist/manifest.sha256`。
2. `negative_l1_syntax`（损坏 Turtle 语法）→ 退出码 `10`，`syntax_errors >= 1`。
3. `negative_l1_hygiene`（类缺失 `rdfs:label` 及循环子类）→ 退出码 `10`，同时命中 `error_missing_label.rq` 与 `error_circular_subclass.rq`。
4. `negative_l1_unmapped_import`（声明未登记在 `catalog-v001.xml` 的外部 `owl:imports`）→ 退出码 `10`（离线拦截，零外网调用）。
5. `negative_l2_unsat`（两互斥类共同子类）→ 退出码 `20`，`unsatisfiable_classes` 非空且含该类 IRI。
6. `negative_l2_inconsistent`（个体同属两个 `owl:disjointWith` 类）→ 退出码 `20`，`consistent == false`。
7. `negative_l3_cq_ask`（破坏 `ASK` 断言）→ 退出码 `30`。
8. `negative_l3_cq_select`（`SELECT` 结果含 Blank Node 拦截）→ 退出码 `30`，失败原因明确含 `Blank node`。
9. `negative_l4_shacl_schema`（10 个实例中 3 个缺必填属性，比率 `0.30 > 0.15`）→ 退出码 `40`，`attribution == "SUSPECT_SCHEMA_TOO_STRICT"`。
10. `negative_l4_shacl_data`（10 个实例中 1 个缺必填属性，比率 `0.10 <= 0.15`）→ 退出码 `40`，`attribution == "DATA_QUALITY_OR_ETL"`。
11. `positive_l4_warning_only`（仅触发 `sh:Warning`，0 条 `sh:Violation`）→ 退出码 `0`，`L4_shacl.status == "PASS"` 且 `warnings >= 1`。
12. `negative_sys_error`（`full` 模式缺失数据快照文件）→ 退出码 `99`，`system_error` 非空。

## 9. 禁止事项（Guardrails）
- 禁止在脚本中硬编码统计数字，所有指标必须由 ROBOT / Jena 实时计算解析。
- 禁止调用任何外部公网 URL（CI 与 Makefile 容器目标强制 `--network none`）。
- 禁止引入 `rdflib`/`pyshacl`/`owlrl` 等重复解析库。
- 禁止在未跑通断网 `make docker-test-self` 与 `prism-ontology` 真实全量验证前宣告完成。
