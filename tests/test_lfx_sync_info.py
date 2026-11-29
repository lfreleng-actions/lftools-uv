# SPDX-License-Identifier: EPL-1.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Tests for ``lftools-uv lfx committee sync-info``.

``responses`` answers every request, so no test reaches a server. The
committee is named by an LDAP-style name, as the INFO.yaml automation
names it, and found by the name step of the committee lookup.
"""

from __future__ import annotations

import configparser
import json
import os
import uuid
from typing import TYPE_CHECKING

import pytest
import requests
import responses
import yaml
from responses import matchers
from typer.testing import CliRunner

from lftools_uv.api.endpoints.lfx import config as lfx_config
from lftools_uv.typer_apps.root import app

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

BASE = "https://lfx.example.org"
TOKEN = "s3cr3t-token-value"  # noqa: S105
UID = "11111111-2222-4333-8444-555555555555"
LDAP_NAME = "example-sc-gerrit-foo-committers"
MEMBERS_URL = f"{BASE}/committees/{UID}/members"
V1 = matchers.query_param_matcher({"v": "1"})

pytestmark = pytest.mark.xfail(strict=True, reason="lfx committee sync-info is not implemented yet")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the client at a mocked API with a token, and hide lftools.ini."""
    monkeypatch.setenv("LFX_TOKEN", TOKEN)
    monkeypatch.setenv("LFX_API_URL", BASE)

    def no_section(section: str, option: str) -> str:
        raise configparser.NoSectionError(section)

    monkeypatch.setattr(lfx_config.lf_config, "get_setting", no_section)
    monkeypatch.setenv("PATH", str(tmp_path))


@pytest.fixture
def rsps() -> Iterator[responses.RequestsMock]:
    """Mock the API without failing teardown on a request the test expects not to send."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


def member_uid(email: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, email.casefold()))


def member(username: str, email: str) -> dict[str, object]:
    return {"uid": member_uid(email), "committee_uid": UID, "username": username, "email": email}


def committer(lfid: str, email: str, name: str = "Some One", company: str = "Example Corp") -> dict[str, str]:
    return {"id": lfid, "email": email, "name": name, "company": company}


def info_file(tmp_path: Path, committers: list[dict[str, str]]) -> str:
    path = tmp_path / "INFO.yaml"
    path.write_text(yaml.safe_dump({"project": "example", "committers": committers}), encoding="utf-8")
    return str(path)


def add_committee(rsps: responses.RequestsMock, members: list[dict[str, object]]) -> None:
    """Answer the committee lookup by name and the member list."""
    for params in ({"tags": f"sso_group_name:{LDAP_NAME}"}, {"name": LDAP_NAME}):
        data = [{"uid": UID, "name": LDAP_NAME, "sso_group_name": f"example-{LDAP_NAME}"}]
        found = data if "name" in params else []
        rsps.get(
            f"{BASE}/query/resources",
            json={
                "resources": [{"type": "committee", "id": f"committee:{UID}", "data": item} for item in found],
                "page_token": None,
            },
            match=[matchers.query_param_matcher({"v": "1", "type": "committee", **params})],
        )
    rsps.get(MEMBERS_URL, json=members, match=[V1])


def add_final(rsps: responses.RequestsMock, members: list[dict[str, object]]) -> None:
    """Answer the member list read again after the sync, once the first read has been answered."""
    rsps.get(MEMBERS_URL, json=members, match=[V1])


def add_post(rsps: responses.RequestsMock, email: str, status: int = 201, username: str | None = None) -> None:
    body: object = member(username, email) if username is not None else {"message": "already a member"}
    rsps.post(
        MEMBERS_URL,
        status=status,
        json=body,
        match=[V1, matchers.json_params_matcher({"email": email}, strict_match=False)],
    )


def add_delete(rsps: responses.RequestsMock, item: dict[str, object], status: int = 204) -> None:
    url = f"{MEMBERS_URL}/{item['uid']}"
    rsps.get(url, json=item, headers={"ETag": "7"}, match=[V1])
    rsps.delete(url, status=status, json={"message": "access denied"} if status >= 400 else None, match=[V1])


def by_method(rsps: responses.RequestsMock, method: str) -> list[responses.Call]:
    return [call for call in rsps.calls if call.request.method == method]


def json_body(call: responses.Call) -> object:
    body = call.request.body
    assert isinstance(body, bytes | str)
    return json.loads(body)


def deleted(rsps: responses.RequestsMock) -> list[str]:
    return [(call.request.url or "").split("?")[0].rsplit("/", 1)[-1] for call in by_method(rsps, "DELETE")]


def run(*args: str) -> tuple[int, str, str]:
    result = CliRunner().invoke(app, ["lfx", "committee", "sync-info", *args])
    return result.exit_code, result.stdout, result.stderr


JDOE = member("jdoe", "jdoe@example.org")
ZED = member("", "zed@example.org")
MALLORY = member("mallory", "shared@example.org")
OLDUSER = member("olduser", "old@example.org")
RELENG = member("lfservices_releng", "releng@example.org")

EVERY_OUTCOME = [
    committer("jdoe", "jdoe@example.org"),
    committer("newbie", "newbie@example.org"),
    committer("zed", "zed@example.org"),
    committer("carol", "shared@example.org"),
]
EVERY_MEMBER = [JDOE, ZED, MALLORY, OLDUSER, RELENG]


@pytest.mark.parametrize("json_output", [False, True])
def test_noop_prints_plan_and_sends_no_write(rsps: responses.RequestsMock, tmp_path: Path, json_output: bool) -> None:
    add_committee(rsps, EVERY_MEMBER)
    extra = ["--json"] if json_output else []

    code, out, err = run(info_file(tmp_path, EVERY_OUTCOME), LDAP_NAME, "--noop", *extra)

    assert code == 0, err
    expected = [
        ("add", "newbie"),
        ("pending", "zed"),
        ("conflict", "carol"),
        ("remove", "mallory"),
        ("remove", "olduser"),
    ]
    if json_output:
        assert json.loads(out) == [{"action": action, "name": name} for action, name in expected]
    else:
        assert out.splitlines() == [f"{action} {name}" for action, name in expected]
    assert [call.request.method for call in rsps.calls] == ["GET", "GET", "GET"]
    assert "@" not in out + err


def test_apply_every_outcome(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    add_committee(rsps, EVERY_MEMBER)
    add_post(rsps, "newbie@example.org", username="newbie")
    add_delete(rsps, MALLORY)
    add_delete(rsps, OLDUSER)

    code, out, err = run(info_file(tmp_path, EVERY_OUTCOME), LDAP_NAME)

    assert code == 1
    lines = out.splitlines()
    assert lines[:3] == ["added newbie", "pending zed", lines[2]]
    assert lines[2].startswith("failed carol: the address belongs to LFID 'mallory'")
    assert lines[3:] == ["removed mallory", "removed olduser"]
    (post,) = by_method(rsps, "POST")
    assert json_body(post) == {
        "email": "newbie@example.org",
        "first_name": "Some",
        "last_name": "One",
        "organization": {"name": "Example Corp"},
    }
    assert deleted(rsps) == [MALLORY["uid"], OLDUSER["uid"]]
    assert "@" not in out + err


def test_apply_json(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    add_committee(rsps, [JDOE, OLDUSER])
    add_delete(rsps, OLDUSER)
    add_final(rsps, [JDOE])

    code, out, err = run(info_file(tmp_path, [committer("jdoe", "jdoe@example.org")]), LDAP_NAME, "--json")

    assert code == 0, err
    assert json.loads(out) == [{"action": "removed", "name": "olduser"}]


@pytest.mark.parametrize("notify", [False, True])
def test_addition_sends_info_fields_and_verifies(rsps: responses.RequestsMock, tmp_path: Path, notify: bool) -> None:
    add_committee(rsps, [JDOE, RELENG])
    add_post(rsps, "mary@example.org", username="MAry")
    add_post(rsps, "solo@example.org", username="solo")
    add_final(rsps, [JDOE, RELENG, member("MAry", "mary@example.org"), member("solo", "solo@example.org")])
    committers = [
        committer("jdoe", "jdoe@example.org"),
        committer("mary", "mary@example.org", "Mary Ann Smith", "Example Corp"),
        committer("solo", "solo@example.org", "Solo", ""),
    ]
    extra = ["--notify"] if notify else []

    code, out, err = run(info_file(tmp_path, committers), LDAP_NAME, *extra)

    assert code == 0, err
    assert out.splitlines() == ["added mary", "added solo"]
    first, second = by_method(rsps, "POST")
    assert json_body(first) == {
        "email": "mary@example.org",
        "first_name": "Mary",
        "last_name": "Ann Smith",
        "organization": {"name": "Example Corp"},
    }
    assert json_body(second) == {"email": "solo@example.org", "first_name": "Solo"}
    for call in (first, second):
        assert ("X-Skip-Notification" in call.request.headers) is not notify
    assert not by_method(rsps, "DELETE")


def test_name_split_on_any_whitespace(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    add_committee(rsps, [])
    add_post(rsps, "mary@example.org", username="mary")
    add_final(rsps, [member("mary", "mary@example.org")])
    committers = [committer("mary", "mary@example.org", "Mary\tAnn\nSmith", "")]

    code, _, err = run(info_file(tmp_path, committers), LDAP_NAME)

    assert code == 0, err
    (post,) = by_method(rsps, "POST")
    assert json_body(post) == {"email": "mary@example.org", "first_name": "Mary", "last_name": "Ann\nSmith"}


@pytest.mark.parametrize(
    ("final", "expected"),
    [([], "failed jdoe: not a member after the sync"), ([JDOE, OLDUSER], "failed olduser: a member after the sync")],
)
def test_concurrent_change_found_by_reread(
    rsps: responses.RequestsMock, tmp_path: Path, final: list[dict[str, object]], expected: str
) -> None:
    add_committee(rsps, [JDOE])
    add_final(rsps, final)

    code, out, err = run(info_file(tmp_path, [committer("jdoe", "jdoe@example.org")]), LDAP_NAME)

    assert code == 1
    (line,) = out.splitlines()
    assert line.startswith(expected)
    assert [call.request.method for call in rsps.calls] == ["GET", "GET", "GET", "GET"]
    assert "@" not in out + err


@pytest.mark.parametrize(
    ("resolved", "expected"),
    [("jsmith", "the address belongs to LFID 'jsmith'"), ("", "no LF account owns the address")],
)
def test_addition_under_other_lfid_removed_again(
    rsps: responses.RequestsMock, tmp_path: Path, resolved: str, expected: str
) -> None:
    added = member(resolved, "newbie@example.org")
    add_committee(rsps, [])
    add_post(rsps, "newbie@example.org", username=resolved)
    add_delete(rsps, added)

    code, out, err = run(info_file(tmp_path, [committer("newbie", "newbie@example.org")]), LDAP_NAME)

    assert code == 1
    (line,) = out.splitlines()
    assert line.startswith(f"failed newbie: {expected}")
    assert "removed the member again" in line
    assert deleted(rsps) == [added["uid"]]
    assert "@" not in out + err


@pytest.mark.parametrize("on_retry", [False, True])
@pytest.mark.parametrize(("resolved", "guard"), [("jsmith", "no longer has the username"), ("", "has a username now")])
def test_undo_keeps_member_that_gains_the_lfid(
    rsps: responses.RequestsMock, tmp_path: Path, on_retry: bool, resolved: str, guard: str
) -> None:
    added = member(resolved, "newbie@example.org")
    add_committee(rsps, [])
    add_post(rsps, "newbie@example.org", username=resolved)
    url = f"{MEMBERS_URL}/{added['uid']}"
    if on_retry:
        rsps.get(url, json=added, headers={"ETag": "7"}, match=[V1])
        rsps.delete(url, status=409, json={"message": "changed"}, match=[V1])
    # The address now belongs to the committer's account, so the member is correct.
    rsps.get(url, json={**added, "username": "newbie"}, headers={"ETag": "8"}, match=[V1])

    code, out, err = run(info_file(tmp_path, [committer("newbie", "newbie@example.org")]), LDAP_NAME)

    assert code == 1
    (line,) = out.splitlines()
    assert line.startswith("failed newbie: ")
    assert "removing it failed too" in line
    assert guard in line
    assert len(by_method(rsps, "DELETE")) == (1 if on_retry else 0)
    assert "@" not in out + err


@pytest.mark.parametrize("answer", ["created", [], {}, {"message": "created"}, {"uid": " ", "username": "newbie"}])
@pytest.mark.parametrize("resolved", ["newbie", "jsmith", "", None])
def test_unreadable_addition_answer_read_back(
    rsps: responses.RequestsMock, tmp_path: Path, answer: object, resolved: str | None
) -> None:
    moved = member("olduser", "old@example.org")
    add_committee(rsps, [moved])
    if isinstance(answer, str):
        rsps.post(MEMBERS_URL, status=201, body=answer, match=[V1])
    else:
        rsps.post(MEMBERS_URL, status=201, json=answer, match=[V1])
    # No member UID ties the new member to the POST: another writer may
    # have replaced the member it created before the read-back.
    added = member(resolved or "", "newbie@example.org")
    # The member already there has taken the address since: never attributed to the POST.
    reread = [{**moved, "email": "newbie@example.org"}, *([added] if resolved is not None else [])]
    add_final(rsps, reread)
    if resolved == "newbie":
        add_final(rsps, reread)
    elif resolved is not None:
        add_delete(rsps, added)
    committers = [committer("newbie", "newbie@example.org"), committer("olduser", "old@example.org")]

    code, out, err = run(info_file(tmp_path, committers), LDAP_NAME)

    assert not by_method(rsps, "DELETE")
    if resolved == "newbie":
        assert code == 0, err
        assert out.splitlines() == ["added newbie"]
    else:
        assert code == 1
        (line,) = out.splitlines()
        if resolved is not None:
            owner = "the address belongs to LFID 'jsmith'" if resolved else "no LF account owns the address"
            assert line.startswith(f"failed newbie: {owner}")
            assert line.endswith(
                f"no answer tied member UID {added['uid']} to this addition, so it was left for a maintainer to check"
            )
        else:
            assert line.startswith("failed newbie: the service accepted the addition, but its answer could not be read")
            assert "0 new members hold the address" in line
    assert "@" not in out + err


@pytest.mark.parametrize("failure", ["timeout", 504])
@pytest.mark.parametrize("resolved", ["newbie", "jsmith", "", None])
def test_indeterminate_addition_read_back(
    rsps: responses.RequestsMock, tmp_path: Path, failure: str | int, resolved: str | None
) -> None:
    moved = member("olduser", "old@example.org")
    add_committee(rsps, [moved])
    if failure == "timeout":
        rsps.post(MEMBERS_URL, body=requests.exceptions.ReadTimeout("read timed out"), match=[V1])
    else:
        rsps.post(MEMBERS_URL, status=int(failure), json={"message": "gateway timeout"}, match=[V1])
    # With no answer, the new member may be another writer's, added after the plan.
    added = member(resolved or "", "newbie@example.org")
    # The member already there has taken the address since: never attributed to the POST.
    reread = [{**moved, "email": "newbie@example.org"}, *([added] if resolved is not None else [])]
    add_final(rsps, reread)
    if resolved == "newbie":
        add_final(rsps, reread)
    elif resolved is not None:
        add_delete(rsps, added)
    committers = [committer("newbie", "newbie@example.org"), committer("olduser", "old@example.org")]

    code, out, err = run(info_file(tmp_path, committers), LDAP_NAME)

    assert len(by_method(rsps, "POST")) == 1
    assert not by_method(rsps, "DELETE")
    if resolved == "newbie":
        assert code == 0, err
        assert out.splitlines() == ["added newbie"]
    else:
        assert code == 1
        (line,) = out.splitlines()
        if resolved is not None:
            owner = "the address belongs to LFID 'jsmith'" if resolved else "no LF account owns the address"
            assert line.startswith(f"failed newbie: {owner}")
            assert line.endswith(
                f"no answer tied member UID {added['uid']} to this addition, so it was left for a maintainer to check"
            )
        else:
            assert line.startswith("failed newbie: the addition may have been made, but no answer confirmed it")
            assert "0 new members hold the address" in line
    assert "@" not in out + err


@pytest.mark.parametrize("first", ["answered", "unconfirmed", "moved"])
def test_read_back_never_blames_an_earlier_addition(rsps: responses.RequestsMock, tmp_path: Path, first: str) -> None:
    bob_email = "bob@example.org" if first == "moved" else "shared@example.org"
    alice = member("alice", "shared@example.org")
    timeout = requests.exceptions.ReadTimeout("read timed out")
    add_committee(rsps, [])
    if first == "unconfirmed":
        # Alice's addition lands only after her own read-back.
        rsps.post(MEMBERS_URL, body=timeout, match=[V1])
        add_final(rsps, [])
    else:
        add_post(rsps, "shared@example.org", username="alice")
    rsps.post(MEMBERS_URL, body=timeout, match=[V1])
    # Alice's member, which has since taken Bob's address when they differ.
    add_final(rsps, [{**alice, "email": bob_email}])
    add_delete(rsps, alice)
    committers = [committer("alice", "shared@example.org"), committer("bob", bob_email)]

    code, out, err = run(info_file(tmp_path, committers), LDAP_NAME)

    assert code == 1
    first_line, bob_line = out.splitlines()
    if first == "unconfirmed":
        assert first_line.startswith("failed alice: the addition may have been made")
    else:
        assert first_line == "added alice"
    assert bob_line.startswith("failed bob: the addition may have been made")
    if first == "moved":
        assert "0 new members hold the address" in bob_line
    else:
        assert "an earlier addition in this run sent the same address" in bob_line
    assert len(by_method(rsps, "POST")) == 2
    assert not by_method(rsps, "DELETE")
    assert "@" not in out + err


@pytest.mark.parametrize("path", ["removal", "rollback"])
def test_member_uid_with_address_never_requested(rsps: responses.RequestsMock, tmp_path: Path, path: str) -> None:
    address = "zed@example.org"
    odd: dict[str, object] = {"uid": address, "committee_uid": UID, "username": "", "email": address}
    if path == "removal":
        add_committee(rsps, [JDOE, odd])
        committers = [committer("jdoe", "jdoe@example.org")]
        expected = "failed <email>: the member UID holds an email address; nothing was removed"
    else:
        add_committee(rsps, [])
        rsps.post(MEMBERS_URL, status=201, json={**odd, "username": "jsmith"}, match=[V1])
        committers = [committer("zed", address)]
        expected = "failed zed: the address belongs to LFID 'jsmith'"

    result = CliRunner().invoke(
        app, ["--debug", "lfx", "committee", "sync-info", info_file(tmp_path, committers), LDAP_NAME]
    )

    assert result.exit_code == 1
    (line,) = result.stdout.splitlines()
    assert line.startswith(expected)
    assert "nothing was removed" in line
    for call in rsps.calls:
        url = call.request.url or ""
        assert "%40" not in url
        assert "@" not in url
    assert not by_method(rsps, "DELETE")
    assert "@" not in result.stdout + result.stderr + result.output


def test_committee_uid_with_address_never_requested(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    address = "group@example.org"
    data = {"uid": address, "name": LDAP_NAME, "sso_group_name": f"example-{LDAP_NAME}"}
    for params in ({"tags": f"sso_group_name:{LDAP_NAME}"}, {"name": LDAP_NAME}):
        found = [data] if "name" in params else []
        rsps.get(
            f"{BASE}/query/resources",
            json={
                "resources": [{"type": "committee", "id": f"committee:{address}", "data": item} for item in found],
                "page_token": None,
            },
            match=[matchers.query_param_matcher({"v": "1", "type": "committee", **params})],
        )
    committers = [committer("jdoe", "jdoe@example.org")]

    result = CliRunner().invoke(
        app, ["--debug", "lfx", "committee", "sync-info", info_file(tmp_path, committers), LDAP_NAME]
    )

    assert result.exit_code == 1
    assert "the committee UID holds an email address" in result.stderr
    assert all("/members" not in (call.request.url or "") for call in rsps.calls)
    assert "%40" not in result.output
    assert "@" not in result.stdout + result.stderr + result.output


def test_conflict_member_kept_by_another_committer(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    add_committee(rsps, [MALLORY])
    committers = [committer("carol", "shared@example.org"), committer("mallory", "mallory@example.org")]

    code, out, _ = run(info_file(tmp_path, committers), LDAP_NAME)

    assert code == 1
    (line,) = out.splitlines()
    assert line.startswith("failed carol: the address belongs to LFID 'mallory'")
    assert not by_method(rsps, "POST")
    assert not by_method(rsps, "DELETE")


def test_addition_409_reported_without_delete(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    add_committee(rsps, [])
    add_post(rsps, "newbie@example.org", status=409)

    code, out, err = run(info_file(tmp_path, [committer("newbie", "newbie@example.org")]), LDAP_NAME)

    assert code == 1
    (line,) = out.splitlines()
    assert line.startswith("failed newbie: a member took the address")
    assert not by_method(rsps, "DELETE")
    assert "@" not in out + err


@pytest.mark.parametrize("protect", [[], ["--protect", "OldUser"]])
def test_protected_lfids_kept(rsps: responses.RequestsMock, tmp_path: Path, protect: list[str]) -> None:
    add_committee(rsps, [JDOE, RELENG, OLDUSER])
    add_delete(rsps, OLDUSER)
    add_final(rsps, [JDOE, RELENG, OLDUSER] if protect else [JDOE, RELENG])

    code, out, err = run(info_file(tmp_path, [committer("jdoe", "jdoe@example.org")]), LDAP_NAME, *protect)

    assert code == 0, err
    assert out.splitlines() == ([] if protect else ["removed olduser"])
    assert deleted(rsps) == ([] if protect else [OLDUSER["uid"]])


def test_member_without_username_removed_by_uid(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    add_committee(rsps, [JDOE, ZED])
    add_delete(rsps, ZED)
    add_final(rsps, [JDOE])

    code, out, err = run(info_file(tmp_path, [committer("jdoe", "jdoe@example.org")]), LDAP_NAME)

    assert code == 0, err
    assert out.splitlines() == [f"removed {ZED['uid']}"]
    assert deleted(rsps) == [ZED["uid"]]


@pytest.mark.parametrize("on_retry", [False, True])
def test_member_without_username_that_gains_one_is_kept(
    rsps: responses.RequestsMock, tmp_path: Path, on_retry: bool
) -> None:
    add_committee(rsps, [JDOE, ZED])
    url = f"{MEMBERS_URL}/{ZED['uid']}"
    renamed = {**ZED, "username": "lfservices_releng"}
    if on_retry:
        rsps.get(url, json=ZED, headers={"ETag": "7"}, match=[V1])
        rsps.delete(url, status=409, json={"message": "changed"}, match=[V1])
    rsps.get(url, json=renamed, headers={"ETag": "8"}, match=[V1])

    code, out, _ = run(info_file(tmp_path, [committer("jdoe", "jdoe@example.org")]), LDAP_NAME)

    assert code == 1
    (line,) = out.splitlines()
    assert line.startswith(f"failed {ZED['uid']}: ")
    assert "has a username now" in line
    assert len(by_method(rsps, "DELETE")) == (1 if on_retry else 0)


def test_matching_ignores_case(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    add_committee(rsps, [JDOE, ZED])
    committers = [committer("JDoe", "jdoe@example.org"), committer("zed", "ZED@Example.ORG")]

    code, out, _ = run(info_file(tmp_path, committers), LDAP_NAME, "--noop")

    assert code == 0
    assert out.splitlines() == ["pending zed"]


@pytest.mark.parametrize("missing", ["id", "email"])
def test_entry_without_field_exits_1_before_any_request(
    rsps: responses.RequestsMock, tmp_path: Path, missing: str
) -> None:
    broken = committer("newbie", "newbie@example.org")
    del broken[missing]
    path = info_file(tmp_path, [committer("jdoe", "jdoe@example.org"), broken])

    code, out, err = run(path, LDAP_NAME)

    assert code == 1
    assert out == ""
    assert f"committer 2 in INFO.yaml has no {missing}" in err
    assert path not in err
    assert "@" not in err
    assert not rsps.calls


def test_unreadable_info_file_quotes_neither_path_nor_content(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    directory = tmp_path / TOKEN
    directory.mkdir()
    path = directory / "INFO.yaml"
    path.write_text(f"committers:\n  - id: [{TOKEN}\n", encoding="utf-8")

    code, out, err = run(str(path), LDAP_NAME)

    assert code == 1
    assert out == ""
    assert "cannot read INFO.yaml: " in err
    assert TOKEN not in err
    assert not rsps.calls


@pytest.mark.parametrize("kind", ["missing", "directory", "unreadable"])
def test_unusable_info_path_quoted_nowhere(rsps: responses.RequestsMock, tmp_path: Path, kind: str) -> None:
    directory = tmp_path / TOKEN
    directory.mkdir()
    path = directory / "INFO.yaml"
    if kind == "directory":
        path.mkdir()
    elif kind == "unreadable":
        path.write_text("committers: []\n", encoding="utf-8")
        path.chmod(0)
        if os.access(path, os.R_OK):
            pytest.skip("this user can read a file of mode 000")

    code, out, err = run(str(path), LDAP_NAME)

    assert code == 1
    assert out == ""
    assert "cannot read INFO.yaml: " in err
    assert TOKEN not in err
    assert not rsps.calls


def test_repeated_lfid_added_once(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    add_committee(rsps, [JDOE])
    add_post(rsps, "lead@example.org", username="lead")
    add_final(rsps, [JDOE, member("lead", "lead@example.org")])
    committers = [
        committer("lead", "lead@example.org"),
        committer("jdoe", "jdoe@example.org"),
        committer("LEAD", "Lead@Example.org"),
    ]

    code, out, err = run(info_file(tmp_path, committers), LDAP_NAME)

    assert code == 0, err
    assert out.splitlines() == ["added lead"]
    assert len(by_method(rsps, "POST")) == 1


def test_repeated_lfid_with_another_address_exits_1_before_any_request(
    rsps: responses.RequestsMock, tmp_path: Path
) -> None:
    committers = [committer("lead", "lead@example.org"), committer("Lead", "other@example.org")]

    code, out, err = run(info_file(tmp_path, committers), LDAP_NAME)

    assert code == 1
    assert out == ""
    assert "committer 2 in INFO.yaml repeats the id of committer 1" in err
    assert "@" not in err
    assert not rsps.calls


BACKSLASH_TOKEN = "s3cr3t\\token-value"  # noqa: S105


@pytest.mark.parametrize("path", ["conflict", "addition"])
def test_lfid_with_backslash_token_redacted(
    rsps: responses.RequestsMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("LFX_TOKEN", BACKSLASH_TOKEN)
    holder = f"x{BACKSLASH_TOKEN}"
    lfid = f"y{BACKSLASH_TOKEN}"
    if path == "conflict":
        add_committee(rsps, [member(holder, "shared@example.org")])
        committers = [committer(lfid, "shared@example.org"), committer(holder, "other@example.org")]
    else:
        added = member(holder, "newbie@example.org")
        add_committee(rsps, [])
        add_post(rsps, "newbie@example.org", username=holder)
        add_delete(rsps, added)
        committers = [committer(lfid, "newbie@example.org")]

    code, out, err = run(info_file(tmp_path, committers), LDAP_NAME, "--json")

    assert code == 1
    (entry,) = [item for item in json.loads(out) if item["action"] == "failed"]
    assert "the address belongs to LFID" in entry["reason"]
    for text in (out, err, entry["reason"]):
        assert BACKSLASH_TOKEN not in text
        assert repr(BACKSLASH_TOKEN)[1:-1] not in text
        assert "s3cr3t" not in text


def test_failure_does_not_stop_the_rest(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    add_committee(rsps, [OLDUSER, MALLORY])
    add_post(rsps, "first@example.org", status=500)
    add_post(rsps, "second@example.org", username="second")
    add_delete(rsps, MALLORY, status=403)
    add_delete(rsps, OLDUSER)
    committers = [committer("first", "first@example.org"), committer("second", "second@example.org")]

    code, out, err = run(info_file(tmp_path, committers), LDAP_NAME)

    assert code == 1
    lines = out.splitlines()
    assert lines[0].startswith("failed first: ")
    assert lines[1] == "added second"
    assert lines[2].startswith("failed mallory: ")
    assert lines[3] == "removed olduser"
    assert deleted(rsps) == [MALLORY["uid"], OLDUSER["uid"]]
    assert "@" not in out + err


def test_committee_not_found_exits_3(rsps: responses.RequestsMock, tmp_path: Path) -> None:
    for params in ({"tags": f"sso_group_name:{LDAP_NAME}"}, {"name": LDAP_NAME}):
        rsps.get(
            f"{BASE}/query/resources",
            json={"resources": [], "page_token": None},
            match=[matchers.query_param_matcher({"v": "1", "type": "committee", **params})],
        )

    code, out, _ = run(info_file(tmp_path, [committer("jdoe", "jdoe@example.org")]), LDAP_NAME)

    assert code == 3
    assert out == ""
    assert not by_method(rsps, "POST")
