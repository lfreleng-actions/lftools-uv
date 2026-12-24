# SPDX-License-Identifier: EPL-1.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Fuzz the URL and secret redaction that runs before anything is logged or shown.

The contracts checked, in the functions' own words:

- ``lftools_uv.api.endpoints.lfx.config.redact_url``: "Return ``url``
  without what could carry a secret: userinfo, query and fragment. A URL
  that cannot be parsed, such as one with a malformed port, is replaced
  whole."
- ``lftools_uv.api.client._redacted``: "Return *url* without what could
  carry a secret: userinfo, query values and fragment. Query keys stay
  [...]. A URL that cannot be parsed [...] is replaced whole."
- ``lftools_uv.api.endpoints.lfx.client.mask_secrets``: "Return ``text``
  with each of ``secrets``, as written and URL-encoded, replaced", and
  ``_mask_spans``: "Masking the union of all matches [...] leaves no part
  of one behind when two overlap."

For a URL the oracle parses the input with ``urlsplit``, as RFC 3986
reads it, and requires the output to keep exactly the input's scheme,
host, port and path, with no userinfo or fragment, and no query (or, for
``_redacted``, the input's query keys in order, each valued
``REDACTED``). So a secret can only survive where the input's kept parts
already held it. ``user:pw@host`` has no userinfo by that reading: its
scheme is ``user`` and its path ``pw@host``, both kept. Each redactor
must also be idempotent.

For ``mask_secrets`` the oracle builds the whole expected text itself:
every character any form of any secret covers is masked, and each run of
masked characters becomes one marker.

The first input byte picks URL or text. A text input is the text, then
each secret, separated by NUL bytes. Run from the repository root::

    python tests/fuzz/fuzz_redaction.py [libFuzzer options] [corpus dir | input file ...]
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import SplitResult, parse_qsl, quote, quote_plus, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lftools_uv.api.client import _redacted  # noqa: E402
from lftools_uv.api.endpoints.lfx.client import mask_secrets  # noqa: E402
from lftools_uv.api.endpoints.lfx.config import redact_url  # noqa: E402
from tests.fuzz._harness import ContractViolation, fuzz, require, text_of  # noqa: E402

UNPARSABLE = "<a URL that cannot be parsed>"
MARKER = "<redacted>"
QUERY_VALUE = "REDACTED"


def parsed(url: str) -> SplitResult | None:
    """Return *url* split as RFC 3986 reads it, or ``None`` if its host or port cannot be read."""
    try:
        parts = urlsplit(url)
        _ = parts.hostname, parts.port
    except ValueError:
        return None
    return parts


def _query_keys(query: str) -> list[str]:
    """Return the decoded keys of *query*, in order, with blank values kept."""
    return [key for key, _ in parse_qsl(query, keep_blank_values=True)]


def _encodable(text: str) -> bool:
    """Return whether *text* can be encoded as UTF-8, as a URL query must be."""
    return not any("\ud800" <= char <= "\udfff" for char in text)


def verify_redacted(url: str, output: str, keeps_query_keys: bool) -> None:
    """Raise unless *output* is *url* stripped as documented.

    :arg keeps_query_keys: Whether the redactor keeps query keys, as
        ``_redacted`` does, rather than dropping the query.
    """
    parts = parsed(url)
    if parts is None or (keeps_query_keys and not all(_encodable(key) for key in _query_keys(parts.query))):
        require(output == UNPARSABLE, f"{url!r} cannot be shown, but became {output!r}")
        return
    got = parsed(output)
    if got is None:
        raise ContractViolation(f"{url!r} became {output!r}, which cannot be parsed")
    kept = (parts.scheme, parts.hostname, parts.port, parts.path)
    require((got.scheme, got.hostname, got.port, got.path) == kept, f"{url!r} became {output!r}: kept parts changed")
    require(got.username is None and got.password is None, f"{url!r} became {output!r}, which keeps userinfo")
    require(got.fragment == "" and "#" not in output, f"{url!r} became {output!r}, which keeps a fragment")
    if not keeps_query_keys:
        require("?" not in output, f"{url!r} became {output!r}, which keeps a query")
        return
    pairs = parse_qsl(got.query, keep_blank_values=True)
    require(all(value == QUERY_VALUE for _, value in pairs), f"{url!r} became {output!r}, which keeps a query value")
    require([key for key, _ in pairs] == _query_keys(parts.query), f"{url!r} became {output!r}: query keys changed")


def secret_forms(secrets: Sequence[str]) -> set[str]:
    """Return each non-empty secret as written and in every URL-encoded form it has.

    A secret holding a lone surrogate cannot be encoded as UTF-8, so it
    has no URL-encoded form.
    """
    forms: set[str] = set()
    for secret in secrets:
        if not secret:
            continue
        forms.add(secret)
        if _encodable(secret):
            forms |= {quote(secret), quote(secret, safe=""), quote_plus(secret)}
    return forms


def expected_masked(text: str, secrets: Sequence[str]) -> str:
    """Return *text* with every character a secret form covers masked, one marker per masked run."""
    depth = [0] * (len(text) + 1)
    for form in secret_forms(secrets):
        for start in range(len(text) - len(form) + 1):
            if text.startswith(form, start):
                depth[start] += 1
                depth[start + len(form)] -= 1
    pieces: list[str] = []
    covering = 0
    masking = False
    for index, char in enumerate(text):
        covering += depth[index]
        if covering == 0:
            pieces.append(char)
        elif not masking:
            pieces.append(MARKER)
        masking = covering > 0
    return "".join(pieces)


def verify_masked(text: str, secrets: Sequence[str], output: str) -> None:
    """Raise unless *output* is *text* with every form of every secret masked, and nothing else."""
    expected = expected_masked(text, secrets)
    require(output == expected, f"masking {secrets!r} in {text!r} gave {output!r}, not {expected!r}")


def _check_url(url: str) -> None:
    """Check both URL redactors on *url*, and that each is idempotent."""
    redactors: tuple[tuple[Callable[[str], str], bool], ...] = ((redact_url, False), (_redacted, True))
    for redactor, keeps_query_keys in redactors:
        output = redactor(url)
        verify_redacted(url, output, keeps_query_keys)
        require(redactor(output) == output, f"{redactor.__name__} is not idempotent on {url!r}")


def check(data: bytes) -> None:
    """Redact the URL or text *data* holds, and verify the result."""
    if not data:
        return
    body = data[1:]
    if data[0] % 2 == 0:
        _check_url(text_of(body))
        return
    text, *secrets = (text_of(field) for field in body.split(b"\0"))
    verify_masked(text, secrets, mask_secrets(text, secrets))


SEEDS: tuple[bytes, ...] = (
    b"\x00https://user:pa55@gerrit.example.org:8443/a/changes/?q=status:open&n=25#frag",
    b"\x00https://[2001:db8::1]:443/p?token=abc&token=def&flag",
    b"\x00HTTPS://Host.Example.ORG/Path/",
    b"\x00https://h:99999/",
    b"\x00https://h:port/",
    b"\x00https://[::1/",
    b"\x00https://[v1.[]/",
    b"\x00https://u:p@[v1.x]:8443/p?k=v#f",
    b"\x00user:pw@host/path",
    b"\x00//user:pw@host/path?k=v",
    b"\x00https://a:b@c@host/?a+b=%2B&=x&k",
    b"\x00https://h/?%ff=%fe",
    b"\x00https://h/?\xed\xa0\x80=1",
    b"\x00https://h/?\xff=1",
    b"\x00https://\xff/x",
    b"\x00",
    b"\x01error: GET /groups/s3cr%2Ft?x=s3cr/t failed for s3cr/t\x00s3cr/t",
    b"\x01aaaaaaaaaa\x00aaa\x00aa",
    b"\x01abcdef\x00abc\x00cde",
    b"\x01<redacted> keeps the marker\x00red",
    b"\x01pass word pass+word pass%20word\x00pass word",
    b"\x01no secret here\x00",
    b"\x01x \xed\xa0\x80 y \xff z\x00\xed\xa0\x80\x00\xff",
    b"\x01" + b"ab" * 2048 + b"\x00" + b"ab" * 32,
)


def main() -> None:
    """Fuzz :func:`check` from the seeds, as the command line asks."""
    import atheris  # type: ignore[import-untyped, unused-ignore]  # pyright: ignore[reportMissingImports]

    fuzz(atheris, check, SEEDS)


if __name__ == "__main__":
    main()
