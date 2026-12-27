"""Release validation accepts the architecture names used by launcher CI."""

import importlib.util
import io
import json
import sys
import traceback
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


@pytest.mark.parametrize(
    "phase, operation, code",
    [
        ("online", "create_entry", "plugin_reloading"),
        ("online", "list_entries", "peer_closed"),
        ("offline", "list_entries", "dependency_unavailable"),
    ],
)
def test_entry_http_failure_reports_only_safe_fields_once(phase, operation, code):
    fault = {"code": code, "message": "private-message", "details": "/private-path"}
    body = io.BytesIO(json.dumps({"error": fault}).encode())
    error = urllib.error.HTTPError(
        "https://private-host/",
        503,
        "private-reason",
        {"Authorization": "private-token"},
        body,
    )
    post = Mock(side_effect=error)
    payload = {"label": "private-label"} if operation == "create_entry" else {}
    with pytest.raises(RuntimeError) as failed:
        verifier.entry_request(post, operation, payload, offline=phase == "offline")
    post.assert_called_once_with(
        f"/_toolframe/v1/services/entry-register/entry-register.entries/{operation}",
        payload,
    )
    assert body.closed
    assert (
        str(failed.value)
        == f"Entry Register {phase} {operation} failed with HTTP 503 (code={code})"
    )
    assert "private-" not in "".join(traceback.format_exception(failed.value))


@pytest.mark.parametrize(
    "status, body, expected",
    [
        (503, b'{"error":{"code":"private_token"}}', "503"),
        (503, b'{"error":{"code":["private-token"]}}', "503"),
        (503, b'{"error":null}', "503"),
        (503, b"<html>private-token</html>", "503"),
        (503, b'{"error":{"code":"peer_closed"}}' + b" " * 4096, "503"),
        (403, b'{"error":{"code":"peer_closed"}}', "403"),
        ("private-status", b"", "unknown"),
    ],
    ids=("unknown", "array", "null", "html", "oversized", "forbidden", "bad-status"),
)
def test_untrusted_entry_errors_preserve_http_failure(status, body, expected):
    error = urllib.error.HTTPError(
        "private-url", status, "private-reason", {}, io.BytesIO(body)
    )
    post = Mock(side_effect=error)
    with pytest.raises(RuntimeError) as failed:
        verifier.entry_request(post, "list_entries", {}, offline=True)
    post.assert_called_once()
    assert (
        str(failed.value)
        == f"Entry Register offline list_entries failed with HTTP {expected} (code=unknown)"
    )


def test_unreadable_service_error_keeps_the_status_and_bounds_the_read():
    error = urllib.error.HTTPError(
        "private-url", 503, "private-reason", {}, io.BytesIO()
    )
    error.read = Mock(side_effect=TimeoutError("private-timeout"))
    post = Mock(side_effect=error)
    with pytest.raises(RuntimeError, match=r"HTTP 503 \(code=unknown\)") as failed:
        verifier.entry_request(post, "create_entry", {}, offline=False)
    post.assert_called_once()
    error.read.assert_called_once_with(4097)
    assert "private-" not in "".join(traceback.format_exception(failed.value))
