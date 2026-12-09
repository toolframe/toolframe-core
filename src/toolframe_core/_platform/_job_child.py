"""Wait for the parent to attach this process to its job before starting the command."""

import ctypes
import subprocess
import sys
from ctypes import wintypes


def main():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenEventW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.OpenEventW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    gate = kernel.OpenEventW(0x00100000, False, sys.argv[1])  # SYNCHRONIZE
    if not gate:
        return 1
    try:
        if kernel.WaitForSingleObject(gate, 30000) != 0:  # WAIT_OBJECT_0
            return 1
    finally:
        kernel.CloseHandle(gate)
    return subprocess.call(
        sys.argv[2:], stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr
    )


if __name__ == "__main__":
    sys.exit(main())
