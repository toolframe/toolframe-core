"""Run CI in a new workspace; never build or sync the source sibling checkouts."""

import argparse
import hashlib
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ci.python_groups import GROUPS, check_group
from ci.selection import file_hash, prepare_sources, resolve_directory, verify_directory
from verification_workspace import create_workspace, managed_verification

CORE = Path(__file__).resolve().parents[2]
PYTHON = "3.14.7"


def run(*command, cwd, env):
    command = list(map(str, command))
    print(f"+ ({cwd}) {shlex.join(command)}", flush=True)
    subprocess.run(command, cwd=cwd, env=env, check=True)


def capture(*command, cwd):
    return subprocess.check_output(command, cwd=cwd, text=True).strip()


def snapshot_core(destination):
    # Include current tracked edits and new CI files, but no ignored build/cache files.
    names = (
        subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=CORE,
        )
        .decode()
        .split("\0")
    )
    for name in filter(None, names):
        source = CORE / name
        if source.is_file():
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)


def core_distributions(core, directory, env, supplied=None):
    version = tomllib.loads((core / "pyproject.toml").read_text())["project"]["version"]
    source = supplied or directory
    if supplied is None:
        run("uv", "build", "--no-sources", "--out-dir", source, cwd=core, env=env)
    wheel = f"toolframe_core-{version}-py3-none-any.whl"
    sdist = f"toolframe_core-{version}.tar.gz"
    if {p.name for p in source.iterdir() if p.name != ".gitignore"} != {wheel, sdist}:
        raise ValueError(
            f"Expected the wheel and source distribution for Core {version}"
        )
    if source != directory:
        directory.mkdir(parents=True)
        for filename in (wheel, sdist):
            shutil.copy2(source / filename, directory / filename)
    verify_licenses(core, directory)
    return directory / wheel


def selection_wheels(selection, wheels, core_wheel):
    wheels.mkdir(parents=True)
    for wheel in [*sorted((selection / "wheels").glob("*.whl")), core_wheel]:
        shutil.copy2(wheel, wheels / wheel.name)


def verify_installed_wheels(python, wheels, root, env):
    check = """
import importlib.metadata as metadata, json, pathlib, sys
for filename in sys.argv[1:]:
    wheel = pathlib.Path(filename)
    name, version, *_ = wheel.name.split("-")
    dist = metadata.distribution(name)
    origin = json.loads(dist.read_text("direct_url.json"))
    assert dist.version == version and pathlib.Path.from_uri(origin["url"]).samefile(wheel)
"""
    run(python, "-I", "-c", check, *wheels, cwd=root, env=env)


def install_validation_environment(core, root, env, *, postgres=False):
    # Preserve the third-party development lock. The project and its published
    # first-party inputs below are supplied as exact, verified wheel files.
    requirements = root / "locked-requirements.txt"
    run(
        "uv",
        "export",
        "--locked",
        "--no-emit-local",
        "--group",
        "dev",
        *(("--extra", "postgres") if postgres else ()),
        "--output-file",
        requirements,
        cwd=core,
        env=env,
    )
    python = core / ".venv/bin/python"
    run("uv", "venv", "--python", PYTHON, python.parents[1], cwd=core, env=env)
    selected = root / "validation-wheels"
    names = ["toolframe_core", "toolframe_sdk", "fastapi_cordis"]
    if postgres:
        names.append("toolframe_sql_postgres")
    wheels = [next(selected.glob(name + "-*.whl")) for name in names]
    run(
        "uv",
        "pip",
        "install",
        "--python",
        python,
        "--no-sources",
        "--requirements",
        requirements,
        *wheels,
        cwd=core,
        env=env,
    )
    run("uv", "pip", "check", "--python", python, cwd=core, env=env)
    verify_installed_wheels(python, wheels, root, env)
    return python


def verify_licenses(core, distribution):
    project = tomllib.loads((core / "pyproject.toml").read_text())["project"]
    wheel = next(distribution.glob("*.whl"))
    with zipfile.ZipFile(wheel) as bundle:
        for name in project["license-files"]:
            member = f"toolframe_core-{project['version']}.dist-info/licenses/{name}"
            assert bundle.read(member) == (core / name).read_bytes(), member
        assert not any("/evals/" in name for name in bundle.namelist())
    with tarfile.open(next(distribution.glob("*.tar.gz"))) as bundle:
        for name in project["license-files"]:
            member = f"toolframe_core-{project['version']}/{name}"
            assert bundle.extractfile(member).read() == (core / name).read_bytes(), (
                member
            )


def python_checks(root, core, output, env, *, skip_lint=False, group=None):
    python = install_validation_environment(core, root, env)
    distribution_checks = group in (None, "distribution")
    if distribution_checks and not skip_lint:
        run(
            "uv",
            "run",
            "--no-sync",
            "ruff",
            "check",
            "src",
            "tests",
            "scripts/build-launcher.py",
            "scripts/verify-release.py",
            "scripts/verify-skill.py",
            "scripts/verify-scaffold.py",
            "scripts/verification_workspace.py",
            "scripts/check-authoring-catalog.py",
            "scripts/check_branch_name.py",
            "scripts/ci",
            cwd=core,
            env=env,
        )
    pytest = (
        ("python", "-m", "pytest", "-p", "scripts.ci.pytest_nodes", "--ci-group", group)
        if group
        else ("pytest",)
    )
    run(
        "uv",
        "run",
        "--no-sync",
        *pytest,
        "-q",
        f"--junitxml={output / 'pytest.xml'}",
        cwd=core,
        env=env,
    )
    if group:
        check_group(output, group)
    if not distribution_checks:
        return
    distribution = output / "python-dist"
    shutil.copytree(
        root / "core-dist", distribution, ignore=shutil.ignore_patterns(".gitignore")
    )
    run(
        python,
        "-I",
        "scripts/check-authoring-catalog.py",
        "--wheelhouse",
        root / "validation-wheels",
        cwd=core,
        env=env,
    )
    run(
        "uv",
        "tool",
        "run",
        "--python",
        PYTHON,
        "--from",
        "twine==7.0.0",
        "twine",
        "check",
        "--strict",
        *sorted(distribution.glob("*.whl")),
        *sorted(distribution.glob("*.tar.gz")),
        cwd=core,
        env=env,
    )
    verify_licenses(core, distribution)
    installed = root / "installed-wheel"
    run("uv", "venv", "--python", PYTHON, installed, cwd=root, env=env)
    python = installed / "bin/python"
    wheels = [
        *distribution.glob("*.whl"),
        next((root / "validation-wheels").glob("toolframe_sdk-*.whl")),
        next((root / "validation-wheels").glob("fastapi_cordis-*.whl")),
    ]
    run("uv", "pip", "install", "--python", python, *wheels, cwd=root, env=env)
    verify_installed_wheels(python, wheels, root, env)
    run("uv", "pip", "check", "--python", python, cwd=root, env=env)
    version = tomllib.loads((core / "pyproject.toml").read_text())["project"]["version"]
    smoke = """
import importlib.metadata as metadata
import importlib.util
import json
import sys
from pathlib import Path
import fastapi_cordis
import toolframe_core
import toolframe_sdk
from toolframe_core.api import create_app
from toolframe_core.host import Host
assert metadata.version('toolframe-core') == sys.argv[1]
assert Path(toolframe_core.__file__).is_relative_to(Path(sys.prefix))
assert importlib.util.find_spec('opentelemetry') is None
print(json.dumps({'version': metadata.version('toolframe-core'),
                  'installed_module': toolframe_core.__file__,
                  'python': sys.version, 'runtime_imports': 'passed'}))
"""
    run(python, "-I", "-c", smoke, version, cwd=root, env=env)
    run(python, "-I", "-m", "toolframe_core.cli", "--help", cwd=root, env=env)


def launcher_checks(root, core, output, target, env):
    run("cargo", "fmt", "--check", cwd=core, env=env)
    run("cargo", "test", "--locked", cwd=core, env=env)
    wheels = root / "validation-wheels"
    if target == "x86_64-apple-darwin":
        run("rustup", "target", "add", target, cwd=core, env=env)
        run(
            sys.executable,
            "scripts/ci/intel_companion.py",
            "fetch",
            "--out-dir",
            wheels,
            cwd=core,
            env=env,
        )
    for action in ("prepare", "build", "finish"):
        run(
            sys.executable,
            "scripts/build-launcher.py",
            action,
            "--target",
            target,
            "--output",
            output / "launcher",
            "--native-wheelhouse",
            wheels,
            cwd=core,
            env=env,
        )
    architecture = target.split("-", 1)[0]
    operating_system = "macos" if "apple-darwin" in target else "linux"
    libc = "none" if operating_system == "macos" else "gnu"
    python = f"cpython-{PYTHON}-{operating_system}-{architecture}-{libc}"
    if operating_system == "macos" and architecture == "aarch64":
        architecture = "arm64"
    elif operating_system == "macos" and platform.machine() == "arm64":
        architecture += "-rosetta"
    run(
        sys.executable,
        "scripts/ci/check-launcher-wheel.py",
        "--output",
        output / "launcher",
        "--wheelhouse",
        wheels,
        "--index",
        root / "index",
        "--python",
        python,
        "--architecture",
        architecture,
        cwd=core,
        env=env,
    )


def postgres_checks(root, core, output, env):
    if not os.environ.get("TOOLFRAME_CORE_TEST_ADMIN_DSN"):
        raise RuntimeError(
            "PostgreSQL validation requires TOOLFRAME_CORE_TEST_ADMIN_DSN"
        )
    install_validation_environment(core, root, env, postgres=True)
    env = {
        **env,
        "PYTEST_ADDOPTS": "-p scripts.ci.pytest_nodes",
        "TOOLFRAME_CORE_TEST_ADMIN_DSN": os.environ["TOOLFRAME_CORE_TEST_ADMIN_DSN"],
        **{
            key: os.environ[key]
            for key in ("TOOLFRAME_POSTGRES_PG_DUMP", "TOOLFRAME_POSTGRES_PG_RESTORE")
            if key in os.environ
        },
    }
    run(
        "uv",
        "run",
        "--no-sync",
        "python",
        "scripts/ci/check-postgres.py",
        "--junitxml",
        output / "pytest.xml",
        cwd=core,
        env=env,
    )


def prepare_inputs(root, core, args, env):
    selection = args.selection.resolve() if args.selection else root / "selection"
    if not args.selection:
        resolve_directory(selection)
    packages = verify_directory(selection)["packages"]
    snapshot_core(core)
    prepare_sources(selection, root / "workspace")
    wheel = core_distributions(core, root / "core-dist", env, args.core_dist)
    wheels = root / "validation-wheels"
    selection_wheels(selection, wheels, wheel)
    index = root / "index"
    run(
        sys.executable,
        CORE / "scripts/ci/selection_index.py",
        selection,
        index,
        "--core-wheel",
        wheel,
        cwd=core,
        env=env,
    )
    env.update(
        TOOLFRAME_TEST_WHEELHOUSE=str(wheels),
        TOOLFRAME_CI_SOURCES=str(root / "workspace"),
        TOOLFRAME_CI_SELECTION=str(selection),
        UV_INDEX=index.as_uri(),
        UV_INDEX_STRATEGY="first-index",
    )
    return {
        "dependencies": packages,
        "selection_sha256": file_hash(selection / "selection.json"),
        "core_sha256": file_hash(wheel),
        "core_sdist_sha256": file_hash(next(wheel.parent.glob("*.tar.gz"))),
    }


@managed_verification
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--checks", choices=("python", "launcher", "postgres"), required=True
    )
    parser.add_argument(
        "--group", choices=GROUPS, help="Run one Python group against shared inputs"
    )
    parser.add_argument(
        "--skip-lint",
        action="store_true",
        help="Use the caller's successful Ruff gate for Python validation",
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="A new evidence directory"
    )
    parser.add_argument(
        "--selection", type=Path, help="Verified dependency selection directory"
    )
    parser.add_argument(
        "--core-dist", type=Path, help="Core wheel and sdist built for this revision"
    )
    parser.add_argument(
        "--target",
        choices=(
            "aarch64-apple-darwin",
            "x86_64-apple-darwin",
            "aarch64-unknown-linux-gnu",
            "x86_64-unknown-linux-gnu",
        ),
    )
    args = parser.parse_args()
    if args.group and (
        args.checks != "python" or not args.selection or not args.core_dist
    ):
        parser.error("--group requires --checks python, --selection and --core-dist")
    if sys.version_info[:3] != (3, 14, 7):
        parser.error("Run this script with Python 3.14.7")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    root = create_workspace("toolframe-core-ci-", evidence=output / "validation.json")
    core = root / "workspace/toolframe-core"
    core.mkdir(parents=True)
    (output / "workspace.txt").write_text(f"{root}\n")
    print(f"Fresh workspace: {root}; evidence: {output}", flush=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("TFDEV_", "TOOLFRAME_", "UV_"))
        and key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "CARGO_BUILD_TARGET"}
    }
    env.update(
        UV_CACHE_DIR=str(root / "uv-cache"),
        UV_PYTHON_INSTALL_DIR=str(root / "python"),
        UV_TOOL_DIR=str(root / "uv-tools"),
        CARGO_TARGET_DIR=str(root / "cargo-target"),
        CARGO_BUILD_JOBS="2",
    )
    uv = capture("uv", "--version", cwd=CORE)
    if not uv.startswith("uv 0.12.8 "):
        parser.error(f"Use uv 0.12.8 for CI parity; found {uv}")
    evidence = {
        "core_commit": capture("git", "rev-parse", "HEAD", cwd=CORE),
        "core_dirty": bool(capture("git", "status", "--porcelain", cwd=CORE)),
        "workspace": str(root),
        "uv": uv,
        "python": sys.version,
        "platform": platform.platform(),
        "checks": args.checks,
        "passed": False,
    }
    evidence_file = output / "validation.json"
    if args.group:
        evidence["group"] = args.group
    evidence_file.write_text(json.dumps(evidence, indent=2) + "\n")
    evidence.update(prepare_inputs(root, core, args, env))
    evidence_file.write_text(json.dumps(evidence, indent=2) + "\n")
    if args.group:
        python_checks(
            root, core, output, env, skip_lint=args.skip_lint, group=args.group
        )
    elif args.checks == "python":
        python_checks(root, core, output, env, skip_lint=args.skip_lint)
    elif args.checks == "postgres":
        postgres_checks(root, core, output, env)
    else:
        target = args.target or (
            ("aarch64" if platform.machine() in ("arm64", "aarch64") else "x86_64")
            + ("-apple-darwin" if sys.platform == "darwin" else "-unknown-linux-gnu")
        )
        evidence["target"] = target
        launcher_checks(root, core, output, target, env)
    evidence["passed"] = True
    evidence["artifacts"] = {
        str(path.relative_to(output)): hashlib.sha256(path.read_bytes()).hexdigest()
        for folder in ("python-dist", "launcher")
        for path in (output / folder).rglob("*")
        if path.is_file()
    }
    evidence_file.write_text(json.dumps(evidence, indent=2) + "\n")
    print(f"Validation passed: {evidence_file}", flush=True)


if __name__ == "__main__":
    main()
