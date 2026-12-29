"""Security publication policy fails closed and retains unfixed findings."""

import importlib.util
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check-container-security.py"
SPEC = importlib.util.spec_from_file_location("container_security", SCRIPT)
security = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(security)


def report(*findings):
    return {
        "SchemaVersion": 2,
        "Metadata": {"OS": {"Family": "debian", "Name": "13.7"}},
        "Results": [
            {
                "Class": "os-pkgs",
                "Type": "debian",
                "Target": "test-image",
                "Packages": [{"Name": "libc6", "Version": "2.41"}],
                "Vulnerabilities": list(findings),
            },
            {
                "Class": "lang-pkgs",
                "Type": "rustbinary",
                "Target": "usr/local/bin/uv",
                "Packages": [
                    {"Name": "uv", "Version": "0.13.17"},
                    {"Name": "rsa", "Version": "0.9.10"},
                ],
            },
        ],
    }


def finding(severity="HIGH", fixed=""):
    return {
        "VulnerabilityID": "TEST-ADVISORY",
        "PkgName": "test-package",
        "InstalledVersion": "1.0",
        "FixedVersion": fixed,
        "Severity": severity,
    }


@pytest.mark.parametrize("severity", ["CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"])
def test_every_available_fix_blocks_release(severity):
    findings, blockers, accepted = security.evaluate(report(finding(severity, "1.1")))
    assert not accepted
    assert blockers == findings and len(blockers) == 1


def test_critical_without_a_fix_blocks_release():
    assert len(security.evaluate(report(finding("CRITICAL")))[1]) == 1


def test_unfixed_findings_remain_visible_without_blocking():
    source = report(finding())
    findings, blockers, accepted = security.evaluate(source)
    assert len(findings) == 1 and not blockers
    rendered = security.summary(findings, blockers, accepted)
    assert "| HIGH | 1 |" in rendered and "**PASS**" in rendered


def test_valid_clean_report_passes():
    assert security.evaluate(report()) == ([], [], [])


def rsa_finding(**changes):
    return {
        "VulnerabilityID": "CVE-2023-49092",
        "PkgName": "rsa",
        "InstalledVersion": "0.9.10",
        "FixedVersion": "0.10.0",
        "Severity": "MEDIUM",
        **changes,
    }


@pytest.mark.parametrize("path", ["usr/local/bin/uv", "/usr/local/bin/uv"])
def test_uv_exception_keeps_evidence_and_expires_at_midnight_utc(path):
    source = report()
    source["Results"][1].update(Target=path, Vulnerabilities=[rsa_finding()])
    original = json.dumps(source)
    findings, blockers, accepted = security.evaluate(source, today=date(2027, 3, 28))
    assert findings == accepted and len(accepted) == 1 and not blockers
    rendered = security.summary(findings, blockers, accepted)
    for text in ("PASS", "MEDIUM | 1", "CVE-2023-49092", "0.9.10", path, "2027-03-29"):
        assert text in rendered
    findings, blockers, accepted = security.evaluate(source, today=date(2027, 3, 29))
    assert findings == blockers and len(blockers) == 1 and not accepted
    assert "FAIL" in security.summary(findings, blockers, accepted)
    assert json.dumps(source) == original


@pytest.mark.parametrize(
    "change",
    [
        {"VulnerabilityID": "CVE-OTHER"},
        {"PkgName": "another-library"},
        {"InstalledVersion": "0.9.9"},
        {"FixedVersion": "0.10.1"},
        {"Severity": "HIGH"},
        {"Severity": "CRITICAL"},
        {"Severity": "UNKNOWN"},
    ],
)
def test_uv_exception_never_waives_a_different_finding(change):
    source = report()
    source["Results"][1]["Vulnerabilities"] = [rsa_finding(**change)]
    findings, blockers, accepted = security.evaluate(source, today=date(2026, 12, 29))
    assert findings == blockers and len(blockers) == 1 and not accepted


@pytest.mark.parametrize("package", ["uv", "rsa"])
def test_exception_requires_matching_versions_in_the_binary_inventory(package):
    source = report()
    uv = source["Results"][1]
    uv["Vulnerabilities"] = [rsa_finding()]
    next(p for p in uv["Packages"] if p["Name"] == package)["Version"] = "9.9.9"
    findings, blockers, accepted = security.evaluate(source, today=date(2026, 12, 29))
    assert findings == blockers and len(blockers) == 1 and not accepted


def test_only_the_uv_copy_is_accepted_when_other_packages_also_block():
    source = report(rsa_finding())
    uv = source["Results"][1]
    uv["Vulnerabilities"] = [rsa_finding(), finding("LOW", "1.1")]
    source["Results"].append(
        {**uv, "Target": "usr/local/bin/uvx", "Vulnerabilities": [rsa_finding()]}
    )
    findings, blockers, accepted = security.evaluate(source, today=date(2026, 12, 29))
    assert len(findings) == 4 and len(accepted) == 1
    assert [b["Target"] for b in blockers] == [
        "test-image",
        "usr/local/bin/uv",
        "usr/local/bin/uvx",
    ]
    rendered = security.summary(findings, blockers, accepted)
    assert "FAIL" in rendered and "Blocking findings: **3**" in rendered


@pytest.mark.parametrize(
    "change",
    [
        {"Target": "opt/bin/uv"},
        {"Class": "os-pkgs"},
        {"Type": "cargo"},
        {"Packages": [{"Name": "uv", "Version": "0.13.17"}]},
        {"Packages": [{"Name": "rsa", "Version": "0.9.10"}]},
    ],
)
def test_incomplete_uv_inventory_is_rejected(change):
    source = report()
    source["Results"][1].update(change)
    with pytest.raises(ValueError, match="uv"):
        security.evaluate(source)


def test_pinned_uv_scan_must_include_rsa_even_if_no_advisory_is_reported():
    source = report()
    source["Results"][1]["Packages"][1]["Name"] = "unrelated"
    with pytest.raises(ValueError, match="rsa"):
        security.evaluate(source)


def test_uv_upgrade_can_drop_rsa_without_requiring_an_exception():
    source = report()
    source["Results"][1]["Packages"] = [
        {"Name": "uv", "Version": "0.13.18"},
        {"Name": "other", "Version": "1.0"},
    ]
    assert security.evaluate(source, today=date(2027, 3, 29)) == ([], [], [])


def test_duplicate_executable_inventories_are_rejected():
    source = report()
    source["Results"].append({**source["Results"][1], "Target": "/usr/local/bin/uv"})
    with pytest.raises(ValueError, match="uv"):
        security.evaluate(source)


@pytest.mark.parametrize(
    "missing",
    ["libc6", "libcap2", "libproc2-0", "libssl3t64", "libsystemd0", "procps", "tini"],
)
def test_distroless_scan_must_identify_every_copied_package(missing):
    source = report()
    copied = [
        {"Name": name, "Version": "1.0"}
        for name in (
            "libc6",
            "libcap2",
            "libproc2-0",
            "libssl3t64",
            "libsystemd0",
            "procps",
            "tini",
        )
    ]
    source["Results"][0]["Packages"] += copied
    assert security.evaluate(source, variant="distroless") == ([], [], [])
    source["Results"][0]["Packages"] = [p for p in copied if p["Name"] != missing]
    # A similarly named language package is not Debian inventory.
    source["Results"].append(
        {"Class": "lang-pkgs", "Packages": [{"Name": missing, "Version": "1.0"}]}
    )
    with pytest.raises(ValueError, match=missing):
        security.evaluate(source, variant="distroless")


@pytest.mark.parametrize(
    "source", [None, {}, {"SchemaVersion": 2}, {**report(), "Results": []}]
)
def test_missing_inventory_is_rejected(source):
    with pytest.raises(ValueError):
        security.evaluate(source)


def test_eol_os_is_rejected():
    source = report()
    source["Metadata"]["OS"]["EOSL"] = True
    with pytest.raises(ValueError, match="no longer supported"):
        security.evaluate(source)


def test_truncated_finding_is_rejected():
    with pytest.raises(ValueError, match="Incomplete"):
        security.evaluate(report({"VulnerabilityID": "TEST"}))


def test_cli_emits_failure_and_saves_evidence(tmp_path):
    source = tmp_path / "scan.json"
    output = tmp_path / "summary.md"
    source.write_text(json.dumps(report(finding("UNKNOWN", "1.1"))))
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(source), "--summary", str(output)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "TEST-ADVISORY" in output.read_text()


def test_cli_rejects_malformed_json(tmp_path):
    source = tmp_path / "scan.json"
    source.write_text('{"Results":')
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(source)], capture_output=True, check=False
    )
    assert result.returncode == 2
