"""Write guardrails.

Two modes:

  fixtures (default) — the unattended posture. Creates must carry the fixture
      prefix in their name field so test data is identifiable, and updates or
      deletes are permitted only against records this process created. An agent
      working alone cannot mutate or destroy pre-existing records.

      Most of Buildium's POST endpoints have no name field at all: a charge, a
      payment, a journal entry, a note, a check. 84 of the 119 in the spec
      once the nested search below is taken into account.
      There is nothing on those payloads that could carry the prefix, so the
      guarantee above cannot be made about them. Against the sandbox that is
      harmless and they are allowed, because the data is disposable. Against a
      production host they are refused, since the alternative is to create a
      live record this mode has promised to keep identifiable and cannot.

      A create can also hang off an existing record: a renewal of a lease, a
      charge or a note on it. Off the sandbox, every record named in the path
      must be one this process created, exactly as for an update. The body may
      hold only fields the endpoint declares, and nothing that would message
      real people or replace a live record. An update may not rename a record
      out of the prefix.

  open — normal operation for when a human is present. All writes are allowed,
      but deletes still require an explicit confirm flag, and everything is
      audited either way.

Mode is read from BUILDIUM_WRITE_MODE and defaults to fixtures.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import paths
from .config import Config, is_download_request_path, request_permitted

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
DESTRUCTIVE_METHODS = frozenset({"DELETE"})

# Field names Buildium uses for the human-readable label on a record.
NAME_FIELDS = ("Name", "Title", "Subject", "CategoryName", "FirstName")
_NAME_RANK = {name.lower(): rank for rank, name in enumerate(NAME_FIELDS)}


class GuardViolation(RuntimeError):
    """A write was refused by policy. Not an API error — we never sent it."""


@dataclass
class FixtureTracker:
    """Records created during this process's lifetime."""

    config: Config
    created: dict[str, set[str]] = field(default_factory=dict)

    def _collection(self, path: str) -> str:
        """Normalize '/v1/vendors/123' and '/v1/vendors' to the same collection."""
        parts = [p for p in path.strip("/").split("/") if p]
        if parts and parts[-1].isdigit():
            parts = parts[:-1]
        return "/" + "/".join(parts)

    def record(self, path: str, record_id: Any, payload: Any = None) -> None:
        if record_id is None:
            return
        coll = self._collection(path)
        self.created.setdefault(coll, set()).add(str(record_id))
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "collection": coll,
            "id": str(record_id),
            "name": _extract_name(payload),
        }
        if self.config.artifact_log is None:
            return
        try:
            with paths.open_private_append(self.config.artifact_log) as fh:
                fh.write(json.dumps(entry) + "\n")
        except OSError:
            pass

    def owns(self, path: str) -> bool:
        parts = [p for p in path.strip("/").split("/") if p]
        if not parts or not parts[-1].isdigit():
            return False
        return parts[-1] in self.created.get(self._collection(path), set())

    def summary(self) -> dict[str, list[str]]:
        return {k: sorted(v) for k, v in sorted(self.created.items())}


# Buildium nests the people it creates: POST /v1/leases carries Tenants[] and
# Cosigners[], each with a FirstName, and each of those becomes a real person
# record. A top-level-only scan found no name on that payload at all and waved
# the whole lease through, tenants included. So the search descends.
#
# The caps keep an enormous or maliciously deep body from turning this into an
# unbounded traversal. Hitting one is reported, never silently treated as a
# clean payload — see _collect_names. Depth is set with room to spare: the
# deepest POST body in the spec that nests anything is /v1/bills/payments at 3,
# and a legitimate payload that read as unreadable would be refused against
# production for no reason.
_MAX_NAME_DEPTH = 6
_MAX_NAME_NODES = 512


def _collect_names(payload: Any) -> tuple[list[tuple[str, Any]], bool]:
    """Every human-readable label in `payload`, as (field path, value) pairs.

    Returns ``(names, truncated)``. Breadth-first, so a record's own top-level
    label is reported before the labels of things nested inside it, and
    NAME_FIELDS order decides within a single node. Field paths read like
    'Tenants[0].FirstName' so a refusal can say which value to fix.

    ``truncated`` is True when a cap was hit and part of the payload was never
    examined. The caller must not read that as "no unprefixed names here": it
    means "unknown", and the guard fails closed on it. Without that, burying a
    name past the node cap would be a way to walk an unprefixed record straight
    through the check.
    """
    found: list[tuple[str, Any]] = []
    queue: list[tuple[str, Any, int]] = [("", payload, 0)]
    visited = 0
    truncated = False

    while queue:
        prefix, node, depth = queue.pop(0)
        visited += 1
        if visited > _MAX_NAME_NODES:
            truncated = True
            break

        if isinstance(node, dict):
            # In any case: JSON binding commonly ignores it, so "name" may set
            # Name, and win over a prefixed "Name" given before it.
            labels = sorted(
                ((_NAME_RANK[str(key).lower()], key) for key in node
                 if str(key).lower() in _NAME_RANK), key=lambda pair: pair[0])
            for _rank, key in labels:
                value = node[key]
                # Null is no name. A number or "" is one that cannot carry the
                # prefix, and beside a prefixed sibling it was passed over.
                if value is not None and not isinstance(value, (dict, list)):
                    found.append((f"{prefix}{key}", value))
            children = [
                (f"{prefix}{key}.", value)
                for key, value in node.items()
                if isinstance(value, (dict, list))
            ]
        elif isinstance(node, list):
            # prefix ends in '.', so trimming it turns 'Tenants.' into
            # 'Tenants' before the index, giving 'Tenants[0].'.
            stem = prefix[:-1] if prefix.endswith(".") else prefix
            children = [
                (f"{stem}[{index}].", value)
                for index, value in enumerate(node)
                if isinstance(value, (dict, list))
            ]
        else:
            children = []

        if children and depth >= _MAX_NAME_DEPTH:
            truncated = True
        else:
            queue.extend((p, v, depth + 1) for p, v in children)

    return found, truncated


def _extract_name(payload: Any) -> str | None:
    """The single best label for `payload`, for the artifact log."""
    names, _ = _collect_names(payload)
    return str(names[0][1]) if names else None


# How to get past a fixtures-mode refusal, for both kinds of user: the
# variable for an MCP client's env block, the toggle for the Claude Desktop
# extension, which has no way to set a variable.
_OPEN_HINT = (
    "Set BUILDIUM_WRITE_MODE=open (in the Claude Desktop extension: turn on "
    "\"Allow changing records this session did not create\")"
)


def _parent_records(path: str) -> list[str]:
    """The existing records a POST to `path` would add to.

    '/v1/leases/123/renewals' -> ['/v1/leases/123']. Each is a path that
    FixtureTracker.owns understands, so the question "did we create it" is
    answered the same way as for an update.
    """
    parts = [p for p in path.split("?", 1)[0].strip("/").split("/") if p]
    return [
        "/" + "/".join(parts[: i + 1])
        for i, part in enumerate(parts)
        if part.isdigit()
    ]


# A prefix makes a record identifiable and removable. It does not unsend a
# message, so there is no harmless test version of these in a live account.
MESSAGE_PATHS = frozenset({"/v1/communications/emails", "/v1/communications/announcements"})

# Switches on other creates that do the same: SendWelcomeEmail on a lease,
# ShareWithRentalOwners on a request. ReplaceExistingOwnershipAccount is here
# because what it replaces is live.
REACHES_OUT = re.compile(r"Send|Notify|ShareWith|ReplaceExisting")


def _reaching_out(payload: Any) -> str | None:
    """The first such switch that is on, anywhere in the body."""
    pending = [payload]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if REACHES_OUT.match(str(key)) and value not in (None, False):
                    return str(key)
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return None


def check_write(
    method: str,
    path: str,
    body: Any,
    tracker: FixtureTracker,
    *,
    confirm: bool = False,
    declared_names: frozenset[str] | None = None,
    unknown_field: str | None = None,
) -> None:
    """Raise GuardViolation if this write is not permitted. Returns None if OK.

    `declared_names` is SpecIndex.name_fields for the endpoint: the name fields
    its body really has. Buildium has nowhere to keep any other, so a prefix in
    one does not make the record identifiable. None means the caller does not
    know, and every name found counts.

    `unknown_field` is SpecIndex.unknown_field for the body: the first thing in
    it the endpoint does not have. Off the sandbox it is refused, because every
    way of dressing up a body to look identifiable (a key spelled "Tenants[0]",
    "firstname" beside "FirstName", a look-alike letter) needs one.
    """
    method = method.upper()
    if method not in WRITE_METHODS:
        return

    # Deployment mode outranks write mode. In the read-only modes this refusal
    # is belt-and-braces: client.py blocks the same call at the transport layer
    # even if this check were removed.
    if not tracker.config.writes_allowed:
        if not request_permitted(tracker.config.mode, method, path):
            raise GuardViolation(
                f"{method} {path} refused: BUILDIUM_DEPLOYMENT_MODE is "
                f"{tracker.config.mode.value!r}, which permits reads only."
            )
        # A permitted file-download POST is not a "write" for fixture purposes.
        # Returning early matters: otherwise it falls through to the name-prefix
        # check below and gets refused for lacking a ZZ-MCPTEST- title.
        return

    mode = tracker.config.write_mode

    if method in DESTRUCTIVE_METHODS and not confirm:
        raise GuardViolation(
            f"DELETE {path} refused: destructive calls require confirm=true. "
            "Re-issue the call with confirm set once you are certain."
        )

    if mode == "open":
        return

    switch = None if tracker.config.is_sandbox else _reaching_out(body)
    if switch:
        raise GuardViolation(
            f"{method} {path} refused in 'fixtures' mode: {switch} is on, and on "
            f"{tracker.config.host} it reaches real people or replaces a live record, "
            f"which cannot be undone. Set it to false. {_OPEN_HINT} to use it "
            "deliberately."
        )

    prefix = tracker.config.fixture_prefix

    if method == "POST":
        # A download request is a POST that creates nothing. The read-only
        # modes return above; this is the same carve-out for the write-enabled
        # ones, which would otherwise refuse it below for having no name.
        if is_download_request_path(path):
            return

        # load_config never produces a blank prefix, but this is the check
        # that relies on it: every name starts with "", so a blank prefix
        # would wave any create through.
        if not prefix.strip():
            raise GuardViolation(
                f"POST {path} refused in 'fixtures' mode: the fixture prefix is "
                "empty, so no name could be checked against it. Set "
                "BUILDIUM_FIXTURE_PREFIX to a non-blank value."
            )

        if not tracker.config.is_sandbox and path in MESSAGE_PATHS:
            raise GuardViolation(
                f"POST {path} refused in 'fixtures' mode: it would send a message "
                f"to real people from {tracker.config.host}, and a prefix cannot "
                f"take that back. {_OPEN_HINT} to send messages deliberately."
            )

        # A renewal of a lease, a charge on it, a note on it: each changes a
        # record as surely as a PUT does, while carrying a perfectly good
        # prefixed name. Off the sandbox that record must be ours. In the
        # sandbox it may be anything, for the same reason nameless creates
        # are allowed there: the data is disposable.
        if not tracker.config.is_sandbox:
            for parent in _parent_records(path):
                if not tracker.owns(parent):
                    raise GuardViolation(
                        f"POST {path} refused in 'fixtures' mode: it adds to "
                        f"{parent}, which this process did not create, and on "
                        f"{tracker.config.host} that changes a live record. "
                        "Records created earlier in this run are listed by "
                        f"buildium_created_fixtures. {_OPEN_HINT} to work on "
                        "existing records."
                    )

        _require_known_fields(method, path, unknown_field, tracker)

        # Every label on the payload, not just the top-level one: creating a
        # lease creates its tenants, and an unprefixed tenant is exactly the
        # untagged record this mode exists to prevent.
        names, truncated = _collect_names(body)
        _require_prefix(method, path, names, prefix)

        if declared_names is not None:
            names = [(where, name) for where, name in names
                     if re.sub(r"\[\d+\]", "[]", where).lower() in declared_names]
            # The record's own name, where it has one: a work order is not
            # identified by the name of a task inside it.
            own = {where for where in declared_names if "." not in where}
            if own:
                names = [(where, name) for where, name in names if where.lower() in own]

        # Either nothing on this payload can carry the prefix, or the payload
        # was too big to finish reading and an unprefixed name could be hiding
        # in the part that was skipped. Both mean the same thing: this mode
        # cannot promise the resulting record is identifiable.
        #
        # Whether that is acceptable depends on where the record would land,
        # not on which mode was asked for. Pointing a production-mode server at
        # the sandbox is still the sandbox, and the data is still disposable.
        if (truncated or not names) and not tracker.config.is_sandbox:
            why = (
                "it is too large or deeply nested to check in full"
                if truncated
                else f"it has no name field carrying the {prefix!r} prefix"
            )
            raise GuardViolation(
                f"POST {path} refused in 'fixtures' mode: {why}, so the record "
                "it creates could not be guaranteed identifiable as test data "
                "or findable again for cleanup. Most Buildium write endpoints "
                "have no name field at all: charges, payments, journal entries, "
                "checks, notes. Against the sandbox those are allowed because "
                "the data is disposable, but this server is pointed at "
                f"{tracker.config.host}. {_OPEN_HINT} to create live records "
                "deliberately, and expect to clean up by hand."
            )
        return

    # PUT / PATCH / DELETE must target something we created this run.
    if not path.rsplit("/", 1)[-1].isdigit():
        raise GuardViolation(
            f"{method} {path} refused in 'fixtures' mode: it changes part of a record, "
            "and this mode only updates or deletes whole ones, so that what it touched "
            f"can be tracked. {_OPEN_HINT} to use it."
        )
    if not tracker.owns(path):
        raise GuardViolation(
            f"{method} {path} refused in 'fixtures' mode: this process did not "
            "create that record, so it will not modify or delete it. Records "
            "created earlier in this run are listed by buildium_created_fixtures. "
            f"{_OPEN_HINT} to operate on pre-existing records."
        )

    # Ours, and to stay findable as ours.
    if method == "DELETE":
        return
    _require_known_fields(method, path, unknown_field, tracker)
    names, _truncated = _collect_names(body)
    _require_prefix(method, path, names, prefix)
    # A PUT replaces the record: a name left out is a name removed.
    own = {where for where in declared_names or () if "." not in where}
    if (method == "PUT" and own and not tracker.config.is_sandbox
            and not any(where.lower() in own for where, _name in names)):
        raise GuardViolation(
            f"PUT {path} refused in 'fixtures' mode: it replaces the record, and has "
            f"no name, so the record would lose its {prefix!r} prefix. Include the "
            "name."
        )


def _require_known_fields(
    method: str, path: str, unknown_field: str | None, tracker: FixtureTracker
) -> None:
    if unknown_field is not None and not tracker.config.is_sandbox:
        raise GuardViolation(
            f"{method} {path} refused in 'fixtures' mode: {unknown_field} is not a "
            "field of this endpoint, so what Buildium would do with it is unknown. "
            "buildium_describe_endpoint lists the fields; names are case-sensitive "
            "here."
        )


def _require_prefix(
    method: str, path: str, names: list[tuple[str, Any]], prefix: str
) -> None:
    for field_path, name in names:
        if not (isinstance(name, str) and name.startswith(prefix)):
            raise GuardViolation(
                f"{method} {path} refused in 'fixtures' mode: {field_path} is "
                f"{name!r}, which must start with {prefix!r} so test data "
                f"stays identifiable and removable. Prefix it. {_OPEN_HINT} to "
                "work with real records."
            )
