# 八轮架构自审、Superpowers 评审与 pstack 加固记录

1. **第 1 轮（确定性与离线优先）**：统一收口到单 JVM 工具链（ROBOT + Apache Jena CLI），禁止引入 `pyshacl`/`rdflib` 造成双解析器差异；所有导入强制走 `catalog-v001.xml`。
2. **第 2 轮（推理机语义陷阱）**：ELK 仅支持 OWL 2 EL 子集，会静默忽略部分 OWL 2 DL 公理；因此核心模块强制跑 HermiT，扩展模块在 PR 期超时降级 ELK 时必须通过 `robot validate-profile --profile EL` 显式统计忽略公理数。
3. **第 3 轮（CQ 与 SHACL 归因机械化）**：CQ 优先用 `ASK`，`SELECT` 强制 `ORDER BY` 且禁止未具名 Blank Node；SHACL 归因分母严格定义为目标类及其子类实例总数（`rdf:type/rdfs:subClassOf*`），分子按 `DISTINCT focusNode` 且仅计 `sh:Violation`，`> 0.15` 判定为 `SUSPECT_SCHEMA_TOO_STRICT`。
4. **第 4 轮（Fail-Closed 退出码与台账）**：明确 `0 / 10 / 20 / 30 / 40 / 99` 退出码契约，失败短路但 `finally` 无条件落盘审计报告与 `manifest.sha256`。
5. **第 5 轮（自证闭环）**：内置红蓝对抗沙箱自测套件，确保交付前断网容器内全绿。
6. **第 6 轮（Superpowers 独立评审加固 · v2.0）**：
   - 镜像升至 `eclipse-temurin:17-jre-noble`（Python 3.12）+ Jena SHA-512 + ROBOT SHA-256 + Log4j2 静音；
   - L4 单文件合并 + `arq --results=JSON` 解析 + `triage.py` 兼容具名/匿名 `sh:PropertyShape`；
   - 接入真实 `prism-ontology 0.1.0-rc4`，修闭 `N1`（ELK 降级 `convert` 输出与返回码校验）、`N2`（`owned_namespace_prefixes` 过滤）、`N3`（`subPropertyOf` 与 JSON-LD 契约对齐）。
7. **第 7 轮（Superpowers 设计与实现评审 · v2.1 L5 文献业务语言审查）**：
   - 新增独立 L5 层（`literature/` + `pipeline/lit_audit.py` + `pipeline/lit_reviewer.py`），严格隔离 v2.0 产物与 `manifest.sha256`；
   - 实现有方向否定上下文豁免（不按逗号切句，拦截转折肯定）、页码-引文强绑定校验门（`RAW_PAGE` / `WIKI_CARD` / `PAGE_QUOTE_MISMATCH`）与 8 组 L5 红蓝自测全绿。
8. **第 8 轮（pstack 工程检查与 5 轮实测自审 · commit `1338bf0`）**：
   - **Boundary Discipline**：拦截 `OpenAICompatibleReviewer` 非 `http/https` SSRF 协议头；修复 `build_release.py` 工作区外 `--dist-dir` 路径崩溃。
   - **Fix Root Causes**：清除 `run_vv.py` 静默 `except: pass`；收紧 L4 推理回退仅限 `inconsistent`/`unsatisfiable`（OOM 等崩溃返 `99`）。
   - **Subtract Before You Add & Unslop**：过滤 `owl:topObjectProperty`/`owl:topDataProperty` 噪音；修正 Markdown 非页码引文 `p.` 误拼；实测通过 5 项 Blast-Radius 探针与双次字节级确定性复验。
