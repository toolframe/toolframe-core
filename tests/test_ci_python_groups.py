"""Exercise grouped pytest with real collection, execution and JUnit hooks."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from ci.python_groups import (
    GROUPS,
    POSTGRES_SKIPS,
    check_group,
    group_for,
    junit_nodeid,
)

POSTGRES = "tests/test_core_state.py::test_journal_contract_and_restart[postgresql]"


def run_pytest(root, output, group=None, *args):
    output.mkdir()
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "scripts.ci.pytest_nodes",
            f"--rootdir={root}",
            *(("--ci-group", group) if group else ()),
            f"--junitxml={output / 'pytest.xml'}",
            *args,
        ],
        cwd=root,
        env={
            **os.environ,
            "PYTEST_ADDOPTS": "",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTHONPATH": str(ROOT),
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(scope="module")
def groups(tmp_path_factory):
    root = tmp_path_factory.mktemp("group-tests")
    tests = root / "tests"
    tests.mkdir()
    for module in ("test_mcp_auth", "test_auth", "test_automatic"):
        (tests / f"{module}.py").write_text(
            "import pytest\n"
            "@pytest.mark.parametrize('value', ['[a::b]', 'x/y'])\n"
            "def test_same_name(value): assert value\n"
        )
    (tests / "test_core_state.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('db', ['sqlite', 'postgresql'])\n"
        "def test_journal_contract_and_restart(db):\n"
        f"    if db == 'postgresql': pytest.skip({POSTGRES_SKIPS[POSTGRES]!r})\n"
    )
    for group in GROUPS:
        result = run_pytest(root, root / group, group)
        assert result.returncode == 0, result.stdout + result.stderr
    return root


def test_grouped_pytest_records_all_items_and_only_the_expected_executions(groups):
    covered = set()
    for group in GROUPS:
        collected, executed, skipped, suite = check_group(groups / group, group)
        assert len(collected) == 8
        assert executed == {node for node in collected if group_for(node) == group}
        assert {junit_nodeid(case) for case in suite.findall("testcase")} == executed
        assert not covered.intersection(executed)
        covered.update(executed)
        assert skipped == ({POSTGRES} if group == "distribution" else set())
    assert covered == collected
    assert group_for("tests/new/test_future.py::test_x") == "distribution"


def test_ungrouped_plugin_labels_every_postgres_case(tmp_path):
    (tmp_path / "test_example.py").write_text("def test_example(): pass\n")
    output = tmp_path / "report"
    result = run_pytest(tmp_path, output)
    assert result.returncode == 0, result.stdout + result.stderr
    case = ET.parse(output / "pytest.xml").find(".//testcase")
    assert junit_nodeid(case) == "test_example.py::test_example"
    assert not (output / "nodes.json").exists()


@pytest.mark.parametrize(
    "source,args",
    [
        ("def test_missing(): assert False", []),
        ("def test_missing(): pytest.skip('unexpected')", []),
        ("def test_missing(): pass", ["-k", "test_present"]),
        ("pytest.skip('unavailable module', allow_module_level=True)", []),
        ("@pytest.mark.xfail\ndef test_missing(): assert False", []),
    ],
)
def test_failed_or_omitted_tests_leave_diagnostics_and_never_pass(
    tmp_path, source, args
):
    (tmp_path / "test_cases.py").write_text("def test_present(): pass\n")
    (tmp_path / "test_missing.py").write_text(f"import pytest\n{source}\n")
    output = tmp_path / "report"
    run_pytest(tmp_path, output, "distribution", *args)
    assert (output / "nodes.json").is_file()
    assert (output / "pytest.xml").is_file()
    with pytest.raises(ValueError):
        check_group(output, "distribution")


@pytest.mark.parametrize(
    "change",
    [
        "duplicate-collection",
        "duplicate-execution",
        "missing-execution",
        "wrong-group",
        "missing-call",
        "failed-teardown",
        "unknown-phase",
        "missing-junit",
        "duplicate-junit",
        "no-node",
        "wrong-node",
        "bad-skip",
        "failure",
        "error",
        "invalid-totals",
        "invalid-xml",
    ],
)
def test_each_group_rejects_inconsistent_evidence(groups, tmp_path, change):
    output = tmp_path / "evidence"
    shutil.copytree(groups / "distribution", output)
    record = json.loads((output / "nodes.json").read_text())
    node = record["executed"][0]
    xml = ET.parse(output / "pytest.xml")
    suite = xml.getroot()[0]
    case = suite[0]
    if change == "duplicate-collection":
        record["collected"].append(node)
    elif change == "duplicate-execution":
        record["executed"].append(node)
    elif change == "missing-execution":
        record["executed"].pop()
    elif change == "wrong-group":
        record["executed"][0] = "tests/test_auth.py::test_another"
    elif change == "missing-call":
        record["phases"][node].pop(1)
    elif change == "failed-teardown":
        record["phases"][node][-1] = "teardown:failed"
    elif change == "unknown-phase":
        record["phases"]["unassigned"] = ["call:passed"]
    elif change == "missing-junit":
        suite.remove(case)
    elif change == "duplicate-junit":
        suite.append(case)
    elif change == "no-node":
        case.remove(case.find("properties"))
    elif change == "wrong-node":
        case.find("properties/property").set("value", "test_another.py::test_same_name")
    elif change == "bad-skip":
        suite.find(".//skipped").set("message", "new reason")
    elif change in ("failure", "error"):
        ET.SubElement(case, change)
    elif change == "invalid-totals":
        suite.set("tests", "0")
    (output / "nodes.json").write_text(json.dumps(record))
    xml.write(output / "pytest.xml")
    if change == "invalid-xml":
        (output / "pytest.xml").write_text("<invalid")
    with pytest.raises(ValueError):
        check_group(output, "distribution")


@pytest.mark.parametrize("group", [None, *GROUPS])
def test_only_distribution_or_full_validation_installs_and_smokes_the_wheel(
    group, tmp_path, monkeypatch
):
    from ci import validate

    core = tmp_path / "core"
    core.mkdir()
    (core / "pyproject.toml").write_text('[project]\nversion = "1.0"')
    for name in (
        "core-dist/core.whl",
        "core-dist/core.tar.gz",
        "validation-wheels/toolframe_sdk-1.whl",
        "validation-wheels/fastapi_cordis-1.whl",
    ):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.touch()
    commands = []
    checked = []
    monkeypatch.setattr(
        validate, "install_validation_environment", lambda *args: "python"
    )
    monkeypatch.setattr(validate, "run", lambda *args, **kwargs: commands.append(args))
    monkeypatch.setattr(validate, "verify_licenses", lambda *args: None)
    monkeypatch.setattr(
        validate, "check_group", lambda path, name: checked.append(name)
    )
    validate.python_checks(tmp_path, core, tmp_path / "results", {}, group=group)
    assert checked == ([group] if group else [])
    (pytest_command,) = [cmd for cmd in commands if "pytest" in cmd]
    if group:
        assert pytest_command[pytest_command.index("--ci-group") + 1] == group
    else:
        assert pytest_command[:4] == ("uv", "run", "--no-sync", "pytest")
    for prefix in (
        ("uv", "run", "--no-sync", "ruff"),
        ("python", "-I", "scripts/check-authoring-catalog.py"),
        ("uv", "tool", "run", "--python", validate.PYTHON, "--from", "twine==7.0.0"),
        ("uv", "pip", "install"),
        (tmp_path / "installed-wheel/bin/python", "-I", "-m", "toolframe_core.cli"),
    ):
        assert sum(cmd[: len(prefix)] == prefix for cmd in commands) == (
            group in (None, "distribution")
        )
