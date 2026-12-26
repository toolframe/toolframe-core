"""Check the first-party index used by fresh worker and launcher installs."""

import hashlib
import importlib
import json
import os
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from urllib.error import HTTPError

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def index(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts/ci"))
    return importlib.import_module("selection_index")


def selection(tmp_path, index, monkeypatch, version):
    root = tmp_path / version
    wheels = root / "wheels"
    wheels.mkdir(parents=True)
    stem = f"toolframe_sdk-{version}"
    wheel = wheels / f"{stem}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        info = f"{stem}.dist-info"
        archive.writestr(
            f"{info}/METADATA",
            f"Metadata-Version: 2.3\nName: toolframe-sdk\nVersion: {version}\n",
        )
        archive.writestr(
            f"{info}/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{info}/RECORD", "")
    artifact = {
        "filename": wheel.name,
        "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        "url": f"https://files.pythonhosted.org/packages/hash/{wheel.name}",
    }
    (root / "selection.json").write_text(json.dumps({"version": version}))
    monkeypatch.setattr(
        index,
        "verify_directory",
        lambda directory: {
            "packages": {"toolframe-sdk": {"version": version, "wheel": artifact}}
        },
    )
    return root, artifact


def test_workers_with_their_own_constraints_keep_the_run_selection(
    tmp_path, index, monkeypatch
):
    frozen, first = selection(tmp_path, index, monkeypatch, "0.4.1")
    tested = index.build_index(frozen, tmp_path / "run-index")
    newer, _ = selection(tmp_path, index, monkeypatch, "0.4.2")
    default = index.build_index(newer, tmp_path / "default-index")
    constraints = tmp_path / "worker.txt"
    constraints.write_text("toolframe-sdk>=0.4.0\n")
    requirements = tmp_path / "requirements.in"
    requirements.write_text("toolframe-sdk>=0.4.0\n")
    command = [
        "uv",
        "--no-config",
        "--offline",
        "pip",
        "compile",
        requirements,
        "--no-deps",
        "--python",
        sys.executable,
        "--index-url",
        default,
        "--constraints",
        constraints.as_uri(),
    ]
    env = {k: v for k, v in os.environ.items() if not k.startswith("UV_")}
    env.update(UV_CACHE_DIR=str(tmp_path / "cache"), UV_PYTHON_DOWNLOADS="never")
    baseline = subprocess.run(
        command, env=env, check=True, capture_output=True, text=True
    )
    assert "toolframe-sdk==0.4.2" in baseline.stdout
    env.update(UV_INDEX=tested, UV_INDEX_STRATEGY="first-index")
    candidate = subprocess.run(
        command, env=env, check=True, capture_output=True, text=True
    )
    assert "toolframe-sdk==0.4.1" in candidate.stdout
    assert (
        f"#sha256={first['sha256']}"
        in (tmp_path / "run-index/toolframe-sdk/index.html").read_text()
    )
    requirements.write_text("toolframe-sdk>=0.4.2\n")
    incompatible = subprocess.run(
        command, env=env, check=False, capture_output=True, text=True
    )
    assert incompatible.returncode != 0


def test_public_index_uses_immutable_pypi_links_and_sealed_core(
    tmp_path, index, monkeypatch
):
    frozen, artifact = selection(tmp_path, index, monkeypatch, "0.4.1")
    with (ROOT / "pyproject.toml").open("rb") as stream:
        version = tomllib.load(stream)["project"]["version"]
    core = tmp_path / f"toolframe_core-{version}-py3-none-any.whl"
    core.write_bytes(b"published candidate")
    checksum = hashlib.sha256(core.read_bytes()).hexdigest()
    url = f"https://files.pythonhosted.org/packages/hash/{core.name}"
    metadata = {
        "urls": [
            {
                "filename": core.name,
                "url": url,
                "digests": {"sha256": checksum},
                "yanked": False,
            }
        ]
    }

    def download(address):
        if address == url:
            return core.read_bytes()
        assert address == f"https://pypi.org/pypi/toolframe-core/{version}/json"
        return json.dumps(metadata).encode()

    monkeypatch.setattr(index, "download", download)
    output = tmp_path / "public-index"
    index.build_index(frozen, output, core_wheel=core, public=True, published_core=True)
    assert (
        f"{artifact['url']}#sha256={artifact['sha256']}"
        in (output / "toolframe-sdk/index.html").read_text()
    )
    assert (
        f"{url}#sha256={checksum}" in (output / "toolframe-core/index.html").read_text()
    )
    assert not list((output / "files").iterdir())
    direct = tmp_path / "downloaded"
    standalone = tmp_path / "standalone"
    index.build_index(frozen, standalone, public=True, download_core=direct)
    assert (direct / core.name).read_bytes() == core.read_bytes()
    assert (standalone / "toolframe-core/index.html").read_bytes() == (
        output / "toolframe-core/index.html"
    ).read_bytes()
    image = tmp_path / "image-index"
    index.build_index(frozen, image, core_wheel=core, public=True, image_core=True)
    assert (
        f"file:///opt/toolframe/wheels/{core.name}#sha256={checksum}"
        in (image / "toolframe-core/index.html").read_text()
    )
    core.write_bytes(b"different candidate")
    with pytest.raises(ValueError, match="differs from the candidate"):
        index.build_index(
            frozen,
            tmp_path / "mismatch",
            core_wheel=core,
            public=True,
            published_core=True,
        )


def test_public_core_waits_for_version_metadata_wheel_listing_and_file(
    index, monkeypatch
):
    name = "toolframe_core-1.2.3-py3-none-any.whl"
    url = "https://files.pythonhosted.org/packages/abc/" + name
    data = b"published Core"
    checksum = hashlib.sha256(data).hexdigest()
    item = {
        "filename": name,
        "url": url,
        "yanked": False,
        "digests": {"sha256": checksum},
    }
    version_url = "https://pypi.org/pypi/toolframe-core/1.2.3/json"
    responses = iter(
        [
            (version_url, None),
            (
                version_url,
                json.dumps({"urls": [{"filename": "toolframe_core-1.2.3.tar.gz"}]}),
            ),
            (version_url, json.dumps({"urls": [item]})),
            (url, None),
            (version_url, json.dumps({"urls": [item]})),
            (url, data),
        ]
    )
    delays = []

    def fetch(address):
        expected, body = next(responses)
        assert address == expected
        if body is None:
            raise HTTPError(address, 404, "not visible yet", {}, None)
        return body

    monkeypatch.setattr(index, "download", fetch)
    monkeypatch.setattr(index.time, "sleep", delays.append)
    chosen, body = index.published_core_wheel("1.2.3", name, checksum)
    assert (chosen["sha256"], body) == (checksum, data)
    assert delays == [5, 10, 20]


@pytest.mark.parametrize(
    "failure", ["hash", "bytes", "withdrawn", "duplicate", "forbidden", "absent"]
)
def test_public_core_retries_only_missing_files(index, monkeypatch, failure):
    name = "toolframe_core-1.2.3-py3-none-any.whl"
    url = "https://files.pythonhosted.org/packages/abc/" + name
    data = b"published"
    checksum = hashlib.sha256(data).hexdigest()
    item = {
        "filename": name,
        "url": url,
        "yanked": failure == "withdrawn",
        "digests": {"sha256": "f" * 64 if failure == "hash" else checksum},
    }
    delays, calls = [], []

    def fetch(address):
        calls.append(address)
        if failure == "forbidden":
            raise HTTPError(address, 403, "forbidden", {}, None)
        if address == url:
            return b"different bytes"
        items = (
            [] if failure == "absent" else [item] * (2 if failure == "duplicate" else 1)
        )
        return json.dumps({"urls": items})

    monkeypatch.setattr(index, "download", fetch)
    monkeypatch.setattr(index.time, "sleep", delays.append)
    with pytest.raises((ValueError, HTTPError)):
        index.published_core_wheel("1.2.3", name, checksum)
    assert delays == ([5, 10, 20, 40, 60] if failure == "absent" else [])
    if failure == "hash":
        assert url not in calls


@pytest.fixture
def active_application(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from ci import installed_locks

    index = tmp_path / "index"
    index.mkdir()
    names = {
        "toolframe-core",
        "toolframe-sdk",
        "fastapi-cordis",
        "toolframe-web",
        "toolframe-auth",
        "toolframe-unused",
    }
    wheels = {name: (name + " wheel").encode() for name in names}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in wheels.items()}
    (index / "wheel-hashes.json").write_text(
        json.dumps({"selection_sha256": "abc", "wheels": hashes})
    )
    runtime, home = tmp_path / "runtime", tmp_path / "home"
    home.mkdir()
    enabled = {"web": "toolframe-web", "auth": "toolframe-auth"}
    (home / "toolframe.toml").write_text(
        "".join(f"[plugins.{name}]\nenabled=true\n" for name in enabled)
    )

    def write_lock(directory, projects, *, twice=False):
        directory.mkdir(parents=True)
        text = ""
        for name in projects:
            item = '{ hashes = { sha256 = "' + hashes[name] + '" } }'
            options = [item, item] if twice else [item]
            text += f'[[packages]]\nname = "{name}"\nwheels = [{", ".join(options)}]\n'
        (directory / "pylock.toml").write_text(text)

    write_lock(runtime / "core" / "runtime", installed_locks.HOST, twice=True)
    current, active = {}, []
    for name, distribution in enabled.items():
        wheel = distribution + ".whl"
        (home / wheel).write_bytes(wheels[distribution])
        candidate = {
            "id": "current-" + name,
            "artifact": wheel,
            "artifact_hash": hashes[distribution],
            "environment": {"id": name},
        }
        write_lock(
            home / ".toolframe" / "environments" / name, ["toolframe-sdk", distribution]
        )
        if name == "web":
            candidate["web_environment"] = {"id": "gateway"}
            write_lock(home / ".toolframe" / "environments" / "gateway", [distribution])
        current[name] = {"current_candidate": candidate}
        active.append(
            {
                "id": name,
                "active": candidate["id"],
                "active_status": {
                    "artifact_hash": hashes[distribution],
                    "environment": name,
                },
                "candidate_status": {"distribution": distribution},
            }
        )
    (home / "toolframe.lock").write_text(json.dumps({"plugins": current}))
    return installed_locks, index, runtime, home, active


def test_installed_evidence_requires_each_enabled_distribution_and_environment(
    active_application,
):
    helper, index, runtime, home, active = active_application
    evidence = helper.verify(index, helper.collect(runtime, home), active)
    assert evidence["installed_plugins"] == {
        "web": "toolframe-web",
        "auth": "toolframe-auth",
    }
    assert evidence["installed_wheel_sha256"].keys() == {
        *helper.HOST,
        "toolframe-web",
        "toolframe-auth",
    }


@pytest.mark.parametrize(
    "missing",
    [
        "empty",
        "sdk-only",
        "second plugin",
        "web environment",
        "active",
        "changed artifact",
        "host",
    ],
)
def test_installed_evidence_rejects_incomplete_active_plugins(
    active_application, missing
):
    helper, index, runtime, home, active = active_application
    if missing == "changed artifact":
        (home / "toolframe-web.whl").write_bytes(b"wrong")
        with pytest.raises(ValueError, match="Captured wheel"):
            helper.collect(runtime, home)
        return
    snapshot = helper.collect(runtime, home)
    if missing == "empty":
        snapshot["locks"]["web"].clear()
    elif missing == "sdk-only":
        del snapshot["locks"]["web"]["toolframe-web"]
    elif missing == "second plugin":
        del snapshot["locks"]["auth"]["toolframe-auth"]
    elif missing == "web environment":
        snapshot["locks"]["gateway"].clear()
    elif missing == "active":
        active.pop()
    elif missing == "host":
        snapshot["locks"]["host"]["toolframe-core"].append("another wheel")
    with pytest.raises(ValueError, match="wheel|active plugins"):
        helper.verify(index, snapshot, active)


def test_local_wheelhouse_without_a_hash_reads_and_verifies_file_bytes(
    active_application,
):
    helper, _, _, home, _ = active_application
    path = home / "toolframe-web.whl"
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    assert helper.locked_hash({"url": path.as_uri(), "hashes": {}}, home) == checksum
    with pytest.raises(ValueError, match="Local wheel differs"):
        helper.locked_hash({"path": path.name, "hashes": {"sha256": "0" * 64}}, home)
    with pytest.raises(ValueError, match="no locked SHA-256"):
        helper.locked_hash({"url": "https://files.pythonhosted.org/example.whl"}, home)
