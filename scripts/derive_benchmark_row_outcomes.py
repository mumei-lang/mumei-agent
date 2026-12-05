#!/usr/bin/env python3
"""Benchmark row outcome/vacuity derivation for the LLM-contract benchmark fixture.

Derives ``buggy_outcome``/``fixed_outcome``/``vacuity_control_outcome``/``vacuity_flag``
for benchmark rows using production semantics — verbatim port of the semantics
documented in mumei-demo `scripts/measure_replacement_recheck.py` (which itself
cites production `run_contract_bench.vacuity_result` semantics):

- outcome classification: `mumei verify --json` output -> proven/refuted/inconclusive,
  where only verification failures refute (unknown functions/type errors are inconclusive)
- vacuity control: the row contract rendered onto the FIXED port with
  ``ensures: false``; control outcome is recorded verbatim
- vacuity_flag: ``ok`` iff control outcome is ``refuted`` OR (control is a spec
  contradiction AND the buggy port is refuted — a buggy refutation witnesses
  that some input satisfies requires); otherwise ``inconclusive``

Row contracts are substituted into the pinned port atoms (mumei-demo `proofs/`
tree) replacing only the requires/ensures clause lines; everything else stays
byte-identical, enforced by the same invariant check.

Never mutates the fixture. `--validate` compares derived labels against the
committed fixture labels for a stratified sample and reports mismatches
verbatim. `--rows FILE` derives outcome fields for staged new rows.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json"
MUMEI_DEMO_PROOFS = Path("/home/ubuntu/repos/mumei-demo/proofs")
TIMEOUT = 60

REFUTATION = re.compile(r"^Verification Error: (Postcondition|Call to \S+: precondition|Potential |"
                        r"(Loop )?[Ii]nvariant|[Tt]ermination|[Dd]ecreases)")


def classify(doc, returncode):
    """proven / refuted / inconclusive — verbatim port of mumei-demo mumei_verify.classify."""
    if doc is None:
        return {"outcome": "inconclusive", "status": f"no-json (exit {returncode})", "diagnostics": []}
    status = str(doc.get("status", ""))
    diags = [{"atom": d.get("atom", ""), "code": d.get("code", ""), "message": str(d.get("message", ""))[:300]}
             for d in doc.get("diagnostics", []) if d.get("severity", "error") == "error"]
    if status == "success" and returncode == 0:
        outcome = "proven"
    elif status == "failed" and int(doc.get("unverifiable", 0) or 0) == 0 and int(doc.get("infra_errors", 0) or 0) == 0:
        outcome = "refuted" if diags and all(REFUTATION.search(d["message"]) for d in diags) else "inconclusive"
    else:
        outcome = "inconclusive"
    return {"outcome": outcome, "status": status, "diagnostics": diags}


def verify_text(mumei_bin: str, text: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="bench-derive-") as tmp:
        path = Path(tmp) / "case.mm"
        path.write_text(text)
        try:
            proc = subprocess.run([mumei_bin, "verify", "--json", path.name], cwd=tmp,
                                  capture_output=True, text=True, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            return {"outcome": "inconclusive", "status": "timeout", "diagnostics": []}
        try:
            doc = json.loads(proc.stdout[proc.stdout.index("{"):]) if "{" in proc.stdout else None
        except json.JSONDecodeError:
            doc = None
        return classify(doc, proc.returncode)


def substitute_contract(port_text: str, atom: str, requires: str, ensures: str):
    """Verbatim port of mumei-demo substitute_contract."""
    m = re.search(rf"^(?:trusted\s+)?atom\s+{re.escape(atom)}\s*\(", port_text, re.M)
    if not m:
        return None
    b = port_text.find("body:", m.start())
    if b < 0:
        return None
    header = port_text[m.start():b]
    req_m = re.search(r"^(\s*requires:\s*)(.*?);\s*$", header, re.M | re.S)
    ens_m = re.search(r"^(\s*ensures:\s*)(.*?);\s*$", header, re.M | re.S)
    if not req_m or not ens_m:
        return None
    if not req_m.end(2) <= ens_m.start(2):
        return None
    new_header = header[:req_m.start(2)] + requires + header[req_m.end(2):ens_m.start(2)] + ensures + header[ens_m.end(2):]
    return port_text[:m.start()] + new_header + port_text[b:]


def find_port(specimen: str, cid: str, proofs_root: Path = MUMEI_DEMO_PROOFS) -> Path | None:
    for cand in proofs_root.rglob(cid):
        if (cand / "buggy.mm").is_file() and specimen in str(cand):
            return cand
    return None


def atom_name_of(port_text: str) -> str | None:
    m = re.search(r"^(?:trusted\s+)?atom\s+(\w+)\s*\(", port_text, re.M)
    return m.group(1) if m else None


def derive_row(row: dict, mumei_bin: str, proofs_root: Path = MUMEI_DEMO_PROOFS) -> dict:
    """Derive the four outcome/vacuity fields for one benchmark row."""
    port = find_port(row["specimen"], row["id"], proofs_root)
    if port is None:
        return {"_error": f"port not found for {row['specimen']}/{row['id']}"}
    buggy_text = (port / "buggy.mm").read_text()
    fixed_text = (port / "fixed.mm").read_text()
    atom = atom_name_of(fixed_text)
    if not atom:
        return {"_error": "port atom unparsable"}
    rendered = {}
    for variant, text in (("buggy", buggy_text), ("fixed", fixed_text)):
        out = substitute_contract(text, atom, row["requires"], row["ensures"])
        if out is None:
            return {"_error": f"substitution failed for {variant}"}
        rendered[variant] = out
    control_text = re.sub(r"^(\s*ensures:\s*).*;\s*$", r"\g<1>false;", rendered["fixed"], count=1, flags=re.M)
    control = verify_text(mumei_bin, control_text)
    buggy_res = verify_text(mumei_bin, rendered["buggy"])
    fixed_res = verify_text(mumei_bin, rendered["fixed"])
    contradiction = control["status"] == "failed" and control["diagnostics"] and all(
        "Spec contradiction" in d["message"] or REFUTATION.search(d["message"]) for d in control["diagnostics"]
    )
    vacuity_passed = control["outcome"] == "refuted" or (contradiction and buggy_res["outcome"] == "refuted")
    return {
        "buggy_outcome": buggy_res["outcome"],
        "fixed_outcome": fixed_res["outcome"],
        "vacuity_control_outcome": control["outcome"],
        "vacuity_flag": "ok" if vacuity_passed else "inconclusive",
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--mumei-bin", required=True)
    p.add_argument("--validate", action="store_true", help="validate derivation against committed labels (stratified sample)")
    p.add_argument("--validate-all", action="store_true", help="validate against ALL committed rows")
    p.add_argument("--rows", type=Path, help="staged rows json file — derive fields and print enriched rows")
    args = p.parse_args(argv)

    fixture = json.loads(FIXTURE.read_text())
    cases = fixture["cases"]

    if args.validate or args.validate_all:
        if args.validate_all:
            sample = cases
        else:
            # stratified sample: up to 2 rows per (buggy_outcome, vacuity_flag) class
            by_class = {}
            for c in cases:
                by_class.setdefault((c["buggy_outcome"], c["vacuity_flag"]), []).append(c)
            sample = [c for key in sorted(by_class) for c in by_class[key][:2]]
        mismatches = []
        for i, c in enumerate(sample):
            derived = derive_row(c, args.mumei_bin)
            for field in ("buggy_outcome", "fixed_outcome", "vacuity_control_outcome", "vacuity_flag"):
                if derived.get("_error"):
                    mismatches.append({"id": c["id"], "run": c["run"], "error": derived["_error"]})
                    break
                if derived[field] != c[field]:
                    mismatches.append({"id": c["id"], "run": c["run"], "field": field,
                                       "derived": derived[field], "committed": c[field]})
            print(f"[{i+1}/{len(sample)}] {c['id']} run{c['run']}", file=sys.stderr)
        report = {"sample_size": len(sample), "mismatches": mismatches,
                  "mismatch_count": len(mismatches)}
        print(json.dumps(report, indent=2))
        return 0 if not mismatches else 1

    if args.rows:
        staged = json.loads(args.rows.read_text())
        rows = staged["rows"] if isinstance(staged, dict) and "rows" in staged else staged
        enriched = []
        for row in rows:
            derived = derive_row(row, args.mumei_bin)
            out = dict(row)
            if "_error" in derived:
                out["_error"] = derived["_error"]
            else:
                for field in ("buggy_outcome", "fixed_outcome", "vacuity_control_outcome", "vacuity_flag"):
                    out[field] = derived[field]
            enriched.append(out)
        print(json.dumps(enriched, indent=2))
        return 0

    p.error("one of --validate/--validate-all/--rows required")
    return 2


if __name__ == "__main__":
    sys.exit(main())
