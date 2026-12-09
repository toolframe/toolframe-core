"""Release validation accepts the architecture names used by launcher CI."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location(
    "release_acceptance_verifier", ROOT / "scripts/verify-release.py"
)
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)
helper = sys.modules["verification_workspace"]


@pytest.mark.parametrize("architecture", ["arm64", "x86_64", "x86_64-rosetta", "AMD64"])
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
    from unittest.mock import Mock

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
