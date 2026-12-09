"""Start foreground acceptance processes and deliver a terminal interrupt."""

import os
import signal
import subprocess


def start(*args, **kwargs):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        pids = (wintypes.DWORD * 1)()
        if (
            not kernel.GetConsoleProcessList(pids, len(pids))
            and not kernel.AllocConsole()
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen(*args, **kwargs)


def stop(process):
    if process.poll() is None:
        process.send_signal(
            signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM
        )
