"""Upgrade a disabled bundled plugin across releases using real executables."""

import argparse
import hashlib
import html
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import httpx
import native_console
import tomlkit
from ci.installed_locks import locked_hash
from ci.selection import checked_record, file_hash, record
from verification_workspace import create_workspace, managed_verification

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from toolframe_core._paths import VENV_PYTHON, relocate_lock


def locked_sdk(packages, directory, candidate_sdk=None):
    (sdk,) = [package for package in packages if package["name"] == "toolframe-sdk"]
    if candidate_sdk is not None:
        checksum = file_hash(candidate_sdk)
        artifacts = sdk.get("wheels") or [sdk["archive"]]
        if candidate_sdk.name != f"toolframe_sdk-{sdk['version']}-py3-none-any.whl" or {
            locked_hash(item, directory) for item in artifacts
        } != {checksum}:
            raise ValueError("Installed SDK differs from the selected candidate wheel")
        return sdk["version"], {
            "filename": candidate_sdk.name,
            "url": candidate_sdk.as_uri(),
            "sha256": checksum,
        }
    (wheel,) = sdk["wheels"]
    source = checked_record(
        "toolframe-sdk", {"version": sdk["version"], "wheel": record(wheel)}, "wheel"
    )
    return sdk["version"], source


def sdk_index(directory, wheels):
    """Expose exact historical and candidate SDK files for this upgrade only."""
    project = directory / "toolframe-sdk"
    project.mkdir(parents=True)
    links = []
    for wheel in wheels:
        url = html.escape(f"{wheel['url']}#sha256={wheel['sha256']}", quote=True)
        links.append(f'<a href="{url}">{html.escape(wheel["filename"])}</a>')
    (project / "index.html").write_text("<!doctype html>\n" + "\n".join(links) + "\n")
    return directory.as_uri()


def entry_register_environment(
    home, candidate, active_id, expected=None, candidate_sdk=None
):
    environment = candidate["environment"]
    identifier = environment["id"]
    if identifier != active_id:
        raise ValueError("Live Entry Register worker uses a different environment")
    directory = home / ".toolframe/environments" / identifier
    python = home / environment["python"]
    if (
        python != directory / VENV_PYTHON
        or (directory / ".ready").read_text() != identifier
    ):
        raise ValueError(
            "Entry Register environment does not identify its installed Python"
        )
    lock = (directory / "pylock.toml").read_bytes()
    expanded = tomlkit.dumps(
        relocate_lock(tomlkit.parse(environment["lock"]), home, expand=True)
    )
    if lock != expanded.replace("\n", os.linesep).encode("utf-8"):
        raise ValueError("Entry Register installed pylock differs from its saved lock")
    packages = tomllib.loads(lock.decode())["packages"]
    if any(package["name"] == "toolframe-core" for package in packages):
        raise ValueError(
            "The retained Entry Register backend must be independent of Core"
        )
    version, wheel = locked_sdk(packages, directory, candidate_sdk)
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
    old = directory / ("previous" + args.previous_binary.suffix)
    new = directory / ("toolframe" + args.binary.suffix)
    same_release = args.binary.resolve() == args.previous_binary.resolve()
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
    candidate_env = {**env, "TOOLFRAME_RUNTIME_ROOT": str(runtime_root / "candidate")}
    candidate_sdk = None
    if args.wheelhouse:
        wheels = args.wheelhouse.resolve()
        (candidate_sdk,) = wheels.glob("toolframe_sdk-*.whl")
        candidate_env["TOOLFRAME_WHEELHOUSE"] = str(wheels)
        if same_release:
            previous_env["TOOLFRAME_WHEELHOUSE"] = str(wheels)
    if not same_release:
        # Historical Core must resolve its original SDK from PyPI.
        previous_env.pop("UV_INDEX", None)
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
    baseline_core = (
        subprocess.check_output([new, "--version"], text=True).strip().split()[1]
        if same_release
        else "0.8.0"
    )
    if not any(
        p["name"] == "toolframe-core" and p["version"] == baseline_core
        for p in host_packages
    ):
        raise ValueError(f"Expected Toolframe {baseline_core} as the baseline")
    baseline_sdk = candidate_sdk if same_release else None
    baseline_version, baseline_wheel = locked_sdk(
        host_packages, host_lock.parent, baseline_sdk
    )
    if not same_release:
        previous_env.update(
            UV_INDEX=sdk_index(directory / "previous-index", [baseline_wheel]),
            UV_INDEX_STRATEGY="first-index",
        )
    if candidate_sdk and not same_release:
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
        upgrade_index = sdk_index(directory / "upgrade-index", wheels)
        candidate_env.update(
            UV_INDEX=" ".join(
                filter(None, [upgrade_index, candidate_env.get("UV_INDEX")])
            ),
            UV_INDEX_STRATEGY="first-index",
        )
    report = {
        "baseline": "same-release restart" if same_release else "prior release",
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

    def get(path):
        response = client.get("/_toolframe/v1/" + path)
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
        process = native_console.start(
            [str(binary), "--home", str(home), "serve"],
            env=previous_env if binary == old else candidate_env,
            cwd=directory,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                assert process.poll() is None, f"Core exited: {log.name}"
                try:
                    status = get("status")
                    if sum(
                        bool(row["healthy"]) for row in status["plugins"]
                    ) == count and not any(
                        op["status"] in {"queued", "running"}
                        for op in status["operations"]
                    ):
                        return process, log, status
                except httpx.HTTPError:
                    pass
                time.sleep(0.2)
            raise TimeoutError(f"Startup: {log.name}")
        except BaseException:
            stop(process, log)
            raise

    def stop(process, log):
        native_console.stop(process)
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
        original_package = entry_register_candidate(home)
        original_environment = entry_register_environment(
            home,
            original_package,
            original["active_status"]["environment"],
            candidate_sdk=baseline_sdk,
        )
        if (
            original_environment["sdk_version"],
            original_environment["sdk_wheel_sha256"],
        ) != (baseline_version, baseline_wheel["sha256"]):
            raise ValueError(
                "The old worker did not install the SDK from its host's release"
            )
        report["original_environment"] = original_environment
        response = client.post(
            "/_toolframe/v1/services/entry-register/entry-register.entries/create_entry",
            json={"label": "Retained upgrade row", "value": 42},
        )
        response.raise_for_status()
        reviewed("disable")
        assert not row(get("status"))["desired"]["enabled"]
        record(
            "Old executable installs seven plugins, saves business data and disables Entry Register"
        )
    finally:
        stop(process, log)
    before = (home / "toolframe.toml").read_bytes()
    original_links = (
        tomlkit.parse(before.decode("utf-8")).get("packages", {}).get("find_links", [])
    )
    if "TOOLFRAME_WHEELHOUSE" not in previous_env:
        assert original_links == []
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
                candidate_sdk=baseline_sdk,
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
        response = client.post(
            "/api/entry-register/entry-register.entries/list_entries", json={}
        )
        response.raise_for_status()
        entries = response.json()
        assert entries["count"] == 1 and entries["entries"][0]["value"] == 42
        final = tomlkit.parse((home / "toolframe.toml").read_text())
        assert (
            final["plugins"]["entry-register"]["source"]
            == original["desired"]["source"]
        )
        assert final.get("packages", {}).get("find_links", []) == original_links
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
