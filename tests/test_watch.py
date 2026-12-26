"""Run-local source selection at the public serve boundary."""

import json

import pytest
import tomlkit
from dependencies import wheelhouse
from test_host import fixture_source, operate

from toolframe_core import cli
from toolframe_core.config import ConfigFile, PluginRequest, atomic_write
from toolframe_core.host import Host


def configure(home, **plugins):
    config = ConfigFile(home)
    composition = config.initialize(port=0)
    composition.packages.find_links = [str(wheelhouse())]
    composition.plugins.update(plugins)
    composition.runtime.watch_debounce_ms = 50
    atomic_write(config.path, tomlkit.dumps(composition.model_dump()))
    return config


def test_selection_flags_are_mutually_exclusive(capsys):
    with pytest.raises(SystemExit) as failure:
        cli.parser().parse_args(["serve", "--watch", "alpha", "--watch-all"])
    assert failure.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


@pytest.mark.parametrize(
    "source",
    [
        None,
        "pypi:example",
        "git+https://example.org/repo",
        "https://example.org/plugin.whl?token=private",
        "wheel:alpha.whl",
        "alpha.whl",
        "path:missing",
        "path:empty",
    ],
)
def test_invalid_single_selection_fails_before_serving(tmp_path, capsys, source):
    (tmp_path / "empty").mkdir()
    (tmp_path / "alpha.whl").touch()
    plugins = {"alpha": PluginRequest(source=source)} if source else {}
    config = configure(tmp_path, **plugins)
    before = config.path.read_bytes()
    assert cli.main(["--home", str(tmp_path), "serve", "--watch", "alpha"]) == 2
    error = json.loads(capsys.readouterr().err.splitlines()[-1])["error"]
    assert error["code"] == "invalid_request"
    assert "alpha" in error["message"] and "toolframe.toml" in error["message"]
    assert "private" not in str(error)
    assert config.path.read_bytes() == before
    assert not (tmp_path / ".toolframe/endpoint.json").exists()


@pytest.mark.parametrize(
    ("flags", "selected"),
    [
        ([], {"beta"}),
        (["--watch", "alpha"], {"alpha"}),
        (["--watch-all"], {"alpha", "beta"}),
    ],
)
def test_serve_selection_survives_refresh_without_persisting(
    tmp_path, flags, selected, monkeypatch, capsys
):
    for name in ("alpha", "beta"):
        fixture_source(tmp_path, name)
    config = configure(
        tmp_path,
        alpha=PluginRequest(source="path:alpha"),
        beta=PluginRequest(source="beta", watch=True),
        index=PluginRequest(source="pypi:example"),
        wheel=PluginRequest(source="wheel:alpha.whl"),
    )
    before = config.path.read_bytes()

    async def main_loop(server):
        host = server.control
        assert set(host.watch.targets()) == selected
        assert (await operate(host, "disable", id="alpha"))["status"] == "succeeded"
        await host.refresh()
        assert set(host.watch.targets()) == selected
        assert not host.composition.plugins["alpha"].watch
        assert host.composition.plugins["beta"].watch

    monkeypatch.setattr(cli.uvicorn.Server, "main_loop", main_loop)
    assert cli.main(["--home", str(tmp_path), "serve", "--json", *flags]) == 0
    output = capsys.readouterr()
    assert config.path.read_bytes() == before
    if "--watch-all" in flags:
        assert "index" in output.err and "PyPI" in output.err
        assert "wheel" in output.err and "skipped" in output.err
    assert "Enabled plugins  none" in output.out


async def test_watched_manual_stop_survives_serve_startup(tmp_path):
    fixture_source(tmp_path, "alpha")
    config = configure(tmp_path, alpha=PluginRequest(source="alpha", enabled=True))
    host = await Host.create(config.home)
    try:
        await host.state.stopped("alpha", True)
        host.watch.configure("alpha", False)
        await host.start()
        assert not host.runtimes
        assert (await host.state.plugin("alpha"))["stopped"]
        assert (await operate(host, "apply"))["status"] == "succeeded"
        assert host.healthy_runtime("alpha")
    finally:
        await host.close()


async def test_switching_watch_targets_does_not_resume_another_plugin(tmp_path):
    for name in ("alpha", "beta"):
        fixture_source(tmp_path, name)
    config = configure(
        tmp_path,
        alpha=PluginRequest(source="alpha", enabled=True, watch=True),
        beta=PluginRequest(source="beta"),
    )
    before = config.path.read_bytes()
    for plugin_id, all_plugins in [(None, True), (None, False), ("beta", False)]:
        host = await Host.create(tmp_path)
        try:
            host.watch.configure(plugin_id, all_plugins)
            await host.start()
            if all_plugins:
                assert host.healthy_runtime("alpha")
                assert (await operate(host, "stop", id="alpha"))[
                    "status"
                ] == "succeeded"
                fixture_source(tmp_path, "alpha", version="changed")
                assert (await operate(host, "validate", id="alpha"))[
                    "status"
                ] == "succeeded"
            assert (await host.state.plugin("alpha"))["stopped"]
            assert "alpha" not in host.runtimes
        finally:
            await host.close()
    assert config.path.read_bytes() == before


@pytest.mark.parametrize("all_plugins", [True, False])
async def test_watch_all_retains_stops_for_skipped_packages_but_plain_start_resets_them(
    tmp_path, all_plugins
):
    configure(tmp_path, index=PluginRequest(source="pypi:example", enabled=True))
    host = await Host.create(tmp_path)
    try:
        await host.state.stopped("index", True)
        host.watch.configure(None, all_plugins)
        assert not host.watch.targets()
        await host.start(apply=False)
        assert (await host.state.plugin("index"))["stopped"] is all_plugins
    finally:
        await host.close()
