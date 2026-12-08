import importlib.util
import json
import zlib
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "containers/verify-uv.py"
SPEC = importlib.util.spec_from_file_location("verify_container_uv", SCRIPT)
verify_uv = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify_uv)


@pytest.mark.parametrize(
    ("arch", "machine", "rsa", "expected_error"),
    [
        ("amd64", 62, "0.10.0", None),
        ("arm64", 183, "0.10.0", None),
        ("arm64", 62, "0.10.0", "Expected a Linux arm64"),
        ("amd64", 62, "0.9.0", "Expected rsa 0.10.0"),
    ],
)
def test_architecture_and_patched_inventory(
    tmp_path, monkeypatch, arch, machine, rsa, expected_error
):
    binary = tmp_path / "uv"
    binary.write_bytes(b"\x7fELF\x02\x01" + bytes(12) + machine.to_bytes(2, "little"))
    packages = [{"name": "uv", "version": "0.13.13"}, {"name": "rsa", "version": rsa}]

    def dump_section(command, *, check):
        assert check and command[:2] == ["objcopy", "--dump-section"]
        section, destination = command[2].split("=", 1)
        assert section == ".dep-v0" and command[3] == binary
        Path(destination).write_bytes(
            zlib.compress(json.dumps({"packages": packages}).encode())
        )

    monkeypatch.setattr(verify_uv.subprocess, "run", dump_section)
    if expected_error:
        with pytest.raises(ValueError, match=expected_error):
            verify_uv.verify(binary, arch)
    else:
        verify_uv.verify(binary, arch)
