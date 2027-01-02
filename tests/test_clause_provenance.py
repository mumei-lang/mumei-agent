"""Unit tests for post-hoc clause provenance derivation."""
from __future__ import annotations

import json

from agent.clause_provenance import (
    all_inference_provenance,
    derive_clause_provenance,
    derive_spec_provenance,
    function_clause_provenance,
)


def _derive(clause, *, docstring_lines=(), params=(), annotations=None, body=""):
    return derive_clause_provenance(
        clause,
        docstring_lines=list(docstring_lines),
        param_names=set(params),
        annotations=annotations or {},
        body=body,
    )


def test_trivial_clause_is_none():
    for trivial in ("true", "", "1", "none"):
        row = _derive(trivial)
        assert row == {"source": "none", "quote": None, "line": None}


def test_docstring_provenance_with_modality():
    row = _derive(
        "recipient_count > 0",
        docstring_lines=[
            (3, "Split amount_cents across recipients."),
            (4, "recipient_count must be positive."),
        ],
        params={"amount_cents", "recipient_count"},
    )
    assert row["source"] == "docstring"
    assert row["quote"] == "recipient_count must be positive."
    assert row["line"] == 4


def test_docstring_provenance_with_numeric_constant():
    row = _derive(
        "max_items <= 100",
        docstring_lines=[(2, "max_items never exceeds 100 in this build.")],
        params={"max_items"},
    )
    assert row["source"] == "docstring"
    assert row["line"] == 2


def test_docstring_requires_subject_and_modality():
    # Subject present but no modality and no number -> no match.
    row = _derive(
        "recipient_count > 0",
        docstring_lines=[(3, "recipient_count is a parameter of this function.")],
        params={"recipient_count"},
    )
    assert row["source"] == "none"
    # Modality present but no subject -> no match.
    row = _derive(
        "recipient_count > 0",
        docstring_lines=[(3, "the pool must be positive.")],
        params={"recipient_count"},
    )
    assert row["source"] == "none"


def test_annotation_provenance_for_optional_nullability():
    row = _derive(
        "config is not None",
        params={"config"},
        annotations={"config": "Optional[Config]"},
    )
    assert row["source"] == "annotation"
    assert "Optional[Config]" in row["quote"]


def test_inference_provenance_for_nonzero_divisor():
    row = _derive(
        "recipient_count != 0",
        params={"amount_cents", "recipient_count"},
        body="def split_cents(amount_cents, recipient_count):\n    return amount_cents // recipient_count\n",
    )
    assert row["source"] == "inference"
    assert "recipient_count" in (row["quote"] or "")


def test_inference_not_claimed_without_body_evidence():
    row = _derive(
        "recipient_count != 0",
        params={"recipient_count"},
        body="def split_cents(amount_cents, recipient_count):\n    return amount_cents\n",
    )
    assert row["source"] == "none"


def test_unknown_provenance_is_none_not_guess():
    row = _derive(
        "result >= minimum_threshold",
        params={"minimum_threshold"},
        body="def f(minimum_threshold):\n    return minimum_threshold\n",
    )
    assert row == {"source": "none", "quote": None, "line": None}


def test_derive_spec_provenance_python_end_to_end():
    source = '''def split_cents(amount_cents: int, recipient_count: int) -> int:
    """Return each recipient share.

    recipient_count must be positive.
    """
    return amount_cents // recipient_count
'''
    atoms = [
        {
            "name": "split_cents",
            "inputs": [
                {"name": "amount_cents", "type": "i64"},
                {"name": "recipient_count", "type": "i64"},
            ],
            "return_type": "i64",
            "requires": "recipient_count != 0",
            "ensures": "true",
            "effects": [],
        }
    ]
    provenance = derive_spec_provenance(atoms, source, "python")
    assert provenance is not None
    entry = provenance["split_cents"]
    req = entry["requires"][0]
    assert req["clause"] == "recipient_count != 0"
    # Docstring states positivity but the clause is nonzero; both the
    # docstring modality match and the inference match are acceptable honest
    # provenance, with docstring preferred.
    assert req["source"] in {"docstring", "inference"}
    assert entry["ensures"][0]["source"] == "none"


def test_python_clause_provenance_distinguishes_colliding_methods():
    code = (
        "class First:\n    def divide(self, x, divisor): return x // divisor\n"
        "class Second:\n    def divide(self, x, divisor): return x\n"
    )
    for name in ("First_divide", "First.divide"):
        assert all_inference_provenance(function_clause_provenance(code, "python", name, "divisor != 0"))
    for name in ("Second_divide", "Second.divide", "divide"):
        assert not all_inference_provenance(function_clause_provenance(code, "python", name, "divisor != 0"))


def test_derive_spec_provenance_non_python_degrades_to_none():
    atoms = [
        {
            "name": "transfer",
            "inputs": [{"name": "amount", "type": "i64"}],
            "return_type": "i64",
            "requires": "amount > 0",
            "ensures": "true",
            "effects": [],
        }
    ]
    provenance = derive_spec_provenance(atoms, "func transfer() {}", "go")
    assert provenance is not None
    row = provenance["transfer"]["requires"][0]
    # Non-python languages have no docstring extraction yet; body inference
    # may still apply, but docstring provenance must never be fabricated.
    assert row["source"] in {"inference", "none"}


def test_derive_spec_provenance_empty_atoms_returns_none():
    assert derive_spec_provenance([], "def f(): pass", "python") is None


def test_compound_clause_splitting():
    source = '''def f(x: int, y: int) -> int:
    """f does things.

    x must be positive.
    """
    return x // y
'''
    atoms = [
        {
            "name": "f",
            "inputs": [{"name": "x", "type": "i64"}, {"name": "y", "type": "i64"}],
            "return_type": "i64",
            "requires": "x > 0 && y != 0",
            "ensures": "true",
            "effects": [],
        }
    ]
    provenance = derive_spec_provenance(atoms, source, "python")
    reqs = provenance["f"]["requires"]
    assert len(reqs) == 2
    assert reqs[0]["clause"] == "x > 0"
    assert reqs[0]["source"] == "docstring"
    assert reqs[1]["clause"] == "y != 0"
    assert reqs[1]["source"] == "inference"


def test_provenance_output_is_json_serializable():
    source = 'def f(x: int) -> int:\n    return x\n'
    atoms = [
        {
            "name": "f",
            "inputs": [{"name": "x", "type": "i64"}],
            "return_type": "i64",
            "requires": "true",
            "ensures": "result == x",
            "effects": [],
        }
    ]
    provenance = derive_spec_provenance(atoms, source, "python")
    json.dumps(provenance, sort_keys=True)


GO_AUTH_SNIPPET = """package main

// passwordMatches reports whether the password matches the account hash.
func passwordMatches(account *user, password string) bool {
	return subtle.ConstantTimeCompare(hashPassword(password, account.Salt), account.PasswordHash) == 1
}

// checked requires that account is never nil.
func checked(account *user) bool {
	if account == nil {
		return false
	}
	return account.Salt != nil
}
"""


def test_go_nil_dereference_requires_is_inference_provenance():
    rows = function_clause_provenance(GO_AUTH_SNIPPET, "go", "passwordMatches", "account != nil")
    assert len(rows) == 1
    assert rows[0]["source"] == "inference"
    assert "account.Salt" in (rows[0]["quote"] or "")


def test_go_docstring_intent_wins_over_inference():
    rows = function_clause_provenance(GO_AUTH_SNIPPET, "go", "checked", "account != nil")
    assert len(rows) == 1
    # The doc comment states the requirement with modality ("requires",
    # "never nil"), so provenance must reflect stated intent, not inference.
    assert rows[0]["source"] == "docstring"
    assert "never nil" in (rows[0]["quote"] or "")


def test_go_nil_clause_without_deref_is_not_inference():
    rows = function_clause_provenance(GO_AUTH_SNIPPET, "go", "checked", "password != nil")
    assert len(rows) == 1
    assert rows[0]["source"] in {"docstring", "none"}
    assert rows[0]["source"] != "inference"


def test_all_inference_provenance_requires_unanimity():
    assert all_inference_provenance([{"source": "inference"}])
    assert not all_inference_provenance([{"source": "inference"}, {"source": "docstring"}])
    assert not all_inference_provenance([])


def test_go_spec_provenance_end_to_end():
    atoms = [
        {"name": "passwordMatches", "requires": "account != nil", "ensures": "true",
         "inputs": [{"name": "account"}, {"name": "password"}]},
    ]
    provenance = derive_spec_provenance(atoms, GO_AUTH_SNIPPET, "go")
    assert provenance is not None
    req = provenance["passwordMatches"]["requires"][0]
    assert req["source"] == "inference"
