"""Release validation accepts the architecture names used by launcher CI."""

import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location(
    "release_acceptance_verifier", ROOT / "scripts/verify-release.py"
)
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)
helper = sys.modules["verification_workspace"]


@pytest.mark.parametrize("architecture", ["arm64", "x86_64", "x86_64-rosetta"])
def test_missing_binary_preserves_failure_evidence_for_each_architecture(
    tmp_path, monkeypatch, architecture
):
    monkeypatch.setattr(helper, "ROOT", tmp_path)
    monkeypatch.setattr(helper, "idle", lambda path: True)
    monkeypatch.delenv("TOOLFRAME_KEEP_TEST_WORKSPACE", raising=False)
    report = tmp_path / "evidence/release.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify-release.py",
            "--binary",
            str(tmp_path / "missing-binary"),
            "--architecture",
            architecture,
            "--output",
            str(report),
        ],
    )
    with pytest.raises(FileNotFoundError):
        verifier.main()
    (sidecar,) = report.parent.glob("release.json.logs/*/workspace.json")
    summary = json.loads(sidecar.read_text())
    assert summary["status"] == "failed"
    assert "FileNotFoundError" in summary["error"]
    assert Path(summary["path"]).is_dir()


def test_ready_application_can_still_be_activating_an_enabled_plugin(monkeypatch):
    def ready(active):
        return {
            "application": "ready",
            "plugins": [
                {"id": "auth", "active": "auth-id"},
                {"id": "dashboard", "active": active},
                {"id": "disabled", "active": None},
            ],
            "operations": [],
        }

    starting, complete = ready(None), ready("dashboard-id")
    read = Mock(side_effect=[FileNotFoundError("management.token"), starting, complete])
    server = Mock()
    server.poll.return_value = None
    monkeypatch.setattr(verifier.time, "sleep", lambda _: None)
    assert (
        verifier.wait_for_activation(read, {"auth", "dashboard"}, server, "server.log")
        == complete
    )
    assert read.call_count == 3
    with pytest.raises(TimeoutError, match="missing plugins: .*dashboard"):
        verifier.wait_for_activation(
            lambda: starting, {"auth", "dashboard"}, server, "server.log", timeout=0
        )
    starting["operations"] = [{"status": "failed", "id": "activation"}]
    with pytest.raises(RuntimeError, match="activation"):
        verifier.wait_for_activation(
            lambda: starting, {"auth", "dashboard"}, server, "server.log", timeout=0
        )


def unavailable(code):
    body = json.dumps({"error": {"code": code}}).encode()
    return urllib.error.HTTPError("http://localhost/", 503, code, {}, io.BytesIO(body))


@pytest.mark.parametrize("code", ["dependency_unavailable", "plugin_reloading"])
def test_release_checks_service_admission_before_a_single_write(monkeypatch, code):
    monkeypatch.setattr(verifier.time, "sleep", lambda _: None)
    entry = {"value": -2.5}
    request = Mock(
        side_effect=[
            unavailable(code),
            {"count": 0},
            {"version": 1},
            {"count": 1, "entries": [entry]},
        ]
    )
    assert verifier.verify_entry_service(request, offline=False) == entry
    assert [c.args[0].split("/")[-1] for c in request.call_args_list] == [
        "list_entries",
        "list_entries",
        "create_entry",
        "list_entries",
    ]


def test_release_never_retries_a_failed_write():
    request = Mock(side_effect=[{"count": 0}, unavailable("dependency_unavailable")])
    with pytest.raises(urllib.error.HTTPError):
        verifier.verify_entry_service(request, offline=False)
    assert request.call_count == 2


def test_release_fails_on_unrelated_or_persistent_service_errors():
    with pytest.raises(urllib.error.HTTPError):
        verifier.verify_entry_service(
            Mock(side_effect=unavailable("peer_closed")), offline=False
        )
    with pytest.raises(TimeoutError, match="dependency_unavailable"):
        verifier.verify_entry_service(
            Mock(side_effect=unavailable("dependency_unavailable")),
            offline=False,
            timeout=0,
        )


def test_offline_release_reads_the_existing_entry_without_writing():
    entry = {"value": -2.5}
    request = Mock(return_value={"count": 1, "entries": [entry]})
    assert verifier.verify_entry_service(request, offline=True) == entry
    request.assert_called_once()
    assert request.call_args.args[0].endswith("/list_entries")
