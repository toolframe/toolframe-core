"""Promotion must preserve tested bytes and reject untrusted or stale evidence."""

import hashlib
import importlib.util
import io
import itertools
import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "ci_artifacts", ROOT / "scripts/ci/artifacts.py"
)
artifacts = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(artifacts)
REPOSITORY = "toolframe/toolframe-core"
IDENTITY = {"tree": "a" * 40, "version": "1.2.3"}
PR_SOURCE = {
    "repository": REPOSITORY,
    "run_id": 101,
    "run_attempt": 1,
    "event": "pull_request",
    "ref": "refs/pull/7/merge",
    "commit": "b" * 40,
    "head_sha": "c" * 40,
    "base_sha": "e" * 40,
    "pull_request": 7,
}
MAIN_SOURCE = {
    **PR_SOURCE,
    "run_id": 102,
    "event": "push",
    "ref": "refs/heads/main",
    "commit": "d" * 40,
    "head_sha": "d" * 40,
    "base_sha": None,
    "pull_request": None,
}
RELEASE_SOURCE = {
    **MAIN_SOURCE,
    "run_id": 103,
    "event": "workflow_dispatch",
    "ref": "refs/tags/v1.2.3",
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(value, dict):
        value = json.dumps(value).encode()
    path.write_bytes(value)


def python_reports(directory, selection, packages):
    inputs = directory.parent / "inputs"
    candidate = inputs / "candidate-python-dist"
    shutil.copytree(selection, inputs / "dependency-selection")
    shutil.copytree(directory / "python-dist", candidate)
    shared = {
        "passed": True,
        "core_commit": PR_SOURCE["commit"],
        "core_dirty": False,
        "selection_sha256": artifacts.selection_hash(selection),
        "core_sha256": digest(b"toolframe_core-1.2.3-py3-none-any.whl"),
        "core_sdist_sha256": digest(b"toolframe_core-1.2.3.tar.gz"),
        "dependencies": packages,
    }
    deferred = "tests/test_core_state.py::test_journal_contract_and_restart[postgresql]"
    nodes = {
        "mcp": ["tests/test_mcp_auth.py::test_login"],
        "host": ["tests/test_auth.py::test_login"],
        "distribution": [
            deferred,
            "tests/test_core_state.py::test_journal_contract_and_restart[sqlite]",
            "tests/test_process.py::test_integration",
            "tests/test_storage_bindings.py::test_integration",
            "tests/test_mixed_storage.py::test_integration",
        ],
    }
    for group, selected in nodes.items():
        path = inputs / f"python-group-{group}"
        files = (
            {
                f"python-dist/{file.name}": digest(file.read_bytes())
                for file in candidate.iterdir()
            }
            if group == "distribution"
            else {}
        )
        write(
            path / "validation.json",
            {**shared, "checks": "python", "group": group, "artifacts": files},
        )
        write(path / "workspace.txt", group.encode())
        phases = {
            node: ["setup:skipped", "teardown:passed"]
            if node == deferred
            else ["setup:passed", "call:passed", "teardown:passed"]
            for node in selected
        }
        write(
            path / "nodes.json",
            {
                "group": group,
                "exitstatus": 0,
                "collection_errors": [],
                "collected": list(itertools.chain.from_iterable(nodes.values())),
                "executed": selected,
                "phases": phases,
            },
        )
        xml = ET.Element("testsuites")
        suite = ET.SubElement(
            xml,
            "testsuite",
            tests=str(len(selected)),
            errors="0",
            failures="0",
            skipped="0",
            time="2.500",
        )
        for node in selected:
            case = ET.SubElement(suite, "testcase", name=node.split("::")[1])
            ET.SubElement(
                ET.SubElement(case, "properties"), "property", name="nodeid", value=node
            )
        if deferred in selected:
            write(
                directory / "postgres-validation/validation.json",
                {**shared, "checks": "postgres"},
            )
            write(directory / "postgres-validation/pytest.xml", ET.tostring(xml))
            suite.set("skipped", "1")
            ET.SubElement(
                suite[selected.index(deferred)],
                "skipped",
                type="pytest.skip",
                message="Set TOOLFRAME_CORE_TEST_ADMIN_DSN for PostgreSQL integration",
            )
        write(path / "pytest.xml", ET.tostring(xml))
    artifacts.merge_python(
        inputs,
        directory / "python-validation",
        IDENTITY["version"],
        PR_SOURCE["commit"],
    )


@pytest.fixture
def bundle(tmp_path):
    directory = tmp_path / "bundle"
    selection = directory / "dependency-selection"
    template = io.BytesIO()
    with zipfile.ZipFile(template, "w") as archive:
        archive.writestr(
            "toolframe_demo_entry_register/templates/entry-register.toml",
            '[plugins.entry-register]\nsource="pypi:toolframe-demo-entry-register>=0.4.2"\nenabled=true\n'
            '[plugins.sql-sqlite]\nsource="pypi:toolframe-sql-sqlite>=0.4.1"\nenabled=true\n'
            '[plugins.web]\nsource="pypi:toolframe-web>=0.1"\n',
        )
    packages, wheels, installed = {}, {}, {}
    for name, version, content in (
        ("toolframe-sdk", "0.4.1", b"selected sdk wheel"),
        ("fastapi-cordis", "0.2.2", b"selected cordis wheel"),
        ("toolframe-demo-entry-register", "0.4.2", template.getvalue()),
        ("toolframe-sql-sqlite", "0.4.2", b"selected sqlite wheel"),
        ("toolframe-web", "0.1.1", b"optional web wheel"),
    ):
        package = packages[name] = {"version": version}
        stem = f"{name.replace('-', '_')}-{version}"
        for kind, suffix, data in (
            ("wheel", "-py3-none-any.whl", content),
            ("sdist", ".tar.gz", b"source: " + name.encode()),
        ):
            filename = stem + suffix
            write(selection / (kind + "s") / filename, data)
            package[kind] = {
                "filename": filename,
                "sha256": digest(data),
                "url": "https://files.pythonhosted.org/" + filename,
            }
        wheels[package["wheel"]["filename"]] = digest(content)
        if name != "toolframe-web":
            installed[name] = digest(content)
    write(selection / "selection.json", {"schema": 1, "packages": packages})
    write(
        selection / "constraints.txt",
        "".join(
            f"{name}=={packages[name]['version']}\n" for name in sorted(packages)
        ).encode(),
    )
    core_wheel = "toolframe_core-1.2.3-py3-none-any.whl"
    wheels[core_wheel] = installed["toolframe-core"] = digest(core_wheel.encode())
    plugins = {
        "entry-register": "toolframe-demo-entry-register",
        "sql-sqlite": "toolframe-sql-sqlite",
    }
    selection_sha256 = artifacts.selection_hash(selection)
    for filename in (
        "toolframe_core-1.2.3-py3-none-any.whl",
        "toolframe_core-1.2.3.tar.gz",
    ):
        write(directory / "python-dist" / filename, filename.encode())
    python_reports(directory, selection, packages)
    old_worker = {
        "id": digest(b"old environment"),
        "pylock_sha256": digest(b"old lockfile"),
        "sdk_version": "0.4.1",
        "sdk_wheel_sha256": digest(b"old SDK"),
    }
    for target, tag in artifacts.TARGETS.items():
        wheel = f"toolframe-1.2.3-py3-none-{tag}.whl"
        write(directory / f"launcher-wheel-{target}" / wheel, target.encode())
        release = directory / f"launcher-release-{target}"
        archive = f"toolframe-1.2.3-{target}.tar.gz"
        write(release / archive, target.encode())
        companions = []
        sums = f"{digest(target.encode())}  {archive}\n"
        if target == "x86_64-apple-darwin":
            filename = "cryptography-1.0-cp314-abi3-macosx_12_0_x86_64.whl"
            write(release / filename, b"companion wheel")
            companions.append(
                {
                    "filename": filename,
                    "sha256": digest(b"companion wheel"),
                    "url": f"https://github.com/toolframe/toolframe-core/releases/download/v1.2.3/{filename}",
                }
            )
            sums += f"{digest(b'companion wheel')}  {filename}\n"
        write(
            release / f"manifest-{target}.json",
            {
                "target": target,
                "version": "1.2.3",
                "wheel": wheel,
                "wheel_sha256": digest(target.encode()),
                "binary_sha256": digest(target.encode()),
                "companions": companions,
            },
        )
        write(
            release / f"SHA256SUMS-{target}.txt",
            sums.encode(),
        )
        for name in ("acceptance.json", "skill.json", "retained.json"):
            write(
                directory / f"launcher-evidence-{target}" / name,
                {
                    "binary_sha256": digest(target.encode()),
                    "passed": True,
                    "wheel_sha256": wheels,
                    "selection_sha256": selection_sha256,
                    "installed_wheel_sha256": installed,
                    "installed_plugins": plugins,
                    "original_environment": old_worker,
                    "retained_environment": old_worker,
                },
            )
    write(
        directory / "launcher-evidence-aarch64-apple-darwin/macos.json",
        {
            "checks": "macos",
            "platform": "Darwin",
            "architecture": "arm64",
            "macos_version": "15.0",
            "python": artifacts.macos_checks.PYTHON,
            "passed": True,
            "core_commit": PR_SOURCE["commit"],
            "core_dirty": False,
            "core_sha256": wheels[core_wheel],
            "selection_sha256": selection_sha256,
            "nodeids": list(artifacts.macos_checks.MACOS_NODEIDS),
        },
    )
    artifacts.seal(directory, PR_SOURCE, IDENTITY)
    return directory


def run(source, **overrides):
    return {
        "id": source["run_id"],
        "run_attempt": source["run_attempt"],
        "repository": {"full_name": REPOSITORY},
        "head_repository": {"full_name": REPOSITORY},
        "head_sha": source["head_sha"],
        "head_branch": "main"
        if source["ref"] == "refs/heads/main"
        else "chore/example",
        "event": source["event"],
        "path": ".github/workflows/ci.yml",
        "status": "completed",
        "conclusion": "success",
        "run_started_at": "2026-10-15T00:00:00Z",
        **overrides,
    }


class GitHubFixture:
    repository = REPOSITORY

    def __init__(self, bundle, source=PR_SOURCE):
        self.bundle = bundle
        self.source = source
        self.run = run(source)
        self.extra_runs = []
        self.pr = {
            "number": 7,
            "merged": True,
            "merge_commit_sha": MAIN_SOURCE["commit"],
            "base": {"ref": "main"},
            "head": {"sha": PR_SOURCE["head_sha"], "repo": {"full_name": REPOSITORY}},
        }
        self.artifact = {
            "id": 201,
            "name": artifacts.ARTIFACT,
            "expired": False,
            "digest": "sha256:fixture",
        }
        self.commit = {
            "tree": {"sha": IDENTITY["tree"]},
            "parents": [{"sha": PR_SOURCE["base_sha"]}, {"sha": PR_SOURCE["head_sha"]}],
        }
        self.downloads = 0

    def runs(self, sha):
        return [
            item for item in [self.run, *self.extra_runs] if item["head_sha"] == sha
        ]

    def get(self, endpoint):
        if endpoint.startswith("commits/"):
            return [self.pr]
        if endpoint == "pulls/7":
            return self.pr
        if endpoint.startswith("actions/runs/") and "/artifacts?" in endpoint:
            return {"artifacts": [self.artifact]}
        if endpoint == f"actions/runs/{self.run['id']}":
            return self.run
        if endpoint.startswith("git/commits/"):
            return self.commit
        raise AssertionError(endpoint)

    def download(self, artifact, destination):
        self.downloads += 1
        with zipfile.ZipFile(destination, "w") as archive:
            for path in self.bundle.rglob("*"):
                if path.is_file():
                    archive.write(path, path.relative_to(self.bundle).as_posix())


def test_pr_main_release_preserves_every_tested_byte(bundle, tmp_path):
    original = artifacts.verify(bundle, IDENTITY)
    main = tmp_path / "main"
    assert artifacts.reuse(
        GitHubFixture(bundle),
        "main",
        main,
        MAIN_SOURCE,
        IDENTITY,
        bundle / "dependency-selection",
    )
    promoted = artifacts.verify(main, IDENTITY)
    assert promoted["files"] == original["files"]
    assert promoted["producer"] == MAIN_SOURCE
    assert promoted["origins"][0]["producer"] == PR_SOURCE
    release = tmp_path / "release"
    assert artifacts.reuse(
        GitHubFixture(main, MAIN_SOURCE), "release", release, RELEASE_SOURCE, IDENTITY
    )
    published = artifacts.verify(release, IDENTITY)
    assert published["files"] == original["files"]
    assert [item["producer"]["run_id"] for item in published["origins"]] == [101, 102]
    for kind, count in (("core", 2), ("wheel", 4), ("release", 13)):
        output = tmp_path / f"export-{kind}"
        artifacts.export(release, output, kind, None, IDENTITY, RELEASE_SOURCE)
        assert len(list(output.iterdir())) == count
        for file in output.iterdir():
            assert (
                file.read_bytes()
                == next(path for path in bundle.rglob(file.name)).read_bytes()
            )
    # Container publication consumes only its architecture from the same bundle.
    target = "aarch64-unknown-linux-gnu"
    output = tmp_path / "container"
    artifacts.export(release, output, "release", target, IDENTITY, RELEASE_SOURCE)
    assert len(list(output.iterdir())) == 3
    assert (output / f"toolframe-1.2.3-{target}.tar.gz").exists()


def test_python_summary_preserves_each_exact_case_and_combines_suite_totals(bundle):
    root = bundle / "python-validation"
    summary = artifacts.read_json(root / "validation.json")
    xml = ET.parse(root / "pytest.xml").getroot()
    assert xml.attrib == {
        "tests": "7",
        "skipped": "1",
        "failures": "0",
        "errors": "0",
        "time": "7.500",
    }
    assert summary["tests"] == 7
    assert len(summary["skipped"]) == 1
    postgres = ET.parse(bundle / "postgres-validation/pytest.xml")
    assert summary["postgres_nodes"] == sorted(
        artifacts.junit_nodeid(case) for case in postgres.findall(".//testcase")
    )
    assert set(summary["groups"]) == set(artifacts.GROUPS)
    for suite, group in zip(xml, artifacts.GROUPS, strict=True):
        raw = root / f"python-group-{group}"
        assert suite.get("name") == f"pytest-{group}"
        case = ET.parse(raw / "pytest.xml").find(".//testcase")
        assert ET.tostring(suite.find("testcase")) == ET.tostring(case)
        assert summary["groups"][group]["sha256"] == {
            file.name: digest(file.read_bytes()) for file in raw.iterdir()
        }


@pytest.mark.parametrize(
    "change",
    [
        "missing-group",
        "extra-group",
        "missing-report",
        "missing-xml",
        "missing-nodes",
        "collection",
        "overlap",
        "failed",
        "wrong-group",
        "dirty",
        "head",
        "selection",
        "dependencies",
        "wheel",
        "sdist",
        "package-checks",
        "candidate-wheel",
        "candidate-sdist",
        "candidate-selection",
    ],
)
def test_inconsistent_matrix_cannot_produce_a_python_summary(bundle, tmp_path, change):
    inputs = tmp_path / "inputs"
    group = inputs / "python-group-host"
    package = inputs / "python-group-distribution"
    if change == "missing-group":
        shutil.rmtree(group)
    elif change == "extra-group":
        shutil.copytree(group, inputs / "python-group-extra")
    elif change.startswith("missing-"):
        filename = {
            "missing-report": "validation.json",
            "missing-xml": "pytest.xml",
            "missing-nodes": "nodes.json",
        }[change]
        (group / filename).unlink()
    elif change in ("collection", "overlap"):
        path = group / "nodes.json"
        data = artifacts.read_json(path)
        if change == "collection":
            data["collected"].append("tests/test_omitted.py::test_new")
        else:
            data["executed"].append(data["collected"][0])
        write(path, data)
    elif change.startswith("candidate-"):
        if change == "candidate-selection":
            path = inputs / "dependency-selection/selection.json"
            path.write_text(path.read_text() + "\n")
        else:
            pattern = "*.whl" if change == "candidate-wheel" else "*.tar.gz"
            next((inputs / "candidate-python-dist").glob(pattern)).write_bytes(b"other")
    else:
        path = (package if change == "package-checks" else group) / "validation.json"
        data = artifacts.read_json(path)
        key, value = {
            "failed": ("passed", False),
            "wrong-group": ("group", "mcp"),
            "dirty": ("core_dirty", True),
            "head": ("core_commit", MAIN_SOURCE["commit"]),
            "selection": ("selection_sha256", digest(b"other")),
            "dependencies": ("dependencies", {}),
            "wheel": ("core_sha256", digest(b"other")),
            "sdist": ("core_sdist_sha256", digest(b"other")),
            "package-checks": ("artifacts", {}),
        }[change]
        data[key] = value
        write(path, data)
    output = tmp_path / "merged"
    with pytest.raises((ValueError, OSError)):
        artifacts.merge_python(inputs, output, IDENTITY["version"], PR_SOURCE["commit"])
    assert not output.exists()


@pytest.mark.parametrize(
    "change",
    [
        "summary",
        "junit",
        "omitted",
        "group",
        "sdist",
        "postgres-node",
        "postgres-sdist",
    ],
)
def test_seal_and_verify_recompute_python_evidence_even_with_updated_hashes(
    bundle, change
):
    root = bundle / "python-validation"
    if change == "summary":
        path = root / "validation.json"
        write(path, {**artifacts.read_json(path), "tests": 0})
    elif change == "junit":
        (root / "pytest.xml").write_text("<testsuites/>")
    elif change == "omitted":
        (root / "python-group-host/nodes.json").unlink()
    elif change == "group":
        path = root / "python-group-host/validation.json"
        write(path, {**artifacts.read_json(path), "core_commit": MAIN_SOURCE["commit"]})
    elif change == "sdist":
        next((bundle / "python-dist").glob("*.tar.gz")).write_bytes(b"other")
    elif change == "postgres-node":
        path = bundle / "postgres-validation/pytest.xml"
        xml = ET.parse(path)
        xml.find(".//property").set("value", "tests/test_other.py::test_other")
        xml.write(path)
    else:
        path = bundle / "postgres-validation/validation.json"
        write(
            path, {**artifacts.read_json(path), "core_sdist_sha256": digest(b"other")}
        )
    with pytest.raises((ValueError, OSError)):
        artifacts.seal(bundle, PR_SOURCE, IDENTITY)
    path = bundle / artifacts.MANIFEST
    write(path, {**artifacts.read_json(path), "files": artifacts.inventory(bundle)})
    with pytest.raises((ValueError, OSError)):
        artifacts.verify(bundle, IDENTITY)


@pytest.mark.parametrize(
    "change",
    [
        "missing-nondeferred",
        "deferred-only",
        "extra",
        "duplicate",
        "replacement",
        "tests",
        "failures",
        "errors",
        "skipped",
        "missing-total",
        "extra-suite",
        "root-total",
        "nested-case",
        "failure",
        "error",
        "skip",
    ],
)
def test_postgres_report_requires_the_entire_selection_and_correct_totals(
    bundle, tmp_path, change
):
    path = bundle / "postgres-validation/pytest.xml"
    xml = ET.parse(path)
    suite = xml.getroot()[0]
    if change == "missing-nondeferred":
        suite.remove(suite[2])
    elif change == "deferred-only":
        del suite[1:]
    elif change == "duplicate":
        suite.append(suite[2])
    elif change in ("extra", "replacement"):
        if change == "extra":
            suite.append(ET.fromstring(ET.tostring(suite[2])))
        suite[-1].find(".//property").set("value", "tests/test_process.py::test_other")
    elif change == "extra-suite":
        ET.SubElement(xml.getroot(), "testsuite", tests="0")
    elif change == "root-total":
        xml.getroot().set("tests", "0")
    elif change == "nested-case":
        ET.SubElement(suite[0], "testcase", name="unexpected")
    elif change in ("failure", "error", "skip"):
        ET.SubElement(suite[2], "skipped" if change == "skip" else change)
    suite.set("tests", str(len(suite)))
    if change in ("tests", "failures", "errors", "skipped"):
        suite.set(change, "1")
    elif change == "missing-total":
        del suite.attrib["errors"]
    xml.write(path)

    # Rehash the corrupt report so verification must check its contents too.
    manifest = bundle / artifacts.MANIFEST
    write(
        manifest,
        {**artifacts.read_json(manifest), "files": artifacts.inventory(bundle)},
    )
    with pytest.raises(ValueError, match="PostgreSQL"):
        artifacts.seal(bundle, PR_SOURCE, IDENTITY)
    with pytest.raises(ValueError, match="PostgreSQL"):
        artifacts.verify(bundle, IDENTITY)
    with pytest.raises(ValueError, match="PostgreSQL"):
        artifacts.reuse(
            GitHubFixture(bundle),
            "main",
            tmp_path / "main",
            MAIN_SOURCE,
            IDENTITY,
            bundle / "dependency-selection",
        )
    assert not (tmp_path / "main").exists()


def test_python_skips_must_be_in_the_postgres_selection(bundle, tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "POSTGRES_TEST_FILES", ("tests/test_process.py",))
    with pytest.raises(ValueError, match="outside the PostgreSQL selection"):
        artifacts.merge_python(
            tmp_path / "inputs",
            tmp_path / "merged",
            IDENTITY["version"],
            PR_SOURCE["commit"],
        )


def test_new_pypi_release_prevents_main_reuse(bundle, tmp_path):
    selection = tmp_path / "today"
    write(selection / "selection.json", {"wheel": digest(b"new selected wheel")})
    assert not artifacts.reuse(
        GitHubFixture(bundle),
        "main",
        tmp_path / "out",
        MAIN_SOURCE,
        IDENTITY,
        selection,
    )
    assert not (tmp_path / "out").exists()


def test_forced_release_rebuild_uses_the_verified_main_selection(bundle, tmp_path):
    main = tmp_path / "main"
    assert artifacts.reuse(
        GitHubFixture(bundle),
        "main",
        main,
        MAIN_SOURCE,
        IDENTITY,
        bundle / "dependency-selection",
    )
    frozen = tmp_path / "frozen"
    assert artifacts.reuse(
        GitHubFixture(main, MAIN_SOURCE),
        "release",
        tmp_path / "candidate",
        RELEASE_SOURCE,
        IDENTITY,
        freeze_to=frozen,
    )
    assert artifacts.inventory(frozen) == artifacts.inventory(
        main / "dependency-selection"
    )
    assert not (tmp_path / "candidate").exists()


def test_release_retry_reuses_its_first_selection_before_looking_at_main(
    tmp_path, monkeypatch
):
    receipt = tmp_path / "first-attempt"
    write(receipt / "selection.json", {"sha256": digest(b"original candidate")})
    api = GitHubFixture(receipt)
    api.artifact["name"] = "release-selection"
    source = {**RELEASE_SOURCE, "run_attempt": 2}
    frozen = tmp_path / "frozen"
    assert artifacts.restore_release_receipt(api, source, frozen / "selection.json")
    assert (frozen / "selection.json").read_bytes() == (
        receipt / "selection.json"
    ).read_bytes()
    monkeypatch.setattr(artifacts, "identity", lambda: IDENTITY)
    monkeypatch.setattr(artifacts, "producer", lambda: source)
    monkeypatch.setattr(
        artifacts,
        "reuse",
        lambda *args: pytest.fail("A later main run would change the freeze"),
    )
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "artifacts.py",
            "resolve",
            "--stage",
            "release",
            "--output",
            str(tmp_path / "candidate"),
            "--frozen-selection",
            str(frozen),
        ],
    )
    artifacts.main()
    assert (tmp_path / "output").read_text() == "reused=false\n"
    assert not (tmp_path / "candidate").exists()


def test_release_retry_without_a_receipt_distinguishes_unstarted_and_lost_snapshots(
    tmp_path,
):
    api = GitHubFixture(tmp_path)
    api.artifact["name"] = "quality"
    output = tmp_path / "frozen.json"
    assert not artifacts.restore_release_receipt(api, RELEASE_SOURCE, output)
    assert not output.exists()
    api.artifact["name"] = artifacts.ARTIFACT
    with pytest.raises(ValueError, match="missing"):
        artifacts.restore_release_receipt(api, RELEASE_SOURCE, output)
    api.artifact.update(name="release-selection", expired=True)
    with pytest.raises(ValueError, match="unavailable"):
        artifacts.restore_release_receipt(api, RELEASE_SOURCE, output)


def test_launcher_runs_macos_checks_on_the_native_arm_candidate():
    workflow = yaml.safe_load((ROOT / ".github/workflows/launcher.yml").read_text())
    steps = workflow["jobs"]["launcher"]["steps"]
    (check,) = [s for s in steps if "check-macos.py" in s.get("run", "")]
    assert check["if"] == "matrix.target == 'aarch64-apple-darwin'"
    assert not check.get("continue-on-error")
    assert check["run"].split() == [
        "python",
        "scripts/ci/check-macos.py",
        "--selection",
        "build/dependency-selection",
        "--core-dist",
        "build/core-dist",
        "--output",
        "build/launcher-dist/macos.json",
    ]
    evidence = next(
        s
        for s in steps
        if s.get("with", {}).get("name", "").startswith("launcher-evidence-")
    )
    assert steps.index(check) < steps.index(evidence)
    assert "build/launcher-dist/*.json" in evidence["with"]["path"]


@pytest.mark.parametrize("change", ["missing", "incomplete", "different_commit"])
def test_macos_proof_is_required_for_sealing_and_reuse(bundle, change):
    path = bundle / "launcher-evidence-aarch64-apple-darwin/macos.json"
    evidence = json.loads(path.read_text())
    if change == "missing":
        path.unlink()
    else:
        if change == "different_commit":
            evidence["core_commit"] = MAIN_SOURCE["commit"]
        else:
            evidence["nodeids"].pop()
        write(path, evidence)
    with pytest.raises(ValueError, match="macOS"):
        artifacts.seal(bundle, PR_SOURCE, IDENTITY)
    # A self-consistent file inventory alone must never authorize promotion.
    manifest = json.loads((bundle / "candidate.json").read_text())
    manifest["files"] = artifacts.inventory(bundle)
    write(bundle / "candidate.json", manifest)
    with pytest.raises(ValueError, match="macOS"):
        artifacts.verify(bundle, IDENTITY)


@pytest.mark.parametrize("job", ["python", "postgres", *artifacts.TARGETS])
def test_seal_rejects_jobs_that_used_different_dependency_inputs(bundle, job):
    if job in ("python", "postgres"):
        path = bundle / f"{job}-validation/validation.json"
        report = json.loads(path.read_text())
        report["selection_sha256"] = digest(b"different selection")
    else:
        path = bundle / f"launcher-evidence-{job}/acceptance.json"
        report = json.loads(path.read_text())
        report["wheel_sha256"] = {}
    write(path, report)
    with pytest.raises(ValueError, match="different dependency"):
        artifacts.seal(bundle, PR_SOURCE, IDENTITY)


@pytest.mark.parametrize("change", ["source", "constraints", "extra", "wheel"])
def test_seal_rejects_incomplete_or_changed_dependency_files(bundle, change):
    selection = bundle / "dependency-selection"
    if change == "source":
        next((selection / "sdists").glob("*.tar.gz")).unlink()
    elif change == "constraints":
        (selection / "constraints.txt").write_text("toolframe-sdk==9.0\n")
    elif change == "extra":
        (selection / "sdists/stale.tar.gz").write_bytes(b"unexpected")
    else:
        next((selection / "wheels").glob("*.whl")).write_bytes(b"altered")
    with pytest.raises((OSError, ValueError)):
        artifacts.seal(bundle, PR_SOURCE, IDENTITY)


@pytest.mark.parametrize(
    "change", ["absent", "wrong_sdk", "missing_plugin", "unselected", "wrong_manifest"]
)
def test_seal_requires_evidence_for_each_active_native_distribution(bundle, change):
    path = bundle / "launcher-evidence-aarch64-apple-darwin/acceptance.json"
    report = json.loads(path.read_text())
    if change == "absent":
        del report["installed_wheel_sha256"]
    elif change == "wrong_sdk":
        report["installed_wheel_sha256"]["toolframe-sdk"] = digest(b"unused SDK")
    elif change == "missing_plugin":
        del report["installed_wheel_sha256"]["toolframe-sql-sqlite"]
    elif change == "unselected":
        report["installed_plugins"]["sql-sqlite"] = "toolframe-web"
    else:
        report["selection_sha256"] = digest(b"another manifest")
    write(path, report)
    with pytest.raises(ValueError, match="installed different"):
        artifacts.seal(bundle, PR_SOURCE, IDENTITY)


@pytest.mark.parametrize("change", ["missing", "different", "empty"])
def test_seal_requires_the_original_worker_lock_on_each_platform(bundle, change):
    path = bundle / "launcher-evidence-x86_64-apple-darwin/retained.json"
    report = json.loads(path.read_text())
    if change == "missing":
        del report["original_environment"]
    elif change == "different":
        report["retained_environment"]["pylock_sha256"] = digest(b"new lockfile")
    else:
        report.update(original_environment={}, retained_environment={})
    write(path, report)
    with pytest.raises(ValueError, match="retained worker"):
        artifacts.seal(bundle, PR_SOURCE, IDENTITY)


@pytest.mark.parametrize(
    "field,value",
    [("tree", "f" * 40), ("version", "1.2.4")],
)
def test_changed_inputs_cannot_reuse(bundle, tmp_path, field, value):
    with pytest.raises(ValueError, match="source tree or version"):
        artifacts.reuse(
            GitHubFixture(bundle),
            "main",
            tmp_path / "out",
            MAIN_SOURCE,
            {**IDENTITY, field: value},
            bundle / "dependency-selection",
        )
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("change", ["tamper", "missing", "extra", "symlink"])
def test_file_integrity_cannot_be_bypassed(bundle, change):
    file = bundle / "python-dist/toolframe_core-1.2.3-py3-none-any.whl"
    if change == "tamper":
        file.write_bytes(b"different wheel")
    elif change == "missing":
        file.unlink()
    elif change == "extra":
        (bundle / "python-dist/extra.whl").write_bytes(b"unexpected")
    else:
        file.unlink()
        file.symlink_to(bundle / artifacts.MANIFEST)
    with pytest.raises(ValueError, match="hashes|symbolic links"):
        artifacts.verify(bundle, IDENTITY)


@pytest.mark.parametrize(
    "change",
    [
        "python",
        "postgres",
        "postgres_report_missing",
        "postgres_report_skipped",
        "native",
        "wheel",
        "checksums",
        "target",
        "evidence",
        "retained_missing",
        "retained_failed",
        "stale",
        "dirty",
    ],
)
def test_sealing_requires_all_successful_platforms(bundle, change):
    target = "x86_64-apple-darwin"
    if change in ("python", "postgres"):
        write(
            bundle / f"{change}-validation/validation.json",
            {"passed": False, "checks": change},
        )
    elif change == "postgres_report_missing":
        (bundle / "postgres-validation/pytest.xml").unlink()
    elif change == "postgres_report_skipped":
        write(
            bundle / "postgres-validation/pytest.xml",
            b'<testsuite><testcase name="integration"><skipped/></testcase></testsuite>',
        )
    elif change == "native":
        shutil.rmtree(bundle / f"launcher-release-{target}")
    elif change == "wheel":
        next((bundle / f"launcher-wheel-{target}").iterdir()).write_bytes(b"different")
    elif change == "checksums":
        (bundle / f"launcher-release-{target}/SHA256SUMS-{target}.txt").write_text("")
    elif change == "target":
        path = bundle / f"launcher-release-{target}/manifest-{target}.json"
        data = json.loads(path.read_text())
        data["target"] = "aarch64-apple-darwin"
        write(path, data)
    elif change in ("stale", "dirty"):
        path = bundle / "python-validation/validation.json"
        data = json.loads(path.read_text())
        data["core_commit" if change == "stale" else "core_dirty"] = (
            "f" * 40 if change == "stale" else True
        )
        write(path, data)
    elif change == "retained_missing":
        (bundle / f"launcher-evidence-{target}/retained.json").unlink()
    elif change == "retained_failed":
        write(
            bundle / f"launcher-evidence-{target}/retained.json",
            {"binary_sha256": digest(target.encode()), "passed": False},
        )
    else:
        write(bundle / f"launcher-evidence-{target}/skill.json", {"passed": False})
    with pytest.raises(ValueError):
        artifacts.seal(bundle, PR_SOURCE, IDENTITY)


@pytest.mark.parametrize(
    "condition",
    [
        "failed",
        "cancelled",
        "running",
        "expired",
        "fork",
        "unmerged",
        "wrong_merge",
        "wrong_workflow",
        "wrong_base",
    ],
)
def test_ineligible_sources_fall_back_without_downloading(bundle, tmp_path, condition):
    api = GitHubFixture(bundle)
    if condition == "failed":
        api.run["conclusion"] = "failure"
    elif condition == "cancelled":
        api.run["conclusion"] = "cancelled"
    elif condition == "running":
        api.run["status"] = "in_progress"
    elif condition == "expired":
        api.artifact["expired"] = True
    elif condition == "fork":
        api.pr["head"]["repo"]["full_name"] = "outsider/toolframe-core"
    elif condition == "unmerged":
        api.pr["merged"] = False
    elif condition == "wrong_merge":
        api.pr["merge_commit_sha"] = "f" * 40
    elif condition == "wrong_workflow":
        api.run["path"] = ".github/workflows/other.yml"
    else:
        api.pr["base"]["ref"] = "other"
    assert not artifacts.reuse(
        api,
        "main",
        tmp_path / "out",
        MAIN_SOURCE,
        IDENTITY,
        bundle / "dependency-selection",
    )
    assert api.downloads == 0


def test_newer_failure_cannot_be_hidden_by_old_green_pr(bundle, tmp_path):
    api = GitHubFixture(bundle)
    api.extra_runs.append(
        run(
            PR_SOURCE,
            id=110,
            conclusion="failure",
            run_started_at="2026-10-15T01:00:00Z",
        )
    )
    assert not artifacts.reuse(
        api,
        "main",
        tmp_path / "out",
        MAIN_SOURCE,
        IDENTITY,
        bundle / "dependency-selection",
    )
    assert api.downloads == 0


def test_failed_main_cannot_fall_back_to_green_pr(bundle, tmp_path):
    api = GitHubFixture(bundle)
    api.extra_runs.append(run(MAIN_SOURCE, id=110, conclusion="failure"))
    assert not artifacts.reuse(
        api,
        "main",
        tmp_path / "out",
        MAIN_SOURCE,
        IDENTITY,
        bundle / "dependency-selection",
    )
    assert api.downloads == 0


def test_rerun_started_during_download_invalidates_prior_success(
    bundle, tmp_path, monkeypatch
):
    api = GitHubFixture(bundle)
    download = api.download

    def rerun(artifact, destination):
        download(artifact, destination)
        api.run.update(status="in_progress", conclusion=None, run_attempt=2)

    monkeypatch.setattr(api, "download", rerun)
    with pytest.raises(ValueError, match="changed during download"):
        artifacts.reuse(
            api,
            "main",
            tmp_path / "out",
            MAIN_SOURCE,
            IDENTITY,
            bundle / "dependency-selection",
        )
    assert not (tmp_path / "out").exists()


def test_release_never_promotes_pr_directly(bundle, tmp_path):
    api = GitHubFixture(bundle)
    assert not artifacts.reuse(
        api, "release", tmp_path / "out", RELEASE_SOURCE, IDENTITY
    )
    assert api.downloads == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("run_id", 999),
        ("run_attempt", 2),
        ("repository", "other/repo"),
        ("head_sha", "f" * 40),
        ("ref", "refs/pull/8/merge"),
        ("pull_request", 8),
    ],
)
def test_self_reported_provenance_must_match_server(bundle, tmp_path, field, value):
    path = bundle / artifacts.MANIFEST
    data = json.loads(path.read_text())
    data["producer"][field] = value
    write(path, data)
    with pytest.raises(ValueError, match="producer|PR merge"):
        artifacts.reuse(
            GitHubFixture(bundle),
            "main",
            tmp_path / "out",
            MAIN_SOURCE,
            IDENTITY,
            bundle / "dependency-selection",
        )


def test_server_commit_tree_and_merge_parents_are_verified(bundle, tmp_path):
    api = GitHubFixture(bundle)
    api.commit["tree"]["sha"] = "f" * 40
    with pytest.raises(ValueError, match="different source tree"):
        artifacts.reuse(
            api,
            "main",
            tmp_path / "out",
            MAIN_SOURCE,
            IDENTITY,
            bundle / "dependency-selection",
        )
    api.commit["tree"]["sha"] = IDENTITY["tree"]
    api.commit["parents"] = []
    with pytest.raises(ValueError, match="PR merge"):
        artifacts.reuse(
            api,
            "main",
            tmp_path / "out",
            MAIN_SOURCE,
            IDENTITY,
            bundle / "dependency-selection",
        )


@pytest.mark.parametrize(
    "name", ["../escape", "/absolute", "a/../../escape", "a\\escape", "a//b", "./file"]
)
def test_archive_paths_cannot_escape(tmp_path, name):
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr(name, "data")
    with pytest.raises(ValueError, match="Unsafe"):
        artifacts.unpack(archive, tmp_path / "out")


def test_archive_symlinks_and_duplicate_names_are_rejected(tmp_path):
    archive = tmp_path / "input.zip"
    info = zipfile.ZipInfo("link")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr(info, "../escape")
    with pytest.raises(ValueError, match="Unsafe"):
        artifacts.unpack(archive, tmp_path / "out")
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("file", "one")
        with pytest.warns(UserWarning, match="Duplicate name"):
            output.writestr("file", "two")
    with pytest.raises(ValueError, match="Unsafe"):
        artifacts.unpack(archive, tmp_path / "out")


def test_download_requires_the_github_archive_digest(tmp_path, monkeypatch):
    api = artifacts.GitHub(REPOSITORY)

    def command(endpoint, **kwargs):
        kwargs["stdout"].write(b"downloaded bytes")

    monkeypatch.setattr(api, "command", command)
    spec = {"id": 201, "digest": "sha256:" + digest(b"downloaded bytes")}
    api.download(spec, tmp_path / "valid.zip")
    spec["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="archive digest"):
        api.download(spec, tmp_path / "invalid.zip")


def test_export_rejects_a_different_run(bundle, tmp_path):
    with pytest.raises(ValueError, match="this run"):
        artifacts.export(bundle, tmp_path / "out", "core", None, IDENTITY, MAIN_SOURCE)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "payload", [[], {"schema": 2, "identity": IDENTITY, "producer": [], "origins": []}]
)
def test_malformed_manifest_is_a_handled_reuse_error(bundle, payload):
    (bundle / artifacts.MANIFEST).write_text(json.dumps(payload))
    with pytest.raises(TypeError, match="JSON object|provenance"):
        artifacts.verify(bundle, IDENTITY)


@pytest.mark.parametrize(
    "stage,rebuild,attempt", [("none", False, 1), ("main", True, 1), ("main", False, 2)]
)
def test_explicit_rebuild_and_rerun_skip_lookup(
    tmp_path, monkeypatch, stage, rebuild, attempt
):
    monkeypatch.setattr(artifacts, "identity", lambda: IDENTITY)
    monkeypatch.setattr(
        artifacts, "producer", lambda: {**MAIN_SOURCE, "run_attempt": attempt}
    )
    monkeypatch.setattr(
        artifacts, "reuse", lambda *args: pytest.fail("Must run fresh checks")
    )
    args = [
        "artifacts.py",
        "resolve",
        "--stage",
        stage,
        "--output",
        str(tmp_path / "out"),
    ]
    if rebuild:
        args.append("--rebuild")
    monkeypatch.setattr("sys.argv", args)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    artifacts.main()
    assert (tmp_path / "output").read_text() == "reused=false\n"


def test_lookup_error_requires_full_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "identity", lambda: IDENTITY)
    monkeypatch.setattr(artifacts, "producer", lambda: MAIN_SOURCE)

    def unavailable(*args):
        raise OSError("GitHub temporarily unavailable")

    monkeypatch.setattr(artifacts, "reuse", unavailable)
    monkeypatch.setattr(
        "sys.argv",
        [
            "artifacts.py",
            "resolve",
            "--stage",
            "main",
            "--output",
            str(tmp_path / "out"),
        ],
    )
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    artifacts.main()
    assert (tmp_path / "output").read_text() == "reused=false\n"


def test_python_validation_uses_ubuntu_and_the_shared_candidate():
    workflow = yaml.safe_load((ROOT / ".github/workflows/validate.yml").read_text())
    python = workflow["jobs"]["python"]
    assert python["runs-on"] == "ubuntu-24.04"
    assert python["needs"] == "reuse"
    downloads = {
        step["with"]["name"]: step["with"]["path"]
        for step in python["steps"]
        if step.get("uses", "").startswith("actions/download-artifact@")
    }
    assert downloads == {
        "dependency-selection": "build/dependency-selection/",
        "candidate-python-dist": "build/core-dist/",
    }
    (command,) = [
        step["run"] for step in python["steps"] if "validate.py" in step.get("run", "")
    ]
    assert "--checks python --skip-lint" in command
    assert (
        "--selection build/dependency-selection --core-dist build/core-dist" in command
    )
    assert "--group ${{ matrix.group }}" in command
    assert any(
        "apt-get install -y lsof" in step.get("run", "")
        and step.get("if") == "matrix.group == 'distribution'"
        for step in python["steps"]
    )


def test_only_the_complete_matrix_can_emit_python_distributions_and_evidence():
    jobs = yaml.safe_load((ROOT / ".github/workflows/validate.yml").read_text())["jobs"]
    python = jobs["python"]
    assert python["strategy"] == {
        "fail-fast": False,
        "matrix": {"group": list(artifacts.GROUPS)},
    }
    (upload,) = [
        step for step in python["steps"] if "upload-artifact@" in step.get("uses", "")
    ]
    assert upload["if"] == "always()"
    assert upload["with"]["name"] == "python-group-${{ matrix.group }}"
    assert "*.json" in upload["with"]["path"] and "*.xml" in upload["with"]["path"]
    summary = jobs["python-summary"]
    assert set(summary["needs"]) == {"reuse", "python"}
    assert "needs.python.result == 'success'" in summary["if"]
    assert "merge-python" in summary["steps"][-3]["run"]
    assert [step["with"]["name"] for step in summary["steps"][-2:]] == [
        "python-dist",
        "python-validation",
    ]
    for job in ("bundle", "result"):
        assert {"python", "python-summary"} <= set(jobs[job]["needs"])
    assert "needs.python-summary.result == 'success'" in jobs["bundle"]["if"]


def test_validation_gate_rejects_all_incomplete_outcomes():
    workflow = yaml.safe_load((ROOT / ".github/workflows/validate.yml").read_text())
    script = workflow["jobs"]["result"]["steps"][0]["run"]
    keys = (
        "PYTHON_RESULT",
        "PYTHON_SUMMARY_RESULT",
        "POSTGRES_RESULT",
        "LAUNCHER_RESULT",
        "BUNDLE_RESULT",
    )
    values = ("success", "failure", "cancelled", "skipped")
    # Each individual prerequisite must reject failure/cancellation/skipping on
    # a fresh path, and a reused path must not conceal a failed build either.
    for reused, expected in (("true", "skipped"), ("false", "success")):
        base = {
            **os.environ,
            "REUSED": reused,
            "REUSE_RESULT": "success",
            **dict.fromkeys(keys, expected),
        }
        assert (
            subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script], env=base, check=False
            ).returncode
            == 0
        )
        for key, value in itertools.product((*keys, "REUSE_RESULT"), values):
            env = {**base, key: value}
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script], env=env, check=False
            )
            assert (result.returncode == 0) == (value == base[key]), (
                reused,
                key,
                value,
            )


@pytest.mark.parametrize(
    ("scope", "container_result"),
    [("docs", "skipped"), ("representative", "success"), ("full", "success")],
)
def test_ci_result_requires_the_selected_checks(scope, container_result):
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    script = workflow["jobs"]["result"]["steps"][0]["run"]
    base = {
        **os.environ,
        "POLICY_RESULT": "success",
        "QUALITY_RESULT": "success",
        "VALIDATE_RESULT": "success",
        "CONTAINER_SCOPE": scope,
        "CONTAINERS_RESULT": container_result,
    }
    for key, values in {
        "POLICY_RESULT": ("success", "failure", "cancelled", "skipped", ""),
        "QUALITY_RESULT": ("success", "failure", "cancelled", "skipped", ""),
        "VALIDATE_RESULT": ("success", "failure", "cancelled", "skipped", ""),
        "CONTAINERS_RESULT": ("success", "failure", "cancelled", "skipped", ""),
        "CONTAINER_SCOPE": (scope, "", "unexpected"),
    }.items():
        for value in values:
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script],
                env={**base, key: value},
                capture_output=True,
                check=False,
            )
            assert (result.returncode == 0) == (value == base[key]), (scope, key, value)


def test_title_edits_refresh_only_the_required_title_check():
    def workflow(filename):
        return yaml.load(
            (ROOT / ".github/workflows" / filename).read_text(), Loader=yaml.BaseLoader
        )

    def commit_check(job):
        (check,) = (
            step
            for step in job["steps"]
            if step.get("uses", "").startswith("commit-check/commit-check-action@")
        )
        return check["with"]

    source = workflow("ci.yml")
    title = workflow("pr-policy.yml")
    # GitHub's default pull_request events cover source updates and exclude edits.
    assert source["on"]["pull_request"] == ""
    assert set(title["on"]) == {"pull_request"}
    assert set(title["on"]["pull_request"]["types"]) == {
        "opened",
        "synchronize",
        "reopened",
        "edited",
    }
    assert "policy" in source["jobs"]["validate"]["needs"]
    assert source["jobs"]["result"]["name"] == "CI result"
    assert source["jobs"]["policy"]["name"] != "PR policy"
    source_check = commit_check(source["jobs"]["policy"])
    assert source_check["message"] == "true" and source_check["pr-title"] == "false"
    (title_job,) = title["jobs"].values()
    assert title_job["name"] == "PR policy"
    title_check = commit_check(title_job)
    assert title_check["pr-title"] == "true" and title_check["message"] == "false"


def test_container_scope_includes_both_sides_of_renames(tmp_path):
    script = ROOT / "scripts/ci/container_scope.py"

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    def commit():
        git("add", "-A")
        git(
            "-c",
            "user.name=CI",
            "-c",
            "user.email=ci@example.com",
            "commit",
            "-qm",
            "test",
        )
        return git("rev-parse", "HEAD")

    def selected(base, head):
        result = subprocess.run(
            [sys.executable, script, base, head],
            cwd=tmp_path,
            capture_output=True,
            check=True,
            text=True,
        )
        return result.stdout.strip()

    git("init", "-q")
    (tmp_path / "README.md").write_text("Packaged readme")
    first = commit()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/guide\nname.md").write_text("Guide")
    docs = commit()
    assert selected(first, docs) == "docs"
    assert selected("", docs) == "full"
    assert selected(docs, docs) == "full"
    assert selected(docs, first) == "full"
    (tmp_path / "README.md").rename(tmp_path / "docs/old-readme.md")
    assert selected(docs, commit()) == "full"


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["docs/ci.md", "tests/test_logging.py"], "representative"),
        (["docs/ci.md", "src/toolframe_core/api.py"], "representative"),
        (["docs/ci.md", "src/toolframe_core/host.py"], "full"),
        (["src/toolframe_core/access.py"], "full"),
        (["src/toolframe_core/authoring.py"], "full"),
        (["src/toolframe_core/authoring_metadata.py"], "full"),
        (["src/toolframe_core/selection.py"], "full"),
        (["src/toolframe_core/service_logging.py"], "full"),
        (["src/toolframe_core/new_module.py"], "full"),
        (["src/toolframe_core/bundled_skills/design/SKILL.md"], "full"),
        (["packaging/launcher/README.md"], "full"),
        (["Dockerfile"], "full"),
        ([""], "full"),
    ],
)
def test_container_scope_recognizes_only_known_routine_paths(paths, expected):
    spec = importlib.util.spec_from_file_location(
        "container_scope", ROOT / "scripts/ci/container_scope.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.classify(paths) == expected
