"""Deterministic multi-artifact release builder with tamper-proof pre-release verification."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml

# Allow both `python3 pipeline/build_release.py` and module import
sys.path.insert(0, str(Path(__file__).resolve().parent))
from triage import run_arq_json  # noqa: E402


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_manifest(root: Path, manifest_path: Path) -> None:
    if not manifest_path.is_file():
        raise RuntimeError(f"Missing verification manifest: {manifest_path}")
    lines = [ln.strip() for ln in manifest_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError(f"Empty verification manifest: {manifest_path}")
    for line in lines:
        parts = line.split("  ", 1)
        if len(parts) != 2:
            raise RuntimeError(f"Malformed manifest line: {line}")
        expected_hash, rel_path = parts
        target = (root / rel_path).resolve()
        if not target.is_file():
            raise RuntimeError(f"Manifest entry missing on disk: {rel_path}")
        actual_hash = sha256_file(target)
        if actual_hash != expected_hash:
            raise RuntimeError(
                f"SHA-256 mismatch for {rel_path}: expected {expected_hash}, got {actual_hash}. "
                "Re-run verify-full before building release."
            )


def run_cmd(cmd: list[str], stdout_path: Path | None = None) -> subprocess.CompletedProcess[str]:
    if stdout_path is not None:
        with stdout_path.open("w", encoding="utf-8") as out_f:
            proc = subprocess.run(cmd, stdout=out_f, stderr=subprocess.PIPE, text=True)
    else:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed ({' '.join(cmd)}): {proc.stderr.strip()}")
    return proc


def build_simple_jsonld(
    inferred_ttl: Path,
    output_path: Path,
    owned_prefixes: tuple[str, ...] = (),
) -> None:
    """Build a valid W3C JSON-LD flattened class & property dictionary via Jena arq."""
    # Single UNION query eliminates 1 JVM startup + TTL parse while keeping separate
    # OWL class and property FILTER branches for OWL 2 punning fidelity.
    q_combined = """
    PREFIX owl: <http://www.w3.org/2002/07/owl#>
    PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
    PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
    SELECT DISTINCT ?kind ?id ?ptype ?label ?comment ?parent ?domain ?range ?subProp WHERE {
      {
        BIND("class" AS ?kind)
        ?id a owl:Class .
        FILTER(isIRI(?id) && ?id != owl:Thing && ?id != owl:Nothing)
        OPTIONAL { ?id rdfs:label ?label }
        OPTIONAL { ?id rdfs:comment|skos:definition ?comment }
        OPTIONAL {
          ?id rdfs:subClassOf ?parent .
          FILTER(isIRI(?parent) && ?parent != ?id && ?parent != owl:Thing)
        }
      }
      UNION
      {
        BIND("prop" AS ?kind)
        ?id a ?ptype .
        FILTER(?ptype IN (owl:ObjectProperty, owl:DatatypeProperty, owl:AnnotationProperty))
        FILTER(isIRI(?id))
        OPTIONAL { ?id rdfs:label ?label }
        OPTIONAL { ?id rdfs:comment|skos:definition ?comment }
        OPTIONAL { ?id rdfs:domain ?domain . FILTER(isIRI(?domain)) }
        OPTIONAL { ?id rdfs:range ?range . FILTER(isIRI(?range)) }
        OPTIONAL {
          ?id rdfs:subPropertyOf ?subProp .
          FILTER(isIRI(?subProp) && ?subProp != ?id && ?subProp != owl:topObjectProperty && ?subProp != owl:topDataProperty)
        }
      }
    }
    ORDER BY ?kind ?id
    """
    cls_agg: dict[str, dict[str, set[str]]] = defaultdict(
        lambda: {"label": set(), "comment": set(), "parent": set()}
    )
    prop_agg: dict[str, dict[str, Any]] = {}
    for row in run_arq_json([inferred_ttl], q_combined).get("results", {}).get("bindings", []):
        cid = row["id"]["value"]
        if owned_prefixes and not cid.startswith(owned_prefixes):
            continue
        if row.get("kind", {}).get("value") == "class":
            cls_agg[cid]  # ensure key
            if "label" in row:
                cls_agg[cid]["label"].add(row["label"]["value"])
            if "comment" in row:
                cls_agg[cid]["comment"].add(row["comment"]["value"])
            if "parent" in row:
                cls_agg[cid]["parent"].add(row["parent"]["value"])
        else:
            if cid not in prop_agg:
                prop_agg[cid] = {
                    "ptype": row["ptype"]["value"].rsplit("#", 1)[-1],
                    "label": set(),
                    "comment": set(),
                    "domain": set(),
                    "range": set(),
                    "subPropertyOf": set(),
                }
            if "label" in row:
                prop_agg[cid]["label"].add(row["label"]["value"])
            if "comment" in row:
                prop_agg[cid]["comment"].add(row["comment"]["value"])
            if "domain" in row:
                prop_agg[cid]["domain"].add(row["domain"]["value"])
            if "range" in row:
                prop_agg[cid]["range"].add(row["range"]["value"])
            if "subProp" in row:
                prop_agg[cid]["subPropertyOf"].add(row["subProp"]["value"])

    graph_items: list[dict[str, Any]] = []
    for cid in sorted(cls_agg.keys()):
        entry: dict[str, Any] = {
            "@id": cid,
            "@type": "owl:Class",
            "label": sorted(cls_agg[cid]["label"]),
            "comment": sorted(cls_agg[cid]["comment"]),
            "parent": sorted(cls_agg[cid]["parent"]),
        }
        graph_items.append(entry)

    for pid in sorted(prop_agg.keys()):
        p = prop_agg[pid]
        entry = {
            "@id": pid,
            "@type": f"owl:{p['ptype']}",
            "label": sorted(p["label"]),
            "comment": sorted(p["comment"]),
            "domain": sorted(p["domain"]),
            "range": sorted(p["range"]),
            "subPropertyOf": sorted(p["subPropertyOf"]),
        }
        graph_items.append(entry)

    doc = {
        "@context": {
            "owl": "http://www.w3.org/2002/07/owl#",
            "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
            "label": "rdfs:label",
            "comment": "rdfs:comment",
            "parent": {"@id": "rdfs:subClassOf", "@type": "@id"},
            "domain": {"@id": "rdfs:domain", "@type": "@id"},
            "range": {"@id": "rdfs:range", "@type": "@id"},
            "subPropertyOf": {"@id": "rdfs:subPropertyOf", "@type": "@id"},
        },
        "@graph": graph_items,
    }
    output_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build_release(
    root: Path,
    config_path: Path | None = None,
    report_dir: Path | None = None,
    dist_dir: Path | None = None,
) -> int:
    root = root.resolve()
    cfg_path = (config_path or (root / "vv_config.yaml")).resolve()
    rep_dir = (report_dir or (root / "reports")).resolve()
    out_dir = (dist_dir or (root / "dist")).resolve()

    if not cfg_path.is_file():
        print(f"[build_release] ERROR: Missing config file: {cfg_path}", file=sys.stderr)
        return 99

    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    vv_report_path = rep_dir / "vv_report.json"
    vv_manifest_path = rep_dir / "manifest.sha256"
    inferred_ttl = rep_dir / "inferred_merged.ttl"

    if not vv_report_path.is_file():
        print(f"[build_release] ERROR: Missing {vv_report_path}. Run verify-full first.", file=sys.stderr)
        return 99

    report = json.loads(vv_report_path.read_text(encoding="utf-8"))
    if report.get("exit_code") != 0 or report.get("status") != "PASS":
        print(
            f"[build_release] BLOCKED: vv_report.json status={report.get('status')}, "
            f"exit_code={report.get('exit_code')} (must be PASS / 0).",
            file=sys.stderr,
        )
        return 99

    if report.get("mode") != "full":
        print(
            f"[build_release] BLOCKED: vv_report.json mode={report.get('mode')!r}; "
            "release requires verified --mode full (L1-L4).",
            file=sys.stderr,
        )
        return 99

    l2 = report.get("stages", {}).get("L2_reason", {})
    if l2.get("elk_fallback"):
        print(
            "[build_release] BLOCKED: L2 used ELK fallback with ignored axioms; "
            "release requires full HermiT verification.",
            file=sys.stderr,
        )
        return 99

    l4 = report.get("stages", {}).get("L4_shacl", {})
    if l4.get("status") != "PASS":
        print(
            f"[build_release] BLOCKED: L4_shacl status={l4.get('status')!r} (must be PASS).",
            file=sys.stderr,
        )
        return 99

    if not inferred_ttl.is_file():
        print(f"[build_release] ERROR: Missing {inferred_ttl}", file=sys.stderr)
        return 99

    # Tamper-proof re-verification of all input & report hashes recorded in reports/manifest.sha256
    verify_manifest(root, vv_manifest_path)

    out_dir.mkdir(parents=True, exist_ok=True)
    catalog_path = (root / cfg.get("catalog_path", "imports/catalog-v001.xml")).resolve()
    module_files = sorted((root / "modules").glob("*.ttl"))
    if not module_files:
        print("[build_release] ERROR: No module .ttl files found under modules/", file=sys.stderr)
        return 99

    base_out = out_dir / "ontology-base.ttl"
    full_out = out_dir / "ontology-full.ttl"
    simple_out = out_dir / "ontology-simple.jsonld"

    with tempfile.TemporaryDirectory(prefix="ovv_release_") as tmp_s:
        tmp = Path(tmp_s)
        base_raw = tmp / "base_raw.ttl"
        merge_cmd = [
            "robot",
            "--catalog",
            str(catalog_path),
            "merge",
            "--collapse-import-closure",
            "false",
            "--include-annotations",
            "true",
        ]
        for mf in module_files:
            merge_cmd.extend(["--input", str(mf)])
        merge_cmd.extend(["--output", str(base_raw)])
        run_cmd(merge_cmd)
        run_cmd(["riot", "--formatted=TURTLE", str(base_raw)], stdout_path=base_out)

    owned_prefixes = tuple(cfg.get("owned_namespace_prefixes") or [])
    run_cmd(["riot", "--formatted=TURTLE", str(inferred_ttl)], stdout_path=full_out)
    build_simple_jsonld(inferred_ttl, simple_out, owned_prefixes=owned_prefixes)

    # Validate all 3 release artifacts with Apache Jena riot before stamping dist/manifest.sha256
    run_cmd(["riot", "--validate", str(base_out), str(full_out), str(simple_out)])

    def _rel_or_abs(fp: Path) -> str:
        try:
            return fp.relative_to(root).as_posix()
        except ValueError:
            return fp.as_posix()

    dist_manifest_entries: list[Path] = [base_out, full_out, simple_out, vv_manifest_path]
    manifest_lines: list[str] = []
    for fp in sorted(dist_manifest_entries, key=_rel_or_abs):
        manifest_lines.append(f"{sha256_file(fp)}  {_rel_or_abs(fp)}")
    (out_dir / "manifest.sha256").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

    print(f"[build_release] SUCCESS: Built and validated 3 release artifacts in {out_dir}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Ontology V&V Release Builder")
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--report-dir", type=Path, default=None)
    parser.add_argument("--dist-dir", type=Path, default=None)
    args = parser.parse_args()
    try:
        return build_release(
            root=args.root,
            config_path=args.config,
            report_dir=args.report_dir,
            dist_dir=args.dist_dir,
        )
    except Exception as exc:
        print(f"[build_release] FATAL: {exc}", file=sys.stderr)
        return 99


if __name__ == "__main__":
    sys.exit(main())
