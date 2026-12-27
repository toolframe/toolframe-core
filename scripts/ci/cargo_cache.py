"""Fingerprint the native launcher build inputs, excluding the rebuilt crate."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

INPUTS = (
    "Cargo.lock",
    "Cargo.toml",
    "packaging/launcher/pyproject.toml",
    ".github/workflows/launcher.yml",
    "scripts/ci/cargo_cache.py",
)
FLAGS = (
    "CARGO_HOME",
    "CARGO_INCREMENTAL",
    "CARGO_ENCODED_RUSTFLAGS",
    "RUSTFLAGS",
    "MACOSX_DEPLOYMENT_TARGET",
    "SDKROOT",
    "CC",
    "CXX",
    "CFLAGS",
    "CXXFLAGS",
    "LDFLAGS",
)


def fingerprint(root, env, tools):
    files = [*INPUTS]
    for config in (".cargo/config", ".cargo/config.toml"):
        if (root / config).is_file():
            files.append(config)
    inputs = {
        "workspace": str(root),
        "files": {
            name: hashlib.sha256((root / name).read_bytes()).hexdigest()
            for name in files
        },
        "tools": tools,
        "flags": {
            key: value
            for key, value in env.items()
            if key in FLAGS
            or key.startswith(("CARGO_BUILD_", "CARGO_PROFILE_", "CARGO_TARGET_"))
        },
    }
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def main():
    rust = f"+{os.environ['TOOLFRAME_RUST']}"
    commands = [["rustc", rust, "-vV"], ["cargo", rust, "-V"], ["cc", "--version"]]
    if os.environ["RUNNER_OS"] == "macOS":
        commands.append(["xcrun", "--sdk", "macosx", "--show-sdk-version"])
    tools = [subprocess.check_output(command, text=True) for command in commands]
    print(f"hash={fingerprint(Path.cwd(), os.environ, tools)}")


if __name__ == "__main__":
    main()
