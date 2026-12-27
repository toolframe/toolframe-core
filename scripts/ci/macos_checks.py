"""Shared macOS acceptance contract for the ARM runner and the release bundle."""

import re

from .selection import PYTHON

# These are additional platform runs. The full Python suite still owns every node.
MACOS_NODEIDS = (
    "tests/test_acceptance.py::test_core_crash_reconciles_surviving_worker_before_reactivation",
    "tests/test_acceptance.py::test_descendant_survivor_blocks_replacement_until_explicit_force",
    "tests/test_cli_startup.py::test_sigint_stops_after_cleanup_without_traceback",
    "tests/test_maintenance.py::test_application_lock_remains_held_after_home_rename_and_caller_exception",
    "tests/test_maintenance.py::test_protected_environment_lock_is_accessible_but_not_serialized_or_represented",
    "tests/test_maintenance.py::test_real_core_sqlite_business_shutdown_has_public_inventory",
    "tests/test_test_command.py::test_deadline_and_ctrl_c_reap_owned_processes[False-adapter]",
    "tests/test_test_command.py::test_deadline_and_ctrl_c_reap_owned_processes[True-adapter]",
    "tests/test_verification_workspace.py::VerificationWorkspaceTests::test_process_using_a_workspace_is_detected",
    "tests/test_watch_events.py::test_output_rejects_aliases_and_concurrent_writers_and_releases_lease",
    "tests/test_watch_shutdown.py::test_close_cancels_an_isolated_build_and_reaps_its_process_group",
)


def check_macos_runtime(report):
    if (report.get("platform"), report.get("architecture")) != ("Darwin", "arm64"):
        raise ValueError("macOS acceptance requires a native Apple Silicon runner")
    version = report.get("macos_version")
    if (
        not isinstance(version, str)
        or not re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", version)
        or int(version.split(".")[0]) < 12
    ):
        raise ValueError("macOS acceptance requires macOS 12 or later")
    if report.get("python") != PYTHON:
        raise ValueError(f"macOS acceptance requires Python {PYTHON}")


def check_nodeids(nodes):
    if (
        not isinstance(nodes, list)
        or not all(isinstance(node, str) for node in nodes)
        or sorted(nodes) != sorted(set(MACOS_NODEIDS))
    ):
        raise ValueError(f"Missing, duplicate or unexpected macOS checks: {nodes}")


def check_macos_report(report, *, commit, core_sha256, selection_sha256):
    if (
        not isinstance(report, dict)
        or report.get("checks") != "macos"
        or report.get("passed") is not True
    ):
        raise ValueError("Missing successful macOS validation")
    check_macos_runtime(report)
    if report.get("core_commit") != commit or report.get("core_dirty") is not False:
        raise ValueError("macOS evidence is not for the validated clean commit")
    if report.get("core_sha256") != core_sha256:
        raise ValueError("macOS evidence used another candidate Core wheel")
    if report.get("selection_sha256") != selection_sha256:
        raise ValueError("macOS evidence used a different dependency selection")
    check_nodeids(report.get("nodeids"))
