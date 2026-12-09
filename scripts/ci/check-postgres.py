"""Require and run real PostgreSQL Core integration, without silent skips."""

import argparse
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from artifacts import check_postgres_report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--junitxml", type=Path, default=Path("build/postgres-validation/pytest.xml")
    )
    args = parser.parse_args()
    if not os.environ.get("TOOLFRAME_CORE_TEST_ADMIN_DSN"):
        raise SystemExit(
            "Set TOOLFRAME_CORE_TEST_ADMIN_DSN to an isolated PostgreSQL server"
        )
    if importlib.util.find_spec("psycopg") is None:
        raise SystemExit("Install the Core postgres extra before running this check")
    if importlib.util.find_spec("toolframe_sql_postgres") is None:
        raise SystemExit(
            "Install the selected PostgreSQL storage provider before running this check"
        )
    args.junitxml.parent.mkdir(parents=True, exist_ok=True)
    args.junitxml.unlink(missing_ok=True)
    tests = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--tb=short",
            f"--junitxml={args.junitxml}",
            "tests/test_core_state.py",
            "tests/test_process.py",
            "tests/test_storage_bindings.py",
            "tests/test_mixed_storage.py",
        ],
        check=False,
    )
    if tests.returncode:
        return tests.returncode
    try:
        check_postgres_report(args.junitxml)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
