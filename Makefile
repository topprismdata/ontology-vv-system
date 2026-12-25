IMAGE ?= ontology-vv:local
DATA ?= data/snapshot.ttl
UID_GID := $(shell id -u):$(shell id -g)
DOCKER_RUN := docker run --rm --network none --hostname localhost -u $(UID_GID) -v "$(CURDIR):/workspace" -w /workspace $(IMAGE)

.PHONY: docker-build docker-test-self docker-verify-pr docker-verify-full docker-build-release \
        docker-audit-lit docker-audit-lit-strict docker-test-lit \
        test-self verify-pr verify-full build-release audit-lit audit-lit-strict test-lit clean

# 宿主机容器化入口（强制 --network none 断网运行）
docker-build:
	docker build -t $(IMAGE) .

docker-test-self:
	$(DOCKER_RUN) make test-self

docker-verify-pr:
	$(DOCKER_RUN) make verify-pr

docker-verify-full:
	$(DOCKER_RUN) make verify-full DATA=$(DATA)

docker-build-release:
	$(DOCKER_RUN) make build-release

docker-audit-lit:
	$(DOCKER_RUN) make audit-lit

docker-audit-lit-strict:
	$(DOCKER_RUN) make audit-lit-strict

docker-test-lit:
	$(DOCKER_RUN) make test-lit

# 容器内直接执行入口
test-self:
	python3 -u pipeline/run_vv.py --self-test

verify-pr:
	python3 -u pipeline/run_vv.py --mode pr

verify-full:
	python3 -u pipeline/run_vv.py --mode full --data $(DATA)

build-release:
	python3 -u pipeline/build_release.py

audit-lit:
	python3 -u pipeline/lit_audit.py --llm-mode offline

audit-lit-strict:
	python3 -u pipeline/lit_audit.py --llm-mode offline --strict

test-lit:
	python3 -u pipeline/lit_audit.py --self-test

clean:
	rm -rf reports/vv_report.json reports/manifest.sha256 reports/inferred_merged.ttl reports/shacl_report.ttl reports/elk_profile_violations.txt reports/literature_audit.json reports/literature_audit.md reports/literature_evidence.json dist/*
