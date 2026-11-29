# SPDX-License-Identifier: EPL-1.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""``lftools-uv lfx committee sync-info``: make a committee match an INFO.yaml file.

It replaces ``lfidapi match-ldap-to-info INFO_FILE GROUP``. The INFO.yaml
automation runs it each time a change to a project's INFO.yaml merges,
so it decides who holds commit rights: it adds a committer only under
the LFID INFO.yaml names, and never removes a member that was there
before it ran other than one it planned to remove.
"""

from __future__ import annotations

import enum
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import typer
import yaml

from lftools_uv.api.endpoints.lfx import (
    LfxAPIError,
    LfxClient,
    LfxError,
    MemberAnswerError,
    add_committee_member,
    find_members,
    get_committee_members,
    hide_emails,
    remove_committee_member,
    resolve_committee_uid,
    sort_members,
)
from lftools_uv.output import echo
from lftools_uv.typer_apps.lfx.apps import committee_app
from lftools_uv.typer_apps.lfx.committee import (
    COMMITTEE_HELP,
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    MEMBERS_FORBIDDEN_HINT,
    PROJECT_SCOPE_HELP,
    WRITER_FORBIDDEN_HINT,
    handle_lfx_error,
)

#: How messages name the INFO.yaml file, whose path may hold a secret.
INFO_LABEL = "INFO.yaml"

#: Usernames never removed, as ``lfidapi match-ldap-to-info`` never removed them.
DEFAULT_PROTECTED = frozenset({"lfservices_releng"})


class Outcome(enum.StrEnum):
    """What the plan does for one committer."""

    KEEP = "keep"
    PENDING = "pending"
    CONFLICT = "conflict"
    ADD = "add"


@dataclass(frozen=True)
class Committer:
    """One entry of the INFO.yaml ``committers`` list."""

    lfid: str
    email: str
    name: str = ""
    company: str = ""


@dataclass
class Step:
    """The plan for one committer, and the member it matched, if any."""

    committer: Committer
    outcome: Outcome
    member: dict[str, Any] | None = None


@dataclass
class Plan:
    """The committer steps, in INFO.yaml order, the members to remove, and every member's UID."""

    steps: list[Step] = field(default_factory=list)
    removals: list[dict[str, Any]] = field(default_factory=list)
    member_uids: frozenset[str] = frozenset()


@dataclass
class Seen:
    """What the additions applied so far know, so a read-back blames none of it on a later one.

    ``uids`` holds every member UID present before the run or observed
    since, none of which a later addition can have created;
    ``addresses`` holds, case-folded, each address an earlier addition sent.
    """

    uids: set[str]
    addresses: set[str] = field(default_factory=set)


class InfoFileError(Exception):
    """The INFO.yaml file cannot be read or lacks a field the sync needs."""


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def read_committers(path: Path) -> list[Committer]:
    """Return the ``committers`` of the INFO.yaml file at ``path``.

    An entry repeating an earlier one's ``id``, ignoring case, with the
    same address is dropped, as generated INFO.yaml files list the
    project lead twice.

    :raises InfoFileError: The file is not YAML, has no ``committers``
        list, holds an entry without an ``id`` or an ``email``, or
        repeats an ``id`` with another address; the message names such
        an entry by its position, counted from 1. It never quotes the
        file's path or content, which no client can redact yet.
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        line = getattr(getattr(exc, "problem_mark", None), "line", None)
        where = f" at line {line + 1}" if isinstance(line, int) else ""
        msg = f"cannot read {INFO_LABEL}: {type(exc).__name__}{where}"
        raise InfoFileError(msg) from None
    entries = data.get("committers") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        msg = f"{INFO_LABEL} has no committers list"
        raise InfoFileError(msg)
    committers = []
    seen: dict[str, tuple[int, str]] = {}
    for position, entry in enumerate(entries, start=1):
        item = entry if isinstance(entry, dict) else {}
        lfid, email = _text(item.get("id")), _text(item.get("email"))
        for key, value in (("id", lfid), ("email", email)):
            if not value:
                msg = f"committer {position} in {INFO_LABEL} has no {key}"
                raise InfoFileError(msg)
        first = seen.setdefault(lfid.casefold(), (position, email.casefold()))
        if first[0] != position:
            if first[1] == email.casefold():
                continue
            msg = f"committer {position} in {INFO_LABEL} repeats the id of committer {first[0]} with another email"
            raise InfoFileError(msg)
        committers.append(Committer(lfid, email, _text(item.get("name")), _text(item.get("company"))))
    return committers


def _username(member: dict[str, Any]) -> str:
    return _text(member.get("username"))


def _member_uid(member: dict[str, Any]) -> str:
    return _text(member.get("uid"))


def make_plan(committers: list[Committer], members: list[dict[str, Any]], protected: set[str]) -> Plan:
    """Return what makes ``members`` match ``committers``.

    For each committer, the first that applies: keep the member whose
    username is the LFID; leave pending the member with the address and
    no username; report a conflict when the member with the address has
    another username; add the committer otherwise. Every member no
    committer kept or left pending is removed, unless its username, ignoring
    case, is in ``protected``.
    """
    plan = Plan(member_uids=frozenset(_member_uid(member) for member in members))
    held: set[int] = set()
    for committer in committers:
        by_id = find_members(members, username=committer.lfid)
        by_email = find_members(members, email=committer.email)
        without_username = [member for member in by_email if not _username(member)]
        if by_id:
            step = Step(committer, Outcome.KEEP, by_id[0])
            held.update(id(member) for member in by_id)
        elif without_username:
            step = Step(committer, Outcome.PENDING, without_username[0])
            held.update(id(member) for member in without_username)
        elif by_email:
            step = Step(committer, Outcome.CONFLICT, by_email[0])
        else:
            step = Step(committer, Outcome.ADD)
        plan.steps.append(step)
    folded = {lfid.casefold() for lfid in protected}
    plan.removals = [
        member
        for member in sort_members(members)
        if id(member) not in held and _username(member).casefold() not in folded
    ]
    return plan


def split_name(name: str) -> tuple[str, str]:
    """Return the first word of ``name`` and the rest, split on any whitespace."""
    words = name.split(maxsplit=1)
    return (words[0] if words else ""), (words[1].strip() if len(words) > 1 else "")


def member_label(member: dict[str, Any]) -> str:
    """Return the member's username, or its member UID when it has none."""
    return _username(member) or _member_uid(member)


class Report:
    """Collects the actions, prints each as text or, at the end, as JSON."""

    def __init__(self, client: LfxClient, *, json_output: bool) -> None:
        self.client = client
        self.json_output = json_output
        self.entries: list[dict[str, str]] = []
        self.failed = False

    def _clean(self, text: str) -> str:
        return hide_emails(self.client.redact(text))

    def record(self, action: str, name: str, reason: str | None = None) -> None:
        entry = {"action": action, "name": self._clean(name)}
        if reason is not None:
            entry["reason"] = self._clean(reason)
        self.entries.append(entry)
        if action in ("failed", "pending"):
            self.failed = True
        if not self.json_output:
            line = f"{entry['action']} {entry['name']}"
            echo(line if reason is None else f"{line}: {entry['reason']}")

    def finish(self) -> None:
        if self.json_output:
            echo(json.dumps(self.entries, indent=2))


def _quoted(client: LfxClient, lfid: str) -> str:
    # repr() doubles a backslash, after which neither the token nor an
    # address matches, so redact and hide first.
    return repr(hide_emails(client.redact(lfid)))


def _owner(client: LfxClient, username: str) -> str:
    if username:
        return f"the address belongs to LFID {_quoted(client, username)}"
    return "no LF account owns the address"


def _fix_hint(client: LfxClient, committer: Committer) -> str:
    return f"correct the address in INFO.yaml or add it to the account of {_quoted(client, committer.lfid)}"


def _request(committer: Committer) -> dict[str, Any]:
    body: dict[str, Any] = {"email": committer.email}
    first, last = split_name(committer.name)
    if first:
        body["first_name"] = first
    if last:
        body["last_name"] = last
    if committer.company:
        body["organization"] = {"name": committer.company}
    return body


def _indeterminate(exc: LfxAPIError) -> bool:
    """Return whether a failed addition may still have created the member.

    No response, a timeout included, or a 5xx, which a gateway answers
    when the service behind it may have acted, leaves the outcome unknown.
    """
    return exc.status is None or exc.status >= 500


def _read_back(
    client: LfxClient, uid: str, committer: Committer, seen: Seen, unread: str, report: Report
) -> dict[str, Any] | None:
    """Return the one new member holding the address after an addition with an unknown outcome.

    It is a member that holds the address now, was not there before the
    command ran and was not seen since. Nothing ties it to this addition:
    another writer may have added it, or replaced this one with it, so
    the caller verifies it but never removes it. When an earlier
    addition in this run sent the same address, its member may never
    have been seen, so nothing is returned; nor when none or several
    such members exist. Each of those records a failure.
    """
    if committer.email.casefold() in seen.addresses:
        reason = f"{unread}; an earlier addition in this run sent the same address, so no member was verified"
        report.record("failed", committer.lfid, reason)
        return None
    try:
        members = get_committee_members(client, uid)
    except LfxError as exc:
        report.record("failed", committer.lfid, f"{unread}; reading the members failed too, so check them: {exc}")
        return None
    found = [member for member in find_members(members, email=committer.email) if _member_uid(member) not in seen.uids]
    seen.uids.update(_member_uid(member) for member in members)
    if len(found) != 1:
        reason = f"{unread}; {len(found)} new members hold the address, so none was verified"
        report.record("failed", committer.lfid, reason)
        return None
    return found[0]


def _add(client: LfxClient, uid: str, committer: Committer, report: Report, *, notify: bool, seen: Seen) -> None:
    """Add ``committer`` and verify the username the service resolved from the address.

    A member under another LFID, or none, is removed again only when the
    service answered the addition with that member's UID, which ties it
    to this request. A member found by reading the members back, after
    an answer without one, no answer or a 5xx, may be another writer's
    that replaced or preceded this one, so it is reported and left in
    place. The removal requires the member to keep the address and the
    username it was answered with, or no username, on every read, so
    one that has since gained the committer's LFID is kept.
    """
    unattributed = False
    try:
        member = add_committee_member(client, uid, _request(committer), notify=notify)
    except MemberAnswerError as exc:
        unread = f"the service accepted the addition, but its answer could not be read ({exc})"
        found = _read_back(client, uid, committer, seen, unread, report)
        if found is None:
            return
        member = found
        unattributed = True
    except LfxAPIError as exc:
        if not _indeterminate(exc):
            if exc.status == 409:
                reason = "a member took the address after the plan was made; nothing was changed"
            else:
                reason = str(exc)
                if exc.status == 403:
                    reason = f"{reason}; {WRITER_FORBIDDEN_HINT}"
            report.record("failed", committer.lfid, reason)
            return
        unread = f"the addition may have been made, but no answer confirmed it ({exc})"
        found = _read_back(client, uid, committer, seen, unread, report)
        if found is None:
            return
        member = found
        unattributed = True
    except LfxError as exc:
        report.record("failed", committer.lfid, str(exc))
        return

    if _member_uid(member):
        seen.uids.add(_member_uid(member))
    resolved = _username(member)
    if resolved and resolved.casefold() == committer.lfid.casefold():
        report.record("added", committer.lfid)
        return
    reason = f"{_owner(client, resolved)}; {_fix_hint(client, committer)}"
    member_uid = _member_uid(member)
    if unattributed:
        held_by = f"member UID {member_uid}" if member_uid else "the member"
        reason = f"{reason}; no answer tied {held_by} to this addition, so it was left for a maintainer to check"
        report.record("failed", committer.lfid, reason)
        return
    if not member_uid:
        report.record("failed", committer.lfid, f"{reason}; the answer carried no member UID to remove it by")
        return
    try:
        remove_committee_member(
            client,
            uid,
            member_uid,
            notify=notify,
            email=committer.email,
            username=resolved or None,
            without_username=not resolved,
        )
    except LfxError as exc:
        report.record("failed", committer.lfid, f"{reason}; removing it failed too, member UID {member_uid}: {exc}")
        return
    report.record("failed", committer.lfid, f"{reason}; removed the member again")


def _remove(client: LfxClient, uid: str, member: dict[str, Any], report: Report, *, notify: bool) -> None:
    """Remove ``member``, provided it still has the username it was planned by.

    A member planned without a username must still have none, and the
    same address, on every read, so one that has since gained a
    username, perhaps a protected one, is left alone.
    """
    label = member_label(member)
    member_uid = _member_uid(member)
    if not member_uid:
        report.record("failed", label, "the member carries no member UID")
        return
    username = _username(member)
    try:
        if username:
            remove_committee_member(client, uid, member_uid, notify=notify, username=username)
        else:
            email = _text(member.get("email"))
            remove_committee_member(client, uid, member_uid, notify=notify, email=email, without_username=True)
    except LfxError as exc:
        report.record("failed", label, str(exc))
        return
    report.record("removed", label)


def _print_plan(plan: Plan, report: Report) -> None:
    for step in plan.steps:
        if step.outcome is not Outcome.KEEP:
            report.record(str(step.outcome), step.committer.lfid)
    for member in plan.removals:
        report.record("remove", member_label(member))


def _verify(client: LfxClient, uid: str, committers: list[Committer], protected: set[str], report: Report) -> None:
    """Re-read the members and report each that differs from the INFO.yaml committers.

    Removal ETags guard only the member removed, so another writer may
    have removed a committer or added a member while the plan applied.
    This reports such a divergence as a failure and changes nothing.
    """
    try:
        members = get_committee_members(client, uid)
    except LfxError as exc:
        report.record("failed", uid, f"cannot re-read the members to verify the sync: {exc}")
        return
    wanted = {committer.lfid.casefold(): committer.lfid for committer in committers}
    allowed = wanted.keys() | {lfid.casefold() for lfid in protected}
    present = {_username(member).casefold() for member in members}
    for key, lfid in wanted.items():
        if key not in present:
            report.record("failed", lfid, "not a member after the sync; another writer may have removed it")
    for member in sort_members(members):
        username = _username(member).casefold()
        if not username or username not in allowed:
            reason = "a member after the sync that no committer matches; another writer may have added it"
            report.record("failed", member_label(member), reason)


def _apply(client: LfxClient, uid: str, plan: Plan, report: Report, *, notify: bool) -> None:
    seen = Seen(set(plan.member_uids))
    for step in plan.steps:
        if step.outcome is Outcome.ADD:
            _add(client, uid, step.committer, report, notify=notify, seen=seen)
            seen.addresses.add(step.committer.email.casefold())
        elif step.outcome is Outcome.PENDING:
            report.record("pending", step.committer.lfid)
        elif step.outcome is Outcome.CONFLICT:
            holder = _username(step.member or {})
            reason = f"{_owner(client, holder)}; {_fix_hint(client, step.committer)}"
            report.record("failed", step.committer.lfid, reason)
    for member in plan.removals:
        _remove(client, uid, member, report, notify=notify)


@committee_app.command("sync-info")
def committee_sync_info(
    # Click's own path checks would quote the path, which may hold a
    # secret; read_committers reports these errors without it.
    info_file: Path = typer.Argument(
        ..., readable=False, help="INFO.yaml file whose committers the committee must hold."
    ),
    committee: str = typer.Argument(..., help=COMMITTEE_HELP),
    project: str | None = typer.Option(None, "--project", help=PROJECT_SCOPE_HELP),
    noop: bool = typer.Option(False, "--noop", help="Print the plan and change nothing."),
    protect: list[str] | None = typer.Option(
        None, "--protect", help="LFID never to remove, besides lfservices_releng. Repeatable."
    ),
    notify: bool = typer.Option(False, "--notify", help="Let the service email each member added or removed."),
    json_output: bool = typer.Option(False, "--json", help="Print the actions as a JSON array."),
) -> None:
    """Make a committee's members match the committers of an INFO.yaml file.

    Adds each committer no member matches, by email address, and removes
    each member no committer matches, except protected LFIDs. Prints one
    line per action: added, removed, pending or failed, with the LFID, or
    the member UID of a member without one. --noop prints add, pending,
    conflict and remove instead.
    """
    try:
        committers = read_committers(info_file)
    except InfoFileError as exc:
        typer.echo(f"Error: {hide_emails(str(exc))}", err=True)
        raise typer.Exit(code=EXIT_ERROR) from None

    try:
        client = LfxClient()
        uid = resolve_committee_uid(client, committee, project=project, scrub=hide_emails)
        # A request path percent-encodes the UID, and debug logs and errors
        # would then carry an address hide_emails does not match.
        if hide_emails(uid) != uid:
            msg = "the committee UID holds an email address; nothing was read or changed"
            raise LfxAPIError(msg)
        members = get_committee_members(client, uid)
    except LfxError as exc:
        raise handle_lfx_error(exc, MEMBERS_FORBIDDEN_HINT, EXIT_NOT_FOUND, scrub=hide_emails) from None

    protected = set(DEFAULT_PROTECTED) | set(protect or ())
    plan = make_plan(committers, members, protected)
    report = Report(client, json_output=json_output)
    if noop:
        _print_plan(plan, report)
        report.finish()
        return
    _apply(client, uid, plan, report, notify=notify)
    if not report.failed:
        _verify(client, uid, committers, protected, report)
    report.finish()
    if report.failed:
        raise typer.Exit(code=EXIT_ERROR)
