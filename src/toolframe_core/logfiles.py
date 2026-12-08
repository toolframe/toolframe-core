"""Single-writer service log with size and UTC rotation and bounded archives."""

import fcntl
import logging
import os
import re
import stat
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path


class RotatingLogFile(logging.Handler):
    def __init__(self, home, settings):
        super().__init__()
        self.settings = settings
        self.path = Path(home) / settings.path
        self.archive_prefix = self.path.name + ".rotated-"
        self.archive_suffix = re.compile(r"\d{8}T\d{12}Z-[0-9a-f]{12}")
        self.stream = None
        self.lease = None
        self.failed = False
        self.retry_at = 0
        self.next_cleanup = 0
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.lease = self._file(self.path.with_name(self.path.name + ".lock"))
            fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._open()
            self._maintain(time.time())
        except (OSError, ValueError) as error:
            self.close()
            raise OSError(f"Cannot open log file {self.path}: {error}") from error

    @staticmethod
    def _file(path):
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        stream = os.fdopen(os.open(path, flags, 0o600), "ab", buffering=0)
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            stream.close()
            raise OSError(f"Expected a regular file: {path}")
        return stream

    def _open(self):
        self.stream = self._file(self.path)
        existing = os.fstat(self.stream.fileno())
        self.size = existing.st_size
        self.utc_day = int(existing.st_mtime) // 86400

    def _prune(self, now):
        archives = []
        for path in self.path.parent.iterdir():
            if not path.name.startswith(self.archive_prefix):
                continue
            suffix = path.name[len(self.archive_prefix) :]
            if not self.archive_suffix.fullmatch(suffix):
                continue
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                archives.append((info.st_mtime_ns, path))
        for index, (modified, path) in enumerate(sorted(archives, reverse=True)):
            expired = (
                self.settings.retention_days
                and now - modified / 1e9 >= self.settings.retention_days * 86400
            )
            excess = self.settings.max_archives and index >= self.settings.max_archives
            if expired or excess:
                path.unlink(missing_ok=True)
        self.next_cleanup = time.monotonic() + 3600

    def _rotate(self, now):
        stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%dT%H%M%S%fZ")
        archive = self.path.with_name(
            self.archive_prefix + stamp + "-" + uuid.uuid4().hex[:12]
        )
        if not os.path.samestat(os.fstat(self.stream.fileno()), self.path.lstat()):
            raise OSError(f"Log path changed while open: {self.path}")
        self.stream.close()
        self.stream = None
        self.path.rename(archive)
        self._open()
        self._prune(now)

    def _maintain(self, now):
        if self.stream is None:
            self._open()
        if (
            self.size
            and self.settings.rotation != "size"
            and self.utc_day != int(now) // 86400
        ):
            self._rotate(now)
        elif time.monotonic() >= self.next_cleanup:
            self._prune(now)

    def _failure(self, error):
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        if not self.failed:
            print(
                f"Cannot write log file {self.path}: {error}. Retrying in 60 seconds.",
                file=sys.stderr,
                flush=True,
            )
        self.failed = True
        self.retry_at = time.monotonic() + 60

    def maintain(self):
        """Retry a failed output and expire archives even when the server is idle."""
        with self.lock:
            if self.lease is None or time.monotonic() < self.retry_at:
                return
            try:
                self._maintain(time.time())
                # Only a successful write proves a full disk is usable again.
            except OSError as error:
                self._failure(error)

    def emit(self, record):
        if time.monotonic() < self.retry_at:
            return
        data = (self.format(record) + "\n").encode("utf-8", errors="backslashreplace")
        now = time.time()
        try:
            self._maintain(now)
            if (
                self.size
                and self.settings.rotation != "daily"
                and self.size + len(data) > self.settings.max_bytes
            ):
                self._rotate(now)
            written = self.stream.write(data)
            if written != len(data):
                self.stream.truncate(self.size)
                raise OSError("Incomplete log write")
            self.size += written
            self.utc_day = int(now) // 86400
            self.failed = False
        except OSError as error:
            self._failure(error)

    def close(self):
        with self.lock:
            for stream in (self.stream, self.lease):
                if stream is not None:
                    stream.close()
            self.stream = None
            self.lease = None
            super().close()
