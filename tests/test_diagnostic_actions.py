import json
from copy import deepcopy

import httpx
import pytest
from test_cli import install_client
from toolframe_sdk import PluginError

from toolframe_core import cli
from toolframe_core.config import ConfigFile
from toolframe_core.diagnostic_actions import annotate_operation, explain
from toolframe_core.diagnostics import diagnose_plugins


@pytest.mark.parametrize(
    ("code", "exit_code", "kind", "expected"),
    [
        ("configuration_invalid", 2, "apply", None),
        ("dependency_unavailable", 3, "reload", None),
        ("migration_required", 3, "reload", ["migrate", "plan", "demo"]),
        ("stale_plan", 5, "reload", ["plan", "--action", "reload", "--id", "demo"]),
        ("stale_plan", 5, "migrate-apply", ["migrate", "plan", "demo"]),
        ("forward_repair_required", 4, "migrate-apply", None),
    ],
)
def test_existing_operation_snapshots_and_read_only_actions(
    tmp_path, monkeypatch, capsys, code, exit_code, kind, expected
):
    home = tmp_path / "separate app"
    ConfigFile(home).initialize()
    error = {
        "code": code,
        "message": "Existing reason",
        "details": {"plugin_id": "demo"},
        "next_step": "Existing advice",
    }
    old = {
        "id": "a" * 32,
        "status": "failed",
        "kind": kind,
        "target": "demo",
        "error": error,
    }
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        return httpx.Response(
            200,
            json=old
            if "operations" in request.url.path
            else {"plugins": [], "diagnoses": []},
        )

    install_client(monkeypatch, handler)
    assert (
        cli.main(["--home", str(home), "operation", "status", old["id"], "--json"])
        == exit_code
    )
    value = json.loads(capsys.readouterr().out)
    snapshot = deepcopy(value)
    actions = snapshot["error"].pop("actions")
    assert snapshot["error"].pop("location") == {"plugin_id": "demo"}
    assert snapshot == old
    check = actions[0]
    assert check["argv"][:3] == ["toolframe", "--home", str(home)]
    assert check["required_scopes"] == ["system.plugins.read"]
    assert check["purpose"] and not check["changes_state"]
    assert cli.main(check["argv"][1:]) == (
        exit_code if "operation" in check["argv"] else 0
    )
    assert len(requests) == 2 and not (home / ".toolframe").exists()
    if expected:
        assert actions[1]["argv"][3:-1] == expected
        assert actions[1]["changes_state"]
        assert actions[1]["required_scopes"] == [
            "system.migrations.manage"
            if expected[0] == "migrate"
            else "system.plugins.manage"
        ]
    else:
        assert len(actions) == 1


def test_configuration_does_not_echo_input_or_fabricate_locations(tmp_path):
    config = ConfigFile(tmp_path)
    config.path.write_text(
        '[application]\nid="app"\nport="https://user:secret@localhost?token=sensitive-test-value"\n'
    )
    with pytest.raises(PluginError) as invalid:
        config.read()
    value = invalid.value.as_dict()
    explain(value, tmp_path)
    assert value["location"] == {"file": "toolframe.toml", "key": "application.port"}
    assert "secret" not in str(value) and "sensitive-test-value" not in str(value)
    config.path.write_text('password = ["sensitive-test-value", invalid')
    with pytest.raises(PluginError) as malformed:
        config.read()
    value = malformed.value.as_dict()
    explain(value, tmp_path)
    assert value["location"] == {
        "file": "toolframe.toml"
    } and "sensitive-test-value" not in str(value)
    value = {
        "code": "config_invalid",
        "details": {
            "path": ["count"],
            "plugin_id": "demo",
            "source": "TOOLFRAME_PLUGIN__DEMO__COUNT",
        },
    }
    explain(value, tmp_path)
    assert value["location"] == {
        "plugin_id": "demo",
        "environment": "TOOLFRAME_PLUGIN__DEMO__COUNT",
    }


def test_actions_do_not_reuse_untrusted_arguments_or_values(tmp_path):
    value = {
        "kind": "reload",
        "id": "--help",
        "target": "--version",
        "error": {
            "code": "stale_plan",
            "message": "Bearer hidden https://account:sensitive-test-value@example.org",
            "details": {"plugin_id": "https://user:pass@host"},
        },
    }
    annotate_operation(value, tmp_path)
    error = value["error"]
    assert (
        "hidden" not in error["message"]
        and "sensitive-test-value" not in error["message"]
    )
    assert "location" not in error and len(error["actions"]) == 1
    assert error["actions"][0]["argv"] == [
        "toolframe",
        "--home",
        str(tmp_path),
        "status",
        "--json",
    ]


def test_forward_repair_uses_known_owner_only_and_is_not_a_pending_migration(
    tmp_path, capsys
):
    snapshot = {"nodes": [{"id": "demo"}], "edges": []}
    diagnoses = diagnose_plugins(
        snapshot,
        [],
        forward_repair={
            "schemas": [
                {"owner": "demo", "sql": "sensitive-test-value"},
                {"owner": "unknown"},
            ]
        },
    )
    (repair,) = diagnoses
    assert repair["code"] == "forward_repair_required" and repair["plugin_id"] == "demo"
    assert "sensitive-test-value" not in str(repair)
    explain(repair, tmp_path)
    cli._explain_status({"diagnoses": diagnoses})
    printed = capsys.readouterr().out
    assert "read only" in printed and "system.plugins.read" in printed
    assert "migrate plan" not in printed and "forward_repair" in printed
