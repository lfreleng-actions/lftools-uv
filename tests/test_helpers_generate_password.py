# SPDX-License-Identifier: EPL-1.0
##############################################################################
# Copyright (c) 2026 The Linux Foundation and others.
#
# All rights reserved. This program and the accompanying materials
# are made available under the terms of the Eclipse Public License v1.0
# which accompanies this distribution, and is available at
# http://www.eclipse.org/legal/epl-v10.html
##############################################################################
"""Tests for lftools_uv.helpers.generate_password."""

from __future__ import annotations

import random
import string

import pytest

from lftools_uv import helpers

PUNCTUATION = "!#$%&()*+,-.:;<=>?@[]^_{|}~"
ALL_CHARS = string.ascii_letters + string.digits + PUNCTUATION


def test_generate_password_has_every_category() -> None:
    password = helpers.generate_password()
    assert len(password) == 12
    assert any(c in string.ascii_lowercase for c in password)
    assert any(c in string.ascii_uppercase for c in password)
    assert any(c in string.digits for c in password)
    assert any(c in PUNCTUATION for c in password)


def test_generate_password_uses_only_known_characters() -> None:
    for _ in range(20):
        password = helpers.generate_password()
        assert all(c in ALL_CHARS for c in password)


def test_generate_password_short_length() -> None:
    password = helpers.generate_password(3)
    assert len(password) == 3
    assert all(c in ALL_CHARS for c in password)


def test_generate_password_varies_between_calls() -> None:
    passwords = {helpers.generate_password() for _ in range(20)}
    assert len(passwords) > 1


def test_generate_password_does_not_use_the_random_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """A credential generator must not draw from the Mersenne-Twister PRNG."""

    def _explode(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("generate_password drew from the random module")

    monkeypatch.setattr(random, "choice", _explode)
    monkeypatch.setattr(random, "shuffle", _explode)
    password = helpers.generate_password()
    assert len(password) == 12
