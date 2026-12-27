"""Upgrade a disabled bundled plugin across releases using real executables."""

import argparse
import hashlib
import html
import json
import os
import platform
import shutil
import socket
import subprocess
import time
import tomllib
from pathlib import Path

import httpx
import tomlkit
from ci.selection import checked_record, file_hash, record
from verification_workspace import create_workspace, managed_verification

PREVIOUS_HEALTH_TTL = 30
PREVIOUS_HEALTH_INTERVAL = 10
CORE_503_CODES = {
    "host_closing",
    "core_state_unavailable",
    "core_state_ownership_lost",
    "plugin_reloading",
    "dependency_unavailable",
    "presentation_unavailable",
    "peer_closed",
    "cleanup_failed",
    "auth_unavailable",
    "auth_transition",
}


def locked_sdk(packages):
    (sdk,) = [package for package in packages if package["name"] == "toolframe-sdk"]
    (wheel,) = sdk["wheels"]
    source = checked_record(
        "toolframe-sdk", {"version": sdk["version"], "wheel": record(wheel)}, "wheel"
    )
    return sdk["version"], source


def index_wheels(directory, name, wheels):
    """Expose exact wheel URLs and hashes for this upgrade only."""
    project = directory / name
    project.mkdir(parents=True)
    links = []
    for wheel in wheels:
        url = html.escape(f"{wheel['url']}#sha256={wheel['sha256']}", quote=True)
        links.append(f'<a href="{url}">{html.escape(wheel["filename"])}</a>')
    (project / "index.html").write_text("<!doctype html>\n" + "\n".join(links) + "\n")
    return directory.as_uri()


def previous_worker_env(env, directory, sdk):
    index = index_wheels(directory, "toolframe-sdk", [sdk])
    if platform.system() == "Darwin" and platform.machine() == "x86_64":
        # Core 0.8.0 cannot pass --only-binary caio to its FastMCP resolver.
        # Offer the compatible PyPI wheel so uv can backtrack through aiofile
        # without compiling Rust during startup. Constraints break pylock sync.
        caio = record(
            {
                "url": (
                    "https://files.pythonhosted.org/packages/07/89/"
                    "8ac66be63f2996ed79d1e22f12ebe36711bcf1c25347b8d7a44d0287244c/"
                    "caio-0.13.0-py3-none-any.whl"
                ),
                "hashes": {
                    "sha256": "8ec40931468f9d88a70f24088e0600eee709d0f8463099081eafcc1983358bf7"
                },
            }
        )
        index_wheels(directory, "caio", [caio])
    return {**env, "UV_INDEX": index, "UV_INDEX_STRATEGY": "first-index"}


def entry_register_environment(home, candidate, active_id, expected=None):
    environment = candidate["environment"]
    identifier = environment["id"]
    if identifier != active_id:
        raise ValueError("Live Entry Register worker uses a different environment")
    directory = home / ".toolframe/environments" / identifier
    python = home / environment["python"]
    if (
        python != directory / "bin/python"
        or (directory / ".ready").read_text() != identifier
    ):
        raise ValueError(
            "Entry Register environment does not identify its installed Python"
        )
    lock = (directory / "pylock.toml").read_bytes()
    if lock != environment["lock"].replace("${TOOLFRAME_HOME}", str(home)).encode():
        raise ValueError("Entry Register installed pylock differs from its saved lock")
    packages = tomllib.loads(lock.decode())["packages"]
    if any(package["name"] == "toolframe-core" for package in packages):
        raise ValueError(
            "The retained Entry Register backend must be independent of Core"
        )
    version, wheel = locked_sdk(packages)
    installed = subprocess.check_output(
        [
            python,
            "-I",
            "-c",
            "from importlib.metadata import version; print(version('toolframe-sdk'))",
        ],
        text=True,
    ).strip()
    if installed != version or environment["runtime_profile"]["sdk_version"] != version:
        raise ValueError(
            "Entry Register installed SDK or runtime profile differs from its lock"
        )
    observed = {
        "id": identifier,
        "pylock_sha256": hashlib.sha256(lock).hexdigest(),
        "sdk_version": version,
        "sdk_wheel_sha256": wheel["sha256"],
    }
    if expected is not None and observed != expected:
        raise ValueError(
            f"Entry Register backend environment changed: {expected} -> {observed}"
        )
    return observed


def entry_register_candidate(home):
    return json.loads((home / "toolframe.lock").read_text())["plugins"][
        "entry-register"
    ]["current_candidate"]


def previous_health_is_fresh(plugins):
    # Core 0.8.0 records wall-clock observations during preparation. The oldest
    # must still cover one normal probe interval when we admit the first write.
    now = time.time()
    earliest = now - (PREVIOUS_HEALTH_TTL - PREVIOUS_HEALTH_INTERVAL)
    for plugin in plugins:
        runtime = plugin.get("runtime")
        observed = runtime.get("observed") if isinstance(runtime, dict) else None
        if type(observed) not in (int, float) or not earliest <= observed <= now:
            return False
    return True


def wait_for_startup(process, label, count, get):
    deadline = time.monotonic() + 120
    progress = "status unavailable"
    while True:
        if process.poll() is not None:
            raise RuntimeError(f"{label} Core exited during startup")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            status = get("status", timeout=min(30, remaining))
        except httpx.HTTPError:
            progress = "status unavailable"
        else:
            operations = status["operations"]
            # The journal is newest first and survives the executable upgrade.
            startup = next(
                (
                    op
                    for op in operations
                    if op["kind"] == "apply" and op["request"].get("startup")
                ),
                {},
            )
            healthy = sum(bool(row["healthy"]) for row in status["plugins"])
            pending = sum(op["status"] in ("queued", "running") for op in operations)
            phase = startup.get("phase")
            if phase not in (
                "capture_validate",
                "preflight",
                "prepare_resources",
                "activating",
                "publishing",
                "complete",
            ):
                phase = "unknown"
            progress = f"phase={phase}, healthy={healthy}/{count}, pending={pending}"
            state = startup.get("status")
            if state in ("failed", "failed_recovered", "cancelled"):
                # The management endpoint stays live after a failed apply.
                # Error text and details can include credentials or command output.
                code = (startup.get("error") or {}).get("code")
                if code not in (
                    "package_command_failed",
                    "operation_failed",
                    "health_failed",
                    "activation_failed",
                ):
                    code = "unknown"
                raise RuntimeError(f"{label} startup {state} (code={code}, {progress})")
            if state == "succeeded" and healthy == count and not pending:
                if label == "previous" and not previous_health_is_fresh(
                    status["plugins"]
                ):
                    progress += ", observations=stale"
                else:
                    # HTTP timeouts bound individual I/O phases, not the whole request.
                    if time.monotonic() >= deadline:
                        break
                    return status
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.2, remaining))
    raise TimeoutError(f"{label} startup timed out ({progress})")


def service_error_code(response):
    if len(response.content) > 4096:
        return "unknown"
    try:
        payload = response.json()
    except ValueError, RecursionError:
        return "unknown"
    match payload:
        case {"error": {"code": str(code)}} if code in CORE_503_CODES:
            return code
    return "unknown"


def entry_request(client, stage):
    if stage == "previous":
        prefix, operation = "/_toolframe/v1/services", "create_entry"
        data = {"label": "Retained upgrade row", "value": 42}
    elif stage == "upgraded":
        prefix, operation = "/api", "list_entries"
        data = {}
    else:
        raise ValueError("Unknown Entry Register stage")
    path = f"{prefix}/entry-register/entry-register.entries/{operation}"
    try:
        response = client.post(path, json=data)
    except httpx.HTTPError:
        status = code = "unknown"
    else:
        status = response.status_code
        if type(status) is int and 200 <= status < 300:
            return response
        if type(status) is not int or not 400 <= status <= 599:
            status = "unknown"
        code = service_error_code(response) if status == 503 else "unknown"
    # Keep request URLs, reason phrases and plugin-controlled text out of CI.
    raise RuntimeError(
        f"Entry Register {stage} {operation} failed with HTTP {status} (code={code})"
    )


def save_previous_entry(client, home, original, expected_sdk):
    # Write before filesystem reads and the installed-SDK subprocess can age the
    # observations we just checked. Verify the original environment before disable.
    entry_request(client, "previous")
    package = entry_register_candidate(home)
    environment = entry_register_environment(
        home, package, original["active_status"]["environment"]
    )
    if (environment["sdk_version"], environment["sdk_wheel_sha256"]) != expected_sdk:
        raise ValueError(
            "The old worker did not install the SDK from its host's release"
        )
    return package, environment


@managed_verification
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-binary", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument("--wheelhouse", type=Path)
    args = parser.parse_args()
    directory = create_workspace("toolframe-retained-", evidence=args.output)
    old, new = directory / "previous", directory / "toolframe"
    shutil.copy2(args.previous_binary.resolve(), old)
    shutil.copy2(args.binary.resolve(), new)
    home = directory / "app"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TOOLFRAME_") and key not in {"PYTHONHOME", "PYTHONPATH"}
    }
    runtime_root = (
        args.runtime_root.resolve() if args.runtime_root else directory / "runtime"
    )
    previous_env = {**env, "TOOLFRAME_RUNTIME_ROOT": str(runtime_root / "previous")}
    # The previous Core creates a real old application and resolves its historical SDK.
    # The candidate's index contains only the newly selected first-party wheels.
    previous_env.pop("UV_INDEX", None)
    candidate_env = {**env, "TOOLFRAME_RUNTIME_ROOT": str(runtime_root / "candidate")}
    if args.wheelhouse:
        candidate_env["TOOLFRAME_WHEELHOUSE"] = str(args.wheelhouse.resolve())
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    subprocess.run(
        [
            str(old),
            "--home",
            str(home),
            "init",
            "--template",
            "entry-register",
            "--port",
            str(port),
        ],
        env=previous_env,
        cwd=directory,
        capture_output=True,
        check=True,
        timeout=180,
    )
    # The original release did not constrain every worker to the host's SDK.
    # Its installed public host lock identifies the exact SDK available at release.
    (host_lock,) = (runtime_root / "previous/core").glob("*/pylock.toml")
    host_packages = tomllib.loads(host_lock.read_text())["packages"]
    if not any(
        p["name"] == "toolframe-core" and p["version"] == "0.8.0" for p in host_packages
    ):
        raise ValueError("Expected the published Toolframe 0.8.0 baseline")
    baseline_version, baseline_wheel = locked_sdk(host_packages)
    previous_env = previous_worker_env(
        previous_env, directory / "previous-index", baseline_wheel
    )
    if args.wheelhouse:
        (candidate_sdk,) = args.wheelhouse.resolve().glob("toolframe_sdk-*.whl")
        wheels = [baseline_wheel]
        checksum = file_hash(candidate_sdk)
        if candidate_sdk.name != baseline_wheel["filename"]:
            wheels.append(
                {
                    "filename": candidate_sdk.name,
                    "url": candidate_sdk.as_uri(),
                    "sha256": checksum,
                }
            )
        elif checksum != baseline_wheel["sha256"]:
            raise ValueError(
                "Candidate SDK conflicts with the original published wheel"
            )
        upgrade_index = index_wheels(
            directory / "upgrade-index", "toolframe-sdk", wheels
        )
        candidate_env.update(
            UV_INDEX=" ".join(
                filter(None, [upgrade_index, candidate_env.get("UV_INDEX")])
            ),
            UV_INDEX_STRATEGY="first-index",
        )
    report = {
        "previous_binary": str(args.previous_binary.resolve()),
        "previous_binary_sha256": hashlib.sha256(old.read_bytes()).hexdigest(),
        "binary": str(args.binary.resolve()),
        "binary_sha256": hashlib.sha256(new.read_bytes()).hexdigest(),
        "diagnostics": str(directory),
        "checks": [],
        "passed": False,
    }
    client = httpx.Client(
        base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=30
    )

    def get(path, **options):
        response = client.get("/_toolframe/v1/" + path, **options)
        response.raise_for_status()
        return response.json()

    def operation(action, **params):
        response = client.post(
            "/_toolframe/v1/operations", json={"action": action, "params": params}
        )
        response.raise_for_status()
        identifier = response.json()["id"]
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            result = get("operations/" + identifier)
            if result["status"] not in {"queued", "running"}:
                assert result["status"] == "succeeded", result
                return result["result"]
            time.sleep(0.2)
        raise TimeoutError(identifier)

    def reviewed(action):
        before = (home / "toolframe.toml").read_bytes()
        params = {} if action == "apply" else {"id": "entry-register"}
        response = client.post(
            "/_toolframe/v1/operations",
            json={"action": "plan", "params": {"action": action, **params}},
        )
        response.raise_for_status()
        identifier = response.json()["id"]
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            pending = get("operations/" + identifier)
            if pending["status"] not in {"queued", "running"}:
                assert pending["status"] == "succeeded", pending
                break
            time.sleep(0.2)
        else:
            raise TimeoutError(identifier)
        assert (home / "toolframe.toml").read_bytes() == before
        plan = pending["result"]
        operation(
            action,
            **params,
            plan_id=plan["plan_id"],
            expected_revision=plan["basis"]["revision"],
        )

    def start(binary, label, count):
        log = (directory / (label + ".log")).open("wb")
        process = subprocess.Popen(
            [str(binary), "--home", str(home), "serve"],
            env=previous_env if binary == old else candidate_env,
            cwd=directory,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            status = wait_for_startup(process, label, count, get)
            return process, log, status
        except BaseException:
            stop(process, log)
            raise

    def stop(process, log):
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        log.close()

    def record(message):
        report["checks"].append(message)
        print(message, flush=True)

    def row(status):
        return next(
            item for item in status["plugins"] if item["id"] == "entry-register"
        )

    process, log, status = start(old, "previous", 7)
    try:
        original = row(status)
        original_package, original_environment = save_previous_entry(
            client, home, original, (baseline_version, baseline_wheel["sha256"])
        )
        report["original_environment"] = original_environment
        reviewed("disable")
        assert not row(get("status"))["desired"]["enabled"]
        record(
            "Old executable installs seven plugins, saves business data and disables Entry Register"
        )
    finally:
        stop(process, log)
    before = (home / "toolframe.toml").read_bytes()
    token_before = (home / ".toolframe/management.token").read_bytes()
    process, log, status = start(new, "upgraded", 6)
    try:
        assert (home / "toolframe.toml").read_bytes() == before
        assert not row(status)["desired"]["enabled"]

        def check_environment():
            active_id = row(get("status"))["active_status"]["environment"]
            return entry_register_environment(
                home,
                entry_register_candidate(home),
                active_id,
                expected=original_environment,
            )

        reviewed("enable")
        check_environment()
        reviewed("reload")
        check_environment()
        operation("validate", id="entry-register")
        reviewed("apply")
        check_environment()
        current = row(get("status"))
        assert current["healthy"]
        current_package = entry_register_candidate(home)
        for key in ("artifact", "artifact_hash", "version", "source"):
            assert current_package[key] == original_package[key], key
        assert (
            current["active_status"]["version"] == original["active_status"]["version"]
        )
        entries = entry_request(client, "upgraded").json()
        assert entries["count"] == 1 and entries["entries"][0]["value"] == 42
        final = tomlkit.parse((home / "toolframe.toml").read_text())
        assert (
            final["plugins"]["entry-register"]["source"]
            == original["desired"]["source"]
        )
        assert final.get("packages", {}).get("find_links", []) == []
        assert (home / ".toolframe/management.token").read_bytes() == token_before
        record(
            "New executable previews/enables/reloads/validates/applies the retained old package with unchanged version, wheel identity, source pin and business data"
        )
        operation("disable", id="entry-register")
        operation("enable", id="entry-register")
        operation("reload", id="entry-register")
        assert row(get("status"))["healthy"]
        record(
            "Direct lifecycle operations also restore the disabled plugin without a package update"
        )
        report["retained_environment"] = check_environment()
        record(
            "Entry Register retains the original backend environment, pylock and installed SDK"
        )
        report["retained_version"] = current["active_status"]["version"]
        report["retained_plugin_sha256"] = current_package["artifact_hash"]
        report["passed"] = True
    finally:
        stop(process, log)
        client.close()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
