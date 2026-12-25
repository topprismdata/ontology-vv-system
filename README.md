# Ontology V&V Engine (v2.0 · TopPrism `prism-ontology` Edition)

离线优先、确定性、Fail-Closed 的 OWL 本体自动化验证与发版治理系统，内置 **TopPrism [`prism-ontology`](https://github.com/topprismdata/prism-ontology) (`0.1.0-rc4`)** 四大本体模块（`core` / `outlet` / `insight-artifact` / `sales-visit`）、五份反坍缩 SHACL 约束与 Golden Competency Questions。

## 核心架构
- **单一 JVM 引擎**：`Apache Jena 5.2.0` (`riot` / `arq` / `shacl`) + `ROBOT 1.9.7` (`merge` / `reason` / `measure` / `validate-profile`)，封装于 `eclipse-temurin:17-jre-noble`（Python 3.12 + `pyyaml`，零 `rdflib`/`pyshacl` 依赖）。
- **四级 Fail-Closed 门禁**：`L1 静态语法/离线导入/卫生 (10)` → `L2 OWL 2 DL HermiT 逻辑推理 (20)` → `L3 ABox 推理 + CQ 行为断言 (30)` → `L4 SHACL 闭世界校验 + 机械归因 (40)`；系统异常 `99`，全过 `0`。
- **强离线确定性**：Docker 运行强制 `--network none`，叠加 `owl:imports` 静态白名单检查与双清单元数据哈希（`reports/manifest.sha256` + `dist/manifest.sha256`）。

## 快速开始（宿主机断网容器运行）
```bash
# 1. 构建镜像（含 Jena SHA-512 校验与工具链构建期自检）
make docker-build

# 2. 运行 10 项红蓝对抗沙箱自证套件（强制 --network none）
make docker-test-self

# 3. 运行 prism-ontology PR 快速门禁（L1–L3）
make docker-verify-pr

# 4. 运行 prism-ontology Full 全量门禁（L1–L4）并构建 3 套发版产物
make docker-verify-full
make docker-build-release
```

## 规范文档
- [SPEC.md](SPEC.md)：完整 v2.0 工程契约、退出码、JSON Schema 与自测标准
- [REVIEW_LOG.md](REVIEW_LOG.md)：六轮架构自审与 Superpowers 独立评审修订记录
- [vv_config.yaml](vv_config.yaml)：模块分层、超时阈值与 SHACL 归因配置
