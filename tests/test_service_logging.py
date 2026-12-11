"""Check the local logging contract through configuration, the CLI and workers."""

import asyncio
import json
import logging

import pytest
from toolframe_sdk import PluginError

from toolframe_core import cli
from toolframe_core.config import ConfigFile, LoggingSettings
from toolframe_core.process import WorkerProcess, child_environment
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
        "TOOLFRAME_LOGGING_WORKER_OUTPUT": "true",
        "TOOLFRAME_LOGS_LEVEL": "CRITICAL",
    }
    settings = composition.logging.with_environment(overrides)
    assert settings.level == "INFO" and settings.http_access and settings.worker_output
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


@pytest.mark.parametrize("raw", [True, False])
async def test_worker_forwarding_keeps_full_records_and_a_bounded_tail(
    raw, capsys, monkeypatch
):
    monkeypatch.setenv("TOOLFRAME_LOGGING_FILE_PATH", "/private/log-path")
    assert "TOOLFRAME_LOGGING_FILE_PATH" not in child_environment()
    settings = LoggingSettings(
        level="DEBUG", stdio={"format": "jsonl"}, worker_output=raw
    )
    event = {
        "timestamp": "2026-01-01T00:00:00+00:00",
        "level": "DEBUG",
        "logger": "toolframe.plugin.demo",
        "message": "長" * 3000,
        "attributes": {"toolframe.plugin.id": "other", "detail": "private-profile"},
        "trace_id": "abc",
    }
    reader = asyncio.StreamReader()
    reader.feed_data(
        (
            "\x1e"
            + json.dumps(event, ensure_ascii=False)
            + "\n"
            + json.dumps(event)
            + "\nraw private-profile without newline"
        ).encode()
    )
    reader.feed_eof()
    with console_logging(settings) as logger:
        worker = object.__new__(WorkerProcess)
        worker.process = type("Process", (), {"stderr": reader})()
        worker.logs, worker.log_callback = [], None
        worker.private_values = {"private-profile"}
        worker.service_log, worker.framed_logs = logger, True
        worker.trace_attributes = {
            "toolframe.plugin.id": "demo",
            "toolframe.plugin.generation": "generation",
        }
        await worker._logs()
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert len(events) == (3 if raw else 1)
    assert events[0]["message"] == event["message"]
    assert events[0]["trace_id"] == "abc"
    assert events[0]["attributes"]["toolframe.plugin.id"] == "demo"
    assert events[0]["attributes"]["detail"] == "[REDACTED]"
    assert "private-profile" not in json.dumps(events)
    assert len(worker.logs[0]) < len(json.dumps(event, ensure_ascii=False))
    assert worker.logs[-1] == "raw [REDACTED] without newline"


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


def test_legacy_context_records_keep_identity_and_raw_json_remains_opt_in(capsys):
    settings = LoggingSettings(stdio={"format": "jsonl", "level": "INFO"})
    event = {
        "timestamp": "2026-01-01T00:00:00+00:00",
        "level": "INFO",
        "logger": "toolframe.plugin.demo",
        "message": "legacy context",
        "attributes": {
            "toolframe.plugin.id": "demo",
            "toolframe.plugin.generation": "g1",
        },
    }
    with console_logging(settings) as logger:
        logger.worker_line("demo", "g1", json.dumps(event), False)
        logger.worker_line("demo", "g2", json.dumps(event), False)
        logger.worker_line("demo", "g1", json.dumps(event), True)
    assert [json.loads(line) for line in capsys.readouterr().err.splitlines()] == [
        event
    ]


async def test_file_with_no_level_inherits_quiet_default(tmp_path):
    settings = LoggingSettings(stdio={"enabled": False}, file={"enabled": True})
    with console_logging(settings, home=tmp_path) as logger:
        logger.info("routine")
        logger.warning("warning")
    records = (tmp_path / settings.file.path).read_text().splitlines()
    assert [json.loads(line)["message"] for line in records] == ["warning"]
