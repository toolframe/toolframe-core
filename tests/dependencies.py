"""Select the actual wheel and source tree used by each Core integration fixture."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from functools import cache
from pathlib import Path

from packaging.utils import parse_wheel_filename

CORE = Path(__file__).resolve().parents[1]
ROOT = CORE.parent
BUILD = CORE / "build/package-fixtures"
sys.path.append(str(CORE / "scripts/ci"))
from selection import (
    checked_record,
    download,
    extract_sdist,
    file_hash,
    resolve_directory,
    resolve_environment,
    verify_directory,
)


def isolated():
    return bool(
        os.environ.get("TFDEV_OUTPUT") or os.environ.get("TOOLFRAME_TEST_WHEELHOUSE")
    )


@cache
def published_selection(output):
    # Each run shares one PyPI selection across all of its fixtures. tfdev sets
    # a fresh output directory for each verification and may supply overrides.
    directory = output / "core-test-pypi"
    if not (directory / "selection.json").exists():
        resolve_directory(directory)
    else:
        verify_directory(directory)
    return directory


def wheel(name):
    feature = os.environ.get("TFDEV_OUTPUT")
    if feature:
        directory = Path(feature) / "wheels" / name
        candidates = json.loads(os.environ.get("TFDEV_REPOSITORIES", "{}"))
        if directory.is_dir() or name in candidates:
            selected = list(directory.glob(name.replace("-", "_") + "-*.whl"))
            assert len(selected) == 1, f"Expected one feature wheel for {name}"
            return selected[0]
    if supplied := os.environ.get("TOOLFRAME_TEST_WHEELHOUSE"):
        directory = Path(supplied)
    else:
        assert feature, "Supply a fixture wheelhouse or a tfdev verification output"
        assert name != "toolframe-core", "Supply the candidate Core wheel"
        directory = published_selection(Path(feature)) / "wheels"
    selected = list(directory.glob(name.replace("-", "_") + "-*.whl"))
    assert len(selected) == 1, f"Expected one selected wheel for {name} in {directory}"
    return selected[0]


def wheelhouse():
    return wheel("toolframe-sdk").parent if isolated() else ROOT / "toolframe-sdk/dist"


def source(name):
    return str(wheel(name)) if isolated() else str(ROOT / name)


def source_tree(name):
    if not isolated():
        return ROOT / name
    selected = json.loads(os.environ.get("TFDEV_REPOSITORIES", "{}"))
    if name in selected:
        return Path(selected[name])
    if name == "toolframe-core":
        return CORE
    feature = os.environ.get("TFDEV_OUTPUT")
    sources = os.environ.get("TOOLFRAME_CI_SOURCES")
    # A feature wheel overrides the CI wheel whose sdist was unpacked here.
    if sources and not (feature and (Path(feature) / "wheels" / name).is_dir()):
        directory = Path(sources) / name
        assert (directory / "pyproject.toml").is_file(), (
            f"Missing selected sdist for {name}"
        )
        return directory
    artifact = wheel(name)
    output = Path(os.environ.get("TFDEV_OUTPUT", BUILD))
    return published_source(name, artifact, file_hash(artifact), output)


@cache
def published_source(name, artifact, checksum, output):
    # An explicitly supplied wheel can belong to an older published release.
    # A feature wheel with different bytes needs its matching feature checkout.
    selection = artifact.parent.parent / "selection.json"
    if selection.is_file():
        release = json.loads(selection.read_text())["packages"][name]
    else:
        version = parse_wheel_filename(artifact.name)[1]
        release = resolve_environment([f"{name}=={version}"], {name})[name]
    selected_wheel = checked_record(name, release, "wheel")
    if (
        selected_wheel["filename"] != artifact.name
        or selected_wheel["sha256"] != checksum
    ):
        raise ValueError(f"Supply the matching source tree for {artifact.name}")
    sdist = checked_record(name, release, "sdist")
    target = output / "core-test-sources" / name / sdist["sha256"]
    if not (target / "pyproject.toml").is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            if selection.is_file():
                archive = selection.parent / "sdists" / sdist["filename"]
            else:
                archive = Path(tmp) / sdist["filename"]
                archive.write_bytes(download(sdist["url"]))
            if file_hash(archive) != sdist["sha256"]:
                raise ValueError(f"Unexpected sdist hash for {name}")
            extract_sdist(archive, name, release["version"], target)
    return target


def authoring_source(name):
    """Authoring discovery only accepts wheels, including in source-based CI."""
    if isolated():
        return source(name)
    checkout = CORE if name == "toolframe-core" else ROOT / name
    destination = BUILD / "authoring" / name
    destination.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "uv",
            "build",
            "--no-sources",
            "--wheel",
            "--out-dir",
            str(destination),
            str(checkout),
        ],
        check=True,
        capture_output=True,
    )
    choices = list(destination.glob("*.whl"))
    assert len(choices) == 1, f"Ambiguous authoring wheel for {name}"
    return str(choices[0])
