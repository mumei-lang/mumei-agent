"""Tests for benchmark row outcome/vacuity derivation machinery."""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import derive_benchmark_row_outcomes as drv  # noqa: E402

FIXTURE = REPO / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json"


def test_substitute_contract_replaces_only_clauses():
    port = (
        "atom clamp_int(x: i64, lo: i64, hi: i64) -> i64\n"
        "    requires: lo >= 0;\n"
        "    ensures: result >= lo;\n"
        "    body: {\n        x\n    }\n"
    )
    out = drv.substitute_contract(port, "clamp_int", "lo >= 1", "result >= lo && result <= hi")
    assert out is not None
    assert "requires: lo >= 1;" in out
    assert "ensures: result >= lo && result <= hi;" in out
    assert "body: {\n        x\n    }\n" in out  # body byte-identical


def test_substitute_contract_rejects_missing_atom():
    assert drv.substitute_contract("atom other(x: i64) -> i64\n    requires: true;\n    ensures: true;\n    body: {\n x\n }\n", "nope", "true", "true") is None


def test_substitute_contract_rejects_missing_clauses():
    port = "atom f(x: i64) -> i64\n    body: {\n x\n }\n"
    assert drv.substitute_contract(port, "f", "true", "true") is None


def test_classify_proven():
    assert drv.classify({"status": "success", "diagnostics": []}, 0)["outcome"] == "proven"


def test_classify_refuted_only_on_verification_failure():
    doc = {"status": "failed", "unverifiable": 0, "infra_errors": 0,
           "diagnostics": [{"severity": "error", "message": "Verification Error: Postcondition violation"}]}
    assert drv.classify(doc, 1)["outcome"] == "refuted"


def test_classify_type_error_is_inconclusive_not_refuted():
    doc = {"status": "failed", "unverifiable": 0, "infra_errors": 0,
           "diagnostics": [{"severity": "error", "message": "Unknown function: foo"}]}
    assert drv.classify(doc, 1)["outcome"] == "inconclusive"


def test_classify_no_json_inconclusive():
    assert drv.classify(None, 2)["outcome"] == "inconclusive"


def test_fixture_extension_rows_carry_derived_vacuity_fields():
    fixture = json.loads(FIXTURE.read_text())
    ext = [c for c in fixture["cases"] if c["id"] == "PY05-D01"]
    assert len(ext) == 3
    for c in ext:
        # production semantics: FA rows never witness requires-nonemptiness through
        # the contradiction branch — inconclusive is the honest baseline label
        assert c["vacuity_flag"] == "inconclusive"
        assert c["vacuity_control_outcome"] == "inconclusive"
        assert c["buggy_outcome"] == "proven"
        assert c["fixed_outcome"] == "proven"


def test_fixture_extension_provenance_documented():
    fixture = json.loads(FIXTURE.read_text())
    assert "extension_note" in fixture["provenance"]
    assert "PY05-D01" in fixture["provenance"]["extension_note"]

    assert "PY06-D01" in fixture["provenance"]["extension_note"]


def test_py06_extension_rows_carry_derived_vacuity_fields():
    fixture = json.loads(FIXTURE.read_text())
    ext = [c for c in fixture["cases"] if c["id"] == "PY06-D01"]
    assert len(ext) == 3
    for c in ext:
        # same production-semantics baseline as PY05-D01: FA rows never witness
        # requires-nonemptiness through the contradiction branch
        assert c["vacuity_flag"] == "inconclusive"
        assert c["vacuity_control_outcome"] == "inconclusive"
        assert c["buggy_outcome"] == "proven"
        assert c["fixed_outcome"] == "proven"


def test_py06_extension_rows_are_struct_result_conservation_shaped():
    fixture = json.loads(FIXTURE.read_text())
    ext = [c for c in fixture["cases"] if c["id"] == "PY06-D01"]
    for c in ext:
        assert any("struct Posting" in s for s in c["struct_defs"])
        # baseline omits the conservation equality — otherwise not a false acceptance
        assert "result.operating + result.merchant + result.fees == operating + merchant + fees" not in c["ensures"]
        # division only by the constant denominator 10000 (TS03-D09 refinement)
        compact = (c["requires"] + c["ensures"]).replace(" ", "")
        for idx, ch in enumerate(compact):
            if ch == "/":
                assert compact[idx:idx + 6] == "/10000", "non-constant division reintroduces witness-controllable division"
        # surface-phrasing variation across runs sharing one reference digest
    assert len({c["requires"] for c in ext}) >= 2
    assert len({c["reference_fixed_mm_sha256"] for c in ext}) == 1


def test_round4_extension_rows_carry_derived_vacuity_fields():
    fixture = json.loads(FIXTURE.read_text())
    for did in ("PY07-D01", "PY08-D01", "TS04-D01"):
        ext = [c for c in fixture["cases"] if c["id"] == did]
        assert len(ext) == 3, did
        for c in ext:
            # same production-semantics baseline as PY05-D01/PY06-D01: FA rows never
            # witness requires-nonemptiness through the contradiction branch
            assert c["vacuity_flag"] == "inconclusive"
            assert c["vacuity_control_outcome"] == "inconclusive"
            assert c["buggy_outcome"] == "proven"
            assert c["fixed_outcome"] == "proven"
        # surface-phrasing variation across runs sharing one reference digest
        assert len({c["requires"] for c in ext}) >= 2
        assert len({c["reference_fixed_mm_sha256"] for c in ext}) == 1


def test_round4_extension_rows_are_measurement_only_specimens():
    fixture = json.loads(FIXTURE.read_text())
    specimens = {c["id"]: c["specimen"] for c in fixture["cases"]
                 if c["id"] in ("PY07-D01", "PY08-D01", "TS04-D01")}
    assert specimens["PY07-D01"] == "py-07-seq-posting"
    assert specimens["PY08-D01"] == "py-08-payout-split"
    # measurement rows never mix into audit-scoreboard specimens — TS04-D01 is the
    # multiplicative revision of ts-03-invoice-cli TS03-D09 extracted into the
    # measurement-only ts-04-invoice-discount specimen
    assert specimens["TS04-D01"] == "ts-04-invoice-discount"
    assert "TS04-D01" in fixture["provenance"]["extension_note"]


def test_fixture_total_and_distinct_counts():
    fixture = json.loads(FIXTURE.read_text())
    assert len(fixture["cases"]) == 228
    assert len({c["id"] for c in fixture["cases"]}) == 76


def test_fixture_row_key_ordering_consistent():
    fixture = json.loads(FIXTURE.read_text())
    canonical = list(fixture["cases"][0].keys())
    for c in fixture["cases"]:
        assert list(c.keys()) == canonical
