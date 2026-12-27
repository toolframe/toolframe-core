"""Keep macOS acceptance distinct from the full Python run and bound to its inputs."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "check_macos", Path(__file__).resolve().parents[1] / "scripts/ci/check-macos.py"
)
driver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(driver)
checks = driver.macos_checks
INPUTS = {"commit": "a" * 40, "core_sha256": "b" * 64, "selection_sha256": "c" * 64}


def report():
    return {
        "checks": "macos",
        "passed": True,
        "platform": "Darwin",
        "architecture": "arm64",
        "macos_version": "15.0",
        "python": checks.PYTHON,
        "core_dirty": False,
        "core_commit": INPUTS["commit"],
        "core_sha256": INPUTS["core_sha256"],
        "selection_sha256": INPUTS["selection_sha256"],
        "nodeids": list(checks.MACOS_NODEIDS),
    }


@pytest.mark.parametrize(
    "field,value",
    [
        ("passed", 1),
        ("checks", "python"),
        ("platform", "Linux"),
        ("architecture", "x86_64"),
        ("macos_version", "11.7.10"),
        ("macos_version", "unknown"),
        ("python", "3.14.0"),
        ("core_dirty", 0),
        ("core_commit", "d" * 40),
        ("core_sha256", "d" * 64),
        ("selection_sha256", "d" * 64),
        ("nodeids", None),
        ("nodeids", [{}]),
        ("nodeids", list(checks.MACOS_NODEIDS[:-1])),
        ("nodeids", [*checks.MACOS_NODEIDS[:-1], checks.MACOS_NODEIDS[0]]),
        ("nodeids", [*checks.MACOS_NODEIDS, "tests/test_extra.py::test_extra"]),
    ],
)
def test_sealing_rejects_invalid_macos_evidence(field, value):
    valid = report()
    checks.check_macos_report(valid, **INPUTS)
    with pytest.raises(ValueError):
        checks.check_macos_report({**valid, field: value}, **INPUTS)


def test_arm_runner_cannot_use_an_intel_python(tmp_path, monkeypatch):
    monkeypatch.setattr(
        driver.validate, "install_validation_environment", lambda *a: "python"
    )
    monkeypatch.setattr(
        driver.validate, "capture", lambda *a, **kw: f"Darwin x86_64 {checks.PYTHON}"
    )
    with pytest.raises(ValueError, match="installed macOS runtime"):
        driver.run_checks(tmp_path, tmp_path, {})


@pytest.mark.parametrize("outcome", ["passed", "skipped", "failed"])
def test_macos_gate_requires_execution_and_preserves_launcher_evidence(
    tmp_path, monkeypatch, outcome
):
    workspace = sys.modules["verification_workspace"]
    monkeypatch.setattr(workspace, "ROOT", tmp_path)
    monkeypatch.setattr(workspace, "idle", lambda path: True)
    monkeypatch.setattr(driver.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(driver.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(driver.platform, "mac_ver", lambda: ("15.0", (), ""))
    monkeypatch.setattr(driver.platform, "python_version", lambda: checks.PYTHON)
    monkeypatch.setattr(checks, "MACOS_NODEIDS", ("tests/test_probe.py::test_native",))
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("TOOLFRAME_TEST_WHEELHOUSE", "unrelated")
    output = tmp_path / "launcher-dist/macos.json"
    output.parent.mkdir()
    output.write_text(json.dumps(report()))
    launcher = output.with_name("acceptance.json")
    launcher.write_bytes(b"existing launcher evidence")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check-macos.py",
            "--selection",
            "selected",
            "--core-dist",
            "candidate",
            "--output",
            str(output),
        ],
    )

    def prepare(root, core, args, env):
        assert args.selection == Path("selected")
        assert args.core_dist == Path("candidate")
        assert "TOOLFRAME_TEST_WHEELHOUSE" not in env
        assert Path(env["UV_CACHE_DIR"]).parent == root
        (core / "pytest.ini").write_text("[pytest]\n")
        tests = core / "tests"
        tests.mkdir()
        body = {
            "passed": "pass",
            "skipped": "pytest.skip()",
            "failed": "pytest.fail()",
        }[outcome]
        (tests / "test_probe.py").write_text(
            f"import pytest\n\ndef test_native():\n    {body}\n\ndef test_unrelated():\n    pytest.fail()\n"
        )
        return {key: INPUTS[key] for key in ("core_sha256", "selection_sha256")}

    def capture(*command, cwd):
        if command[0] == sys.executable:
            return f"Darwin arm64 {checks.PYTHON}"
        return {"rev-parse": INPUTS["commit"], "status": "", "--version": "uv 0.13.7"}[
            command[1]
        ]

    def install(core, root, env):
        assert env["UV_PYTHON"] == checks.PYTHON
        return sys.executable

    monkeypatch.setattr(driver.validate, "prepare_inputs", prepare)
    monkeypatch.setattr(driver.validate, "capture", capture)
    monkeypatch.setattr(driver.validate, "install_validation_environment", install)
    if outcome == "passed":
        driver.main()
        checks.check_macos_report(json.loads(output.read_text()), **INPUTS)
    else:
        error = ValueError if outcome == "skipped" else subprocess.CalledProcessError
        with pytest.raises(error):
            driver.main()
        assert json.loads(output.read_text())["passed"] is False
    assert launcher.read_bytes() == b"existing launcher evidence"
