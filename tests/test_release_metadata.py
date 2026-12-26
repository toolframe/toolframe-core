"""Check the installed host against the native launcher and bundled catalog."""

import json
import tomllib
from importlib.metadata import requires, version
from pathlib import Path

from packaging.requirements import Requirement

from toolframe_core import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_host_launcher_and_basic_template_share_a_version():
    cargo = tomllib.loads((ROOT / "Cargo.toml").read_text())
    catalog = json.loads(
        (ROOT / "src/toolframe_core/authoring_catalog.json").read_text()
    )
    (core,) = [
        item for item in catalog["packages"] if item["distribution"] == "toolframe-core"
    ]
    assert version("toolframe-core") == __version__ == cargo["package"]["version"]
    assert core["source"]["version"] == __version__


def test_host_pins_one_sdk_and_keeps_the_mcp_client_optional():
    requirements = [Requirement(item) for item in requires("toolframe-core")]
    sdk = version("toolframe-sdk")
    assert {req for req in requirements if req.name == "toolframe-sdk"} == {
        Requirement(f"toolframe-sdk=={sdk}"),
        Requirement(f'toolframe-sdk[tracing]=={sdk}; extra == "tracing"'),
    }
    base = {req.name for req in requirements if req.marker is None}
    client = {
        req.name
        for req in requirements
        if req.marker and req.marker.evaluate({"extra": "mcp"})
    }
    assert client == {"mcp", "httpx2"}
    servers = {"fastmcp", "toolframe-fastmcp", "toolframe-mcp"}
    assert base.isdisjoint(client | servers | {"toolframe-testkit"})
