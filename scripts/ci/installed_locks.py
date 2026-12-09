"""Verify the actual Core host and activated plugin wheels against the CI selection."""

import hashlib
import json
import sys
import tomllib
from pathlib import Path

HOST = {"toolframe-core", "toolframe-sdk", "fastapi-cordis"}


def locked_hash(artifact, directory):
    declared = artifact.get("hashes", {}).get("sha256")
    if "path" in artifact:
        path = directory / artifact["path"]
    elif artifact.get("url", "").startswith("file:"):
        path = Path.from_uri(artifact["url"])
    elif declared:
        return declared
    else:
        raise ValueError("A remote first-party wheel has no locked SHA-256")
    # uv can list the same local file from both a flat wheelhouse and a Simple index.
    # A flat-wheelhouse entry can omit the hash, so always compare the actual file.
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if declared and actual != declared:
        raise ValueError(f"Local wheel differs from its locked SHA-256: {path.name}")
    return actual


def lock_wheels(path):
    packages = {}
    for package in tomllib.loads(path.read_text())["packages"]:
        name = package["name"]
        if name == "fastapi-cordis" or name.startswith("toolframe-"):
            artifacts = package.get("wheels") or [package["archive"]]
            packages[name] = [locked_hash(item, path.parent) for item in artifacts]
    return packages


def enabled_plugin_ids(composition):
    return {
        name
        for name, plugin in composition.get("plugins", {}).items()
        if plugin.get("enabled", False)
    }


def active_plugins(plugins):
    return {item["id"]: item for item in plugins if item["active"]}


def collect(runtime, home):
    (host,) = (runtime / "core").glob("*/pylock.toml")
    locks = {"host": lock_wheels(host)}
    candidates = {}
    enabled = enabled_plugin_ids(tomllib.loads((home / "toolframe.toml").read_text()))
    stored = (
        json.loads((home / "toolframe.lock").read_text())["plugins"] if enabled else {}
    )
    for name in enabled:
        candidate = stored[name]["current_candidate"]
        artifact = home / candidate["artifact"]
        with artifact.open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        if candidate["artifact_hash"] != checksum:
            raise ValueError(
                f"Captured wheel differs from the application lock: {name}"
            )
        environments = []
        for key in ("environment", "ui_environment", "web_environment"):
            if key in candidate:
                env = candidate[key]["id"]
                environments.append(env)
                if env not in locks:
                    locks[env] = lock_wheels(
                        home / ".toolframe/environments" / env / "pylock.toml"
                    )
        candidates[name] = {
            "id": candidate["id"],
            "sha256": checksum,
            "environments": environments,
        }
    return {"locks": locks, "candidates": candidates}


def verify(index, snapshot, plugins):
    receipt = json.loads((index / "wheel-hashes.json").read_text())
    expected = receipt["wheels"]
    locks, candidates = snapshot["locks"], snapshot["candidates"]
    if not HOST <= locks["host"].keys():
        raise ValueError("Core host lock does not include Core, SDK and Cordis")
    active = active_plugins(plugins)
    if set(candidates) != set(active) or (plugins and not active):
        raise ValueError(
            "Enabled plugins in the application lock differ from the active plugins"
        )
    observed = {}
    for environment, packages in locks.items():
        for name, hashes in packages.items():
            if name not in expected or set(hashes) != {expected[name]}:
                raise ValueError(
                    f"{environment} locked a different {name} wheel: {hashes}"
                )
            observed[name] = hashes[0]
    loaded = {}
    for name, candidate in candidates.items():
        live = active[name]
        distribution = live["candidate_status"]["distribution"]
        checksum = candidate["sha256"]
        envs = candidate["environments"]
        if (
            live["active"] != candidate["id"]
            or live["active_status"]["artifact_hash"] != checksum
            or expected.get(distribution) != checksum
            or not envs
            or live["active_status"]["environment"] != envs[0]
        ):
            raise ValueError(
                f"Active {name} differs from the selected candidate or its locked environment"
            )
        for env in envs:
            if set(locks[env].get(distribution, [])) != {checksum}:
                raise ValueError(
                    f"Worker {env} has no matching wheel for active plugin {name}"
                )
        loaded[name] = distribution
    return {
        "selection_sha256": receipt["selection_sha256"],
        "installed_wheel_sha256": observed,
        "installed_plugins": loaded,
    }


if __name__ == "__main__":
    print(json.dumps(collect(Path(sys.argv[1]), Path(sys.argv[2]))))
