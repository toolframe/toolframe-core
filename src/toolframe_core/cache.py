"""Local cache maintenance. Never infer permission to clear a shared uv cache."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

from toolframe_sdk import PluginError

from .maintenance import application_lock
from .packages import cache_lock, uv_executable
from .process import child_environment

_WEB_ROOTS = ("authoring/prepare-cache", "web-build-cache")
_WEB_FILES = {
    "downloads": re.compile(r"[0-9a-f]{64}"),
    "tailwind": re.compile(r"[0-9a-f]{64}\.(css|sha256)"),
}
_UV_METADATA = {"CACHEDIR.TAG", ".lock", ".gitignore"}
_UV_BUCKET = re.compile(
    r"files-v0|"
    r"(?:archive|builds|environments|flat-index|git|interpreter|sdists|simple|wheels)-v[0-9]+"
)


def _uv(*args):
    # Use the launcher's executable and the same configuration boundary as Packages.
    env = child_environment()
    env["UV_LOCK_TIMEOUT"] = "1"
    # UV_NO_CACHE would select a disposable directory even for an explicit target.
    env.pop("UV_NO_CACHE", None)
    try:
        result = subprocess.run(
            [uv_executable(), "--no-config", "--offline", "cache", *args],
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as error:
        raise PluginError("cache_uv_failed", "uv cache operation timed out") from error
    if result.returncode:
        raise PluginError(
            "cache_uv_failed",
            result.stderr.strip() or "uv could not complete cache maintenance",
        )
    return result.stdout.rstrip("\r\n")


def _configured_cache():
    directory = _uv("dir")
    if not Path(directory).is_absolute() or len(directory.splitlines()) != 1:
        raise ValueError("uv did not return an absolute cache path")
    return Path(directory)


def _entries(directory):
    """Walk without following links, including uv's own internal links."""
    pending = [directory]
    while pending:
        with os.scandir(pending.pop()) as items:
            for item in items:
                if item.is_dir(follow_symlinks=False):
                    pending.append(item.path)
                else:
                    yield item


def _check_installations(home, path):
    if os.environ.get("UV_LINK_MODE") == "symlink":
        raise ValueError(
            "UV_LINK_MODE=symlink can make installed packages depend on this cache"
        )
    runtime = Path(
        os.environ.get("TOOLFRAME_RUNTIME_ROOT", Path.home() / ".cache/toolframe")
    )
    roots = [home / ".toolframe/environments", runtime / "core"]
    if sys.prefix != sys.base_prefix:
        roots.append(Path(sys.prefix))
    if Path(uv_executable()).is_relative_to(path) or runtime.resolve().is_relative_to(
        path
    ):
        raise ValueError("The uv cache contains runtime files")
    for root in roots:
        if not root.is_dir():
            continue
        if root.resolve().is_relative_to(path):
            raise ValueError(f"An installed environment is inside the cache: {root}")
        for entry in _entries(root):
            if entry.is_symlink() and Path(entry.path).resolve().is_relative_to(path):
                raise ValueError(
                    f"An installed package links to this cache: {entry.path}"
                )


def _measure_uv(path):
    # uv can remove the entire directory. Require its own markers and bucket
    # layout even if UV_CACHE_DIR points at an existing application or user folder.
    names = set(os.listdir(path))
    for name in names:
        entry = path / name
        mode = entry.lstat().st_mode
        if name in _UV_METADATA and stat.S_ISREG(mode):
            continue
        if not _UV_BUCKET.fullmatch(name) or not stat.S_ISDIR(mode):
            raise ValueError(f"Unrecognized uv cache entry: {name}")
    # Some uv releases keep the empty cache directory and its lock after clean.
    buckets = names - _UV_METADATA
    if not buckets:
        return 0, False
    if not {"CACHEDIR.TAG", ".lock"} <= names:
        raise ValueError("Missing uv cache markers")
    signature = b"Signature: 8a477f597d28d172789f06886806bc55"
    with (path / "CACHEDIR.TAG").open("rb") as tag:
        if tag.read(len(signature)) != signature:
            raise ValueError("Invalid uv cache marker")
    total = sum(
        item.stat(follow_symlinks=False).st_size
        for name in buckets
        for item in _entries(path / name)
    )
    return total, True


def _no_application_uv(row):
    row.update(status="skipped", reason="No application uv cache.")
    try:
        row["configured_path"] = str(_configured_cache())
    except (OSError, PluginError, ValueError) as error:
        row["reason"] += f" Cannot locate the configured uv cache: {error}"


def _plan_uv(home, row):
    path = Path(row["path"])
    if row["kind"] == "shared-uv" and any(
        part.casefold() == ".toolframe" for part in path.resolve().parts
    ):
        raise ValueError(
            "The selected uv directory belongs to an application. Use cache clean uv"
        )
    if path.is_symlink():
        raise ValueError("Refusing a symlinked uv cache")
    try:
        identity = path.stat()
    except FileNotFoundError:
        if row["kind"] == "uv":
            _no_application_uv(row)
        return
    row["estimated_bytes"], populated = _measure_uv(path)
    if not populated:
        return
    _check_installations(home, path.resolve())

    def clear():
        if not os.path.samestat(identity, path.lstat()):
            raise ValueError("The uv cache directory changed during inspection")
        _uv("clean", "--cache-dir", str(path))

    return clear


def _plan_web(row, stack):
    # Providers share prepare-cache. Only Web's hash-named downloads and
    # Tailwind outputs are disposable. Keep unrelated files and directories.
    path = Path(row["path"])
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("Refusing a symlinked Web cache directory")
    candidates = []
    for bucket, pattern in _WEB_FILES.items():
        folder = path / bucket
        try:
            fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        stack.callback(os.close, fd)
        for name in os.listdir(fd):
            if not pattern.fullmatch(name):
                row["reason"] = "Unrecognized Web cache entries are preserved."
                continue
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Web cache entries must be regular files")
            candidates.append((fd, name, info))
            row["estimated_bytes"] += info.st_size
    if not candidates:
        return

    def clear():
        for fd, name, info in candidates:
            if not os.path.samestat(
                info, os.stat(name, dir_fd=fd, follow_symlinks=False)
            ):
                raise ValueError("A Web cache entry changed during inspection")
            os.unlink(name, dir_fd=fd)

    return clear


def _target(kind, path):
    return {"kind": kind, "path": str(path), "status": "empty", "estimated_bytes": 0}


def _lock_application(home, stack):
    lock = home / ".toolframe/host.lock"
    if lock.exists() and lock.lstat().st_nlink != 1:
        raise ValueError("Refusing a multiply linked application lock")
    stack.enter_context(application_lock(home))
    stack.enter_context(cache_lock(home / ".toolframe", exclusive=True))


def clean(home: Path, target: str | None, *, apply: bool) -> dict:
    """Check all selected paths before removing anything. Never lock for preview."""
    home = home.absolute()
    root = home / ".toolframe"
    warnings = ["Future installs and builds may require downloads and fail offline."]
    rows = []
    report = {
        "mode": "apply" if apply else "preview",
        "targets": rows,
        "warnings": warnings,
    }
    shared = target == "shared-uv"
    if shared:
        warnings.append(
            "The shared uv cache includes other projects and uvx environments. "
            "Clearing it can break installations linked to the cache by symlinks."
        )
        rows.append(_target(target, _configured_cache()))
    else:
        if target in (None, "uv"):
            rows.append(_target("uv", root / "uv-cache"))
        if target in (None, "web"):
            rows.extend(_target("web", root / name) for name in _WEB_ROOTS)

    with ExitStack() as stack:
        try:
            if not shared and (home.is_symlink() or root.is_symlink()):
                raise ValueError(
                    "The application home and .toolframe must be regular directories"
                )
            if not shared and not root.exists():
                if rows[0]["kind"] == "uv":
                    _no_application_uv(rows[0])
                return report
            if not shared and apply:
                _lock_application(home, stack)
            operations = []
            for row in rows:
                action = (
                    _plan_web(row, stack)
                    if row["kind"] == "web"
                    else _plan_uv(home, row)
                )
                if action:
                    row["status"] = "planned"
                    operations.append((row, action))
            if apply:
                for row, action in operations:
                    action()
                    row["status"] = "cleaned"
        except (OSError, ValueError, PluginError) as error:
            for item in rows:
                if item["status"] not in ("cleaned", "skipped"):
                    item.update(status="blocked", reason=str(error))
    return report


def _size(size):
    for unit in ("bytes", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size} bytes" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024


def describe(report):
    title = (
        "Preview (add --apply to clear)"
        if report["mode"] == "preview"
        else "Cache cleanup"
    )
    lines = [title]
    for item in report["targets"]:
        lines.append(
            f"{item['kind']}  {item['status']}  {_size(item['estimated_bytes'])} (estimated)  {item['path']}"
        )
        if item.get("reason"):
            lines.append(f"  {item['reason']}")
        if item.get("configured_path"):
            lines.append(f"  Configured uv path: {item['configured_path']}")
    return "\n".join([*lines, *report["warnings"]])
