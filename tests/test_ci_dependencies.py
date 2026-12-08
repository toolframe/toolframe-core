"""Release source distributions retain their pinned identity and extraction boundary."""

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
    monkeypatch.setattr(validation, "snapshot_core", lambda destination: None)
    monkeypatch.setattr(validation, "prepare_siblings", lambda *args: None)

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


def test_supplied_sdist_matches_published_pin(tmp_path, monkeypatch):
    archive, pin, root = sdist(tmp_path)
    monkeypatch.setenv("TOOLFRAME_CI_SDIST_DIR", str(archive.parent))
    validation.prepare_sdist(root, "toolframe-web", pin)
    assert (root / "workspace/toolframe-web/pyproject.toml").is_file()


def test_corrupt_source_is_rejected_before_extraction(tmp_path, monkeypatch):
    archive, pin, root = sdist(tmp_path)
    archive.write_bytes(archive.read_bytes() + b"changed")
    monkeypatch.setenv("TOOLFRAME_CI_SDIST_DIR", str(archive.parent))
    with pytest.raises(ValueError, match="hash mismatch"):
        validation.prepare_sdist(root, "toolframe-web", pin)
    assert not (root / "sdists").exists()


@pytest.mark.parametrize(
    "name,version", [("another-package", "0.1.0"), ("toolframe-web", "0.2.0")]
)
def test_source_metadata_must_match_pinned_identity(
    tmp_path, monkeypatch, name, version
):
    archive, pin, root = sdist(tmp_path, name=name, version=version)
    monkeypatch.setenv("TOOLFRAME_CI_SDIST_DIR", str(archive.parent))
    with pytest.raises(ValueError, match="identity mismatch"):
        validation.prepare_sdist(root, "toolframe-web", pin)
    assert not (root / "workspace/toolframe-web").exists()


def test_source_cannot_escape_extraction_directory(tmp_path, monkeypatch):
    archive, pin, root = sdist(tmp_path, member="../../escape.toml")
    monkeypatch.setenv("TOOLFRAME_CI_SDIST_DIR", str(archive.parent))
    with pytest.raises(tarfile.FilterError):
        validation.prepare_sdist(root, "toolframe-web", pin)
    assert not (root / "sdists/escape.toml").exists()


def test_changed_index_hash_is_rejected_without_downloading_source(
    tmp_path, monkeypatch
):
    _, pin, root = sdist(tmp_path)
    monkeypatch.delenv("TOOLFRAME_CI_SDIST_DIR", raising=False)
    calls = []

    def request(url, timeout):
        calls.append(url)
        assert timeout == 30
        return io.BytesIO(
            json.dumps(
                {
                    "urls": [
                        {
                            "filename": "toolframe_web-0.1.0.tar.gz",
                            "packagetype": "sdist",
                            "url": "https://files.pythonhosted.org/toolframe_web-0.1.0.tar.gz",
                            "digests": {"sha256": "0" * 64},
                        }
                    ]
                }
            ).encode()
        )

    monkeypatch.setattr(validation.urllib.request, "urlopen", request)
    with pytest.raises(ValueError, match="metadata hash mismatch"):
        validation.prepare_sdist(root, "toolframe-web", pin)
    assert calls == ["https://pypi.org/pypi/toolframe-web/0.1.0/json"]
