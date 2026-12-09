"""Prepare native sources and a separate wheelhouse used only for CI acceptance."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from selection import verify_directory
from validate import CORE, core_distributions, selection_wheels


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--core-dist", type=Path, required=True)
    args = parser.parse_args()
    root = CORE / "build/launcher-inputs"
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
    }
    selection = args.selection.resolve()
    verify_directory(selection)
    candidate = core_distributions(
        CORE, root / "core-dist", env, args.core_dist.resolve()
    )
    wheels = root / "validation-wheels"
    selection_wheels(selection, wheels, candidate)
    index = root / "index"
    subprocess.run(
        [
            sys.executable,
            CORE / "scripts/ci/selection_index.py",
            selection,
            index,
            "--core-wheel",
            candidate,
        ],
        check=True,
    )
    if args.target == "x86_64-apple-darwin":
        subprocess.run(
            [
                sys.executable,
                str(CORE / "scripts/ci/intel_companion.py"),
                "fetch",
                "--out-dir",
                str(wheels),
            ],
            env=env,
            check=True,
        )
    subprocess.run(
        [
            sys.executable,
            str(CORE / "scripts/build-launcher.py"),
            "prepare",
            "--target",
            args.target,
            "--output",
            str(CORE / "build/launcher-dist"),
            "--native-wheelhouse",
            str(wheels),
        ],
        env=env,
        check=True,
    )


if __name__ == "__main__":
    main()
