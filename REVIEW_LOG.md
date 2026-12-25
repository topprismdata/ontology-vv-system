# 六轮架构自审与 Superpowers 独立评审修订记录

1. **第 1 轮（确定性与离线优先）**：统一收口到单 JVM 工具链（ROBOT + Apache Jena CLI），禁止引入 `pyshacl`/`rdflib` 造成双解析器差异；所有导入强制走 `catalog-v001.xml`。
2. **第 2 轮（推理机语义陷阱）**：ELK 仅支持 OWL 2 EL 子集，会静默忽略部分 OWL 2 DL 公理；因此核心模块强制跑 HermiT，扩展模块在 PR 期超时降级 ELK 时必须通过 `robot validate-profile --profile EL` 显式统计忽略公理数。
3. **第 3 轮（CQ 与 SHACL 归因机械化）**：CQ 优先用 `ASK`，`SELECT` 强制 `ORDER BY` 且禁止未具名 Blank Node；SHACL 归因分母严格定义为目标类及其子类实例总数（`rdf:type/rdfs:subClassOf*`），分子按 `DISTINCT focusNode` 且仅计 `sh:Violation`，`> 0.15` 判定为 `SUSPECT_SCHEMA_TOO_STRICT`。
4. **第 4 轮（Fail-Closed 退出码与台账）**：明确 `0 / 10 / 20 / 30 / 40 / 99` 退出码契约，失败短路但 `finally` 无条件落盘审计报告与 `manifest.sha256`。
5. **第 5 轮（自证闭环）**：内置红蓝对抗沙箱自测套件，确保交付前断网容器内全绿。
6. **第 6 轮（Superpowers 独立评审加固 · v2.0）**：
   - 修复 C1：`Dockerfile` 升至 `eclipse-temurin:17-jre-noble`（Python 3.12）+ Jena 5.2.0 SHA-512 校验 + 移除 `python3-pip` + 构建期冒烟检查；
   - 修复 C2/C3：L4 先用 `riot` 合并单文件再调 `shacl validate`，不依赖 Jena 5.2.0 退出码而用 `arq --results=JSON` 解析报告，`triage.py` 同时兼容具名与匿名 `sh:PropertyShape`（支持真实 `prism-ontology` 现有 SHACL）；
   - 修复 C4：CI 与 Makefile 强制 `--network none`，并在 `run_vv.py` 增加静态 `owl:imports` 白名单离线拦截；
   - 修复 C5–C10：新增 `vv_config.yaml` 与 `data/snapshot.ttl`，明确 L2 核心/扩展分层与 L3/L4 ABox 推理物化（兼容 `rdfs:subPropertyOf` 如 `observesOutlet ⊑ observesEntity`），补齐 `vv_report.json` 全 Schema、`dist/manifest.sha256`、`build_release.py` 防绕过校验、合法 JSON-LD `@context`、CI `self-test` + `build-release` 闭环，并接入真实 `prism-ontology` (`0.1.0-rc4`) 4 模块 + 5 份 SHACL + Golden CQ。
