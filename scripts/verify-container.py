"""Exercise a container through Docker, HTTP and the public Toolframe CLI."""

import argparse
import json
import re
import subprocess
import time
import tomllib
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from ci import installed_locks

SECURITY = ("--cap-drop", "ALL", "--security-opt", "no-new-privileges:true")


def docker(*args, check=True, timeout=300, input_text=None):
    result = subprocess.run(
        ["docker", *map(str, args)],
        capture_output=True,
        input=input_text,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and result.returncode:
        raise RuntimeError(f"docker {args[0]} failed: {result.stdout}\n{result.stderr}")
    return result


def wait_healthy(container, timeout=120):
    deadline = time.monotonic() + timeout
    while True:
        state = json.loads(docker("inspect", container).stdout)[0]["State"]
        health = state["Health"]
        if state["Running"] and health["Status"] == "healthy":
            return
        if not state["Running"] or health["Status"] not in {"starting", "unhealthy"}:
            raise RuntimeError(f"Docker health check failed: {health}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Docker health check timed out: {health}")
        time.sleep(1)


def wait_ready(container, enabled, *, timeout=300):
    deadline = time.monotonic() + timeout
    active = set()
    while time.monotonic() < deadline:
        running = json.loads(docker("inspect", container).stdout)[0]["State"]["Running"]
        if not running:
            raise RuntimeError(
                docker("logs", container).stdout + docker("logs", container).stderr
            )
        result = docker(
            "exec",
            container,
            "toolframe",
            "--home",
            "/data",
            "status",
            "--json",
            "--check",
            check=False,
        )
        if result.stdout:
            status = json.loads(result.stdout)
            active = set(installed_locks.active_plugins(status.get("plugins", [])))
            if result.returncode == 0 and active == enabled:
                return status
            operations = status.get("operations", [])
            if operations and operations[0]["status"] in (
                "failed",
                "failed_recovered",
            ):
                raise RuntimeError(json.dumps(operations[0].get("error")))
        time.sleep(1)
    raise TimeoutError(
        f"Application did not become ready; missing plugins: {sorted(enabled - active)}, unexpected active plugins: {sorted(active - enabled)}"
    )


def start_application(image, platform, container, volume, *, offline, install=()):
    common = [
        "run",
        "-d",
        "--platform",
        platform,
        *SECURITY,
        "--name",
        container,
        "-v",
        f"{volume}:/data",
    ]
    if offline:
        docker(
            *common,
            "--network",
            "none",
            image,
            "--offline",
            "serve",
            "--host",
            "0.0.0.0",
        )
    else:
        docker(*common, *install, "-p", "127.0.0.1::9876", image)


def installed_dependency_evidence(container, index, plugins):
    # The shipped image needs only its Python interpreter to read its real locks.
    response = docker(
        "exec",
        "-i",
        container,
        "/opt/toolframe/python3",
        "-I",
        "-",
        "/opt/toolframe/runtime",
        "/data",
        input_text=Path(installed_locks.__file__).read_text(),
    )
    return installed_locks.verify(index, json.loads(response.stdout), plugins)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--variant", choices=("standard", "distroless"), required=True)
    parser.add_argument(
        "--platform", choices=("linux/amd64", "linux/arm64"), required=True
    )
    parser.add_argument("--scope", choices=("smoke", "full"), default="full")
    parser.add_argument("--expected-revision", help="Expected OCI source revision")
    parser.add_argument("--expected-version", help="Expected release version")
    parser.add_argument(
        "--dependency-index", type=Path, help="Verified CI first-party wheel index"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    result = json.dumps(verify(args), indent=2)
    args.output.write_text(result + "\n")
    print(result, flush=True)


def verify(args):
    prefix = "toolframe-check-" + uuid.uuid4().hex[:12]
    container, volume = prefix, prefix + "-data"
    report = {
        "image": args.image,
        "variant": args.variant,
        "platform": args.platform,
        "scope": args.scope,
    }
    info = json.loads(docker("image", "inspect", args.image).stdout)[0]
    report.update(image_id=info["Id"], size_bytes=info["Size"])
    assert info["Config"]["User"] == "65532:65532"
    assert info["Os"] == "linux"
    assert info["Architecture"] == args.platform.split("/")[1]
    assert "/data" in info["Config"]["Volumes"]
    assert "9876/tcp" in info["Config"]["ExposedPorts"]
    assert info["Config"]["Entrypoint"][:2] == ["/usr/bin/tini", "--"]
    healthcheck = info["Config"]["Healthcheck"]["Test"]
    assert healthcheck == [
        "CMD",
        "/opt/toolframe/python3",
        "/usr/local/lib/toolframe/healthcheck.py",
    ], healthcheck
    assert info["Config"]["StopSignal"] == "SIGTERM"
    run = ["run", "--rm", "--platform", args.platform, *SECURITY]
    labels = info["Config"]["Labels"]
    version = labels["org.opencontainers.image.version"]
    if args.expected_version:
        assert version == args.expected_version, version
    if args.expected_revision:
        assert labels["org.opencontainers.image.revision"] == args.expected_revision
        report["revision"] = args.expected_revision
    # The entrypoint's --home argument routes --version to the installed Core.
    assert (
        docker(
            *run, "--network", "none", args.image, "--offline", "--version"
        ).stdout.strip()
        == f"toolframe {version}"
    )
    report["version"] = version
    # Verify the prebuilt executable in each final image, including Distroless.
    dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
    pin = re.search(
        r"^FROM ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+)@sha256:[0-9a-f]{64} AS upstream-uv$",
        dockerfile.read_text(),
        re.MULTILINE,
    )
    assert pin, "Expected a digest-pinned official uv image"
    report["uv"] = docker(
        *run,
        "--network",
        "none",
        "--entrypoint",
        "/usr/local/bin/uv",
        args.image,
        "--version",
    ).stdout.strip()
    assert report["uv"].split()[:2] == ["uv", pin[1]], report["uv"]
    # A fresh container must have an offline Core, even without any application volume.
    docker(*run, "--network", "none", args.image, "--offline", "--help")
    report["cold_offline_core"] = True
    runtime_probe = (
        "import bz2, ctypes, importlib.util, lzma, os, pathlib, platform, sqlite3, ssl; "
        "assert os.getuid() == 65532; "
        "assert platform.python_version() == '3.14.7'; "
        "uv = pathlib.Path(os.environ['TOOLFRAME_UV']); "
        "assert uv == pathlib.Path('/usr/local/bin/uv'); "
        "header = uv.open('rb').read(20); "
        "assert header[:6] == b'\\x7fELF\\x02\\x01'; "
        "assert int.from_bytes(header[18:20], 'little') == {'x86_64': 62, 'aarch64': 183}[platform.machine()]; "
        "assert all((pathlib.Path('/usr/share/doc/uv') / name).read_text() for name in ('LICENSE-MIT', 'LICENSE-APACHE')); "
        "assert not os.path.lexists('/opt/toolframe-ci-index'), 'CI wheel index remains in the image'; "
        "assert 'UV_INDEX' not in os.environ and 'UV_INDEX_STRATEGY' not in os.environ, 'CI uv environment remains in the image'; "
        "assert not pathlib.Path('/data/toolframe.toml').exists(); "
        "assert not pathlib.Path('/data/.toolframe/management.token').exists(); "
        "assert importlib.util.find_spec('pip') is None; "
        "assert importlib.util.find_spec('ensurepip') is None; "
        "status = dict(line.split(':', 1) for line in pathlib.Path('/proc/self/status').read_text().splitlines() if ':' in line); "
        "assert status['NoNewPrivs'].strip() == '1'; "
        "assert int(status['CapBnd'].strip(), 16) == 0; "
        "assert not any(p.is_file() and p.stat().st_mode & 0o6000 for p in pathlib.Path('/usr').rglob('*')); "
        f"assert pathlib.Path('/bin/sh').exists() == {args.variant == 'standard'}; "
        "print(platform.machine())"
    )
    report["runtime_architecture"] = docker(
        *run, "--entrypoint", "/opt/toolframe/python3", args.image, "-c", runtime_probe
    ).stdout.strip()
    machine = {"linux/amd64": "x86_64", "linux/arm64": "aarch64"}[args.platform]
    assert report["runtime_architecture"] == machine, report["runtime_architecture"]
    report["runtime_hardening"] = True
    if args.variant == "standard":
        docker(*run, "--entrypoint", "/bin/sh", args.image, "-ec", "git --version")
    else:
        packages = (
            (
                Path(__file__).resolve().parents[1]
                / "containers/distroless-debian-packages.txt"
            )
            .read_text()
            .splitlines()
        )
        loader = {
            "x86_64": "/lib64/ld-linux-x86-64.so.2",
            "aarch64": "/lib/ld-linux-aarch64.so.1",
        }[machine]
        inventory_probe = """
import subprocess, sys
from email.parser import Parser
from pathlib import Path

loader, *packages = sys.argv[1:]
inventory = Path('/var/lib/dpkg/status.d')
assert not Path('/usr/bin/git').exists()
assert all((inventory / name).is_file() for name in packages)
version = Parser().parsestr((inventory / 'libc6').read_text())['Version']
banner = subprocess.check_output([loader, '--version'], text=True).splitlines()[0]
assert f'(Debian GLIBC {version})' in banner, (version, banner)
print(version)
"""
        report["glibc_version"] = docker(
            *run,
            "--entrypoint",
            "/opt/toolframe/python3",
            args.image,
            "-c",
            inventory_probe,
            loader,
            *packages,
        ).stdout.strip()
        report["copied_package_inventory"] = True
    # Verify PID 1 adopts and reaps an orphan after its original parent exits.
    reaping_probe = """
import os, pathlib, time
assert pathlib.Path('/proc/1/comm').read_text().strip() == 'tini'
read_fd, write_fd = os.pipe()
child = os.fork()
if child == 0:
    os.close(read_fd)
    grandchild = os.fork()
    if grandchild == 0:
        os.close(write_fd)
        time.sleep(0.2)
        os._exit(0)
    os.write(write_fd, str(grandchild).encode())
    os._exit(0)
os.close(write_fd)
orphan = int(os.read(read_fd, 100))
os.close(read_fd)
os.waitpid(child, 0)
deadline = time.monotonic() + 5
while pathlib.Path(f'/proc/{orphan}').exists():
    assert time.monotonic() < deadline, 'Tini did not reap the orphan'
    time.sleep(0.05)
"""
    docker(
        *run,
        "--entrypoint",
        "/usr/bin/tini",
        args.image,
        "--",
        "/opt/toolframe/python3",
        "-c",
        reaping_probe,
    )
    report["tini_orphan_reaping"] = True
    docker("volume", "create", volume)

    def cli(*arguments):
        return docker(
            "exec", container, "/usr/local/bin/toolframe", "--home", "/data", *arguments
        )

    def api(path, data=None):
        # Read the token inside the container; never put it in argv or evidence.
        script = (
            "import json,urllib.request; from pathlib import Path; "
            "token=Path('/data/.toolframe/management.token').read_text().strip(); "
            f"data={data!r}; "
            f"req=urllib.request.Request('http://127.0.0.1:9876'+{path!r}, "
            "data=json.dumps(data).encode() if data is not None else None, "
            "headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'}); "
            "print(urllib.request.urlopen(req,timeout=10).read().decode())"
        )
        return json.loads(
            docker("exec", container, "/opt/toolframe/python3", "-c", script).stdout
        )

    def stop(label):
        start = time.monotonic()
        docker("stop", "--time", "40", container, timeout=50)
        state = json.loads(docker("inspect", container).stdout)[0]["State"]
        logs = docker("logs", container)
        text = logs.stdout + logs.stderr
        args.output.with_suffix(f".{label}.log").write_text(text)
        assert state["ExitCode"] in (0, 143), state
        assert "Stopped." in text.splitlines()
        report[label + "_stop_seconds"] = round(time.monotonic() - start, 2)
        report[label + "_exit_code"] = state["ExitCode"]
        docker("rm", container)

    try:
        template = ["--template", "entry-register"] if args.scope == "full" else []
        install = []
        if args.dependency_index and template:
            install.extend(
                [
                    "--mount",
                    f"type=bind,source={args.dependency_index.resolve()},target=/opt/toolframe-ci-index,readonly",
                    "--env",
                    "UV_INDEX=file:///opt/toolframe-ci-index",
                    "--env",
                    "UV_INDEX_STRATEGY=first-index",
                ]
            )
        docker(*run, *install, "-v", f"{volume}:/data", args.image, "init", *template)
        start_application(
            args.image, args.platform, container, volume, offline=False, install=install
        )
        composition = docker(
            "exec",
            container,
            "/opt/toolframe/python3",
            "-I",
            "-c",
            "from pathlib import Path; print(Path('/data/toolframe.toml').read_text())",
        )
        enabled = installed_locks.enabled_plugin_ids(tomllib.loads(composition.stdout))
        state = wait_ready(container, enabled)
        assert len(state["plugins"]) == (7 if template else 0), state
        if args.dependency_index:
            online_evidence = installed_dependency_evidence(
                container, args.dependency_index, state["plugins"]
            )
            report.update(online_evidence)
        assert api("/_toolframe/v1/readiness")["ready"]
        pid1 = docker(
            "exec", container, "/usr/bin/ps", "-p", "1", "-o", "comm="
        ).stdout.strip()
        assert pid1 == "tini", pid1
        wait_healthy(container)
        report["docker_health"] = "healthy"
        address = docker("port", container, "9876/tcp").stdout.strip()
        endpoint = "http://" + address
        with urllib.request.urlopen(endpoint + "/healthz", timeout=10) as response:
            assert response.status == 200
        report["volume_startup_and_health"] = True
        if args.scope == "smoke":
            stop("online")
            return report
        with urllib.request.urlopen(endpoint + "/", timeout=10) as response:
            assert "streamlit" in response.read().decode().lower()
        with urllib.request.urlopen(endpoint + "/llms.txt", timeout=10) as response:
            assert "Entry Register" in response.read().decode()
        report["http_dashboard_llms"] = True
        service = "/_toolframe/v1/services/entry-register/entry-register.entries/"
        api(service + "create_entry", {"label": "Container acceptance", "value": -2.5})
        entries = api(service + "list_entries", {})
        assert entries["count"] == 1 and entries["entries"][0]["value"] == -2.5
        # Exercise an independent Streamable HTTP MCP client from outside the container.
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }

        def mcp(message):
            request = urllib.request.Request(
                endpoint + "/mcp", data=json.dumps(message).encode(), headers=headers
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                session = response.headers.get("Mcp-Session-Id")
                if session:
                    headers["Mcp-Session-Id"] = session
                body = response.read().decode()
                if not body:
                    return None
                if response.headers.get("Content-Type", "").startswith(
                    "text/event-stream"
                ):
                    body = next(
                        line[6:]
                        for line in body.splitlines()
                        if line.startswith("data: ")
                    )
                result = json.loads(body)
                assert "error" not in result, result
                return result.get("result")

        initialized = mcp(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "container-verification", "version": "1"},
                },
            }
        )
        headers["MCP-Protocol-Version"] = initialized["protocolVersion"]
        mcp({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = mcp({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["tools"]
        assert tools, "Template must publish at least one MCP tool"
        report["mcp_tools"] = [tool["name"] for tool in tools]
        operation = api(
            "/_toolframe/v1/operations",
            {"action": "reload", "params": {"id": "entry-register"}},
        )
        deadline = time.monotonic() + 120
        while operation["status"] in ("queued", "running"):
            assert time.monotonic() < deadline, operation
            time.sleep(0.5)
            operation = api("/_toolframe/v1/operations/" + operation["id"])
        assert operation["status"] == "succeeded", operation
        report["plugin_reload"] = True
        stop("online")
        # Recreate the container, retaining only /data. No runtime cache volume or network.
        start_application(args.image, args.platform, container, volume, offline=True)
        restored = wait_ready(container, enabled)
        if args.dependency_index:
            if (
                installed_dependency_evidence(
                    container, args.dependency_index, restored["plugins"]
                )
                != online_evidence
            ):
                raise ValueError(
                    "Offline recreation changed the selected host or worker wheels"
                )
            report["offline_wheel_hashes_verified"] = True
        entries = api(service + "list_entries", {})
        assert entries["count"] == 1 and entries["entries"][0]["value"] == -2.5
        cli("status", "--json", "--check")
        report["offline_recreation_retains_data"] = True
        stop("offline")
        return report
    finally:
        logs = docker("logs", container, check=False)
        if logs.returncode == 0:
            args.output.with_suffix(".failure.log").write_text(
                logs.stdout + logs.stderr
            )
        docker("rm", "--force", container, check=False)
        docker("volume", "rm", volume, check=False)


if __name__ == "__main__":
    main()
