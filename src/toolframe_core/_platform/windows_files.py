"""Owner-only Windows files and exclusive locks on local application storage."""

import ctypes
import msvcrt
import os
from functools import cache

import pywintypes
import win32api
import win32con
import win32file
import win32security
import winerror


@cache
def _user():
    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
    )
    try:
        return win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()


def _descriptor(*, directory=False):
    sid = win32security.ConvertSidToStringSid(_user())
    inheritance = "OICI" if directory else ""
    sddl = f"O:{sid}D:P(A;{inheritance};FA;;;{sid})"
    return win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(sddl, 1)


def lock(stream, *, blocking):
    position = pywintypes.OVERLAPPED()
    position.OffsetHigh = 1  # A separate byte beyond the owner's PID text.
    flags = win32con.LOCKFILE_EXCLUSIVE_LOCK
    if not blocking:
        flags |= win32con.LOCKFILE_FAIL_IMMEDIATELY
    try:
        win32file.LockFileEx(
            msvcrt.get_osfhandle(stream.fileno()), flags, 1, 0, position
        )
    except pywintypes.error as error:
        if error.winerror == winerror.ERROR_LOCK_VIOLATION:
            raise BlockingIOError("File is already locked") from error
        raise ctypes.WinError(error.winerror) from error


def _open(path, access, creation, flags):
    security = pywintypes.SECURITY_ATTRIBUTES()
    security.SECURITY_DESCRIPTOR = _descriptor()
    security.bInheritHandle = False
    try:
        handle = win32file.CreateFile(
            str(path),
            access,
            win32con.FILE_SHARE_READ
            | win32con.FILE_SHARE_WRITE
            | win32con.FILE_SHARE_DELETE,
            security,
            creation,
            win32file.FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        try:
            attributes = win32file.GetFileInformationByHandle(handle)[0]
            if attributes & (
                win32con.FILE_ATTRIBUTE_REPARSE_POINT
                | win32con.FILE_ATTRIBUTE_DIRECTORY
            ):
                raise OSError("Expected a regular file")
            fd = msvcrt.open_osfhandle(
                int(handle), flags | os.O_BINARY | os.O_NOINHERIT
            )
        except BaseException:
            handle.Close()
            raise
        handle.Detach()
        return fd
    except pywintypes.error as error:
        raise ctypes.WinError(error.winerror) from error


def create_private(path, mode=0o600):
    return _open(
        path,
        win32con.GENERIC_READ | win32con.GENERIC_WRITE,
        win32con.CREATE_NEW,
        os.O_RDWR,
    )


def open_regular(path, *, append=False):
    if append:
        return _open(
            path,
            win32con.GENERIC_WRITE,
            win32con.OPEN_ALWAYS,
            os.O_WRONLY | os.O_APPEND,
        )
    return _open(path, win32con.GENERIC_READ, win32con.OPEN_EXISTING, os.O_RDONLY)


def private(value, *, owned=False):
    if not isinstance(value, int):
        fd = open_regular(value)
        try:
            return private(fd, owned=owned)
        finally:
            os.close(fd)
    security = win32security.GetSecurityInfo(
        msvcrt.get_osfhandle(value),
        win32security.SE_FILE_OBJECT,
        win32security.OWNER_SECURITY_INFORMATION
        | win32security.DACL_SECURITY_INFORMATION,
    )
    owner = security.GetSecurityDescriptorOwner()
    acl = security.GetSecurityDescriptorDacl()
    if owner != _user() or acl is None:
        return False
    # LocalSystem is the operating system identity, never an interactive user.
    system = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid)
    for index in range(acl.GetAceCount()):
        header, _, *fields = acl.GetAce(index)
        if header[0] == win32security.ACCESS_DENIED_ACE_TYPE:
            continue
        if header[0] != win32security.ACCESS_ALLOWED_ACE_TYPE or fields[-1] not in (
            owner,
            system,
        ):
            return False
    return True


def protect(path, *, directory=False):
    win32security.SetNamedSecurityInfo(
        str(path),
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION
        | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None,
        None,
        _descriptor(directory=directory).GetSecurityDescriptorDacl(),
        None,
    )


def replace(source, destination):
    try:
        win32file.MoveFileEx(
            str(source),
            str(destination),
            win32file.MOVEFILE_REPLACE_EXISTING | win32file.MOVEFILE_WRITE_THROUGH,
        )
    except pywintypes.error as error:
        raise ctypes.WinError(error.winerror) from error
