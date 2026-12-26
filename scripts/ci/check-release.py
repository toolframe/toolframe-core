"""Require matching package versions and a release tag on main."""

import argparse
import subprocess
import tomllib
from pathlib import Path


def check_main_ancestry(core, tag, *, refresh):
    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(core), *args], text=True, stderr=subprocess.PIPE
        ).strip()

    def require_ancestor(commit, target, name):
        try:
            git("merge-base", "--is-ancestor", commit, target)
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 1:
                raise ValueError(
                    f"Commit {commit} has not reached {name} ({target})"
                ) from exc
            raise

    try:
        if git("rev-parse", "--is-shallow-repository") != "false":
            raise ValueError("Release checks require a full-history checkout")
        commit = git("rev-parse", "--verify", f"{tag}^{{commit}}")
        head = git("rev-parse", "--verify", "HEAD^{commit}")
        main = git("rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
        if refresh:
            # A security rebuild can include newer base images from main.
            require_ancestor(commit, head, "the container checkout")
        elif head != commit:
            raise ValueError("The checked-out commit does not match the release tag")
        require_ancestor(head, main, "origin/main")
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            "Cannot verify release ancestry. Fetch the tag and full origin/main history."
        ) from exc
    return commit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", required=True, help="Full GitHub workflow ref")
    parser.add_argument(
        "--container", action="store_true", help="Allow image refreshes from main"
    )
    args = parser.parse_args()
    core = Path(__file__).resolve().parents[2]
    version = tomllib.loads((core / "pyproject.toml").read_text())["project"]["version"]
    rust_version = tomllib.loads((core / "Cargo.toml").read_text())["package"][
        "version"
    ]
    tag = f"refs/tags/v{version}"
    refresh = args.container and args.ref == "refs/heads/main"
    if version != rust_version or (not refresh and args.ref != tag):
        parser.error(
            f"Publishing requires {tag} and matching Python/Rust versions. "
            f"Received {args.ref!r}, Rust version {rust_version!r}"
        )
    try:
        commit = check_main_ancestry(core, tag, refresh=refresh)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"Release v{version} matches Python/Rust and is on main: {commit}")


if __name__ == "__main__":
    main()
