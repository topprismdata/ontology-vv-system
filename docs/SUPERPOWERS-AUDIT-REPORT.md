# Ontology V&V Engine v2.0（`prism-ontology 0.1.0-rc4`）Superpowers 审计与验收报告

- **审计对象**：`/Users/ghb/ontology-vv-system`（Git `HEAD = 27b374b`）
- **基线本体**：TopPrism [`prism-ontology`](https://github.com/topprismdata/prism-ontology) (`0.1.0-rc4`) — `core.ttl` / `outlet.ttl` / `insight-artifact.ttl` / `sales-visit.ttl` + 5 份 SHACL 约束
- **验证环境**：Docker `ontology-vv:local`（`eclipse-temurin:17-jre-noble` / `Python 3.12.3` / `Apache Jena 5.2.0` / `ROBOT 1.9.7`），强制 `--network none --hostname localhost` 断网运行
- **审计历程**：交接包初审（`REVISE`） → v2.0 实现独立复审（`REVISE`） → 终审复核（**`APPROVE` ✅**）
- **生成时间**：2026-12-25

---

## 一、最终裁决

> **最终裁决：`APPROVE`（准予通过，达到生产级交付与归档标准）**

两轮独立 Superpowers 评审累计识别的全部 **11 项 Critical（C1–C10 + N1）**、**9 项 Important（I1–I7 + N2–N3）** 与 **8 项 Minor（M1–M4 + m1–m4）** 均已 100% 闭环；全部 12 组红蓝对抗自测、真实 `prism-ontology` 全量门禁（L1–L4）、ELK 超时降级实测、7 类反坍缩 SHACL 拦截实测及多形态发版产物 SHA-256 校验均已实跑通过。

---

## 二、首轮交接包审计缺陷与闭环核验（C1–C10 / I1–I7 / M1–M4）

### 2.1 Critical（10 项，全部闭环）

| 编号 | 原交接包缺陷 | 落地修复与实证证据 | 状态 |
| :--- | :--- | :--- | :---: |
| **C1** | `SPEC.md` 要求 Python 3.11+，但 `Dockerfile` 基于 Ubuntu 22.04（Jammy）仅装 Python 3.10 | `Dockerfile` 升至 `eclipse-temurin:17-jre-noble`（原生 `Python 3.12.3` + `python3-yaml`），末尾增加 Python 版本与 4 个 CLI 冒烟校验 | ✅ PASS |
| **C2** | `shacl validate --shapes shapes/` 传目录必崩；Apache Jena 5.2.0 违例时退出码恒 `0` | L4 先用 `riot --output=TURTLE` 合并 shapes/data 单文件，不依赖退出码而用 `arq --results=JSON` 解析 `reports/shacl_report.ttl` | ✅ PASS |
| **C3** | SHACL 匿名 `sh:PropertyShape`（`prism-ontology` 实际写法）断链；分母漏子类/分子未去重/除零风险 | `pipeline/triage.py` 支持具名与匿名 `sh:PropertyShape`（按 `path + rdf:type/rdfs:subClassOf* + message` 联合解析），按 `DISTINCT focusNode` 且仅计 `sh:Violation`，并做 `total == 0` 除零保护 | ✅ PASS |
| **C4** | CI 未加 `--network none`；ROBOT 对未映射 `owl:imports` 自动联网拉取 | `Makefile` 与 `.github/workflows/ontology-vv.yml` 强制 `--network none --hostname localhost`；`run_vv.py` 前置静态扫描全部 `owl:imports` 校验 `imports/catalog-v001.xml` 本地映射，未映射即返 `10` | ✅ PASS |
| **C5** | `verify-full` 与 Nightly CI 未提供 L4 数据快照路径 | 新增 `data/snapshot.ttl` 与 `vv_config.yaml` 默认快照配置；`Makefile` 透传 `DATA ?= data/snapshot.ttl`；`full` 模式缺文件 Fail-Closed 返回 `99` | ✅ PASS |
| **C6** | L2 核心/扩展分层、ELK 忽略公理计数方式与 `vv_report.json` Schema 矛盾 | 引入 `vv_config.yaml` 声明 `core_modules` 与超时阈值；核心模块强制 `HermiT`，PR 超时降级 `ELK` 时调 `robot validate-profile --profile EL` 精确计数，补齐 `consistent`/`elk_fallback`/`ignored_axioms_count` 字段 | ✅ PASS |
| **C7** | `robot reason` 默认只物化直接子类，`arq` 无推理能力导致 L3/L4 ABox 推理断点 | 配置 `l2_axiom_generators` 与 `abox_axiom_generators`（`SubClass ClassAssertion PropertyAssertion` + `--include-indirect true`），L3/L4 推理后再查询/校验（`cq_005_abox_entailment.rq` 实证通过） | ✅ PASS |
| **C8** | `manifest.sha256` 归属冲突、漏覆盖文件、`vv_report.json` Schema 缺字段、`SELECT` 禁 Blank Node 遗漏 | 拆分 `reports/manifest.sha256` 与 `dist/manifest.sha256`；补齐 `vv_report.json` v2.0.0 全字段 Schema 与 `robot measure` 实时指标；`SELECT` 遇 `bnode` 直接判 `30` | ✅ PASS |
| **C9** | `Makefile` 调 `--self-test` 但 `SPEC.md` 未定义 CLI 契约与沙箱隔离；缺少容器入口 | `SPEC.md` 第 4 节补全 CLI 参数表；`Makefile` 新增 `docker-*` 包装入口；`--self-test` 每场景在独立临时沙箱目录执行 | ✅ PASS |
| **C10** | CI 既不跑 `make test-self` 也不跑 `make build-release` | `.github/workflows/ontology-vv.yml` 补齐离线 `make test-self`、Full 后接 `make build-release` + `riot --validate dist/*` 校验、Artifact 归档及 `permissions: contents: read` | ✅ PASS |

### 2.2 Important（7 项）与 Minor（4 项）

| 编号 | 核验摘要 | 状态 |
| :--- | :--- | :---: |
| **I1** | 4 条 `tests/hygiene/*.rq` 合并多模块在推理前执行；拦截空串、排除 `owl:Thing/Nothing/deprecated`、兼容 `owl:equivalentClass` 与 `skos:definition`、循环继承不依赖 `a owl:Class` | ✅ PASS |
| **I2** | `build_release.py` 强制校验 `exit_code==0 && mode=="full" && !elk_fallback && L4=="PASS"` 并重验 `reports/manifest.sha256`；`base` 设 `--collapse-import-closure false --include-annotations true`；3 套产物经 `riot --validate` 通过 | ✅ PASS |
| **I3** | 红蓝对抗自测从 5 组扩充至 **12 组**，完整覆盖 `0 / 10 / 20 / 30 / 40 / 99` 及语法错、逻辑不一致、离线导入拦截、Blank Node、`sh:Warning` 放行、低比率 `DATA_QUALITY_OR_ETL` | ✅ PASS |
| **I4** | `riot --validate` 仅扫描白名单目录（严禁扫入 `tests/self_test_fixtures/`），空 `modules/` Fail-Closed 阻断 | ✅ PASS |
| **I5** | 任一层阻断即短路后续阶段（标 `SKIPPED`），`finally` 无条件落盘 `vv_report.json` 与已存在文件 `manifest.sha256` | ✅ PASS |
| **I6** | 固化 Apache Jena 5.2.0 SHA-512 与 ROBOT 1.9.7 SHA-256 校验；设 `ROBOT_JAVA_ARGS="-Xmx4G"` 与 `JVM_ARGS="-Dlog4j2.statusLoggerLevel=OFF"`；容器以 `-u UID:GID` 非 root 挂载运行 | ✅ PASS |
| **I7** | 主仓库内置真实 `prism-ontology 0.1.0-rc4`（4 模块 + 5 SHACL + 6 Golden CQ + 快照），开箱即通 | ✅ PASS |
| **M1–M4** | 修复 `.gitignore` 与 `reports/.gitkeep` 冲突；目录树补 `dist/`、`data/`、`vv_config.yaml`；移除无用 `python3-pip` 并通过 `vv_config.yaml` 启用 `pyyaml`；`warn_missing_comment.rq` 双兼容 `rdfs:comment` 与 `skos:definition` | ✅ PASS |

---

## 三、二轮代码独立复审发现与终审闭环（N1–N3 / m1–m4）

| 编号 | 严重度 | 二轮发现问题 | Commit `27b374b` 修复与独立实证 | 状态 |
| :--- | :---: | :--- | :--- | :---: |
| **N1** | Critical | `pipeline/run_vv.py` L2 ELK 超时降级分支对 `robot measure` 连续传入双 `--output` 且未检返回码 | 修正为 `measure ... --output metrics.json convert --output all_merged` 并校验 `returncode != 0`；在断网容器强制 `pr_hermit_timeout_sec=1` 实测通过（`rc=0`, `reasoner="ELK"`, `elk_fallback=true`, `ignored_axioms_count=1`, `classes_count=51`，且 `build_release` 拒绝发版返 `99`） | ✅ PASS |
| **N2** | Important | `vv_config.yaml` 的 `owned_namespace_prefixes` 未接入代码，导致 `skos:Concept`/`prov:Activity`/`sosa:Observation` 外部桩类漏入 `ontology-simple.jsonld` | `run_vv.py`（L1 非循环卫生规则）与 `build_release.py`（`build_simple_jsonld`）均接入 `owned_namespace_prefixes` 过滤；实测导出 `86` 个自有实体（`48` 类 + `38` 属性），`0` 外部桩类泄漏 | ✅ PASS |
| **N3** | Important | `SPEC.md` 描述的 JSON-LD 顶层键与实际 `@graph` 不一致，且未提取属性 `rdfs:subPropertyOf` | 同步 `SPEC.md` 为标准 W3C JSON-LD `@context + @graph` 契约；`build_release.py` 补提 `rdfs:subPropertyOf`（实测保留 `observesOutlet -> observesEntity`、`outletPlaysCustomerRole -> playsRole`）并经 `riot --validate` 通过 | ✅ PASS |
| **m1–m4** | Minor | 文档自测数写 10 实际 12；批量 `riot` 措辞未同步；`owl:imports` 预检与 L3/L4 `--catalog` 加固；自测断言可更精确 | `README.md`/`SPEC.md` 统一为 12 项编号并同步批量 `riot` 措辞；`owl:imports` 预检覆盖镜像与夹具；L3/L4 `robot reason` 补充 `--catalog`；`negative_l1_hygiene` 断言同时命中 `error_missing_label.rq` 与 `error_circular_subclass.rq`，`negative_l3_cq_select` 明确断言 `Blank node` | ✅ PASS |

---

## 四、真实断网实测记录（`--network none`）

### 4.1 红蓝对抗沙箱自测（`make docker-test-self` — 12/12 PASS）

| 场景 | 模式 | 预期退出码 | 实测退出码 | 关键断言验证 |
| :--- | :---: | :---: | :---: | :--- |
| `positive_case` | `full` | `0` | `0` | L1–L4 全过 + `build_release` 生成 3 套合法 `dist/` 产物与 `dist/manifest.sha256` |
| `negative_l1_syntax` | `pr` | `10` | `10` | `syntax_errors >= 1` |
| `negative_l1_hygiene` | `pr` | `10` | `10` | 同时命中 `error_missing_label.rq` 与 `error_circular_subclass.rq` |
| `negative_l1_unmapped_import` | `pr` | `10` | `10` | `unmapped_imports >= 1`（纯离线拦截，零外网调用） |
| `negative_l2_unsat` | `pr` | `20` | `20` | `unsatisfiable_classes` 非空且提取出不可满足类 IRI |
| `negative_l2_inconsistent` | `pr` | `20` | `20` | `consistent == false` |
| `negative_l3_cq_ask` | `pr` | `30` | `30` | `ASK` 布尔断言失败精确拦截 |
| `negative_l3_cq_select` | `pr` | `30` | `30` | `SELECT` Blank Node 拦截（`reason` 明确含 `Blank node`） |
| `negative_l4_shacl_schema` | `full` | `40` | `40` | 匿名 `PropertyShape` + 子类闭包分母：`3/10 = 0.30 > 0.15` → `SUSPECT_SCHEMA_TOO_STRICT` |
| `negative_l4_shacl_data` | `full` | `40` | `40` | `1/10 = 0.10 <= 0.15` → `DATA_QUALITY_OR_ETL` |
| `positive_l4_warning_only` | `full` | `0` | `0` | `violations == 0`、`warnings >= 1`、`L4_shacl.status == "PASS"` |
| `negative_sys_error` | `full` | `99` | `99` | `full` 模式缺失数据快照文件 Fail-Closed 拦截 |

### 4.2 `prism-ontology 0.1.0-rc4` 实测结果

- **`make docker-verify-pr`**：`exit_code = 0`（PASS）
- **`make docker-verify-full`**：`exit_code = 0`（PASS）
  - 实时度量（`robot measure`）：`classes_count = 51`、`properties_count = 41`、`axioms_count = 427`
  - L1 静态层：`PASS`（`syntax_errors = 0`，`unmapped_imports = []`，`hygiene_errors = []`，`13` 个顶层核心基类 `warn_orphan_class.rq` 非阻断提示）
  - L2 逻辑层：`PASS`（全量 OWL 2 DL **`HermiT`** 推理耗时 `12.5s`，`consistent = true`，`elk_fallback = false`，`unsatisfiable_classes = []`）
  - L3 业务层：`PASS`（**`6/6` Golden CQ 全过**，含 ABox 推理 `OutletObservation ⊑ Observation` 与 `observesOutlet ⊑ observesEntity`）
  - L4 数据层：`PASS`（**5 份真实 SHACL 零违例**；另在隔离沙箱注入 `prism-ontology` 全部 7 类反坍缩/执行禁止违例，实测 `rc = 40`、`violations = 9` 全部精确捕获）
- **`make docker-build-release`**：`exit_code = 0`（PASS），3 套产物均通过 `riot --validate`：
  - `reports/manifest.sha256`：`shasum -a 256 -c` **32/32 OK**
  - `dist/manifest.sha256`：`shasum -a 256 -c` **4/4 OK**
  - `dist/ontology-simple.jsonld`：`86` 个自有 `prism://ontology/` 实体（`48` 类 + `10` DatatypeProperty + `28` ObjectProperty），`0` 外部桩类泄漏

---

## 五、v2.1 扩展与 pstack 5 轮工程自审追加验收（commit `853f1da` → `1338bf0`）

### 5.1 L5 领域文献与业务语言审查层验收（Superpowers `APPROVE` · commit `853f1da`）
- **文献库挂载**：21 份书/论文卡 + 12 份概念页 + 12 条权威术语基线 `literature/glossary.yaml`，Meta-Hygiene 实测 `PASS`（0 断链、0 越界）。
- **8 组 L5 断网红蓝自测（`make docker-test-lit`）**：**8/8 PASS**（覆盖正向通过、转折肯定/后置否定混用 `rc=50`、含逗号长句否定豁免、文献越界 `rc=50`、4 类 LLM 幻觉全拦截、`PAGE_QUOTE_MISMATCH` 页码错配拒收、合法 `WIKI_CARD` 放行、干净仓库回退）。
- **`prism-ontology 0.1.0-rc4` 实跑结果**：`make docker-audit-lit-strict` 返回 `0`（86 个自有实体：`ERROR=0`、`WARN=21` 缺注释属性、`INFO=58` 含 48 类缺文献溯源与 10 项权威文献概念覆盖缺口）；v2.0 `reports/manifest.sha256`（32/32 OK）与 `dist/manifest.sha256`（4/4 OK）零干扰。

### 5.2 pstack 5 轮工程实测自审与根因修复（commit `1338bf0`）
依据 `pstack` 核心原则（`Boundary Discipline`、`Fix Root Causes`、`Subtract Before You Add`、`Blast Radius`、`Prove It Works`、`Unslop`）执行 5 轮实测探针并闭环 6 项根因缺陷：
1. **SSRF 协议头拦截**：`pipeline/lit_reviewer.py` 限制 `OVV_LLM_API_BASE` 仅允许 `http`/`https`，实测 `file:///etc/passwd` 抛出 `ValueError` 拦截。
2. **工作区外 `--dist-dir` 兼容**：`pipeline/build_release.py` 修复 `relative_to(root)` 崩溃，支持独立临时目录发版。
3. **清零静默异常**：移除 `pipeline/run_vv.py` 的 `except Exception: pass`，全仓 5 个 `pipeline/*.py` 经 AST 扫描静默异常归零。
4. **收紧 L4 推理回退**：`pipeline/run_vv.py` 仅在 `inconsistent`/`unsatisfiable` 时回退 `l4_raw`，OOM 等崩溃直接抛 `99`。
5. **精简 `subPropertyOf`**：`pipeline/build_release.py` 过滤 `owl:topObjectProperty`/`owl:topDataProperty`（实测 `observesOutlet.subPropertyOf` 仅保留 `['prism://ontology/core/observesEntity']`）。
6. **修正 Markdown 引用格式**：`pipeline/lit_audit.py` 消除 `p.concept-card` 误拼，并实测通过篡改阻断、L5 与发版双次字节级确定性及 8/8 L5 自测回归。

---

## 六、后续可选演进方向
- 为 `prism-ontology` 4 个 OWL 模块补齐 `owl:disjointWith` 与缺失的 `owl:DatatypeProperty` 声明，使 HermiT 与 SHACL 反坍缩双重生效。
- 在具备线上 LLM Key 时，运行 `python3 pipeline/lit_audit.py --llm-mode live` 输出带强引用锚点的业务定义改写建议。

> 注：原 v2.0 备忘中的 `owl:topObjectProperty` / `owl:topDataProperty` 过滤项已在 commit `1338bf0` 中完成。

- `pipeline/build_release.py` 在提取 `rdfs:subPropertyOf` 时，可顺带过滤 `owl:topObjectProperty` / `owl:topDataProperty`（与类过滤 `owl:Thing` 对称），使供 LLM Prompt 消费的 `ontology-simple.jsonld` 更精简。
