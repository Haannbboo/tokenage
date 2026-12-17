"""Release tagging is exercised against disposable local Git repositories."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github/scripts/release_tags.py"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # Commit hooks export GIT_INDEX_FILE (and sometimes GIT_DIR). Never let
    # disposable repositories stage files in the caller's index.
    git_env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    monkeypatch.setenv(
        "GIT_INDEX_FILE", str(tmp_path / "parent-index-must-not-be-used")
    )

    monkeypatch.setenv("GIT_DIR", str(tmp_path / "parent-git-dir"))

    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=tmp_path, text=True, env=git_env
        ).strip()

    def commit(message):
        git("add", ".")
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            message,
        )
        return git("rev-parse", "HEAD")

    def run(*args):
        return subprocess.check_output(
            [sys.executable, str(SCRIPT), "--ref", "HEAD", *args],
            cwd=tmp_path,
            text=True,
            env=os.environ.copy(),
        )

    git("init", "-q")
    (tmp_path / "client").mkdir()
    yield git, commit, run
    assert not (tmp_path / "parent-index-must-not-be-used").exists()


def test_release_boundary_and_client_only_tags(tmp_path, repo):
    git, commit, run = repo
    (tmp_path / "VERSION").write_text("0.2.1\n")
    (tmp_path / "client/VERSION").write_text("0.1.1\n")
    commit("old initial versions")
    (tmp_path / "client/VERSION").write_text("0.1.27\n")
    (tmp_path / "VERSION").write_text("0.2.91\n")
    commit("old releases")
    assert run() == ""  # No tags before the workflow exists.
    workflow = tmp_path / ".github/workflows/release-tags.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: release-tags\n")
    (tmp_path / "client/VERSION").write_text("0.1.28\n")
    first = commit("enable release tagging")
    (tmp_path / "client/VERSION").write_text("0.1.29\n")
    second = commit("client release")
    (tmp_path / "VERSION").write_text("0.2.92\n")
    commit("server release")
    output = run()
    assert f"Would tag {first} client-v0.1.28" in output
    assert "v0.2." not in output
    assert "client-v0.1.29" in output
    assert "client-v0.1.1" not in output and "client-v0.1.27" not in output
    assert "v0.2.1" not in output
    assert git("tag") == ""
    # Simulate a missed run: only one release has already been tagged.
    git("tag", "client-v0.1.29", second)
    assert git("rev-parse", "client-v0.1.29") == second
    dry = run()
    assert f"Would tag {first} client-v0.1.28" in dry
    assert "client-v0.1.29" not in dry
    assert git("tag") == "client-v0.1.29"
    run("--apply")
    assert set(git("tag").splitlines()) == {
        "client-v0.1.28",
        "client-v0.1.29",
    }
    assert run("--apply") == ""
    # A later push must repair a missing tag even without a VERSION change.
    git("tag", "-d", "client-v0.1.28")
    (tmp_path / "unrelated").write_text("next push")
    git("add", "unrelated")
    commit("unrelated push")
    assert f"Tag {first} client-v0.1.28" in run("--apply")
    assert run("--apply") == ""
    # Force-pushed history has no reachable BEFORE; --ref alone still works.
    git("checkout", "--orphan", "rewritten-main")
    (tmp_path / "client/VERSION").write_text("0.1.3\n")
    rewritten = commit("rewritten release history")
    assert f"Tag {rewritten} client-v0.1.3" in run("--apply")


def test_prune_client_tags(tmp_path, repo):
    git, commit, run = repo
    workflow = tmp_path / ".github/workflows/release-tags.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: release-tags\n")
    for patch in range(1, 23):
        (tmp_path / "client/VERSION").write_text(f"0.1.{patch}\n")
        commit(f"client release {patch}")

    # A newer existing tag outside this history also occupies a slot.
    # Leading-zero and non-semver tags are not release tags and stay untouched.
    preserved = {"v0.2.1", "client-vfoo", "client-v0.1.05", "client-v1.0.0"}
    initial = preserved | {"client-v0.1.1", "client-v0.1.3"}
    for tag in initial:
        git("tag", tag)
    origin = tmp_path / "origin.git"
    git("clone", "--bare", ".", str(origin))
    git("remote", "add", "origin", str(origin))

    dry = run()
    assert "Would delete client-v0.1.1" in dry.splitlines()
    assert "Would delete client-v0.1.3" in dry.splitlines()
    assert not any(line.endswith(" client-v0.1.2") for line in dry.splitlines())
    assert set(git("tag").splitlines()) == initial

    run("--apply", "--push")
    expected = preserved | {f"client-v0.1.{patch}" for patch in range(4, 23)}
    assert set(git("tag").splitlines()) == expected
    assert set(git("-C", str(origin), "tag").splitlines()) == expected
    assert run("--apply") == ""

    # A bad newest client/VERSION fails the run; once a valid release follows,
    # the bad one is old history and is skipped.
    (tmp_path / "client/VERSION").write_text("0.01.1\n")
    commit("bad version")
    with pytest.raises(subprocess.CalledProcessError):
        run("--apply")

    # Steady state: one new release adds its tag and drops the oldest one.
    (tmp_path / "client/VERSION").write_text("0.1.23\n")
    commit("client release 23")
    lines = run("--apply", "--push").splitlines()
    assert len(lines) == 2 and lines[0].endswith(" client-v0.1.23")
    assert lines[1] == "Delete client-v0.1.4"
    expected = expected - {"client-v0.1.4"} | {"client-v0.1.23"}
    assert set(git("-C", str(origin), "tag").splitlines()) == expected


def test_workflow_tags_main_push_with_write_permission():
    workflow = yaml.safe_load((ROOT / ".github/workflows/release-tags.yml").read_text())
    assert workflow["on"]["push"]["branches"] == ["main"]
    assert "paths" not in workflow["on"]["push"]
    assert workflow["permissions"]["contents"] == "write"
    steps = workflow["jobs"]["tag"]["steps"]
    assert steps[0]["with"]["fetch-depth"] == 0
    assert '--ref "$AFTER" --apply --push' in steps[1]["run"]
