"""Verify the upgrade probe checks the real backend environment and its saved lock."""

import hashlib
import importlib.util
import platform
import re
import shutil
import sys
import venv
from pathlib import Path

import pytest

scripts = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(scripts))
spec = importlib.util.spec_from_file_location(
    "retained_verifier", scripts / "verify-retained-plugins.py"
)
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)


@pytest.mark.parametrize(
    ("system", "machine", "wheel_only"),
    [
        ("Darwin", "x86_64", True),
        ("Darwin", "arm64", False),
        ("Linux", "x86_64", False),
        ("Linux", "aarch64", False),
    ],
)
def test_only_previous_intel_macos_workers_get_a_caio_wheel(
    tmp_path, monkeypatch, system, machine, wheel_only
):
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    sdk = {
        "filename": "toolframe_sdk-0.4.1-py3-none-any.whl",
        "url": "https://files.pythonhosted.org/packages/toolframe_sdk-0.4.1-py3-none-any.whl",
        "sha256": "b" * 64,
    }
    env = {"UV_CONSTRAINT": "/existing constraint.txt"}
    previous = tmp_path / "previous-index"
    actual = verifier.previous_worker_env(env, previous, sdk)
    assert env == {"UV_CONSTRAINT": "/existing constraint.txt"}
    assert actual == {
        **env,
        "UV_INDEX": previous.as_uri(),
        "UV_INDEX_STRATEGY": "first-index",
    }
    sdk_page = (previous / "toolframe-sdk/index.html").read_text()
    assert f"{sdk['url']}#sha256={sdk['sha256']}" in sdk_page
    caio_page = previous / "caio/index.html"
    assert caio_page.exists() is wheel_only
    if wheel_only:
        (link,) = re.findall(r'href="([^"]+)"', caio_page.read_text())
        assert re.fullmatch(
            r"https://files\.pythonhosted\.org/packages/[a-f0-9/]+/"
            r"caio-0\.13\.0-py3-none-any\.whl#sha256=[0-9a-f]{64}",
            link,
        )
    upgrade = tmp_path / "upgrade-index"
    verifier.index_wheels(upgrade, "toolframe-sdk", [sdk])
    assert (upgrade / "toolframe-sdk/index.html").read_text() == sdk_page
    assert not (upgrade / "caio").exists()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("install", "installed pylock differs"),
        ("resolve", "backend environment changed"),
        ("identity", "backend environment changed"),
        ("active", "Live Entry Register worker"),
        ("profile", "SDK or runtime profile differs"),
        ("installed_sdk", "SDK or runtime profile differs"),
        ("core", "independent of Core"),
    ],
)
def test_retained_probe_requires_original_lock_and_installed_sdk(
    tmp_path, change, message
):
    sdk = "0.4.1"
    checksum = "b" * 64
    filename = f"toolframe_sdk-{sdk}-py3-none-any.whl"
    lock = (
        'lock-version = "1.0"\n[[packages]]\nname = "toolframe-sdk"\n'
        f'version = "{sdk}"\n[[packages.wheels]]\n'
        f'url = "https://files.pythonhosted.org/packages/{filename}"\n'
        f'hashes = {{sha256 = "{checksum}"}}\n'
    )
    identity = "a" * 64
    directory = tmp_path / ".toolframe/environments" / identity
    venv.EnvBuilder(with_pip=False).create(directory)
    (site_packages,) = directory.glob("lib/python*/site-packages")
    metadata = site_packages / f"toolframe_sdk-{sdk}.dist-info" / "METADATA"
    metadata.parent.mkdir()
    metadata.write_text(f"Metadata-Version: 2.1\nName: toolframe-sdk\nVersion: {sdk}\n")
    (directory / ".ready").write_text(identity)
    path = directory / "pylock.toml"
    path.write_text(lock)
    environment = {
        "id": identity,
        "python": str((directory / "bin/python").relative_to(tmp_path)),
        "lock": lock,
        "runtime_profile": {"sdk_version": sdk},
    }
    candidate = {"environment": environment}
    original = verifier.entry_register_environment(tmp_path, candidate, identity)
    assert original == {
        "id": identity,
        "pylock_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "sdk_version": sdk,
        "sdk_wheel_sha256": checksum,
    }

    active_id = identity
    if change == "install":
        path.write_text(lock + "# replaced on disk\n")
    elif change == "resolve":
        environment["lock"] = lock + "# newly resolved\n"
        path.write_text(environment["lock"])
    elif change == "identity":
        updated = directory.with_name("c" * 64)
        shutil.copytree(directory, updated, symlinks=True)
        environment.update(
            id=updated.name, python=str((updated / "bin/python").relative_to(tmp_path))
        )
        (updated / ".ready").write_text(updated.name)
        active_id = updated.name
    elif change == "active":
        active_id = "c" * 64
    elif change == "profile":
        environment["runtime_profile"]["sdk_version"] = "9.9.9"
    elif change == "installed_sdk":
        metadata.write_text(metadata.read_text().replace(sdk, "9.9.9"))
    else:
        environment["lock"] = lock + '[[packages]]\nname = "toolframe-core"\n'
        path.write_text(environment["lock"])
    with pytest.raises(ValueError, match=message):
        verifier.entry_register_environment(
            tmp_path, candidate, active_id, expected=original
        )
