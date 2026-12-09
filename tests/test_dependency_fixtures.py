"""Installation and source fixtures must describe the same selected distribution."""

import json

import pytest
from dependencies import source, source_tree, wheel


def test_ci_wheelhouse_requires_one_selected_wheel(monkeypatch, tmp_path):
    monkeypatch.delenv("TFDEV_OUTPUT", raising=False)
    monkeypatch.setenv("TOOLFRAME_TEST_WHEELHOUSE", str(tmp_path))
    old = tmp_path / "toolframe_auth-1.0-py3-none-any.whl"
    selected = tmp_path / "toolframe_auth-2.1-py3-none-any.whl"
    (tmp_path / "toolframe_auth_extra-1.0-py3-none-any.whl").touch()
    with pytest.raises(AssertionError, match="Expected one selected wheel"):
        wheel("toolframe-auth")
    selected.touch()
    assert source("toolframe-auth") == str(selected)
    old.touch()
    with pytest.raises(AssertionError, match="Expected one selected wheel"):
        wheel("toolframe-auth")


def test_ci_source_checks_require_the_selected_sdist(monkeypatch, tmp_path):
    monkeypatch.delenv("TFDEV_OUTPUT", raising=False)
    monkeypatch.delenv("TFDEV_REPOSITORIES", raising=False)
    monkeypatch.setenv("TOOLFRAME_TEST_WHEELHOUSE", str(tmp_path / "wheels"))
    monkeypatch.setenv("TOOLFRAME_CI_SOURCES", str(tmp_path))
    directory = tmp_path / "toolframe-auth"
    with pytest.raises(AssertionError, match="Missing selected sdist"):
        source_tree("toolframe-auth")
    directory.mkdir()
    (directory / "pyproject.toml").touch()
    assert source_tree("toolframe-auth") == directory


def test_tfdev_uses_candidate_wheel_and_source_together(monkeypatch, tmp_path):
    feature = tmp_path / "feature"
    directory = feature / "wheels/toolframe-auth"
    directory.mkdir(parents=True)
    candidate = directory / "toolframe_auth-2.2-py3-none-any.whl"
    candidate.touch()
    supplied = tmp_path / "index-wheels"
    supplied.mkdir()
    (supplied / "toolframe_auth-2.1-py3-none-any.whl").touch()
    checkout = feature / "sources/toolframe-auth"
    monkeypatch.setenv("TFDEV_OUTPUT", str(feature))
    monkeypatch.setenv(
        "TFDEV_REPOSITORIES", json.dumps({"toolframe-auth": str(checkout)})
    )
    monkeypatch.setenv("TOOLFRAME_TEST_WHEELHOUSE", str(supplied))
    assert wheel("toolframe-auth") == candidate
    assert source_tree("toolframe-auth") == checkout
    candidate.unlink()
    directory.rmdir()
    with pytest.raises(AssertionError, match="Expected one feature wheel"):
        wheel("toolframe-auth")


@pytest.mark.parametrize("feature_wheel", [False, True])
def test_supplied_wheel_cannot_use_another_releases_source(
    tmp_path, monkeypatch, feature_wheel
):
    monkeypatch.delenv("TFDEV_REPOSITORIES", raising=False)
    monkeypatch.delenv("TFDEV_OUTPUT", raising=False)
    monkeypatch.delenv("TOOLFRAME_CI_SOURCES", raising=False)
    wheels = tmp_path / "wheels"
    if feature_wheel:
        monkeypatch.setenv("TFDEV_OUTPUT", str(tmp_path))
        wheels = wheels / "toolframe-auth"
        unpacked = tmp_path / "ci-sources" / "toolframe-auth"
        unpacked.mkdir(parents=True)
        (unpacked / "pyproject.toml").touch()
        monkeypatch.setenv("TOOLFRAME_CI_SOURCES", str(unpacked.parent))
    wheels.mkdir(parents=True)
    artifact = wheels / "toolframe_auth-1.0-py3-none-any.whl"
    artifact.write_bytes(b"changed feature wheel")
    entry = {
        "filename": artifact.name,
        "url": f"https://files.pythonhosted.org/packages/{artifact.name}",
        "sha256": "0" * 64,
    }
    (wheels.parent / "selection.json").write_text(
        json.dumps(
            {
                "packages": {"toolframe-auth": {"version": "1.0", "wheel": entry}},
            }
        )
    )
    monkeypatch.setenv("TOOLFRAME_TEST_WHEELHOUSE", str(wheels))
    with pytest.raises(ValueError, match="matching source tree"):
        source_tree("toolframe-auth")
