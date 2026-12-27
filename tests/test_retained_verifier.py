"""Verify the upgrade probe checks the real backend environment and its saved lock."""

import hashlib
import importlib.util
import platform
import re
import shutil
import sys
import venv
from pathlib import Path
from unittest.mock import Mock, call

import httpx
import pytest

scripts = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(scripts))
spec = importlib.util.spec_from_file_location(
    "retained_verifier", scripts / "verify-retained-plugins.py"
)
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)


def startup_snapshot(state, healthy, *, code=None):
    return {
        "application": "ready",
        "plugins": [{"healthy": i < healthy} for i in range(7)],
        "operations": [
            {
                "kind": "apply",
                "request": {"startup": True},
                "status": state,
                "phase": "private-phase",
                "error": {"code": code, "message": "private-message"},
            }
        ],
    }


def previous_snapshot():
    status = startup_snapshot("succeeded", 7)
    for plugin in status["plugins"]:
        plugin["runtime"] = {"observed": 1000.0}
    return status


def test_fresh_previous_group_needs_no_extra_status_read(monkeypatch):
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 0, 120]
    clock.time.return_value = 1000
    monkeypatch.setattr(verifier, "time", clock)
    ready = previous_snapshot()
    ready["plugins"][0]["runtime"]["observed"] = 980
    get = Mock(return_value=ready)
    assert (
        verifier.wait_for_startup(Mock(poll=lambda: None), "previous", 7, get) is ready
    )
    get.assert_called_once_with("status", timeout=30)
    clock.sleep.assert_not_called()


@pytest.mark.parametrize(
    "runtime",
    [
        {"observed": 979.999},
        {"observed": 970.01},
        {"observed": 1000.001},
        {"observed": "private-value"},
        {"observed": float("nan")},
        {},
        None,
    ],
    ids=[
        "over-budget",
        "near-expiry",
        "future",
        "string",
        "nan",
        "missing",
        "no-runtime",
    ],
)
def test_previous_startup_waits_for_the_whole_group_to_cover_a_probe_interval(
    monkeypatch, runtime
):
    clock = Mock()
    clock.monotonic.return_value = 0
    clock.time.return_value = 1000
    monkeypatch.setattr(verifier, "time", clock)
    stale = previous_snapshot()
    stale["plugins"][-1]["runtime"] = runtime
    refreshed = previous_snapshot()
    get = Mock(side_effect=[stale, refreshed])
    assert (
        verifier.wait_for_startup(Mock(poll=lambda: None), "previous", 7, get)
        is refreshed
    )
    assert get.call_args_list == [call("status", timeout=30)] * 2
    clock.sleep.assert_called_once_with(0.2)


def test_previous_stale_observations_do_not_restart_the_startup_deadline(monkeypatch):
    clock = Mock()
    clock.monotonic.side_effect = [0, 119.852, 119.99, 120]
    clock.time.return_value = 1000
    monkeypatch.setattr(verifier, "time", clock)
    stale = previous_snapshot()
    stale["plugins"][2]["runtime"]["observed"] = 971
    get = Mock(return_value=stale)
    with pytest.raises(TimeoutError, match="observations=stale"):
        verifier.wait_for_startup(Mock(poll=lambda: None), "previous", 7, get)
    get.assert_called_once_with("status", timeout=pytest.approx(0.148))
    clock.sleep.assert_called_once_with(pytest.approx(0.01))


@pytest.mark.parametrize(
    ("state", "code", "visible"),
    [
        ("failed", "package_command_failed", "package_command_failed"),
        ("failed_recovered", "health_failed", "health_failed"),
        ("cancelled", "private-code", "unknown"),
    ],
)
def test_terminal_startup_failure_is_immediate_and_sanitized(
    monkeypatch, state, code, visible
):
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 120]
    monkeypatch.setattr(verifier, "time", clock)
    get = Mock(return_value=startup_snapshot(state, 7, code=code))
    with pytest.raises(RuntimeError) as failure:
        verifier.wait_for_startup(Mock(poll=lambda: None), "previous", 7, get)
    assert state in str(failure.value)
    assert f"code={visible}" in str(failure.value)
    assert "private" not in str(failure.value)
    get.assert_called_once_with("status", timeout=30)
    clock.sleep.assert_not_called()


def test_upgrade_waits_for_healthy_workers_and_all_pending_operations(monkeypatch):
    clock = Mock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(verifier, "time", clock)
    unrelated = startup_snapshot("succeeded", 6)
    unrelated["operations"][0]["request"] = {}
    pending = startup_snapshot("succeeded", 6)
    pending["operations"].append({"kind": "reload", "status": "queued"})
    ready = startup_snapshot("succeeded", 6)
    ready["application"] = "not_ready"  # Entry Register is still disabled.
    ready["operations"].extend(startup_snapshot("failed", 0)["operations"])
    get = Mock(
        side_effect=[
            httpx.ConnectError("private-error"),
            unrelated,
            startup_snapshot("running", 6),
            startup_snapshot("succeeded", 5),
            pending,
            ready,
        ]
    )
    assert (
        verifier.wait_for_startup(Mock(poll=lambda: None), "upgraded", 6, get) is ready
    )


def test_startup_fails_if_core_exits_before_status_is_available():
    get = Mock()
    with pytest.raises(RuntimeError, match="previous Core exited during startup"):
        verifier.wait_for_startup(Mock(poll=lambda: 1), "previous", 7, get)
    get.assert_not_called()


@pytest.mark.parametrize("returned_at", [120.0, 120.754])
def test_startup_rejects_a_healthy_reply_at_or_after_the_deadline(
    monkeypatch, returned_at
):
    clock = Mock()
    clock.monotonic.side_effect = [0, 119.852, returned_at, returned_at]
    clock.time.return_value = 1000
    monkeypatch.setattr(verifier, "time", clock)
    get = Mock(return_value=previous_snapshot())
    with pytest.raises(TimeoutError, match="previous startup timed out"):
        verifier.wait_for_startup(Mock(poll=lambda: None), "previous", 7, get)
    get.assert_called_once_with("status", timeout=pytest.approx(0.148))
    clock.sleep.assert_not_called()


def test_startup_accepts_a_healthy_reply_within_the_remaining_budget(monkeypatch):
    clock = Mock()
    clock.monotonic.side_effect = [0, 119.852, 119.999]
    monkeypatch.setattr(verifier, "time", clock)
    ready = startup_snapshot("succeeded", 6)
    get = Mock(return_value=ready)
    assert (
        verifier.wait_for_startup(Mock(poll=lambda: None), "upgraded", 6, get) is ready
    )
    get.assert_called_once_with("status", timeout=pytest.approx(0.148))
    clock.sleep.assert_not_called()


@pytest.mark.parametrize(
    ("response", "progress"),
    [
        (startup_snapshot("running", 0), "healthy=0/7, pending=1"),
        (startup_snapshot("succeeded", 6), "healthy=6/7, pending=0"),
        (httpx.ReadTimeout("private-response"), "status unavailable"),
    ],
)
def test_startup_timeout_uses_one_deadline_and_only_safe_progress(
    monkeypatch, response, progress
):
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 0, 119.9, 119.9, 120]
    monkeypatch.setattr(verifier, "time", clock)
    get = Mock(side_effect=[response, response])
    with pytest.raises(TimeoutError) as failure:
        verifier.wait_for_startup(Mock(poll=lambda: None), "previous", 7, get)
    assert progress in str(failure.value)
    assert "private" not in str(failure.value)
    assert get.call_args_list == [
        call("status", timeout=30),
        call("status", timeout=pytest.approx(0.1)),
    ]
    assert clock.sleep.call_args_list == [call(0.2), call(pytest.approx(0.1))]


def test_previous_entry_is_written_once_before_checking_the_installed_sdk(
    monkeypatch, tmp_path
):
    events = Mock()
    events.post.return_value = httpx.Response(200)
    events.environment.return_value = {
        "sdk_version": "0.4.1",
        "sdk_wheel_sha256": "abc",
    }
    monkeypatch.setattr(verifier, "entry_register_candidate", events.candidate)
    monkeypatch.setattr(verifier, "entry_register_environment", events.environment)
    original = {"active_status": {"environment": "live"}}
    with pytest.raises(ValueError, match="SDK from its host"):
        verifier.save_previous_entry(events, tmp_path, original, ("0.4.1", "different"))
    assert events.mock_calls == [
        call.post(
            "/_toolframe/v1/services/entry-register/entry-register.entries/create_entry",
            json={"label": "Retained upgrade row", "value": 42},
        ),
        call.candidate(tmp_path),
        call.environment(tmp_path, events.candidate.return_value, "live"),
    ]


@pytest.mark.parametrize(
    ("stage", "operation"), [("previous", "create_entry"), ("upgraded", "list_entries")]
)
@pytest.mark.parametrize(
    ("body", "code"),
    [
        (
            b'{"error":{"code":"dependency_unavailable","message":"private"}}',
            "dependency_unavailable",
        ),
        (b'{"error":{"code":"private-code"}}', "unknown"),
        (b'{"error":{"code":["private"]}}', "unknown"),
        (b"private body", "unknown"),
        (b'{"error":{"code":"peer_closed"}}' + b" " * 4096, "unknown"),
    ],
    ids=["known", "unlisted", "non-string", "invalid-json", "oversized"],
)
def test_entry_failure_is_sanitized_without_replaying_the_post(
    stage, operation, body, code
):
    client = Mock()
    client.post.return_value = httpx.Response(
        503,
        content=body,
        extensions={"reason_phrase": b"private reason"},
        request=httpx.Request("POST", "https://private.invalid/path?token=private"),
    )
    with pytest.raises(RuntimeError) as failure:
        verifier.entry_request(client, stage)
    assert str(failure.value) == (
        f"Entry Register {stage} {operation} failed with HTTP 503 (code={code})"
    )
    client.post.assert_called_once()


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (httpx.ReadTimeout("private request"), "unknown"),
        (Mock(status_code="private status"), "unknown"),
        (httpx.Response(401, json={"error": {"code": "peer_closed"}}), "401"),
    ],
    ids=["transport", "invalid-status", "non-503"],
)
def test_entry_request_never_exposes_untrusted_failure_details(failure, status):
    client = Mock()
    client.post.side_effect = [failure]
    with pytest.raises(RuntimeError) as caught:
        verifier.entry_request(client, "previous")
    assert str(caught.value) == (
        f"Entry Register previous create_entry failed with HTTP {status} (code=unknown)"
    )
    assert caught.value.__context__ is None
    client.post.assert_called_once()


def test_entry_request_rejects_an_unknown_stage_without_sending_it():
    client = Mock()
    with pytest.raises(ValueError, match="^Unknown Entry Register stage$"):
        verifier.entry_request(client, "private stage")
    client.post.assert_not_called()


def test_entry_request_keeps_the_upgraded_public_route_and_response():
    client = Mock()
    client.post.return_value = httpx.Response(200, json={"count": 1})
    assert verifier.entry_request(client, "upgraded").json() == {"count": 1}
    client.post.assert_called_once_with(
        "/api/entry-register/entry-register.entries/list_entries", json={}
    )


@pytest.mark.parametrize(
    ("system", "machine", "wheel_only"),
    [
        ("Darwin", "x86_64", True),
        ("Darwin", "arm64", False),
        ("Linux", "x86_64", False),
        ("Linux", "aarch64", False),
    ],
)
def test_only_previous_intel_macos_workers_get_a_caio_wheel(
    tmp_path, monkeypatch, system, machine, wheel_only
):
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    sdk = {
        "filename": "toolframe_sdk-0.4.1-py3-none-any.whl",
        "url": "https://files.pythonhosted.org/packages/toolframe_sdk-0.4.1-py3-none-any.whl",
        "sha256": "b" * 64,
    }
    env = {"UV_CONSTRAINT": "/existing constraint.txt"}
    previous = tmp_path / "previous-index"
    actual = verifier.previous_worker_env(env, previous, sdk)
    assert env == {"UV_CONSTRAINT": "/existing constraint.txt"}
    assert actual == {
        **env,
        "UV_INDEX": previous.as_uri(),
        "UV_INDEX_STRATEGY": "first-index",
    }
    sdk_page = (previous / "toolframe-sdk/index.html").read_text()
    assert f"{sdk['url']}#sha256={sdk['sha256']}" in sdk_page
    caio_page = previous / "caio/index.html"
    assert caio_page.exists() is wheel_only
    if wheel_only:
        (link,) = re.findall(r'href="([^"]+)"', caio_page.read_text())
        assert re.fullmatch(
            r"https://files\.pythonhosted\.org/packages/[a-f0-9/]+/"
            r"caio-0\.13\.0-py3-none-any\.whl#sha256=[0-9a-f]{64}",
            link,
        )
    upgrade = tmp_path / "upgrade-index"
    verifier.index_wheels(upgrade, "toolframe-sdk", [sdk])
    assert (upgrade / "toolframe-sdk/index.html").read_text() == sdk_page
    assert not (upgrade / "caio").exists()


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
    (site_packages,) = directory.glob("lib/python*/site-packages")
    metadata = site_packages / f"toolframe_sdk-{sdk}.dist-info" / "METADATA"
    metadata.parent.mkdir()
    metadata.write_text(f"Metadata-Version: 2.1\nName: toolframe-sdk\nVersion: {sdk}\n")
    (directory / ".ready").write_text(identity)
    path = directory / "pylock.toml"
    path.write_text(lock)
    environment = {
        "id": identity,
        "python": str((directory / "bin/python").relative_to(tmp_path)),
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
            id=updated.name, python=str((updated / "bin/python").relative_to(tmp_path))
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
