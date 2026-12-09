"""Exercise the Windows download and uvx from the same initialized app directory."""

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import native_console


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--wheelhouse", type=Path, required=True)
    parser.add_argument("--uvx", default="uvx")
    parser.add_argument("--python", default="3.14.7")
    args = parser.parse_args()
    env = {**os.environ, "TOOLFRAME_WHEELHOUSE": str(args.wheelhouse.resolve())}
    direct = [str(args.binary.resolve())]
    uvx = [
        args.uvx,
        "--from",
        str(args.wheel.resolve()),
        "--python",
        args.python,
        "toolframe",
    ]
    with tempfile.TemporaryDirectory(prefix="toolframe startup ") as tmp:
        home = Path(tmp)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        subprocess.run(
            [*direct, "init", "--port", str(port)],
            cwd=home,
            env=env,
            check=True,
            timeout=300,
        )
        token_path = home / ".toolframe/management.token"
        token = None
        for label, command in (("exe", direct), ("uvx", uvx)):
            log_path = home / (label + ".log")
            with log_path.open("wb") as log:
                server = native_console.start(
                    command, cwd=home, env=env, stdout=log, stderr=log
                )
                try:
                    deadline = time.monotonic() + 180
                    while time.monotonic() < deadline:
                        if server.poll() is not None:
                            raise RuntimeError(log_path.read_text(errors="replace"))
                        try:
                            if token is None:
                                token = token_path.read_bytes()
                            req = urllib.request.Request(
                                f"http://127.0.0.1:{port}/_toolframe/v1/readiness",
                                headers={
                                    "Authorization": "Bearer " + token.decode().strip()
                                },
                            )
                            with urllib.request.urlopen(req, timeout=4) as response:
                                if json.load(response)["ready"]:
                                    break
                        except OSError:
                            pass
                        time.sleep(0.3)
                    else:
                        raise TimeoutError(f"{label} did not become ready")
                    subprocess.run(
                        [*direct, "status", "--check"],
                        cwd=home,
                        env=env,
                        check=True,
                        timeout=90,
                    )
                    duplicate = subprocess.run(
                        direct,
                        cwd=home,
                        env=env,
                        capture_output=True,
                        check=False,
                        timeout=90,
                    )
                    assert (
                        duplicate.returncode
                        and b"host_already_running" in duplicate.stderr
                    ), duplicate.stderr
                finally:
                    native_console.stop(server)
                    try:
                        server.wait(timeout=90)
                    except subprocess.TimeoutExpired:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(server.pid)],
                            check=False,
                        )
                        server.wait(timeout=15)
                        raise
            assert "Stopped." in log_path.read_text(errors="replace").splitlines()
            assert (home / ".toolframe/management.token").read_bytes() == token
            print(f"{label}: ready, duplicate host refused, clean shutdown", flush=True)


if __name__ == "__main__":
    main()
