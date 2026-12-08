"""Select image acceptance from all paths changed in the tested Git revision."""

import os
import re
import subprocess
import sys
from pathlib import PurePosixPath

# The runtime-neutral application modules share one full end-to-end case.
# Unknown paths, build inputs and host/storage/launcher changes get all four.
APPLICATION_MODULES = {
    "access.py",
    "api.py",
    "authoring.py",
    "authoring_metadata.py",
    "diagnostics.py",
    "graph.py",
    "mcp_access.py",
    "oidc_access.py",
    "redaction.py",
    "selection.py",
    "service_logging.py",
    "web_access.py",
    "web_gateway.py",
}


def classify(paths):
    if not paths:
        return "full"
    if all(path.startswith("docs/") and path.endswith(".md") for path in paths):
        return "docs"
    for path in paths:
        if path.startswith(("docs/", "tests/")):
            continue
        file = PurePosixPath(path)
        if file.parent != PurePosixPath("src/toolframe_core") or (
            file.name not in APPLICATION_MODULES
        ):
            return "full"
    return "representative"


def scope_for_commits(base, revision):
    if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (base, revision)):
        return "full"
    ancestry = subprocess.run(
        ["git", "merge-base", "--is-ancestor", base, revision], check=False
    )
    if ancestry.returncode:
        return "full"
    # Report both the old and new path of a rename. NUL delimiters keep Git
    # filenames intact, including whitespace, newlines and non-ASCII names.
    changes = subprocess.run(
        ["git", "diff", "--no-renames", "--name-only", "-z", base, revision, "--"],
        capture_output=True,
        check=False,
    )
    if changes.returncode:
        return "full"
    return classify([os.fsdecode(path) for path in changes.stdout.split(b"\0") if path])


if __name__ == "__main__":
    print(scope_for_commits(*sys.argv[1:]))
