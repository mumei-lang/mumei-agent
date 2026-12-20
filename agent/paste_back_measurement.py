"""Measure whether displayed expressions can be pasted back, not whether they prove."""
from __future__ import annotations

import json
import math
import re
import subprocess
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def _nonfinite(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        _nonfinite(value)
    return number


def load_json(text: str) -> object:
    try:
        return json.loads(
            text, object_pairs_hook=_unique_object, parse_constant=_nonfinite, parse_float=_finite_float,
        )
    except RecursionError:
        raise ValueError("JSON nesting is too deep") from None


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def _array(value: object) -> list:
    if not isinstance(value, list):
        raise ValueError("expected a JSON array")
    return value


_LEAN_LOCATION = r"(?:[^\r\n]+\.lean:\d+:\d+: )?"
_LEAN_UNSOLVED = re.compile(rf"^{_LEAN_LOCATION}error: {_LEAN_LOCATION}unsolved goals\s*$")
_LEAN_DIAGNOSTIC = re.compile(rf"^{_LEAN_LOCATION}(?:error|warning|info):")


def _lean_goals(log: str) -> list[str | None]:
    goals: list[str | None] = []
    block: list[str] | None = None
    continuation = False
    for line in log.splitlines():
        if _LEAN_UNSOLVED.search(line):
            if block is not None:
                goals.extend(block or [None])
            block, continuation = [], False
        elif _LEAN_DIAGNOSTIC.search(line):
            if block is not None:
                goals.extend(block or [None])
            block, continuation = None, False
        elif block is not None and line.lstrip().startswith("⊢"):
            block.append(line.lstrip()[1:].lstrip())
            continuation = True
        elif block is not None and continuation and line.startswith((" ", "\t")) and line.strip():
            block[-1] += "\n" + line
        else:
            continuation = False
    if block is not None:
        goals.extend(block or [None])
    return goals


def _expressions(surface: str, payload: object, atom: str | None) -> list[str | None]:
    if surface == "lean_goal":
        if not isinstance(payload, str):
            raise ValueError("expected a Lean build log")
        values = _lean_goals(payload)
    elif surface == "verify_message":
        records = _array(_object(payload).get("diagnostics", []))
        values = [record if isinstance(record, str) else _object(record).get("message")
                  for record in records]
    elif surface == "verify_clause":
        records = _array(_object(payload).get("ensures_outcomes", []))
        values = [_object(record).get("clause") for record in records]
    elif surface == "verify_invariant":
        records = _object(payload).get("inferred_invariants", [])
        # verify emits an array for an atom report, or an atom-keyed map in its run summary.
        if isinstance(records, dict):
            if not isinstance(atom, str) or not atom.strip():
                raise ValueError("atom must be a nonblank string for an invariant map")
            records = records.get(atom, [])
        values = [
            value
            for record in _array(records)
            for value in (_array(_object(record).get("adopted", [])) or [None])
        ]
    else:
        raise ValueError("unknown display surface")
    if any(value is not None and not isinstance(value, str) for value in values):
        raise ValueError("expected a string or null in a display slot")
    return values or [None]


def _run(
    binary: Path, args: list[str], cwd: Path, *, env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            [str(binary), *args], cwd=cwd, capture_output=True, encoding="utf-8",
            stdin=subprocess.DEVNULL, timeout=60, check=False, env=env,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None


_PASTE_ATOM = "paste_back_probe"
_SCALAR_LITERALS = {"i64": "0", "f64": "0.0", "bool": "false"}
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_BINDING_TYPE = re.compile(r"i64|f64|bool|\[(?:i64|f64|bool)\]")
_CHECKED_CLAUSE_OUTCOMES = {"proved", "always_false", "fails_on_some_inputs", "fails", "unknown"}
_SYNTAX_ERROR = re.compile(
    r"unexpected (?:trailing input|token)|expected .+ (?:at|but found)"
)
_PARSER_RECOVERY = re.compile(
    r"\b__mumei_(?:unexpected_token|missing_else_branch|missing_range_bound)\b"
)
_UNRESOLVED_ENSURES = "Verification Error: unresolved name(s) in ensures:"
_TYPING_ERROR = re.compile(
    r"^Type Error:|^Verification Error: ensures clause .+ must lower to boolean$|"
    r"^Verification Error: failed to lower ensures clause .+: Verification Error: Expected (?:int|bool|real)\b"
)


def _mumei_source(expression: str, context: dict) -> str | None:
    if context.keys() - {"bindings", "return_type", "requires"}:
        raise ValueError("unknown Mumei context field")
    bindings = _object(context.get("bindings"))
    return_type = context.get("return_type")
    requires = context.get("requires", "true")
    if not isinstance(return_type, str) or not all(isinstance(ty, str) for ty in bindings.values()):
        raise ValueError("expected string types for Mumei bindings and return_type")
    if not isinstance(requires, str) or not requires.strip():
        raise ValueError("expected a nonblank Mumei precondition")
    if return_type not in _SCALAR_LITERALS or any(
        not _IDENTIFIER.fullmatch(name) or name == "result" or not _BINDING_TYPE.fullmatch(ty)
        for name, ty in bindings.items()
    ):
        return None
    # Keep a displayed expression in one clause without accepting a new atom or clause.
    if any(re.search(r"[;{}\r\n\x00]|//", clause) for clause in (expression, requires)):
        return None
    params = ", ".join(f"{name}: {ty}" for name, ty in bindings.items())
    # Boolean lowering still checks both operands, but proof validity does not
    # depend on the expression or the dummy result. Still replay the original
    # precondition: lowering can generate side obligations such as d != 0.
    return (
        f"atom {_PASTE_ATOM}({params}) -> {return_type}\n"
        f"requires: {requires};\nensures: (({expression}) || true);\n"
        f"body: {{ {_SCALAR_LITERALS[return_type]} }}\n"
    )


def _check_mumei(
    binary: Path, source: str, cwd: Path,
    **run_options: Mapping[str, str],
) -> tuple[str, str, str | None]:
    path = cwd / "probe.mm"
    path.write_text(source, encoding="utf-8")
    process = _run(binary, ["verify", path.name, "--json", "--disable-execution-log"], cwd, **run_options)
    if process is None:
        return "not_run", "not_run", None
    try:
        report = _object(load_json(process.stdout))
    except ValueError:
        return "not_run", "not_run", None
    version = report.get("z3_version")
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:\.\d+)?", version):
        version = None
    if type(report.get("exit_code")) is not int or report["exit_code"] != process.returncode:
        return "not_run", "not_run", version
    if process.returncode == 4:
        reason = report.get("raw_reason")
        if report.get("status") == "input_error" and isinstance(reason, str) and reason.startswith(
            "Syntax error(s) in 'probe.mm':"
        ):
            return "failed", "not_run", version
        return "not_run", "not_run", version
    # An inconclusive solver run cannot pass the replay. Unsupported fragments
    # can still carry an explicit checked-parser failure, e.g. malformed syntax.
    outcome = report.get("outcome_class")
    if (
        process.returncode not in {0, 1, 3} or report.get("atom") != _PASTE_ATOM
        or outcome in ("timeout", "resource_limit")
    ):
        return "not_run", "not_run", version

    # `mumei check` accepts some malformed contract expressions. The verify
    # report distinguishes checked clauses from skipped ones.
    outcomes = report.get("ensures_outcomes")
    if process.returncode != 3 and isinstance(outcomes, list) and len(outcomes) == 1 and all(
        isinstance(entry, dict) and isinstance(entry.get("outcome"), str)
        and entry["outcome"] in _CHECKED_CLAUSE_OUTCOMES
        for entry in outcomes
    ):
        return "passed", "passed", version
    reason = report.get("reason")
    if isinstance(reason, str):
        if reason.startswith(_UNRESOLVED_ENSURES):
            if _PARSER_RECOVERY.search(reason):
                return "failed", "not_run", version
            return "passed", "failed", version
        if _TYPING_ERROR.search(reason):
            return "passed", "failed", version
    diagnostics = report.get("diagnostics")
    if isinstance(diagnostics, list):
        for entry in diagnostics:
            message = entry.get("message") if isinstance(entry, dict) else None
            if isinstance(message, str) and message.startswith("Skipped unsupported Z3 clause: ensures clause '"):
                _, separator, explanation = message.rpartition("': ")
                if separator and _SYNTAX_ERROR.search(explanation):
                    return "failed", "not_run", version
    return "not_run", "not_run", version


def _lean_binders_supported(binders: str) -> bool:
    # The baseline replays parenthesized binders, not declarations or commands.
    if re.search(r"[\r\n\x00]", binders):
        return False
    # Delimiters inside a complete string literal are not part of the binder structure.
    structure = re.sub(r'"(?:\\.|[^"\\])*"', "x", binders)
    if re.search(r'[;#"]|--|/-', structure):
        return False
    depth = 0
    for char in structure:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return False
        elif depth == 0 and not char.isspace():
            return False
    return depth == 0


def _lean_context(context: object, expressions: list[str | None]) -> list[str | None]:
    # Goals within one diagnostic can reuse a local name with a different type.
    # Align contexts with extracted slots, including slots with no target.
    binders = _array(_object(context).get("binders"))
    if len(binders) != len(expressions) or any(
        not isinstance(item, str) if expression and expression.strip() else item is not None
        for item, expression in zip(binders, expressions)
    ):
        raise ValueError("expected one Lean binder string per target and null for missing targets")
    return binders


def _check_lean(binary: Path, expression: str, binders: str, cwd: Path) -> tuple[str, str]:
    # Parsing a term as data first prevents type errors from being counted as
    # parse failures and checks complete consumption before interpolation.
    path = cwd / "Probe.lean"
    path.write_text(
        "import Lean\nopen Lean\nrun_cmd\n"
        f"  match Parser.runParserCategory (← getEnv) `term {json.dumps(expression, ensure_ascii=False)} with\n"
        '  | .ok _ => logInfo "paste_back_parse_ok"\n'
        '  | .error _ => throwError "paste_back_parse_failed"\n',
        encoding="utf-8",
    )
    parsing = _run(binary, [path.name], cwd)
    if parsing is None:
        return "not_run", "not_run"
    if parsing.returncode == 1 and ": error: paste_back_parse_failed" in parsing.stdout:
        return "failed", "not_run"
    if parsing.returncode != 0 or "paste_back_parse_ok" not in parsing.stdout.splitlines():
        return "not_run", "not_run"
    path.write_text(
        f"import Lean\nexample {binders} : Sort _ :=\n  ({expression}\n  )\n",
        encoding="utf-8",
    )
    checking = _run(binary, [path.name], cwd)
    if checking is None:
        return "passed", "not_run"
    if checking.returncode == 0:
        if "declaration uses 'sorry'" in checking.stdout:
            return "passed", "not_run"
        return "passed", "passed"
    # Errors in the setup are not failures of the pasted term (line 3 onward).
    errors = re.findall(r"^Probe\.lean:(\d+):\d+: error:", checking.stdout, re.MULTILINE)
    if checking.returncode == 1 and errors and all(int(line) >= 3 for line in errors):
        return "passed", "failed"
    return "passed", "not_run"


_EXPECTED_INTENT = {
    "type_passed": "intended_positive",
    "parse_failed": "intended_negative",
    "type_failed": "intended_negative",
    "missing": "coverage_control",
    "out_of_scope": "coverage_control",
}


def _summary(rows: list[dict]) -> dict:
    outcomes = Counter(row["outcome"] for row in rows)
    expectations = Counter(row["expectation"] for row in rows)
    denominator = len(rows) - outcomes["missing"] - outcomes["out_of_scope"]
    parse_success = sum(row["parse"] == "passed" for row in rows)
    type_success = sum(row["type_check"] == "passed" for row in rows)
    parse_not_run = sum(row["parse"] == "not_run" for row in rows)
    return {
        "denominator": denominator,
        "parse_success": parse_success,
        "parse_failure": outcomes["parse_failed"],
        "parse_not_run": parse_not_run,
        "type_check_success": type_success,
        "type_check_failure": outcomes["type_failed"],
        "type_check_not_run": sum(row["type_check"] == "not_run" for row in rows),
        "not_run": outcomes["not_run"],
        "missing": outcomes["missing"],
        "out_of_scope": outcomes["out_of_scope"],
        "parse_rate": parse_success / denominator if denominator and not parse_not_run else None,
        "type_check_rate": type_success / denominator if denominator and not outcomes["not_run"] else None,
        "expectations": {key: expectations[key] for key in ("matched", "mismatched", "not_run")},
    }


def measure(
    corpus: object, *, mumei_bin: Path | None = None, lean_bin: Path | None = None,
    mumei_env: Mapping[str, str] | None = None,
) -> dict:
    cases = _array(corpus)
    if not cases:
        raise ValueError("corpus is empty")
    if any(binary is not None and not binary.is_absolute() for binary in (mumei_bin, lean_bin)):
        raise ValueError("tool paths must be absolute")
    run_options = {"env": mumei_env} if mumei_env is not None else {}
    results: list[dict] = []
    case_ids: set[str] = set()
    versions: set[str] = set()
    for case_index, case in enumerate(cases, 1):
        case = _object(case)
        case_id, surface = case.get("id"), case.get("surface")
        if not isinstance(case_id, str) or not _IDENTIFIER.fullmatch(case_id) or case_id in case_ids:
            raise ValueError("case id must be a unique identifier")
        case_ids.add(case_id)
        expected = _array(case.get("expected"))
        if any(not isinstance(item, str) or item not in _EXPECTED_INTENT for item in expected):
            raise ValueError("invalid expected outcome")
        expressions = _expressions(surface, case.get("payload"), case.get("atom"))
        if len(expressions) != len(expected):
            raise ValueError("expected outcome count does not match display slots")
        context = case.get("context")
        lean_binders = (
            _lean_context(context, expressions)
            if surface == "lean_goal" and any(expr and expr.strip() for expr in expressions)
            else []
        )
        for index, (expression, wanted) in enumerate(zip(expressions, expected), 1):
            parse = typing = "not_applicable"
            if not expression or not expression.strip():
                actual = "missing"
            elif surface == "verify_message":
                actual = "out_of_scope"
            else:
                parse = typing = "not_run"
                if surface == "lean_goal":
                    binders = lean_binders[index - 1]
                    if lean_bin is not None and binders is not None and _lean_binders_supported(binders):
                        with TemporaryDirectory(prefix="paste-back-") as work:
                            parse, typing = _check_lean(lean_bin, expression, binders, Path(work))
                else:
                    source = _mumei_source(expression, _object(context))
                    if mumei_bin is not None and source is not None:
                        with TemporaryDirectory(prefix="paste-back-") as work:
                            parse, typing, version = _check_mumei(mumei_bin, source, Path(work), **run_options)
                        if version:
                            versions.add(version)
                actual = {
                    ("failed", "not_run"): "parse_failed",
                    ("passed", "failed"): "type_failed",
                    ("passed", "passed"): "type_passed",
                }.get((parse, typing), "not_run")
            results.append({
                "case": case_index,
                "slot": index,
                "surface": surface,
                "intent": _EXPECTED_INTENT[wanted],
                "expected": wanted,
                "outcome": actual,
                "parse": parse,
                "type_check": typing,
                "expectation": (
                    "not_run" if actual == "not_run" else "matched" if actual == wanted else "mismatched"
                ),
            })
    return {
        "overall": _summary(results),
        "by_intent": {
            intent: _summary([row for row in results if row["intent"] == intent])
            for intent in sorted(set(_EXPECTED_INTENT.values()))
        },
        "by_surface": {
            surface: _summary([row for row in results if row["surface"] == surface])
            for surface in sorted({row["surface"] for row in results})
        },
        "z3_versions": sorted(versions),
        "results": results,
    }
