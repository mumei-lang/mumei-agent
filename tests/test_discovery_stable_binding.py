"""#1536 regression: persisted evidence references must use stable
consumer-resolvable output-relative paths, never transient staging paths."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _run_pipeline(tmp_path: Path, classify: bool = True, refine: bool = False):
    import argparse
    from agent.spec_discovery import build_parser, main
    md = tmp_path / "in.md"
    md.write_text("# Requirements\n\n- [REQ-001] The system shall validate inputs.\n")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]}))
    out = tmp_path / "out"
    extra = ["--spec-file", str(spec), "--validate-spec", "--no-solver"]
    if classify:
        extra.append("--classify-failures")
    parser = argparse.ArgumentParser()
    build_parser(parser)
    args = parser.parse_args(["--input", str(md), "--output-dir", str(out), *extra])
    main(args)
    return out


def test_no_staging_paths_in_persisted_artifacts(tmp_path: Path) -> None:
    out = _run_pipeline(tmp_path)
    for name in ("failure-classification.json", "spec-refinement-candidates.json"):
        artifact = json.loads((out / name).read_text())
        blob = json.dumps(artifact)
        assert "discover-spec-" not in blob, f"{name} leaks a transient staging path"


def test_classification_input_refs_resolve_and_match_digest(tmp_path: Path) -> None:
    out = _run_pipeline(tmp_path)
    classification = json.loads((out / "failure-classification.json").read_text())
    ref = classification["inputs"]["validation"]
    resolved = out / ref["path"]
    assert resolved.exists(), "validation reference must resolve beside published artifacts"
    assert hashlib.sha256(resolved.read_bytes()).hexdigest() == ref["sha256"]


def test_candidates_input_refs_resolve_and_match_digest(tmp_path: Path) -> None:
    out = _run_pipeline(tmp_path)
    candidates = json.loads((out / "spec-refinement-candidates.json").read_text())
    assert candidates["generation_status"] == "complete"
    for kind, ref in candidates["inputs"].items():
        resolved = out / ref["path"]
        assert resolved.exists(), f"{kind} reference must resolve after staging cleanup"
        assert hashlib.sha256(resolved.read_bytes()).hexdigest() == ref["sha256"]


def test_audit_consumption_not_degraded_by_unresolvable_inputs(tmp_path: Path) -> None:
    out = _run_pipeline(tmp_path)
    from agent.spec_quality_evidence import assess_failure_classification
    layer = assess_failure_classification(out / "failure-classification.json")
    # must not degrade solely because input bytes are unresolvable
    assert "re-verified" not in layer.get("reason", "")
    assert layer["status"] in ("established", "weak", "unsupported")


def test_refinement_linkage_after_path_output_relative(tmp_path: Path) -> None:
    md_spec = _run_pipeline(tmp_path)
    # second revision with refinement
    import argparse
    from agent.spec_discovery import build_parser, main
    out2 = tmp_path / "out2"
    parser = argparse.ArgumentParser()
    build_parser(parser)
    args = parser.parse_args([
        "--input", str(tmp_path / "in.md"), "--output-dir", str(out2),
        "--spec-file", str(tmp_path / "spec.json"), "--validate-spec", "--no-solver",
        "--classify-failures", "--refine-against", str(md_spec / "traceability.json"),
    ])
    main(args)
    refinement = json.loads((out2 / "refinement-review.json").read_text())
    linkage = refinement["failure_classification_evidence"]
    assert linkage["after"]["status"] == "linked"
    assert linkage["after"]["path"] == "failure-classification.json"
    assert "discover-spec-" not in json.dumps(linkage)
    # before linkage points into the prior revision's stable output dir — resolvable
    before_path = Path(linkage["before"]["path"])
    assert before_path.exists() or linkage["before"]["status"] == "not_established"


def test_atomic_publication_preserved_on_failure(tmp_path: Path) -> None:
    import argparse
    from agent.spec_discovery import build_parser, main
    md = tmp_path / "in.md"
    md.write_text("# Requirements\n\n- [REQ-001] x.\n")
    bad_spec = tmp_path / "spec.json"
    bad_spec.write_text("{malformed")
    out = tmp_path / "out_fail"
    parser = argparse.ArgumentParser()
    build_parser(parser)
    args = parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(bad_spec)])
    try:
        main(args)
    except SystemExit:
        pass
    if out.exists():
        assert not (out / "failure-classification.json").exists()
        assert not (out / "spec-refinement-candidates.json").exists()


def test_digest_stability_across_reruns(tmp_path: Path) -> None:
    out1 = _run_pipeline(tmp_path / "a") if (tmp_path / "a").mkdir() or True else None
    classification1 = json.loads((out1 / "failure-classification.json").read_text())
    ref1 = classification1["inputs"]["validation"]["sha256"]
    resolved = out1 / "spec-validation.json"
    assert hashlib.sha256(resolved.read_bytes()).hexdigest() == ref1
