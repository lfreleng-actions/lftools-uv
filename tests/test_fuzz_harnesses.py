# SPDX-License-Identifier: EPL-1.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Replay every fuzz seed through its harness's check, and show each oracle can fail.

The harnesses under ``tests/fuzz`` import their fuzzing engine only when
run, so this suite needs no fuzzing engine installed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from lftools_uv.api.endpoints.lfx.errors import LfxConfigError
from tests.fuzz import fuzz_archives, fuzz_lfx_config, fuzz_redaction
from tests.fuzz._harness import ContractViolation, fuzz_arguments

HARNESSES: tuple[ModuleType, ...] = (fuzz_lfx_config, fuzz_redaction, fuzz_archives)
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
# Split so this file does not match the harness discovery rule itself.
DISCOVERY_TEXT = "import " + "atheris"


# Seeds that break a contract until the fix for it lands.
KNOWN_BREACHES: dict[str, str] = {
    "fuzz_lfx_config-24": "exp beyond float range overflows",
    "fuzz_lfx_config-25": "exp below float range overflows",
    "fuzz_lfx_config-33": "nested payload exhausts the recursion limit",
    "fuzz_redaction-10": "_redacted cannot encode a surrogate query key",
    "fuzz_redaction-11": "_redacted cannot encode a surrogate query key",
    "fuzz_redaction-20": "mask_secrets cannot encode a surrogate secret",
}


def _seed_cases() -> list[object]:
    cases: list[object] = []
    for harness in HARNESSES:
        for index, seed in enumerate(harness.SEEDS):
            case_id = f"{harness.__name__.rsplit('.', 1)[1]}-{index}"
            marks = []
            if case_id in KNOWN_BREACHES:
                marks.append(pytest.mark.xfail(strict=True, reason=KNOWN_BREACHES[case_id]))
            cases.append(pytest.param(harness.check, seed, id=case_id, marks=marks))
    return cases


@pytest.mark.parametrize(("check", "seed"), _seed_cases())
def test_seed_holds(check: Callable[[bytes], None], seed: bytes) -> None:
    check(seed)


def test_only_harnesses_match_discovery_rule() -> None:
    git = shutil.which("git") or ""
    if not git or not (REPOSITORY_ROOT / ".git").exists():
        pytest.skip("not a git checkout, so there are no tracked files to read")
    listed = subprocess.run(
        [git, "ls-files", "-z", "--", "*.py"], cwd=REPOSITORY_ROOT, capture_output=True, check=True
    ).stdout.decode()
    paths = [REPOSITORY_ROOT / name for name in listed.split("\0") if name]
    matching = {path for path in paths if path.is_file() and DISCOVERY_TEXT.encode() in path.read_bytes()}
    assert matching == {Path(str(harness.__file__)).resolve() for harness in HARNESSES}


def test_input_file_runs_without_seed_directory(tmp_path: Path) -> None:
    crash = tmp_path / "crash-input"
    crash.write_bytes(b"x")
    argv = ["harness.py", "-runs=1", str(crash)]
    assert fuzz_arguments(argv, (b"seed",)) == argv


def test_seed_directory_appended_after_corpus(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    arguments = fuzz_arguments(["harness.py", "-runs=0", str(corpus)], (b"one", b"two"))
    assert arguments[:3] == ["harness.py", "-runs=0", str(corpus)]
    assert len(arguments) == 4
    seeds = sorted(Path(arguments[3]).iterdir())
    assert [path.read_bytes() for path in seeds] == [b"one", b"two"]
    assert os.path.commonpath([arguments[3], str(tmp_path)]) == str(tmp_path)


# Each oracle below is handed a deliberately wrong result and must reject it.

REFUSED = LfxConfigError("refused")


@pytest.mark.parametrize(
    ("url", "outcome"),
    [
        ("https://h/", "https://h/"),
        ("https://h//", "https://h/"),
        ("https://h", "https://other"),
        ("http://h", "http://h"),
        ("https://h?q", "https://h"),
        ("https://h", REFUSED),
        ("http://h", LfxConfigError("LFX_API_URL http://h must be https")),
        ("https://h", None),
    ],
)
def test_base_url_oracle_rejects_wrong_outcome(url: str, outcome: str | LfxConfigError | None) -> None:
    with pytest.raises(ContractViolation):
        fuzz_lfx_config.verify_base_url(url, outcome)


@pytest.mark.parametrize(
    ("token", "outcome"),
    [("abc", REFUSED), ("a b", None), ("tok\n", None), ("\u00e9t\u00e9", None), (" ", LfxConfigError("bad ' '"))],
)
def test_token_chars_oracle_rejects_wrong_outcome(token: str, outcome: LfxConfigError | None) -> None:
    with pytest.raises(ContractViolation):
        fuzz_lfx_config.verify_token_chars(token, outcome)


def test_expiry_oracles_reject_wrong_outcomes() -> None:
    planted = fuzz_lfx_config.jwt_with_payload('{"exp": 1}')
    other = fuzz_lfx_config.NOW + 1
    for exp, outcome in ((1, None), (other, REFUSED), (float("nan"), REFUSED), (True, REFUSED), ("1", REFUSED)):
        with pytest.raises(ContractViolation):
            fuzz_lfx_config.verify_planted_expiry(exp, planted, outcome)
    for token, outcome in (("no-jwt", REFUSED), (planted, LfxConfigError(f"expired: {planted}"))):
        with pytest.raises(ContractViolation):
            fuzz_lfx_config.verify_expiry_message(token, outcome)


@pytest.mark.parametrize(
    ("url", "output", "keeps_query_keys"),
    [
        ("https://u:p@h/x", "https://u:p@h/x", False),
        ("https://h/x#frag", "https://h/x#frag", False),
        ("https://h/x?k=v", "https://h/x?k=v", False),
        ("https://h/x?k=v", "https://h/x?k=v", True),
        ("https://h/x?a=1&b=2", "https://h/x?b=REDACTED&a=REDACTED", True),
        ("https://h/x?a=1&a=2", "https://h/x?a=REDACTED", True),
        ("https://h:8443/x", "https://h/x", False),
        ("https://H/x", "https://evil/x", False),
        ("https://h:port/", "https://h/", False),
        ("https://h/?\udcff=1", "https://h/?%5Cudcff=REDACTED", True),
    ],
)
def test_url_redaction_oracle_rejects_wrong_output(url: str, output: str, keeps_query_keys: bool) -> None:
    with pytest.raises(ContractViolation):
        fuzz_redaction.verify_redacted(url, output, keeps_query_keys)


@pytest.mark.parametrize(
    ("text", "secrets", "output"),
    [
        ("x pw y", ["pw"], "x pw y"),
        ("x a/b a%2Fb y", ["a/b"], "x <redacted> a%2Fb y"),
        ("abcdef", ["abc", "cde"], "<redacted><redacted>f"),
        ("abcdef", ["abc", "cde"], "<redacted>def"),
        ("no secret", [""], "<redacted>"),
        ("x \udcff y", ["\udcff"], "x \udcff y"),
    ],
)
def test_mask_oracle_rejects_wrong_output(text: str, secrets: list[str], output: str) -> None:
    with pytest.raises(ContractViolation):
        fuzz_redaction.verify_masked(text, secrets, output)


def test_url_check_rejects_redactor_that_is_not_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def drifting(url: str) -> str:
        calls.append(url)
        return "https://h/x" if len(calls) == 1 else "https://h/y"

    monkeypatch.setattr(fuzz_redaction, "redact_url", drifting)
    with pytest.raises(ContractViolation, match="idempotent"):
        fuzz_redaction.check(b"\x00https://h/x")


@pytest.mark.parametrize(("pattern", "refused"), [("logs/*", True), ("/etc/*", False), ("a/../b", False)])
def test_refusal_oracle_rejects_wrong_verdict(pattern: str, refused: bool) -> None:
    with pytest.raises(ContractViolation):
        fuzz_archives.verify_refusal(pattern, refused)


@pytest.mark.parametrize(
    "relative",
    [
        ["top.txt", "top.txt"],
        ["logs"],
        ["linked/secret.txt"],
        ["logs/up/secret.log"],
        ["../outside/secret.txt"],
        ["../workspace-sibling/secret.txt"],
    ],
)
def test_matches_oracle_rejects_wrong_paths(relative: list[str]) -> None:
    root = fuzz_archives.workspace()
    if not (root / "linked").is_symlink():
        pytest.skip("the platform refused to create the workspace's symlinks")
    matches = [root / name if name.startswith("..") else root.joinpath(*name.split("/")) for name in relative]
    with pytest.raises(ContractViolation):
        fuzz_archives.verify_matches(root, "**", matches)


def test_archive_check_rejects_unstable_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    root = fuzz_archives.workspace()
    answers = iter(([root / "top.txt"], []))
    monkeypatch.setattr(fuzz_archives, "_globstar", lambda _root, _pattern: next(answers))
    with pytest.raises(ContractViolation, match="then"):
        fuzz_archives.check(b"*.txt")
