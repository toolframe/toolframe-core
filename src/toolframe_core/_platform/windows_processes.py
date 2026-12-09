"""Supervise each Windows worker or package command in its own kernel job."""

import asyncio
import subprocess
import sys
import uuid
from pathlib import Path

import psutil
import pywintypes
import win32api
import win32con
import win32event
import win32job
import win32process
import winerror
from toolframe_sdk import PluginError

_jobs = {}
_helper = Path(__file__).with_name("_job_child.py")


def _name(pid):
    return rf"Local\Toolframe-job-{pid}"


async def spawn(*command, **kwargs):
    # Only the supervisor holds job handles. Its death closes them and the
    # kernel terminates every descendant, including unjournaled workers.
    name = rf"Local\Toolframe-ready-{uuid.uuid4()}"
    gate = win32event.CreateEvent(None, True, False, name)
    proc = None
    job = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys._base_executable,
            "-I",
            "-S",
            str(_helper),
            name,
            *command,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            **kwargs,
        )
        job = win32job.CreateJobObject(None, _name(proc.pid))
        if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
            raise RuntimeError("Worker job already exists")
        kind = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, kind)
        limits["BasicLimitInformation"]["LimitFlags"] |= (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        win32job.SetInformationJobObject(job, kind, limits)
        handle = win32api.OpenProcess(
            win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, proc.pid
        )
        try:
            win32job.AssignProcessToJobObject(job, handle)
        finally:
            handle.Close()
        win32event.SetEvent(gate)
        _jobs[proc.pid] = job, gate
        return proc
    except BaseException:
        if job is not None:
            job.Close()
        gate.Close()
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        raise


def _open_job(pid, access):
    try:
        return win32job.OpenJobObject(access, False, _name(pid))
    except pywintypes.error as error:
        if error.winerror == winerror.ERROR_FILE_NOT_FOUND:
            return None
        raise


def release_group(pid):
    handles = _jobs.pop(pid, ())
    for handle in handles:
        handle.Close()


def group_exists(pid):
    job = _open_job(pid, win32job.JOB_OBJECT_QUERY)
    if job is None:
        return False
    try:
        info = win32job.QueryInformationJobObject(
            job, win32job.JobObjectBasicAccountingInformation
        )
        active = bool(info["ActiveProcesses"])
    finally:
        job.Close()
    if not active:
        release_group(pid)
    return active


async def stop_group(pid):
    job = _open_job(pid, win32job.JOB_OBJECT_TERMINATE)
    if job is not None:
        try:
            win32job.TerminateJobObject(job, 1)
        finally:
            job.Close()
    deadline = asyncio.get_running_loop().time() + 5
    while group_exists(pid):
        if asyncio.get_running_loop().time() >= deadline:
            raise PluginError(
                "cleanup_failed", "Worker job still has active processes", {"pgid": pid}
            )
        await asyncio.sleep(0.05)
    release_group(pid)


def inventory():
    result = {}
    for pid in win32process.EnumProcesses():
        if not group_exists(pid):
            continue
        try:
            args = psutil.Process(pid).cmdline()
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied as error:
            raise PermissionError("Cannot inspect a Toolframe worker job") from error
        result[pid] = {"pgid": pid, "command": subprocess.list2cmdline(args)}
    return result


async def process_inventory():
    return await asyncio.to_thread(inventory)


def maintenance_commands():
    return [item["command"] for item in inventory().values()]
