# SPDX-License-Identifier: EPL-1.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Fuzz harnesses, run by hand or by the organisation's central fuzz job.

Each ``fuzz_*.py`` module here is a harness: run it from the repository
root as ``python tests/fuzz/<harness>.py``. ``tests/test_fuzz_harnesses.py``
replays every seed through each harness's check in the normal suite.
"""
