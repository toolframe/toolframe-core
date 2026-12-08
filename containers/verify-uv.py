"""Verify a container uv executable's architecture and embedded dependency versions."""

import argparse
import json
import subprocess
import tempfile
import zlib
from pathlib import Path


def verify(binary, arch):
    # ELF64 little-endian executables store the machine type at offset 18.
    with binary.open("rb") as stream:
        header = stream.read(20)
    machine = {"amd64": 62, "arm64": 183}[arch]
    if (
        header[:6] != b"\x7fELF\x02\x01"
        or int.from_bytes(header[18:20], "little") != machine
    ):
        raise ValueError(f"Expected a Linux {arch} executable")

    with tempfile.TemporaryDirectory() as directory:
        inventory = Path(directory) / "inventory"
        subprocess.run(
            [
                "objcopy",
                "--dump-section",
                f".dep-v0={inventory}",
                binary,
                Path(directory) / "uv",
            ],
            check=True,
        )
        packages = json.loads(zlib.decompress(inventory.read_bytes()))["packages"]
    for name, expected in {"uv": "0.13.13", "rsa": "0.10.0"}.items():
        versions = {
            package["version"] for package in packages if package["name"] == name
        }
        if versions != {expected}:
            raise ValueError(
                f"Expected {name} {expected} in the binary, found {sorted(versions)}"
            )
        print(f"Verified {name} {expected} for {arch}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("arch", choices=["amd64", "arm64"])
    args = parser.parse_args()
    verify(args.binary, args.arch)
