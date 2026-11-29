# SPDX-License-Identifier: EPL-1.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""``lftools-uv lfx committee gerrit-bridge``.

A migrated committee kept its LDAP group name as its ``name``, and
Gerrit's access rules grant rights to ``saml/<name>``. Its SSO group
name, ``<project slug>-<name>``, is new. Gerrit's SAML module puts a
user, at each web login, straight into the ``saml/<value>`` group for
each value of the group attribute, and out of every other ``saml/``
group. Including ``saml/<sso_group_name>`` in ``saml/<name>`` therefore
keeps every rule working whichever name the identity provider sends.

This command makes sure of that include for each committee of a project.
It only adds: it never removes a group, a member or an include.
"""

from __future__ import annotations

import configparser
import json
from typing import Any, cast
from urllib.parse import quote

import requests
import typer

from lftools_uv.api.endpoints.gerrit import Gerrit
from lftools_uv.api.endpoints.lfx import LfxClient, LfxError, list_project_committees
from lftools_uv.api.endpoints.lfx.client import hide_in_transport_log, mask_secrets
from lftools_uv.output import echo
from lftools_uv.typer_apps.lfx.apps import committee_app
from lftools_uv.typer_apps.lfx.committee import EXIT_ERROR, EXIT_NOT_FOUND, handle_lfx_error

SAML_PREFIX = "saml/"

#: The group that owns each group the command creates.
OWNER_GROUP = "Administrators"


class GerritGroupError(Exception):
    """A Gerrit group request failed, or answered something unexpected."""


def _encoded(name: str) -> str:
    """Return ``name`` URL-encoded for a Gerrit path, ``/`` included."""
    return quote(name, safe="")


def _require_success(response: object, action: str) -> None:
    """Raise unless ``response`` has a 2xx status, without logging its body.

    ``RestApi._require_status`` logs the server's answer, which a Gerrit
    error may fill with the credentials the request carried.

    :raises GerritGroupError: The status is not 2xx.
    """
    status = Gerrit._response_of(cast("Any", response)).status_code
    if not 200 <= status < 300:
        msg = f"{action} failed: HTTP {status}"
        raise GerritGroupError(msg)


def _names(infos: object) -> set[str]:
    """Return the names of the groups in a list of Gerrit ``GroupInfo`` objects."""
    if not isinstance(infos, list):
        return set()
    return {str(info["name"]) for info in infos if isinstance(info, dict) and info.get("name")}


def read_groups(gerrit: Gerrit) -> dict[str, dict[str, Any]]:
    """Return every group the account can see, keyed by name, with members and includes.

    :raises GerritGroupError: The request failed or the answer is not a JSON object.
    """
    try:
        response = gerrit.get("groups/?o=MEMBERS&o=INCLUDES")
        _require_success(response, "List groups")
        body = gerrit._json_body(response)
    except (requests.RequestException, ValueError) as exc:
        msg = f"could not list the groups: {exc}"
        raise GerritGroupError(msg) from None
    return {str(name): cast("dict[str, Any]", info) for name, info in body.items() if isinstance(info, dict)}


def create_group(gerrit: Gerrit, name: str, description: str) -> None:
    """Create the internal group ``name``, not visible to all and owned by :data:`OWNER_GROUP`.

    :raises GerritGroupError: Gerrit refused, 409 for an existing group included.
    """
    payload = json.dumps({"description": description, "visible_to_all": False, "owner_id": OWNER_GROUP})
    try:
        response = gerrit.put(f"groups/{_encoded(name)}", data=payload)
        _require_success(response, f"Create group {name}")
    except requests.RequestException as exc:
        msg = f"could not create {name}: {exc}"
        raise GerritGroupError(msg) from None


def include_group(gerrit: Gerrit, parent: str, child: str) -> None:
    """Include the group ``child`` in the group ``parent``.

    :raises GerritGroupError: Gerrit refused.
    """
    try:
        response = gerrit.put(f"groups/{_encoded(parent)}/groups/{_encoded(child)}")
        _require_success(response, f"Include {child} in {parent}")
    except requests.RequestException as exc:
        msg = f"could not include {child} in {parent}: {exc}"
        raise GerritGroupError(msg) from None


def sso_committees(committees: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the committees with an SSO group enabled, a name and an SSO group name."""
    return [
        item
        for item in committees
        if item.get("sso_group_enabled") is True
        and isinstance(item.get("name"), str)
        and item["name"]
        and isinstance(item.get("sso_group_name"), str)
        and item["sso_group_name"]
    ]


def _entry(action: str, group: str, item: dict[str, Any] | None, include_in: str | None = None) -> dict[str, Any]:
    return {
        "action": action,
        "group": group,
        "include_in": include_in,
        "committee_uid": item.get("uid") if item else None,
        "committee_name": item.get("name") if item else None,
        "applied": False,
        "notes": [],
    }


def format_entry(entry: dict[str, Any]) -> str:
    """Return the text line for one entry of the plan."""
    line = f"{entry['action']:<8}{entry['group']}"
    if entry["include_in"]:
        line += f" in {entry['include_in']}"
    if entry["action"] == "missing":
        line += f" (committee {entry['committee_uid']})"
    return line


def _notes(groups: dict[str, dict[str, Any]], old: str, new: str) -> list[str]:
    """Return what an operator should know about an existing ``new`` group before it is included."""
    notes: list[str] = []
    members = groups[new].get("members")
    count = len(members) if isinstance(members, list) else 0
    if count:
        noun = "member" if count == 1 else "members"
        notes.append(f"{new} already has {count} direct {noun}")
    includes = groups[new].get("includes")
    subgroups = sorted(
        str(info.get("name") or info.get("id"))
        for info in (includes if isinstance(includes, list) else [])
        if isinstance(info, dict) and (info.get("name") or info.get("id"))
    )
    if subgroups:
        notes.append(f"{new} already includes {', '.join(subgroups)}, whose members would gain the rights of {old}")
    parents = sorted(name for name, info in groups.items() if name != old and new in _names(info.get("includes")))
    if parents:
        notes.append(f"{new} is already included in {', '.join(parents)}")
    return notes


class Bridge:
    """Plan, and with ``apply`` make, the includes for a project's committees."""

    def __init__(self, gerrit: Gerrit, groups: dict[str, dict[str, Any]], *, apply: bool) -> None:
        self.gerrit = gerrit
        self.groups = groups
        self.apply = apply
        self.entries: list[dict[str, Any]] = []

    def _record(self, entry: dict[str, Any]) -> dict[str, Any]:
        self.entries.append(entry)
        return entry

    def committee(self, item: dict[str, Any]) -> list[dict[str, Any]]:
        """Bridge one committee and return its entries.

        :raises GerritGroupError: A write failed; earlier entries are kept.
        """
        old = f"{SAML_PREFIX}{item['name']}"
        new = f"{SAML_PREFIX}{item['sso_group_name']}"
        if old not in self.groups:
            return [self._record(_entry("missing", old, item))]
        if new == old:
            return [self._record(_entry("ok", old, item))]

        done: list[dict[str, Any]] = []
        notes: list[str] = []
        if new in self.groups:
            notes = _notes(self.groups, old, new)
        else:
            entry = _entry("create", new, item)
            if self.apply:
                description = f"SSO group of LFX committee {item.get('uid')}, included in {old}"
                create_group(self.gerrit, new, description)
                entry["applied"] = True
            self.groups[new] = {}
            done.append(self._record(entry))

        old_info = self.groups[old]
        if new in _names(old_info.get("includes")):
            entry = _entry("ok", new, item, include_in=old)
        else:
            entry = _entry("include", new, item, include_in=old)
            if self.apply:
                include_group(self.gerrit, old, new)
                entry["applied"] = True
            includes = old_info.get("includes")
            old_info["includes"] = [*(includes if isinstance(includes, list) else []), {"name": new}]
        entry["notes"] = notes
        done.append(self._record(entry))
        return done

    def unnamed(self, committees: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Record and return the site's ``saml/`` groups no committee names."""
        named = {f"{SAML_PREFIX}{item[key]}" for item in committees for key in ("name", "sso_group_name")}
        return [
            self._record(_entry("unnamed", name, None))
            for name in sorted(self.groups)
            if name.startswith(SAML_PREFIX) and name not in named
        ]


def _gerrit_client(fqdn: str) -> Gerrit:
    """Return a Gerrit client with the credentials lftools.ini holds for ``fqdn``."""
    try:
        return Gerrit(fqdn=fqdn)
    except (configparser.Error, KeyError) as exc:
        # The type alone: a parsing error quotes the offending line, password included.
        typer.echo(f"Error: lftools.ini has no usable Gerrit credentials for {fqdn}: {type(exc).__name__}", err=True)
        raise typer.Exit(code=EXIT_ERROR) from None


@committee_app.command("gerrit-bridge")
def committee_gerrit_bridge(
    gerrit_fqdn: str = typer.Argument(..., help="Gerrit site, as its section in lftools.ini names it."),
    project: str = typer.Option(..., "--project", help="Project slug."),
    apply: bool = typer.Option(False, "--apply", help="Make the changes; without it, only print them."),
    json_output: bool = typer.Option(False, "--json", help="Print a JSON array of the plan or the result."),
) -> None:
    """Include each committee's saml/SSO_GROUP_NAME group in its saml/NAME group.

    Gerrit then grants the same rights whichever of the two names the
    identity provider sends. Prints one line per change: create,
    include, ok or missing, then each saml/ group no committee names.
    Writes nothing without --apply, and never removes anything.
    """
    gerrit = _gerrit_client(gerrit_fqdn)
    password = getattr(gerrit, "password", "")
    hide_in_transport_log(password)
    client: LfxClient | None = None

    def scrub(text: str) -> str:
        # The password's URL-encoded forms too: a refused redirect's error
        # quotes the request path, which a group name may fill with it.
        if client:
            return client.redact(text, secrets=(password,))
        return mask_secrets(text, (password,))

    def scrub_data(value: Any) -> Any:
        if isinstance(value, str):
            return scrub(value)
        if isinstance(value, dict):
            return {scrub(str(key)): scrub_data(item) for key, item in value.items()}
        if isinstance(value, list):
            return [scrub_data(item) for item in value]
        if value is None or isinstance(value, bool | int | float):
            # A password such as ``false`` would show in every such value: keep
            # the type only when its JSON text holds no secret.
            text = json.dumps(value)
            redacted = scrub(text)
            return value if redacted == text else redacted
        return value

    try:
        client = LfxClient()
        # Scrubbed before the lookup quotes the slug: repr() doubles a
        # backslash, after which the scrub cannot find the password.
        committees = sso_committees(list_project_committees(client, project, scrub=scrub))
    except LfxError as exc:
        # Exit status 3 is kept for a project read in full that has no SSO
        # committee, so a project not found or a 404 exits 1 here.
        handle_lfx_error(exc, scrub=scrub)
        raise typer.Exit(code=EXIT_ERROR) from None

    if not committees:
        typer.echo(scrub(f"Error: project {project} has no committee with an SSO group"), err=True)
        raise typer.Exit(code=EXIT_NOT_FOUND)

    def fail(exc: GerritGroupError) -> typer.Exit:
        typer.echo(scrub(f"Error: Gerrit at {gerrit_fqdn}: {exc}; nothing done has been undone"), err=True)
        return typer.Exit(code=EXIT_ERROR)

    try:
        groups = read_groups(gerrit)
    except GerritGroupError as exc:
        raise fail(exc) from None
    bridge = Bridge(gerrit, groups, apply=apply)
    shown = 0

    def show_recorded() -> None:
        # Reads bridge.entries, not what committee() returns, so a group
        # created before a failed include is still reported.
        nonlocal shown
        for entry in bridge.entries[shown:]:
            for note in entry["notes"]:
                typer.echo(scrub(f"Warning: {note}"), err=True)
            if not json_output:
                echo(scrub(format_entry(entry)))
        shown = len(bridge.entries)

    try:
        for item in committees:
            bridge.committee(item)
            show_recorded()
        bridge.unnamed(committees)
        show_recorded()
    except GerritGroupError as exc:
        show_recorded()
        if json_output:
            echo(json.dumps(scrub_data(bridge.entries), indent=2))
        raise fail(exc) from None

    if json_output:
        echo(json.dumps(scrub_data(bridge.entries), indent=2))
    if not apply and any(entry["action"] in ("create", "include") for entry in bridge.entries):
        typer.echo("Dry run: nothing was written; run again with --apply to make these changes", err=True)
