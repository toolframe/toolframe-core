"""Paths in immutable package locks are relative to the application home."""

import os
from pathlib import Path
from urllib.parse import quote

VENV_PYTHON = "Scripts/python.exe" if os.name == "nt" else "bin/python"
_HOME = "${TOOLFRAME_HOME}"


def expand_url(url, home):
    prefix = f"file://{_HOME}/"
    if url.startswith(prefix):
        return home.as_uri().rstrip("/") + "/" + url.removeprefix(prefix)
    return url


def relocate_lock(document, home, *, expand):
    """Translate typed path and URI fields before TOML quoting and escaping."""
    for package in document.get("packages", []):
        for record in [package.get("archive", {}), *package.get("wheels", [])]:
            if "path" in record:
                value = record["path"]
                if expand and value.startswith(_HOME + "/"):
                    record["path"] = str(home / value.removeprefix(_HOME + "/"))
                elif not expand and Path(value).is_relative_to(home):
                    record["path"] = (
                        _HOME + "/" + Path(value).relative_to(home).as_posix()
                    )
            if "url" in record:
                url = record["url"]
                if expand:
                    record["url"] = expand_url(url, home)
                elif url.startswith("file:"):
                    path = Path.from_uri(url)
                    if path.is_relative_to(home):
                        relative = quote(path.relative_to(home).as_posix(), safe="/")
                        record["url"] = f"file://{_HOME}/{relative}"
    return document
