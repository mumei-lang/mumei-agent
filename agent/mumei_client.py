"""Wrapper for mumei CLI commands."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from agent import telemetry
from agent.unknown_triage import apply_contradiction_override

_CONTRACT_CHECK_TIMEOUT_SECONDS = 120


def _decidable_metrics_emit_unsupported(stderr: str) -> bool:
    text = stderr.lower()
    emit_flag_unsupported = "unexpected argument" in text and "--emit" in text
    target_unsupported = "decidable-metrics" in text and (
        "invalid value" in text or "unknown" in text or "possible values" in text
    )
    return emit_flag_unsupported or target_unsupported


def _report_has_loss_vector(report: dict) -> bool:
    if not isinstance(report, dict):
        return False
    if isinstance(report.get("loss_vector"), dict):
        return True
    structured_feedback = report.get("structured_feedback")
    if isinstance(structured_feedback, dict):
        return structured_feedback.get("status") == "verification_failed"
    return False


def _parse_json_object_from_output(output: str) -> dict:
    text = output.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            parsed, end = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and not text[index + end:].strip():
            return parsed
    return {}


class MumeiBinaryNotFoundError(FileNotFoundError):
    """The configured mumei executable does not resolve.

    A distinct subclass so output surfaces can safely print this message —
    it is written here, actionable and free of machine-local paths — while
    keeping generic FileNotFoundError detail out of output (raw errno text
    can carry machine-local paths, which the output contract redacts)."""


def _run_subprocess(cmd: list[str], run_kwargs: dict) -> "subprocess.CompletedProcess[str]":
    """subprocess.run with an actionable missing-binary error.

    Raw errno text ("No such file or directory: 'mumei'") tells the consumer
    nothing actionable and, multiplied across a directory audit, reads like
    per-file extraction breakage rather than the one environment problem it
    is. Every spawn in this module routes here so callers surface the same
    actionable message."""
    try:
        return subprocess.run(cmd, **run_kwargs)
    except FileNotFoundError as exc:
        missing = cmd[0] if cmd else "mumei"
        raise MumeiBinaryNotFoundError(
            f"mumei executable '{missing}' not found: install mumei or point "
            "MUMEI_BIN at the binary (per-file audit errors of this kind mean "
            "verification never ran for that file)"
        ) from exc


def create_mumei_client(mumei_bin: str = "mumei") -> "MumeiClient":
    """Return a verifier client honoring the ``USE_MCP_CLIENT`` flag.

    When ``USE_MCP_CLIENT=true`` (and the mumei MCP server is reachable
    either in-process via ``PYTHONPATH`` or as a stdio subprocess via
    ``MUMEI_MCP_COMMAND``), this returns a
    :class:`agent.mcp_client.MumeiMCPClient` so callers benefit from
    richer semantic feedback / counter-example details.  Otherwise it
    returns a plain :class:`MumeiClient`.

    The MCP client is API-compatible with :class:`MumeiClient` for the
    methods used by the forge / heal / proliferate pipelines and falls
    back to subprocess CLI calls automatically on any error.
    """
    try:
        from agent.mcp_client import MumeiMCPClient, use_mcp_client_enabled
    except Exception:
        return MumeiClient(mumei_bin)
    if use_mcp_client_enabled():
        client = MumeiMCPClient(mumei_bin)
        if client.mode != "unavailable":
            return client  # type: ignore[return-value]
    return MumeiClient(mumei_bin)


class MumeiClient:
    """Abstraction over mumei CLI for verification."""

    def __init__(self, mumei_bin: str = "mumei"):
        self.mumei_bin = mumei_bin
        # Support "cargo run --" style invocation
        self._cmd_prefix = mumei_bin.split()
        self._tracer = telemetry.get_tracer(__name__)

    @staticmethod
    def _env_with_traceparent(
        base_env: dict[str, str] | None = None,
    ) -> dict[str, str] | None:
        """Return *base_env* (or ``os.environ``) extended with ``TRACEPARENT``.

        When OTel is disabled or no active span exists, *base_env* is returned
        unchanged (or ``None`` when *base_env* was ``None``).
        """
        tp = telemetry.current_traceparent()
        if tp is None:
            return base_env
        env = {**os.environ, **(base_env or {}), "TRACEPARENT": tp}
        return env

    def _run_command(
        self,
        cmd: list[str],
        *,
        span_name: str,
        source_path: str,
        command_label: str,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        extra_attributes: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Execute *cmd* inside an OTel span and return the subprocess result."""
        with self._tracer.start_as_current_span(span_name) as span:
            span.set_attribute("mumei.command", command_label)
            span.set_attribute("mumei.source_path", source_path)
            if extra_attributes:
                for k, v in extra_attributes.items():
                    span.set_attribute(k, v)
            t0 = time.monotonic()
            run_env = self._env_with_traceparent(env)
            run_kwargs: dict[str, Any] = {"capture_output": True, "text": True}
            if run_env is not None:
                run_kwargs["env"] = run_env
            if cwd is not None:
                run_kwargs["cwd"] = cwd
            if timeout is not None:
                run_kwargs["timeout"] = timeout
            try:
                result = _run_subprocess(cmd, run_kwargs)
            except subprocess.TimeoutExpired:
                if timeout is None:
                    raise
                result = subprocess.CompletedProcess(
                    cmd, 124, stdout="", stderr="Mumei contract check timed out",
                )
            duration_s = time.monotonic() - t0
            span.set_attribute("mumei.exit_code", result.returncode)
            span.set_attribute("mumei.stdout.size", len(result.stdout))
            span.set_attribute("mumei.stderr.size", len(result.stderr))
            span.set_attribute("mumei.duration_ms", duration_s * 1000)
        return result

    def verify(
        self,
        source_path: str,
        report_dir: str | None = None,
        extra_args: list[str] | None = None,
        spec_code_mapping: list[dict] | None = None,
        collect_decidable_metrics: bool = False,
    ) -> dict:
        """Run mumei verify --json and return parsed result.

        The self-healing loop calls this method to obtain a structured
        verification report as an in-memory dict.
        """
        cmd = [*self._cmd_prefix, "verify", "--json"]
        metrics_path: Path | None = None
        if collect_decidable_metrics:
            metrics_file = tempfile.NamedTemporaryFile(
                "w", suffix=".decidable-metrics.json", delete=False, encoding="utf-8"
            )
            metrics_path = Path(metrics_file.name)
            metrics_file.close()
            cmd.extend(["--emit", "decidable-metrics", "--output", str(metrics_path)])
        if report_dir:
            cmd.extend(["--report-dir", report_dir])
        if extra_args:
            cmd.extend(extra_args)
        cmd.append(source_path)

        with self._tracer.start_as_current_span("mumei.verify") as span:
            span.set_attribute("mumei.command", "verify")
            span.set_attribute("mumei.source_path", source_path)
            span.set_attribute("mumei.collect_decidable_metrics", collect_decidable_metrics)
            t0 = time.monotonic()
            verify_env = self._env_with_traceparent()
            run_kwargs: dict[str, Any] = {"capture_output": True, "text": True}
            if verify_env is not None:
                run_kwargs["env"] = verify_env
            result = _run_subprocess(cmd, run_kwargs)
            duration_s = time.monotonic() - t0
            span.set_attribute("mumei.exit_code", result.returncode)
            span.set_attribute("mumei.stdout.size", len(result.stdout))
            span.set_attribute("mumei.stderr.size", len(result.stderr))
            span.set_attribute("mumei.verification.duration_ms", duration_s * 1000)

            if (
                collect_decidable_metrics
                and metrics_path is not None
                and not metrics_path.read_text(encoding="utf-8", errors="ignore").strip()
                and _decidable_metrics_emit_unsupported(result.stderr)
            ):
                try:
                    metrics_path.unlink()
                except OSError:
                    pass
                return self.verify(
                    source_path,
                    report_dir=report_dir,
                    extra_args=extra_args,
                    spec_code_mapping=spec_code_mapping,
                )

            telemetry.record_verify_duration(duration_s)

            report = {}
            if result.stdout.strip():
                try:
                    report = json.loads(result.stdout)
                except json.JSONDecodeError:
                    pass
            if collect_decidable_metrics and metrics_path is not None:
                try:
                    metrics_text = metrics_path.read_text(encoding="utf-8")
                    if metrics_text.strip():
                        decidable_metrics = json.loads(metrics_text)
                        if isinstance(decidable_metrics, dict):
                            report.setdefault("decidable_fragment", decidable_metrics)
                except (OSError, json.JSONDecodeError):
                    pass
                finally:
                    try:
                        metrics_path.unlink()
                    except OSError:
                        pass

            has_decidable = isinstance(report, dict) and "decidable_fragment" in report
            span.set_attribute("mumei.decidable_fragment.present", has_decidable)

            result_report: dict[str, Any] = {
                "success": result.returncode == 0,
                "report": report,
                "stdout": result.stdout,
                "stderr": result.stderr,
            }
            if result.returncode != 0 and not _report_has_loss_vector(report):
                loss_result = self.verify_loss_vector(source_path)
                loss_vector = loss_result.get("loss_vector")
                if isinstance(loss_vector, dict) and loss_vector:
                    result_report["loss_vector"] = loss_vector
                    if isinstance(report, dict):
                        report.setdefault("structured_feedback", loss_vector)

            has_lv = _report_has_loss_vector(report) or bool(
                result_report.get("loss_vector")
            )
            span.set_attribute("mumei.loss_vector.present", has_lv)

            result_report["spec_code_mapping"] = spec_code_mapping or []
            if isinstance(report, dict) and (report or spec_code_mapping):
                report.setdefault("spec_code_mapping", spec_code_mapping or [])
            return apply_contradiction_override(result_report)

    def verify_loss_vector(self, source_path: str) -> dict:
        """Run mumei verify --emit loss-vector and return parsed structured feedback."""
        cmd = [*self._cmd_prefix, "verify", "--emit", "loss-vector", source_path]
        env = dict(os.environ)
        env.setdefault("ENABLE_SELF_CORRECTION", "1")
        result = self._run_command(
            cmd,
            span_name="mumei.verify.loss_vector",
            source_path=source_path,
            command_label="verify-loss-vector",
            env=env,
        )
        loss_vector = _parse_json_object_from_output(result.stdout)
        return {
            "success": result.returncode == 0,
            "loss_vector": loss_vector,
            "report": {"structured_feedback": loss_vector} if loss_vector else {},
            "stdout": result.stdout,
            "stderr": result.stderr,
        }

    def check(self, source_path: str) -> dict:
        """Run mumei check to verify parsing succeeds.

        Returns:
            Dict with keys: success (bool), stdout (str), stderr (str).
        """
        cmd = [*self._cmd_prefix, "check", source_path]
        result = self._run_command(
            cmd,
            span_name="mumei.check",
            source_path=source_path,
            command_label="check",
        )
        return {
            "success": result.returncode == 0,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }

    def charter_check(
        self,
        source_path: str,
        lock_path: str,
        cwd: str | Path | None = None,
    ) -> dict:
        """Run the pinned-charter check from the project directory."""
        original_cwd = Path.cwd()
        root = (
            Path(cwd).expanduser().resolve()
            if cwd is not None
            else Path(lock_path).expanduser().resolve().parent
        )
        command_prefix = self._command_prefix(original_cwd)
        cmd = [
            *command_prefix,
            "charter",
            "check",
            source_path,
            "--lock",
            str(Path(lock_path).expanduser().resolve()),
            "--json",
        ]
        result = self._run_command(
            cmd,
            span_name="mumei.charter.check",
            source_path=source_path,
            command_label="charter-check",
            cwd=root,
        )
        report = None
        try:
            parsed = json.loads(result.stdout)
            if isinstance(parsed, dict):
                report = parsed
        except json.JSONDecodeError:
            pass
        return {
            "exit_code": result.returncode,
            "report": report,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }

    def erosion_check(self, candidate_path: str, baseline_path: str) -> dict:
        """Compare candidate contracts with a read-only baseline snapshot."""
        cmd = [
            *self._command_prefix(Path.cwd()),
            "erosion",
            candidate_path,
            "--baseline",
            baseline_path,
            "--json",
        ]
        result = self._run_command(
            cmd,
            span_name="mumei.erosion.check",
            source_path=candidate_path,
            command_label="erosion-check",
            timeout=_CONTRACT_CHECK_TIMEOUT_SECONDS,
        )
        report = None
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError:
            pass
        return {
            "returncode": result.returncode,
            "report": report,
            "stderr": result.stderr,
        }

    def controls_check(self, path: str, atom: str | None = None) -> dict:
        """Run the negative-controls report for one atom or a whole file."""
        cmd = [*self._command_prefix(Path.cwd()), "controls", path, "--json"]
        if atom is not None:
            cmd.extend(["--atom", atom])
        result = self._run_command(
            cmd,
            span_name="mumei.controls.check",
            source_path=path,
            command_label="controls-check",
        )
        report = None
        try:
            parsed = json.loads(result.stdout)
            if isinstance(parsed, dict):
                report = parsed
        except json.JSONDecodeError:
            pass
        return {
            "returncode": result.returncode,
            "report": report,
            "stderr": result.stderr,
        }

    def observe_check(
        self,
        path: str,
        harvest_path: str,
        atom: str | None = None,
    ) -> dict:
        """Check harvested test observations against one atom or a whole file."""
        cmd = [
            *self._command_prefix(Path.cwd()),
            "observe",
            path,
            harvest_path,
            "--json",
        ]
        if atom is not None:
            cmd.extend(["--atom", atom])
        result = self._run_command(
            cmd,
            span_name="mumei.observe.check",
            source_path=path,
            command_label="observe-check",
        )
        report = None
        try:
            parsed = json.loads(result.stdout)
            if isinstance(parsed, dict):
                report = parsed
        except json.JSONDecodeError:
            pass
        return {
            "returncode": result.returncode,
            "report": report,
            "stderr": result.stderr,
        }

    def claims(
        self,
        path: str,
        cert_path: str | None,
        out_dir: str | Path,
        *,
        trust_inventory: bool = False,
        trust_baseline: Path | None = None,
        trust_approvals: Path | None = None,
    ) -> dict:
        """Generate and return the Claim Book JSON report for a verified file."""
        cmd = [
            *self._command_prefix(Path.cwd()),
            "claims",
            path,
            "--format",
            "json",
            "--out-dir",
            str(out_dir),
        ]
        if cert_path is not None:
            cmd.extend(["--cert", cert_path])
        if trust_inventory:
            cmd.append("--trust-inventory")
        if trust_baseline is not None:
            cmd.extend(["--trust-baseline", str(trust_baseline)])
        if trust_approvals is not None:
            cmd.extend(["--trust-approvals", str(trust_approvals)])
        trust_check = trust_inventory or trust_baseline is not None
        result = self._run_command(
            cmd,
            span_name="mumei.claims",
            source_path=path,
            command_label="claims",
            timeout=_CONTRACT_CHECK_TIMEOUT_SECONDS if trust_check else None,
        )
        report = None
        report_path = Path(out_dir) / "claimbook.json"
        if report_path.is_file():
            try:
                parsed = json.loads(report_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    report = parsed
            except (OSError, json.JSONDecodeError):
                pass
        if report is None:
            parsed = _parse_json_object_from_output(result.stdout)
            report = parsed or None
        return {
            "returncode": result.returncode,
            "report": report,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }

    def _command_prefix(self, original_cwd: Path) -> list[str]:
        command_prefix = list(self._cmd_prefix)
        if not command_prefix:
            return command_prefix
        binary = command_prefix[0]
        binary_path = Path(binary).expanduser()
        if (
            not Path(binary).is_absolute()
            and (os.sep in binary or (os.altsep is not None and os.altsep in binary))
        ):
            command_prefix[0] = str((original_cwd / binary_path).resolve())
        if (
            Path(command_prefix[0]).name == "cargo"
            and "run" in command_prefix
            and not any(
                argument == "--manifest-path"
                or argument.startswith("--manifest-path=")
                for argument in command_prefix
            )
        ):
            cargo_manifest = original_cwd / "Cargo.toml"
            if cargo_manifest.is_file():
                run_index = command_prefix.index("run")
                command_prefix[run_index + 1:run_index + 1] = [
                    "--manifest-path",
                    str(cargo_manifest.resolve()),
                ]
        return command_prefix

    def infer_effects(self, source_path: str) -> dict:
        """Run mumei infer-effects and return parsed JSON result."""
        cmd = [*self._cmd_prefix, "infer-effects", source_path]
        result = self._run_command(
            cmd,
            span_name="mumei.infer_effects",
            source_path=source_path,
            command_label="infer-effects",
        )
        if result.returncode == 0 and result.stdout.strip():
            try:
                return {"success": True, "analysis": json.loads(result.stdout)}
            except json.JSONDecodeError:
                pass
        return {"success": False, "analysis": {}}

    def infer_contracts(self, source_path: str) -> dict:
        """Run mumei infer-contracts and return parsed JSON result."""
        cmd = [*self._cmd_prefix, "infer-contracts", source_path]
        result = self._run_command(
            cmd,
            span_name="mumei.infer_contracts",
            source_path=source_path,
            command_label="infer-contracts",
        )
        if result.returncode == 0 and result.stdout.strip():
            try:
                return {"success": True, "analysis": json.loads(result.stdout)}
            except json.JSONDecodeError:
                pass
        return {"success": False, "analysis": {}}

    def build_with_emit(self, source_path: str, emit: str, output: str = "katana") -> dict:
        """Run mumei build with a specific --emit target.

        The emit targets generate FFI glue code (not transpiled code):
        - c-header: generates .h files
        - rust-wrapper: generates Rust extern "C" bindings + safe wrappers
        - python-wrapper: generates ctypes-based Python wrappers
        """
        cmd = [*self._cmd_prefix, "build", source_path, "-o", output, "--emit", emit]
        result = self._run_command(
            cmd,
            span_name="mumei.build",
            source_path=source_path,
            command_label="build",
            extra_attributes={"mumei.build.emit": emit},
        )
        return {
            "success": result.returncode == 0,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }

    def build(self, source_path: str, output: str = "katana") -> dict:
        """Run mumei build and return result.

        Note: The self-healing loop now uses verify() instead.  This method
        is retained for standalone build use-cases.
        """
        cmd = [*self._cmd_prefix, "build", source_path, "-o", output]
        result = self._run_command(
            cmd,
            span_name="mumei.build",
            source_path=source_path,
            command_label="build",
        )
        return {
            "success": result.returncode == 0,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
