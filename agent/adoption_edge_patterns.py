"""Recurring real-OSS adoption edge patterns — honest catalog and coverage rows.

Real-OSS adoption evidence is noisy because recurring host-language patterns
(EAFP exception flow, Mapping-style dynamic keys, count/maxsplit semantics,
TYPE_CHECKING-only imports, negative indexing and slicing) are neither
honestly modeled nor explicitly bounded. Unbounded, these patterns get
misread as defects, as unsupported extraction, or as false specification
coverage.

This module is deliberately additive and report-only:

- it catalogs each recurring pattern with a classification from the pinned
  vocabulary (modelable / deliberate_domain_narrowing / unsupported_extraction
  / environment_limitation / coverage_limitation);
- it scans Python source statically and emits machine-readable coverage
  limitation rows describing what is NOT modeled — a row is never a defect
  verdict, never an acceptance signal, and never zero coverage;
- rows never suppress, rewrite or weaken any defect finding, contract
  inference or verdict produced elsewhere; verification results and LLM
  hypotheses stay in their own lanes;
- nothing here weakens a specification to improve acceptance. Patterns are
  either honestly modeled elsewhere or explicitly bounded here.

Integration boundary: mumei-agent#1600 owns the tier vocabulary. These rows
carry only the classification vocabulary above plus an explicit evidence
class; they never use a single approval/correctness score, and they are
additive data on `ForeignCodeValidationResult.coverage_limitations` so the
tier layer can adopt them without this slice anticipating its vocabulary.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

ROW_SCHEMA = "mumei-agent.adoption-coverage-limitation/v0"

# pinned classification vocabulary — never renamed, never extended silently
CLASSIFICATIONS = frozenset(
    {
        "modelable",
        "deliberate_domain_narrowing",
        "unsupported_extraction",
        "environment_limitation",
        "coverage_limitation",
    }
)

# evidence class of every row this module emits: the row reports a statically
# observed source pattern. It is finite observation of syntax, never a verdict
# about runtime behavior, correctness, approval or adequacy.
EVIDENCE_CLASS = "finite_static_observation"


@dataclass(frozen=True)
class EdgePattern:
    """One cataloged recurring real-OSS edge pattern."""

    pattern: str
    classification: str
    semantics: str
    remaining_limitation: str

    def __post_init__(self) -> None:
        if self.classification not in CLASSIFICATIONS:
            raise ValueError(f"unknown classification {self.classification!r}")


# The catalog is the pinned source of truth. `modelable` entries are listed
# for completeness of the taxonomy: they appear in the catalog but scanning
# never emits rows for them, because a modeled pattern is not a limitation.
CATALOG: tuple[EdgePattern, ...] = (
    EdgePattern(
        pattern="python_eafp_exception_flow",
        classification="coverage_limitation",
        semantics=(
            "EAFP style uses try/except as data-dependent control flow. The contract extractor "
            "models only the no-exception path of the wrapped operations; exception-type-dependent "
            "branching, exception arguments and finally-time effects have no contract representation."
        ),
        remaining_limitation=(
            "behavior on the exception path is not_established — defects that only manifest through "
            "exception control flow are outside the model and are never reported as absent"
        ),
    ),
    EdgePattern(
        pattern="python_mapping_dynamic_keys",
        classification="coverage_limitation",
        semantics=(
            "Mapping subscripts with data-dependent keys (variable, computed or star-unpacked) "
            "have no finite key universe the contract model can enumerate; key presence, KeyError "
            "boundaries and aliasing between keys are outside bounded contract semantics."
        ),
        remaining_limitation=(
            "key-dependent behavior is not_established — a wrong-key defect is never reported as absent"
        ),
    ),
    EdgePattern(
        pattern="python_count_maxsplit_semantics",
        classification="coverage_limitation",
        semantics=(
            "str.split/rsplit with an explicit maxsplit and str.replace with an explicit count bind "
            "the number of operations. Neither the count-bounded nor the unbounded operation is modeled "
            "by contract extraction today — there is no unbounded model to narrow toward, so this is an "
            "honest coverage limitation rather than a deliberate domain narrowing."
        ),
        remaining_limitation=(
            "operation-count-dependent behavior is not_established — a defect that depends on the "
            "exact count/maxsplit boundary is never reported as absent"
        ),
    ),
    EdgePattern(
        pattern="python_type_checking_only_imports",
        classification="coverage_limitation",
        semantics=(
            "Names imported under TYPE_CHECKING do not exist at runtime. Annotations referencing "
            "them are typing-time constraints only and never constrain runtime behavior."
        ),
        remaining_limitation=(
            "annotation-only constraints are not runtime coverage — mistyped runtime behavior inside "
            "functions annotated with TYPE_CHECKING-only symbols is never reported as absent"
        ),
    ),
    EdgePattern(
        pattern="python_negative_index_slicing",
        classification="deliberate_domain_narrowing",
        semantics=(
            "Python negative indices and slice bounds wrap around the sequence length; the contract "
            "integer model treats indices arithmetically. This mirrors the deliberate floor-division "
            "narrowing already documented for ``//`` and ``%``."
        ),
        remaining_limitation=(
            "wraparound index behavior is not_established — an off-by-one defect that only appears "
            "through negative indexing is never reported as absent"
        ),
    ),
)

_CATALOG_BY_PATTERN = {entry.pattern: entry for entry in CATALOG}


def _row(pattern: str, *, line: int | None, detail: str) -> dict[str, object]:
    entry = _CATALOG_BY_PATTERN[pattern]
    return {
        "schema": ROW_SCHEMA,
        "pattern": entry.pattern,
        "classification": entry.classification,
        "evidence_class": EVIDENCE_CLASS,
        "line": line,
        "detail": detail,
        "not_established": entry.remaining_limitation,
        "never": (
            "this row is a coverage limitation, never a defect verdict, never acceptance, "
            "never zero coverage, and it suppresses no finding"
        ),
    }


def coverage_row(pattern: str, *, line: int | None, detail: str) -> dict[str, object]:
    """Build a catalog-bound coverage row for integration boundaries."""
    return _row(pattern, line=line, detail=detail)


def scan_python_source(code: str) -> list[dict[str, object]]:
    """Statically scan Python source for cataloged adoption edge patterns.

    Returns machine-readable coverage limitation rows. Scanning never raises:
    unparseable source yields no rows — the parse failure is reported by the
    extraction pipeline, never hidden here.
    """
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, MemoryError):
        return []

    rows: list[dict[str, object]] = []

    def is_dynamic_key(subscript: ast.Subscript) -> bool:
        slc = subscript.slice
        if isinstance(slc, ast.Slice):
            return False
        # constant integer/string keys are enumerable; anything else is
        # data-dependent (variables, calls, arithmetic, starred unpacking)
        return not isinstance(slc, ast.Constant)

    def negative_index_present(node: ast.AST) -> bool:
        for child in ast.walk(node):
            if (
                isinstance(child, ast.UnaryOp)
                and isinstance(child.op, ast.USub)
                and isinstance(child.operand, ast.Constant)
                and isinstance(child.operand.value, int)
                and child.operand.value > 0
            ):
                return True
        return False

    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and node.handlers:
            rows.append(
                _row(
                    "python_eafp_exception_flow",
                    line=node.lineno,
                    detail="try/except used as control flow — exception paths are outside the contract model",
                )
            )
        elif isinstance(node, ast.If):
            test = node.test
            if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
                rows.append(
                    _row(
                        "python_type_checking_only_imports",
                        line=node.lineno,
                        detail="TYPE_CHECKING-only block — names here never exist at runtime",
                    )
                )
            elif (
                isinstance(test, ast.Attribute)
                and test.attr == "TYPE_CHECKING"
            ):
                rows.append(
                    _row(
                        "python_type_checking_only_imports",
                        line=node.lineno,
                        detail="TYPE_CHECKING-only block — names here never exist at runtime",
                    )
                )
        elif isinstance(node, ast.Subscript):
            if isinstance(node.slice, ast.Slice):
                if negative_index_present(node.slice):
                    rows.append(
                        _row(
                            "python_negative_index_slicing",
                            line=node.lineno,
                            detail="slice with negative bound — wraparound indexing is deliberately narrowed",
                        )
                    )
            elif negative_index_present(node.slice):
                rows.append(
                    _row(
                        "python_negative_index_slicing",
                        line=node.lineno,
                        detail="negative index — wraparound indexing is deliberately narrowed",
                    )
                )
            elif is_dynamic_key(node):
                rows.append(
                    _row(
                        "python_mapping_dynamic_keys",
                        line=node.lineno,
                        detail="subscript with a data-dependent key or index — key/index-dependent behavior is outside the model (statically indistinguishable mapping vs sequence access is honestly over-approximated)",
                    )
                )
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            bound_arg: ast.expr | None = None
            if attr in {"split", "rsplit"}:
                if len(node.args) >= 2:
                    bound_arg = node.args[1]
                else:
                    for kw in node.keywords:
                        if kw.arg == "maxsplit":
                            bound_arg = kw.value
            elif attr == "replace":
                if len(node.args) >= 3:
                    bound_arg = node.args[2]
                else:
                    for kw in node.keywords:
                        if kw.arg == "count":
                            bound_arg = kw.value
            # None is the unbounded default — no row, never noise. An explicit
            # integer or any dynamic non-None expression means operation-count-
            # dependent behavior exists (or may exist) and the limitation applies;
            # the detail distinguishes statically known from data-dependent bounds
            if bound_arg is not None and not (
                isinstance(bound_arg, ast.Constant) and bound_arg.value is None
            ):
                static_bound = isinstance(bound_arg, ast.Constant) and isinstance(bound_arg.value, int)
                detail = (
                    f"{attr} with explicit count/maxsplit — operation-count-dependent behavior is outside the model"
                    if static_bound
                    else f"{attr} with data-dependent count/maxsplit — behavior may depend on the count and is outside the model"
                )
                rows.append(
                    _row(
                        "python_count_maxsplit_semantics",
                        line=node.lineno,
                        detail=detail,
                    )
                )

    rows.sort(key=lambda r: (r["line"] if isinstance(r["line"], int) else 0, str(r["pattern"])))
    return rows


def scan_source(code: str, language: str) -> list[dict[str, object]]:
    """Language-dispatched scanning. Only Python patterns are cataloged in
    this slice; other languages honestly emit no rows rather than pretending
    coverage analysis ran."""
    if language == "python":
        return scan_python_source(code)
    return []
