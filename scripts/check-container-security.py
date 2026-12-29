"""Apply publication policy to an unfiltered Trivy container report."""

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path

UV_RSA_EXPIRY = date(2027, 3, 29)
UV_VERSION_WITH_EXCEPTION = "0.13.17"
UV_ASSESSMENT = "https://github.com/astral-sh/uv/issues/23279#issuecomment-6957056349"


def uv_inventory(results):
    """Require the dependency inventory of the executable shipped in both images."""
    binaries = [
        result
        for result in results
        if isinstance(result, dict)
        and result.get("Class") == "lang-pkgs"
        and result.get("Type") == "rustbinary"
        and result.get("Target") in ("usr/local/bin/uv", "/usr/local/bin/uv")
    ]
    if len(binaries) != 1:
        raise ValueError("Expected one scan of /usr/local/bin/uv")
    binary = binaries[0]
    versions = {}
    for package in binary.get("Packages", []):
        if not isinstance(package, dict) or not all(
            isinstance(package.get(key), str) and package[key]
            for key in ("Name", "Version")
        ):
            raise ValueError("Incomplete uv package record")
        versions.setdefault(package["Name"], set()).add(package["Version"])
    if len(versions.get("uv", ())) != 1 or len(versions) < 2:
        raise ValueError("Missing uv version or dependency inventory")
    if versions["uv"] == {UV_VERSION_WITH_EXCEPTION} and "rsa" not in versions:
        raise ValueError("Missing rsa from the pinned uv inventory")
    return binary, versions


def accept_uv_rsa(finding, versions, today):
    # The upstream assessment covers uv's signing use only. Reassess on any change.
    return (
        today < UV_RSA_EXPIRY
        and versions["uv"] == {UV_VERSION_WITH_EXCEPTION}
        and versions.get("rsa") == {"0.9.10"}
        and finding["VulnerabilityID"] == "CVE-2023-49092"
        and finding["PkgName"] == "rsa"
        and finding["InstalledVersion"] == "0.9.10"
        and finding.get("FixedVersion") == "0.10.0"
        and finding["Severity"] == "MEDIUM"
    )


def evaluate(report, *, variant="standard", today=None):
    """Return all findings, publication blockers and time-limited exceptions."""
    if today is None:
        today = datetime.now(UTC).date()
    if not isinstance(report, dict) or report.get("SchemaVersion") != 2:
        raise ValueError("Expected a Trivy schema 2 report")
    os_info = report.get("Metadata", {}).get("OS", {})
    if os_info.get("Family") != "debian" or not os_info.get("Name"):
        raise ValueError("The Debian OS inventory is missing")
    if os_info.get("EOSL"):
        raise ValueError("The image OS is no longer supported")
    results = report.get("Results", [])
    if not isinstance(results, list):
        raise TypeError("Invalid scan results")
    packages = {
        item["Name"]
        for result in results
        if isinstance(result, dict)
        and result.get("Class") == "os-pkgs"
        and result.get("Type") == "debian"
        for item in result.get("Packages", [])
        if isinstance(item, dict) and item.get("Name") and item.get("Version")
    }
    if not packages:
        raise ValueError("A nonempty Debian package scan is required")
    if variant == "distroless":
        required = (
            Path(__file__).resolve().parents[1]
            / "containers/distroless-debian-packages.txt"
        )
        missing = set(required.read_text().splitlines()) - packages
        if missing:
            raise ValueError(
                f"Missing copied Debian packages: {', '.join(sorted(missing))}"
            )
    uv, versions = uv_inventory(results)
    findings, blockers, accepted = [], [], []
    for result in results:
        if not isinstance(result, dict):
            raise TypeError("Invalid scan result")
        vulnerabilities = result.get("Vulnerabilities", [])
        if not isinstance(vulnerabilities, list):
            raise TypeError("Invalid vulnerability list")
        for item in vulnerabilities:
            if not isinstance(item, dict) or not all(
                isinstance(item.get(field), str) and item[field]
                for field in (
                    "VulnerabilityID",
                    "PkgName",
                    "Severity",
                    "InstalledVersion",
                )
            ):
                raise ValueError("Incomplete vulnerability finding")
            if item["Severity"] not in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"):
                raise ValueError("Unrecognized vulnerability severity")
            fixed = item.get("FixedVersion", "")
            if not isinstance(fixed, str):
                raise TypeError("Invalid fixed version")
            finding = {**item, "Target": result.get("Target", "unknown")}
            findings.append(finding)
            if result is uv and accept_uv_rsa(item, versions, today):
                accepted.append(finding)
            elif item["Severity"] == "CRITICAL" or fixed.strip():
                blockers.append(finding)
    return findings, blockers, accepted


def summary(findings, blockers, accepted):
    counts = Counter(item["Severity"] for item in findings)
    lines = [
        "## Container security scan",
        "",
        (
            f"Result: **{'FAIL' if blockers else 'PASS'}**. "
            "Critical findings always block publication. Findings with a published "
            "fix also block unless listed below as a temporary exception."
        ),
        "",
        "Counts are package/advisory occurrences, not unique or proven exploitable CVEs.",
        "",
        "| Severity | Findings |",
        "| --- | ---: |",
        *(
            f"| {severity} | {counts[severity]} |"
            for severity in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
        ),
        "",
        (
            f"Blocking findings: **{len(blockers)}**. "
            "The unfiltered JSON and CycloneDX inventory are saved as workflow artifacts."
        ),
        "Passing this policy does not establish that an image is free of vulnerabilities.",
    ]
    if accepted:
        lines.extend(
            [
                "",
                "### Temporary exception",
                "",
                (
                    f"Based on the [upstream assessment]({UV_ASSESSMENT}) of uv's "
                    f"signing operations, this exception applies only to uv {UV_VERSION_WITH_EXCEPTION}. "
                    f"The exception expires on {UV_RSA_EXPIRY} at 00:00 UTC."
                ),
                "",
            ]
        )
        for item in accepted:
            lines.append(
                f"- {item['VulnerabilityID']} ({item['Severity']}) in `{item['Target']}`, "
                f"{item['PkgName']} {item['InstalledVersion']} (fixed in {item['FixedVersion']})"
            )
    if blockers:
        lines.extend(
            [
                "",
                "### Blocking findings",
                "",
                "| Advisory | Package | Installed | Fixed |",
                "| --- | --- | --- | --- |",
            ]
        )
        for item in blockers:
            values = (
                item["VulnerabilityID"],
                item["PkgName"],
                item["InstalledVersion"],
                item.get("FixedVersion") or "Unavailable",
            )
            lines.append(
                "| "
                + " | ".join(
                    value.replace("|", "\\|").replace("\n", " ") for value in values
                )
                + " |"
            )
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument(
        "--variant", choices=("standard", "distroless"), default="standard"
    )
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args()
    try:
        report = json.loads(args.report.read_text())
        findings, blockers, accepted = evaluate(report, variant=args.variant)
        rendered = summary(findings, blockers, accepted)
    except (OSError, ValueError, TypeError, AttributeError) as error:
        print(f"Security scan rejected: {error}", file=sys.stderr)
        return 2
    if args.summary:
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        args.summary.write_text(rendered)
    print(rendered)
    return int(bool(blockers))


if __name__ == "__main__":
    raise SystemExit(main())
