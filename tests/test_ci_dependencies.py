"""CI checks the actual package selection, retained evidence and isolated sources."""

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "ci_validate", Path(__file__).resolve().parents[1] / "scripts/ci/validate.py"
)
validation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validation)


@pytest.mark.parametrize("driver_imports", [True, False])
def test_dedicated_postgres_gate_rejects_skipped_tests(tmp_path, driver_imports):
    # An installed driver with a broken native dependency still has an import spec.
    (tmp_path / "psycopg.py").write_text(
        "" if driver_imports else "import missing_postgres_native_binding"
    )
    (tmp_path / "toolframe_sql_postgres.py").touch()
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_core_state.py").write_text(
        "import pytest\n\ndef test_real_driver():\n    pytest.importorskip('psycopg')\n"
    )
    for name in ("process", "storage_bindings", "mixed_storage"):
        (tests / f"test_{name}.py").write_text("def test_integration():\n    pass\n")
    report = tmp_path / "evidence/postgres.xml"
    script = Path(__file__).resolve().parents[1] / "scripts/ci/check-postgres.py"
    result = subprocess.run(
        [sys.executable, script, "--junitxml", report],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(tmp_path),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "TOOLFRAME_CORE_TEST_ADMIN_DSN": "postgresql://fixture",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert report.is_file()
    assert (result.returncode == 0) == driver_imports, result.stderr
    if not driver_imports:
        assert "reported skipped: test_real_driver" in result.stderr


@pytest.mark.parametrize("fail", [False, True])
def test_validation_preserves_evidence_and_retires_only_successful_scratch(
    tmp_path, monkeypatch, fail
):
    helper = sys.modules["verification_workspace"]
    monkeypatch.setattr(helper, "ROOT", tmp_path)
    monkeypatch.setattr(helper, "idle", lambda path: True)
    monkeypatch.delenv("TOOLFRAME_KEEP_TEST_WORKSPACE", raising=False)
    output = tmp_path / "evidence"
    monkeypatch.setattr(
        sys, "argv", ["validate.py", "--checks", "python", "--output", str(output)]
    )

    def capture(*command, cwd):
        if command == ("uv", "--version"):
            return "uv 0.12.8 (fixture)"
        return "a" * 40 if command[1] == "rev-parse" else ""

    monkeypatch.setattr(validation, "capture", capture)
    monkeypatch.setattr(validation, "prepare_inputs", lambda *args: {})

    def check(root, core, destination, environment, *, skip_lint):
        assert not skip_lint
        (destination / "pytest.xml").write_text("<testsuite/>")
        (root / "check.log").write_text("diagnostics")
        if fail:
            raise subprocess.CalledProcessError(1, ["fixture-check"])
        (destination / "python-dist").mkdir()
        (destination / "python-dist/fixture.whl").write_bytes(b"validated wheel")

    monkeypatch.setattr(validation, "python_checks", check)
    if fail:
        with pytest.raises(subprocess.CalledProcessError):
            validation.main()
    else:
        validation.main()
    report = json.loads((output / "validation.json").read_text())
    assert report["passed"] is not fail
    assert Path(report["workspace"]).exists() is fail
    assert (output / "pytest.xml").is_file()
    assert list((output / "validation.json.logs").glob("*/check.log"))
    if not fail:
        assert (output / "python-dist/fixture.whl").read_bytes() == b"validated wheel"


def sdist(tmp_path, *, version="0.1.0", member="pyproject.toml", name="toolframe-web"):
    content = f'[project]\nname = "{name}"\nversion = "{version}"\n'.encode()
    archive = tmp_path / "toolframe_web-0.1.0.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        info = tarfile.TarInfo(f"toolframe_web-0.1.0/{member}")
        info.size = len(content)
        bundle.addfile(info, io.BytesIO(content))
    pin = {
        "version": "0.1.0",
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
    }
    root = tmp_path / "build"
    (root / "workspace").mkdir(parents=True)
    return archive, pin, root


def test_verified_source_extraction(tmp_path):
    archive, pin, root = sdist(tmp_path)
    from ci.selection import extract_sdist

    target = root / "workspace/toolframe-web"
    extract_sdist(archive, "toolframe-web", pin["version"], target)
    assert (target / "pyproject.toml").is_file()


@pytest.mark.parametrize(
    "name,version", [("another-package", "0.1.0"), ("toolframe-web", "0.2.0")]
)
def test_source_metadata_must_match_selected_identity(tmp_path, name, version):
    archive, _, root = sdist(tmp_path, name=name, version=version)
    from ci.selection import extract_sdist

    target = root / "workspace/toolframe-web"
    with pytest.raises(ValueError, match="identity mismatch"):
        extract_sdist(archive, "toolframe-web", "0.1.0", target)
    assert not target.exists()


def test_source_cannot_escape_extraction_directory(tmp_path):
    archive, _, root = sdist(tmp_path, member="../../escape.toml")
    from ci.selection import extract_sdist

    with pytest.raises(tarfile.FilterError):
        extract_sdist(
            archive, "toolframe-web", "0.1.0", root / "workspace/toolframe-web"
        )
    assert not (root / "escape.toml").exists()


@pytest.mark.parametrize("unavailable", ["", "wheel", "sdist", "wrong-hash"])
def test_selection_requires_two_available_verified_pypi_files(monkeypatch, unavailable):
    from ci import selection

    name, version = "toolframe-auth", "1.2.3"
    wheel = "toolframe_auth-1.2.3-py3-none-any.whl"
    source = "toolframe_auth-1.2.3.tar.gz"
    prefix = "https://files.pythonhosted.org/packages/"
    digest = "a" * 64

    def compile_lock(command, *, cwd, env, check, stderr, text):
        assert check
        assert "--no-sources" in command
        assert (
            cwd / "constraints.txt"
        ).read_text() == f"toolframe-core @ {selection.ROOT.as_uri()}\n"
        assert command[command.index("--prerelease") + 1] == "disallow"
        assert (
            command[command.index("--default-index") + 1] == "https://pypi.org/simple"
        )
        assert command[-1].read_text().splitlines() == [
            "toolframe-sdk==0.4.2",
            "toolframe-auth>=1.2",
        ]
        (cwd / "pylock.toml").write_text(
            f'[[packages]]\nname = "{name}"\nversion = "{version}"\n'
            f'sdist = {{ url = "{prefix}{source}", hashes = {{ sha256 = "{digest}" }} }}\n'
            f'wheels = [{{ url = "{prefix}{wheel}", hashes = {{ sha256 = "{digest}" }} }}]\n'
        )

    def published(url):
        assert url == f"https://pypi.org/pypi/{name}/{version}/json"
        return json.dumps(
            {
                "urls": [
                    {
                        "filename": filename,
                        "yanked": unavailable == kind,
                        "url": prefix + filename,
                        "digests": {
                            "sha256": "b" * 64
                            if unavailable == "wrong-hash"
                            else digest
                        },
                    }
                    for kind, filename in [("wheel", wheel), ("sdist", source)]
                ]
            }
        )

    monkeypatch.setattr(selection.subprocess, "run", compile_lock)
    monkeypatch.setattr(selection, "download", published)
    requirements = ["toolframe-sdk==0.4.2", "toolframe-auth>=1.2"]
    if unavailable:
        with pytest.raises(ValueError, match="unavailable or yanked"):
            selection.resolve_environment(requirements, {name})
    else:
        assert selection.resolve_environment(requirements, {name})[name]["wheel"] == {
            "filename": wheel,
            "url": prefix + wheel,
            "sha256": digest,
        }


def test_modified_distribution_stops_the_shared_download(tmp_path, monkeypatch):
    from ci import selection

    package = {"version": "1.0"}
    for kind, suffix in (("wheel", "-py3-none-any.whl"), ("sdist", ".tar.gz")):
        filename = "toolframe_auth-1.0" + suffix
        package[kind] = {
            "filename": filename,
            "url": "https://files.pythonhosted.org/" + filename,
            "sha256": hashlib.sha256(b"selected bytes").hexdigest(),
        }
        (tmp_path / (kind + "s")).mkdir()
    monkeypatch.setattr(selection, "download", lambda url: b"changed bytes")
    with pytest.raises(ValueError, match="hash mismatch"):
        selection.fetch_files(tmp_path, {"toolframe-auth": package})
    assert not any((tmp_path / "wheels").iterdir())
    assert not any((tmp_path / "sdists").iterdir())


def test_resolve_keeps_worker_extras_and_freezes_transitive_first_party_wheels(
    monkeypatch,
):
    from ci import selection

    assert (
        selection.with_extra("toolframe-auth[existing]>=0.3", "backend")
        == "toolframe-auth[backend,existing]>=0.3"
    )
    prefix = "https://files.pythonhosted.org/packages/"
    frozen = {"toolframe-sdk": {"version": "0.4.2"}}
    resolved = ("toolframe-auth", "toolframe-transitive")
    digest = "b" * 64

    def uv_compile(command, *, cwd, env, check, stderr, text):
        assert command[-1].read_text() == "toolframe-auth[backend]>=0.3\n"
        assert "toolframe-sdk==0.4.2" in (cwd / "constraints.txt").read_text()
        assert (
            f"toolframe-core @ {selection.ROOT.as_uri()}"
            in (cwd / "constraints.txt").read_text()
        )
        assert "UV_DEFAULT_INDEX" not in env
        assert "PIP_INDEX_URL" not in env
        packages = [
            '[[packages]]\nname = "toolframe-sdk"\nversion = "0.4.2"',
            '[[packages]]\nname = "toolframe-core"\nversion = "9.0"',
        ]
        for name in resolved:
            stem = name.replace("-", "_") + "-1.0"
            packages.append(
                f'[[packages]]\nname = "{name}"\nversion = "1.0"\n'
                f'sdist = {{url = "{prefix}{stem}.tar.gz", hashes = {{sha256 = "{digest}"}}}}\n'
                f'wheels = [{{url = "{prefix}{stem}-py3-none-any.whl", hashes = {{sha256 = "{digest}"}}}}]'
            )
        (cwd / "pylock.toml").write_text("\n".join(packages))

    def pypi(url):
        name = url.split("/")[-3]
        assert name in resolved
        stem = name.replace("-", "_") + "-1.0"
        return json.dumps(
            {
                "urls": [
                    {
                        "filename": stem + suffix,
                        "url": prefix + stem + suffix,
                        "yanked": False,
                        "digests": {"sha256": digest},
                    }
                    for suffix in (".tar.gz", "-py3-none-any.whl")
                ]
            }
        )

    monkeypatch.setenv("UV_DEFAULT_INDEX", "https://unused.invalid")
    monkeypatch.setenv("PIP_INDEX_URL", "https://unused.invalid")
    monkeypatch.setattr(selection.subprocess, "run", uv_compile)
    monkeypatch.setattr(selection, "download", pypi)
    records = selection.resolve_environment(
        ["toolframe-auth[backend]>=0.3"], {"toolframe-auth"}, frozen
    )
    assert set(records) == set(resolved)
    assert records["toolframe-transitive"]["sdist"]["sha256"] == digest


def test_shared_dashboard_backtracks_when_the_newest_page_backend_is_incompatible(
    monkeypatch,
):
    from ci import selection

    page = "toolframe-page"
    sdk = "toolframe-sdk==0.4.2"
    calls = []

    def solve(requirements, names, frozen):
        assert names == {page}
        calls.append(requirements)
        if page in frozen:
            if frozen[page]["version"] == "1.1":
                raise selection.NoCompatibleVersion("page 1.1 backend needs SDK 0.5")
            return {}
        return {page: {"version": "1.0" if f"{page}!=1.1" in requirements else "1.1"}}

    monkeypatch.setattr(selection, "resolve_environment", solve)
    chosen = selection.resolve_cohort({page: f"{page}>=1"}, [page], "ui", {}, sdk)
    assert chosen[page]["version"] == "1.0"
    assert calls == [
        [sdk, f"{page}[ui]>=1"],
        [sdk, f"{page}[backend]>=1"],
        [sdk, f"{page}[ui]>=1", f"{page}!=1.1"],
        [sdk, f"{page}[backend]>=1"],
    ]
