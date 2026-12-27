"""Check the native runner cache boundary and unconditional launcher validation."""

import importlib.util
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "cargo_cache", ROOT / "scripts/ci/cargo_cache.py"
)
cache = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cache)
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/launcher.yml").read_text())
JOB = WORKFLOW["jobs"]["launcher"]
STEPS = JOB["steps"]


def step(name):
    return next(item for item in STEPS if item.get("name") == name)


def test_cache_invalidates_for_the_build_recipe_and_compilers(tmp_path):
    for name in cache.INPUTS:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, path)
    tools = ["rustc 1", "cargo 1", "cc 1", "sdk 1"]
    env = {"CARGO_INCREMENTAL": "0", "MACOSX_DEPLOYMENT_TARGET": "12.0"}
    original = cache.fingerprint(tmp_path, env, tools)
    for name in ("Cargo.lock", "Cargo.toml", "packaging/launcher/pyproject.toml"):
        path = tmp_path / name
        previous = path.read_bytes()
        path.write_bytes(previous + b"\n# changed\n")
        assert cache.fingerprint(tmp_path, env, tools) != original
        path.write_bytes(previous)
    for flag in (
        "RUSTFLAGS",
        "MACOSX_DEPLOYMENT_TARGET",
        "CARGO_PROFILE_RELEASE_LTO",
        "CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER",
        "CARGO_INCREMENTAL",
        "CARGO_TARGET_DIR",
        "CARGO_HOME",
    ):
        assert cache.fingerprint(tmp_path, {**env, flag: "new"}, tools) != original
    assert cache.fingerprint(tmp_path, env, ["rustc 2", *tools[1:]]) != original
    (tmp_path / "src").mkdir()
    (tmp_path / "src/main.rs").write_text("fn main() {}")
    assert (
        cache.fingerprint(tmp_path, {**env, "GITHUB_TOKEN": "secret"}, tools)
        == original
    )
    (tmp_path / ".cargo").mkdir()
    (tmp_path / ".cargo/config.toml").write_text("[build]\njobs=4\n")
    assert cache.fingerprint(tmp_path, env, tools) != original


def test_cache_paths_match_the_native_and_container_builds():
    assert WORKFLOW["permissions"] == {"contents": "read"}
    assert (
        "github.event.pull_request.head.repo.full_name == github.repository"
        in JOB["env"]["CACHE_ALLOWED"]
    )
    debug, release = [
        item for item in STEPS if item.get("uses", "").startswith("actions/cache@")
    ]
    for item, profile in ((debug, "debug"), (release, "release")):
        assert re.fullmatch(r"actions/cache@[0-9a-f]{40}", item["uses"])
        assert item["if"] == "env.CACHE_ALLOWED == 'true'"
        assert item["continue-on-error"] is True
        assert item["with"].keys() == {"key", "path"}
        key = item["with"]["key"]
        assert all(
            field in key
            for field in (
                "runner.os",
                "matrix.runner",
                "matrix.target",
                profile,
                "steps.cargo.outputs.hash",
            )
        )
    assert "steps.manylinux.outputs.image" in release["with"]["key"]
    assert JOB["env"]["CARGO_HOME"] == "${{ github.workspace }}/build/cargo/home"
    assert JOB["env"]["CARGO_TARGET_DIR"] == "${{ github.workspace }}/build/cargo/wheel"
    verify = step("Verify the launcher source")
    assert (
        verify["env"]["CARGO_TARGET_DIR"] == "${{ github.workspace }}/build/cargo/tests"
    )
    parts = (".fingerprint", "build", "deps")
    assert set(debug["with"]["path"].splitlines()) == {
        "build/cargo/home/registry/cache",
        "build/cargo/home/registry/index",
        *(f"build/cargo/tests/debug/{part}" for part in parts),
    }
    assert set(release["with"]["path"].splitlines()) == {
        f"build/cargo/wheel/{prefix}release/{part}"
        for part in parts
        for prefix in ("", "${{ matrix.target }}/")
    }
    image = step("Resolve the native manylinux image")
    assert image["if"] == "matrix.manylinux != 'off'"
    assert "RepoDigests" in image["run"]
    build = step("Build the native wheel")
    assert build["with"]["container"] == "${{ steps.manylinux.outputs.image }}"
    assert build["with"]["rust-toolchain"] == "${{ env.TOOLFRAME_RUST }}"
    assert build["with"]["before-script-linux"] == (
        'export CARGO_HOME="$GITHUB_WORKSPACE/build/cargo/home"'
    )
    assert build["with"]["args"].startswith("--release --locked ")
    ordered = [
        debug,
        verify,
        step("Prepare native sources and acceptance dependencies"),
        image,
        release,
        step("Require a fresh launcher build"),
        build,
        step("Remove workspace products before caching dependencies"),
        step("Export the identical GitHub Release executable"),
        step("Check metadata and exercise the installed wheel"),
    ]
    assert [item for item in STEPS if item in ordered] == ordered
    assert all(
        "if" not in item for item in ordered if item not in [debug, release, image]
    )
    assert all(
        not item.get("continue-on-error")
        for item in ordered
        if item not in [debug, release]
    )


def test_manylinux_image_matches_each_native_linux_target(tmp_path):
    image = step("Resolve the native manylinux image")
    targets = JOB["strategy"]["matrix"]["include"]
    assert {item["target"] for item in targets} == {
        "aarch64-apple-darwin",
        "x86_64-apple-darwin",
        "aarch64-unknown-linux-gnu",
        "x86_64-unknown-linux-gnu",
    }
    for item in targets:
        target = item["target"]
        if target.endswith("apple-darwin"):
            assert item["manylinux"] == "off"
            continue
        output = tmp_path / target
        env = {
            **os.environ,
            "MANYLINUX": item["manylinux"],
            "TOOLFRAME_TARGET": target,
            "GITHUB_OUTPUT": str(output),
        }
        calls = subprocess.check_output(
            ["bash", "-ec", 'docker() { echo "$@"; }\n' + image["run"]],
            cwd=tmp_path,
            env=env,
            text=True,
        )
        expected = f"quay.io/pypa/manylinux_2_28_{target.split('-')[0]}:latest"
        assert calls.strip() == f"pull {expected}"
        assert output.read_text().startswith(
            f"image inspect {expected} --format image="
        )


@pytest.mark.parametrize("hit", ["true", "false", ""])
def test_cache_hits_rebuild_the_workspace_and_misses_drop_partial_restores(
    tmp_path, hit
):
    # Execute the actual workflow shell with a recording Cargo command.
    env = {
        **os.environ,
        "CACHE_HIT": hit,
        "CARGO_HOME": str(tmp_path / "build/cargo/home"),
        "TOOLFRAME_RUST": "1.94.1",
        "TOOLFRAME_TARGET": "aarch64-unknown-linux-gnu",
    }
    paths = [tmp_path / "build/cargo" / name for name in ("tests", "home", "wheel")]
    for path in paths:
        path.mkdir(parents=True)
        (path / "partial").touch()
    script = "\n".join(
        step(name)["run"]
        for name in (
            "Verify the launcher source",
            "Require a fresh launcher build",
            "Remove workspace products before caching dependencies",
        )
    )
    calls = subprocess.check_output(
        ["bash", "-ec", 'cargo() { echo "$@"; }\n' + script],
        cwd=tmp_path,
        env=env,
        text=True,
    ).splitlines()
    assert (tmp_path / "build/cargo/home").is_dir()
    assert all((path / "partial").exists() == (hit == "true") for path in paths)
    test = "+1.94.1 test --locked"
    clean = "+1.94.1 clean --frozen --workspace"
    release = clean + " --release --target aarch64-unknown-linux-gnu"
    if hit == "true":
        assert calls == [
            "+1.94.1 clean --locked --workspace",
            test,
            clean,
            release,
            release,
        ]
    else:
        assert calls == [test, clean, release]
