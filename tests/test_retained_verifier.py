"""Verify the upgrade probe checks the real backend environment and its saved lock."""

import hashlib
import importlib.util
import shutil
import sys
import sysconfig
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
    site_packages = Path(
        sysconfig.get_path(
            "purelib",
            scheme="venv",
            vars={"base": str(directory), "platbase": str(directory)},
        )
    )
    metadata = site_packages / f"toolframe_sdk-{sdk}.dist-info" / "METADATA"
    metadata.parent.mkdir()
    metadata.write_text(f"Metadata-Version: 2.1\nName: toolframe-sdk\nVersion: {sdk}\n")
    (directory / ".ready").write_text(identity)
    path = directory / "pylock.toml"
    path.write_text(lock)
    environment = {
        "id": identity,
        "python": str((directory / verifier.VENV_PYTHON).relative_to(tmp_path)),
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
            id=updated.name,
            python=str((updated / verifier.VENV_PYTHON).relative_to(tmp_path)),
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


def test_same_release_baseline_checks_the_selected_wheel(tmp_path):
    wheel = tmp_path / "toolframe_sdk-0.4.3-py3-none-any.whl"
    wheel.write_bytes(b"selected SDK")
    sdk = {
        "name": "toolframe-sdk",
        "version": "0.4.3",
        "wheels": [{"path": wheel.name}],
    }
    version, source = verifier.locked_sdk([sdk], tmp_path, wheel)
    assert (version, source["sha256"]) == (
        "0.4.3",
        hashlib.sha256(wheel.read_bytes()).hexdigest(),
    )
    other = tmp_path / "other.whl"
    other.write_bytes(b"different SDK")
    sdk["wheels"] = [{"url": other.as_uri()}]
    with pytest.raises(ValueError, match="differs from the selected candidate"):
        verifier.locked_sdk([sdk], tmp_path, wheel)
