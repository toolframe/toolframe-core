"""Freeze the published first-party inputs used by all jobs in one Core CI run."""

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.request
import zipfile
from email.parser import BytesParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
PYTHON = "3.14.7"
PUBLIC_INDEX = "https://pypi.org/simple"
HOST = {"toolframe-sdk", "fastapi-cordis"}


def package_name(requirement):
    match = re.match(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", requirement)
    if not match:
        raise ValueError(f"Invalid package requirement: {requirement}")
    return re.sub(r"[-_.]+", "-", match[0]).lower()


def with_extra(requirement, extra):
    name, current, suffix = re.fullmatch(
        r"([a-zA-Z0-9_.-]+)(?:\[([^]]*)\])?(.*)", requirement
    ).groups()
    extras = set(current.split(",")) if current else set()
    extras.add(extra)
    return f"{name}[{','.join(sorted(extras))}]{suffix}"


def published_dependency(name):
    return name != "toolframe-core" and (
        name.startswith("toolframe-") or name in {"toolframe", "fastapi-cordis"}
    )


def wheel_metadata(path):
    with zipfile.ZipFile(path) as archive:
        (member,) = [
            n
            for n in archive.namelist()
            if re.fullmatch(r"[^/]+\.dist-info/METADATA", n)
        ]
        return BytesParser().parsebytes(archive.read(member), headersonly=True)


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def record(artifact):
    url = artifact["url"]
    parts = urlsplit(url)
    filename = unquote(parts.path.rsplit("/", 1)[-1])
    digest = artifact["hashes"]["sha256"]
    if (
        parts.scheme != "https"
        or parts.netloc != "files.pythonhosted.org"
        or parts.query
        or parts.fragment
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.!+-]*", filename)
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
    ):
        raise ValueError(f"Invalid PyPI artifact: {url}")
    return {"filename": filename, "sha256": digest, "url": url}


def download(url):
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                data = response.read()
            break
        except (URLError, TimeoutError, ConnectionError) as error:
            if isinstance(error, HTTPError) and error.code < 500 and error.code != 429:
                raise
            if attempt == 3:
                raise
            time.sleep(2**attempt)
    return data


def resolution_environment():
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("UV_", "PIP_"))
        or key in {"UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR"}
    }


class NoCompatibleVersion(ValueError):
    """uv found no version satisfying one isolated installation."""


def resolve_environment(requirements, requested, frozen=None):
    """Resolve one host or plugin worker using its own runtime constraints."""
    frozen = frozen or {}
    with tempfile.TemporaryDirectory() as temp:
        tmp = Path(temp)
        requirements_file = tmp / "requirements.in"
        requirements_file.write_text("\n".join(requirements) + "\n")
        limits = tmp / "constraints.txt"
        # The candidate checkout may declare a version that is not published yet.
        # Consult it only when a worker actually depends on Core.
        limits.write_text(constraints(frozen) + f"toolframe-core @ {ROOT.as_uri()}\n")
        lock = tmp / "pylock.toml"
        try:
            subprocess.run(
                [
                    "uv",
                    "--no-config",
                    "pip",
                    "compile",
                    "--no-sources",
                    "--default-index",
                    PUBLIC_INDEX,
                    "--prerelease",
                    "disallow",
                    "--python-version",
                    PYTHON,
                    "--resolution",
                    "highest",
                    "--refresh",
                    "--constraints",
                    limits,
                    "--format",
                    "pylock.toml",
                    "--output-file",
                    lock,
                    "--quiet",
                    requirements_file,
                ],
                cwd=tmp,
                env=resolution_environment(),
                check=True,
                stderr=subprocess.PIPE,
                text=True,
            )
        except subprocess.CalledProcessError as error:
            if "No solution found" in error.stderr:
                raise NoCompatibleVersion(error.stderr.strip()) from error
            print(error.stderr, file=sys.stderr)
            raise
        packages = tomllib.loads(lock.read_text())["packages"]
    found = {}
    names = {package["name"] for package in packages}
    if not requested <= names:
        raise ValueError(f"Missing resolved distributions: {requested - names}")
    for package in packages:
        name = package["name"]
        if not published_dependency(name):
            continue
        if name in frozen:
            if package["version"] != frozen[name]["version"]:
                raise ValueError(f"Resolver changed the shared version of {name}")
            continue
        pure = [
            artifact
            for artifact in package.get("wheels", [])
            if artifact["url"].endswith("-py3-none-any.whl")
        ]
        if len(pure) != 1 or "sdist" not in package or name in found:
            raise ValueError(
                f"Expected a portable wheel and source distribution for {name}"
            )
        version = package["version"]
        wheel = record(pure[0])
        sdist = record(package["sdist"])
        published = json.loads(download(f"https://pypi.org/pypi/{name}/{version}/json"))
        # uv allows an explicitly pinned yanked release. Check both selected files.
        available = {
            (item["filename"], item["digests"]["sha256"], item["url"])
            for item in published["urls"]
            if not item["yanked"]
        }
        if any(
            (entry["filename"], entry["sha256"], entry["url"]) not in available
            for entry in (wheel, sdist)
        ):
            raise ValueError(
                f"Selected file is unavailable or yanked: {name} {version}"
            )
        found[name] = {"version": version, "wheel": wheel, "sdist": sdist}
    return found


def resolve_cohort(requirements, names, extra, frozen, sdk):
    """Keep a shared presentation and each of its separate backends installable."""
    roots = [with_extra(requirements[name], extra) for name in names]
    exclusions = []
    while True:
        additions = resolve_environment([sdk, *roots, *exclusions], set(names), frozen)
        selected = {**frozen, **additions}
        for name in names:
            try:
                selected.update(
                    resolve_environment(
                        [sdk, with_extra(requirements[name], "backend")],
                        {name},
                        selected,
                    )
                )
            except NoCompatibleVersion:
                # The newest UI-compatible wheel can have an incompatible backend
                # extra. Let uv select the next eligible release for this plugin.
                exclusion = f"{name}!={selected[name]['version']}"
                if name in frozen or exclusion in exclusions:
                    raise
                exclusions.append(exclusion)
                break
        else:
            return {
                name: choice for name, choice in selected.items() if name not in frozen
            }


def checked_record(name, package, kind):
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise ValueError(f"Invalid package name in selection: {name}")
    version = package["version"]
    if not re.fullmatch(r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?", version):
        raise ValueError(f"Expected a stable public version for {name}: {version}")
    item = package[kind]
    if item != record({"url": item["url"], "hashes": {"sha256": item["sha256"]}}):
        raise ValueError(f"Invalid {kind} record for {name}")
    stem = f"{name.replace('-', '_')}-{version}"
    expected = stem + ("-py3-none-any.whl" if kind == "wheel" else ".tar.gz")
    if item["filename"] != expected:
        raise ValueError(f"Unexpected {kind} filename: {item['filename']}")
    return item


def fetch_files(directory, packages):
    def fetch(part):
        name, kind = part
        item = checked_record(name, packages[name], kind)
        path = directory / (kind + "s") / item["filename"]
        data = download(item["url"])
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError(f"Distribution hash mismatch: {path.name}")
        path.write_bytes(data)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(
            pool.map(
                fetch,
                ((name, kind) for name in packages for kind in ("wheel", "sdist")),
            )
        )


def recipe_requirements(directory, packages, template, *, enabled_only=False):
    name = package_name(template["source"].removeprefix("pypi:"))
    wheel = directory / "wheels" / packages[name]["wheel"]["filename"]
    with zipfile.ZipFile(wheel) as archive:
        recipe = tomllib.loads(archive.read(template["asset"]).decode())
    requirements = {}
    for plugin_id, plugin in recipe["plugins"].items():
        if enabled_only and not plugin.get("enabled", False):
            continue
        kind, requirement = plugin["source"].split(":", 1)
        if kind != "pypi":
            raise ValueError(
                f"Expected a published application plugin: {plugin['source']}"
            )
        requirements[plugin_id] = requirement
    return requirements


def inputs():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    template = json.loads((ROOT / "src/toolframe_core/templates.json").read_text())[
        "entry-register"
    ]
    supplemental = json.loads((ROOT / "scripts/ci/dependencies.json").read_text())
    return (
        project["dependencies"],
        template,
        supplemental["requirements"],
        supplemental["cohorts"],
    )


def constraints(packages):
    return "".join(
        f"{name}=={packages[name]['version']}\n" for name in sorted(packages)
    )


def verify_files(directory):
    """Match every shared input to its receipt before validation or promotion."""
    directory = Path(directory)
    if {path.name for path in directory.iterdir()} != {
        "selection.json",
        "constraints.txt",
        "wheels",
        "sdists",
    }:
        raise ValueError("Incomplete or unexpected dependency selection files")
    selection = json.loads((directory / "selection.json").read_text())
    if selection.get("schema") != 1 or not isinstance(selection.get("packages"), dict):
        raise ValueError("Unsupported dependency selection")
    packages = selection["packages"]
    if not packages or (directory / "constraints.txt").read_text() != constraints(
        packages
    ):
        raise ValueError("Constraints differ from selected package versions")
    for kind in ("wheel", "sdist"):
        folder = directory / (kind + "s")
        filenames = set()
        for name, package in packages.items():
            item = checked_record(name, package, kind)
            path = folder / item["filename"]
            if path.is_symlink() or file_hash(path) != item["sha256"]:
                raise ValueError(f"Distribution hash mismatch: {path.name}")
            filenames.add(path.name)
        if filenames != {path.name for path in folder.iterdir()}:
            raise ValueError(f"Unexpected {kind} files in selection")
    return selection


def verify_directory(directory):
    directory = Path(directory)
    selection = verify_files(directory)
    packages = selection["packages"]
    dependencies = {}
    for name, package in packages.items():
        path = directory / "wheels" / package["wheel"]["filename"]
        metadata = wheel_metadata(path)
        if (
            package_name(metadata["Name"]) != name
            or metadata["Version"] != package["version"]
        ):
            raise ValueError(f"Wheel identity mismatch: {path.name}")
        dependencies[name] = metadata.get_all("Requires-Dist", [])
    core_requirements, template, supplemental, _ = inputs()
    required = [
        *supplemental,
        *recipe_requirements(directory, packages, template).values(),
    ]
    roots = {
        package_name(template["source"].removeprefix("pypi:")),
        *(package_name(r) for r in required),
    }
    roots.update(
        package_name(r)
        for r in core_requirements
        if published_dependency(package_name(r))
    )
    if not roots <= packages.keys():
        raise ValueError("Selection omitted a declared first-party input")
    # A restored receipt may include first-party dependencies of the release's
    # plugins. Each additional name must be reachable through real wheel metadata.
    reachable = set(roots)
    queue = list(roots)
    while queue:
        for req in dependencies[queue.pop()]:
            name = package_name(req)
            if not published_dependency(name):
                continue
            if ";" not in req and name not in packages:
                raise ValueError(f"Selection omitted a required dependency: {req}")
            if name in packages and name not in reachable:
                reachable.add(name)
                queue.append(name)
    if reachable != packages.keys():
        raise ValueError(
            "Selection contains a package outside the application's dependency graph"
        )
    for requirement in core_requirements:
        if package_name(requirement) in HOST and (
            "==" in requirement
            and packages[package_name(requirement)]["version"]
            != requirement.split("==")[1]
        ):
            raise ValueError(
                f"Runtime selection differs from Core requirement: {requirement}"
            )
    return selection


def verify_requirements(directory, packages):
    """Check a restored or fresh selection against the checkout and released recipe offline."""
    host, template, supplemental, _ = inputs()
    requirements = [
        *(r for r in host if package_name(r) in HOST),
        template["source"].removeprefix("pypi:"),
        *recipe_requirements(directory, packages, template).values(),
        *supplemental,
    ]
    for package in packages.values():
        wheel = directory / "wheels" / package["wheel"]["filename"]
        metadata = wheel_metadata(wheel)
        requirements.extend(
            req
            for req in metadata.get_all("Requires-Dist", [])
            if package_name(req) in packages
        )
    with tempfile.TemporaryDirectory() as temp:
        request = Path(temp) / "first-party.in"
        request.write_text("\n".join(requirements) + "\n")
        subprocess.run(
            [
                "uv",
                "--no-config",
                "--offline",
                "pip",
                "compile",
                "--no-deps",
                "--no-index",
                "--find-links",
                directory / "wheels",
                "--python-version",
                PYTHON,
                "--prerelease",
                "disallow",
                "--quiet",
                "--output-file",
                Path(temp) / "checked.txt",
                request,
            ],
            env=resolution_environment(),
            check=True,
        )


def extract_sdist(archive, name, version, destination):
    prefix = f"{name.replace('-', '_')}-{version}"
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        with tarfile.open(archive) as bundle:
            for member in bundle.getmembers():
                parts = Path(member.name).parts
                if (
                    not parts
                    or parts[0] != prefix
                    or not (member.isfile() or member.isdir())
                ):
                    raise ValueError(f"Unexpected source distribution layout: {name}")
            bundle.extractall(temp, filter="data")
        source = Path(temp) / prefix
        project = tomllib.loads((source / "pyproject.toml").read_text())["project"]
        if project["name"] != name or project["version"] != version:
            raise ValueError(f"Source distribution identity mismatch: {name}")
        source.rename(destination)


def prepare_sources(directory, workspace):
    packages = verify_directory(directory)["packages"]
    for name, package in packages.items():
        path = directory / "sdists" / package["sdist"]["filename"]
        extract_sdist(path, name, package["version"], workspace / name)


def write_directory(destination, manifest=None):
    destination = Path(destination).resolve()
    if destination.exists():
        raise FileExistsError(
            f"Use a new dependency selection directory: {destination}"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        directory = Path(temp) / "selection"
        (directory / "wheels").mkdir(parents=True)
        (directory / "sdists").mkdir()
        if manifest is None:
            host, template, supplemental, cohorts = inputs()
            selected = resolve_environment(host, HOST)
            sdk = "toolframe-sdk==" + selected["toolframe-sdk"]["version"]
            recipe = template["source"].removeprefix("pypi:")
            name = package_name(recipe)
            selected.update(
                resolve_environment(
                    [sdk, with_extra(recipe, "backend")], {name}, selected
                )
            )
            fetch_files(directory, selected)
            requirements = [
                *recipe_requirements(directory, selected, template).values(),
                *supplemental,
            ]
            by_name = {package_name(r): r for r in requirements}
            # Every page in a presentation cohort shares an environment. The
            # backend and container processes retain their own third-party graphs.
            cohort_packages = set()
            for extra, names in cohorts.items():
                additions = resolve_cohort(by_name, names, extra, selected, sdk)
                fetch_files(directory, additions)
                selected.update(additions)
                cohort_packages.update(names)

            fixed = dict(selected)

            def resolve_plugin(requirement):
                return resolve_environment(
                    [sdk, with_extra(requirement, "backend")],
                    {package_name(requirement)},
                    fixed,
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                standalone = [
                    r for r in requirements if package_name(r) not in cohort_packages
                ]
                for result in pool.map(resolve_plugin, standalone):
                    for name, entry in result.items():
                        if name in selected and entry != selected[name]:
                            raise ValueError(
                                f"Worker environments selected conflicting versions of {name}"
                            )
                    additions = {
                        name: entry
                        for name, entry in result.items()
                        if name not in selected
                    }
                    fetch_files(directory, additions)
                    selected.update(additions)
            selection = {"schema": 1, "packages": selected}
        else:
            selection = json.loads(Path(manifest).read_text())
            if selection.get("schema") != 1:
                raise ValueError("Unsupported dependency selection")
            selected = selection["packages"]
            fetch_files(directory, selected)
        (directory / "selection.json").write_text(
            json.dumps(selection, sort_keys=True, indent=2) + "\n"
        )
        (directory / "constraints.txt").write_text(constraints(selected))
        verify_directory(directory)
        verify_requirements(directory, selected)
        directory.rename(destination)
    return selection


def resolve_directory(destination):
    return write_directory(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for action in ("resolve", "verify", "restore"):
        command = subs.add_parser(action)
        if action == "restore":
            command.add_argument("manifest", type=Path)
        command.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.command == "verify":
        verify_directory(args.directory)
    elif args.command == "restore":
        write_directory(args.directory, args.manifest)
    else:
        resolve_directory(args.directory)
