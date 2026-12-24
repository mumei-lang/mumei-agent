import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent import verify_schedule as verify_schedule_module
from agent.attempt_runner import MAX_FEED_BYTES
from agent.plan_history_log import append_plan_history, read_plan_history
from agent.verification_attempt import MAX_STDOUT_BYTES
from agent.verify_schedule import (
    build_schedule_parser,
    main_schedule,
    run_schedule,
)

PY = sys.executable
ATTEMPT_PY = shutil.which("python3", path="/usr/bin:/bin") or PY
REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE = b"FAKE_PRIVATE_SOURCE_NOT_EVIDENCE"
PROFILE = "mumei.test/v1"


def manifest(adapter_id, **overrides):
    doc = {
        "schema_version": "mumei.verifier-adapter/v1",
        "adapter_id": adapter_id,
        "adapter_version": "1.0.0",
        "profiles": [PROFILE],
        "methods": ["deductive_proof"],
        "result_contracts": [
            {
                "profile": PROFILE,
                "method": "deductive_proof",
                "scope": "unbounded",
                "correspondence_relation": "exact_model",
                "correspondence_status": "assumed",
            }
        ],
        "input_formats": ["mumei.source-text/v1"],
        "required_permissions": [],
    }
    doc.update(overrides)
    return doc


@pytest.fixture
def inputs(tmp_path):
    def write(name, doc):
        path = tmp_path / f"FAKE_PRIVATE_{name}.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return str(path)

    source = tmp_path / "FAKE_PRIVATE_SOURCE.mm"
    source.write_bytes(SOURCE)
    request = write(
        "request",
        {
            "profile": PROFILE,
            "method": "deductive_proof",
            "result_contract": {
                "profile": PROFILE,
                "method": "deductive_proof",
                "scope": "unbounded",
                "correspondence_relation": "exact_model",
                "correspondence_status": "assumed",
            },
            "input_format": "mumei.source-text/v1",
        },
    )
    policy = write(
        "policy", {"allowed_permissions": ["filesystem.read", "process.spawn"], "timeout_ms": 10_000}
    )
    observations = write(
        "observations",
        [
            {"adapter_id": "alpha", "availability": "available", "tool_version": "1.0.0", "stamp": 1},
            {"adapter_id": "beta", "availability": "available", "tool_version": "1.0.0", "stamp": 2},
        ],
    )
    adapters = write("adapters", [manifest("alpha"), manifest("beta")])
    argv_map = write(
        "argv",
        {
            "alpha": [ATTEMPT_PY, "-c", "import sys; sys.exit(3)"],
            "beta": [ATTEMPT_PY, "-c", "import sys; sys.exit(0)"],
        },
    )
    return {
        "request": request,
        "policy": policy,
        "observations": observations,
        "adapters": adapters,
        "argv_map": argv_map,
        "source": str(source),
    }


def args_for(inputs, **overrides):
    argv = [
        "--request", inputs["request"],
        "--adapters", inputs["adapters"],
        "--argv-map", inputs["argv_map"],
        "--policy", inputs["policy"],
        "--observations", inputs["observations"],
        "--source", inputs["source"],
    ]
    for key, value in overrides.items():
        argv += [f"--{key.replace('_', '-')}", str(value)]
    return build_schedule_parser().parse_args(argv)


def test_schedule_runs_fallback_and_emits_descriptor(inputs, capsys):
    args = args_for(inputs)
    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema_version"] == "mumei.attempt-schedule/v1"
    assert doc["outcome"] == "selected"
    assert doc["selected_adapter_id"] == "beta"
    assert [a["adapter_id"] for a in doc["attempts"]] == ["alpha", "beta"]
    assert doc["attempts"][0]["enforcement"] is not None
    assert set(doc["attempts"][0]["enforcement"]) == {
        "environment",
        "network",
        "filesystem_write",
        "filesystem_read",
        "process_spawn",
        "memory_bound_mb",
    }
    assert "FAKE_PRIVATE" not in capsys.readouterr().out + repr(doc)
    assert SOURCE.decode() not in json.dumps(doc)


def test_schedule_history_log_batches_all_plans_without_changing_document(
    inputs, tmp_path, capsys, monkeypatch
):
    assert main_schedule(args_for(inputs)) == 0
    expected_document = capsys.readouterr().out

    history_log = tmp_path / "schedule-history.jsonl"
    results = []
    run_result = verify_schedule_module._run_schedule_result

    def capture_result(args):
        result = run_result(args)
        results.append(result)
        return result

    monkeypatch.setattr(
        verify_schedule_module, "_run_schedule_result", capture_result
    )
    assert main_schedule(
        args_for(inputs, history_log=history_log)
    ) == 0
    output = capsys.readouterr()

    assert output.out == expected_document
    assert output.err.startswith("verify-schedule: history head ")
    assert len(results) == 1
    expected_plans = tuple(
        json.loads(json.dumps(plan.to_dict()))
        for plan in results[0].plans
    )
    assert len(expected_plans) == 2
    assert read_plan_history(str(history_log)) == expected_plans


def test_expected_history_head_requires_history_log_before_dispatch(
    inputs, capsys, monkeypatch
):
    def unexpected_run(_args):
        pytest.fail("schedule ran before history option validation")

    monkeypatch.setattr(
        verify_schedule_module, "_run_schedule_result", unexpected_run
    )
    with pytest.raises(SystemExit) as failure:
        main_schedule(
            args_for(inputs, expected_history_head="0" * 64)
        )

    output = capsys.readouterr()
    assert failure.value.code == 1
    assert "--expected-history-head requires --history-log" in output.err
    assert output.out == ""


@pytest.mark.parametrize("collision", ["output", "policy", "source"])
def test_history_log_cannot_overwrite_declared_paths_before_dispatch(
    inputs, tmp_path, capsys, monkeypatch, collision
):
    def unexpected_run(_args):
        pytest.fail("schedule ran before history path validation")

    monkeypatch.setattr(
        verify_schedule_module, "_run_schedule_result", unexpected_run
    )
    target = (
        str(tmp_path / "FAKE_PRIVATE_output.json")
        if collision == "output"
        else inputs[collision]
    )
    args = args_for(
        inputs, **{collision: target, "history_log": target}
    )

    with pytest.raises(SystemExit) as failure:
        main_schedule(args)

    output = capsys.readouterr()
    assert failure.value.code == 1
    assert (
        "--history-log must not overwrite a declared input or output"
        in output.err
    )
    assert output.out == ""


def test_wrong_schedule_history_head_leaves_log_unchanged(
    inputs, tmp_path, capsys
):
    result = verify_schedule_module._run_schedule_result(args_for(inputs))
    history_log = tmp_path / "schedule-history.jsonl"
    append_plan_history(str(history_log), result.plans[0])
    original = history_log.read_bytes()

    with pytest.raises(SystemExit) as failure:
        main_schedule(
            args_for(
                inputs,
                history_log=history_log,
                expected_history_head="0" * 64,
            )
        )

    output = capsys.readouterr()
    assert failure.value.code == 1
    assert "plan history head mismatch" in output.err
    assert output.out == ""
    assert history_log.read_bytes() == original


def test_wrong_history_head_preserves_export_before_dispatch(
    inputs, tmp_path, capsys
):
    requirement_list = _requirement_list(tmp_path)
    core = _accept_list_core(tmp_path, "accepted")
    export = tmp_path / "promotable"
    setup_args = args_for(
        inputs,
        core=str(core),
        core_requirement_list=str(requirement_list),
        export_evidence_acceptance=str(export),
    )
    result = verify_schedule_module._run_schedule_result(setup_args)
    export_names = (
        "requirement-list.json",
        "evidence.json",
        "acceptance.json",
    )
    original_export = {
        name: (export / name).read_bytes() for name in export_names
    }
    history_log = tmp_path / "schedule-history.jsonl"
    append_plan_history(str(history_log), result.plans[0])
    original_log = history_log.read_bytes()
    marker = tmp_path / "attempt-dispatched"
    argv_map = tmp_path / "marker-argv.json"
    argv_map.write_text(
        json.dumps({
            "alpha": [
                ATTEMPT_PY,
                "-c",
                (
                    "from pathlib import Path; import sys; "
                    "Path(sys.argv[1]).write_text('dispatched')"
                ),
                str(marker),
            ],
        }),
        encoding="utf-8",
    )
    args = args_for(
        inputs,
        argv_map=str(argv_map),
        core=str(core),
        core_requirement_list=str(requirement_list),
        export_evidence_acceptance=str(export),
        history_log=str(history_log),
        expected_history_head="0" * 64,
    )

    with pytest.raises(SystemExit) as failure:
        main_schedule(args)

    output = capsys.readouterr()
    assert failure.value.code == 1
    assert "plan history head mismatch" in output.err
    assert history_log.read_bytes() == original_log
    assert {
        name: (export / name).read_bytes() for name in export_names
    } == original_export
    assert not marker.exists()


def test_run_schedule_accepts_namespace_without_history_attributes(inputs):
    args = args_for(inputs)
    del args.history_log
    del args.expected_history_head

    result = run_schedule(args)

    assert type(result) is dict
    assert result["schema_version"] == "mumei.attempt-schedule/v1"


def test_adapter_overlay_path_is_redacted_and_protected_from_output(
    inputs, tmp_path, capsys
):
    missing_overlay = tmp_path / "missing-overlay.json"
    with pytest.raises(SystemExit) as failure:
        main_schedule(args_for(inputs, adapter_overlay=missing_overlay))
    assert failure.value.code == 1
    assert str(tmp_path) not in capsys.readouterr().err

    overlay = tmp_path / "overlay.json"
    overlay.write_text(json.dumps([manifest("gamma")]), encoding="utf-8")
    original = overlay.read_bytes()
    with pytest.raises(SystemExit) as failure:
        main_schedule(
            args_for(
                inputs,
                adapter_overlay=overlay,
                output=overlay,
            )
        )

    assert failure.value.code == 1
    stderr = capsys.readouterr().err
    assert "--output must not overwrite a declared input" in stderr
    assert str(tmp_path) not in stderr
    assert overlay.read_bytes() == original


def test_output_writes_document(inputs, capsys, tmp_path):
    out = tmp_path / "schedule.json"
    args = args_for(inputs, output=str(out))
    assert main_schedule(args) == 0
    doc = json.loads(out.read_text())
    assert doc["outcome"] == "selected"
    assert capsys.readouterr().out == ""


def test_exhausted_and_not_schedulable(inputs, capsys):
    argv_map_fail = json.loads(open(inputs["argv_map"]).read())
    argv_map_fail["beta"] = [ATTEMPT_PY, "-c", "import sys; sys.exit(2)"]
    fail_path = inputs["argv_map"].replace("argv", "argvfail")
    with open(fail_path, "w") as f:
        json.dump(argv_map_fail, f)
    args = args_for({**inputs, "argv_map": fail_path})
    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["outcome"] == "exhausted"
    # No observations → nothing is eligible.
    argv = [
        "--request", inputs["request"],
        "--adapters", inputs["adapters"],
        "--argv-map", fail_path,
        "--policy", inputs["policy"],
        "--source", inputs["source"],
    ]
    args = build_schedule_parser().parse_args(argv)
    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["outcome"] == "not_schedulable"


def test_static_input_rejections(inputs, tmp_path, capsys):
    def bad_file(name, doc):
        path = tmp_path / f"FAKE_PRIVATE_BAD_{name}.json"
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc))
        return str(path)

    cases = [
        # request: unknown key, missing contract, non-source format
        bad_file("req1", {"profile": PROFILE, "method": "deductive_proof", "bogus": 1}),
        bad_file("req2", {"profile": PROFILE, "method": "deductive_proof"}),
        bad_file("req3", {"profile": PROFILE, "method": "deductive_proof",
                          "result_contract": {"profile": PROFILE, "method": "deductive_proof",
                                              "scope": "unbounded", "correspondence_relation": "exact_model",
                                              "correspondence_status": "assumed"},
                          "input_format": "mumei.other/v1"}),
    ]
    for request in cases:
        args = args_for({**inputs, "request": request})
        with pytest.raises(SystemExit):
            main_schedule(args)
        assert capsys.readouterr().out == ""

    for name, doc in [
        ("pol1", {"allowed_permissions": [], "unknown": 1}),
        ("pol2", {"timeout_ms": "soon"}),
        ("obs1", [{"adapter_id": "a", "extra": 1}]),
        ("argv1", {"alpha": []}),
        ("argv2", {"alpha": ["ok", 1]}),
        ("adp1", [{"adapter_id": "x"}]),
        ("raw", "not json"),
    ]:
        if name.startswith("pol"):
            args = args_for({**inputs, "policy": bad_file(name, doc)})
        elif name.startswith("obs"):
            args = args_for({**inputs, "observations": bad_file(name, doc)})
        elif name.startswith("argv"):
            args = args_for({**inputs, "argv_map": bad_file(name, doc)})
        elif name == "adp1":
            args = args_for({**inputs, "adapters": bad_file(name, doc)})
        else:
            args = args_for({**inputs, "policy": bad_file(name, doc)})
        with pytest.raises(SystemExit):
            main_schedule(args)
        err = capsys.readouterr().err
        assert err.startswith("verify-schedule:")
        assert "FAKE_PRIVATE" not in err


def test_missing_files_fail_statically(inputs, capsys):
    for key in ("request", "adapters", "argv_map", "policy", "observations", "source"):
        args = args_for({**inputs, key: "/nonexistent-declared-path"})
        with pytest.raises(SystemExit):
            main_schedule(args)
        assert "FAKE_PRIVATE" not in capsys.readouterr().err
        assert "/nonexistent" not in capsys.readouterr().err


def test_undeclared_argv_adapter_is_not_dispatched(inputs, capsys, tmp_path):
    argv_map = {"beta": [ATTEMPT_PY, "-c", "import sys; sys.exit(0)"]}
    path = tmp_path / "argv_partial.json"
    path.write_text(json.dumps(argv_map))
    args = args_for({**inputs, "argv_map": str(path)})
    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["outcome"] == "selected"
    assert doc["attempts"][0]["terminal_state"] == "not_dispatched"
    assert doc["attempts"][0]["adapter_id"] == "alpha"
    assert doc["attempts"][0]["enforcement"] is None


def _source_stdin_probe():
    return (
        "import sys;"
        f"sys.exit(0 if sys.stdin.buffer.read() == {SOURCE!r} else 3)"
    )


def test_host_argv_map_can_pipe_source_bytes_to_stdin(inputs, capsys, tmp_path):
    path = tmp_path / "argv_source_stdin.json"
    path.write_text(json.dumps({
        "alpha": {
            "argv": [ATTEMPT_PY, "-c", _source_stdin_probe()],
            "stdin": "source",
        }
    }), encoding="utf-8")
    args = args_for({**inputs, "argv_map": str(path)})

    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["outcome"] == "selected"
    assert doc["selected_adapter_id"] == "alpha"
    assert doc["attempts"][0]["exit_code"] == 0
    assert SOURCE.decode("utf-8") not in json.dumps(doc)


def test_host_source_stdin_wins_over_manifest_stdin(inputs, capsys, tmp_path):
    adapters = tmp_path / "adapters_wrong_stdin.json"
    adapters.write_text(json.dumps([
        manifest("alpha", attempt_stdin="WRONG"),
        manifest("beta"),
    ]), encoding="utf-8")
    path = tmp_path / "argv_source_stdin.json"
    path.write_text(json.dumps({
        "alpha": {
            "argv": [ATTEMPT_PY, "-c", _source_stdin_probe()],
            "stdin": "source",
        }
    }), encoding="utf-8")
    policy = tmp_path / "policy_allow_manifest_stdin.json"
    policy_doc = json.loads(Path(inputs["policy"]).read_text(encoding="utf-8"))
    policy_doc["allow_manifest_attempt_stdin"] = True
    policy.write_text(json.dumps(policy_doc), encoding="utf-8")
    args = args_for({
        **inputs,
        "adapters": str(adapters),
        "argv_map": str(path),
        "policy": str(policy),
    })

    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["outcome"] == "selected"
    assert doc["attempts"][0]["exit_code"] == 0


def test_host_argv_object_without_stdin_still_gets_closed_pipe(inputs, capsys, tmp_path):
    path = tmp_path / "argv_closed_stdin.json"
    path.write_text(json.dumps({
        "alpha": {"argv": [ATTEMPT_PY, "-c", _source_stdin_probe()]}
    }), encoding="utf-8")
    args = args_for({**inputs, "argv_map": str(path)})

    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["outcome"] != "selected"
    assert doc["attempts"][0]["exit_code"] == 3


def test_oversize_source_stdin_adapter_fails_closed_and_falls_back(
    inputs, capsys, tmp_path
):
    big_source = tmp_path / "FAKE_PRIVATE_BIG_SOURCE.mm"
    big_source.write_bytes(b"x" * (MAX_FEED_BYTES + 1))
    path = tmp_path / "argv_oversize_source_stdin.json"
    path.write_text(json.dumps({
        "alpha": {
            "argv": [ATTEMPT_PY, "-c", "import sys; sys.exit(0)"],
            "stdin": "source",
        },
        "beta": [ATTEMPT_PY, "-c", "import sys; sys.exit(0)"],
    }), encoding="utf-8")
    args = args_for({
        **inputs,
        "argv_map": str(path),
        "source": str(big_source),
    })

    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["outcome"] == "selected"
    assert doc["selected_adapter_id"] == "beta"
    assert doc["attempts"][0]["terminal_state"] == "not_dispatched"
    assert doc["attempts"][1]["adapter_id"] == "beta"


@pytest.mark.parametrize(
    "declaration",
    [
        {"argv": [ATTEMPT_PY, "-c", "pass"], "stdin": None},
        {"argv": [ATTEMPT_PY, "-c", "pass"], "stdin": "literal"},
        {"argv": [ATTEMPT_PY, "-c", "pass"], "stdin": True},
        {"argv": [ATTEMPT_PY, "-c", "pass"], "stdin": {"kind": "source"}},
        {"argv": [ATTEMPT_PY, "-c", "pass"], "unknown": "source"},
        {"stdin": "source"},
        {
            "argv": [ATTEMPT_PY, "-c", "pass"],
            "artifact_stream": "fd-append-argv/v1",
        },
        {
            "argv": [ATTEMPT_PY, "-c", "pass"],
            "stdin": "literal",
            "artifact_stream": "fd-append-argv/v1",
        },
        {
            "argv": [ATTEMPT_PY, "-c", "pass"],
            "stdin": "source",
            "artifact_stream": "stdout",
        },
        {
            "argv": [ATTEMPT_PY, "-c", "pass"],
            "stdin": "source",
            "artifact_stream": True,
        },
    ],
)
def test_host_argv_map_rejects_unknown_or_unsupported_stdin_declarations(
    inputs, capsys, tmp_path, declaration
):
    path = tmp_path / "argv_bad_stdin.json"
    path.write_text(json.dumps({"alpha": declaration}), encoding="utf-8")
    args = args_for({**inputs, "argv_map": str(path)})

    with pytest.raises(SystemExit):
        main_schedule(args)
    err = capsys.readouterr().err
    assert err.startswith("verify-schedule:")
    assert "FAKE_PRIVATE" not in err
    assert SOURCE.decode("utf-8") not in err


def test_cli_subcommand_dispatches(tmp_path):
    source = tmp_path / "src.mm"
    source.write_bytes(SOURCE)
    files = {
        "request": {"profile": PROFILE, "method": "deductive_proof",
                    "result_contract": {"profile": PROFILE, "method": "deductive_proof",
                                        "scope": "unbounded", "correspondence_relation": "exact_model",
                                        "correspondence_status": "assumed"},
                    "input_format": "mumei.source-text/v1"},
        "policy": {"allowed_permissions": []},
        "adapters": [manifest("alpha")],
        "argv": {"alpha": [ATTEMPT_PY, "-c", "import sys; sys.exit(0)"]},
        "obs": [{"adapter_id": "alpha", "availability": "available", "tool_version": "1.0.0"}],
    }
    paths = {}
    for name, doc in files.items():
        p = tmp_path / f"{name}.json"
        p.write_text(json.dumps(doc))
        paths[name] = str(p)
    out = subprocess.run(
        [PY, "-m", "agent", "verify-schedule",
         "--request", paths["request"], "--adapters", paths["adapters"],
         "--argv-map", paths["argv"], "--policy", paths["policy"],
         "--observations", paths["obs"], "--source", str(source)],
        capture_output=True, text=True, cwd=REPO_ROOT,
        env={"PYTHONPATH": str(REPO_ROOT), "PATH": "/usr/bin:/bin"},
    )
    assert out.returncode == 0, out.stderr
    doc = json.loads(out.stdout)
    assert doc["schema_version"] == "mumei.attempt-schedule/v1"
    assert doc["outcome"] == "selected"
    assert "FAKE_PRIVATE" not in out.stdout + out.stderr


def test_output_must_not_overwrite_declared_input(inputs, capsys):
    args = args_for(inputs, output=inputs["source"])
    with pytest.raises(SystemExit):
        main_schedule(args)
    err = capsys.readouterr().err
    assert err.startswith("verify-schedule:")
    assert "FAKE_PRIVATE" not in err
    # The source survives untouched.
    assert open(inputs["source"], "rb").read() == SOURCE


def test_output_must_not_overwrite_declared_input_hardlink(
    inputs, capsys, tmp_path
):
    # A hardlink is a different path onto the same inode.
    hard = tmp_path / "policy_hardlink.json"
    os.link(inputs["policy"], hard)
    args = args_for(inputs, output=str(hard))
    with pytest.raises(SystemExit):
        main_schedule(args)
    assert "must not overwrite" in capsys.readouterr().err


def test_policy_requires_explicit_allowed_permissions(inputs, tmp_path, capsys):
    policy = tmp_path / "FAKE_PRIVATE_policy.json"
    policy.write_text(json.dumps({"timeout_ms": 10_000}))
    args = args_for({**inputs, "policy": str(policy)})
    with pytest.raises(SystemExit):
        main_schedule(args)
    assert capsys.readouterr().err.startswith("verify-schedule:")


@pytest.mark.parametrize("value", [True, False])
def test_policy_accepts_require_enforced_isolation_boolean(
    inputs, tmp_path, capsys, value
):
    policy_document = json.loads(
        Path(inputs["policy"]).read_text(encoding="utf-8")
    )
    policy_document["require_enforced_isolation"] = value
    policy_path = tmp_path / "FAKE_PRIVATE_enforced-policy.json"
    policy_path.write_text(json.dumps(policy_document), encoding="utf-8")

    assert main_schedule(
        args_for({**inputs, "policy": str(policy_path)})
    ) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["schema_version"] == "mumei.attempt-schedule/v1"


def test_policy_rejects_non_boolean_require_enforced_isolation(
    inputs, tmp_path, capsys
):
    policy_document = json.loads(
        Path(inputs["policy"]).read_text(encoding="utf-8")
    )
    policy_document["require_enforced_isolation"] = 1
    policy_path = tmp_path / "FAKE_PRIVATE_enforced-policy.json"
    policy_path.write_text(json.dumps(policy_document), encoding="utf-8")

    with pytest.raises(SystemExit):
        main_schedule(args_for({**inputs, "policy": str(policy_path)}))
    assert "enforced isolation must be explicit Boolean policy" in (
        capsys.readouterr().err
    )


def test_policy_loads_executable_digest_pin_for_real_executable(
    inputs, tmp_path, capsys
):
    executable = tmp_path / "pinned-adapter"
    executable.write_text(
        f"#!{ATTEMPT_PY}\nimport sys\nsys.exit(0)\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()

    argv_document = json.loads(
        Path(inputs["argv_map"]).read_text(encoding="utf-8")
    )
    argv_document["alpha"] = [str(executable)]
    argv_path = tmp_path / "FAKE_PRIVATE_pinned-argv.json"
    argv_path.write_text(json.dumps(argv_document), encoding="utf-8")

    policy_document = json.loads(
        Path(inputs["policy"]).read_text(encoding="utf-8")
    )
    policy_document["selected_adapter"] = "alpha"
    policy_document["executable_sha256_pins"] = [["alpha", digest]]
    policy_path = tmp_path / "FAKE_PRIVATE_pinned-policy.json"
    policy_path.write_text(json.dumps(policy_document), encoding="utf-8")

    assert main_schedule(
        args_for(
            {**inputs, "argv_map": str(argv_path), "policy": str(policy_path)}
        )
    ) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["selected_adapter_id"] == "alpha"
    assert document["attempts"][0]["terminal_state"] == "exited"
    assert document["attempts"][0]["exit_code"] == 0


@pytest.mark.parametrize(
    "pins",
    [
        [["alpha"]],
        [["alpha", "A" * 64]],
        [["invalid adapter", "a" * 64]],
        [["alpha", "a" * 64], ["alpha", "b" * 64]],
        None,
    ],
)
def test_policy_rejects_malformed_executable_digest_pin_declaration(
    inputs, tmp_path, capsys, pins
):
    policy_document = json.loads(
        Path(inputs["policy"]).read_text(encoding="utf-8")
    )
    policy_document["executable_sha256_pins"] = pins
    policy_path = tmp_path / "FAKE_PRIVATE_malformed-pin-policy.json"
    policy_path.write_text(json.dumps(policy_document), encoding="utf-8")

    with pytest.raises(SystemExit):
        main_schedule(args_for({**inputs, "policy": str(policy_path)}))
    assert "invalid executable digest pin declaration" in capsys.readouterr().err


def test_policy_rejects_executable_digest_pin_for_unregistered_adapter(
    inputs, tmp_path, capsys
):
    policy_document = json.loads(
        Path(inputs["policy"]).read_text(encoding="utf-8")
    )
    policy_document["executable_sha256_pins"] = [["unregistered", "a" * 64]]
    policy_path = tmp_path / "FAKE_PRIVATE_unregistered-pin-policy.json"
    policy_path.write_text(json.dumps(policy_document), encoding="utf-8")

    with pytest.raises(SystemExit) as error:
        main_schedule(args_for({**inputs, "policy": str(policy_path)}))

    assert error.value.code != 0
    assert "executable digest pin names an unregistered adapter" in (
        capsys.readouterr().err
    )


def test_empty_allowed_locations_is_rejected(inputs, capsys):
    policy = json.loads(open(inputs["policy"]).read())
    policy["allowed_locations"] = []
    path = inputs["policy"].replace("policy", "polnoloc")
    with open(path, "w") as f:
        json.dump(policy, f)
    args = args_for({**inputs, "policy": path})
    with pytest.raises(SystemExit):
        main_schedule(args)
    assert capsys.readouterr().err.startswith("verify-schedule:")


def test_schedule_falls_back_to_manifest_attempt_argv(tmp_path, capsys):
    # With ``allow_manifest_attempt_argv`` the adapter's declared
    # command runs when the host argv_map has no entry for it.
    def write(name, doc):
        path = tmp_path / f"FAKE_PRIVATE_{name}.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return str(path)

    source = tmp_path / "FAKE_PRIVATE_SOURCE.mm"
    source.write_bytes(SOURCE)
    request = write(
        "request",
        {
            "profile": PROFILE,
            "method": "deductive_proof",
            "result_contract": {
                "profile": PROFILE,
                "method": "deductive_proof",
                "scope": "unbounded",
                "correspondence_relation": "exact_model",
                "correspondence_status": "assumed",
            },
            "input_format": "mumei.source-text/v1",
        },
    )
    policy = write(
        "policy",
        {
            "allowed_permissions": ["filesystem.read", "process.spawn"],
            "timeout_ms": 10_000,
            "selected_adapter": "alpha",
            "allow_manifest_attempt_argv": True,
        },
    )
    observations = write(
        "observations",
        [
            {
                "adapter_id": "alpha",
                "availability": "available",
                "tool_version": "1.0.0",
                "stamp": 1,
            },
        ],
    )
    adapters = write(
        "adapters",
        [
            manifest(
                "alpha",
                attempt_argv=[
                    ATTEMPT_PY, "-c", "import sys; sys.exit(0)"
                ],
            )
        ],
    )
    argv_map = write("argv", {})
    argv = [
        "--request", request,
        "--adapters", adapters,
        "--argv-map", argv_map,
        "--policy", policy,
        "--observations", observations,
        "--source", str(source),
    ]
    args = build_schedule_parser().parse_args(argv)
    result = run_schedule(args)
    attempts = result["attempts"]
    assert attempts and attempts[0]["terminal_state"] == "exited"
    assert attempts[0]["exit_code"] == 0


def test_manifest_attempt_argv_rejects_non_list(tmp_path):
    from agent.verification_planner import AdapterDescriptor

    with pytest.raises(ValueError):
        AdapterDescriptor.from_manifest(
            manifest("alpha", attempt_argv="not-a-list")
        )


def test_manifest_attempt_argv_needs_policy_optin(tmp_path):
    # Without ``allow_manifest_attempt_argv`` a manifest-declared
    # command stays inert — the attempt is not dispatched.
    import json as _json

    def write(name, doc):
        path = tmp_path / f"FAKE_PRIVATE_{name}.json"
        path.write_text(_json.dumps(doc), encoding="utf-8")
        return str(path)

    source = tmp_path / "FAKE_PRIVATE_SOURCE.mm"
    source.write_bytes(SOURCE)
    request = write(
        "request",
        {
            "profile": PROFILE,
            "method": "deductive_proof",
            "result_contract": {
                "profile": PROFILE,
                "method": "deductive_proof",
                "scope": "unbounded",
                "correspondence_relation": "exact_model",
                "correspondence_status": "assumed",
            },
            "input_format": "mumei.source-text/v1",
        },
    )
    policy = write(
        "policy",
        {
            "allowed_permissions": ["filesystem.read", "process.spawn"],
            "timeout_ms": 10_000,
            "selected_adapter": "alpha",
        },
    )
    observations = write(
        "observations",
        [
            {
                "adapter_id": "alpha",
                "availability": "available",
                "tool_version": "1.0.0",
                "stamp": 1,
            },
        ],
    )
    adapters = write(
        "adapters",
        [
            manifest(
                "alpha",
                attempt_argv=[
                    ATTEMPT_PY, "-c", "import sys; sys.exit(0)"
                ],
            )
        ],
    )
    argv_map = write("argv", {})
    argv = [
        "--request", request,
        "--adapters", adapters,
        "--argv-map", argv_map,
        "--policy", policy,
        "--observations", observations,
        "--source", str(source),
    ]
    args = build_schedule_parser().parse_args(argv)
    result = run_schedule(args)
    assert result["attempts"][0]["terminal_state"] == "not_dispatched"


def _stdin_case(tmp_path, opt_in):
    def write(name, doc):
        path = tmp_path / f"FAKE_PRIVATE_{name}.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return str(path)

    source = tmp_path / "FAKE_PRIVATE_SOURCE.mm"
    source.write_bytes(SOURCE)
    request = write(
        "request",
        {
            "profile": PROFILE,
            "method": "deductive_proof",
            "result_contract": {
                "profile": PROFILE,
                "method": "deductive_proof",
                "scope": "unbounded",
                "correspondence_relation": "exact_model",
                "correspondence_status": "assumed",
            },
            "input_format": "mumei.source-text/v1",
        },
    )
    policy_doc = {
        "allowed_permissions": ["filesystem.read", "process.spawn"],
        "timeout_ms": 10_000,
        "selected_adapter": "alpha",
        # The command itself is also manifest-declared, so argv opt-in is
        # needed either way; stdin opt-in stays the variable under test.
        "allow_manifest_attempt_argv": True,
    }
    if opt_in:
        policy_doc["allow_manifest_attempt_stdin"] = True
    policy = write("policy", policy_doc)
    observations = write(
        "observations",
        [
            {
                "adapter_id": "alpha",
                "availability": "available",
                "tool_version": "1.0.0",
                "stamp": 1,
            },
        ],
    )
    probe = (
        "import sys;"
        "sys.exit(0 if sys.stdin.buffer.read() == b'FEED' else 3)"
    )
    adapters = write(
        "adapters",
        [
            manifest(
                "alpha",
                attempt_argv=[ATTEMPT_PY, "-c", probe],
                attempt_stdin="FEED",
            )
        ],
    )
    argv_map = write("argv", {})
    argv = [
        "--request", request,
        "--adapters", adapters,
        "--argv-map", argv_map,
        "--policy", policy,
        "--observations", observations,
        "--source", str(source),
    ]
    return build_schedule_parser().parse_args(argv)


def test_manifest_attempt_stdin_feeds_attempt_with_optin(tmp_path):
    # With ``allow_manifest_attempt_stdin`` the declared text is piped to
    # the attempt process (the probe exits 0 only on b"FEED").
    args = _stdin_case(tmp_path, True)
    result = run_schedule(args)
    assert result["attempts"][0]["terminal_state"] == "exited"
    assert result["attempts"][0]["exit_code"] == 0
    assert result["outcome"] == "selected"


def test_manifest_attempt_stdin_needs_policy_optin(tmp_path):
    # Without the opt-in the declared stdin stays inert — the probe
    # reads EOF, exits 3 and the schedule is not selected.
    args = _stdin_case(tmp_path, False)
    result = run_schedule(args)
    assert result["attempts"][0]["exit_code"] == 3
    assert result["outcome"] != "selected"


def test_manifest_attempt_stdin_rejects_non_string():
    from agent.verification_planner import AdapterDescriptor

    for bad in (["x"], 7, {"v": 1}):
        with pytest.raises(ValueError):
            AdapterDescriptor.from_manifest(
                manifest("alpha", attempt_stdin=bad)
            )


def test_core_flag_records_evidence_acceptance(inputs, capsys, tmp_path):
    # Stub Core emitting the v1 representation diagnostic for `evidence
    # check`; the selected attempt's captured output is fed to it.
    diagnostic = {
        "schema_version": "mumei.evidence-representation-check/v1",
        "evidence_schema_version": "mumei.verification-evidence/v1",
        "representation": "valid",
        "acceptance": "not_evaluated",
        "checks_not_performed": [
            "claim_truth", "file_identity", "freshness",
            "producer_authenticity", "semantic_correspondence",
            "artifact_semantics",
        ],
    }
    core = tmp_path / "mumei-stub"
    core.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "evidence" ] && [ "$2" = "check" ]; then\n'
        "    cat > /dev/null\n"
        "    printf %s '" + json.dumps(diagnostic) + "'\n"
        "    exit 0\n"
        "fi\n"
        "exit 2\n"
    )
    core.chmod(0o755)
    args = args_for(inputs, core=str(core))
    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["evidence_check"]["outcome"] == "valid"
    assert doc["evidence_acceptance"]["accepted"] is True


def test_incomplete_selected_stdout_is_not_accepted(inputs, capsys, tmp_path):
    argv_doc = json.loads(Path(inputs["argv_map"]).read_text())
    argv_doc["beta"] = [
        ATTEMPT_PY,
        "-c",
        f"import sys; sys.stdout.write('x' * {MAX_STDOUT_BYTES + 1})",
    ]
    argv_path = tmp_path / "argv-large-output.json"
    argv_path.write_text(json.dumps(argv_doc), encoding="utf-8")

    core = _accept_list_core(tmp_path, "accepted")
    req = _requirement_list(tmp_path)
    export = tmp_path / "promotable"
    export.mkdir()
    (export / "requirement-list.json").write_text("stale", encoding="utf-8")
    (export / "evidence.json").write_text("stale", encoding="utf-8")
    (export / "acceptance.json").write_text(json.dumps({
        "schema_version": "mumei.evidence-requirement-list-acceptance/v1",
    }), encoding="utf-8")

    assert main_schedule(
        args_for(
            inputs,
            argv_map=str(argv_path),
            core=str(core),
            core_requirement_list=str(req),
            export_evidence_acceptance=str(export),
        )
    ) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["outcome"] == "selected"
    assert doc["evidence_check"]["outcome"] == "failed"
    assert doc["evidence_acceptance"]["accepted"] is False
    for name in ("requirement-list.json", "evidence.json", "acceptance.json"):
        assert not (export / name).exists()


def test_core_flag_requires_absolute_existing_path(inputs):
    args = args_for(inputs, core="relative/mumei")
    with pytest.raises(ValueError):
        run_schedule(args)


def _requirement(tmp_path):
    req = tmp_path / "requirement.json"
    req.write_text(
        json.dumps({"schema_version": "mumei.evidence-requirement/v1"}),
        encoding="utf-8",
    )
    return req


def _accept_core(tmp_path, verdict):
    # Stub Core `evidence accept`: binds the descriptor's evidence
    # fingerprint to the stdin bytes it was fed, then emits the verdict
    # with its matching exit code (accepted→0, rejected→1).
    code = 0 if verdict == "accepted" else 1 if verdict == "rejected" else 3
    core = tmp_path / f"mumei-stub-accept-{verdict}"
    core.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "evidence" ] && [ "$2" = "accept" ]; then\n'
        '    [ "$5" = "--requirement" ] || exit 4\n'
        '    [ -f "$6" ] || exit 5\n'
        "    sum=$(sha256sum | cut -d' ' -f1)\n"
        "    req=$(sha256sum \"$6\" | cut -d' ' -f1)\n"
        '    printf %s "{\\"schema_version\\":\\"mumei.evidence-acceptance/v1\\",'
        '\\"requirement_fingerprint\\":\\"$req\\",'
        '\\"evidence_fingerprint\\":\\"$sum\\",'
        '\\"acceptance\\":\\"evaluated\\",'
        '\\"verdict\\":\\"' + verdict + '\\"}"\n'
        '    [ ' + str(code) + " -eq 0 ] || echo 'verdict note' >&2\n"
        f"    exit {code}\n"
        "fi\n"
        "exit 2\n"
    )
    core.chmod(0o755)
    return core


@pytest.mark.parametrize("verdict,accepted", [
    ("accepted", True), ("rejected", False), ("inconclusive", False),
])
def test_core_requirement_records_the_core_verdict(
    inputs, capsys, tmp_path, verdict, accepted
):
    req = _requirement(tmp_path)
    core = _accept_core(tmp_path, verdict)
    args = args_for(
        inputs, core=str(core), core_requirement=str(req)
    )
    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["evidence_check"]["outcome"] == verdict
    assert doc["evidence_acceptance"]["accepted"] is accepted
    assert doc["evidence_acceptance"]["requirement_fingerprint"] == (
        hashlib.sha256(req.read_bytes()).hexdigest()
    )


def test_core_requirement_failed_check_records_failed(
    inputs, capsys, tmp_path
):
    req = _requirement(tmp_path)
    core = tmp_path / "mumei-stub-accept-bad"
    core.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "evidence" ] && [ "$2" = "accept" ]; then\n'
        "    cat > /dev/null\n"
        "    printf %s 'not-a-descriptor'\n"
        "    exit 0\n"
        "fi\n"
        "exit 2\n"
    )
    core.chmod(0o755)
    args = args_for(
        inputs, core=str(core), core_requirement=str(req)
    )
    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["evidence_check"]["outcome"] == "failed"
    assert doc["evidence_acceptance"]["accepted"] is False


def test_core_requirement_needs_core(inputs):
    req_args = args_for(inputs, core_requirement="/tmp/req.json")
    with pytest.raises(ValueError, match="--core-requirement"):
        run_schedule(req_args)


def test_core_requirement_needs_absolute_existing_path(inputs, tmp_path):
    core = _accept_core(tmp_path, "accepted")
    for bad in ("relative/req.json", str(tmp_path / "missing.json")):
        args = args_for(
            inputs, core=str(core), core_requirement=bad
        )
        with pytest.raises(ValueError, match="--core-requirement"):
            run_schedule(args)


def test_output_must_not_overwrite_the_requirement(inputs, tmp_path):
    req = _requirement(tmp_path)
    core = _accept_core(tmp_path, "accepted")
    # --output hardlinks the declared requirement — same inode through a
    # different name must still trip the overwrite guard.
    out = tmp_path / "req.json"
    os.link(req, out)
    args = args_for(
        inputs,
        core=str(core),
        core_requirement=str(req),
        output=str(out),
    )
    with pytest.raises(SystemExit):
        main_schedule(args)


def _requirement_list(tmp_path):
    doc = tmp_path / "requirement-list.json"
    doc.write_text(
        json.dumps({
            "schema_version": "mumei.evidence-requirement-list/v1",
            "requirements": [{"schema_version": "mumei.evidence-requirement/v1"}],
        }),
        encoding="utf-8",
    )
    return doc


def _accept_list_core(tmp_path, verdict):
    # Stub Core `evidence accept --requirement-list`: binds the evidence
    # fingerprint to the stdin bytes and the requirement-list fingerprint
    # to the declared file, then emits the conjunctive descriptor — with
    # the same stderr verdict note real Core prints on non-accepted
    # outcomes, and a descriptor body over the 4 KiB diagnostic bound.
    code = 0 if verdict == "accepted" else 1 if verdict == "rejected" else 3
    core = tmp_path / f"mumei-stub-accept-list-{verdict}"
    core.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "evidence" ] && [ "$2" = "accept" ]; then\n'
        '    [ "$5" = "--requirement-list" ] || exit 4\n'
        '    [ -f "$6" ] || exit 5\n'
        "    sum=$(sha256sum | cut -d' ' -f1)\n"
        '    req=$(sha256sum "$6" | cut -d\' \' -f1)\n'
        '    printf %s "{\\"schema_version\\":\\"mumei.evidence-requirement-list-acceptance/v1\\",'
        '\\"requirement_schema_version\\":\\"mumei.evidence-requirement-list/v1\\",'
        '\\"evidence_schema_version\\":\\"mumei.verification-evidence/v1\\",'
        '\\"requirement_list_fingerprint\\":\\"$req\\",'
        '\\"evidence_fingerprint\\":\\"$sum\\",'
        '\\"requirements\\":[{\\"index\\":0,\\"verdict\\":\\"' + verdict + '\\"}],'
        '\\"acceptance\\":\\"evaluated\\",'
        '\\"padding\\":\\"' + "x" * 5000 + '\\",'
        '\\"verdict\\":\\"' + verdict + '\\"}"\n'
        '    [ ' + str(code) + " -eq 0 ] || echo 'verdict note' >&2\n"
        f"    exit {code}\n"
        "fi\n"
        "exit 2\n"
    )
    core.chmod(0o755)
    return core


@pytest.mark.parametrize("verdict,accepted", [
    ("accepted", True), ("rejected", False), ("inconclusive", False),
])
def test_core_requirement_list_records_the_core_verdict(
    inputs, capsys, tmp_path, verdict, accepted
):
    req = _requirement_list(tmp_path)
    core = _accept_list_core(tmp_path, verdict)
    args = args_for(
        inputs, core=str(core), core_requirement_list=str(req)
    )
    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["evidence_check"]["outcome"] == verdict
    assert doc["evidence_acceptance"]["accepted"] is accepted
    assert doc["evidence_acceptance"]["requirement_fingerprint"] == (
        hashlib.sha256(req.read_bytes()).hexdigest()
    )


def test_export_evidence_acceptance_writes_the_promotable_triple(
    inputs, capsys, tmp_path
):
    req = _requirement_list(tmp_path)
    core = _accept_list_core(tmp_path, "accepted")
    export = tmp_path / "promotable"
    args = args_for(
        inputs,
        core=str(core),
        core_requirement_list=str(req),
        export_evidence_acceptance=str(export),
    )
    assert main_schedule(args) == 0
    assert json.loads(capsys.readouterr().out)["evidence_check"]["outcome"] == "accepted"
    requirement_list = (export / "requirement-list.json").read_bytes()
    evidence = (export / "evidence.json").read_bytes()
    acceptance = json.loads((export / "acceptance.json").read_text())
    assert requirement_list == req.read_bytes()
    assert acceptance["schema_version"] == (
        "mumei.evidence-requirement-list-acceptance/v1"
    )
    # The exported descriptor is the raw document Core emitted — nested
    # objects survive as objects, not pair arrays.
    assert acceptance["requirements"] == [{"index": 0, "verdict": "accepted"}]
    assert acceptance["requirement_list_fingerprint"] == (
        hashlib.sha256(requirement_list).hexdigest()
    )
    assert acceptance["evidence_fingerprint"] == (
        hashlib.sha256(evidence).hexdigest()
    )


def test_export_evidence_acceptance_skips_a_failed_check(
    inputs, capsys, tmp_path
):
    req = _requirement_list(tmp_path)
    core = tmp_path / "mumei-stub-accept-list-bad"
    core.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "evidence" ] && [ "$2" = "accept" ]; then\n'
        "    cat > /dev/null\n"
        "    printf %s 'not-a-descriptor'\n"
        "    exit 0\n"
        "fi\n"
        "exit 2\n"
    )
    core.chmod(0o755)
    export = tmp_path / "promotable"
    args = args_for(
        inputs,
        core=str(core),
        core_requirement_list=str(req),
        export_evidence_acceptance=str(export),
    )
    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["evidence_check"]["outcome"] == "failed"
    assert not export.exists()


def test_export_evidence_acceptance_drops_a_stale_triple(
    inputs, capsys, tmp_path
):
    req = _requirement_list(tmp_path)
    core = tmp_path / "mumei-stub-accept-list-bad"
    core.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "evidence" ] && [ "$2" = "accept" ]; then\n'
        "    cat > /dev/null\n"
        "    printf %s 'not-a-descriptor'\n"
        "    exit 0\n"
        "fi\n"
        "exit 2\n"
    )
    core.chmod(0o755)
    export = tmp_path / "promotable"
    export.mkdir()
    (export / "requirement-list.json").write_text("stale", encoding="utf-8")
    (export / "evidence.json").write_text("stale", encoding="utf-8")
    (export / "acceptance.json").write_text(json.dumps({
        "schema_version": "mumei.evidence-requirement-list-acceptance/v1",
    }), encoding="utf-8")
    args = args_for(
        inputs,
        core=str(core),
        core_requirement_list=str(req),
        export_evidence_acceptance=str(export),
    )
    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["evidence_check"]["outcome"] == "failed"
    # A failed check leaves no promotable set behind: last run's
    # accepted triple must not survive as this run's result.
    for name in ("requirement-list.json", "evidence.json", "acceptance.json"):
        assert not (export / name).exists()


def test_export_evidence_acceptance_refuses_declared_collisions(
    inputs, tmp_path
):
    req = _requirement_list(tmp_path)
    core = _accept_list_core(tmp_path, "accepted")
    export = tmp_path / "promotable"
    # --output must not overwrite an exported artifact.
    with pytest.raises(
        ValueError, match="--output must not overwrite an exported"
    ):
        run_schedule(args_for(
            inputs,
            core=str(core),
            core_requirement_list=str(req),
            export_evidence_acceptance=str(export),
            output=str(export / "acceptance.json"),
        ))
    # An export target that resolves to a declared input is refused.
    export.mkdir()
    os.link(req, export / "requirement-list.json")
    with pytest.raises(
        ValueError, match="must not overwrite a declared input"
    ):
        run_schedule(args_for(
            inputs,
            core=str(core),
            core_requirement_list=str(req),
            export_evidence_acceptance=str(export),
        ))


def test_export_evidence_acceptance_refuses_overlay_collision(
    inputs, tmp_path
):
    req = _requirement_list(tmp_path)
    core = _accept_list_core(tmp_path, "accepted")
    export = tmp_path / "promotable"
    export.mkdir()
    overlay = export / "evidence.json"
    overlay.write_text(json.dumps([manifest("alpha")]), encoding="utf-8")
    original = overlay.read_bytes()

    with pytest.raises(
        ValueError, match="must not overwrite a declared input"
    ):
        run_schedule(args_for(
            inputs,
            core=str(core),
            core_requirement_list=str(req),
            export_evidence_acceptance=str(export),
            adapter_overlay=str(overlay),
        ))

    assert overlay.read_bytes() == original


def test_export_evidence_acceptance_refuses_foreign_files(
    inputs, tmp_path
):
    req = _requirement_list(tmp_path)
    core = _accept_list_core(tmp_path, "accepted")
    export = tmp_path / "promotable"
    export.mkdir()
    foreign = export / "evidence.json"
    foreign.write_text("ANOTHER_PROCESS_EVIDENCE", encoding="utf-8")
    # A name the export does not own is a declaration error, never
    # something to delete.
    with pytest.raises(ValueError, match="did not write"):
        run_schedule(args_for(
            inputs,
            core=str(core),
            core_requirement_list=str(req),
            export_evidence_acceptance=str(export),
        ))
    assert foreign.read_text() == "ANOTHER_PROCESS_EVIDENCE"


@pytest.mark.skipif(
    not hasattr(os, "mkfifo"), reason="requires FIFO support"
)
def test_export_evidence_acceptance_refuses_a_named_pipe(
    inputs, tmp_path
):
    req = _requirement_list(tmp_path)
    core = _accept_list_core(tmp_path, "accepted")
    export = tmp_path / "promotable"
    export.mkdir()
    os.mkfifo(export / "acceptance.json")
    (export / "requirement-list.json").write_text("x")
    (export / "evidence.json").write_text("x")
    # Opening a writer-less FIFO would hang — the sweep must refuse it
    # as foreign content without reading.
    with pytest.raises(ValueError, match="did not write"):
        run_schedule(args_for(
            inputs,
            core=str(core),
            core_requirement_list=str(req),
            export_evidence_acceptance=str(export),
        ))


def test_export_evidence_acceptance_refuses_core_collision(
    inputs, tmp_path
):
    req = _requirement_list(tmp_path)
    core = _accept_list_core(tmp_path, "accepted")
    export = tmp_path / "promotable"
    export.mkdir()
    os.link(core, export / "evidence.json")
    with pytest.raises(
        ValueError, match="must not overwrite a declared input"
    ):
        run_schedule(args_for(
            inputs,
            core=str(core),
            core_requirement_list=str(req),
            export_evidence_acceptance=str(export),
        ))
    assert (export / "evidence.json").exists()


MM_CLAMP = (
    "atom clamp_nonnegative(x: i64) -> i64\n"
    "requires: true;\n"
    "ensures: (x < 0 => result == 0) && (x >= 0 => result == x);\n"
    "body: { if x < 0 { 0 } else { x } };\n"
)


def test_exported_triple_passes_the_real_claim_gate(
    inputs, capsys, tmp_path, mumei_bin
):
    """End-to-end with the real binary: the exported triple satisfies
    `mumei claims --require-evidence-acceptance`."""
    import shlex

    core_argv = shlex.split(mumei_bin)
    if len(core_argv) != 1:
        pytest.skip("mumei_bin resolves to a compound command")
    mumei = core_argv[0]
    # --core requires an absolute path; a PATH-resolved name (which can
    # itself be relative, e.g. './bin/mumei') must be made absolute
    # before the schedule or the claims subprocess declares it.
    import shutil

    resolved = shutil.which(mumei)
    if resolved is None:
        pytest.skip("mumei binary is not executable")
    mumei = os.path.abspath(resolved)
    core_path = mumei
    mm = tmp_path / "ev.mm"
    mm.write_text(MM_CLAMP)
    verify = subprocess.run(
        [mumei, "evidence", "verify-source", str(mm), "--json"],
        capture_output=True,
    )
    assert verify.returncode == 0, verify.stderr.decode()
    record_path = tmp_path / "record.json"
    record_path.write_bytes(verify.stdout)
    record = json.loads(verify.stdout)
    req = tmp_path / "requirements.json"
    req.write_text(json.dumps({
        "schema_version": "mumei.evidence-requirement-list/v1",
        "requirements": [{
            "schema_version": "mumei.evidence-requirement/v1",
            "subject_sha256": record["subject"]["sha256"],
            "obligation_id": record["obligation_id"],
            "semantics": {
                "profile": record["semantics"]["profile"],
                "integer_model": record["semantics"]["integer_model"],
                "target_triple": record["semantics"]["target_triple"],
            },
            "minimum_assurance": "unbounded_proof",
            "correspondence_status": ["validated", "assumed"],
            "excluded_assumptions": [],
        }],
    }))
    # The selected attempt emits the evidence record as its output, so
    # Core accepts it and the promotable triple is exported.
    argv_map = tmp_path / "argv-real.json"
    argv_map.write_text(json.dumps({
        "alpha": [ATTEMPT_PY, "-c", "import sys; sys.exit(3)"],
        "beta": [
            ATTEMPT_PY, "-c",
            "import sys; sys.stdout.buffer.write("
            "open(sys.argv[1], 'rb').read())",
            str(record_path),
        ],
    }))
    adapters_path = Path(inputs["adapters"])
    adapters = json.loads(adapters_path.read_text(encoding="utf-8"))
    adapters[1]["required_permissions"] = ["filesystem.read"]
    adapters_path.write_text(json.dumps(adapters), encoding="utf-8")
    export = tmp_path / "promotable"
    args = args_for(
        dict(inputs, argv_map=str(argv_map)),
        core=core_path,
        core_requirement_list=str(req),
        export_evidence_acceptance=str(export),
    )
    assert main_schedule(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["evidence_check"]["outcome"] == "accepted"
    claims = subprocess.run(
        [
            mumei, "claims", str(mm),
            "--require-evidence-acceptance",
            str(export / "requirement-list.json"),
            str(export / "evidence.json"),
            str(export / "acceptance.json"),
        ],
        capture_output=True,
        cwd=tmp_path,
    )
    assert claims.returncode == 0, claims.stderr.decode()


def test_export_promotable_pins_the_requirement_list(tmp_path):
    from agent.attempt_schedule import _export_promotable

    req = _requirement_list(tmp_path)
    descriptor = {"requirement_list_fingerprint": "0" * 64}
    with pytest.raises(ValueError, match="changed since the check ran"):
        _export_promotable(
            str(tmp_path / "out"),
            str(req),
            b"evidence",
            descriptor,
            b"{}",
        )


def test_core_requirement_list_flag_contract(inputs, tmp_path):
    core = _accept_list_core(tmp_path, "accepted")
    req = _requirement_list(tmp_path)
    single = _requirement(tmp_path)
    # Conflicts with --core-requirement.
    with pytest.raises(ValueError, match="--core-requirement-list"):
        run_schedule(args_for(
            inputs,
            core=str(core),
            core_requirement=str(single),
            core_requirement_list=str(req),
        ))
    # Requires --core.
    with pytest.raises(ValueError, match="--core-requirement-list"):
        run_schedule(args_for(inputs, core_requirement_list=str(req)))
    # Needs an absolute existing path.
    for bad in ("relative/req.json", str(tmp_path / "missing.json")):
        with pytest.raises(ValueError, match="--core-requirement-list"):
            run_schedule(args_for(
                inputs, core=str(core), core_requirement_list=bad
            ))


def test_export_evidence_acceptance_flag_contract(inputs, tmp_path):
    core = _accept_list_core(tmp_path, "accepted")
    req = _requirement_list(tmp_path)
    export = tmp_path / "promotable"
    # Requires --core-requirement-list.
    with pytest.raises(ValueError, match="--export-evidence-acceptance"):
        run_schedule(args_for(
            inputs,
            core=str(core),
            export_evidence_acceptance=str(export),
        ))
    # Requires an absolute path.
    with pytest.raises(ValueError, match="--export-evidence-acceptance"):
        run_schedule(args_for(
            inputs,
            core=str(core),
            core_requirement_list=str(req),
            export_evidence_acceptance="relative/export",
        ))


def _artifact_argv_map(path):
    code = (
        "import os,sys;"
        "data=sys.stdin.buffer.read();"
        "fd=int(sys.argv[-1]);"
        "os.write(fd,b'proof-bytes');"
        "print('evidence');"
        f"sys.exit(0 if data == {SOURCE!r} else 3)"
    )
    path.write_text(json.dumps({
        "alpha": {
            "argv": [ATTEMPT_PY, "-c", code],
            "stdin": "source",
            "artifact_stream": "fd-append-argv/v1",
        },
        "beta": [ATTEMPT_PY, "-c", "import sys; sys.exit(0)"],
    }), encoding="utf-8")
    return str(path)


def test_export_artifact_capture_writes_selected_capture_bundle(
    inputs, capsys, tmp_path
):
    argv_map = _artifact_argv_map(tmp_path / "argv_artifact.json")
    capture = tmp_path / "capture"
    args = args_for(
        {**inputs, "argv_map": argv_map},
        export_artifact_capture=str(capture),
    )

    assert main_schedule(args) == 0
    out = capsys.readouterr().out
    doc = json.loads(out)
    assert doc["outcome"] == "selected"
    assert doc["selected_adapter_id"] == "alpha"
    assert doc["attempts"][0]["exit_code"] == 0
    assert "artifact_capture" not in doc["attempts"][0]
    assert "proof-bytes" not in out
    assert SOURCE.decode("utf-8") not in out

    assert sorted(os.listdir(capture)) == [
        "artifact.bin",
        "capture-manifest.json",
        "evidence.json",
        "source.mm",
    ]
    assert (capture / "artifact.bin").read_bytes() == b"proof-bytes"
    assert (capture / "evidence.json").read_bytes() == b"evidence\n"
    assert (capture / "source.mm").read_bytes() == SOURCE
    manifest = json.loads((capture / "capture-manifest.json").read_text())
    assert manifest["schema_version"] == "mumei.artifact-capture/v1"
    assert manifest["transport"] == "fd-append-argv/v1"
    assert manifest["artifact"]["sha256"] == hashlib.sha256(
        b"proof-bytes"
    ).hexdigest()
    assert manifest["artifact"]["complete"] is True
    assert manifest["artifact"]["oversized"] is False
    assert manifest["stdout"]["complete"] is True
    assert manifest["source"]["sha256"] == hashlib.sha256(SOURCE).hexdigest()


def test_export_artifact_capture_requires_artifact_adapter(
    inputs, capsys, tmp_path
):
    capture = tmp_path / "capture"
    args = args_for(inputs, export_artifact_capture=str(capture))

    with pytest.raises(SystemExit):
        main_schedule(args)
    err = capsys.readouterr().err
    assert err.startswith("verify-schedule:")
    assert "argv-map artifact_stream declaration" in err
    assert "FAKE_PRIVATE" not in err


def test_export_artifact_capture_flag_contract(inputs, tmp_path):
    capture = tmp_path / "capture"
    with pytest.raises(ValueError, match="--export-artifact-capture"):
        run_schedule(args_for(
            inputs,
            export_artifact_capture="relative/capture",
        ))
    with pytest.raises(ValueError, match="requires a distinct directory"):
        core = _accept_list_core(tmp_path, "accepted")
        req = _requirement_list(tmp_path)
        run_schedule(args_for(
            {
                **inputs,
                "argv_map": _artifact_argv_map(tmp_path / "argv_distinct.json"),
            },
            core=str(core),
            core_requirement_list=str(req),
            export_evidence_acceptance=str(capture),
            export_artifact_capture=str(capture),
        ))


def test_export_artifact_capture_refuses_declared_collisions(inputs, tmp_path):
    capture = tmp_path / "capture"
    with pytest.raises(ValueError, match="--output must not overwrite"):
        run_schedule(args_for(
            {
                **inputs,
                "argv_map": _artifact_argv_map(tmp_path / "argv_output.json"),
            },
            export_artifact_capture=str(capture),
            output=str(capture / "artifact.bin"),
        ))

    capture.mkdir()
    os.link(inputs["source"], capture / "source.mm")
    with pytest.raises(ValueError, match="must not overwrite a declared input"):
        run_schedule(args_for(
            {
                **inputs,
                "argv_map": _artifact_argv_map(tmp_path / "argv_input.json"),
            },
            export_artifact_capture=str(capture),
        ))
    assert os.path.exists(capture / "source.mm")


def test_export_artifact_capture_refuses_history_log_collision(inputs, capsys, tmp_path):
    capture = tmp_path / "capture"
    history = capture / "capture-manifest.json"
    args = args_for(
        {
            **inputs,
            "argv_map": _artifact_argv_map(tmp_path / "argv_history.json"),
        },
        export_artifact_capture=str(capture),
        history_log=str(history),
    )

    with pytest.raises(SystemExit):
        main_schedule(args)
    err = capsys.readouterr().err
    assert "--history-log must not overwrite" in err


def test_export_artifact_capture_fails_when_fallback_without_stream_is_selected(
    inputs, capsys, tmp_path
):
    alpha_code = (
        "import os,sys;"
        "sys.stdin.buffer.read();"
        "os.write(int(sys.argv[-1]),b'proof-bytes');"
        "sys.exit(3)"
    )
    argv_map = tmp_path / "argv_fallback_artifact.json"
    argv_map.write_text(json.dumps({
        "alpha": {
            "argv": [ATTEMPT_PY, "-c", alpha_code],
            "stdin": "source",
            "artifact_stream": "fd-append-argv/v1",
        },
        "beta": [ATTEMPT_PY, "-c", "import sys; sys.exit(0)"],
    }), encoding="utf-8")
    capture = tmp_path / "capture"
    args = args_for(
        {**inputs, "argv_map": str(argv_map)},
        export_artifact_capture=str(capture),
    )

    with pytest.raises(SystemExit):
        main_schedule(args)
    err = capsys.readouterr().err
    assert "selected artifact stream" in err
    assert not (capture / "artifact.bin").exists()
