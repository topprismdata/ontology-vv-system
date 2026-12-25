# Ontology V&V Engine (v2.1 · TopPrism `prism-ontology` Edition)

离线优先、确定性、Fail-Closed 的 OWL 本体自动化验证、文献业务语言审计与发版治理系统，内置 **TopPrism [`prism-ontology`](https://github.com/topprismdata/prism-ontology) (`0.1.0-rc4`)** 四大本体模块（`core` / `outlet` / `insight-artifact` / `sales-visit`）、五份反坍缩 SHACL 约束、6 条 Golden CQ 与 21 份销售管理权威文献库（`literature/`）。

## 核心架构
- **单一 JVM 引擎**：`Apache Jena 5.2.0` (`riot` / `arq` / `shacl`) + `ROBOT 1.9.7` (`merge` / `reason` / `measure` / `validate-profile`)，封装于 `eclipse-temurin:17-jre-noble`（Python 3.12 + `pyyaml`，零 `rdflib`/`pyshacl`/`owlrl`/向量库依赖）。
- **四级确定性硬门禁（L1–L4）**：`L1 静态语法/离线导入/卫生 (10)`、`L2 OWL 2 DL HermiT 逻辑推理 (20)`、`L3 ABox 推理 + CQ 行为断言 (30)`、`L4 SHACL 闭世界校验 + 机械归因 (40)`；系统异常 `99`，全过 `0`。
- **L5 领域文献与业务语言审查层（独立扩展）**：基于本地只读 `literature/`（21 份书/论文卡 + 12 份概念页 + `glossary.yaml`），提供零 LLM 确定性业务语言审计（L5a，含否定上下文豁免与概念覆盖缺口）及可插拔强引用校验门 LLM 语审（L5b，拦截编造引文与 `PAGE_QUOTE_MISMATCH`）。默认 Advisory 返回 `0`，`--strict` 遇 `ERROR` 返回 `50`，绝不污染 L1–L4 产物与 `manifest.sha256`。
- **强离线确定性**：Docker 运行强制 `--network none --hostname localhost`，固化 Jena SHA-512 与 ROBOT SHA-256，双清单哈希（`reports/manifest.sha256` + `dist/manifest.sha256`）防篡改。

## 快速开始（宿主机断网容器运行）
```bash
# 1. 构建镜像（含 Jena SHA-512 / ROBOT SHA-256 校验与工具链冒烟自检）
make docker-build

# 2. 运行 12 项 L1-L4 红蓝对抗沙箱自证套件（强制 --network none）
make docker-test-self

# 3. 运行 8 项 L5 文献与业务语言红蓝自证套件（强制 --network none）
make docker-test-lit

# 4. 运行 prism-ontology PR 快速门禁（L1–L3）与 Full 全量门禁（L1–L4）
make docker-verify-pr
make docker-verify-full

# 5. 构建并校验 3 套多形态发版产物（base / full / simple.jsonld）
make docker-build-release

# 6. 运行 prism-ontology L5 离线文献业务语言审计（产出 reports/literature_audit.md）
make docker-audit-lit
make docker-audit-lit-strict

# 7. 可选：显式开启线上 LLM 深度语审（宿主机联网，强制 4 重引用校验门）
# export OVV_LLM_API_KEY=... OVV_LLM_API_BASE=https://api.openai.com/v1 OVV_LLM_MODEL=gpt-4o-mini
# python3 pipeline/lit_audit.py --llm-mode live
```

## 规范与审计文档
- [SPEC.md](SPEC.md)：v2.1 完整工程契约、退出码、JSON Schema 与自测标准
- [REVIEW_LOG.md](REVIEW_LOG.md)：八轮架构自审、Superpowers 与 pstack 实测加固记录
- [docs/plans/2026-12-25-l5-literature-language-audit-design.md](docs/plans/2026-12-25-l5-literature-language-audit-design.md)：L5 领域文献与业务语言审查层设计规范 v1.1
- [docs/SUPERPOWERS-AUDIT-REPORT.md](docs/SUPERPOWERS-AUDIT-REPORT.md)：Superpowers 与 pstack 全量审计及验收报告
- [vv_config.yaml](vv_config.yaml)：模块分层、超时阈值与 SHACL 归因配置
