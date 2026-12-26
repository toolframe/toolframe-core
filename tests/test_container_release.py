"""Verify staged native executables and published multi-platform image indexes."""

import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
SPEC = importlib.util.spec_from_file_location(
    "prepare_container",
    Path(__file__).resolve().parents[1] / "scripts/prepare-container.py",
)
prepare = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prepare)


def release(tmp_path, *, version="0.6.3", binary_hash=None, symlink=False):
    target = prepare.TARGETS["arm64"]
    archive = tmp_path / f"toolframe-{version}-{target}.tar.gz"
    binary = b"verified-executable"
    with tarfile.open(archive, "w:gz") as bundle:
        for name, data in (
            ("toolframe", binary),
            ("LICENSE", b"license"),
            ("NOTICE", b"notice"),
        ):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            if symlink and name == "toolframe":
                member.type = tarfile.SYMTYPE
                member.linkname = "/etc/passwd"
            bundle.addfile(member, io.BytesIO(data) if member.isfile() else None)
    (tmp_path / "SHA256SUMS").write_text(
        f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n"
    )
    (tmp_path / f"manifest-{target}.json").write_text(
        json.dumps(
            {
                "version": version,
                "target": target,
                "binary_sha256": binary_hash or hashlib.sha256(binary).hexdigest(),
            }
        )
    )
    return archive


def test_stages_verified_binary_and_licenses(tmp_path):
    release(tmp_path)
    output = tmp_path / "output"
    prepare.stage(tmp_path, output, "0.6.3", "arm64")
    assert (output / "arm64/toolframe").read_bytes() == b"verified-executable"
    assert (output / "arm64/toolframe").stat().st_mode & 0o777 == 0o755
    assert {path.name for path in (output / "arm64").iterdir()} == {
        "toolframe",
        "LICENSE",
        "NOTICE",
    }


def test_rejects_changed_archive(tmp_path):
    archive = release(tmp_path)
    archive.write_bytes(archive.read_bytes() + b"changed")
    with pytest.raises(ValueError, match="Checksum mismatch"):
        prepare.stage(tmp_path, tmp_path / "output", "0.6.3", "arm64")


def test_rejects_wrong_binary_manifest(tmp_path):
    release(tmp_path, binary_hash="0" * 64)
    with pytest.raises(ValueError, match="Binary does not match"):
        prepare.stage(tmp_path, tmp_path / "output", "0.6.3", "arm64")


def test_rejects_wrong_architecture_manifest(tmp_path):
    release(tmp_path)
    manifest = tmp_path / f"manifest-{prepare.TARGETS['arm64']}.json"
    value = json.loads(manifest.read_text())
    value["target"] = prepare.TARGETS["amd64"]
    manifest.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="manifest does not match"):
        prepare.stage(tmp_path, tmp_path / "output", "0.6.3", "arm64")


def test_does_not_extract_archive_symlinks(tmp_path):
    release(tmp_path, symlink=True)
    with pytest.raises(ValueError, match="regular file"):
        prepare.stage(tmp_path, tmp_path / "output", "0.6.3", "arm64")


def test_accepts_per_platform_ci_checksums(tmp_path):
    release(tmp_path)
    (tmp_path / "SHA256SUMS").rename(
        tmp_path / f"SHA256SUMS-{prepare.TARGETS['arm64']}.txt"
    )
    prepare.stage(tmp_path, tmp_path / "output", "0.6.3", "arm64")


def test_stages_only_the_matching_candidate_core_wheel(tmp_path):
    release(tmp_path)
    wheel_dir = tmp_path / "python-dist"
    wheel_dir.mkdir()
    name = "toolframe_core-0.6.3-py3-none-any.whl"
    (wheel_dir / name).write_bytes(b"candidate Core")
    (wheel_dir / "toolframe_core-0.6.3.tar.gz").write_bytes(b"sdist")
    (wheel_dir / "toolframe_sdk-1.0.0-py3-none-any.whl").write_bytes(b"SDK")
    output = tmp_path / "output"
    prepare.stage(tmp_path, output, "0.6.3", "arm64", wheel_dir)
    assert {path.name for path in (output / "wheels").iterdir()} == {name}
    assert (output / "wheels" / name).read_bytes() == b"candidate Core"

    # A later public-release build must resolve from its public package source.
    prepare.stage(tmp_path, output, "0.6.3", "arm64")
    assert list((output / "wheels").iterdir()) == []


def test_missing_candidate_wheel_does_not_fall_back_to_pypi(tmp_path):
    release(tmp_path)
    wheel_dir = tmp_path / "python-dist"
    wheel_dir.mkdir()
    (wheel_dir / "toolframe_core-0.6.2-py3-none-any.whl").write_bytes(b"old Core")
    output = tmp_path / "output"
    with pytest.raises(ValueError, match="Missing matching Core wheel"):
        prepare.stage(tmp_path, output, "0.6.3", "arm64", wheel_dir)
    assert not output.exists()


def test_container_publication_is_opt_in_for_manual_runs_and_callers():
    def workflow(filename):
        return yaml.load((WORKFLOWS / filename).read_text(), Loader=yaml.BaseLoader)

    container = workflow("container.yml")
    for trigger in ("workflow_dispatch", "workflow_call"):
        publish = container["on"][trigger]["inputs"]["publish"]
        assert publish["type"] == "boolean"
        assert publish["default"] == "false"

    ci = workflow("ci.yml")["jobs"]["containers"]
    release = workflow("publish.yml")["jobs"]["publish-containers"]
    assert ci["uses"] == release["uses"] == "./.github/workflows/container.yml"
    assert ci["with"].get("publish", "false") == "false"
    assert release["with"]["publish"] == "true"
    assert release["with"]["release_artifacts"] == "true"


@pytest.mark.parametrize(
    ("selection", "publish", "cancelled", "build_result", "expected"),
    [
        ("skipped", True, False, "success", True),  # Release caller
        ("success", True, False, "success", True),  # Manual publication
        ("skipped", False, False, "success", False),  # Ordinary CI
        ("success", False, False, "success", False),  # Manual default
        ("skipped", True, True, "success", False),
        ("skipped", True, False, "failure", False),
        ("skipped", True, False, "cancelled", False),
        ("skipped", True, False, "skipped", False),
    ],
)
def test_multi_platform_tags_require_successful_builds(
    selection, publish, cancelled, build_result, expected
):
    jobs = yaml.safe_load((WORKFLOWS / "container.yml").read_text())["jobs"]
    job = jobs["publish"]
    assert job["needs"] == "build"
    condition = job["if"].removeprefix("${{").removesuffix("}}")
    terms = [term.strip() for term in condition.split("&&")]
    # Without a status check, GitHub also requires the standalone selection to succeed.
    if "!cancelled()" not in terms:
        terms.append("success()")
    checks = {
        "success()": not cancelled and selection == build_result == "success",
        "!cancelled()": not cancelled,
        "inputs.publish": publish,
        "needs.build.result == 'success'": build_result == "success",
    }
    assert all(checks[term] for term in terms) is expected


@pytest.mark.parametrize(
    ("platforms", "expected_success"),
    [
        ([("linux", "arm64", "b"), ("linux", "amd64", "a")], True),
        ([("linux", "amd64", "a")], False),
        ([("linux", "amd64", "a"), ("linux", "arm64", "c")], False),
        ([("linux", "amd64", "b"), ("linux", "arm64", "a")], False),
        ([("linux", "amd64", "a"), ("linux", "amd64", "b")], False),
        ([("linux", "amd64", "a"), ("windows", "arm64", "b")], False),
        (
            [("linux", "amd64", "a"), ("linux", "arm64", "b"), ("linux", "386", "c")],
            False,
        ),
    ],
)
def test_registry_index_requires_the_tested_digest_for_each_linux_platform(
    platforms, expected_success
):
    image = "ghcr.io/example/toolframe"
    script = (
        Path(__file__).resolve().parents[1] / "scripts/ci/check-container-manifest.py"
    )
    manifest = {
        "schemaVersion": 2,
        "manifests": [
            {
                "platform": {"os": system, "architecture": arch},
                "digest": "sha256:" + char * 64,
            }
            for system, arch, char in platforms
        ],
    }
    result = subprocess.run(
        [
            sys.executable,
            script,
            image,
            image + "@sha256:" + "a" * 64,
            image + "@sha256:" + "b" * 64,
        ],
        input=json.dumps(manifest),
        text=True,
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) == expected_success, result.stderr


@pytest.mark.parametrize(
    ("statuses", "error"),
    [
        (["starting", "healthy"], None),
        (["unhealthy", "healthy"], None),
        (["starting", "unhealthy"], TimeoutError),
    ],
)
def test_engine_health_requires_a_successful_scheduled_probe(
    monkeypatch, statuses, error
):
    path = Path(__file__).resolve().parents[1] / "scripts/verify-container.py"
    monkeypatch.syspath_prepend(str(path.parent))
    spec = importlib.util.spec_from_file_location("verify_container", path)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    observations = iter(statuses)

    def inspect(*args):
        assert args == ("inspect", "container")
        state = {"Running": True, "Health": {"Status": next(observations)}}
        return subprocess.CompletedProcess(
            args, 0, stdout=json.dumps([{"State": state}])
        )

    monkeypatch.setattr(verifier, "docker", inspect)
    ticks = iter(range(3))
    monkeypatch.setattr(verifier.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(verifier.time, "sleep", lambda _: None)
    if error:
        with pytest.raises(error, match="Docker health check"):
            verifier.wait_healthy("container", timeout=2)
    else:
        verifier.wait_healthy("container", timeout=2)
    assert list(observations) == []


def test_offline_recreation_uses_only_the_data_volume_and_image_configuration(
    monkeypatch,
):
    path = Path(__file__).resolve().parents[1] / "scripts/verify-container.py"
    monkeypatch.syspath_prepend(str(path.parent))
    spec = importlib.util.spec_from_file_location("verify_container", path)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    commands = []
    monkeypatch.setattr(verifier, "docker", lambda *args: commands.append(args))
    install = [
        "--mount",
        "type=bind,source=/selection,target=/opt/toolframe-ci-index,readonly",
        "--env",
        "UV_INDEX=file:///opt/toolframe-ci-index",
        "--env",
        "UV_INDEX_STRATEGY=first-index",
    ]
    args = ("image", "linux/arm64", "app", "data")
    verifier.start_application(*args, offline=False, install=install)
    verifier.start_application(*args, offline=True, install=install)
    online, offline = commands
    assert all(flag in online for flag in install)
    assert offline == (
        "run",
        "-d",
        "--platform",
        "linux/arm64",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--name",
        "app",
        "-v",
        "data:/data",
        "--network",
        "none",
        "image",
        "--offline",
        "serve",
        "--host",
        "0.0.0.0",
    )


def test_ready_container_waits_for_all_configured_workers(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "scripts/verify-container.py"
    monkeypatch.syspath_prepend(str(path.parent))
    spec = importlib.util.spec_from_file_location("verify_container", path)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)

    def status(active):
        return {
            "ready": True,
            "plugins": [
                {"id": "auth", "active": "auth-id"},
                {"id": "web", "active": active},
            ],
        }

    starting, active = status(None), status("web-id")
    statuses = iter((starting, active))

    def docker(*args, **kwargs):
        payload = (
            [{"State": {"Running": True}}] if args[0] == "inspect" else next(statuses)
        )
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload))

    monkeypatch.setattr(verifier, "docker", docker)
    monkeypatch.setattr(verifier.time, "sleep", lambda _: None)
    assert verifier.wait_ready("container", {"auth", "web"}) == active
    assert list(statuses) == []
