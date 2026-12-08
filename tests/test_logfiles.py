"""Retention, single-writer ownership and recovery of the local log file."""

import logging
import os
import time

import pytest

from toolframe_core.config import FileLogOutput
from toolframe_core.logfiles import RotatingLogFile


def event(message):
    return logging.makeLogRecord({"msg": message})


def archives(directory):
    return sorted(directory.glob("app.log.rotated-*"))


def test_size_rotation_keeps_archives_bounded_and_reopens_on_restart(tmp_path):
    config = FileLogOutput(path="app.log", rotation="size", max_bytes=6, max_archives=2)
    handler = RotatingLogFile(tmp_path, config)
    try:
        for text in ("one", "two", "three", "four"):
            handler.handle(event(text))
        with pytest.raises(OSError, match="Cannot open log file"):
            RotatingLogFile(tmp_path, config)
    finally:
        handler.close()
    assert {p.read_text() for p in archives(tmp_path)} == {"two\n", "three\n"}
    handler = RotatingLogFile(tmp_path, config)
    try:
        handler.handle(event("五"))
        assert (tmp_path / "app.log").read_text() == "五\n"
        assert {p.read_text() for p in archives(tmp_path)} == {"three\n", "four\n"}
    finally:
        handler.close()


def test_utc_rotation_and_idle_retention_cover_restart_and_protect_other_files(
    tmp_path,
):
    active = tmp_path / "app.log"
    active.write_text("yesterday\n")
    yesterday = (int(time.time()) // 86400 - 1) * 86400
    os.utime(active, (yesterday, yesterday))
    other = tmp_path / "app.log.rotated-someone-elses-file"
    other.touch()
    config = FileLogOutput(
        path="app.log", rotation="daily", max_bytes=1, retention_days=7
    )
    handler = RotatingLogFile(tmp_path, config)
    try:
        (archived,) = [p for p in archives(tmp_path) if p != other]
        assert archived.read_text() == "yesterday\n"
        handler.handle(event("larger than one byte"))
        assert active.read_text() == "larger than one byte\n"
        expired = time.time() - 8 * 86400
        os.utime(archived, (expired, expired))
        handler.next_cleanup = 0
        handler.maintain()
        assert not archived.exists() and other.exists() and active.is_file()
    finally:
        handler.close()


def test_failed_write_warns_once_and_recovers(tmp_path, capsys):
    config = FileLogOutput(path="app.log", max_bytes=4)
    handler = RotatingLogFile(tmp_path, config)
    try:
        handler.handle(event("abc"))
        handler.path.unlink()
        handler.path.mkdir()
        for _ in range(2):
            handler.handle(event("roll"))
            handler.retry_at = 0
            handler.maintain()
        assert capsys.readouterr().err.count("Cannot write log file") == 1
        handler.path.rmdir()
        handler.retry_at = 0
        handler.maintain()
        handler.handle(event("recovered"))
        assert handler.path.read_text() == "recovered\n"
    finally:
        handler.close()


def test_combined_policy_rotates_at_midnight_and_at_the_byte_limit(tmp_path):
    active = tmp_path / "app.log"
    active.write_text("old")
    yesterday = (int(time.time()) // 86400 - 1) * 86400
    os.utime(active, (yesterday, yesterday))
    config = FileLogOutput(path="app.log", max_bytes=4)
    handler = RotatingLogFile(tmp_path, config)
    try:
        handler.handle(event("abc"))
        handler.handle(event("d"))
        assert {path.read_text() for path in archives(tmp_path)} == {"old", "abc\n"}
        assert active.read_text() == "d\n"
    finally:
        handler.close()
