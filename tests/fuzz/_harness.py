# SPDX-License-Identifier: EPL-1.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""What every fuzz harness here shares: the command line, the seeds and the verdict.

A harness module imports the fuzzing engine itself, inside its own
``main``, and hands it to :func:`fuzz`. This module never imports it, so
it and the checks it serves load wherever the test suite runs.
"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType


class ContractViolation(AssertionError):
    """The code under test broke the contract a harness checks.

    Raised explicitly rather than through ``assert``, so ``python -O``
    cannot strip the oracle.
    """


def require(condition: bool, message: str) -> None:
    """Raise :class:`ContractViolation` with *message* unless *condition* holds."""
    if not condition:
        raise ContractViolation(message)


def text_of(data: bytes) -> str:
    """Return *data* as text, the way Python decodes a POSIX argument or variable.

    Bytes that are not UTF-8 become lone surrogates (``\\udc80`` to
    ``\\udcff``), so lone surrogates reach the code under test.
    """
    return data.decode("utf-8", "surrogateescape")


def _write_seeds(seeds: Sequence[bytes]) -> str:
    """Return a new temporary directory holding one file per seed."""
    directory = tempfile.mkdtemp(prefix="lftools-uv-fuzz-seeds-")
    for index, seed in enumerate(seeds):
        Path(directory, f"seed-{index:03d}").write_bytes(seed)
    return directory


def fuzz_arguments(argv: Sequence[str], seeds: Sequence[bytes]) -> list[str]:
    """Return *argv* with a seed directory appended, unless an argument names a file.

    libFuzzer writes the inputs it keeps to the first directory it is
    given, so the seeds go to a temporary directory, never the checkout.
    """
    arguments = list(argv)
    if any(os.path.isfile(argument) for argument in arguments[1:] if not argument.startswith("-")):
        return arguments
    return [*arguments, _write_seeds(seeds)]


def fuzz(engine: ModuleType, check: Callable[[bytes], None], seeds: Sequence[bytes]) -> None:
    """Fuzz *check* with *engine*, starting from *seeds*, as the command line asks."""
    engine.instrument_all()
    engine.Setup(fuzz_arguments(sys.argv, seeds), check)
    engine.Fuzz()
