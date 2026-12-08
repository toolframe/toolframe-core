"""Application selection, startup diagnostics and recovery at the public CLI."""

import asyncio
import json
import signal
import socket
import sys
from types import SimpleNamespace

import pytest
from test_host import fixture_source

from toolframe_core import __version__, cli
from toolframe_core.config import ConfigFile, PluginRequest
from toolframe_core.foreground import console_logging, print_startup
from toolframe_core.host import Host


@pytest.mark.parametrize("nested_app", [False, True])
def test_uninitialized_cwd_is_rejected_without_creating_runtime(
    tmp_path, monkeypatch, capsys, nested_app
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TOOLFRAME_CORE_STATE_BACKEND", raising=False)
    if nested_app:
        ConfigFile(tmp_path / ".local/app").initialize(name="Another application")
    monkeypatch.setattr(cli, "_serve", lambda *args, **kwargs: 0)

    assert cli.main(["serve"]) == 2
    error = json.loads(capsys.readouterr().err)["error"]
    assert error["code"] == "application_not_initialized"
    assert error["details"]["home"] == str(tmp_path)
    assert error["details"]["configuration"] == str(tmp_path / "toolframe.toml")
    assert "toolframe init" in error["message"]
    assert "--home" in error["message"]
    assert not (tmp_path / ".toolframe").exists()
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / ".agents").exists()


def test_uninitialized_explicit_home_is_not_created(tmp_path, monkeypatch, capsys):
    home = tmp_path / "chosen app"
    monkeypatch.delenv("TOOLFRAME_CORE_STATE_BACKEND", raising=False)
    monkeypatch.setattr(cli, "_serve", lambda *args, **kwargs: 0)
    assert cli.main(["--home", str(home), "serve"]) == 2
    assert "application_not_initialized" in capsys.readouterr().err
    assert not home.exists()


@pytest.mark.parametrize("explicit_home", [False, True])
@pytest.mark.parametrize("verbose", [False, True])
def test_startup_identifies_selected_home_and_configuration(
    tmp_path, monkeypatch, capsys, explicit_home, verbose
):
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "chosen app 中文" if explicit_home else tmp_path
    config = ConfigFile(home)
    application = config.initialize(name="Selected application", port=0).application
    original = config.path.read_bytes()
    observed = []

    async def main_loop(server):
        observed.append(server.servers[0].sockets[0].getsockname()[1])

    monkeypatch.setattr(cli.uvicorn.Server, "main_loop", main_loop)
    arguments = ["--home", str(home), "serve"] if explicit_home else ["serve"]
    if verbose:
        arguments.append("--verbose")
    assert cli.main(arguments) == 0
    (port,) = observed
    output = capsys.readouterr()
    assert output.out.splitlines()[:3] == [
        f"{application.name} · Toolframe Core {__version__}",
        f"http://127.0.0.1:{port}",
        "Enabled plugins  none",
    ]
    assert ("Application home " + str(home) in output.out) == verbose
    assert (str(config.path) in output.out) == verbose
    assert (application.id in output.out) == verbose
    assert ("status --check" in output.out) == verbose
    assert ("Started server process" in output.err) == verbose
    assert "\x1b[" not in output.out + output.err
    assert "Application not ready" not in output.err
    assert config.path.read_bytes() == original
    if explicit_home:
        assert not (tmp_path / ".toolframe").exists()
        assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("missing", [False, True])
def test_existing_application_keeps_management_recovery(
    tmp_path, monkeypatch, capsys, missing
):
    config = ConfigFile(tmp_path)
    application = config.initialize(name="Retained application", port=0).application

    async def prepare():
        host = await Host.create(tmp_path)
        try:
            await host.start()
        finally:
            await host.close()

    asyncio.run(prepare())
    if missing:
        config.path.unlink()
    else:
        config.path.write_text("invalid = [")
    observed = []

    async def main_loop(server):
        observed.append(server.started)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.uvicorn.Server, "main_loop", main_loop)
    assert cli.main(["serve", "-v"]) == 0
    output = capsys.readouterr()
    assert observed == [True]
    assert application.id in output.out
    assert "Enabled plugins  unavailable" in output.out
    assert "Application not ready" in output.err
    assert "management recovery" in output.err.lower()
    assert (tmp_path / ".toolframe/endpoint.json").is_file()
    assert config.path.exists() is not missing


def test_explicit_remote_journal_can_recover_without_local_config(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOOLFRAME_CORE_STATE_BACKEND", "postgresql")
    monkeypatch.setenv("TOOLFRAME_CORE_DATABASE_URL", "postgresql://example/core")
    monkeypatch.setenv("TOOLFRAME_CORE_APPLICATION_ID", "remote-app")
    monkeypatch.setenv("TOOLFRAME_CORE_NODE_ID", "test-node")
    started = []
    monkeypatch.setattr(
        cli, "_serve", lambda config, **kwargs: started.append(config.home) or 0
    )
    assert cli.main(["--home", str(tmp_path), "serve"]) == 0
    assert started == [tmp_path]
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize(
    "args", [["-v"], ["--verbose"], ["serve", "-v"], ["serve", "--verbose"]]
)
def test_verbose_entry_points(tmp_path, monkeypatch, args):
    ConfigFile(tmp_path).initialize()
    calls = []
    monkeypatch.setattr(
        cli, "_serve", lambda config, **options: calls.append(options) or 0
    )
    assert cli.main(["--home", str(tmp_path), *args]) == 0
    assert calls == [{"listen_host": None, "verbose": True}]


@pytest.mark.parametrize("args", [["serve"], ["-v"]])
async def test_sigint_stops_after_cleanup_without_traceback(tmp_path, args):
    ConfigFile(tmp_path).initialize(name="Console test", port=0)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "toolframe_core.cli",
        *args,
        cwd=tmp_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(30):
            summary = await process.stdout.readuntil(b"Ctrl+C to stop\n")
            process.send_signal(signal.SIGINT)
            stopped, errors = await process.communicate()
        assert process.returncode == 0, errors.decode()
        assert b"Enabled plugins  none" in summary
        assert stopped.decode().splitlines() == ["Stopping…", "Stopped."]
        assert b"Traceback" not in errors and b"KeyboardInterrupt" not in errors
        assert (b"Started server process" in errors) == (args == ["-v"])
        assert b"\x1b[" not in summary + stopped + errors
        host = await Host.create(tmp_path)
        await host.close()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


def test_bind_failure_does_not_announce_listener_or_clean_stop(tmp_path, capsys):
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        ConfigFile(tmp_path).initialize(port=occupied.getsockname()[1])
        with pytest.raises(SystemExit) as failure:
            cli.main(["--home", str(tmp_path), "serve"])
    assert failure.value.code != 0
    output = capsys.readouterr()
    assert "ERROR" in output.err
    assert "Ctrl+C to stop" not in output.out and "Stopped." not in output.out


def test_shutdown_failure_is_visible_and_exits_nonzero(tmp_path, monkeypatch, capsys):
    ConfigFile(tmp_path).initialize(port=0)
    close = Host.close

    async def fail_once(host):
        await close(host)
        monkeypatch.setattr(Host, "close", close)
        raise RuntimeError("cleanup failed")

    async def main_loop(server):
        return

    monkeypatch.setattr(Host, "close", fail_once)
    monkeypatch.setattr(cli.uvicorn.Server, "main_loop", main_loop)
    assert cli.main(["--home", str(tmp_path), "serve"]) == 4
    output = capsys.readouterr()
    assert "cleanup failed" in output.err
    assert "Stopped." not in output.out


def test_enabled_list_and_failed_startup_in_quiet_mode(tmp_path, capsys, monkeypatch):
    config = ConfigFile(tmp_path)
    config.initialize(port=0)
    with config.path.open("a") as file:
        for name, enabled in [("zeta", True), ("disabled", False), ("alpha", True)]:
            file.write(
                f'\n[plugins.{name}]\nsource = "path:missing"\nenabled = {str(enabled).lower()}\n'
            )

    async def main_loop(server):
        for identifier in list(server.control.operations):
            await server.control.wait_operation(identifier)

    monkeypatch.setattr(cli.uvicorn.Server, "main_loop", main_loop)
    assert cli.main(["--home", str(tmp_path), "serve"]) == 0
    output = capsys.readouterr()
    assert "Enabled plugins  alpha, zeta" in output.out.splitlines()
    assert "ERROR  zeta  Startup failed" in output.err
    assert "INFO" not in output.err


async def test_activation_error_identifies_the_worker_in_quiet_mode(tmp_path, capsys):
    source = fixture_source(tmp_path, "fragile", broken=True)
    config = ConfigFile(tmp_path / "app")
    config.initialize(port=0)
    config.put_plugin(
        "fragile", PluginRequest(source=str(source), enabled=True), config.revision
    )
    with console_logging(False) as console:
        host = await Host.create(config.home, console=console)
        try:
            await host.start()
            (operation,) = await host.state.operations()
            assert operation["error"]["code"] == "handler_failed"
        finally:
            await host.close()
    assert capsys.readouterr().err.splitlines() == [
        "ERROR  fragile  Startup failed · activation exploded"
    ]


@pytest.mark.parametrize(
    "out_tty,err_tty,no_color",
    [
        (True, True, False),
        (True, False, False),
        (False, True, False),
        (True, True, True),
    ],
)
def test_color_follows_each_stream_and_no_color(
    tmp_path, capsys, monkeypatch, out_tty, err_tty, no_color
):
    config = ConfigFile(tmp_path)
    control = SimpleNamespace(
        composition=config.initialize(name="Example"),
        configuration_error=None,
        listen_host="127.0.0.1",
    )
    monkeypatch.setenv("TERM", "xterm-256color")
    if no_color:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: out_tty)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: err_tty)
    print_startup(control, 9876, False)
    with console_logging(False) as log:
        log.warning("warning message")
        log.error("error message")
    output = capsys.readouterr()
    assert ("\x1b[1mExample\x1b[0m" in output.out) == (out_tty and not no_color)
    assert ("\x1b[36mhttp://127.0.0.1:9876\x1b[0m" in output.out) == (
        out_tty and not no_color
    )
    assert ("\x1b[33mWARN\x1b[0m" in output.err) == (err_tty and not no_color)
    assert ("\x1b[31mERROR\x1b[0m" in output.err) == (err_tty and not no_color)
