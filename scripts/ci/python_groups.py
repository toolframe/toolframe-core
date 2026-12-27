"""Assign whole pytest files and verify actual executions against full collection."""

import json
import math
from pathlib import Path
from xml.etree import ElementTree as ET

# Core 0.10.1 JUnit timings: ~211s, ~208s, ~185s plus distribution checks.
# Keep the slow fixtures together. New files join the distribution group.
GROUPS = ("mcp", "host", "distribution")
SLOW_FILES = {
    "tests/test_mcp_auth.py": "mcp",
    "tests/test_mcp_catalog_cli.py": "mcp",
    "tests/test_mcp_cli.py": "mcp",
    "tests/test_watch_events.py": "mcp",
    "tests/test_templates.py": "mcp",
    "tests/test_auth.py": "host",
    "tests/test_acceptance.py": "host",
    "tests/test_host.py": "host",
    "tests/test_cookie_security.py": "host",
}

# Only these tests require the separate PostgreSQL job. Match both the node
# and the reason so a new skip (even in the same module) needs explicit review.
POSTGRES_SKIPS = {
    **{
        f"tests/test_core_state.py::{name}": "Set TOOLFRAME_CORE_TEST_ADMIN_DSN for PostgreSQL integration"
        for name in (
            "test_journal_contract_and_restart[postgresql]",
            "test_reconcile_preserves_only_watched_manual_stops[postgresql]",
            "test_concurrent_idempotency_and_stable_history[postgresql]",
            "test_secret_cache_preserves_history_numbers_and_schema_metadata[postgresql]",
            "test_single_owner_and_explicit_crash_recovery",
            "test_cancelled_query_poisoning_and_nonblocking_io",
            "test_connection_loss_and_unknown_commit_reconcile",
            "test_failed_multi_statement_write_rolls_back",
            "test_query_timeout_invalidates_owner",
            "test_host_disposes_workers_after_database_disconnect",
            "test_postgres_host_api_restart_and_scratch_guard",
            "test_wrong_application_and_existing_sqlite_are_rejected",
            "test_schema_version_and_privileged_runtime_are_refused",
            "test_provisioning_failure_cleans_only_new_resources",
            "test_private_setup_output_and_no_overwrite",
        )
    },
    "tests/test_core_state.py::test_environment_persistence_failure_precedes_provisioning": "could not import 'psycopg': No module named 'psycopg'",
    **{
        f"tests/test_mixed_storage.py::{name}": "Set TOOLFRAME_CORE_TEST_ADMIN_DSN for mixed SQL worker tests"
        for name in (
            "test_mixed_routing_isolation_drain_disable_and_retained_restart",
            "test_mixed_migration_tokens_and_unknown_commit_recovery[alpha]",
            "test_mixed_migration_tokens_and_unknown_commit_recovery[beta]",
        )
    },
}


def group_for(nodeid):
    return SLOW_FILES.get(nodeid.partition("::")[0], "distribution")


def junit_nodeid(case):
    properties = case.findall("./properties/property[@name='nodeid']")
    if len(properties) != 1 or not properties[0].get("value"):
        raise ValueError("Missing or ambiguous pytest node ID in JUnit")
    return properties[0].get("value")


def unique_nodes(nodes, label):
    if (
        not isinstance(nodes, list)
        or not nodes
        or any(not isinstance(node, str) or not node for node in nodes)
    ):
        raise ValueError(f"Missing or invalid {label} node IDs")
    if len(nodes) != len(set(nodes)):
        raise ValueError(f"Duplicate {label} node IDs")
    return set(nodes)


def check_group(directory: Path, group: str):
    record = json.loads((directory / "nodes.json").read_text())
    if (
        not isinstance(record, dict)
        or record.get("group") != group
        or record.get("exitstatus") != 0
        or record.get("collection_errors") != []
    ):
        raise ValueError(f"Incomplete pytest run for {group}")
    collected = unique_nodes(record.get("collected"), "collected")
    expected = {node for node in collected if group_for(node) == group}
    executed = unique_nodes(record.get("executed"), "executed")
    phases = record.get("phases")
    if (
        executed != expected
        or not isinstance(phases, dict)
        or phases.keys() != expected
    ):
        raise ValueError(
            f"Wrong pytest execution set for {group}: {executed ^ expected}"
        )

    try:
        root = ET.parse(directory / "pytest.xml").getroot()
    except ET.ParseError as error:
        raise ValueError(f"Invalid JUnit for {group}") from error
    if root.tag != "testsuites" or len(root) != 1 or root[0].tag != "testsuite":
        raise ValueError(f"Expected one pytest suite for {group}")
    suite = root[0]
    cases = suite.findall("testcase")
    if unique_nodes([junit_nodeid(case) for case in cases], "JUnit") != expected:
        raise ValueError(f"JUnit does not cover the executed tests for {group}")
    skipped = set()
    for case in cases:
        node = junit_nodeid(case)
        if case.find("failure") is not None or case.find("error") is not None:
            raise ValueError(f"Unsuccessful pytest case: {node}")
        if skips := case.findall("skipped"):
            if (
                len(skips) != 1
                or node not in POSTGRES_SKIPS
                or skips[0].get("type") != "pytest.skip"
                or skips[0].get("message") != POSTGRES_SKIPS[node]
                or phases[node]
                not in (
                    ["setup:skipped", "teardown:passed"],
                    ["setup:passed", "call:skipped", "teardown:passed"],
                )
            ):
                raise ValueError(f"Unexpected pytest skip: {node}")
            skipped.add(node)
        elif phases[node] != ["setup:passed", "call:passed", "teardown:passed"]:
            raise ValueError(f"Missing or unsuccessful pytest phases: {node}")
    duration = float(suite.get("time", "nan"))
    counts = {
        "tests": len(expected),
        "skipped": len(skipped),
        "failures": 0,
        "errors": 0,
    }
    if (
        not math.isfinite(duration)
        or duration < 0
        or any(suite.get(key) != str(value) for key, value in counts.items())
    ):
        raise ValueError(f"Invalid JUnit totals for {group}")
    return collected, executed, skipped, suite
