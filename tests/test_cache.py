"""Public cache maintenance, always with private caches and application homes."""

import fcntl
import json
import os
import subprocess
import sys

import pytest

from toolframe_core import cli
from toolframe_core.config import HostLock


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "app"
    home.mkdir()
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "shared"))
    monkeypatch.setenv("TOOLFRAME_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.delenv("UV_LINK_MODE", raising=False)
    monkeypatch.delenv("UV_NO_CACHE", raising=False)
    return home


def populate_uv(path):
    # Use uv's real cache markers, versioned buckets and lock file.
    subprocess.run(
        [
            os.environ.get("TOOLFRAME_UV", "uv"),
            "--offline",
            "--no-config",
            "pip",
            "list",
            "--python",
            sys.executable,
            "--cache-dir",
            path,
        ],
        stdout=subprocess.DEVNULL,
        check=True,
    )
    return write(path / "archive-v0" / "fixture" / "module.py")


def write(path, content=b"keep"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def clean(home, capsys, *options, code=0):
    result = cli.main(["--home", str(home), "cache", "clean", *options, "--json"])
    output = capsys.readouterr()
    assert result == code, output
    return json.loads(output.out)


def test_default_preview_and_repeated_apply(home, capsys):
    root = home / ".toolframe"
    uv = populate_uv(root / "uv-cache")
    shared = populate_uv(home.parent / "shared")
    cache = root / "authoring/prepare-cache"
    web = [
        write(cache / "downloads" / ("a" * 64)),
        write(cache / "tailwind" / ("b" * 64 + ".css")),
        write(cache / "tailwind" / ("b" * 64 + ".sha256")),
        write(root / "web-build-cache/downloads" / ("c" * 64)),
    ]
    retained = [
        shared,
        write(cache / "another-provider" / ("d" * 64)),
        write(cache / "downloads/notes"),
        write(cache / "tailwind/unknown.css"),
        write(root / "web-build-cache/archive.zip"),
        write(root / "artifacts/wheel.whl"),
        write(root / "environments/active/.ready"),
        write(root / "sources/plugin"),
        write(root / "source-resolutions/receipt.json"),
        write(root / "authoring/resolutions/receipt.json"),
        write(home / "toolframe.lock"),
        write(home / "toolframe.toml"),
        write(home / "data/assets/index.html"),
        write(home.parent / "runtime/uv/uv"),
    ]
    preview = clean(home, capsys)
    assert preview["mode"] == "preview"
    assert {row["kind"] for row in preview["targets"]} == {"uv", "web"}
    assert (
        sum(t["estimated_bytes"] for t in preview["targets"] if t["kind"] == "web")
        == 16
    )
    assert all(p.exists() for p in [uv, *web])
    assert not (root / "host.lock").exists()
    applied = clean(home, capsys, "--apply")
    assert applied["mode"] == "apply"
    assert not any(p.exists() for p in [uv, *web])
    assert all(p.read_bytes() == b"keep" for p in retained)
    repeated = clean(home, capsys, "--apply")
    assert all(t["status"] in ("empty", "skipped") for t in repeated["targets"])


def test_uv_missing_never_falls_back_to_shared(home, capsys):
    shared = populate_uv(home.parent / "shared")
    report = clean(home, capsys, "uv", "--apply")
    assert report["targets"][0]["status"] == "skipped"
    assert str(home.parent / "shared") in json.dumps(report)
    assert shared.exists()
    assert not (home / ".toolframe").exists()


def test_shared_is_exclusive_and_warns(home, capsys):
    shared = populate_uv(home.parent / "shared")
    local = populate_uv(home / ".toolframe/uv-cache")
    web = write(home / ".toolframe/web-build-cache/downloads" / ("e" * 64))
    assert cli.main(["--home", str(home), "cache", "clean", "--shared-uv"]) == 0
    text = capsys.readouterr().out
    assert "uvx" in text and "other projects" in text and "--apply" in text
    assert str(home.parent / "shared") in text
    assert shared.exists()
    for target in ("uv", "web"):
        with pytest.raises(SystemExit, match="2"):
            cli.main(
                [
                    "--home",
                    str(home),
                    "cache",
                    "clean",
                    target,
                    "--shared-uv",
                    "--apply",
                ]
            )
    assert all(p.exists() for p in (web, local, shared))
    report = clean(home, capsys, "--shared-uv", "--apply")
    assert [t["kind"] for t in report["targets"]] == ["shared-uv"]
    assert not shared.exists()
    assert local.exists() and web.exists()


@pytest.mark.parametrize("kind", ["uv", "web"])
def test_single_target_preserves_other_kind(home, capsys, kind):
    uv = populate_uv(home / ".toolframe/uv-cache")
    web = write(home / ".toolframe/authoring/prepare-cache/downloads" / ("a" * 64))
    clean(home, capsys, kind, "--apply")
    assert uv.exists() == (kind == "web")
    assert web.exists() == (kind == "uv")


def test_running_home_and_uv_lock(home, capsys):
    root = home / ".toolframe"
    uv = populate_uv(root / "uv-cache")
    web = write(root / "web-build-cache/downloads" / ("e" * 64))
    lock = HostLock(home)
    lock.acquire()
    try:
        clean(home, capsys)
        clean(home, capsys, "--apply", code=4)
        assert uv.exists() and web.exists()
    finally:
        lock.close()
    with (root / "uv-cache/.lock").open("rb") as lease:
        fcntl.flock(lease, fcntl.LOCK_SH)
        clean(home, capsys, "uv", "--apply", code=4)
        assert uv.exists()


async def test_standalone_web_build_blocks_cleanup(home, capsys, monkeypatch):
    from toolframe_core import web_build
    from toolframe_core.config import ConfigFile
    from toolframe_core.packages import Packages

    cache = write(home / ".toolframe/authoring/prepare-cache/downloads" / ("a" * 64))

    async def building(self, source, *, authoring, watch=None):
        assert watch is None
        clean(home, capsys, "web")
        blocked = clean(home, capsys, "web", "--apply", code=4)
        assert "build" in blocked["targets"][0]["reason"]
        assert cache.exists()
        return {
            "artifact": str(write(home / ".toolframe/artifacts/demo.whl")),
            "artifact_hash": "fixture",
        }

    monkeypatch.setattr(Packages, "_capture", building)
    result = await web_build.prepare(ConfigFile(home), home / "plugin")
    clean(home, capsys, "web", "--apply")
    assert not cache.exists()
    assert (home / result["wheel"]).read_bytes() == b"keep"


@pytest.mark.parametrize(
    "relative",
    [
        ".toolframe",
        ".toolframe/uv-cache",
        ".toolframe/authoring",
        ".toolframe/authoring/prepare-cache",
        ".toolframe/authoring/prepare-cache/downloads",
        ".toolframe/web-build-cache/tailwind",
    ],
)
def test_reject_redirected_directories_before_removal(home, capsys, relative):
    other = home.parent / "other"
    external = write(other / ("a" * 64))
    redirected = home / relative
    redirected.parent.mkdir(parents=True, exist_ok=True)
    redirected.symlink_to(other, target_is_directory=True)
    if relative not in (".toolframe", ".toolframe/uv-cache"):
        local = populate_uv(home / ".toolframe/uv-cache")
    report = clean(home, capsys, "--apply", code=4)
    assert any(t["status"] == "blocked" for t in report["targets"])
    assert external.read_bytes() == b"keep"
    assert redirected.is_symlink()
    if relative not in (".toolframe", ".toolframe/uv-cache"):
        assert local.exists()


def test_symlinked_installation_retains_uv_cache(home, capsys, monkeypatch):
    root = home / ".toolframe"
    original = populate_uv(root / "uv-cache")
    link = root / "environments/test/lib/module.py"
    link.parent.mkdir(parents=True)
    link.symlink_to(original)
    clean(home, capsys, "uv", "--apply", code=4)
    assert link.read_bytes() == b"keep"
    link.unlink()
    monkeypatch.setenv("UV_LINK_MODE", "symlink")
    clean(home, capsys, "uv", "--apply", code=4)
    assert original.exists()


def test_shared_selection_cannot_clear_an_application_cache(home, capsys, monkeypatch):
    cache = home / ".toolframe/uv-cache"
    original = populate_uv(cache)
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    clean(home, capsys, "--shared-uv", "--apply", code=4)
    assert original.exists()


@pytest.mark.parametrize("kind", ["uv", "--shared-uv"])
def test_clean_uv_content_addressed_files(home, capsys, kind):
    cache = home / ".toolframe/uv-cache" if kind == "uv" else home.parent / "shared"
    archive = populate_uv(cache)
    cached = write(cache / "files-v0/ab/cdef")
    installed = home / "installed.py"
    installed.hardlink_to(cached)

    preview = clean(home, capsys, kind)["targets"][0]
    assert preview["status"] == "planned"
    assert preview["estimated_bytes"] >= archive.stat().st_size + cached.stat().st_size
    assert cached.exists()
    assert clean(home, capsys, kind, "--apply")["targets"][0]["status"] == "cleaned"
    assert not cached.exists() and not archive.exists()
    assert installed.read_bytes() == b"keep"


@pytest.mark.parametrize("kind", ["uv", "--shared-uv"])
def test_reject_redirected_uv_files_bucket(home, capsys, kind):
    cache = home / ".toolframe/uv-cache" if kind == "uv" else home.parent / "shared"
    archive = populate_uv(cache)
    external = write(home / "data/record")
    (cache / "files-v0").symlink_to(external.parent, target_is_directory=True)
    row = clean(home, capsys, kind, "--apply", code=4)["targets"][0]
    assert row["status"] == "blocked"
    assert external.read_bytes() == b"keep" and archive.exists()


@pytest.mark.parametrize("kind", ["uv", "--shared-uv"])
@pytest.mark.parametrize("entry", ["toolframe.toml", "files-v1/record", "files-v0"])
def test_unrecognized_cache_directory_is_retained(home, capsys, kind, entry):
    cache = home / ".toolframe/uv-cache" if kind == "uv" else home.parent / "shared"
    original = write(cache / "archive-v0/fixture/record")
    clean(home, capsys, kind, "--apply", code=4)
    assert original.exists()
    populate_uv(cache)
    unrelated = write(cache / entry)
    clean(home, capsys, kind, "--apply", code=4)
    assert unrelated.exists() and original.exists()


def test_preview_with_json_at_each_level_and_no_implicit_apply(
    home, capsys, monkeypatch
):
    monkeypatch.chdir(home)
    web = write(home / ".toolframe/web-build-cache/downloads" / ("a" * 64))
    for argv in (
        ["--json", "cache", "clean", "web"],
        ["cache", "--json", "clean", "web"],
        ["cache", "clean", "web", "--json"],
    ):
        assert cli.main(argv) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["mode"] == "preview"
        assert any(row["estimated_bytes"] == 4 for row in report["targets"])
        assert "offline" in report["warnings"][0]
    with pytest.raises(SystemExit, match="2"):
        cli.main(["cache", "clean", "web", "--app"])
    assert web.exists()


@pytest.mark.parametrize("kind", ["uv", "--shared-uv"])
def test_cache_with_only_a_retained_uv_lock_is_empty(home, capsys, kind):
    cache = home / ".toolframe/uv-cache" if kind == "uv" else home.parent / "shared"
    lease = write(cache / ".lock", b"")
    for args in ([], ["--apply"]):
        row = clean(home, capsys, kind, *args)["targets"][0]
        assert (row["status"], row["estimated_bytes"]) == ("empty", 0)
        assert lease.exists()


def test_no_uv_executable_required_to_clear_web_only(home, capsys, monkeypatch):
    monkeypatch.setenv("TOOLFRAME_UV", str(home / "missing-uv"))
    web = write(home / ".toolframe/authoring/prepare-cache/downloads" / ("a" * 64))
    result = clean(home, capsys, "--apply")
    assert result["targets"][0]["status"] == "skipped"
    assert not web.exists()


def test_web_file_symlink_and_linked_host_lock_are_preserved(home, capsys):
    root = home / ".toolframe"
    unrelated = write(home / "data/record")
    bucket = root / "authoring/prepare-cache/downloads"
    expected = write(bucket / ("a" * 64))
    link = bucket / ("b" * 64)
    link.symlink_to(unrelated)
    clean(home, capsys, "web", "--apply", code=4)
    assert link.is_symlink() and expected.exists()
    link.unlink()
    (root / "host.lock").unlink(missing_ok=True)
    (root / "host.lock").hardlink_to(unrelated)
    clean(home, capsys, "web", "--apply", code=4)
    assert expected.exists()
    assert unrelated.read_bytes() == b"keep"
