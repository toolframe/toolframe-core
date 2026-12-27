"""Exercise Darwin process and filesystem behavior with the installed Core candidate."""

import argparse
import os
import platform
import sys
from pathlib import Path
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ci import macos_checks, validate
from verification_workspace import create_workspace, managed_verification, write


def passed_nodeids(report):
    nodes = []
    for case in ElementTree.parse(report).iter("testcase"):
        directory, module, *classes = case.attrib["classname"].split(".")
        node = "::".join((f"{directory}/{module}.py", *classes, case.attrib["name"]))
        for outcome in ("skipped", "error", "failure"):
            if case.find(outcome) is not None:
                raise ValueError(f"macOS check reported {outcome}: {node}")
        nodes.append(node)
    macos_checks.check_nodeids(nodes)
    return sorted(nodes)


def run_checks(root, core, env):
    # A fresh uv directory can otherwise download a newer Python for export alone.
    python = validate.install_validation_environment(
        core, root, {**env, "UV_PYTHON": validate.PYTHON}
    )
    runtime = validate.capture(
        python,
        "-I",
        "-c",
        "import platform; print(platform.system(), platform.machine(), platform.python_version())",
        cwd=core,
    )
    if runtime != f"Darwin arm64 {validate.PYTHON}":
        raise ValueError(f"Unexpected installed macOS runtime: {runtime}")
    report = root / "macos.xml"
    validate.run(
        python,
        "-I",
        "-m",
        "pytest",
        "-q",
        "--tb=short",
        f"--junitxml={report}",
        *macos_checks.MACOS_NODEIDS,
        cwd=core,
        env=env,
    )
    return passed_nodeids(report)


@managed_verification
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--core-dist", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.absolute()
    root = create_workspace("toolframe-macos-", evidence=output)
    evidence = {
        "checks": "macos",
        "passed": False,
        "platform": platform.system(),
        "architecture": platform.machine(),
        "python": platform.python_version(),
        "macos_version": platform.mac_ver()[0],
    }
    write(output, evidence)
    macos_checks.check_macos_runtime(evidence)

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("TFDEV_", "TOOLFRAME_", "UV_"))
        and key
        not in {
            "PYTHONPATH",
            "PYTHONHOME",
            "VIRTUAL_ENV",
            "PYTEST_ADDOPTS",
            "PYTEST_PLUGINS",
        }
    }
    env.update(
        TMPDIR=str(root),
        UV_CACHE_DIR=str(root / "uv-cache"),
        UV_PYTHON_INSTALL_DIR=str(root / "python"),
        UV_TOOL_DIR=str(root / "uv-tools"),
    )
    core = root / "workspace/toolframe-core"
    core.mkdir(parents=True)
    evidence.update(
        core_commit=validate.capture("git", "rev-parse", "HEAD", cwd=validate.CORE),
        core_dirty=bool(
            validate.capture("git", "status", "--porcelain", cwd=validate.CORE)
        ),
        uv=validate.capture("uv", "--version", cwd=validate.CORE),
    )
    inputs = validate.prepare_inputs(root, core, args, env)
    evidence.update(
        core_sha256=inputs["core_sha256"],
        selection_sha256=inputs["selection_sha256"],
    )
    write(output, evidence)
    evidence["nodeids"] = run_checks(root, core, env)
    evidence["passed"] = True
    write(output, evidence)
    print(f"macOS validation passed: {output}", flush=True)


if __name__ == "__main__":
    main()
