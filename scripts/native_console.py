"""Start foreground acceptance processes and deliver a terminal interrupt."""

import os
import signal
import subprocess
import sys
from pathlib import Path


def start(command, **kwargs):
    if os.name != "nt":
        return subprocess.Popen(command, **kwargs)
    # A Ctrl+C event is broadcast to the entire console. Give each server a
    # dedicated console so the test can exercise a real interrupt in isolation.
    kwargs["stdin"] = subprocess.PIPE
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), *command],
        creationflags=subprocess.CREATE_NEW_CONSOLE,
        **kwargs,
    )


def stop(process):
    if os.name == "nt":
        process.stdin.close()
    elif process.poll() is None:
        process.send_signal(signal.SIGTERM)


def _windows_console(command):
    import ctypes
    import threading

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    # The controller stays alive to collect the application's exit status.
    signal.signal(signal.SIGINT, lambda *_: None)
    child = subprocess.Popen(command, stdin=subprocess.DEVNULL)

    def interrupt_on_eof():
        os.read(sys.stdin.fileno(), 1)
        if child.poll() is None and not kernel.GenerateConsoleCtrlEvent(0, 0):
            raise ctypes.WinError(ctypes.get_last_error())

    threading.Thread(target=interrupt_on_eof, daemon=True).start()
    return child.wait()


if __name__ == "__main__":
    sys.exit(_windows_console(sys.argv[1:]))
