"""POSIX file locking, private modes and durable replacement."""

import fcntl
import os
import stat


def lock(stream, *, blocking):
    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
    fcntl.flock(stream.fileno(), flags)


def create_private(path, mode=0o600):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, mode)
    except OSError:
        os.close(fd)
        path.unlink()
        raise
    return fd


def open_regular(path, *, append=False):
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND if append else os.O_RDONLY
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)


def private(value, *, owned=False):
    info = os.fstat(value) if isinstance(value, int) else value.lstat()
    return (
        stat.S_ISREG(info.st_mode)
        and not info.st_mode & 0o077
        and (not owned or info.st_uid == os.getuid())
    )


def protect(path, *, directory=False):
    path.chmod(0o700 if directory else 0o600)


def replace(source, destination):
    os.replace(source, destination)
    directory = os.open(destination.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
