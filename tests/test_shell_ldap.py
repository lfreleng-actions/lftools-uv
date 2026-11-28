# SPDX-License-Identifier: EPL-1.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Tests for how the LDAP helper scripts report failed lookups.

``autocorrectinfofile`` builds on ``lftools-uv ldap yaml4info`` and
``infofile get-committers``. A lookup that fails must fail the script,
rather than count as a match. ``tests/test_yaml4info.py`` covers
``yaml4info`` and ``infofile create-info-file``, which read LFX committees.

Each script runs under real bash, with a PATH holding only stubs and system
tools. The ``lftools-uv`` stub answers from canned data and fails a command
when the test asks.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SHELL_DIR = Path(__file__).resolve().parent.parent / "shell"
BASH = shutil.which("bash") or "/bin/bash"

# Answers ldap yaml4info and infofile get-committers from canned data,
# unless $FAIL names the command, which then prints an error and exits 1.
# With $EMPTY_GROUP set, ldap yaml4info finds no committers.
# get-committers prints the ids of the committers in the file, read with the
# real parser, so a file without a committers key fails as the real one does.
LFTOOLS_UV_STUB = r"""
import os
import sys

import yaml

args = sys.argv[1:]
command = " ".join(args[:2])
if command == os.environ.get("FAIL"):
    print(f"ERROR: {command} failed", file=sys.stderr)
    sys.exit(1)
if command == "ldap yaml4info" and not os.environ.get("EMPTY_GROUP"):
    print("    - name: 'Alice Example'\n      email: 'alice@example.org'\n      id: 'alice'")
    print("    - name: 'Bob Example'\n      email: 'bob@example.org'\n      id: 'bob'")
elif command == "infofile get-committers":
    if "--id" in args:
        sys.exit(0)
    with open(args[-1]) as f:
        data = yaml.safe_load(f)
    for committer in data.get("committers") or []:
        print(f"      id: {committer['id']}")
"""

TOOLS = (
    "awk",
    "cat",
    "date",
    "diff",
    "dirname",
    "grep",
    "mkdir",
    "sed",
    "sort",
)


@pytest.fixture
def sandbox(tmp_path):
    """Return an environment whose PATH resolves lftools-uv to a stub."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in TOOLS:
        found = shutil.which(tool, path="/usr/bin:/bin")
        if found:
            (bin_dir / tool).symlink_to(found)
    stub = bin_dir / "lftools-uv"
    stub.write_text(f"#!{sys.executable}{LFTOOLS_UV_STUB}")
    stub.chmod(0o755)
    return {"PATH": str(bin_dir), "HOME": str(tmp_path)}


def _run(script: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [BASH, str(SHELL_DIR / script), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=env["HOME"],
        timeout=60,
        check=False,
    )


@pytest.fixture
def info_dir(tmp_path, sandbox):
    """Return the environment and work directory of an INFO.yaml that lists alice and carol."""
    work = tmp_path / "work"
    (work / "repo").mkdir(parents=True)
    (work / "repo" / "INFO.yaml").write_text(
        "committers:\n    - name: 'Alice Example'\n      id: 'alice'\n    - name: 'Carol Example'\n      id: 'carol'\n"
    )
    return {**sandbox, "DIR": str(work)}, work


def test_autocorrectinfofile_compares_ldap_with_info(info_dir: tuple[dict[str, str], Path]) -> None:
    """The LDAP dump is one get-committers can read, so only real differences are reported."""
    env, work = info_dir

    result = _run("autocorrectinfofile", env, "https://gerrit.example.org/r", "grp", "repo")

    assert result.returncode == 1, result.stderr
    assert "sending invite to carol" in result.stdout
    assert " bob --repo repo" in result.stdout
    assert "sending invite to alice" not in result.stdout
    assert (work / "LDAP.yaml").read_text().startswith("committers:\n")


def test_autocorrectinfofile_empty_ldap_group_syncs_nobody(info_dir: tuple[dict[str, str], Path]) -> None:
    """An LDAP group without committers is compared as empty, not as one blank entry."""
    env, _ = info_dir
    env["EMPTY_GROUP"] = "1"

    result = _run("autocorrectinfofile", env, "https://gerrit.example.org/r", "grp", "repo")

    assert result.returncode == 1, result.stderr
    assert "sending invite to alice" in result.stdout
    assert "sending invite to carol" in result.stdout
    assert "sync-committers" not in result.stdout


@pytest.mark.parametrize("failing", ["ldap yaml4info", "infofile get-committers"])
def test_autocorrectinfofile_failed_lookup_exits_1(info_dir: tuple[dict[str, str], Path], failing: str) -> None:
    env, _ = info_dir
    env["FAIL"] = failing

    result = _run("autocorrectinfofile", env, "https://gerrit.example.org/r", "grp", "repo")

    assert result.returncode == 1
    assert "ERROR" in result.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root can overwrite a read-only file")
def test_autocorrectinfofile_unwritable_ldap_dump_exits_1(info_dir: tuple[dict[str, str], Path]) -> None:
    """An earlier run's LDAP.yaml that cannot be overwritten is never compared."""
    env, work = info_dir
    stale = work / "LDAP.yaml"
    stale.write_text("committers:\n    - name: 'Carol Example'\n      id: 'carol'\n")
    stale.chmod(0o444)

    result = _run("autocorrectinfofile", env, "https://gerrit.example.org/r", "grp", "repo")

    assert result.returncode == 1
    assert "Could not write" in result.stderr
