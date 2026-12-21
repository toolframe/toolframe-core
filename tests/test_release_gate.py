"""A release must name an actual main commit, including on the rebuild path."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE
    ).strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "--initial-branch=main")
    git(tmp_path, "config", "user.name", "Release test")
    git(tmp_path, "config", "user.email", "release@example.invalid")
    git(tmp_path, "config", "commit.gpgsign", "false")
    git(tmp_path, "config", "tag.gpgsign", "false")
    scripts = tmp_path / "scripts/ci"
    scripts.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts/ci/check-release.py", scripts)
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n')
    (tmp_path / "Cargo.toml").write_text('[package]\nversion = "1.2.3"\n')
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "test: initial main")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    return tmp_path


def check(repo, ref="refs/tags/v1.2.3", *, rebuild=False, container=False):
    return subprocess.run(
        [
            sys.executable,
            str(repo / "scripts/ci/check-release.py"),
            "--ref",
            ref,
            *(["--container"] if container else []),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "INPUT_REBUILD": str(rebuild).lower()},
    )


@pytest.mark.parametrize("annotated", [False, True])
@pytest.mark.parametrize("main_advanced", [False, True])
def test_accepts_tag_at_main_tip_or_ancestor(repo, annotated, main_advanced):
    commit = git(repo, "rev-parse", "HEAD")
    git(repo, "tag", "v1.2.3", *(["-a", "-m", "release"] if annotated else []))
    if main_advanced:
        git(repo, "commit", "--allow-empty", "-m", "test: advance main")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "--detach", "v1.2.3")
    result = check(repo)
    assert result.returncode == 0, result.stderr
    assert commit in result.stdout


@pytest.mark.parametrize("rebuild", [False, True])
def test_rejects_unmerged_commit_even_with_identical_tree(repo, rebuild):
    git(repo, "checkout", "-b", "fix/unmerged")
    git(repo, "commit", "--allow-empty", "-m", "test: unmerged commit")
    git(repo, "tag", "v1.2.3")
    assert git(repo, "rev-parse", "HEAD^{tree}") == git(
        repo, "rev-parse", "origin/main^{tree}"
    )
    result = check(repo, rebuild=rebuild)
    assert result.returncode != 0
    assert "has not reached origin/main" in result.stderr


def test_rejects_checkout_of_another_main_commit(repo):
    git(repo, "tag", "v1.2.3")
    git(repo, "commit", "--allow-empty", "-m", "test: advance main")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    result = check(repo)
    assert result.returncode != 0
    assert "does not match the release tag" in result.stderr


@pytest.mark.parametrize("missing", ["main", "tag"])
def test_missing_refs_fail_closed(repo, missing):
    if missing == "main":
        git(repo, "tag", "v1.2.3")
        git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    result = check(repo)
    assert result.returncode != 0
    assert "Cannot verify release ancestry" in result.stderr


def test_shallow_checkout_fails_closed(repo, tmp_path):
    git(repo, "tag", "v1.2.3")
    clone = tmp_path / "shallow"
    git(repo, "clone", "--depth=1", "--branch=v1.2.3", repo.as_uri(), str(clone))
    result = check(clone)
    assert result.returncode != 0
    assert "full-history checkout" in result.stderr


@pytest.mark.parametrize("ref", ["refs/heads/main", "refs/tags/v9.9.9"])
def test_rejects_branch_or_wrong_version(repo, ref):
    result = check(repo, ref)
    assert result.returncode != 0
    assert "Publishing requires refs/tags/v1.2.3" in result.stderr


def test_rejects_mismatched_package_versions(repo):
    (repo / "Cargo.toml").write_text('[package]\nversion = "1.2.4"\n')
    result = check(repo)
    assert result.returncode != 0
    assert "Rust version '1.2.4'" in result.stderr


def test_container_refresh_can_use_a_later_main_commit_for_the_same_release(repo):
    git(repo, "tag", "v1.2.3")
    git(repo, "commit", "--allow-empty", "-m", "fix(container): refresh the base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    result = check(repo, "refs/heads/main", container=True)
    assert result.returncode == 0, result.stderr
    assert check(repo, "refs/heads/main").returncode != 0
    assert check(repo, "refs/heads/feat/example", container=True).returncode != 0
    assert check(repo, container=True).returncode != 0


def test_container_refresh_rejects_an_unmerged_checkout(repo):
    git(repo, "tag", "v1.2.3")
    git(repo, "commit", "--allow-empty", "-m", "test: outside main")
    assert check(repo, "refs/heads/main", container=True).returncode != 0


def test_container_refresh_requires_a_release_on_the_checked_out_history(repo):
    git(repo, "checkout", "-b", "fix/unmerged")
    git(repo, "commit", "--allow-empty", "-m", "test: outside main")
    git(repo, "tag", "v1.2.3")
    git(repo, "checkout", "main")
    result = check(repo, "refs/heads/main", container=True)
    assert result.returncode != 0
    assert "has not reached" in result.stderr


def test_publication_and_rebuild_cannot_bypass_release_gate():
    workflow = yaml.safe_load((ROOT / ".github/workflows/publish.yml").read_text())
    assert set(workflow[True]) == {"workflow_dispatch"}
    jobs = workflow["jobs"]
    gate = jobs["release-tag"]
    assert "if" not in gate
    assert "continue-on-error" not in gate
    command = next(step for step in gate["steps"] if "run" in step)
    assert command["run"] == 'python scripts/ci/check-release.py --ref "$GITHUB_REF"'
    assert "if" not in command
    assert "continue-on-error" not in command
    assert jobs["quality"]["needs"] == "release-tag"
    assert set(jobs["validate"]["needs"]) == {"release-tag", "quality"}
    assert jobs["validate"]["with"]["rebuild"] == "${{ inputs.rebuild }}"
    assert set(jobs["publish-core"]["needs"]) == {"release-tag", "validate"}
    assert set(jobs["publish-launcher"]["needs"]) == {
        "release-tag",
        "validate",
        "publish-core",
    }


@pytest.mark.parametrize(
    "workflow,job",
    [
        ("publish.yml", "release-tag"),
        ("ci.yml", "policy"),
        ("container.yml", "build"),
    ],
)
def test_release_check_callers_fetch_full_history(workflow, job):
    config = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())
    checkout = next(
        step
        for step in config["jobs"][job]["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False


def test_standalone_container_publication_uses_the_same_gate_before_registry_access():
    workflow = yaml.safe_load((ROOT / ".github/workflows/container.yml").read_text())
    build = workflow["jobs"]["build"]
    steps = build["steps"]
    gate = next(step for step in steps if "check-release.py" in step.get("run", ""))
    assert gate["if"] == "inputs.publish"
    assert (
        gate["run"]
        == 'python scripts/ci/check-release.py --container --ref "$GITHUB_REF"'
    )
    assert "continue-on-error" not in gate
    assert "continue-on-error" not in build
    login = next(
        step for step in steps if "docker/login-action@" in step.get("uses", "")
    )
    push = next(step for step in steps if "docker push" in step.get("run", ""))
    assert steps.index(gate) < steps.index(login) < steps.index(push)
    assert workflow["jobs"]["publish"]["needs"] == "build"
