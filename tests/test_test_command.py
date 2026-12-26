"""Exercise the installed adapter boundary with actual, independent wheels."""

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from test_package_selection import make_wheel

from toolframe_core import cli, testing
from toolframe_core.process import group_exists

_SUCCESS = {
    "schema_version": 1,
    "status": "passed",
    "exit_code": 0,
    "summary": "Ready",
    "log_directory": None,
}


def adapter(directory, body, *, name="example-adapter", version="1.0", **kwargs):
    dist = name.replace("-", "_")
    return make_wheel(
        directory,
        name,
        version,
        assets={
            f"{dist}-{version}.dist-info/entry_points.txt": (
                "[console_scripts]\ntoolframe-test-adapter = independent:main\n"
            ),
            "independent.py": (
                "import json, os, signal, subprocess, sys, time\n"
                "from pathlib import Path\n"
                "def main():\n"
                "    assert len(sys.argv) == 1\n"
                "    request = json.load(sys.stdin)\n"
                "    cwd = Path(request['cwd'])\n"
                f"    result = {_SUCCESS!r}\n"
                + textwrap.indent(textwrap.dedent(body), "    ")
            ),
        },
        **kwargs,
    )


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    plugin = tmp_path / "plugin with spaces 中文"
    plugin.mkdir()
    (plugin / "pyproject.toml").write_text('[project]\nname = "example"\n')
    monkeypatch.chdir(plugin)
    monkeypatch.setenv("TOOLFRAME_OFFLINE", "1")
    monkeypatch.delenv("TOOLFRAME_WHEELHOUSE", raising=False)
    return plugin


def test_independent_wheel_uses_current_core_without_application_or_testkit(
    plugin, tmp_path, monkeypatch, capsys
):
    app = tmp_path / "real app"
    app.mkdir()
    (app / "toolframe.toml").write_text("invalid = [")
    (app / ".env").write_text("DB_PASSWORD=private-sentinel")
    (plugin / ".env").write_text("DB_PASSWORD=private-sentinel")
    monkeypatch.setattr(cli, "ConfigFile", lambda *_: pytest.fail("opened an app"))
    for key in (
        "TOOLFRAME_CORE_STATE_DSN",
        "TOOLFRAME_PLUGIN__APP__SECRET",
        "TOOLFRAME_CORE_STATE_BACKEND",
        "TOOLFRAME_TRACING_ENABLED",
        "PYTHONPATH",
        "DATABASE_URL",
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "UV_INDEX_URL",
        "AWS_SECRET_ACCESS_KEY",
    ):
        monkeypatch.setenv(key, "private-sentinel")
    uv = tmp_path / "renamed uv"
    uv.symlink_to(shutil.which("uv"))
    monkeypatch.setenv("TOOLFRAME_UV", str(uv))
    directory = tmp_path / "wheel house"
    wheel = adapter(
        directory,
        """
        from importlib.util import find_spec
        assert find_spec("toolframe_core") is None
        assert find_spec("toolframe_testkit") is None
        assert "private-sentinel" not in str(os.environ)
        assert os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
        assert not Path(".env").exists()
        assert Path.cwd() != cwd
        assert Path(request["core_command"][0]).is_absolute()
        subprocess.run([*request["core_command"], "--version"], check=True, capture_output=True)
        logs = Path(request["output_directory"]) / "this-run"
        logs.mkdir(parents=True)
        (logs / "request.json").write_text(json.dumps(request))
        (logs / "root").write_text(os.environ["HOME"])
        print("private-sentinel", file=sys.stderr)
        result.update(log_directory=str(logs), plugin_id="example", checks=["ready"],
                      stdout="private-sentinel", password="private-sentinel")
        print(json.dumps(result))
    """,
    )
    extra = tmp_path / "more wheels"
    extra.mkdir()
    monkeypatch.setenv("TOOLFRAME_WHEELHOUSE", str(directory))
    selector = "test file.py::test_ready"
    (plugin / "test file.py").touch()
    source = make_wheel(directory, "test-plugin", "1.0")
    assert (
        cli.main(
            [
                "--home",
                str(app),
                "--json",
                "test",
                str(source),
                "--adapter",
                str(wheel),
                "--timeout",
                "12.5",
                "--pytest",
                selector,
                "--output-directory",
                "my logs",
                "--find-links",
                "../more wheels",
                "--find-links",
                "../wheel house",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert not captured.err and "private-sentinel" not in captured.out
    logs = plugin / "my logs/this-run"
    assert json.loads(captured.out) == {
        **_SUCCESS,
        "log_directory": str(logs),
        "plugin_id": "example",
        "checks": ["ready"],
    }
    request = json.loads((logs / "request.json").read_text())
    assert request == {
        "schema_version": 1,
        "source": str(source),
        "cwd": str(plugin),
        "core_command": [sys.executable, "-I", "-m", "toolframe_core.cli"],
        "timeout": 12.5,
        "pytest": selector,
        "find_links": [str(extra), str(directory)],
        "output_directory": str(plugin / "my logs"),
        "uv": str(uv),
    }
    assert not Path((logs / "root").read_text()).exists()
    assert sorted(file.name for file in app.iterdir()) == [".env", "toolframe.toml"]
    assert not (plugin / ".toolframe").exists()


def test_default_loads_only_the_pinned_extra_on_demand(plugin, monkeypatch, capsys):
    directory = plugin / "wheels"
    make_wheel(directory, "extra-marker", "1", assets={"extra_marker.py": ""})
    make_wheel(directory, "toolframe-testkit", "9.9")
    adapter(
        directory,
        """
        import extra_marker
        assert request["source"] == str(cwd)
        assert request["pytest"] is None and request["timeout"] == 120
        assert request["output_directory"] == str(cwd / "build/toolframe-testkit")
        print(json.dumps(result))
    """,
        name="toolframe-testkit",
        version="0.3.0",
        extras=["pytest"],
        requires=["extra-marker; extra == 'pytest'"],
    )
    monkeypatch.setenv("TOOLFRAME_WHEELHOUSE", "wheels")
    assert cli.main(["test"]) == 0
    assert capsys.readouterr().out == "Ready\n"
    assert not (plugin / ".toolframe").exists()


@pytest.mark.parametrize("spec", ["other-adapter", "other-adapter==1.0"])
def test_selected_index_package_propagates_failure_without_fallback(
    plugin, spec, capsys
):
    adapter(
        plugin / "links",
        """
        print(json.dumps(dict(result, status="failed", exit_code=1, summary="One failed")))
        return 1
    """,
        name="other-adapter",
    )
    assert cli.main(["test", "--find-links", "links", "--adapter", spec, "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == dict(
        _SUCCESS, status="failed", exit_code=1, summary="One failed"
    )


def test_missing_testkit_and_unselected_scripts_fail_closed(
    plugin, monkeypatch, capsys
):
    assert cli.main(["test", "--json"]) == 2
    message = json.loads(capsys.readouterr().out)["summary"]
    assert "toolframe-testkit[pytest]==0.3.0" in message and "--find-links" in message
    directory = plugin / "links"
    adapter(directory, "print(json.dumps(result))")
    make_wheel(directory, "no-entry", "1.0", requires=["example-adapter"])
    global_script = directory / "toolframe-test-adapter"
    global_script.write_text(f'#!/bin/sh\ntouch "{plugin / "wrong-script"}"\n')
    global_script.chmod(0o755)
    monkeypatch.setenv("PATH", str(directory) + os.pathsep + os.environ["PATH"])
    assert (
        cli.main(["test", "--find-links", "links", "--adapter", "no-entry", "--json"])
        == 2
    )
    assert "console script" in json.loads(capsys.readouterr().out)["summary"]
    assert not (plugin / "wrong-script").exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ["missing.whl"],
        ["--timeout", "0"],
        ["--timeout", "nan"],
        ["--timeout", "inf"],
        ["--timeout", "private-sentinel"],
        ["--find-links", "missing"],
        ["--adapter", "unknown.whl"],
        ["--adapter", "a[pytest]"],
        ["--adapter", "a>=1"],
        ["--adapter", "a==1.*"],
        ["--adapter=--system"],
        ["--adapter", "https://example.invalid/private-sentinel.whl"],
        ["--pytest", "missing.py"],
        ["--pytest", "-p"],
        ["--pytest=-k"],
        ["--pytest=@args"],
        ["--pytest", ".", "--pytest", "."],
        ["--pytest", ""],
        ["--not-an-option", "private-sentinel"],
    ],
)
def test_invalid_options_are_safe_json_before_install(plugin, arguments, capsys):
    assert cli.main(["test", *arguments, "--json"]) == 2
    captured = capsys.readouterr()
    assert not captured.err and "private-sentinel" not in captured.out
    result = json.loads(captured.out)
    assert result["status"] == "error" and result["exit_code"] == 2
    assert result["summary"] and result["log_directory"] is None


def test_other_commands_and_help_need_no_test_environment(plugin, monkeypatch, capsys):
    monkeypatch.setenv("TOOLFRAME_UV", "missing-private-sentinel")
    with pytest.raises(SystemExit) as help_exit:
        cli.main(["test", "--help"])
    assert help_exit.value.code == 0
    assert "--pytest" in capsys.readouterr().out
    assert cli.main(["test", "--json"]) == 2
    result = capsys.readouterr()
    assert "TOOLFRAME_UV" in result.out and "private-sentinel" not in result.out
    assert cli.main(["init", "--json"]) == 0
    assert (plugin / "toolframe.toml").is_file()


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": True},
        {"schema_version": 1.0},
        {"schema_version": 2},
        {"status": "unknown"},
        {"status": []},
        {"status": "failed"},
        {"exit_code": False},
        {"exit_code": 1},
        {"exit_code": 0.0},
        {"summary": ["Ready"]},
        {"summary": " "},
        {"summary": "token=private-sentinel"},
        {"summary": 'config: {"db_password": "private-sentinel"}'},
        {"summary": r"config: {\"api_key\":\"private-sentinel\"}"},
        {"summary": "'Authorization': 'Basic private-sentinel'"},
        {"summary": '"dsn" = "private-sentinel"'},
        {"summary": "Bearer private-sentinel"},
        {"summary": "oops\nprivate-sentinel"},
        {"summary": "x" * 513},
        {"log_directory": "."},
        {"log_directory": {}},
        {"log_directory": "/logs/\nprivate-sentinel"},
        {"checks": {}},
        {"checks": ["ready", {"token": "private-sentinel"}]},
        {"checks": ["ready", ""]},
        {"checks": ["secret=private-sentinel"]},
        {"plugin_id": ["example"]},
        {"plugin_id": " "},
    ],
)
def test_rejects_unsafe_or_inconsistent_adapter_fields(change):
    with pytest.raises(testing._TestError, match="Invalid toolframe-test-adapter"):
        testing._response(json.dumps({**_SUCCESS, **change}).encode(), 0)


def _nested_message(payload, depth=2):
    text = json.dumps(payload)
    for _ in range(depth):
        text = json.dumps({"message": text})
    return text


@pytest.mark.parametrize("as_json", [True, False])
@pytest.mark.parametrize(
    "change",
    [
        {"summary": "CI saw passphrase=private-sentinel"},
        {"checks": ["ready", 'config: {"access_token": "private-sentinel"}']},
        {"plugin_id": "'API-Key' = 'private-sentinel'"},
        {"log_directory": '/logs/"client_secret":"private-sentinel"/run'},
        {
            "summary": _nested_message(
                {"headers": {"aUthORIZatioN": "Basic private-sentinel"}}
            )
        },
        {"checks": ["ready", _nested_message({"passphrase": "private-sentinel"}, 3)]},
        {"plugin_id": _nested_message({"client_secret": "private-sentinel"})},
        {"log_directory": "/logs/" + _nested_message({"dsn": "private-sentinel"}, 5)},
    ],
    ids=[
        "summary",
        "checks",
        "plugin_id",
        "log_directory",
        "nested-summary",
        "nested-checks",
        "nested-plugin-id",
        "nested-log-directory",
    ],
)
def test_credential_in_any_report_field_rejects_the_whole_reply(
    plugin, change, as_json, capsys
):
    wheel = adapter(plugin / "links", f"print(json.dumps(result | {change!r}))")
    args = ["test", "--adapter", str(wheel)]
    code = cli.main([*args, "--json"] if as_json else args)
    out, err = capsys.readouterr()
    assert "private-sentinel" not in out + err
    assert code == 2
    if as_json:
        assert not err
        result = json.loads(out)
        assert result == dict(
            _SUCCESS, status="error", exit_code=2, summary=result["summary"]
        )
        assert "Invalid toolframe-test-adapter" in result["summary"]
    else:
        assert not out and "Invalid toolframe-test-adapter" in err


@pytest.mark.parametrize("as_json", [True, False])
def test_safe_references_to_credential_names_survive_the_protocol(
    plugin, as_json, capsys
):
    details = _nested_message(
        {"header": "Authorization", "scopes": ["token", "password"], "status": 401}
    )
    reply = dict(
        _SUCCESS,
        summary=f"Password checks passed. {details} See logs.",
        plugin_id="token-validator",
        checks=["API key validation", "Passphrase checks", "安裝成功"],
        log_directory=str(plugin / "secret checks"),
    )
    wheel = adapter(plugin / "links", f"print(json.dumps({reply!r}))")
    args = ["test", "--adapter", str(wheel)]
    assert cli.main([*args, "--json"] if as_json else args) == 0
    out, err = capsys.readouterr()
    assert not err
    if as_json:
        assert json.loads(out) == reply
    else:
        assert out == f"{reply['summary']}\nLogs: {reply['log_directory']}\n"


@pytest.mark.parametrize("status,code", [("timeout", 124), ("interrupted", 130)])
def test_fallback_diagnostic_never_prints_credentials_in_its_path(
    plugin, status, code, monkeypatch, capsys
):
    async def abort(arguments):
        return testing._report(status, "Stopped")

    monkeypatch.setattr(testing, "_run", abort)
    parent = plugin / "passphrase=private-sentinel"
    assert cli.main(["test", "--output-directory", str(parent), "--json"]) == code
    out, err = capsys.readouterr()
    assert "private-sentinel" not in out + err
    assert json.loads(out)["log_directory"] is None


@pytest.mark.parametrize(
    "body",
    [
        'print("private-sentinel")',
        'print(json.dumps(result))\nprint("private-sentinel")',
        "print(json.dumps(result))\nreturn 1",
        'del result["log_directory"]\nprint(json.dumps(result))',
        'sys.stdout.buffer.write(b"\\xff")',
        'print("x" * 65537)',
    ],
)
def test_bad_adapter_never_leaks_process_output(plugin, body, capsys):
    wheel = adapter(
        plugin / "links", 'print("private-sentinel", file=sys.stderr)\n' + body
    )
    assert cli.main(["test", "--adapter", str(wheel), "--json"]) == 2
    captured = capsys.readouterr()
    assert not captured.err and "private-sentinel" not in captured.out
    assert "Invalid toolframe-test-adapter" in json.loads(captured.out)["summary"]


@pytest.mark.parametrize("stage", ["install", "adapter", "cooperative"])
@pytest.mark.parametrize("interrupt", [True, False])
def test_deadline_and_ctrl_c_reap_owned_processes(plugin, stage, interrupt):
    marker = plugin / "running.json"
    body = f"""
        if {stage != "cooperative"!r}:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            Path({str(marker)!r}).write_text(json.dumps([os.getpid(), child.pid, os.environ["HOME"]]))
            print("private-sentinel", file=sys.stderr)
            time.sleep(60)
        except KeyboardInterrupt:
            child.terminate()
            child.wait()
            logs = Path(request["output_directory"]) / "interrupted-run"
            logs.mkdir(parents=True)
            (logs / "summary.log").write_text("App stopped")
            print(json.dumps(dict(result, status="interrupted", exit_code=130,
                                  log_directory=str(logs), summary="App stopped")))
            sys.exit(130)
    """
    env = os.environ.copy()
    if stage == "install":
        fake_uv = plugin / "uv"
        fake_uv.write_text(
            f"#!{sys.executable}\nimport os, json, sys, subprocess, signal, time\nfrom pathlib import Path\n"
            + textwrap.dedent(body)
        )
        fake_uv.chmod(0o755)
        env["TOOLFRAME_UV"] = str(fake_uv)
    wheel = adapter(plugin / "links", body)
    command = [
        sys.executable,
        "-I",
        "-m",
        "toolframe_core.cli",
        "test",
        "--json",
        "--adapter",
        str(wheel),
        "--timeout",
        "30" if interrupt else "1.5",
    ]
    with subprocess.Popen(
        command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        try:
            deadline = time.monotonic() + 10
            while (
                not marker.exists()
                and time.monotonic() < deadline
                and process.poll() is None
            ):
                time.sleep(0.02)
            if interrupt:
                process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=12)
        finally:
            if process.poll() is None:
                process.kill()
    assert not stderr and b"private-sentinel" not in stdout
    status, code = ("interrupted", 130) if interrupt else ("timeout", 124)
    assert process.returncode == code, stdout
    result = json.loads(stdout)
    assert result["status"] == status
    logs = Path(result["log_directory"])
    assert logs.parent == plugin / "build/toolframe-testkit"
    if stage == "cooperative":
        assert (logs / "summary.log").read_text() == "App stopped"
        if interrupt:
            assert result["summary"] == "App stopped"
    else:
        assert (logs / "status.log").read_text().strip() == status
    pid, child, root = json.loads(marker.read_text())
    assert not Path(root).exists()
    assert not group_exists(pid)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)
