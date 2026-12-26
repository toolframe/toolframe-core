"""Install and invoke one trusted test adapter without opening an application."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import signal
import sys
import sysconfig
import tempfile
from contextlib import asynccontextmanager, suppress
from importlib.metadata import distributions
from pathlib import Path

from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version
from toolframe_sdk import PluginError

from .process import stop_group
from .redaction import SENSITIVE_KEY, redact

_DEFAULT_ADAPTER = "toolframe-testkit[pytest]==0.3.0"
_SCRIPT = "toolframe-test-adapter"
_EXIT = {"passed": 0, "failed": 1, "error": 2, "timeout": 124, "interrupted": 130}
_MAX_RESPONSE = 65536
# Each JSON encoding adds backslashes before a quoted key's closing quote.
# Match the run directly in the bounded text without recursively decoding it.
_CREDENTIAL = re.compile(
    rf"""(?:{SENSITIVE_KEY.pattern}|dsn)(?:\\*["'])?\s*[:=]|://[^/\s]+@""",
    re.IGNORECASE,
)


class _TestError(Exception):
    """A diagnostic written by Core, never an exception from an adapter."""


def _report(status, summary):
    return {
        "schema_version": 1,
        "status": status,
        "exit_code": _EXIT[status],
        "summary": summary,
        "log_directory": None,
    }


def _emit(report, as_json):
    if as_json:
        print(json.dumps(report))
    else:
        stream = sys.stderr if report["exit_code"] else sys.stdout
        print(report["summary"], file=stream)
        if report["log_directory"]:
            print("Logs:", report["log_directory"], file=stream)
    return report["exit_code"]


def usage_error(as_json):
    return _emit(
        _report(
            "error",
            "Invalid test arguments. See 'toolframe test --help' for supported options.",
        ),
        as_json,
    )


def _adapter(spec):
    if spec is None:
        return _DEFAULT_ADAPTER, "toolframe-testkit"
    try:
        if spec.endswith(".whl"):
            wheel = Path(spec).resolve()
            if wheel.is_file():
                return str(wheel), parse_wheel_filename(wheel.name)[0]
        else:
            name, pinned, version = spec.partition("==")
            if pinned:
                Version(version)
            return spec, canonicalize_name(name, validate=True)
    except ValueError:
        pass
    raise _TestError(
        "Use --adapter with a package name, package==version or an existing local .whl file."
    )


def _request(arguments):
    if not math.isfinite(arguments.timeout) or arguments.timeout <= 0:
        raise _TestError("Use a positive, finite --timeout in seconds.")
    source = arguments.source.resolve()
    if not (source.is_dir() or (source.suffix == ".whl" and source.is_file())):
        raise _TestError("Select a local plugin directory or .whl file.")
    selector = None
    if arguments.pytest:
        selector = arguments.pytest[0]
        path = selector.partition("::")[0]
        if (
            len(arguments.pytest) != 1
            or not path.strip()
            or not selector.isprintable()
            or selector.lstrip().startswith(("-", "@"))
            or selector.endswith("::")
            or not Path(path).exists()
        ):
            raise _TestError(
                "Pass one existing test file, directory or node ID to --pytest."
            )
    links = list(arguments.find_links)
    if wheelhouse := os.environ.get("TOOLFRAME_WHEELHOUSE"):
        links.append(Path(wheelhouse))
    links = list(dict.fromkeys(str(path.resolve()) for path in links))
    if any(not Path(path).is_dir() for path in links):
        raise _TestError(
            "Use existing local directories for --find-links and TOOLFRAME_WHEELHOUSE."
        )
    uv = shutil.which(os.environ.get("TOOLFRAME_UV", "uv"))
    if not uv:
        raise _TestError("Install uv or set TOOLFRAME_UV to its executable path.")
    # Resolving this symlink would select the base interpreter outside Core's venv.
    return {
        "schema_version": 1,
        "source": str(source),
        "cwd": str(Path.cwd()),
        "core_command": [
            str(Path(sys.executable).absolute()),
            "-I",
            "-m",
            "toolframe_core.cli",
        ],
        "find_links": links,
        "output_directory": str(arguments.output_directory.resolve()),
        "timeout": arguments.timeout,
        "pytest": selector,
        "uv": str(Path(uv).absolute()),
    }


def _safe_text(value, limit=512):
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and bool(value.strip())
        and value.isprintable()
        and redact(value, ()) == value
        and not _CREDENTIAL.search(value)
    )


def _safe_log_directory(value):
    return _safe_text(value, 4096) and Path(value).is_absolute()


def _response(data, returncode):
    invalid = _TestError(
        "Invalid toolframe-test-adapter response. Check the adapter's schema version, fields and exit code."
    )
    if len(data) > _MAX_RESPONSE:
        raise invalid
    try:
        result = json.loads(data.decode("utf-8"))
    except ValueError, RecursionError:
        raise invalid from None
    if not isinstance(result, dict):
        raise invalid
    status = result.get("status")
    logs = result.get("log_directory")
    if (
        type(result.get("schema_version")) is not int
        or result["schema_version"] != 1
        or not isinstance(status, str)
        or status not in _EXIT
        or type(result.get("exit_code")) is not int
        or result["exit_code"] != _EXIT[status]
        or returncode != _EXIT[status]
        or not _safe_text(result.get("summary"))
        or "log_directory" not in result
        or (logs is not None and not _safe_log_directory(logs))
    ):
        raise invalid
    # Never relay arbitrary extension fields, captured pytest output or tracebacks.
    report = _report(status, result["summary"])
    report["log_directory"] = logs
    if "plugin_id" in result:
        if not _safe_text(result["plugin_id"]):
            raise invalid
        report["plugin_id"] = result["plugin_id"]
    if "checks" in result:
        checks = result["checks"]
        if not isinstance(checks, list) or not all(_safe_text(item) for item in checks):
            raise invalid
        report["checks"] = checks
    return report


def _environment(root):
    environment = {
        "HOME": str(root),
        "TMPDIR": str(root),
        "PATH": os.environ.get("PATH", os.defpath),
        "PYTHONNOUSERSITE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "UV_NO_CONFIG": "1",
        "UV_CACHE_DIR": str(root / "uv-cache"),
    }
    if os.environ.get("TOOLFRAME_OFFLINE") == "1":
        environment.update(TOOLFRAME_OFFLINE="1", UV_OFFLINE="1")
    return environment


@asynccontextmanager
async def _child(
    argv,
    root,
    env,
    *,
    stdin=asyncio.subprocess.DEVNULL,
    stdout=asyncio.subprocess.DEVNULL,
):
    # Keep ownership even if cancellation arrives during process creation.
    starting = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *argv,
            cwd=root,
            env=env,
            start_new_session=True,
            stdin=stdin,
            stdout=stdout,
            stderr=asyncio.subprocess.DEVNULL,
        )
    )
    try:
        yield await asyncio.shield(starting)
    finally:
        process = await starting
        await stop_group(process.pid)


def _aborted(reason):
    if isinstance(reason, TimeoutError):
        return _report(
            "timeout", "Test timed out. Check the adapter or increase --timeout."
        )
    return _report("interrupted", "Test interrupted.")


async def _invoke(script, root, env, request, *, grace):
    # A descendant may inherit stdout and outlive its parent. An unlinked file
    # lets us reap the parent independently and read only a bounded response.
    aborted = None
    with tempfile.TemporaryFile(dir=root) as output:
        async with _child(
            [script], root, env, stdin=asyncio.subprocess.PIPE, stdout=output
        ) as process:
            try:
                async with asyncio.timeout(request["timeout"] + grace):
                    await process.communicate((json.dumps(request) + "\n").encode())
            except (asyncio.CancelledError, TimeoutError) as reason:
                aborted = _aborted(reason)
                # Signal only the leader first so it can close its app and logs.
                with suppress(ProcessLookupError, TimeoutError):
                    process.send_signal(signal.SIGINT)
                    await asyncio.wait_for(process.wait(), grace or 1)
        output.seek(0)
        data = output.read(_MAX_RESPONSE + 1)
    if aborted is None:
        return _response(data, process.returncode)
    # A late success must never override a deadline or interrupt.
    with suppress(_TestError):
        reply = _response(data, process.returncode)
        if reply["status"] == aborted["status"]:
            return reply
        aborted["log_directory"] = reply["log_directory"]
    return aborted


def _entry_point(venv, name):
    site = sysconfig.get_path(
        "purelib", scheme="venv", vars={"base": str(venv), "platbase": str(venv)}
    )
    providers = [
        canonicalize_name(dist.name)
        for dist in distributions(path=[site])
        for entry in dist.entry_points.select(group="console_scripts", name=_SCRIPT)
    ]
    script = venv / "bin" / _SCRIPT
    if providers != [name] or not script.is_file() or script.is_symlink():
        raise _TestError(
            "Select an adapter that provides the toolframe-test-adapter console script."
        )
    return script


async def _run(arguments):
    requirement, name = _adapter(arguments.adapter)
    request = _request(arguments)
    timeout = request["timeout"]
    uv = request["uv"]
    with tempfile.TemporaryDirectory(prefix="toolframe-test-") as directory:
        root = Path(directory)
        env = _environment(root)
        venv = root / "adapter"
        links = [
            arg for path in request["find_links"] for arg in ("--find-links", path)
        ]
        create = [uv, "--no-config", "venv", "--python", sys.executable, venv]
        install = [
            uv,
            "--no-config",
            "pip",
            "install",
            "--python",
            venv / "bin/python",
            *links,
            requirement,
        ]
        async with asyncio.timeout(timeout):
            async with _child(create, root, env) as process:
                if await process.wait():
                    raise _TestError(
                        "Cannot create a test environment. Check uv and temporary directory access."
                    )
            async with _child(install, root, env) as process:
                if await process.wait():
                    package = (
                        _DEFAULT_ADAPTER
                        if arguments.adapter is None
                        else "the selected test adapter"
                    )
                    raise _TestError(
                        f"Cannot install {package}. Check the package and PyPI access or supply wheels with --find-links DIR."
                    )
        script = _entry_point(venv, name)
        # Testkit enforces its own deadline and needs time to stop Core before
        # returning a timeout report. Bound unresponsive third-party adapters too.
        grace = 10 if name == "toolframe-testkit" else 0
        return await _invoke(script, root, env, request, grace=grace)


def run_test(arguments):
    try:
        report = asyncio.run(_run(arguments))
    except _TestError as error:
        report = _report("error", str(error))
    except (TimeoutError, KeyboardInterrupt) as reason:
        report = _aborted(reason)
    except OSError, ValueError, PluginError:
        report = _report(
            "error",
            "Cannot run the test adapter. Check uv, temporary storage and the selected package.",
        )
    if (
        report["status"] in {"timeout", "interrupted"}
        and report["log_directory"] is None
    ):
        # A failure during installation or forced stop can precede adapter logs.
        # Only retain Core's own status, never raw installer or adapter output.
        with suppress(OSError):
            parent = arguments.output_directory.resolve()
            parent.mkdir(parents=True, exist_ok=True)
            logs = tempfile.mkdtemp(prefix="core-", dir=parent)
            (Path(logs) / "status.log").write_text(report["status"] + "\n")
            if _safe_log_directory(logs):
                report["log_directory"] = logs
    return _emit(report, getattr(arguments, "json", False))
