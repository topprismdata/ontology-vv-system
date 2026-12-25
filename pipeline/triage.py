"""SHACL report parser and mechanical attribution engine (Apache Jena CLI only)."""
from __future__ import annotations

import json
import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any


SH_VIOLATION = "http://www.w3.org/ns/shacl#Violation"
SH_WARNING = "http://www.w3.org/ns/shacl#Warning"


def run_arq_json(data_files: list[Path], query_text: str) -> dict[str, Any]:
    """Execute a SPARQL query via Apache Jena `arq --results=JSON`."""
    with tempfile.NamedTemporaryFile("w", suffix=".rq", encoding="utf-8", delete=False) as tf:
        tf.write(query_text)
        qpath = Path(tf.name)
    try:
        cmd = ["arq", "--results=JSON"]
        for df in data_files:
            cmd.extend(["--data", str(df)])
        cmd.extend(["--query", str(qpath)])
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"arq failed (rc={proc.returncode}): {proc.stderr.strip()}")
        return json.loads(proc.stdout)
    finally:
        qpath.unlink(missing_ok=True)


def _binding_val(row: dict[str, Any], key: str) -> str | None:
    cell = row.get(key)
    return cell.get("value") if isinstance(cell, dict) else None


def _binding_type(row: dict[str, Any], key: str) -> str | None:
    cell = row.get(key)
    return cell.get("type") if isinstance(cell, dict) else None


def analyze_shacl_report(
    shacl_report: Path,
    merged_shapes: Path,
    reasoned_data: Path,
    threshold: float = 0.15,
) -> tuple[int, int, list[dict[str, Any]]]:
    """
    Parse a SHACL validation report using Apache Jena `arq` and compute mechanical attribution.

    Supports both named NodeShapes/PropertyShapes AND anonymous inline `sh:property [ ... ]`
    blank-node shapes (as used by TopPrism `prism-ontology`).
    """
    # 1. Extract all sh:ValidationResult entries from shacl_report
    q_results = """
    PREFIX sh: <http://www.w3.org/ns/shacl#>
    SELECT ?res ?focus ?sev ?srcShape ?path ?msg WHERE {
      ?report a sh:ValidationReport ;
              sh:result ?res .
      ?res sh:focusNode ?focus .
      OPTIONAL { ?res sh:resultSeverity ?sev }
      OPTIONAL { ?res sh:sourceShape ?srcShape }
      OPTIONAL { ?res sh:resultPath ?path }
      OPTIONAL { ?res sh:resultMessage ?msg }
    }
    """
    raw_rows = run_arq_json([shacl_report], q_results).get("results", {}).get("bindings", [])

    # Deduplicate rows per ValidationResult node (in case multi-language sh:message duplicates rows)
    results_by_res: dict[str, dict[str, Any]] = {}
    for row in raw_rows:
        res_id = _binding_val(row, "res") or ""
        if res_id in results_by_res:
            continue
        sev = _binding_val(row, "sev") or SH_VIOLATION
        results_by_res[res_id] = {
            "focus": _binding_val(row, "focus") or "",
            "severity": sev,
            "src_shape": _binding_val(row, "srcShape"),
            "src_shape_type": _binding_type(row, "srcShape"),
            "path": _binding_val(row, "path"),
            "msg": _binding_val(row, "msg"),
        }

    violations_list = [r for r in results_by_res.values() if r["severity"] == SH_VIOLATION]
    warnings_list = [r for r in results_by_res.values() if r["severity"] == SH_WARNING]

    if not violations_list:
        return 0, len(warnings_list), []

    # 2. Extract shape -> targetClass mappings (direct, named property, implicit, anonymous property)
    q_direct = """
    PREFIX sh: <http://www.w3.org/ns/shacl#>
    SELECT DISTINCT ?shape ?tc WHERE {
      ?shape sh:targetClass ?tc .
      FILTER(isIRI(?shape) && isIRI(?tc))
    }
    """
    direct_tc: dict[str, str] = {}
    for row in run_arq_json([merged_shapes], q_direct).get("results", {}).get("bindings", []):
        s, tc = _binding_val(row, "shape"), _binding_val(row, "tc")
        if s and tc:
            direct_tc[s] = tc

    q_named_prop = """
    PREFIX sh: <http://www.w3.org/ns/shacl#>
    SELECT DISTINCT ?nodeShape ?propShape ?tc WHERE {
      ?nodeShape sh:targetClass ?tc ;
                 sh:property+ ?propShape .
      FILTER(isIRI(?nodeShape) && isIRI(?propShape) && isIRI(?tc))
    }
    """
    named_prop_map: dict[str, tuple[str, str]] = {}
    for row in run_arq_json([merged_shapes], q_named_prop).get("results", {}).get("bindings", []):
        ns, ps, tc = _binding_val(row, "nodeShape"), _binding_val(row, "propShape"), _binding_val(row, "tc")
        if ns and ps and tc:
            named_prop_map[ps] = (ns, tc)

    q_implicit = """
    PREFIX sh: <http://www.w3.org/ns/shacl#>
    PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
    PREFIX owl: <http://www.w3.org/2002/07/owl#>
    SELECT DISTINCT ?shape WHERE {
      ?shape a sh:NodeShape ;
             a ?ct .
      FILTER(?ct IN (rdfs:Class, owl:Class) && isIRI(?shape))
    }
    """
    implicit_targets: set[str] = {
        _binding_val(r, "shape")
        for r in run_arq_json([merged_shapes], q_implicit).get("results", {}).get("bindings", [])
        if _binding_val(r, "shape")
    }

    q_anon_prop = """
    PREFIX sh: <http://www.w3.org/ns/shacl#>
    SELECT DISTINCT ?nodeShape ?tc ?path ?msg WHERE {
      ?nodeShape sh:targetClass ?tc ;
                 sh:property ?p .
      ?p sh:path ?path .
      OPTIONAL { ?p sh:message ?msg }
      FILTER(isIRI(?nodeShape) && isIRI(?tc) && isIRI(?path))
    }
    """
    anon_prop_candidates: list[tuple[str, str, str, str | None]] = []
    for row in run_arq_json([merged_shapes], q_anon_prop).get("results", {}).get("bindings", []):
        ns, tc, path = _binding_val(row, "nodeShape"), _binding_val(row, "tc"), _binding_val(row, "path")
        msg = _binding_val(row, "msg")
        if ns and tc and path:
            anon_prop_candidates.append((ns, tc, path, msg))

    # 3. Build instance -> types (including superclass closure) and class -> instances on reasoned_data
    q_inst = """
    PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
    PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
    SELECT DISTINCT ?inst ?cls WHERE {
      ?inst rdf:type/rdfs:subClassOf* ?cls .
      FILTER(isIRI(?inst) && isIRI(?cls))
    }
    """
    inst_types: dict[str, set[str]] = defaultdict(set)
    class_instances: dict[str, set[str]] = defaultdict(set)
    for row in run_arq_json([reasoned_data], q_inst).get("results", {}).get("bindings", []):
        inst, cls = _binding_val(row, "inst"), _binding_val(row, "cls")
        if inst and cls:
            inst_types[inst].add(cls)
            class_instances[cls].add(inst)

    # 4. Attribute each sh:Violation to (effective_shape, target_class) and deduplicate focusNodes
    grouped_nodes: dict[tuple[str, str], set[str]] = defaultdict(set)
    for v in violations_list:
        focus = v["focus"]
        src_shape = v["src_shape"]
        src_type = v["src_shape_type"]
        path = v["path"]
        msg = v["msg"]

        eff_shape: str | None = None
        target_cls: str | None = None

        if src_type == "uri" and src_shape:
            if src_shape in direct_tc:
                eff_shape, target_cls = src_shape, direct_tc[src_shape]
            elif src_shape in named_prop_map:
                eff_shape, target_cls = named_prop_map[src_shape]
            elif src_shape in implicit_targets:
                eff_shape, target_cls = src_shape, src_shape
        elif path:
            # Resolve anonymous inline sh:PropertyShape via path + focusNode class closure (+ message tie-break)
            ftypes = inst_types.get(focus, set())
            exact = [
                (ns, tc)
                for ns, tc, p, m in anon_prop_candidates
                if p == path and tc in ftypes and (msg is not None and m == msg)
            ]
            fallback = [
                (ns, tc)
                for ns, tc, p, _ in anon_prop_candidates
                if p == path and tc in ftypes
            ]
            chosen = sorted(exact)[0] if exact else (sorted(fallback)[0] if fallback else None)
            if chosen:
                eff_shape, target_cls = chosen

        if not eff_shape or not target_cls:
            eff_shape = src_shape if (src_type == "uri" and src_shape) else "ANONYMOUS_SHAPE"
            ftypes_sorted = sorted(inst_types.get(focus, set()))
            target_cls = ftypes_sorted[0] if ftypes_sorted else "UNSCOPED_TARGET"

        grouped_nodes[(eff_shape, target_cls)].add(focus)

    triage_summary: list[dict[str, Any]] = []
    for (shape_iri, target_cls) in sorted(grouped_nodes.keys()):
        viol_count = len(grouped_nodes[(shape_iri, target_cls)])
        total_count = len(class_instances.get(target_cls, set()))
        if total_count == 0:
            ratio = 0.0
            attribution = "DATA_QUALITY_OR_ETL"
        else:
            raw_ratio = viol_count / total_count
            ratio = round(raw_ratio, 4)
            attribution = (
                "SUSPECT_SCHEMA_TOO_STRICT"
                if raw_ratio > threshold
                else "DATA_QUALITY_OR_ETL"
            )
        triage_summary.append(
            {
                "shape": shape_iri,
                "target_class": target_cls,
                "violating_instances": viol_count,
                "total_instances": total_count,
                "violation_ratio": ratio,
                "attribution": attribution,
            }
        )

    return len(violations_list), len(warnings_list), triage_summary
