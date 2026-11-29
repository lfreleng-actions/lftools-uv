# SPDX-License-Identifier: EPL-1.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Tests for ``lftools-uv lfx committee gerrit-bridge``.

``responses`` answers both the LFX API and Gerrit, so no test reaches a
server. The mocked Gerrit keeps its groups in memory, answers with its
``)]}'`` prefix, and records every write by its raw, still encoded path.
"""

from __future__ import annotations

import configparser
import json
import logging
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, quote_plus, unquote, urlsplit

import pytest
import requests
import responses
from responses import matchers
from typer.testing import CliRunner

from lftools_uv import config as lf_config
from lftools_uv.typer_apps.root import app

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

BASE = "https://lfx.example.org"
TOKEN = "s3cr3t-token-value"  # noqa: S105
PASSWORD = "g3rr1t-pa55word"  # noqa: S105
SLUG = "example"
FQDN = "gerrit.example.org"
ENDPOINT = f"https://{FQDN}/a/"
GROUPS = re.compile(re.escape(ENDPOINT) + r"groups/.*")

#: The fixture below replaces it; a test that reads a real lftools.ini restores it.
REAL_GET_SETTING = lf_config.get_setting

UID_A = "11111111-2222-4333-8444-00000000000a"
UID_B = "11111111-2222-4333-8444-00000000000b"
UID_C = "11111111-2222-4333-8444-00000000000c"
UID_D = "11111111-2222-4333-8444-00000000000d"
UID_E = "11111111-2222-4333-8444-00000000000e"


def committee(uid: str, name: str, sso: str | None, *, enabled: bool = True) -> dict[str, Any]:
    return {"uid": uid, "name": name, "sso_group_name": sso, "sso_group_enabled": enabled}


#: A needs its new group created and included; B is already bridged;
#: C's old group is not on the site; D's names agree; E has no SSO group.
COMMITTEES = [
    committee(UID_A, "alpha-committers", "example-alpha-committers"),
    committee(UID_B, "beta-committers", "example-beta-committers"),
    committee(UID_C, "gamma-committers", "example-gamma-committers"),
    committee(UID_D, "example-delta", "example-delta"),
    committee(UID_E, "epsilon", None, enabled=False),
]


def site_groups() -> dict[str, dict[str, Any]]:
    return {
        "Administrators": {},
        "saml/alpha-committers": {"members": ["alice"]},
        "saml/beta-committers": {"includes": ["saml/example-beta-committers"]},
        "saml/example-beta-committers": {},
        "saml/example-delta": {},
        "saml/lf-releng": {},
        "saml/read-only-project": {},
    }


class FakeGerrit:
    """An in-memory Gerrit that serves the group endpoints the command uses."""

    def __init__(self, groups: dict[str, dict[str, Any]], fail_write: int | None = None) -> None:
        self.groups = groups
        self.fail_write = fail_write
        self.writes: list[tuple[str, str, Any]] = []

    @staticmethod
    def _json(status: int, body: object) -> tuple[int, dict[str, str], str]:
        return status, {"Content-Type": "application/json; charset=utf-8"}, ")]}'\n" + json.dumps(body)

    def _info(self, name: str) -> dict[str, Any]:
        group = self.groups[name]
        info: dict[str, Any] = {"id": f"uuid-{name}", "name": name}
        info["members"] = [{"username": user} for user in group.get("members", [])]
        info["includes"] = [{"id": f"uuid-{sub}", "name": sub} for sub in group.get("includes", [])]
        return info

    def __call__(self, request: requests.PreparedRequest) -> tuple[int, dict[str, str], str]:
        path = urlsplit(request.url or "").path
        raw = path[len(urlsplit(ENDPOINT).path) + len("groups/") :]
        if request.method == "GET":
            return self._json(200, {name: self._info(name) for name in self.groups})
        body = json.loads(request.body) if isinstance(request.body, str | bytes) and request.body else None
        self.writes.append((str(request.method), path, body))
        if self.fail_write is not None and len(self.writes) >= self.fail_write:
            return 500, {"Content-Type": "text/plain"}, f"internal error for {PASSWORD}\n"
        parent, separator, child = raw.partition("/groups/")
        if separator:
            includes = self.groups[unquote(parent)].setdefault("includes", [])
            name = unquote(child)
            if name not in includes:
                includes.append(name)
            return self._json(201, {"id": f"uuid-{name}", "name": name})
        name = unquote(raw)
        if name in self.groups:
            return 409, {"Content-Type": "text/plain"}, f"group '{name}' already exists\n"
        self.groups[name] = {}
        return self._json(201, self._info(name))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point LFX at a mocked API, and give lftools.ini a section for the Gerrit site only."""
    monkeypatch.setenv("LFX_TOKEN", TOKEN)
    monkeypatch.setenv("LFX_API_URL", BASE)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("NETRC", raising=False)
    settings = {"username": "admin", "password": PASSWORD, "endpoint": ENDPOINT}

    def get_setting(section: str, option: str) -> str:
        if section != FQDN:
            raise configparser.NoSectionError(section)
        return settings[option]

    monkeypatch.setattr(lf_config, "get_setting", get_setting)
    monkeypatch.setenv("PATH", str(tmp_path))


@pytest.fixture
def rsps() -> Iterator[responses.RequestsMock]:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


def add_lfx(rsps: responses.RequestsMock, committees: list[dict[str, Any]] = COMMITTEES) -> None:
    rsps.get(
        f"{BASE}/query/resources",
        json={"resources": [{"type": "project", "data": {"uid": "p-1", "slug": SLUG}}], "page_token": None},
        match=[matchers.query_param_matcher({"v": "1", "type": "project", "filters": f"slug:{SLUG}"})],
    )
    rsps.get(
        f"{BASE}/query/resources",
        json={"resources": [{"type": "committee", "data": item} for item in committees], "page_token": None},
        match=[matchers.query_param_matcher({"v": "1", "type": "committee", "tags": f"project_slug:{SLUG}"})],
    )


def add_gerrit(rsps: responses.RequestsMock, gerrit: FakeGerrit) -> FakeGerrit:
    for method in (responses.GET, responses.PUT, responses.POST, responses.DELETE):
        rsps.add_callback(method, GROUPS, callback=gerrit)
    return gerrit


def run(*args: str) -> tuple[int, str, str]:
    result = CliRunner().invoke(app, ["lfx", "committee", "gerrit-bridge", "--project", SLUG, FQDN, *args])
    return result.exit_code, result.stdout, result.stderr


def gerrit_calls(rsps: responses.RequestsMock) -> list[str]:
    return [str(call.request.url) for call in rsps.calls if str(call.request.url).startswith(ENDPOINT)]


pytestmark = pytest.mark.xfail(strict=True, reason="lfx committee gerrit-bridge not implemented yet")


DRY_RUN_LINES = [
    "create  saml/example-alpha-committers",
    "include saml/example-alpha-committers in saml/alpha-committers",
    "ok      saml/example-beta-committers in saml/beta-committers",
    "ok      saml/example-delta",
    f"missing saml/gamma-committers (committee {UID_C})",
    "unnamed saml/lf-releng",
    "unnamed saml/read-only-project",
]


def test_dry_run_plans_and_writes_nothing(rsps: responses.RequestsMock) -> None:
    """A dry run prints the plan, one line per change, and sends only the read."""
    add_lfx(rsps)
    gerrit = add_gerrit(rsps, FakeGerrit(site_groups()))

    code, out, err = run()

    assert code == 0, err
    assert out.splitlines() == DRY_RUN_LINES
    assert gerrit.writes == []
    assert all(call.request.method == "GET" for call in rsps.calls)
    assert "--apply" in err


def test_apply_creates_and_includes_then_second_run_writes_nothing(rsps: responses.RequestsMock) -> None:
    """--apply creates the new group and includes it; a second --apply changes nothing."""
    add_lfx(rsps)
    gerrit = add_gerrit(rsps, FakeGerrit(site_groups()))

    code, out, err = run("--apply")

    assert code == 0, err
    assert out.splitlines() == DRY_RUN_LINES
    assert [(method, path) for method, path, _ in gerrit.writes] == [
        ("PUT", "/a/groups/saml%2Fexample-alpha-committers"),
        ("PUT", "/a/groups/saml%2Falpha-committers/groups/saml%2Fexample-alpha-committers"),
    ]
    created = gerrit.writes[0][2]
    assert created["visible_to_all"] is False
    assert created["owner_id"] == "Administrators"
    assert "owner" not in created
    assert UID_A in created["description"]
    assert "saml/alpha-committers" in created["description"]

    gerrit.writes.clear()
    code, out, err = run("--apply")

    assert code == 0, err
    assert gerrit.writes == []
    assert out.splitlines()[0] == "ok      saml/example-alpha-committers in saml/alpha-committers"
    assert not [line for line in out.splitlines() if line.startswith(("create", "include"))]


def test_existing_group_with_members_or_other_parent_is_reported_and_included(
    rsps: responses.RequestsMock,
) -> None:
    """A new group that has members, or another parent, is reported and still included."""
    groups = site_groups()
    groups["saml/example-alpha-committers"] = {"members": ["bob"]}
    groups["saml/lf-releng"] = {"includes": ["saml/example-alpha-committers"]}
    add_lfx(rsps)
    gerrit = add_gerrit(rsps, FakeGerrit(groups))

    code, out, err = run("--apply")

    assert code == 0, err
    assert out.splitlines()[0] == "include saml/example-alpha-committers in saml/alpha-committers"
    assert "saml/example-alpha-committers already has 1 direct member" in err
    assert "saml/example-alpha-committers is already included in saml/lf-releng" in err
    assert [method for method, _, _ in gerrit.writes] == ["PUT"]
    assert "saml/lf-releng" in groups and groups["saml/lf-releng"]["includes"] == ["saml/example-alpha-committers"]


def test_existing_group_with_subgroups_is_reported_in_the_dry_run(rsps: responses.RequestsMock) -> None:
    """A new group that already includes a group is reported, since old would grant its members too."""
    groups = site_groups()
    groups["saml/example-alpha-committers"] = {"includes": ["saml/unrelated"]}
    groups["saml/unrelated"] = {"members": ["mallory"]}
    add_lfx(rsps)
    gerrit = add_gerrit(rsps, FakeGerrit(groups))

    code, out, err = run()

    assert code == 0, err
    assert out.splitlines()[0] == "include saml/example-alpha-committers in saml/alpha-committers"
    assert (
        "Warning: saml/example-alpha-committers already includes saml/unrelated,"
        " whose members would gain the rights of saml/alpha-committers"
    ) in err
    assert gerrit.writes == []


def test_json_prints_the_plan(rsps: responses.RequestsMock) -> None:
    """--json prints one object per line of the text plan."""
    add_lfx(rsps)
    add_gerrit(rsps, FakeGerrit(site_groups()))

    code, out, err = run("--json")

    assert code == 0, err
    entries = json.loads(out)
    assert [(entry["action"], entry["group"]) for entry in entries] == [
        ("create", "saml/example-alpha-committers"),
        ("include", "saml/example-alpha-committers"),
        ("ok", "saml/example-beta-committers"),
        ("ok", "saml/example-delta"),
        ("missing", "saml/gamma-committers"),
        ("unnamed", "saml/lf-releng"),
        ("unnamed", "saml/read-only-project"),
    ]
    assert entries[1]["include_in"] == "saml/alpha-committers"
    assert entries[0]["committee_uid"] == UID_A
    assert not any(entry["applied"] for entry in entries)


def test_gerrit_failure_part_way_exits_1_after_reporting_what_was_done(rsps: responses.RequestsMock) -> None:
    """A Gerrit write that fails stops the run with exit 1; nothing done is undone."""
    add_lfx(
        rsps,
        [
            committee(UID_A, "alpha-committers", "example-alpha-committers"),
            committee(UID_B, "beta-committers", "example-beta-new"),
        ],
    )
    groups = site_groups()
    gerrit = add_gerrit(rsps, FakeGerrit(groups, fail_write=3))

    code, out, err = run("--apply")

    assert code == 1
    assert out.splitlines() == [
        "create  saml/example-alpha-committers",
        "include saml/example-alpha-committers in saml/alpha-committers",
    ]
    assert "saml/example-beta-new" in err
    assert len(gerrit.writes) == 3
    assert all(method == "PUT" for method, _, _ in gerrit.writes)
    assert PASSWORD not in out + err
    assert TOKEN not in out + err


def test_include_failure_after_create_reports_the_created_group(rsps: responses.RequestsMock) -> None:
    """A failed include still prints the create made just before it, and exits 1."""
    add_lfx(rsps, [committee(UID_A, "alpha-committers", "example-alpha-committers")])
    groups = site_groups()
    gerrit = add_gerrit(rsps, FakeGerrit(groups, fail_write=2))

    code, out, err = run("--apply")

    assert code == 1
    assert out.splitlines() == ["create  saml/example-alpha-committers"]
    assert "saml/example-alpha-committers" in groups
    assert len(gerrit.writes) == 2
    assert "Error:" in err


def test_json_redacts_the_gerrit_password(rsps: responses.RequestsMock) -> None:
    """--json replaces the Gerrit password in every field, after a failure too."""
    add_lfx(rsps, [committee(UID_A, f"alpha-{PASSWORD}", "example-alpha")])
    groups: dict[str, dict[str, Any]] = {f"saml/alpha-{PASSWORD}": {}, f"saml/{PASSWORD}": {}}
    add_gerrit(rsps, FakeGerrit(groups, fail_write=2))

    code, out, err = run("--json")

    assert code == 0, err
    assert PASSWORD not in out + err
    assert {entry["group"] for entry in json.loads(out)} >= {"saml/<redacted>"}

    code, out, err = run("--json", "--apply")

    assert code == 1
    assert PASSWORD not in out + err
    assert json.loads(out)[0]["committee_name"] == "alpha-<redacted>"


def test_json_redacts_a_password_spelt_as_a_json_scalar(
    rsps: responses.RequestsMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--json hides a password such as ``false`` in booleans and nulls too, not only in strings."""
    settings = {"username": "admin", "password": "false", "endpoint": ENDPOINT}

    def get_setting(section: str, option: str) -> str:
        if section != FQDN:
            raise configparser.NoSectionError(section)
        return settings[option]

    monkeypatch.setattr(lf_config, "get_setting", get_setting)
    add_lfx(rsps)
    add_gerrit(rsps, FakeGerrit(site_groups()))

    code, out, err = run("--json")

    assert code == 0, err
    assert "false" not in out + err
    entries = json.loads(out)
    assert {entry["applied"] for entry in entries} == {"<redacted>"}
    assert entries[0]["include_in"] is None


def test_unknown_project_exits_1(rsps: responses.RequestsMock) -> None:
    """A project slug no LFX project has exits 1, not the 3 kept for no SSO committee."""
    rsps.get(f"{BASE}/query/resources", json={"resources": [], "page_token": None})
    add_gerrit(rsps, FakeGerrit(site_groups()))

    code, out, err = run()

    assert code == 1
    assert out == ""
    assert SLUG in err
    assert gerrit_calls(rsps) == []


def test_lfx_failure_exits_1_without_touching_gerrit(rsps: responses.RequestsMock) -> None:
    """An LFX error exits 1 and sends nothing to Gerrit."""
    rsps.get(f"{BASE}/query/resources", status=500, json={"message": "boom"})
    add_gerrit(rsps, FakeGerrit(site_groups()))

    code, out, err = run("--apply")

    assert code == 1
    assert out == ""
    assert gerrit_calls(rsps) == []
    assert TOKEN not in err


def test_no_sso_committee_exits_3(rsps: responses.RequestsMock) -> None:
    """A project with no committee that has an SSO group exits 3 before reading Gerrit."""
    add_lfx(rsps, [committee(UID_E, "epsilon", None, enabled=False)])
    add_gerrit(rsps, FakeGerrit(site_groups()))

    code, _, err = run()

    assert code == 3
    assert gerrit_calls(rsps) == []
    assert SLUG in err


def test_gerrit_read_failure_exits_1(rsps: responses.RequestsMock, caplog: pytest.LogCaptureFixture) -> None:
    """A Gerrit that refuses the group list exits 1 without leaking the password, in logs too."""
    add_lfx(rsps)
    rsps.get(GROUPS, status=401, body=f"Unauthorized {PASSWORD}", content_type="text/plain")

    with caplog.at_level("DEBUG"):
        code, out, err = run()

    assert code == 1
    assert out == ""
    assert "Error:" in err
    assert PASSWORD not in out + err
    assert PASSWORD not in caplog.text


def test_gerrit_write_failure_logs_no_response_body(
    rsps: responses.RequestsMock, caplog: pytest.LogCaptureFixture
) -> None:
    """A refused write, whose body echoes the password, is not logged."""
    add_lfx(rsps)
    add_gerrit(rsps, FakeGerrit(site_groups(), fail_write=1))

    with caplog.at_level("DEBUG"):
        code, out, err = run("--apply")

    assert code == 1
    assert PASSWORD not in out + err
    assert PASSWORD not in caplog.text


def test_missing_gerrit_credentials_exit_1(rsps: responses.RequestsMock) -> None:
    """A site lftools.ini has no section for exits 1 before any request."""
    result = CliRunner().invoke(app, ["lfx", "committee", "gerrit-bridge", "--project", SLUG, "other.example.org"])

    assert result.exit_code == 1
    assert "other.example.org" in result.stderr
    assert len(rsps.calls) == 0


@pytest.mark.parametrize(
    ("text", "error_type"),
    [
        (f"[{FQDN}]\nusername = admin\npassword {PASSWORD}\n", configparser.ParsingError),
        (f"password = {PASSWORD}\n[{FQDN}]\n", configparser.MissingSectionHeaderError),
    ],
    ids=["broken-line", "no-section-header"],
)
def test_unparsable_lftools_ini_does_not_print_the_password(
    rsps: responses.RequestsMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    text: str,
    error_type: type[configparser.ParsingError],
) -> None:
    """A real lftools.ini that cannot be parsed fails, from the root callback on, without its lines."""
    ini = tmp_path / "lftools.ini"
    ini.write_text(text)
    monkeypatch.setattr(lf_config, "LFTOOLS_CONFIG_FILE", str(ini))
    monkeypatch.setattr(lf_config, "get_setting", REAL_GET_SETTING)

    with caplog.at_level("DEBUG"):
        result = CliRunner().invoke(app, ["--debug", "lfx", "committee", "gerrit-bridge", "--project", SLUG, FQDN])

    assert result.exit_code == 1
    assert type(result.exception) is error_type
    assert PASSWORD not in str(result.exception)
    assert PASSWORD not in result.stdout + result.stderr + caplog.text
    assert len(rsps.calls) == 0


def test_lfx_failure_does_not_print_the_gerrit_password(rsps: responses.RequestsMock) -> None:
    """An LFX error message that holds the Gerrit password is printed with it redacted."""
    rsps.get(f"{BASE}/query/resources", status=500, json={"message": f"no access for {PASSWORD}"})

    code, out, err = run("--json")

    assert code == 1
    assert "no access for <redacted>" in err
    assert PASSWORD not in out + err


def test_unknown_project_slug_does_not_print_a_backslash_password(
    rsps: responses.RequestsMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slug is scrubbed before the error quotes it, so repr() cannot double a backslash in the password."""
    password = "ab\\cd"  # noqa: S105
    settings = {"username": "admin", "password": password, "endpoint": ENDPOINT}

    def get_setting(section: str, option: str) -> str:
        if section != FQDN:
            raise configparser.NoSectionError(section)
        return settings[option]

    monkeypatch.setattr(lf_config, "get_setting", get_setting)
    rsps.get(f"{BASE}/query/resources", json={"resources": [], "page_token": None})

    result = CliRunner().invoke(app, ["lfx", "committee", "gerrit-bridge", "--project", f"x-{password}", FQDN])

    assert result.exit_code == 1
    assert "'x-<redacted>'" in result.stderr
    for form in (password, repr(password)[1:-1], quote(password, safe="")):
        assert form not in result.stdout + result.stderr


def test_gerrit_password_not_in_request_log(rsps: responses.RequestsMock, caplog: pytest.LogCaptureFixture) -> None:
    """urllib3's request log hides the Gerrit password a group name puts in a write path."""
    add_lfx(rsps, [committee(UID_A, f"alpha-{PASSWORD}", f"example-{PASSWORD}")])
    add_gerrit(rsps, FakeGerrit({f"saml/alpha-{PASSWORD}": {}}))

    with caplog.at_level("DEBUG"):
        code, _, err = run("--apply")
        # responses replaces urllib3, so emit the record its pool logs per request.
        logging.getLogger("urllib3.connectionpool").debug(
            '%s://%s:%s "%s %s %s" %s %s',
            "https",
            FQDN,
            443,
            "PUT",
            f"/a/groups/saml%2Fexample-{PASSWORD}",
            "HTTP/1.1",
            201,
            2,
        )

    assert code == 0, err
    assert '"PUT /a/groups/saml%2Fexample-<redacted> HTTP/1.1"' in caplog.text
    assert PASSWORD not in caplog.text


def test_refused_redirect_does_not_print_the_encoded_password(
    rsps: responses.RequestsMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused redirect's error quotes the write path; the password in it is hidden URL-encoded too."""
    password = "p@ss/word+"  # noqa: S105
    settings = {"username": "admin", "password": password, "endpoint": ENDPOINT}

    def get_setting(section: str, option: str) -> str:
        if section != FQDN:
            raise configparser.NoSectionError(section)
        return settings[option]

    monkeypatch.setattr(lf_config, "get_setting", get_setting)
    add_lfx(rsps, [committee(UID_A, "alpha-committers", f"example-{password}")])
    rsps.add_callback(responses.GET, GROUPS, callback=FakeGerrit({"saml/alpha-committers": {}}))
    rsps.put(GROUPS, status=302, headers={"Location": f"https://{FQDN}/login/"})

    code, out, err = run("--apply")

    assert code == 1
    assert "redirected" in err
    assert "saml%2Fexample-<redacted>" in err
    for form in (password, quote(password), quote(password, safe=""), quote_plus(password)):
        assert form not in out + err


def test_group_names_are_url_encoded(rsps: responses.RequestsMock) -> None:
    """Every Gerrit write encodes the whole group name, slash and space included."""
    add_lfx(rsps, [committee(UID_A, "odd name/x", "example-odd name#1")])
    groups: dict[str, dict[str, Any]] = {"saml/odd name/x": {}}
    gerrit = add_gerrit(rsps, FakeGerrit(groups))

    code, _, err = run("--apply")

    assert code == 0, err
    assert [path for _, path, _ in gerrit.writes] == [
        "/a/groups/saml%2Fexample-odd%20name%231",
        "/a/groups/saml%2Fodd%20name%2Fx/groups/saml%2Fexample-odd%20name%231",
    ]
    assert groups["saml/odd name/x"]["includes"] == ["saml/example-odd name#1"]
