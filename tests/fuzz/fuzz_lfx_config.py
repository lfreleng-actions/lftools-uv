# SPDX-License-Identifier: EPL-1.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Fuzz the LFX base URL and token checks in ``lftools_uv.api.endpoints.lfx.config``.

The contracts checked, in the module's own words:

- ``validate_base_url``: "Return ``url`` without a trailing slash,
  refusing anything but https." It raises ``LfxConfigError`` when "the
  URL cannot be parsed, has a malformed port, is not an ``https`` URL
  with a host, or carries a query or fragment", and "the message names
  ``source`` but never the URL". Userinfo (``https://user:pw@host``) is
  none of those, so it is accepted; the docstring refuses nothing else.
- ``check_token_chars``: "A bearer token is printable ASCII without
  spaces", refused otherwise with a message that "never carries it".
- ``check_token_expiry``: "Refuse a JWT whose ``exp`` claim lies in the
  past", and ``_jwt_expiry``: "Anything that is not a JWT with a numeric
  ``exp`` yields ``None``", which the check accepts. ``errors.py``: "No
  message built here carries the bearer token". A ``NaN`` or ``Infinity``
  ``exp`` does not lie in the past, so it is accepted; ``-Infinity`` is
  refused.

The clock is fixed: every expiry check passes ``NOW``.

The first input byte picks the check; the rest is its input. Run from the
repository root::

    python tests/fuzz/fuzz_lfx_config.py [libFuzzer options] [corpus dir | input file ...]
"""

from __future__ import annotations

import base64
import json
import struct
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lftools_uv.api.endpoints.lfx.config import (  # noqa: E402
    check_token_chars,
    check_token_expiry,
    validate_base_url,
)
from lftools_uv.api.endpoints.lfx.errors import LfxConfigError  # noqa: E402
from tests.fuzz._harness import ContractViolation, fuzz, require, text_of  # noqa: E402

NOW = 1_750_000_000
SOURCE = "LFX_API_URL"
#: The ``int`` digits Python converts to text by default stop at 4300.
MAX_EXP_BYTES = 1700

Outcome = str | None | LfxConfigError


def _outcome_of_url(url: str) -> Outcome:
    """Return what ``validate_base_url`` gives for *url*, or the error it documents."""
    try:
        return validate_base_url(url, SOURCE)
    except LfxConfigError as exc:
        return exc


def _outcome_of_chars(token: str) -> Outcome:
    """Return ``None`` if ``check_token_chars`` accepts *token*, or the error it documents."""
    try:
        check_token_chars(token)
    except LfxConfigError as exc:
        return exc
    return None


def _outcome_of_expiry(token: str) -> Outcome:
    """Return ``None`` if ``check_token_expiry`` accepts *token* at ``NOW``, or the error it documents."""
    try:
        check_token_expiry(token, NOW)
    except LfxConfigError as exc:
        return exc
    return None


def _url_refusals() -> frozenset[str]:
    """Return the messages a refused URL may carry: those of three fixed refusals.

    Each is built from ``SOURCE`` alone, so a fuzzed refusal carrying any
    other message names something besides the source.
    """
    messages = set()
    for url in ("https://h:port", "http://h", "https://h?q"):
        outcome = _outcome_of_url(url)
        require(isinstance(outcome, LfxConfigError), f"reference URL {url!r} was not refused")
        messages.add(str(outcome))
    return frozenset(messages)


URL_REFUSALS = _url_refusals()
CHARS_REFUSAL = str(_outcome_of_chars(" "))


def _must_refuse_url(url: str) -> bool:
    """Return whether the docstring refuses *url*: unparsable, not https with a host, or with ``?`` or ``#``."""
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        _ = parts.port
    except ValueError:
        return True
    return parts.scheme.lower() != "https" or not hostname or "?" in url or "#" in url


def verify_base_url(url: str, outcome: Outcome) -> None:
    """Raise unless *outcome* is what ``validate_base_url`` documents for *url*."""
    if isinstance(outcome, LfxConfigError):
        require(_must_refuse_url(url), f"{url!r} was refused, but the docstring accepts it")
        require(str(outcome) in URL_REFUSALS, f"refusing {url!r} gave a message not built from source alone")
        return
    if not isinstance(outcome, str):
        raise ContractViolation(f"{url!r} gave {outcome!r}, neither a URL nor LfxConfigError")
    require(not _must_refuse_url(url), f"{url!r} was accepted, but the docstring refuses it")
    stripped = url[len(outcome) :]
    require(url.startswith(outcome) and stripped == "/" * len(stripped), f"{outcome!r} is not {url!r} unslashed")
    require(not outcome.endswith("/"), f"{outcome!r} keeps a trailing slash")
    require(not _must_refuse_url(outcome), f"accepted {url!r} became {outcome!r}, which must be refused")


def verify_token_chars(token: str, outcome: Outcome) -> None:
    """Raise unless ``check_token_chars`` refused *token* exactly when it is not printable ASCII without spaces."""
    sendable = token.isascii() and token.isprintable() and " " not in token
    if sendable:
        require(outcome is None, f"{token!r} is printable ASCII without spaces, but was refused")
        return
    require(isinstance(outcome, LfxConfigError), f"{token!r} cannot be sent, but was accepted")
    require(str(outcome) == CHARS_REFUSAL, "the refusal message depends on the token")


def verify_expiry_message(token: str, outcome: Outcome) -> None:
    """Raise unless a refusal of *token* is as documented: a JWT, and a message without it.

    The message must equal the one for the same payload under another
    header and signature, so only the claims can shape it.
    """
    if outcome is None:
        return
    require(isinstance(outcome, LfxConfigError), f"{token!r} gave {outcome!r}, neither None nor LfxConfigError")
    segments = token.split(".")
    require(len(segments) == 3, f"{token!r} is no JWT, but was refused")
    require(token not in str(outcome), "the refusal message carries the token")
    reference = _outcome_of_expiry(f"x.{segments[1]}.y")
    require(str(reference) == str(outcome), "the refusal message depends on the JWT header or signature")


def verify_planted_expiry(exp: object, token: str, outcome: Outcome) -> None:
    """Raise unless a JWT whose only claim is ``exp`` is refused exactly when that lies in the past."""
    if isinstance(exp, int | float) and not isinstance(exp, bool) and exp <= NOW:
        require(isinstance(outcome, LfxConfigError), f"exp {exp!r} lies in the past, but was accepted")
    else:
        require(outcome is None, f"exp {exp!r} does not lie in the past, but was refused")
    verify_expiry_message(token, outcome)


def jwt_with_payload(payload: str) -> str:
    """Return an unsigned JWT carrying *payload* as its claims."""
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8", "surrogatepass")).decode("ascii")
    return f"eyJhbGciOiJub25lIn0.{encoded.rstrip('=')}.c2ln"


def planted_exp(body: bytes) -> object:
    """Return the ``exp`` value *body* plants: an int, float, bool or string, by its first byte."""
    kind, value = (body[0] % 4, body[1 : 1 + MAX_EXP_BYTES]) if body else (0, b"")
    if kind == 0:
        return int.from_bytes(value, "little", signed=True)
    if kind == 1:
        number: float = struct.unpack("<d", value[:8].ljust(8, b"\0"))[0]
        return number
    if kind == 2:
        return bool(value[:1] and value[0] & 1)
    return text_of(value)


def nested_payload(body: bytes) -> str:
    """Return claims nested as deep as *body*'s first two bytes say, holding no numeric ``exp``."""
    depth = int.from_bytes(body[:2], "little")
    nested = "[" * depth + "]" * depth
    return f'{{"exp": {nested}}}' if body[2:3] == b"o" else nested


def _check_planted(body: bytes) -> None:
    """Check a JWT whose claims are ``{"exp": <planted value>}``."""
    exp = planted_exp(body)
    token = jwt_with_payload(json.dumps({"exp": exp}))
    verify_planted_expiry(exp, token, _outcome_of_expiry(token))


def _check_nested(body: bytes) -> None:
    """Check a JWT whose claims nest deeply and carry no numeric ``exp``: it must be accepted."""
    token = jwt_with_payload(nested_payload(body))
    verify_planted_expiry(None, token, _outcome_of_expiry(token))


def check(data: bytes) -> None:
    """Run the check *data*'s first byte picks on the rest of it, and verify the outcome."""
    if not data:
        return
    mode, body = data[0] % 5, data[1:]
    if mode == 0:
        url = text_of(body)
        verify_base_url(url, _outcome_of_url(url))
    elif mode == 1:
        token = text_of(body)
        verify_token_chars(token, _outcome_of_chars(token))
    elif mode == 2:
        token = text_of(body)
        verify_expiry_message(token, _outcome_of_expiry(token))
    elif mode == 3:
        _check_planted(body)
    else:
        _check_nested(body)


SEEDS: tuple[bytes, ...] = (
    b"\x00https://lfx-api.v2.cluster.lfx.dev/",
    b"\x00https://user:pw@lfx.example.org//",
    b"\x00HTTPS://[::1]:443/v2",
    b"\x00http://lfx.example.org",
    b"\x00https://lfx.example.org:99999",
    b"\x00https://lfx.example.org:port",
    b"\x00https://lfx.example.org/?",
    b"\x00https://lfx.example.org#top",
    b"\x00https:///path",
    b"\x00https://\xff\xfe/",
    b"\x00 https://ho\nst/",
    b"\x01abcDEF123-._~+/=!",
    b"\x01token with space",
    b"\x01line\nbreak",
    b"\x01caf\xc3\xa9\xff",
    b"\x01\x7f",
    b"\x01",
    b"\x02eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjF9.c2ln",
    b"\x02eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTl9.c2ln",
    b"\x02a.!!!.c",
    b"\x02not-a-jwt",
    b"\x03\x00" + (1_749_999_999).to_bytes(8, "little"),
    b"\x03\x00" + NOW.to_bytes(8, "little"),
    b"\x03\x00" + (NOW + 1).to_bytes(8, "little"),
    b"\x03\x00" + b"\x01" * MAX_EXP_BYTES,
    b"\x03\x00" + b"\x01" * (MAX_EXP_BYTES - 1) + b"\x80",
    b"\x03\x01" + struct.pack("<d", float("nan")),
    b"\x03\x01" + struct.pack("<d", float("inf")),
    b"\x03\x01" + struct.pack("<d", float("-inf")),
    b"\x03\x01" + struct.pack("<d", 1.5),
    b"\x03\x02\x01",
    b"\x03\x031",
    b"\x04\x05\x00a",
    b"\x04\x10\x27o",
)


def main() -> None:
    """Fuzz :func:`check` from the seeds, as the command line asks."""
    import atheris  # type: ignore[import-untyped, unused-ignore]  # pyright: ignore[reportMissingImports]

    fuzz(atheris, check, SEEDS)


if __name__ == "__main__":
    main()
