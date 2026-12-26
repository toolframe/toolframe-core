"""Capture sources and resolve content-addressed, non-editable worker environments."""

from __future__ import annotations

import asyncio
import configparser
import email
import fnmatch
import hashlib
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import tomllib
import urllib.parse
import zipfile
from contextlib import contextmanager
from pathlib import Path

import httpx
import tomlkit
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version
from toolframe_sdk import (
    PROTOCOL_VERSION,
    PluginDefinition,
    PluginError,
    digest,
)
from toolframe_sdk import __version__ as SDK_VERSION
from toolframe_sdk.tracing import tracing_requested

from . import __version__ as CORE_VERSION
from .config import atomic_write
from .plugin_settings import effective_config
from .process import WorkerProcess, child_environment, stop_group

IGNORED = {
    ".git",
    ".local",
    ".worktrees",
    ".venv",
    ".toolframe",
    "data",
    "dist",
    "build",
    "target",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".env",
}


async def command(*arguments, cwd=None, timeout=300):
    """No shell, bounded diagnostics, and owned child process group on cancellation."""
    process = await asyncio.create_subprocess_exec(
        *map(str, arguments),
        cwd=cwd,
        env=child_environment(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    tail = bytearray()

    async def consume():
        while chunk := await process.stdout.read(8192):
            tail.extend(chunk)
            del tail[:-32768]
        return await process.wait()

    try:
        async with asyncio.timeout(timeout):
            result = await consume()
    except BaseException:
        # The leader can exit while a compiler or asset tool still owns the
        # process group, even after it closes its inherited output pipe.
        await stop_group(process.pid)
        await process.wait()
        raise
    output = tail.decode(errors="replace")
    if result:
        raise PluginError(
            "package_command_failed",
            output,
            {"executable": str(arguments[0]), "exit_code": result},
        )
    return output


def source_files(root, *, home=None):
    # A plugin project can contain the app itself. Publishing a candidate
    # rewrites its lock, which cannot be an input to the next candidate.
    app_lock = home / "toolframe.lock" if home is not None else None
    patterns = []
    ignore = root / ".toolframeignore"
    if ignore.is_file():
        patterns = [
            line.strip()
            for line in ignore.read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
    files = {}
    for directory, names, filenames in os.walk(root, followlinks=False):
        names[:] = sorted(name for name in names if name not in IGNORED)
        for name in names + sorted(filenames):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if (
                path == app_lock
                or name in IGNORED
                or name.endswith((".pyc", ".pyo"))
                or any(fnmatch.fnmatch(relative, p) for p in patterns)
            ):
                if name in names:
                    names.remove(name)
                continue
            if path.is_symlink():
                raise PluginError(
                    "source_symlink",
                    f"Source symlinks must be materialized: {relative}",
                )
            if path.is_file():
                data = path.read_bytes()
                files[relative] = (
                    hashlib.sha256(data).hexdigest(),
                    bool(path.stat().st_mode & 0o111),
                )
    return files


def snapshot(root, destination, *, home=None):
    root = root.resolve()
    if not (root / "pyproject.toml").is_file():
        raise PluginError(
            "source_invalid", "Local/Git plugin must contain pyproject.toml"
        )
    before = source_files(root, home=home)
    identifier = digest(before)
    target = destination / identifier
    with tempfile.TemporaryDirectory(dir=destination, prefix="capture-") as temporary:
        copied = Path(temporary)
        for name, (_, executable) in before.items():
            path = copied / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((root / name).read_bytes())
            path.chmod(0o755 if executable else 0o644)
        if before != source_files(copied) or before != source_files(root, home=home):
            raise PluginError(
                "source_changed", "Source changed during capture; validate again"
            )
        if not target.exists():
            os.rename(copied, target)
    return target, identifier


def wheel_metadata(path, *, runtime=True):
    with zipfile.ZipFile(path) as wheel:
        metadata = [
            name for name in wheel.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if len(metadata) != 1:
            raise PluginError("wheel_invalid", "Wheel must contain one distribution")
        message = email.message_from_bytes(wheel.read(metadata[0]))
        identity = {
            "distribution": canonicalize_name(message["Name"]),
            "version": message["Version"],
            "extras": message.get_all("Provides-Extra", []),
        }
        if not runtime:
            return identity
        entryfile = metadata[0].removesuffix("METADATA") + "entry_points.txt"
        entries = configparser.ConfigParser(interpolation=None)
        entries.optionxform = str
        if entryfile not in wheel.namelist():
            raise PluginError(
                "entrypoint_missing", "Wheel has no toolframe.plugins entrypoint"
            )
        entries.read_string(wheel.read(entryfile).decode())
        group = (
            dict(entries["toolframe.plugins"])
            if entries.has_section("toolframe.plugins")
            else {}
        )
        if len(group) != 1:
            raise PluginError(
                "entrypoint_invalid",
                "One distribution must expose exactly one toolframe.plugins entrypoint",
            )
        identifier, entrypoint = next(iter(group.items()))
        return {
            "distribution": canonicalize_name(message["Name"]),
            "version": message["Version"],
            "plugin_id": identifier,
            "entrypoint": entrypoint,
            "extras": message.get_all("Provides-Extra", []),
        }


def pinned_index_source(source):
    """Identify an explicit version pin, including an explicitly chosen prerelease."""
    if not source.startswith("pypi:"):
        return False
    requirement = Requirement(source.removeprefix("pypi:"))
    return not requirement.url and any(
        version.operator == "==" and "*" not in version.version
        for version in requirement.specifier
    )


def index_source(source):
    """Index selections are retained until an explicit update, including ranges."""
    return source.startswith("pypi:") and not Requirement(source[5:]).url


def floating_index_source(source):
    return index_source(source) and not pinned_index_source(source)


def pin_candidate(candidate, requirement):
    """Keep a recipe's update range in the existing source provenance."""
    if not floating_index_source(requirement):
        return candidate
    parsed = Requirement(requirement[5:])
    parsed.specifier = SpecifierSet("==" + candidate["version"])
    candidate = {
        **candidate,
        "source": {
            **candidate["source"],
            "request": "pypi:" + str(parsed),
            "requirement": requirement,
        },
    }
    candidate["id"] = digest(
        {
            key: value
            for key, value in candidate.items()
            if key not in {"id", "validation"}
        }
    )
    return candidate


def uv_executable():
    configured = os.environ.get("TOOLFRAME_UV")
    executable = shutil.which(configured if configured is not None else "uv")
    if not executable:
        raise PluginError(
            "uv_missing",
            f"Configured uv executable is unavailable: {configured}"
            if configured is not None
            else "The launcher or PATH must provide uv",
        )
    return str(Path(executable).resolve())


@contextmanager
def cache_lock(root, *, exclusive=False):
    """Standalone builds share the application directory lock with other builds."""
    import fcntl

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise PluginError(
                "cache_in_use", "An application build or cache cleanup is in progress"
            ) from error
        yield
    finally:
        os.close(fd)


class Packages:
    def __init__(self, home, settings):
        self.home, self.settings = Path(home).resolve(), settings
        self.tracing = tracing_requested()
        self.root = self.home / ".toolframe"
        for name in ("sources", "artifacts", "environments", "tmp"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self.uv = uv_executable()

    def flags(self):
        result = ["--index-url", self.settings.index_url]
        for link in [*self.settings.find_links, *self.bundled_links()]:
            result += [
                "--find-links",
                str((self.home / link).resolve()) if "://" not in link else link,
            ]
        if self.settings.offline:
            result += ["--offline"]
        return result

    def bundled_links(self):
        """Use release wheels without persisting machine-local paths in TOML.

        An explicit local wheel with the same filename replaces its bundled copy.
        uv does not promise precedence between duplicate --find-links candidates.
        """
        directory = os.environ.get("TOOLFRAME_COMPANION_WHEELHOUSE") or os.environ.get(
            "TOOLFRAME_BUNDLED_WHEELHOUSE"
        )
        if not directory:
            return []
        overrides = set()
        for link in self.settings.find_links:
            parsed = urllib.parse.urlsplit(link)
            if parsed.scheme == "file" and parsed.netloc in ("", "localhost"):
                path = Path(urllib.parse.unquote(parsed.path))
            elif "://" not in link:
                path = self.home / link
            else:
                continue
            overrides.update(wheel.name for wheel in path.glob("*.whl"))
        return [
            str(wheel.parent)
            for wheel in sorted(Path(directory).glob("*/*.whl"))
            if wheel.name not in overrides
        ]

    def artifact(self, path):
        data = path.read_bytes()
        identifier = hashlib.sha256(data).hexdigest()
        target = self.root / "artifacts" / identifier / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if (
            target.exists()
            and hashlib.sha256(target.read_bytes()).hexdigest() != identifier
        ):
            raise PluginError(
                "artifact_hash_mismatch", "Captured artifact was modified"
            )
        if not target.exists():
            target.write_bytes(data)
        return target, identifier

    def runtime_requirements(self, profile):
        version = profile["sdk_version"]
        requirements = [f"toolframe-sdk=={version}"]
        wheel = None
        if version == SDK_VERSION:
            wheel = self.sdk_wheel()
        elif checksum := profile["sdk_sha256"]:
            if not isinstance(checksum, str) or not re.fullmatch(
                r"[0-9a-f]{64}", checksum
            ):
                raise PluginError("artifact_hash_mismatch", "Invalid retained SDK hash")
            directory = self.root / "artifacts" / checksum
            matches = list(directory.glob("*.whl"))
            if (
                len(matches) != 1
                or hashlib.sha256(matches[0].read_bytes()).hexdigest() != checksum
            ):
                raise PluginError(
                    "artifact_hash_mismatch",
                    "Retained SDK wheel is missing or modified",
                )
            wheel = matches[0]
        if wheel:
            metadata = wheel_metadata(wheel, runtime=False)
            if (metadata["distribution"], metadata["version"]) != (
                "toolframe-sdk",
                version,
            ):
                raise PluginError(
                    "sdk_version_mismatch",
                    "The SDK wheel must match the selected worker SDK",
                )
            stored, _ = self.artifact(wheel)
            requirements.append(f"toolframe-sdk @ {stored.as_uri()}")
        if self.tracing:
            requirements.append(f"toolframe-sdk[tracing]=={version}")
        return requirements

    async def resolve(
        self,
        requirements,
        *,
        runtime=True,
        runtime_profile=None,
        no_deps=False,
        no_build=False,
        only_binary=None,
        stable=(),
        find_links=(),
    ):
        """Resolve package requirements with an exact SDK for the worker environment."""
        profile = runtime_profile or (self.runtime_profile() if runtime else None)
        with tempfile.TemporaryDirectory(dir=self.root / "tmp") as temporary:
            temporary = Path(temporary)
            input_file = temporary / "requirements.in"
            input_file.write_text(
                "\n".join(
                    [
                        *requirements,
                        *(self.runtime_requirements(profile) if runtime else []),
                    ]
                )
                + "\n"
            )
            constraints = temporary / "constraints.txt"
            if runtime:
                constraints.write_text(
                    f"toolframe-sdk=={profile['sdk_version']}\ntoolframe-core=={CORE_VERSION}\n"
                )
            lockfile = temporary / "pylock.toml"
            try:
                await command(
                    self.uv,
                    "--no-config",
                    "pip",
                    "compile",
                    "--no-header",
                    "--format",
                    "pylock.toml",
                    "--python",
                    sys.executable,
                    "--output-file",
                    lockfile,
                    # uv splits this option on spaces even within a single argv item.
                    *(["--constraints", constraints.as_uri()] if runtime else []),
                    *(["--no-deps"] if no_deps else []),
                    *(["--no-build"] if no_build else []),
                    *(["--only-binary", only_binary] if only_binary else []),
                    *(["--resolution", "highest"] if stable else []),
                    *[
                        arg
                        for name in stable
                        for arg in ("--prerelease-package", f"{name}=disallow")
                    ],
                    *(
                        [arg for name in stable for arg in ("--refresh-package", name)]
                        if stable and not self.settings.offline
                        else []
                    ),
                    *self.flags(),
                    *[arg for link in find_links for arg in ("--find-links", link)],
                    input_file,
                )
            except PluginError as error:
                if not stable or error.code != "package_command_failed":
                    raise
                raise PluginError(
                    "no_compatible_version",
                    "No compatible stable plugin selection is available for "
                    + ", ".join(requirements)
                    + (
                        " using verified local resources (offline)"
                        if self.settings.offline
                        else ""
                    ),
                    {
                        "requirements": requirements,
                        "sdk": profile["sdk_version"] if profile else SDK_VERSION,
                        "core": CORE_VERSION,
                        "python": platform.python_version(),
                        "platform": platform.platform(),
                        "offline": self.settings.offline,
                        "resolver": error.message,
                    },
                ) from error
            return tomlkit.parse(lockfile.read_text())

    async def download(self, url, target, expected=None):
        parts = urllib.parse.urlsplit(url)
        if parts.username or parts.password or parts.scheme != "https":
            raise PluginError(
                "source_url_invalid",
                "Remote artifacts require HTTPS without embedded credentials",
            )
        if self.settings.offline:
            raise PluginError(
                "offline_artifact_missing",
                "Artifact is not captured locally; offline mode cannot download it",
            )
        sha = hashlib.sha256()
        size = 0
        async with httpx.AsyncClient(follow_redirects=True, timeout=60) as client:  # noqa: SIM117
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                with target.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > 512 * 1024 * 1024:
                            raise PluginError(
                                "artifact_too_large", "Artifact exceeds 512 MiB"
                            )
                        sha.update(chunk)
                        handle.write(chunk)
        if expected and sha.hexdigest() != expected:
            raise PluginError(
                "artifact_hash_mismatch",
                "Downloaded artifact differs from its pinned SHA256",
            )

    async def fetch_locked(self, item, target):
        expected = item.get("hashes", {}).get("sha256")
        url = item["url"]
        if url.startswith("file://"):
            shutil.copyfile(
                Path(urllib.parse.unquote(urllib.parse.urlsplit(url).path)), target
            )
        else:
            await self.download(url, target, expected)
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if expected and actual != expected:
            raise PluginError(
                "artifact_hash_mismatch", "Resolved artifact changed before capture"
            )
        return actual

    async def _build(self, source, destination, *, watch=None):
        source = Path(source)
        if source.is_dir():
            project = tomllib.loads((source / "pyproject.toml").read_text())
            authoring = project.get("tool", {}).get("toolframe", {}).get("authoring")
            legacy_web = (source / "web-assets.toml").is_file() or project.get(
                "tool", {}
            ).get("toolframe", {}).get("web", {}).get("manifests")
            if authoring or legacy_web:
                from .authoring import prepare_source

                if watch:
                    watch.progress("web_prepare")
                staged = destination.parent / "prepared-source"
                await prepare_source(self, source, staged, project=project)
                source = staged
        if watch:
            watch.progress("build")
        await command(
            self.uv,
            "--no-config",
            "build",
            "--no-sources",
            "--wheel",
            "--python",
            sys.executable,
            "--out-dir",
            destination,
            *self.flags(),
            source,
        )
        wheels = list(destination.glob("*.whl"))
        if len(wheels) != 1:
            raise PluginError("build_invalid", "Build must produce exactly one wheel")
        return wheels[0]

    async def capture(self, source, *, authoring=False, watch=None):
        # CLI builds can run without a host. Cover provider preparation and uv build.
        with cache_lock(self.root):
            return await self._capture(source, authoring=authoring, watch=watch)

    async def _capture(self, source, *, authoring, watch=None):
        if authoring and (
            source.startswith("git+")
            or (
                not source.startswith(("pypi:", "https://"))
                and not source.endswith(".whl")
            )
        ):
            raise PluginError(
                "authoring_source_invalid",
                "Authoring discovery requires a wheel or pypi requirement; source builds are not executed",
            )
        cache_dir = (
            self.root / "authoring/resolutions"
            if authoring
            else self.root / "source-resolutions"
        )
        cached = cache_dir / f"{digest(source)}.json"
        local_links = []
        if (
            self.settings.offline
            and cached.exists()
            and source.startswith(("pypi:", "git+", "https://"))
        ):
            value = json.loads(cached.read_text())
            path = self.home / value["artifact"]
            if not path.is_file():
                raise PluginError(
                    "offline_artifact_missing", "Cached source artifact is missing"
                )
            if hashlib.sha256(path.read_bytes()).hexdigest() != value["artifact_hash"]:
                raise PluginError(
                    "artifact_hash_mismatch", "Cached source artifact was modified"
                )
            if authoring or not floating_index_source(source):
                return value
            # Recheck compatibility with this runtime and any newly supplied local
            # wheels. An old range lookup is not an offline update decision.
            local_links.append(str(path.parent))
        with tempfile.TemporaryDirectory(dir=self.root / "tmp") as temporary:
            temporary = Path(temporary)
            provenance = {"request": source}
            if source.startswith("git+"):
                if self.settings.offline:
                    raise PluginError(
                        "offline_source_missing",
                        "Use the existing locked candidate offline; Git capture needs a fetch",
                    )
                url, _, fragment = source[4:].partition("#")
                # A ref follows the last @ after the URL authority (SSH URLs are also supported).
                authority_end = (
                    url.find("/", url.find("://") + 3)
                    if "://" in url
                    else url.find(":")
                )
                ref = "HEAD"
                if url.rfind("@") > authority_end:
                    url, ref = url.rsplit("@", 1)
                checkout = temporary / "checkout"
                await command("git", "clone", "--no-checkout", "--", url, checkout)
                try:
                    commit = (
                        await command(
                            "git",
                            "rev-parse",
                            "--verify",
                            f"{ref}^{{commit}}",
                            cwd=checkout,
                        )
                    ).strip()
                except PluginError:
                    commit = (
                        await command(
                            "git",
                            "rev-parse",
                            "--verify",
                            f"origin/{ref}^{{commit}}",
                            cwd=checkout,
                        )
                    ).strip()
                await command("git", "checkout", "--detach", commit, cwd=checkout)
                subdirectory = urllib.parse.parse_qs(fragment).get(
                    "subdirectory", [""]
                )[0]
                root = (checkout / subdirectory).resolve()
                if not root.is_relative_to(checkout):
                    raise PluginError(
                        "source_invalid", "Git subdirectory escapes checkout"
                    )
                captured, source_hash = await asyncio.to_thread(
                    snapshot, root, self.root / "sources"
                )
                provenance.update(kind="git", commit=commit, source_hash=source_hash)
                wheel = await self._build(captured, temporary / "wheel")
            elif source.startswith("https://"):
                url, _, fragment = source.partition("#")
                name = Path(urllib.parse.urlsplit(url).path).name
                if not name.endswith(".whl"):
                    raise PluginError(
                        "source_invalid", "Direct HTTPS sources must be wheels"
                    )
                wheel = temporary / name
                expected = urllib.parse.parse_qs(fragment).get("sha256", [None])[0]
                await self.download(url, wheel, expected)
                provenance.update(kind="wheel")
            elif source.startswith("pypi:"):
                parsed_requirement = Requirement(source.removeprefix("pypi:"))
                if authoring and (
                    parsed_requirement.url
                    or parsed_requirement.marker
                    or parsed_requirement.extras
                ):
                    raise PluginError(
                        "authoring_source_invalid",
                        "Use pypi:PACKAGE==VERSION without URL, extras or environment markers",
                    )
                selecting = not authoring and floating_index_source(source)
                if selecting:
                    parsed_requirement.extras |= {"backend"}
                document = await self.resolve(
                    [str(parsed_requirement)],
                    runtime=selecting,
                    no_deps=not selecting,
                    no_build=authoring,
                    stable=[parsed_requirement.name] if selecting else [],
                    find_links=local_links,
                )
                matches = [
                    item
                    for item in document.get("packages", [])
                    if canonicalize_name(item["name"])
                    == canonicalize_name(parsed_requirement.name)
                ]
                if len(matches) != 1:
                    raise PluginError(
                        "source_invalid", "PyPI source must resolve one distribution"
                    )
                package = matches[0]
                compatible = set(sys_tags())
                chosen = None
                for item in package.get("wheels", []):
                    name = Path(urllib.parse.urlsplit(item["url"]).path).name
                    if compatible & parse_wheel_filename(name)[3]:
                        chosen = item
                        break
                if chosen is None:
                    if authoring:
                        raise PluginError(
                            "authoring_wheel_missing",
                            "Authoring discovery requires a compatible wheel; source builds are not executed",
                        )
                    chosen = package.get("sdist")
                    if not chosen:
                        raise PluginError(
                            "artifact_unavailable",
                            "Index package has no compatible wheel or source archive",
                        )
                    archive = (
                        temporary / Path(urllib.parse.urlsplit(chosen["url"]).path).name
                    )
                    provenance["sdist_hash"] = await self.fetch_locked(chosen, archive)
                    self.artifact(archive)
                    wheel = await self._build(archive, temporary / "wheel")
                else:
                    wheel = (
                        temporary / Path(urllib.parse.urlsplit(chosen["url"]).path).name
                    )
                    await self.fetch_locked(chosen, wheel)
                provenance.update(
                    kind="pypi",
                    distribution=package["name"],
                    version=package["version"],
                )
            else:
                raw = source.removeprefix("path:").removeprefix("wheel:")
                path = (self.home / raw).resolve()
                if path.is_dir():
                    if authoring:
                        raise PluginError(
                            "authoring_source_invalid",
                            "Authoring discovery requires a wheel file, not a source directory",
                        )
                    captured, source_hash = await asyncio.to_thread(
                        snapshot, path, self.root / "sources", home=self.home
                    )
                    if watch and source_hash != watch.source_hash:
                        raise PluginError(
                            "source_changed", "Source changed before capture"
                        )
                    provenance.update(
                        kind="local", path=str(path), source_hash=source_hash
                    )
                    wheel = await self._build(
                        captured, temporary / "wheel", watch=watch
                    )
                elif path.is_file() and path.suffix == ".whl":
                    wheel = temporary / path.name
                    shutil.copyfile(path, wheel)
                    provenance.update(kind="wheel", path=str(path))
                else:
                    raise PluginError("source_missing", f"Unknown local source: {path}")
            metadata = wheel_metadata(wheel, runtime=not authoring)
            stored, wheel_hash = self.artifact(wheel)
            result = {
                **metadata,
                "artifact": str(stored.relative_to(self.home)),
                "artifact_hash": wheel_hash,
                "source": provenance,
            }
            atomic_write(cached, json.dumps(result))
            return result

    def sdk_wheel(self):
        wheel = os.environ.get("TOOLFRAME_SDK_WHEEL")
        if wheel and Path(wheel).is_file():
            return Path(wheel).resolve()
        for link in self.settings.find_links:
            if "://" in link:
                continue
            matches = sorted(
                (self.home / link).glob(f"toolframe_sdk-{SDK_VERSION}-*.whl")
            )
            if matches:
                return matches[-1].resolve()
        return None

    def runtime_profile(self):
        wheel = self.sdk_wheel()
        return {
            "tracing": self.tracing,
            "sdk_version": SDK_VERSION,
            "sdk_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()
            if wheel
            else None,
        }

    @staticmethod
    def reusable_environment(environment, current):
        """Keep existing worker locks across stable SDK patches with the same tracing mode."""
        saved = environment.get("runtime_profile")
        if saved == current:
            return True
        if not isinstance(saved, dict) or saved.keys() != current.keys():
            return False
        if saved["tracing"] != current["tracing"]:
            return False
        try:
            previous = Version(saved["sdk_version"])
            active = Version(current["sdk_version"])
            locked = tomllib.loads(environment["lock"])["packages"]
            names = {canonicalize_name(package["name"]) for package in locked}
        except InvalidVersion, TypeError, KeyError, tomllib.TOMLDecodeError:
            return False
        # A worker importing Core must resolve against the running Core version.
        return (
            "toolframe-sdk" in names
            and "toolframe-core" not in names
            and previous.release[:2] == active.release[:2]
            and previous.epoch == active.epoch
            and previous < active
            and not previous.is_prerelease
            and not active.is_prerelease
        )

    async def environment(
        self, artifacts, *, ui=False, extra=None, authoring=False, runtime_profile=None
    ):
        extra = extra or ("ui" if ui else "backend")
        ui = extra == "ui"
        requirements = []
        names = set()
        for artifact in artifacts:
            name = artifact["distribution"]
            if name in names:
                raise PluginError(
                    "duplicate_distribution",
                    f"Conflicting distributions in environment: {name}",
                )
            names.add(name)
            extras = {extra} if extra in artifact.get("extras", []) else set()
            request = artifact.get("source", {}).get("request", "")
            if request.startswith("pypi:"):
                extras |= Requirement(request[5:]).extras
            suffix = "[" + ",".join(sorted(extras)) + "]" if extras else ""
            path = self.home / artifact["artifact"]
            if (
                hashlib.sha256(path.read_bytes()).hexdigest()
                != artifact["artifact_hash"]
            ):
                raise PluginError(
                    "artifact_hash_mismatch", "Captured wheel was modified"
                )
            requirements.append(f"{name}{suffix} @ {path.as_uri()}")
        profile = (
            {"authoring": True}
            if authoring
            else runtime_profile or self.runtime_profile()
        )
        # caio 1.0.0 has no Intel macOS wheel. Let uv backtrack through
        # aiofile instead of requiring Rust to install this FastMCP worker.
        only_binary = None
        if (
            not authoring
            and extra == "backend"
            and len(artifacts) == 1
            and artifacts[0]["distribution"] == "toolframe-fastmcp"
            and artifacts[0]["version"] == "0.3.2"
            and platform.system() == "Darwin"
            and platform.machine() == "x86_64"
        ):
            only_binary = "caio"
        document = await self.resolve(
            requirements,
            runtime=not authoring,
            runtime_profile=None if authoring else profile,
            only_binary=only_binary,
        )
        for package in document.get("packages", []):
            for wheel in package.get("wheels", []):
                if wheel.get("url", "").startswith("file://"):
                    path = Path(
                        urllib.parse.unquote(urllib.parse.urlsplit(wheel["url"]).path)
                    )
                    stored, checksum = self.artifact(path)
                    wheel["url"] = stored.as_uri()
                    wheel["hashes"] = {"sha256": checksum}
        lock = tomlkit.dumps(document).replace(str(self.home), "${TOOLFRAME_HOME}")
        key = digest(
            {
                "lock": lock,
                "python": sys.version,
                "platform": platform.platform(),
                "ui": ui,
                **({"extra": extra} if extra != "backend" and not ui else {}),
                "runtime_profile": profile,
            }
        )
        environment = {
            "id": key,
            "python": f".toolframe/environments/{key}/bin/python",
            "lock": lock,
            "runtime_profile": profile,
        }
        await self.restore_environment(environment)
        return environment

    async def restore_environment(self, environment):
        """Recreate a missing environment from its exact lock, without selection."""
        target = self.root / "environments" / environment["id"]
        if (
            (target / ".ready").is_file()
            and (target / ".ready").read_text() == environment["id"]
            and (target / "bin/python").is_file()
        ):
            return
        if target.exists():
            shutil.rmtree(target)
        await command(
            self.uv, "--no-config", "venv", "--python", sys.executable, target
        )
        expanded = target / "pylock.toml"
        expanded.write_text(
            environment["lock"].replace("${TOOLFRAME_HOME}", str(self.home))
        )
        await command(
            self.uv,
            "--no-config",
            "pip",
            "sync",
            "--python",
            target / "bin/python",
            *self.flags(),
            expanded,
        )
        atomic_write(target / ".ready", environment["id"])

    async def cohort_environment(self, artifacts, *, extra, provider):
        current = self.runtime_profile()
        saved = provider["environment"]
        profile = (
            saved["runtime_profile"]
            if self.reusable_environment(saved, current)
            else current
        )
        identities = {item["plugin_id"]: item["id"] for item in artifacts}
        for item in artifacts:
            environment = item.get(extra + "_environment")
            if (
                environment
                and item.get(extra + "_cohort") == identities
                and environment.get("runtime_profile") == profile
            ):
                await self.restore_environment(environment)
                return environment
        return await self.environment(artifacts, extra=extra, runtime_profile=profile)

    async def prepare(
        self, identifier, source, config, *, retained=None, artifact=None, watch=None
    ):
        if retained is None:
            artifact = artifact or await self.capture(source, watch=watch)
            environment = None
        else:
            # Lifecycle operations can reuse an installed immutable wheel even
            # after a release stops bundling it or its original source is gone.
            # Still check integrity and rerun import/config preflight below.
            if retained["source"]["request"] != source:
                raise PluginError(
                    "source_mismatch", "Retained candidate source differs"
                )
            path = self.home / retained["artifact"]
            if not path.is_file():
                raise PluginError(
                    "artifact_missing", "Retained plugin wheel is missing"
                )
            if (
                hashlib.sha256(path.read_bytes()).hexdigest()
                != retained["artifact_hash"]
            ):
                raise PluginError(
                    "artifact_hash_mismatch", "Retained plugin wheel was modified"
                )
            artifact = {
                **wheel_metadata(path),
                "artifact": retained["artifact"],
                "artifact_hash": retained["artifact_hash"],
                "source": retained["source"],
            }
            environment = retained["environment"]
            if not self.reusable_environment(environment, self.runtime_profile()):
                environment = None
            else:
                await self.restore_environment(environment)
        if artifact["plugin_id"] != identifier:
            raise PluginError(
                "identity_mismatch",
                "Entry point name differs from configured plugin ID",
            )
        if environment is None:
            if watch:
                watch.progress("environment")
            environment = await self.environment([artifact])
        if watch:
            watch.progress("validate")

        async def unavailable(method, params):
            raise PluginError(
                "preflight_only", "Preflight cannot access application services"
            )

        worker = await WorkerProcess.start(
            self.home / environment["python"],
            artifact["entrypoint"],
            unavailable,
            cwd=self.home,
        )
        try:
            report = await worker.request("runtime.describe")
            definition = PluginDefinition.model_validate(report["definition"])
            if report["protocol"] != PROTOCOL_VERSION or definition.id != identifier:
                raise PluginError(
                    "identity_mismatch",
                    "Worker definition/protocol does not match the installed entrypoint",
                )
            config = effective_config(
                identifier, definition.config_schema, config, os.environ
            )
        finally:
            try:
                await worker.close(activated=False)
            except BaseException:
                await (
                    worker.force_stop()
                )  # isolated preflight has no application state or live work
                raise
        candidate = {
            **artifact,
            "environment": environment,
            "definition": definition.model_dump(mode="json"),
            "documents": report["documents"],
            **(
                {"mcp_assets": report["mcp_assets"]} if report.get("mcp_assets") else {}
            ),
            "config": config,
            "validation": {"preflight": "passed", "runtime": "not_run"},
        }
        candidate["id"] = digest(
            {key: value for key, value in candidate.items() if key != "validation"}
        )
        return candidate
