"""Report exact pytest identities for CI JUnit and optional grouped validation."""

import json
from pathlib import Path

from .python_groups import GROUPS, group_for


def pytest_addoption(parser):
    parser.addoption("--ci-group", choices=GROUPS)


def pytest_configure(config):
    if group := config.getoption("--ci-group"):
        path = Path(config.option.xmlpath).with_name("nodes.json")
        config.pluginmanager.register(GroupRecorder(group, path))


def pytest_itemcollected(item):
    # JUnit's classname and name cannot represent every pytest node ID uniquely.
    item.user_properties.append(("nodeid", item.nodeid))


class GroupRecorder:
    def __init__(self, group, path):
        self.group = group
        self.path = path
        self.collected = []
        self.collection_errors = []
        self.executed = []
        self.phases = {}

    def pytest_collectreport(self, report):
        if not report.passed:
            self.collection_errors.append(report.nodeid)

    def pytest_itemcollected(self, item):
        # Observe every item before filtering, including any later deselections.
        self.collected.append(item.nodeid)

    def pytest_collection_modifyitems(self, config, items):
        selected, others = [], []
        for item in items:
            (selected if group_for(item.nodeid) == self.group else others).append(item)
        config.hook.pytest_deselected(items=others)
        items[:] = selected

    def pytest_runtest_logstart(self, nodeid):
        self.executed.append(nodeid)

    def pytest_runtest_logreport(self, report):
        self.phases.setdefault(report.nodeid, []).append(
            f"{report.when}:{report.outcome}"
        )

    def pytest_sessionfinish(self, exitstatus):
        record = {
            "group": self.group,
            "exitstatus": int(exitstatus),
            "collection_errors": self.collection_errors,
            "collected": self.collected,
            "executed": self.executed,
            "phases": self.phases,
        }
        self.path.write_text(json.dumps(record, indent=2) + "\n")
