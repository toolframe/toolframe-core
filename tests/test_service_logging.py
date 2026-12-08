"""Check the local logging contract through configuration, the CLI and workers."""

import json
import logging

import pytest
from toolframe_sdk import PluginError

from toolframe_core import cli
from toolframe_core.config import ConfigFile, LoggingSettings
from toolframe_core.service_logging import console_logging


def test_environment_overrides_individual_fields_without_editing_toml(tmp_path):
    config = ConfigFile(tmp_path)
    config.path.write_text(
        '[application]\nid="app"\n[logging]\nlevel="error"\n'
        '[logging.stdio]\nformat="jsonl"\n[logging.file]\nlevel="WARNING"\n'
    )
    composition, revision = config.read()
    overrides = {
        "TOOLFRAME_LOGGING_LEVEL": "info",
        "TOOLFRAME_LOGGING_STDIO_ENABLED": "false",
        "TOOLFRAME_LOGGING_STDIO_LEVEL": "debug",
        "TOOLFRAME_LOGGING_FILE_ENABLED": "true",
        "TOOLFRAME_LOGGING_FILE_FORMAT": "text",
        "TOOLFRAME_LOGGING_FILE_PATH": "logs/app.log",
        "TOOLFRAME_LOGGING_FILE_ROTATION": "size",
        "TOOLFRAME_LOGGING_FILE_MAX_BYTES": "100",
        "TOOLFRAME_LOGGING_FILE_MAX_ARCHIVES": "3",
        "TOOLFRAME_LOGGING_FILE_RETENTION_DAYS": "4",
        "TOOLFRAME_LOGGING_HTTP_ACCESS": "true",
        "TOOLFRAME_LOGS_LEVEL": "CRITICAL",
    }
    settings = composition.logging.with_environment(overrides)
    assert settings.level == "INFO" and settings.http_access
    assert settings.stdio.model_dump() == {
        "enabled": False,
        "level": "DEBUG",
        "format": "jsonl",
    }
    assert settings.file.model_dump() == {
        "enabled": True,
        "format": "text",
        "level": "WARNING",
        "path": "logs/app.log",
        "rotation": "size",
        "max_bytes": 100,
        "max_archives": 3,
        "retention_days": 4,
    }
    assert composition.logging.level == "ERROR" and config.revision == revision
    with pytest.raises(PluginError, match="TOOLFRAME_LOGGING_FILE_MAX_BYTES"):
        composition.logging.with_environment(
            {"TOOLFRAME_LOGGING_FILE_MAX_BYTES": "zero"}
        )


def test_serve_reports_file_open_error_and_releases_home(tmp_path, monkeypatch, capsys):
    config = ConfigFile(tmp_path)
    config.initialize(port=0)
    monkeypatch.setenv("TOOLFRAME_LOGGING_FILE_ENABLED", "true")
    monkeypatch.setenv("TOOLFRAME_LOGGING_FILE_PATH", str(tmp_path))
    assert cli.main(["--home", str(tmp_path), "serve"]) != 0
    output = capsys.readouterr()
    assert "Cannot open log file" in output.err and str(tmp_path) in output.err
    assert "Ctrl+C to stop" not in output.out
    monkeypatch.setenv("TOOLFRAME_LOGGING_FILE_PATH", "logs/run.jsonl")
    monkeypatch.setenv("TOOLFRAME_LOGGING_FILE_LEVEL", "debug")
    monkeypatch.setenv("TOOLFRAME_LOGGING_STDIO_ENABLED", "false")

    async def stop(server):
        server.control.log.warning("Example warning")

    monkeypatch.setattr(cli.uvicorn.Server, "main_loop", stop)
    assert cli.main(["--home", str(tmp_path), "serve"]) == 0
    output = capsys.readouterr()
    assert "Ctrl+C to stop" in output.out and str(config.path) not in output.out
    assert output.err == ""
    events = [
        json.loads(line)
        for line in (tmp_path / "logs/run.jsonl").read_text().splitlines()
    ]
    assert any(
        event["level"] == "DEBUG" and str(config.path) in event["message"]
        for event in events
    )
    assert any(
        event["logger"] == "uvicorn.error" and event["level"] == "INFO"
        for event in events
    )
    assert any(event["message"] == "Example warning" for event in events)


async def test_configured_sinks_use_separate_levels_formats_and_restore_uvicorn(
    tmp_path, capsys
):
    settings = LoggingSettings(
        level="WARNING",
        http_access=True,
        stdio={"format": "jsonl"},
        file={"enabled": True, "level": "INFO", "format": "text", "path": "run.log"},
    )
    uvicorn = logging.getLogger("uvicorn.error")
    original = (uvicorn.handlers, uvicorn.level, uvicorn.propagate)
    with console_logging(settings, home=tmp_path) as logger:
        logger.info("details")
        uvicorn.error("problem")
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d', "client", "GET", "/path?token=hidden", "1.1", 200
        )
    assert (uvicorn.handlers, uvicorn.level, uvicorn.propagate) == original
    assert [
        json.loads(line)["message"] for line in capsys.readouterr().err.splitlines()
    ] == ["problem"]
    text = (tmp_path / "run.log").read_text()
    assert (
        "details" in text
        and "problem" in text
        and "GET /path HTTP/1.1" in text
        and "hidden" not in text
        and "\033[" not in text
    )
