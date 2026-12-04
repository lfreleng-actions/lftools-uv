# SPDX-License-Identifier: EPL-1.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Fuzz the archive pattern checks that keep ``deploy archives`` inside its workspace.

The contracts checked, in ``lftools_uv.deploy.archives``'s own words:

- ``_check_pattern``: "Raise ``ValueError`` if *pattern* could match
  outside the workspace", which ``copy_archives`` spells out as "if a
  pattern is absolute or contains ``..``". So a pattern is refused
  exactly when it starts with ``/`` or has a ``..`` component.
- ``_globstar``: "Return the files below *workspace* that match globstar
  *pattern*", and "A file below a symlinked directory is never returned,
  so a symlink cannot pull files from outside the workspace into the
  archive. A symlinked file is returned as any other file."

Every pattern ``_check_pattern`` accepts is matched against one fixed
tree, built once per process in a temporary directory: a workspace with
nested and hidden files, a symlink to a sibling directory outside it, and
a sibling whose name starts with the workspace's. Each path returned must
be a file lexically below the workspace, with no symlinked directory on
the way, returned once, and a second call must return the same list.

``copy_archives`` skips an empty pattern, so the check does too. Patterns
come from the command line, which cannot carry a NUL byte, so NUL bytes
are dropped from the input; with one, ``Path.glob`` raises ``ValueError``
("embedded null character"). Patterns are cut at ``MAX_PATTERN``
characters, which keeps each input within the time budget.

Run from the repository root::

    python tests/fuzz/fuzz_archives.py [libFuzzer options] [corpus dir | input file ...]
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lftools_uv.deploy.archives import _check_pattern, _globstar  # noqa: E402
from tests.fuzz._harness import fuzz, require, text_of  # noqa: E402

MAX_PATTERN = 128

_FILES = (
    "workspace/top.txt",
    "workspace/.hidden",
    "workspace/logs/console.log",
    "workspace/logs/sub/deep.txt",
    "workspace/logs/.cache/kept.txt",
    "workspace/sp ace[1].txt",
    "outside/secret.txt",
    "outside/sub/secret.log",
    "workspace-sibling/secret.txt",
)


@functools.cache
def workspace() -> Path:
    """Return the fixed workspace, building its tree on first use.

    Where the platform refuses symlinks, the tree is built without them.
    """
    root = Path(tempfile.mkdtemp(prefix="lftools-uv-fuzz-archives-")).resolve()
    for name in _FILES:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    with contextlib.suppress(OSError):
        (root / "workspace" / "linked").symlink_to(root / "outside", target_is_directory=True)
        (root / "workspace" / "logs" / "up").symlink_to(root / "outside" / "sub", target_is_directory=True)
        (root / "workspace" / "linked-file.txt").symlink_to(root / "outside" / "secret.txt")
    return root / "workspace"


def must_refuse(pattern: str) -> bool:
    """Return whether *pattern* is absolute or has a ``..`` component."""
    return pattern.startswith("/") or ".." in pattern.split("/")


def verify_refusal(pattern: str, refused: bool) -> None:
    """Raise unless *pattern* was refused exactly when it is absolute or has a ``..`` component."""
    expected = must_refuse(pattern)
    require(refused == expected, f"{pattern!r} was {'refused' if refused else 'accepted'}, not as documented")


def _symlinked_directories(root: Path, relative: tuple[str, ...]) -> list[str]:
    """Return each directory between *root* and *root* / *relative* that is a symlink."""
    prefixes = (Path(*relative[:end]) for end in range(1, len(relative)))
    return [str(prefix) for prefix in prefixes if os.path.islink(root / prefix)]


def verify_matches(root: Path, pattern: str, matches: list[Path]) -> None:
    """Raise unless every path in *matches* is a file below *root*, reached through no symlinked directory."""
    require(len(set(matches)) == len(matches), f"{pattern!r} returned a path twice: {matches!r}")
    depth = len(root.parts)
    for path in matches:
        relative = path.parts[depth:]
        below = path.is_absolute() and path.parts[:depth] == root.parts and bool(relative)
        require(below and ".." not in relative, f"{pattern!r} returned {path}, outside the workspace")
        require(os.path.isfile(path), f"{pattern!r} returned {path}, which is not a file")
        linked = _symlinked_directories(root, relative)
        require(not linked, f"{pattern!r} returned {path}, below the symlinked directory {linked}")


def pattern_of(data: bytes) -> str:
    """Return the pattern *data* spells, without NUL bytes and cut at ``MAX_PATTERN`` characters."""
    return text_of(data.replace(b"\0", b""))[:MAX_PATTERN]


def check(data: bytes) -> None:
    """Check *data*'s pattern is refused as documented, and if not, matches only inside the workspace."""
    pattern = pattern_of(data)
    try:
        _check_pattern(pattern)
    except ValueError:
        verify_refusal(pattern, refused=True)
        return
    verify_refusal(pattern, refused=False)
    if not pattern:
        return
    root = workspace()
    matches = _globstar(root, pattern)
    verify_matches(root, pattern, matches)
    again = _globstar(root, pattern)
    require(again == matches, f"{pattern!r} matched {matches!r}, then {again!r}")


SEEDS: tuple[bytes, ...] = (
    b"**",
    b"**/*",
    b"*",
    b".*",
    b"**/.*",
    b"logs/**/*.txt",
    b"./logs/**",
    b"logs/**.txt",
    b"logs/[*-**-z].txt",
    b"**/*secret*",
    b"linked/*",
    b"linked/**",
    b"logs/up/*",
    b"linked-file.txt",
    b"sp ace[[]1].txt",
    b"**/",
    b"logs/.",
    b".",
    b"",
    b"/etc/passwd",
    b"//server/share",
    b"../outside/*",
    b"logs/../../outside/*",
    b"logs/..",
    b"..foo/*",
    b"\xff*",
    b"[",
    b"[!]*",
    b"top\x00.txt",
    b"**/" * 40 + b"*",
    b"*" * MAX_PATTERN,
)


def main() -> None:
    """Fuzz :func:`check` from the seeds, as the command line asks."""
    import atheris  # type: ignore[import-untyped, unused-ignore]  # pyright: ignore[reportMissingImports]

    # _globstar warns of each file it skips below a symlink; the verdict
    # does not depend on it.
    logging.getLogger("lftools_uv.deploy").setLevel(logging.ERROR)
    fuzz(atheris, check, SEEDS)


if __name__ == "__main__":
    main()
