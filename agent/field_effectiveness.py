"""Measure generated scalar contracts on frozen, paired Mumei projections."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from agent.controls_gate import ControlsGate
from agent.strategies.spec_health_strategy_helpers import _structured_vacuity_diagnostics
from agent.target_signature import TargetSignature, check_target_signature, parse_target_signature


CLASSES = (
    "discriminating", "vacuous_or_weak", "overstrict", "non_discriminating",
    "unsupported", "inconclusive",
)
OUTCOMES = ("proof", "refutation", "unknown", "timeout", "unsupported", "out_of_profile", "not_run")
GENERATION = ("provided", "missing", "signature_mismatch", "unsupported", "out_of_profile")
FAILURE_STAGES = (
    "none", "out_of_profile", "generation", "domain_overstrict", "postcondition_overstrict",
    "underspecified_intent", "contract_weak", "inconclusive",
)
_CANDIDATE_HEADER = re.compile(r"\s*atom\s+(?P<signature>[^;{}:]+\([^;{}]*?\)\s*->\s*\w+)\s*")
_CANDIDATE_CLAUSE = re.compile(r"(?P<kind>requires|ensures|effects)\s*:\s*(?P<value>[^;]+);\s*")
_CANDIDATE_BODY = re.compile(r"body\s*:\s*\S")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_ASCII_WHITESPACE = " \t\n\r\f\v"
_SCALAR_TOKEN = re.compile(
    r"\s+|[A-Za-z_][A-Za-z_0-9]*|[0-9]+(?:[eE][+-]?[0-9]+)?"
    r"|==|!=|<=|>=|=>|&&|\|\||<<|>>|\*\*|.",
    re.ASCII | re.DOTALL,
)
_SCALAR_BINARY = frozenset("** * / % + - << >> < <= > >= == != & | && || =>".split())
_RESERVED = frozenset("""
    acquire as async atom atom_ref await body bool call cancel chan consume contract decreases
    effect effects else ensures enum exclusive exists extern false fn for forall i64 if impl
    import includes invariant law let loop match max_unroll mode mut parent perform priority recv
    ref requires resource resources result return semantics send shared str_bound struct task
    task_group trait true trusted type unverified where while
""".split())
_MUTATION_COUNTS = ("tested", "killed", "survived", "unanalyzable")


class _ScalarParser:
    def __init__(self, source: str, names: set[str], *, body: bool):
        self.tokens = [token for token in _SCALAR_TOKEN.findall(source) if token[0] not in _ASCII_WHITESPACE] + [""]
        self.index = 0
        self.names = set(names)
        self.body = body

    @property
    def token(self) -> str:
        return self.tokens[self.index]

    def accept(self, token: str) -> bool:
        if self.token != token:
            return False
        self.index += 1
        return True

    def expect(self, token: str) -> None:
        if not self.accept(token):
            raise ValueError("unsupported scalar expression")

    def scalar(self, depth: int = 0) -> None:
        self.operand(depth)
        while self.token in _SCALAR_BINARY:
            self.expect(self.token)
            self.operand(depth)

    def operand(self, depth: int) -> None:
        if depth >= 64:
            raise ValueError("scalar expression is nested too deeply")
        token = self.token
        if self.accept("-") or self.accept("!"):
            self.operand(depth + 1)
        elif self.accept("("):
            self.scalar(depth + 1)
            self.expect(")")
        elif self.body and token == "{":
            self.scalar_block(depth + 1)
        elif self.body and self.accept("if"):
            self.scalar(depth + 1)
            self.scalar_block(depth + 1)
            self.expect("else")
            if self.token == "if":
                self.operand(depth + 1)
            else:
                self.scalar_block(depth + 1)
        elif token in {"true", "false"} or token.isdecimal():
            self.expect(token)
        elif token in self.names and token not in {"if", "else"}:
            self.expect(token)
            if self.token == "(" or (self.token == "{" and token[0].isupper()) or self.type_application():
                raise ValueError("unsupported scalar expression")
        else:
            raise ValueError("unsupported scalar expression")

    def scalar_block(self, depth: int) -> None:
        self.expect("{")
        self.scalar(depth)
        self.expect("}")

    def type_application(self) -> bool:
        # Core can read comparisons like `f < T > (x)` as a generic call.
        if self.token != "<":
            return False
        i = self.index + 1
        if _IDENTIFIER.fullmatch(self.tokens[i]):
            i += 1
        elif self.tokens[i] != "(":
            return False
        opener = self.tokens[i]
        if opener in {"(", "<"}:
            increments = {"(": 1, ")": -1} if opener == "(" else {"<": 1, "<<": 2, ">": -1, ">>": -2}
            depth = 1
            i += 1
            while self.tokens[i] and depth > 0:
                depth += increments.get(self.tokens[i], 0)
                if depth < 0:
                    return self.tokens[i + 1] in {"(", "{"}
                i += 1
        return self.tokens[i] == ">" and self.tokens[i + 1] in {"(", "{"}

    def projection(self) -> None:
        if self.body and self.accept("{"):
            while self.accept("let"):
                local = self.token
                if not _IDENTIFIER.fullmatch(local) or local in self.names or local in _RESERVED:
                    raise ValueError("unsupported scalar binding")
                self.expect(local)
                self.expect("=")
                self.scalar()
                self.expect(";")
                self.names.add(local)
            self.scalar()
            self.expect("}")
        else:
            self.scalar()
        self.expect("")


def _expression(value: object, names: set[str], *, body: bool = False) -> str:
    if (
        not isinstance(value, str) or not value.strip() or len(value) > 4096
        or not value.isascii() or "//" in value or "/*" in value
    ):
        raise ValueError("unsupported scalar expression")
    _ScalarParser(value, names, body=body).projection()
    return value.strip()


def _conjoin(existing: str, addition: str) -> str:
    if addition == "true":
        return existing
    return addition if existing == "true" else f"({existing}) && ({addition})"


def _candidate_contract(mm: str, expected: TargetSignature) -> tuple[str, str]:
    code = re.sub(r"//[^\n]*", " ", mm)
    header = _CANDIDATE_HEADER.match(code)
    if header is None or parse_target_signature(header["signature"]) != expected:
        raise ValueError("unsupported contract surface")
    names = {name for name, _ in expected.params}
    conditions = {"requires": "true", "ensures": "true"}
    pos = header.end()
    while clause := _CANDIDATE_CLAUSE.match(code, pos):
        kind, value = clause["kind"], clause["value"]
        if kind == "effects":
            if not re.fullmatch(r"\[\s*\]\s*", value):
                raise ValueError("unsupported effects declaration")
        else:
            allowed = names | {"result"} if kind == "ensures" else names
            conditions[kind] = _conjoin(conditions[kind], _expression(value, allowed))
        pos = clause.end()
    if _CANDIDATE_BODY.match(code, pos) is None:
        raise ValueError("unsupported contract surface")
    return conditions["requires"], conditions["ensures"]


def _json(raw: bytes) -> dict | None:
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


class ArtifactLog:
    def __init__(self, root: Path):
        self.root = root
        self.pins: dict[str, str] = {}

    def record(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
        self.pin(path, data)

    def pin(self, path: Path, data: bytes) -> None:
        self.pins[path.relative_to(self.root).as_posix()] = hashlib.sha256(data).hexdigest()

    def json(self, path: Path, data: dict) -> None:
        self.record(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode())


def verification_outcome(
    returncode: int | None, report: dict | None, cert: dict | None, atom: str, *, literal_true: bool = False,
) -> str:
    """Read only agreeing Core report/certificate evidence; never infer proof from an exit code."""
    if returncode is None:
        return "timeout"
    if not report:
        return "unknown"
    outcome = report.get("outcome_class")
    if outcome == "timeout":
        return "timeout"
    if outcome in ("unsupported_fragment", "encoding_error") or report.get("status") in ("input_error", "unverifiable"):
        return "unsupported"
    atoms = (cert or {}).get("atoms")
    if (
        not isinstance(atoms, list) or len(atoms) != 1 or not isinstance(atoms[0], dict)
        or atoms[0].get("name") != atom or report.get("atom") != atom
        or type(report.get("exit_code")) is not int or report["exit_code"] != returncode
        or report.get("context_reachability") != "reachable"
        or type(report.get("skipped_clauses")) is not int or report["skipped_clauses"] != 0
    ):
        return "unknown"
    row = atoms[0]
    clauses = report.get("ensures_outcomes")
    if not isinstance(clauses, list) or any(not isinstance(entry, dict) for entry in clauses):
        return "unknown"
    results = [entry.get("outcome") for entry in clauses]
    refuted = {"always_false", "fails_on_some_inputs"}
    if (
        returncode == 0 and report.get("status") == "success" and outcome == "passed"
        and isinstance(report.get("diagnostics"), list) and not report["diagnostics"]
        and cert.get("all_verified") is True and row.get("status") == "verified"
        and row.get("acceptance_path") == "fresh_z3"
        and row.get("z3_check_result") == row.get("z3_result_class") == "unsat"
        and (bool(results) or (literal_true and row.get("ensures") == "true"))
        and all(r == "proved" for r in results)
    ):
        return "proof"
    if (
        returncode == 1 and report.get("status") == "failed" and outcome == "refuted"
        and cert.get("all_verified") is False and row.get("status") == "failed"
        and row.get("z3_check_result") == row.get("z3_result_class") == "sat"
        and any(r in ("always_false", "fails_on_some_inputs") for r in results)
        and all(isinstance(r, str) and r in refuted | {"proved"} for r in results)
    ):
        return "refutation"
    return "unknown"


def _integer_encoding(cert: dict | None, atom: str) -> str | None:
    atoms = (cert or {}).get("atoms")
    if not isinstance(atoms, list) or len(atoms) != 1 or not isinstance(atoms[0], dict):
        return None
    row = atoms[0]
    if row.get("name") != atom:
        return None
    encoding = row.get("encoding")
    if encoding in ("int", "bv64"):
        return encoding
    for container in (row.get("semantics"), (cert or {}).get("semantics"), row):
        if isinstance(container, dict):
            model = container.get("integer_model")
            if model in ("int", "mathematical_integer"):
                return "int"
            if model in ("bv64", "wrapping_i64"):
                return "bv64"
    return None


class CoreProbe:
    def __init__(self, binary: Path, log: ArtifactLog, timeout: float, corpus: Path):
        self.binary, self.log, self.timeout = binary, log, timeout
        self.local_paths = {Path.home(), Path.cwd(), binary.resolve().parent, log.root, corpus}

    def _run(self, directory: Path, *args: str) -> tuple[int | None, dict | None]:
        start = monotonic()
        stdout = b""
        error = None
        cert = None
        with TemporaryDirectory() as temp:
            work = Path(temp)
            (work / "input.mm").write_bytes((directory / "input.mm").read_bytes())
            try:
                result = subprocess.run(
                    [str(self.binary), *args], cwd=work, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, timeout=self.timeout, check=False,
                    env={
                        key: os.environ[key]
                        for key in ("SystemRoot", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH")
                        if key in os.environ
                    },
                )
                returncode, stdout = result.returncode, result.stdout
            except subprocess.TimeoutExpired as exc:
                returncode, stdout, error = None, exc.stdout or b"", "timeout"
            except OSError:
                returncode, error = -1, "startup_error"
            cert_path = work / "proof.json"
            if cert_path.is_file():
                cert = cert_path.read_bytes()
            artifacts = {"stdout.json": stdout}
            if cert is not None:
                artifacts["proof.json"] = cert
            withheld = []
            for name, raw in artifacts.items():
                if any(
                    json.dumps(str(path), ensure_ascii=True)[1:-1].encode() in raw
                    or os.fsencode(path) in raw
                    for path in self.local_paths | {work} if path != Path(path.anchor)
                ):
                    withheld.append(name)
                else:
                    self.log.record(directory / name, raw)
        self.log.json(directory / "run.json", {
            "exit_code": returncode, "error": error, "wall_seconds": monotonic() - start,
            "withheld_artifacts": withheld,
        })
        return returncode, None if withheld else _json(stdout)

    def verify(
        self, directory: Path, source: str, atom: str, *, literal_true: bool, vacuity: bool = False,
    ) -> tuple[str, bool, str | None]:
        self.log.record(directory / "input.mm", source.encode())
        cert_path = directory / "proof.json"
        flags = ("--enable-vacuity-check",) if vacuity else ()
        code, report = self._run(
            directory, "verify", "input.mm", "--json", "--proof-cert", "--output", "proof.json", *flags,
        )
        cert = None
        if cert_path.is_file():
            cert = _json(cert_path.read_bytes())
        outcome = verification_outcome(code, report, cert, atom, literal_true=literal_true)
        diagnostics = _structured_vacuity_diagnostics(report or {}, atom)
        vacuity_found = bool(report and report.get("outcome_class") == "vacuous") or any(
            entry.atom == atom for entry in diagnostics
        )
        return outcome, vacuity_found, _integer_encoding(cert, atom) if report is not None else None

    def mutation(self, directory: Path, source: str, atom: str) -> dict:
        self.log.record(directory / "input.mm", source.encode())
        adapter = _ControlsProbe(self, directory)
        result = ControlsGate("require").check(adapter, "input.mm", [atom])
        row = result.atoms.get(atom)
        if row is None or any(row[key] < 0 for key in _MUTATION_COUNTS):
            return {"status": "inconclusive"}
        return {key: row[key] for key in ("status", *_MUTATION_COUNTS)}


class _ControlsProbe:
    def __init__(self, core: CoreProbe, directory: Path):
        self.core, self.directory = core, directory

    def controls_check(self, path: str, atom: str) -> dict:
        code, report = self.core._run(self.directory, "controls", path, "--json", "--atom", atom)
        return {"returncode": code, "report": report}


def classify(domain: str, fixed: str, buggy: str, weak: bool, mutation: dict) -> tuple[str, bool | None]:
    if domain == "refutation" or (domain == "proof" and fixed == "refutation"):
        return "overstrict", None
    if "unsupported" in (domain, fixed, buggy):
        return "unsupported", None
    if domain != "proof" or fixed != "proof":
        return "inconclusive", None
    if weak:
        return "vacuous_or_weak", False
    if buggy not in ("proof", "refutation"):
        return "inconclusive", None
    if mutation["status"] not in ("weak", "discriminating", "no_mutants"):
        return "inconclusive", None
    if buggy == "refutation":
        return "discriminating", True
    if mutation.get("killed", 0) > 0:
        return "non_discriminating", True
    if mutation.get("survived", 0) > 0:
        return "vacuous_or_weak", False
    return "non_discriminating", None


def _rate(yes: int, total: int) -> dict:
    return {"numerator": yes, "denominator": total, "rate": yes / total if total else None}


def _failure_stage(row: dict) -> str:
    classification = row["classification"]
    if classification == "discriminating":
        return "none"
    if row["generation"] == "out_of_profile":
        return "out_of_profile"
    if row["generation"] in {"missing", "signature_mismatch", "unsupported"}:
        return "generation"
    if row.get("domain_check") == "refutation":
        return "domain_overstrict"
    if classification == "overstrict":
        return "postcondition_overstrict"
    if row.get("refinement_candidate") == "underspecified_intent":
        return "underspecified_intent"
    if classification in {"vacuous_or_weak", "non_discriminating"}:
        return "contract_weak"
    return "inconclusive"


def _case_input(value: object) -> dict:
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not value["id"].strip():
        raise ValueError("each case requires an id")
    if "exclusion" in value:
        if set(value) != {"id", "exclusion"} or not isinstance(value["exclusion"], str) or not value["exclusion"].strip():
            raise ValueError("excluded case requires only id and a nonempty exclusion")
        return value
    required = {"id", "target_signature", "domain", "buggy_body", "fixed_body", "generated"}
    if required - value.keys() or value.keys() - required - {"review", "human_edit_count"}:
        raise ValueError("invalid in-profile case fields")
    for field in ("generated", "review"):
        if value.get(field) is not None and (not isinstance(value[field], str) or not value[field]):
            raise ValueError("artifact references must be nonempty paths or null")
    edits = value.get("human_edit_count")
    if edits is not None and (type(edits) is not int or edits < 0):
        raise ValueError("human_edit_count must be a nonnegative integer or null")
    if not isinstance(value["target_signature"], str):
        raise ValueError("target_signature must be a string")
    return value


def _load_artifact(root: Path, ref: str) -> bytes:
    path = (root / ref).resolve()
    if Path(ref).is_absolute() or not path.is_relative_to(root) or not path.is_file():
        raise ValueError("artifact references must be regular files inside the corpus")
    with path.open("rb") as stream:
        raw = stream.read(262145)
    if len(raw) > 262144:
        raise ValueError("corpus artifact exceeds 256 KiB")
    return raw


def _measure_case(case: dict, root: Path, directory: Path, probe: CoreProbe) -> dict:
    row = {"id": case["id"], "attempts": [], "signature_match": None,
           "generation": "missing", "classification": "inconclusive", "non_vacuity": None,
           "human_edit_count": case.get("human_edit_count"), "applied_reviewed_clauses": 0}
    if "exclusion" in case:
        return {**row, "generation": "out_of_profile", "classification": "unsupported",
                "verification": "out_of_profile", "reason": case["exclusion"]}
    if case["generated"] is None:
        return {**row, "verification": "not_run", "reason": "no_generated_artifact"}
    raw = _load_artifact(root, case["generated"])
    probe.log.record(directory / "generated.mm", raw)
    review = None
    if case.get("review") is not None:
        review_raw = _load_artifact(root, case["review"])
        probe.log.record(directory / "review.json", review_raw)
        review = _json(review_raw)
        if (not review or set(review) != {"source", "ensures"}
                or not isinstance(review["source"], str) or not review["source"].strip()):
            raise ValueError("review must contain an independent source and one ensures clause")
    try:
        expected = parse_target_signature(case["target_signature"])
        names = {name for name, _ in expected.params}
        if expected.return_type not in {"i64", "bool"} or "result" in names or any(
            ty not in {"bool", "i64"} for _, ty in expected.params
        ):
            raise ValueError("unsupported scalar signature")
        mm = raw.decode("utf-8")
        signature = check_target_signature(mm, expected)
        row["signature_match"] = signature.matches
        if not signature.matches:
            return {**row, "generation": "signature_mismatch", "classification": "unsupported",
                    "verification": "not_run", "reason": "signature_mismatch"}
        if len(signature.found) != 1:
            raise ValueError("unsupported contract surface")
        pre, post = _candidate_contract(mm, expected)
        domain = _expression(case["domain"], names)
        bodies = {key: _expression(case[f"{key}_body"], names, body=True) for key in ("fixed", "buggy")}
        proposed = _expression(review["ensures"], names | {"result"}) if review else None
    except ValueError:
        return {**row, "generation": "unsupported", "classification": "unsupported",
                "verification": "unsupported", "reason": "unsupported_projection_or_contract"}

    params = ", ".join(f"{name}: {ty}" for name, ty in expected.params)
    header = f"atom {expected.name}({params}) -> {expected.return_type}"

    def render(requires: str, ensures: str, body: str) -> str:
        return f"{header}\n requires: {requires};\n ensures: {ensures};\n effects: [];\n body: {body};\n"

    neutral = "0" if expected.return_type == "i64" else "false"
    # Check that generated requirements cannot hide cases inside the frozen domain.
    domain_result, _, domain_encoding = probe.verify(
        directory / "domain", render(domain, pre, neutral), expected.name, literal_true=pre == "true",
    )
    for index in range(2):
        attempt_dir = directory / f"attempt-{index}"
        outcomes = {key: "not_run" for key in bodies}
        encodings = dict.fromkeys(bodies)
        mutation = {"status": "not_run"}
        health = "not_run"
        literal_true = post == "true"
        weak = literal_true
        if domain_result == "proof":
            for key, body in bodies.items():
                source = render(domain, post, body)
                outcomes[key], _, encodings[key] = probe.verify(
                    attempt_dir / key, source, expected.name, literal_true=literal_true,
                )
                if key == "fixed" and outcomes[key] == "proof":
                    health, vacuity, _ = probe.verify(
                        attempt_dir / "vacuity", source, expected.name, literal_true=literal_true, vacuity=True,
                    )
                    weak |= vacuity
                    mutation = probe.mutation(attempt_dir / "mutation", source, expected.name)
                    if not weak and health != "proof":
                        mutation = {**mutation, "status": "inconclusive"}
        label, non_vacuity = classify(domain_result, outcomes["fixed"], outcomes["buggy"], weak, mutation)
        comparable = domain_encoding is not None and domain_encoding == encodings["fixed"] == encodings["buggy"]
        fixed_comparable = domain_encoding is not None and domain_encoding == encodings["fixed"]
        if domain_result == "proof" and label != "unsupported" and not (
            comparable or (label == "overstrict" and fixed_comparable)
        ):
            label, non_vacuity = "inconclusive", None
        row["attempts"].append({"classification": label, "non_vacuity": non_vacuity,
                                "verification": outcomes, "mutation": mutation,
                                "integer_encodings": encodings,
                                "vacuity_check": health, "vacuity_signal": weak})
        if index != 0 or label not in {"vacuous_or_weak", "non_discriminating"}:
            break
        if proposed is None or proposed in {"true", post}:
            row["refinement_candidate"] = "underspecified_intent"
            break
        row["applied_reviewed_clauses"] = 1
        post = _conjoin(post, proposed)
    return {**row, "generation": "provided", "domain_check": domain_result, "domain_integer_encoding": domain_encoding,
            "classification": label, "non_vacuity": non_vacuity}


def measure(manifest: Path, output: Path, binary: Path, timeout: float) -> dict:
    manifest = manifest.resolve()
    root = manifest.parent
    manifest_raw = _load_artifact(root, manifest.name)
    inputs = _json(manifest_raw)
    if not inputs or inputs.get("schema") != "mumei-agent.field-corpus/v1" or not isinstance(inputs.get("cases"), list):
        raise ValueError("expected a field-corpus/v1 manifest")
    cases = [_case_input(value) for value in inputs["cases"]]
    if len({case["id"] for case in cases}) != len(cases):
        raise ValueError("duplicate case id")
    if not binary.is_absolute() or not binary.is_file() or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("an absolute Core binary path and finite positive timeout are required")
    with binary.open("rb") as file:
        tool_digest = hashlib.file_digest(file, "sha256").hexdigest()
    start = monotonic()
    output = output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    log = ArtifactLog(output)
    log.record(output / "manifest.json", manifest_raw)
    probe = CoreProbe(binary, log, timeout, root)
    rows = []
    for index, case in enumerate(cases):
        case_start = monotonic()
        row = _measure_case(case, root, output / f"case-{index:04d}", probe)
        rows.append({
            **row, "failure_stage": _failure_stage(row), "correspondence_status": "unchecked",
            "artifact_prefix": f"case-{index:04d}", "wall_seconds": monotonic() - case_start,
        })

    classifications = Counter(row["classification"] for row in rows)
    generation = Counter(row["generation"] for row in rows)
    failure_stages = Counter(row["failure_stage"] for row in rows)
    initial_verification = Counter()
    verification = Counter()
    domain_checks = Counter(row.get("domain_check", row.get("verification", "not_run")) for row in rows)
    mutation = Counter()
    for row in rows:
        if not row["attempts"]:
            initial_verification[row["verification"]] += 2
            verification[row["verification"]] += 2
            continue
        initial_verification.update(row["attempts"][0]["verification"].values())
        last = row["attempts"][-1]
        verification.update(last["verification"].values())
        mutation.update({key: last["mutation"].get(key, 0) for key in _MUTATION_COUNTS})
    in_profile = len(rows) - generation["out_of_profile"]
    classified = in_profile - sum(row["classification"] in {"unsupported", "inconclusive"}
                                  for row in rows if row["generation"] != "out_of_profile")
    report = {
        "schema": "mumei-agent.field-effectiveness/v1",
        "passed": in_profile > 0 and classifications["discriminating"] == in_profile,
        "core_sha256": tool_digest, "per_command_timeout_seconds": timeout,
        "wall_seconds": monotonic() - start, "rows": rows,
        "artifact_sha256": dict(sorted(log.pins.items())),
        "summary": {
            "classification": {key: classifications[key] for key in CLASSES},
            "generation": {key: generation[key] for key in GENERATION},
            "failure_stage": {key: failure_stages[key] for key in FAILURE_STAGES},
            "underspecified_intent_cases": sorted(
                row["id"] for row in rows if row.get("refinement_candidate") == "underspecified_intent"
            ),
            "initial_verification": {key: initial_verification[key] for key in OUTCOMES},
            "verification": {key: verification[key] for key in OUTCOMES},
            "domain_checks": {key: domain_checks[key] for key in OUTCOMES},
            "signature_match": _rate(sum(row["signature_match"] is True for row in rows),
                                     sum(row["signature_match"] is not None for row in rows)),
            "non_vacuity": _rate(sum(row["non_vacuity"] is True for row in rows),
                                 sum(row["non_vacuity"] is not None for row in rows)),
            "overstrictness": _rate(classifications["overstrict"], classified),
            "mutation": {key: mutation[key] for key in _MUTATION_COUNTS},
            "mutation_discrimination": _rate(mutation["killed"], mutation["killed"] + mutation["survived"]),
            "human_edit_count": sum(row["human_edit_count"] or 0 for row in rows),
            "human_edit_count_recorded_cases": sum(row["human_edit_count"] is not None for row in rows),
            "applied_reviewed_clauses": sum(row["applied_reviewed_clauses"] for row in rows),
        },
    }
    log.json(output / "report.json", report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True, help="New directory for the report and raw evidence")
    parser.add_argument("--mumei-bin", type=Path, required=True, help="Trusted absolute path to the Core executable")
    parser.add_argument("--timeout", type=float, default=30.0, help="Wall-clock seconds per Core command")
    args = parser.parse_args(argv)
    try:
        report = measure(args.manifest, args.output_dir, args.mumei_bin, args.timeout)
    except (OSError, ValueError):
        parser.exit(2, "Invalid field corpus, Core path, timeout or output directory.\n")
    print(f"Field effectiveness: {'passed' if report['passed'] else 'not established'}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
