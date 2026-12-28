"""Ontology V&V Engine (v2.0) — Fail-Closed L1-L4 Orchestrator & Adversarial Self-Test Runner.

Strictly uses Apache Jena CLI (`riot`, `arq`, `shacl`) and ROBOT CLI (`robot`).
Zero third-party Python RDF/SHACL libraries (`rdflib`, `pyshacl`, `owlrl` prohibited).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_release import build_release  # noqa: E402
from triage import analyze_shacl_report, run_arq_json  # noqa: E402

SCHEMA_VERSION = "2.0.0"

EXIT_OK = 0
EXIT_L1_STATIC = 10
EXIT_L2_LOGIC = 20
EXIT_L3_CQ = 30
EXIT_L4_SHACL = 40
EXIT_SYSTEM = 99


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_cmd(
    cmd: list[str],
    timeout: int | None = None,
    stdout_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    if stdout_path is not None:
        with stdout_path.open("w", encoding="utf-8") as out_f:
            return subprocess.run(
                cmd,
                stdout=out_f,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def parse_xml_catalog(catalog_path: Path) -> dict[str, Path]:
    """Parse OASIS XML catalog-v001.xml into {iri: resolved_local_path}."""
    if not catalog_path.is_file():
        return {}
    tree = ET.parse(catalog_path)
    root = tree.getroot()
    cat_dir = catalog_path.parent
    mapping: dict[str, Path] = {}
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag == "uri":
            name = elem.attrib.get("name")
            uri = elem.attrib.get("uri")
            if name and uri:
                mapping[name] = (cat_dir / uri).resolve()
    return mapping


def count_riot_errors(stderr: str, returncode: int) -> int:
    err_lines = [
        ln
        for ln in stderr.splitlines()
        if re.search(r"\b(ERROR|FATAL)\b", ln)
    ]
    if err_lines:
        return len(err_lines)
    return 1 if returncode != 0 else 0


def parse_robot_metrics(metrics_json_path: Path, fallback_ttl: Path) -> dict[str, int]:
    """Extract classes_count, properties_count, axioms_count from `robot measure` JSON (with arq fallback)."""
    if metrics_json_path.is_file():
        raw = json.loads(metrics_json_path.read_text(encoding="utf-8"))
        # ROBOT measure --format json outputs {"metrics": {...}} or flat dict depending on version
        m = raw.get("metrics", raw) if isinstance(raw, dict) else {}
        if isinstance(m, dict) and "class_count" in m:
            classes = int(m.get("class_count", 0))
            props = (
                int(m.get("obj_property_count", m.get("object_property_count", 0)))
                + int(m.get("dataproperty_count", m.get("data_property_count", 0)))
                + int(m.get("annotation_property_count", 0))
            )
            axioms = int(m.get("axiom_count", 0))
            return {
                "classes_count": classes,
                "properties_count": props,
                "axioms_count": axioms,
            }

    # Live Jena arq fallback (never hardcoded)
    q_cls = """
    PREFIX owl: <http://www.w3.org/2002/07/owl#>
    SELECT (COUNT(DISTINCT ?c) AS ?n) WHERE {
      ?c a owl:Class . FILTER(isIRI(?c) && ?c != owl:Thing && ?c != owl:Nothing)
    }
    """
    q_prop = """
    PREFIX owl: <http://www.w3.org/2002/07/owl#>
    SELECT (COUNT(DISTINCT ?p) AS ?n) WHERE {
      ?p a ?t . FILTER(?t IN (owl:ObjectProperty, owl:DatatypeProperty, owl:AnnotationProperty) && isIRI(?p))
    }
    """
    q_triples = "SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }"
    c_n = int(run_arq_json([fallback_ttl], q_cls)["results"]["bindings"][0]["n"]["value"])
    p_n = int(run_arq_json([fallback_ttl], q_prop)["results"]["bindings"][0]["n"]["value"])
    t_n = int(run_arq_json([fallback_ttl], q_triples)["results"]["bindings"][0]["n"]["value"])
    return {"classes_count": c_n, "properties_count": p_n, "axioms_count": t_n}


def extract_unsatisfiable_classes(unsat_dump: Path, combined_output: str) -> list[str]:
    found: set[str] = set()
    if unsat_dump.is_file() and unsat_dump.stat().st_size > 0:
        try:
            q = """
            PREFIX owl: <http://www.w3.org/2002/07/owl#>
            SELECT DISTINCT ?c WHERE {
              ?c a owl:Class .
              FILTER(isIRI(?c) && ?c != owl:Thing && ?c != owl:Nothing)
            }
            ORDER BY ?c
            """
            rows = run_arq_json([unsat_dump], q).get("results", {}).get("bindings", [])
            for r in rows:
                found.add(r["c"]["value"])
        except Exception as exc:
            print(f"[run_vv] WARNING: Could not query unsat dump via arq ({exc}); falling back to stderr parsing", file=sys.stderr)
    if not found:
        # Fallback: parse IRIs from ROBOT stderr lines mentioning unsatisfiable classes
        for match in re.findall(r"<([a-zA-Z][a-zA-Z0-9+.-]*://[^>\s]+)>", combined_output):
            if not match.startswith("http://www.w3.org/2002/07/owl#"):
                found.add(match)
    return sorted(found)


def normalize_sparql_row(row: dict[str, Any], vars_list: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for v in vars_list:
        if v not in row:
            continue
        cell = row[v]
        ctype = cell.get("type")
        if ctype == "bnode":
            raise ValueError(f"Blank node prohibited in SELECT CQ output for variable ?{v}")
        norm: dict[str, Any] = {"type": ctype, "value": str(cell.get("value", ""))}
        if "datatype" in cell:
            norm["datatype"] = cell["datatype"]
        if "xml:lang" in cell:
            norm["xml:lang"] = cell["xml:lang"]
        out[v] = norm
    return out


def write_manifest(root: Path, report_dir: Path, files: list[Path]) -> Path:
    unique_existing: dict[str, Path] = {}
    for f in files:
        p = f.resolve()
        if p.is_file():
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                rel = p.as_posix()
            unique_existing[rel] = p
    lines = [f"{sha256_file(unique_existing[rel])}  {rel}" for rel in sorted(unique_existing.keys())]
    manifest_path = report_dir / "manifest.sha256"
    manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest_path


def run_pipeline(
    root: Path,
    mode: str = "pr",
    config_path: Path | None = None,
    data_path: Path | None = None,
    report_dir: Path | None = None,
) -> int:
    root = root.resolve()
    cfg_path = (config_path or (root / "vv_config.yaml")).resolve()
    rep_dir = (report_dir or (root / "reports")).resolve()
    rep_dir.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "mode": mode,
        "status": "FAIL",
        "exit_code": EXIT_SYSTEM,
        "system_error": None,
        "metrics": {
            "classes_count": 0,
            "properties_count": 0,
            "axioms_count": 0,
        },
        "stages": {
            "L1_static": {
                "status": "SKIPPED",
                "syntax_errors": 0,
                "unmapped_imports": [],
                "hygiene_errors": [],
                "hygiene_warnings": [],
            },
            "L2_reason": {
                "status": "SKIPPED",
                "reasoner": "HermiT",
                "consistent": True,
                "elk_fallback": False,
                "ignored_axioms_count": 0,
                "duration_ms": 0,
                "unsatisfiable_classes": [],
            },
            "L3_cq": {
                "status": "SKIPPED",
                "total": 0,
                "passed": 0,
                "failed_cases": [],
            },
            "L4_shacl": {
                "status": "SKIPPED",
                "violations": 0,
                "warnings": 0,
                "triage_summary": [],
            },
        },
    }

    tracked_inputs: list[Path] = []
    tracked_outputs: list[Path] = []
    exit_code = EXIT_SYSTEM

    try:
        # Check essential CLI binaries exist
        for binary in ("riot", "arq", "shacl", "robot"):
            if shutil.which(binary) is None:
                raise RuntimeError(f"Required JVM CLI tool not found on PATH: {binary}")

        if not cfg_path.is_file():
            raise FileNotFoundError(f"Missing configuration file: {cfg_path}")
        tracked_inputs.append(cfg_path)
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

        catalog_path = (root / cfg.get("catalog_path", "imports/catalog-v001.xml")).resolve()
        shapes_dir = (root / cfg.get("shapes_dir", "shapes")).resolve()
        hygiene_dir = (root / cfg.get("hygiene_dir", "tests/hygiene")).resolve()
        cq_dir = (root / cfg.get("cq_dir", "tests/cq")).resolve()
        cq_fixture_cfg = cfg.get("cq_fixture")
        cq_fixture = (root / cq_fixture_cfg).resolve() if cq_fixture_cfg else None

        run_l4 = mode == "full" or data_path is not None
        effective_data: Path | None = None
        if data_path is not None:
            effective_data = data_path.resolve() if data_path.is_absolute() else (root / data_path).resolve()
        elif mode == "full":
            default_snap = cfg.get("default_data_snapshot")
            if not default_snap:
                raise FileNotFoundError("mode=full requires --data or default_data_snapshot in vv_config.yaml")
            effective_data = (root / default_snap).resolve()

        if run_l4 and (effective_data is None or not effective_data.is_file()):
            raise FileNotFoundError(f"Required L4 data snapshot does not exist: {effective_data}")

        modules_dir = root / "modules"
        module_files = sorted(modules_dir.glob("*.ttl")) if modules_dir.is_dir() else []
        shape_files = sorted(shapes_dir.glob("*.ttl")) if shapes_dir.is_dir() else []
        mirror_dir = root / "imports" / "mirrors"
        mirror_files = sorted(mirror_dir.glob("*.ttl")) if mirror_dir.is_dir() else []
        hygiene_files = sorted(hygiene_dir.glob("*.rq")) if hygiene_dir.is_dir() else []
        cq_rq_files = sorted(cq_dir.glob("*.rq")) if cq_dir.is_dir() else []

        tracked_inputs.extend(module_files)
        tracked_inputs.extend(shape_files)
        tracked_inputs.extend(mirror_files)
        tracked_inputs.extend(hygiene_files)
        if catalog_path.is_file():
            tracked_inputs.append(catalog_path)
        if cq_fixture and cq_fixture.is_file():
            tracked_inputs.append(cq_fixture)
        for cqf in cq_rq_files:
            tracked_inputs.append(cqf)
            exp_p = cqf.with_suffix(".expected.json")
            if exp_p.is_file():
                tracked_inputs.append(exp_p)
        if effective_data and effective_data.is_file():
            tracked_inputs.append(effective_data)

        # =====================================================================
        # L1: Static Syntax, Offline owl:imports Whitelist, and SPARQL Hygiene
        # =====================================================================
        l1 = report["stages"]["L1_static"]
        if not module_files:
            l1["status"] = "FAIL"
            l1["syntax_errors"] = 1
            l1["hygiene_errors"].append({"rule": "modules_non_empty", "entities": ["modules/"]})
            exit_code = EXIT_L1_STATIC
            return exit_code

        # 1.1 Whitelist-scoped batch riot --validate (single JVM fast path; never touches tests/self_test_fixtures/)
        ttl_whitelist: list[Path] = []
        ttl_whitelist.extend(module_files)
        ttl_whitelist.extend(shape_files)
        ttl_whitelist.extend(mirror_files)
        if cq_fixture and cq_fixture.is_file():
            ttl_whitelist.append(cq_fixture)
        if effective_data and effective_data.is_file() and effective_data not in ttl_whitelist:
            ttl_whitelist.append(effective_data)

        proc_riot = run_cmd(["riot", "--validate", *[str(tf) for tf in ttl_whitelist]])
        total_syntax_errors = count_riot_errors(proc_riot.stderr, proc_riot.returncode)
        l1["syntax_errors"] = total_syntax_errors
        if total_syntax_errors > 0:
            l1["status"] = "FAIL"
            exit_code = EXIT_L1_STATIC
            return exit_code

        # 1.2 Offline owl:imports whitelist check against imports/catalog-v001.xml (modules + mirrors + fixtures)
        catalog_map = parse_xml_catalog(catalog_path)
        import_scan_files: list[Path] = list(module_files) + list(mirror_files)
        if cq_fixture and cq_fixture.is_file():
            import_scan_files.append(cq_fixture)
        if effective_data and effective_data.is_file() and effective_data not in import_scan_files:
            import_scan_files.append(effective_data)
        q_imports = """
        PREFIX owl: <http://www.w3.org/2002/07/owl#>
        SELECT DISTINCT ?imp WHERE {
          ?ont owl:imports ?imp .
          FILTER(isIRI(?imp))
        }
        ORDER BY ?imp
        """
        imp_rows = run_arq_json(import_scan_files, q_imports).get("results", {}).get("bindings", [])
        unmapped: list[str] = []
        for row in imp_rows:
            iri = row["imp"]["value"]
            local_target = catalog_map.get(iri)
            if local_target is None or not local_target.is_file():
                unmapped.append(iri)
        l1["unmapped_imports"] = sorted(set(unmapped))
        if l1["unmapped_imports"]:
            l1["status"] = "FAIL"
            exit_code = EXIT_L1_STATIC
            return exit_code

        # 1.3 Multi-module SPARQL hygiene tests (executed BEFORE reasoning on merged modules/*.ttl)
        owned_prefixes = tuple(cfg.get("owned_namespace_prefixes") or [])

        def _record_hygiene_rule(rname: str, entities: list[str]) -> None:
            if owned_prefixes and "circular" not in rname:
                entities = [e for e in entities if e.startswith(owned_prefixes)]
            if not entities:
                return
            entry = {"rule": rname, "entities": entities}
            if rname.startswith("error_"):
                l1["hygiene_errors"].append(entry)
            else:
                l1["hygiene_warnings"].append(entry)

        _builtin_hygiene_names = (
            "error_circular_subclass.rq",
            "error_missing_label.rq",
            "warn_missing_comment.rq",
            "warn_orphan_class.rq",
        )
        _active_rq = [rq for rq in hygiene_files if rq.name.startswith("error_") or rq.name.startswith("warn_")]
        _active_texts = [rq.read_text(encoding="utf-8") for rq in _active_rq]
        _can_batch_hygiene = (
            tuple(rq.name for rq in _active_rq) == _builtin_hygiene_names
            and all("ORDER BY ?class" in txt for txt in _active_texts)
            and all(
                kw in _active_texts[i]
                for i, kw in enumerate((
                    "rdfs:subClassOf+",
                    "rdfs:label",
                    "rdfs:comment|skos:definition",
                    "owl:equivalentClass",
                ))
            )
        )
        if _can_batch_hygiene:
            # Consolidate the 4 built-in hygiene checks into 1 arq JVM startup (4 -> 1).
            _q_hygiene_union = r"""
            PREFIX owl: <http://www.w3.org/2002/07/owl#>
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
            SELECT DISTINCT ?rule ?class WHERE {
              {
                BIND("error_circular_subclass.rq" AS ?rule)
                ?class rdfs:subClassOf+ ?class .
                FILTER(isIRI(?class))
                FILTER(?class != owl:Thing && ?class != owl:Nothing)
              }
              UNION
              {
                BIND("error_missing_label.rq" AS ?rule)
                ?class a owl:Class .
                FILTER(isIRI(?class))
                FILTER(?class != owl:Thing && ?class != owl:Nothing)
                FILTER NOT EXISTS { ?class owl:deprecated true }
                FILTER NOT EXISTS {
                  ?class rdfs:label ?label .
                  FILTER(isLiteral(?label) && REGEX(STR(?label), "\\S"))
                }
              }
              UNION
              {
                BIND("warn_missing_comment.rq" AS ?rule)
                ?class a owl:Class .
                FILTER(isIRI(?class))
                FILTER(?class != owl:Thing && ?class != owl:Nothing)
                FILTER NOT EXISTS { ?class owl:deprecated true }
                FILTER NOT EXISTS {
                  ?class rdfs:comment|skos:definition ?doc .
                  FILTER(isLiteral(?doc) && REGEX(STR(?doc), "\\S"))
                }
              }
              UNION
              {
                BIND("warn_orphan_class.rq" AS ?rule)
                ?class a owl:Class .
                FILTER(isIRI(?class))
                FILTER(?class != owl:Thing && ?class != owl:Nothing)
                FILTER NOT EXISTS { ?class owl:deprecated true }
                FILTER NOT EXISTS {
                  ?class rdfs:subClassOf ?parent .
                  FILTER(isIRI(?parent) && ?parent != ?class)
                }
                FILTER NOT EXISTS {
                  ?class owl:equivalentClass ?eq .
                  FILTER(?eq != ?class)
                }
              }
            }
            ORDER BY ?rule ?class
            """
            res = run_arq_json(module_files, _q_hygiene_union)
            by_rule: dict[str, set[str]] = {name: set() for name in _builtin_hygiene_names}
            for row in res.get("results", {}).get("bindings", []):
                rname = row.get("rule", {}).get("value", "")
                cval = row.get("class", {}).get("value", "")
                if rname in by_rule and cval:
                    by_rule[rname].add(cval)
            for rname in _builtin_hygiene_names:
                _record_hygiene_rule(rname, sorted(by_rule[rname]))
        else:
            for rq, rq_text in zip(_active_rq, _active_texts):
                res = run_arq_json(module_files, rq_text)
                bindings = res.get("results", {}).get("bindings", [])
                if bindings:
                    vars_list = res.get("head", {}).get("vars", [])
                    entities = sorted(
                        {
                            row[vars_list[0]]["value"]
                            for row in bindings
                            if vars_list and vars_list[0] in row
                        }
                    )
                    _record_hygiene_rule(rq.name, entities)

        if l1["hygiene_errors"]:
            l1["status"] = "FAIL"
            exit_code = EXIT_L1_STATIC
            return exit_code
        l1["status"] = "PASS"

        # =====================================================================
        # L2: Logical Reasoning (Core Mandatory HermiT + Full HermiT / PR ELK Fallback)
        # =====================================================================
        l2 = report["stages"]["L2_reason"]
        t0 = time.monotonic()
        inferred_ttl = rep_dir / "inferred_merged.ttl"
        pr_timeout = int(cfg.get("pr_hermit_timeout_sec", 90))
        full_timeout = int(cfg.get("full_hermit_timeout_sec", 300))
        l2_generators = str(
            cfg.get(
                "l2_axiom_generators",
                "SubClass EquivalentClass DisjointClasses SubObjectProperty InverseObjectProperties ObjectPropertyDomain ObjectPropertyRange",
            )
        )

        core_cfg = cfg.get("core_modules", ["modules/core.ttl"])
        core_files = [
            (root / p).resolve() for p in core_cfg if (root / p).resolve().is_file()
        ]
        if not core_files:
            core_files = [module_files[0]]

        with tempfile.TemporaryDirectory(prefix="ovv_l2_") as tmp_s:
            tmp = Path(tmp_s)

            # 2.1 Mandatory HermiT check on core_modules (chained single JVM; never downgraded to ELK)
            core_reasoned = tmp / "core_reasoned.ttl"
            core_unsat = tmp / "core_unsat.ttl"
            core_cmd = [
                "robot",
                "--catalog",
                str(catalog_path),
                "merge",
                "--include-annotations",
                "true",
            ]
            for cf in core_files:
                core_cmd.extend(["--input", str(cf)])
            core_cmd.extend(
                [
                    "reason",
                    "--reasoner",
                    "HermiT",
                    "--dump-unsatisfiable",
                    str(core_unsat),
                    "--output",
                    str(core_reasoned),
                ]
            )
            p_cr = run_cmd(core_cmd, timeout=full_timeout)
            if p_cr.returncode != 0:
                combined = f"{p_cr.stdout}\n{p_cr.stderr}"
                l2["duration_ms"] = int((time.monotonic() - t0) * 1000)
                if "inconsistent" in combined.lower():
                    l2["consistent"] = False
                    l2["status"] = "FAIL"
                    exit_code = EXIT_L2_LOGIC
                    return exit_code
                if "unsatisfiable" in combined.lower() or core_unsat.is_file():
                    l2["unsatisfiable_classes"] = extract_unsatisfiable_classes(core_unsat, combined)
                    l2["status"] = "FAIL"
                    exit_code = EXIT_L2_LOGIC
                    return exit_code
                raise RuntimeError(f"ROBOT core HermiT failed unexpectedly: {combined.strip()}")

            # 2.2 + 2.3 Full merged measure + reasoning in one chained ROBOT JVM
            metrics_path = tmp / "metrics.json"
            all_unsat = tmp / "all_unsat.ttl"
            reason_timeout = pr_timeout if mode == "pr" else full_timeout

            all_chain_cmd = [
                "robot",
                "--catalog",
                str(catalog_path),
                "merge",
                "--include-annotations",
                "true",
            ]
            for mf in module_files:
                all_chain_cmd.extend(["--input", str(mf)])
            all_chain_cmd.extend(
                [
                    "measure",
                    "--metrics",
                    "essential",
                    "--format",
                    "json",
                    "--output",
                    str(metrics_path),
                    "reason",
                    "--reasoner",
                    "HermiT",
                    "--axiom-generators",
                    l2_generators,
                    "--include-indirect",
                    "true",
                    "--dump-unsatisfiable",
                    str(all_unsat),
                    "--output",
                    str(inferred_ttl),
                ]
            )
            try:
                p_ar = run_cmd(all_chain_cmd, timeout=reason_timeout)
            except subprocess.TimeoutExpired:
                if mode != "pr":
                    raise RuntimeError(f"HermiT timed out in full mode after {reason_timeout}s")
                l2["reasoner"] = "ELK"
                l2["elk_fallback"] = True
                all_merged = tmp / "all_merged.ttl"
                elk_merge_cmd = [
                    "robot",
                    "--catalog",
                    str(catalog_path),
                    "merge",
                    "--include-annotations",
                    "true",
                ]
                for mf in module_files:
                    elk_merge_cmd.extend(["--input", str(mf)])
                elk_merge_cmd.extend(
                    [
                        "measure",
                        "--metrics",
                        "essential",
                        "--format",
                        "json",
                        "--output",
                        str(metrics_path),
                        "convert",
                        "--output",
                        str(all_merged),
                    ]
                )
                p_em = run_cmd(elk_merge_cmd, timeout=full_timeout)
                if p_em.returncode != 0:
                    raise RuntimeError(f"ROBOT ELK fallback merge/measure failed: {p_em.stderr.strip()}")

                elk_prof = rep_dir / "elk_profile_violations.txt"
                p_vp = run_cmd(
                    [
                        "robot",
                        "validate-profile",
                        "--profile",
                        "EL",
                        "--input",
                        str(all_merged),
                        "--output",
                        str(elk_prof),
                    ]
                )
                if elk_prof.is_file():
                    tracked_outputs.append(elk_prof)
                    viol_lines = [
                        ln
                        for ln in elk_prof.read_text(encoding="utf-8").splitlines()
                        if ln.strip() and not ln.startswith("#")
                    ]
                    l2["ignored_axioms_count"] = len(viol_lines)
                elif p_vp.returncode != 0:
                    l2["ignored_axioms_count"] = max(1, len(p_vp.stderr.splitlines()))

                p_ar = run_cmd(
                    [
                        "robot",
                        "--catalog",
                        str(catalog_path),
                        "reason",
                        "--reasoner",
                        "ELK",
                        "--input",
                        str(all_merged),
                        "--axiom-generators",
                        l2_generators,
                        "--include-indirect",
                        "true",
                        "--dump-unsatisfiable",
                        str(all_unsat),
                        "--output",
                        str(inferred_ttl),
                    ],
                    timeout=full_timeout,
                )

            if metrics_path.is_file():
                report["metrics"] = parse_robot_metrics(metrics_path, inferred_ttl if inferred_ttl.is_file() else module_files[0])

            l2["duration_ms"] = int((time.monotonic() - t0) * 1000)
            if p_ar.returncode != 0:
                combined = f"{p_ar.stdout}\n{p_ar.stderr}"
                if "inconsistent" in combined.lower():
                    l2["consistent"] = False
                    l2["status"] = "FAIL"
                    exit_code = EXIT_L2_LOGIC
                    return exit_code
                if "unsatisfiable" in combined.lower() or all_unsat.is_file():
                    l2["unsatisfiable_classes"] = extract_unsatisfiable_classes(all_unsat, combined)
                    l2["status"] = "FAIL"
                    exit_code = EXIT_L2_LOGIC
                    return exit_code
                raise RuntimeError(f"ROBOT full reason failed unexpectedly: {combined.strip()}")

        tracked_outputs.append(inferred_ttl)
        l2["status"] = "PASS"

        # =====================================================================
        # L3: Business Competency Questions (ABox Reasoning + ASK/SELECT)
        # =====================================================================
        l3 = report["stages"]["L3_cq"]
        l3["total"] = len(cq_rq_files)
        abox_generators = str(cfg.get("abox_axiom_generators", "SubClass ClassAssertion PropertyAssertion"))

        with tempfile.TemporaryDirectory(prefix="ovv_l3_") as tmp_s:
            tmp = Path(tmp_s)
            cq_graph = inferred_ttl
            if cq_fixture and cq_fixture.is_file():
                cq_raw = tmp / "cq_raw.ttl"
                p_cat = run_cmd(
                    ["riot", "--output=TURTLE", str(inferred_ttl), str(cq_fixture)],
                    stdout_path=cq_raw,
                )
                if p_cat.returncode != 0:
                    raise RuntimeError(f"riot merge for L3 CQ failed: {p_cat.stderr.strip()}")
                cq_reasoned = tmp / "cq_reasoned.ttl"
                p_abox = run_cmd(
                    [
                        "robot",
                        "--catalog",
                        str(catalog_path),
                        "reason",
                        "--reasoner",
                        "HermiT",
                        "--input",
                        str(cq_raw),
                        "--axiom-generators",
                        abox_generators,
                        "--include-indirect",
                        "true",
                        "--output",
                        str(cq_reasoned),
                    ],
                    timeout=full_timeout,
                )
                if p_abox.returncode != 0:
                    raise RuntimeError(f"L3 ABox reasoning failed: {p_abox.stderr.strip()}")
                cq_graph = cq_reasoned

            passed = 0
            for cqf in cq_rq_files:
                exp_file = cqf.with_suffix(".expected.json")
                if not exp_file.is_file():
                    l3["failed_cases"].append(
                        {"case": cqf.name, "reason": f"Missing expected result file: {exp_file.name}"}
                    )
                    continue
                q_text = cqf.read_text(encoding="utf-8")
                expected = json.loads(exp_file.read_text(encoding="utf-8"))
                is_ask = bool(re.search(r"^\s*ASK\b", q_text, re.IGNORECASE | re.MULTILINE))
                is_select = bool(re.search(r"^\s*SELECT\b", q_text, re.IGNORECASE | re.MULTILINE))

                if is_select and not re.search(r"\bORDER\s+BY\b", q_text, re.IGNORECASE):
                    l3["failed_cases"].append(
                        {"case": cqf.name, "reason": "SELECT CQ missing mandatory ORDER BY clause"}
                    )
                    continue

                actual_raw = run_arq_json([cq_graph], q_text)
                if is_ask:
                    actual_bool = bool(actual_raw.get("boolean"))
                    expected_bool = bool(expected.get("boolean"))
                    if actual_bool != expected_bool:
                        l3["failed_cases"].append(
                            {
                                "case": cqf.name,
                                "reason": f"ASK mismatch: expected {expected_bool}, got {actual_bool}",
                            }
                        )
                    else:
                        passed += 1
                elif is_select:
                    vars_list = actual_raw.get("head", {}).get("vars", [])
                    try:
                        actual_rows = [
                            normalize_sparql_row(r, vars_list)
                            for r in actual_raw.get("results", {}).get("bindings", [])
                        ]
                    except ValueError as ve:
                        l3["failed_cases"].append({"case": cqf.name, "reason": str(ve)})
                        continue
                    exp_vars = expected.get("vars", vars_list)
                    exp_rows = expected.get("rows", [])
                    if vars_list != exp_vars or actual_rows != exp_rows:
                        l3["failed_cases"].append(
                            {
                                "case": cqf.name,
                                "reason": f"SELECT mismatch: expected {len(exp_rows)} rows, got {len(actual_rows)} rows",
                            }
                        )
                    else:
                        passed += 1
                else:
                    l3["failed_cases"].append(
                        {"case": cqf.name, "reason": "CQ must be an ASK or SELECT SPARQL query"}
                    )

            l3["passed"] = passed

        if l3["failed_cases"]:
            l3["status"] = "FAIL"
            exit_code = EXIT_L3_CQ
            return exit_code
        l3["status"] = "PASS"

        # =====================================================================
        # L4: Closed-World SHACL Validation & Mechanical Attribution
        # =====================================================================
        l4 = report["stages"]["L4_shacl"]
        if not run_l4:
            l4["status"] = "SKIPPED"
            report["status"] = "PASS"
            exit_code = EXIT_OK
            return exit_code

        if not shape_files:
            raise FileNotFoundError(f"No SHACL .ttl files found under {shapes_dir}")

        shacl_threshold = float(cfg.get("shacl_schema_suspect_threshold", 0.15))
        shacl_report_path = rep_dir / "shacl_report.ttl"

        with tempfile.TemporaryDirectory(prefix="ovv_l4_") as tmp_s:
            tmp = Path(tmp_s)
            merged_shapes = tmp / "merged_shapes.ttl"
            p_ms = run_cmd(
                ["riot", "--output=TURTLE", *[str(sf) for sf in shape_files]],
                stdout_path=merged_shapes,
            )
            if p_ms.returncode != 0:
                raise RuntimeError(f"riot merge for shapes failed: {p_ms.stderr.strip()}")

            l4_raw = tmp / "l4_raw.ttl"
            p_md = run_cmd(
                ["riot", "--output=TURTLE", str(inferred_ttl), str(effective_data)],
                stdout_path=l4_raw,
            )
            if p_md.returncode != 0:
                raise RuntimeError(f"riot merge for L4 data failed: {p_md.stderr.strip()}")

            # Materialize ABox entailments (rdfs:subClassOf + rdfs:subPropertyOf) before Jena SHACL
            l4_reasoned = tmp / "l4_reasoned.ttl"
            p_lr = run_cmd(
                [
                    "robot",
                    "--catalog",
                    str(catalog_path),
                    "reason",
                    "--reasoner",
                    "HermiT",
                    "--input",
                    str(l4_raw),
                    "--axiom-generators",
                    abox_generators,
                    "--include-indirect",
                    "true",
                    "--output",
                    str(l4_reasoned),
                ],
                timeout=full_timeout,
            )
            if p_lr.returncode != 0:
                l4_err = f"{p_lr.stdout}\n{p_lr.stderr}"
                if "inconsistent" in l4_err.lower() or "unsatisfiable" in l4_err.lower():
                    # Snapshot contains OWL-level contradiction (e.g. disjoint classes on data);
                    # validate with SHACL on l4_raw so SHACL anti-collapse shapes fire cleanly.
                    l4_reasoned = l4_raw
                else:
                    raise RuntimeError(f"L4 ABox reasoning failed unexpectedly: {l4_err.strip()}")

            p_sh = run_cmd(
                [
                    "shacl",
                    "validate",
                    "--shapes",
                    str(merged_shapes),
                    "--data",
                    str(l4_reasoned),
                ],
                stdout_path=shacl_report_path,
            )
            # Do NOT judge conformance by Jena 5.2.0 exit code; verify valid RDF report instead
            if not shacl_report_path.is_file() or shacl_report_path.stat().st_size == 0:
                raise RuntimeError(f"shacl validate produced empty output (rc={p_sh.returncode}): {p_sh.stderr.strip()}")
            p_chk = run_cmd(["riot", "--validate", str(shacl_report_path)])
            if count_riot_errors(p_chk.stderr, p_chk.returncode) > 0:
                raise RuntimeError(f"shacl validate produced invalid RDF report: {p_sh.stderr.strip()}")
            tracked_outputs.append(shacl_report_path)

            violations, warnings, triage_summary = analyze_shacl_report(
                shacl_report=shacl_report_path,
                merged_shapes=merged_shapes,
                reasoned_data=l4_reasoned,
                threshold=shacl_threshold,
            )
            l4["violations"] = violations
            l4["warnings"] = warnings
            l4["triage_summary"] = triage_summary

        if l4["violations"] > 0:
            l4["status"] = "FAIL"
            exit_code = EXIT_L4_SHACL
            return exit_code

        l4["status"] = "PASS"
        report["status"] = "PASS"
        exit_code = EXIT_OK
        return exit_code

    except Exception as exc:
        report["status"] = "FAIL"
        report["system_error"] = f"{type(exc).__name__}: {exc}"
        exit_code = EXIT_SYSTEM
        return exit_code

    finally:
        # Always persist vv_report.json and manifest.sha256 without overwriting decided exit_code
        report["exit_code"] = exit_code
        report["status"] = "PASS" if exit_code == EXIT_OK else "FAIL"
        try:
            vv_report_path = rep_dir / "vv_report.json"
            vv_report_path.write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            tracked_outputs.append(vv_report_path)
            write_manifest(root, rep_dir, tracked_inputs + tracked_outputs)
        except Exception as persist_exc:
            print(f"[run_vv] WARNING: Failed persisting audit report/manifest: {persist_exc}", file=sys.stderr)


def run_self_tests(repo_root: Path) -> int:
    """Execute all sandboxed red/blue adversarial self-test scenarios under tests/self_test_fixtures/."""
    fixtures_root = (repo_root / "tests" / "self_test_fixtures").resolve()
    shared_hygiene = (repo_root / "tests" / "hygiene").resolve()

    scenarios: list[dict[str, Any]] = [
        {
            "name": "positive_case",
            "mode": "full",
            "expected_rc": EXIT_OK,
            "check_release": True,
        },
        {
            "name": "negative_l1_syntax",
            "mode": "pr",
            "expected_rc": EXIT_L1_STATIC,
            "assert_fn": lambda rep: rep["stages"]["L1_static"]["syntax_errors"] >= 1,
        },
        {
            "name": "negative_l1_hygiene",
            "mode": "pr",
            "expected_rc": EXIT_L1_STATIC,
            "assert_fn": lambda rep: {
                e["rule"] for e in rep["stages"]["L1_static"]["hygiene_errors"]
            }.issuperset({"error_missing_label.rq", "error_circular_subclass.rq"}),
        },
        {
            "name": "negative_l1_unmapped_import",
            "mode": "pr",
            "expected_rc": EXIT_L1_STATIC,
            "assert_fn": lambda rep: len(rep["stages"]["L1_static"]["unmapped_imports"]) >= 1,
        },
        {
            "name": "negative_l2_unsat",
            "mode": "pr",
            "expected_rc": EXIT_L2_LOGIC,
            "assert_fn": lambda rep: len(rep["stages"]["L2_reason"]["unsatisfiable_classes"]) >= 1,
        },
        {
            "name": "negative_l2_inconsistent",
            "mode": "pr",
            "expected_rc": EXIT_L2_LOGIC,
            "assert_fn": lambda rep: rep["stages"]["L2_reason"]["consistent"] is False,
        },
        {
            "name": "negative_l3_cq_ask",
            "mode": "pr",
            "expected_rc": EXIT_L3_CQ,
            "assert_fn": lambda rep: len(rep["stages"]["L3_cq"]["failed_cases"]) >= 1,
        },
        {
            "name": "negative_l3_cq_select",
            "mode": "pr",
            "expected_rc": EXIT_L3_CQ,
            "assert_fn": lambda rep: any(
                "Blank node" in fc.get("reason", "")
                for fc in rep["stages"]["L3_cq"]["failed_cases"]
            ),
        },
        {
            "name": "negative_l4_shacl_schema",
            "mode": "full",
            "expected_rc": EXIT_L4_SHACL,
            "assert_fn": lambda rep: any(
                t["attribution"] == "SUSPECT_SCHEMA_TOO_STRICT"
                and t["violating_instances"] == 3
                and t["total_instances"] == 10
                for t in rep["stages"]["L4_shacl"]["triage_summary"]
            ),
        },
        {
            "name": "negative_l4_shacl_data",
            "mode": "full",
            "expected_rc": EXIT_L4_SHACL,
            "assert_fn": lambda rep: any(
                t["attribution"] == "DATA_QUALITY_OR_ETL"
                and t["violating_instances"] == 1
                and t["total_instances"] == 10
                for t in rep["stages"]["L4_shacl"]["triage_summary"]
            ),
        },
        {
            "name": "positive_l4_warning_only",
            "mode": "full",
            "expected_rc": EXIT_OK,
            "assert_fn": lambda rep: (
                rep["stages"]["L4_shacl"]["status"] == "PASS"
                and rep["stages"]["L4_shacl"]["violations"] == 0
                and rep["stages"]["L4_shacl"]["warnings"] >= 1
            ),
        },
        {
            "name": "negative_sys_error",
            "mode": "full",
            "expected_rc": EXIT_SYSTEM,
            "assert_fn": lambda rep: bool(rep.get("system_error")),
        },
    ]

    def _run_one(sc: dict[str, Any]) -> tuple[str, bool, str]:
        name = sc["name"]
        src_dir = fixtures_root / name
        if not src_dir.is_dir():
            return name, False, f"fixture directory missing ({src_dir})"

        with tempfile.TemporaryDirectory(prefix=f"ovv_selftest_{name}_") as sb_s:
            sb = Path(sb_s) / name
            shutil.copytree(src_dir, sb)
            hyg_dst = sb / "tests" / "hygiene"
            if not hyg_dst.exists():
                shutil.copytree(shared_hygiene, hyg_dst)
            (sb / "reports").mkdir(parents=True, exist_ok=True)

            rc = run_pipeline(root=sb, mode=sc["mode"])
            rep_path = sb / "reports" / "vv_report.json"
            man_path = sb / "reports" / "manifest.sha256"

            ok = True
            detail = f"rc={rc} (expected {sc['expected_rc']})"
            if rc != sc["expected_rc"]:
                ok = False
            if not rep_path.is_file() or not man_path.is_file():
                ok = False
                detail += "; missing vv_report.json or manifest.sha256"
            else:
                rep = json.loads(rep_path.read_text(encoding="utf-8"))
                if rep.get("exit_code") != sc["expected_rc"]:
                    ok = False
                    detail += f"; report.exit_code={rep.get('exit_code')}"
                if "assert_fn" in sc and not sc["assert_fn"](rep):
                    ok = False
                    detail += f"; assertion failed on report={json.dumps(rep['stages'], ensure_ascii=False)}"

                if ok and sc.get("check_release"):
                    rel_rc = build_release(root=sb)
                    if rel_rc != 0:
                        ok = False
                        detail += f"; build_release failed rc={rel_rc}"
                    else:
                        for fname in ("ontology-base.ttl", "ontology-full.ttl", "ontology-simple.jsonld", "manifest.sha256"):
                            if not (sb / "dist" / fname).is_file():
                                ok = False
                                detail += f"; missing dist/{fname}"
            return name, ok, detail

    failures: list[str] = []
    print(f"=== Running Ontology V&V Red/Blue Self-Test Suite ({len(scenarios)} scenarios, 3 workers) ===", flush=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(_run_one, scenarios))

    for name, ok, detail in results:
        status_tag = "PASS" if ok else "FAIL"
        print(f"  [{status_tag}] {name:<30s} {detail}", flush=True)
        if not ok:
            failures.append(f"{name}: {detail}")

    print(f"=== Self-Test Summary: {len(scenarios) - len(failures)}/{len(scenarios)} passed ===", flush=True)
    return 0 if not failures else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Ontology V&V Engine Runner")
    parser.add_argument("--mode", choices=["pr", "full"], default="pr")
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--data", type=Path, default=None)
    parser.add_argument("--report-dir", type=Path, default=None)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        return run_self_tests(args.root.resolve())

    rc = run_pipeline(
        root=args.root,
        mode=args.mode,
        config_path=args.config,
        data_path=args.data,
        report_dir=args.report_dir,
    )
    print(f"[run_vv] Finished mode={args.mode} exit_code={rc}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
