"""The change log: what every write replaced, and how to put it back.

run.log says what was sent. That is not enough to undo anything, because a PUT
replaces a record and what it replaced is gone. So before each write this reads
the record, and puts it on disk with the write about to be sent. A second line
records the outcome. Both lines are append-only, and a write whose old state
cannot be read or stored is not sent.

An undo is an ordinary write. It goes through the same guard, is recorded the
same way, and can be undone.

This module decides and records. server.py sends.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import paths
from .config import Config
from .spec import SpecIndex

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

DONE, FAILED, UNKNOWN = "done", "failed", "unknown"


class NotRecorded(RuntimeError):
    """The state before a write could not be kept, so the write was not sent."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class CannotUndo(RuntimeError):
    """Why this change cannot be reversed. Nothing was sent."""


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------


class ChangeLog:
    """Append-only JSON lines: an intent per write, then its outcome."""

    def __init__(self, config: Config, scrub: Callable[[str], str] = lambda text: text):
        self.config = config
        self.path = config.change_log
        self._scrub = scrub
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, path: str) -> asyncio.Lock:
        """One write at a time to a record and what belongs to it. Otherwise the
        state read before one could be the state another is halfway through
        replacing."""
        record = re.match(r".*?/\d+(?=/|$)", path)
        return self._locks.setdefault(record[0] if record else path, asyncio.Lock())

    @contextmanager
    def sole_undo(self) -> Iterator[None]:
        """One undo at a time, among all the servers sharing this log. Two that
        each recreated a deleted record would make two of it."""
        assert self.path is not None
        if fcntl is None:  # Windows has no flock
            yield
            return
        with paths.open_private_append(self.path.with_name(self.path.name + ".lock")) as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise CannotUndo("Another undo is running. Try again when it has "
                                 "finished.") from exc
            yield

    @property
    def off(self) -> bool:
        """Turned off on purpose, rather than unable to write."""
        return self.path is None and not self.config.change_log_error

    def ensure_usable(self) -> None:
        if self.path is None and not self.off:
            raise NotRecorded(
                f"Not sent: the change log cannot be kept ({self.config.change_log_error}), "
                "so this could not be undone. Set BUILDIUM_STATE_DIR to a folder this "
                "server can write to, or BUILDIUM_CHANGE_LOG=off to make changes "
                "without a record of what they replaced.")

    @property
    def account(self) -> str:
        """Which Buildium account, without storing the client ID."""
        return hashlib.sha256(self.config.client_id.encode()).hexdigest()[:12]

    def begin(self, entry: dict[str, Any]) -> str:
        now = datetime.now(timezone.utc)
        change_id = f"{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        try:
            self._append({"id": change_id, "ts": now.isoformat(), "host": self.config.host,
                          "account": self.account, **entry})
        except OSError as exc:
            raise NotRecorded(
                f"Not sent: the record of what this replaces could not be written to "
                f"{self.path} ({exc.strerror or exc}), so it could not be undone."
            ) from exc
        return change_id

    def finish(self, change_id: str, outcome: dict[str, Any]) -> str | None:
        """Record how it went. The write has happened, so a failure to record it
        is returned to be reported, not raised."""
        try:
            self._append({"outcome_of": change_id,
                          "finished": datetime.now(timezone.utc).isoformat(), **outcome})
        except OSError as exc:
            return (f"The outcome could not be written to {self.path} "
                    f"({exc.strerror or exc}); it is listed as unknown.")
        return None

    def _append(self, line: dict[str, Any]) -> None:
        assert self.path is not None
        text = self._scrub(json.dumps(line, default=str)) + "\n"
        with paths.open_private_append(self.path) as fh:
            # A line cut short by a crash must not swallow this one.
            if not self._ends_cleanly():
                text = "\n" + text
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())

    def _ends_cleanly(self) -> bool:
        assert self.path is not None
        if not self.path.is_file() or self.path.stat().st_size == 0:
            return True
        with self.path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) == b"\n"

    def read(self) -> tuple[list[dict[str, Any]], int]:
        """Every change, oldest first, and how many lines could not be read."""
        changes: dict[str, dict[str, Any]] = {}
        unreadable = 0
        if self.path is None or not self.path.is_file():
            return [], 0
        with self.path.open(encoding="utf-8", errors="replace") as fh:
            for text in fh:
                if not text.strip():
                    continue
                try:
                    line = json.loads(text)
                    if "outcome_of" in line:
                        outcome = {k: v for k, v in line.items() if k in _OUTCOME}
                        changes[line["outcome_of"]].update(outcome)
                    elif _is_change(line):
                        # Until an outcome says otherwise, nobody knows.
                        changes[line["id"]] = {"result": UNKNOWN, **line}
                    else:
                        unreadable += 1
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    unreadable += 1
        for change in changes.values():
            undoes = changes.get(change.get("undoes") or "")
            if undoes is not None and change["result"] == DONE:
                undoes["undone_by"] = change["id"]
            elif undoes is not None and change["result"] == UNKNOWN:
                undoes["undo_unanswered"] = change["id"]
        # An undo that was itself undone leaves the first change standing.
        for change in changes.values():
            undo = changes.get(change.get("undone_by") or "")
            if undo is not None and self._stands_reversed(undo, changes):
                del change["undone_by"]
        return list(changes.values()), unreadable

    @staticmethod
    def _stands_reversed(change: dict[str, Any], changes: dict[str, dict[str, Any]]) -> bool:
        """Whether this change has been undone, following undos of undos."""
        reversed_, seen = False, set()
        while change.get("undone_by") and change["id"] not in seen:
            seen.add(change["id"])
            reversed_ = not reversed_
            change = changes[change["undone_by"]]
        return reversed_

    def get(self, change_id: str) -> dict[str, Any]:
        for change in self.read()[0]:
            if change["id"] == change_id:
                return change
        raise CannotUndo(f"There is no change {change_id!r} in {self.path}. "
                         "buildium_list_changes lists them.")


# What an outcome line may say. The rest of a change is what was intended.
_OUTCOME = frozenset({"result", "status", "error", "finished", "after", "after_error",
                      "created_path", "physical_file_name"})


def _is_change(line: Any) -> bool:
    return (isinstance(line, dict)
            and all(isinstance(line.get(k), str) for k in
                    ("id", "ts", "host", "account", "method", "path"))
            and line["path"].startswith("/")
            and all(line.get(k) is None or isinstance(line[k], str)
                    for k in ("undoes", "saved_file", "state_path")))


# ---------------------------------------------------------------------------
# Where the state a write replaces can be read
# ---------------------------------------------------------------------------

# Creates that overwrite: what was there before matters as it does for a PUT.
_UPSERT = re.compile(r"/customfields/entityType/[^/]+/entityId/[^/]+/values$")

# Request fields that make something happen rather than say what the record is.
# Sent again by an undo, they would make it happen again.
_HAPPENS_ONCE = re.compile(r"Message$|Send|Notify")

# Requests that switch a record's state, and the request that switches it back.
_OPPOSITE = {"inactivationrequest": "reactivationrequest",
             "reactivationrequest": "inactivationrequest"}

_UPLOAD = re.compile(r"/(files|images)/uploads$")
_STORED_FILE = re.compile(r"/(?:files|images)/\d+$")


# What a PUT may bring into being. Anywhere else, finding nothing means the
# record could not be read, not that there is none.
_MADE_BY_PUT = re.compile(r"/(listing|meterreadings/summary)$")


def may_be_absent(method: str, path: str) -> bool:
    return method == "PUT" and _MADE_BY_PUT.search(path) is not None


def is_upsert(path: str) -> bool:
    return _UPSERT.search(path) is not None


def is_stored_file(path: str) -> bool:
    return _STORED_FILE.search(path) is not None


def state_path(index: SpecIndex, method: str, path: str) -> str | None:
    """What to GET to see the state this write is about to replace.

    None for a plain create, which replaces nothing, and where Buildium offers
    no way to look.
    """
    parent, _, last = path.rpartition("/")
    if method == "POST":
        if last in _OPPOSITE:
            return parent
        return path if is_upsert(path) else None
    if index.resolve_path("GET", path):
        return path
    # An edit without a GET of its own: a payment is read as the transaction it
    # is, and the order of the images from the list of them.
    if last == "order":
        return parent if index.resolve_path("GET", parent) else None
    record = re.sub(r"/[a-z]+/(\d+)$", r"/transactions/\1", path)
    return record if index.resolve_path("GET", record) else None


def state_query(method: str, path: str, query: dict[str, Any], body: Any) -> dict[str, Any]:
    """The query that read needs. Only meter readings have one."""
    if not path.endswith("/meterreadings/summary"):
        return {}
    body = body if isinstance(body, dict) else {}
    found = {"readingdate": query.get("readingdate") or body.get("ReadingDate"),
             "metertype": query.get("metertype") or body.get("MeterType")}
    return {k: v for k, v in found.items() if v}


def created_path(index: SpecIndex, path: str, body: Any, reply: Any) -> str | None:
    """The address of the record a create made, if it can be deleted there."""
    if not isinstance(reply, dict):
        return None
    record_id = reply.get("Id")
    if path.endswith("/moveouts"):
        record_id = reply.get("TenantId") or (body or {}).get("TenantId")
    if record_id is None:
        return None
    parent = path
    if re.search(r"/customfields/entityType/[^/]+/definitions$", path):
        parent = "/v1/customfields/definitions"
    candidate = f"{parent}/{record_id}"
    return candidate if index.resolve_path("DELETE", candidate) else None


# ---------------------------------------------------------------------------
# Turning a record that was read into a body that can be sent
# ---------------------------------------------------------------------------

# Buildium's requests and replies name some things differently. Where the
# request name is not found in the record, these are looked at, then the rules
# in _source.
_RENAMED = {
    "Amount": ("TotalAmount",),
    "ApplicantGroupStatus": ("ApplicationGroupStatus",),
    "TaxPayerType": ("TaxPayerIdType",),
    "PropertyManagerId": ("RentalManager.Id", "AssociationManager.Id"),
    "PayeeUserId": ("Payee.Id",),
    "SubCategoryId": ("Category.SubCategory.Id",),
    "TotalChecksAndWithdrawals": ("StatementBalance.TotalChecksAndWithdrawals",),
    "TotalDepositsAndAdditions": ("StatementBalance.TotalDepositsAndAdditions",),
    "EndingBalance": ("StatementBalance.EndingBalance",),
}
_PHONE_TYPES = {"Home": "Home", "Office": "Work", "Work": "Work", "Cell": "Mobile",
                "Mobile": "Mobile", "Fax": "Fax"}

# Buildium shows these with most of the digits hidden. Sent back, the asterisks
# would become the value.
_SENSITIVE = re.compile(r"tax(payer)?id|accountnumber|routing|ssn", re.I)
_MASKED = re.compile(r"\*|•|[xX]{3,}|^[xX]+-")

_MISSING = object()


def _is_masked(name: str, value: Any) -> bool:
    return (isinstance(value, str) and _SENSITIVE.search(name) is not None
            and _MASKED.search(value) is not None)


def _dig(record: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if record is None:
            return None
        if not isinstance(record, dict) or part not in record:
            return _MISSING
        record = record[part]
    return record


def _source(name: str, record: dict[str, Any]) -> Any:
    """The value in `record` of the field a request calls `name`."""
    unmasked = record.get(f"{name}Unmasked")
    if unmasked:
        return unmasked
    if name in record:
        return record[name]
    folded = {str(key).lower(): value for key, value in record.items()}
    if name.lower() in folded:
        return folded[name.lower()]
    for dotted in _RENAMED.get(name, ()):
        value = _dig(record, dotted)
        if value is not _MISSING:
            return value
    # CategoryId is Category.Id, and PropertyIds is Properties[].Id.
    if name.endswith("Ids"):
        stem = name[:-3].lower()
        for plural in (stem + "s", stem[:-1] + "ies"):
            rows = folded.get(plural)
            if isinstance(rows, list):
                return [row.get("Id") for row in rows if isinstance(row, dict)]
    elif name.endswith("Id"):
        value = folded.get(name[:-2].lower(), _MISSING)
        if value is None:
            return None
        if isinstance(value, dict) and "Id" in value:
            return value["Id"]
    return _MISSING


def _outline(index: SpecIndex, schema: Any, depth: int = 3) -> Any:
    """An empty record of this shape, to ask which fields a reading can show."""
    properties, items, _open = index.shape(schema)
    if items is not None:
        return []
    if not properties or not depth:
        return None
    return {name: _outline(index, child, depth - 1) for name, child in properties.items()}


def rebuild(index: SpecIndex, schema: Any, record: Any, where: str = "",
            missing: list[str] | None = None, shown: Any = None) -> Any:
    """`record`, as the request body that would write it.

    Fields the request has and a reading cannot show are added to `missing`,
    and left out. `shown` is the schema of the reading: a field it has and the
    record does not is empty, which is something to restore, not unknown.
    """
    missing = missing if missing is not None else []
    properties, items, _open = index.shape(schema)
    shown_properties, shown_items, _open = index.shape(shown)
    if items is not None:
        rows = record if isinstance(record, list) else []
        return [rebuild(index, items, row, f"{where}[{i}]", missing, shown_items)
                for i, row in enumerate(rows)]
    if not properties or record is None:
        return _as_number(index, schema, record)
    if isinstance(record, list):
        if set(properties) & {"Home", "Work", "Mobile", "Fax"}:
            return _phones(record, where, missing)
        # The whole record is a list, of a property's vendors or its images, and
        # the request is one list of their IDs.
        ids = [row.get("Id") for row in record if isinstance(row, dict)]
        return {name: ids for name in properties if name.endswith("Ids")}
    if not isinstance(record, dict):
        return record
    outline = _outline(index, shown) if shown_properties else {}
    out = {}
    for name, child in properties.items():
        path = f"{where}.{name}" if where else name
        value = _source(name, record)
        if value is _MISSING and _source(name, outline) is not _MISSING:
            value = None
        if value is not _MISSING and not _is_masked(name, value):
            value = rebuild(index, child, value, path, missing, shown_properties.get(name))
            if value is not _MISSING:
                out[name] = value
                continue
        missing.append(path)
    return out


def _as_number(index: SpecIndex, schema: Any, value: Any) -> Any:
    """`value`, where the request wants a number and the record has text."""
    if isinstance(value, str) and index.kind(schema) in ("integer", "number"):
        try:
            return int(value) if value.isdigit() else float(value)
        except ValueError:
            return _MISSING
    return value


def _phones(rows: list[Any], where: str, missing: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for row in rows:
        kind = row.get("Type") if isinstance(row, dict) else None
        name = _PHONE_TYPES.get(str(kind))
        if name is None or name in out:
            missing.append(f"{where} ({kind})")
        else:
            out[name] = row.get("Number")
    return out


_EMPTY = (None, "", [], {})


def _settle(wanted: Any, now: Any) -> Any:
    """`wanted`, saying null only where there is something to clear.

    A null for a field that is already empty changes nothing, and Buildium
    rejects it for some.
    """
    if not isinstance(wanted, dict):
        return wanted
    now = now if isinstance(now, dict) else {}
    out = {}
    for name, value in wanted.items():
        current = now.get(name)
        if value is None and current in _EMPTY:
            continue
        out[name] = _settle(value, current)
    # What the record did not have, and has now.
    for name, current in now.items():
        if name not in wanted and current not in _EMPTY:
            out[name] = None
    return out


# ---------------------------------------------------------------------------
# Comparing two readings of a record
# ---------------------------------------------------------------------------

# Buildium's own bookkeeping. It moves without anybody changing the record.
_VOLATILE = re.compile(r"^(LastUpdated\w*|LastModified\w*|Href|\w*Url)$")


def differences(a: Any, b: Any, where: str = "") -> list[tuple[str, Any, Any]]:
    """(field, value in a, value in b) wherever the two disagree."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for name in [*a, *(k for k in b if k not in a)]:
            if not _VOLATILE.match(str(name)):
                out += differences(a.get(name), b.get(name),
                                   f"{where}.{name}" if where else str(name))
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [d for i, (x, y) in enumerate(zip(a, b))
                for d in differences(x, y, f"{where}[{i}]")]
    # Buildium shows an empty field now as null, now as an empty list or text.
    if a == b or (a in _EMPTY and b in _EMPTY):
        return []
    return [(where or "the record", a, b)]


# ---------------------------------------------------------------------------
# Working out the reverse of a change
# ---------------------------------------------------------------------------


@dataclass
class Plan:
    """The write that reverses a change."""

    method: str
    path: str
    query: dict[str, Any] = field(default_factory=dict)
    body: Any = None
    # Fields that will not come back, and what else to know first.
    not_restorable: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # A stored file to send again, or the name of an uploaded one to look for.
    saved_file: str | None = None
    find_upload: str | None = None


# A change whose old values are recorded, and whose reverse is a judgement.
BY_HAND = ("The old values are in the change log, under `before`, but Buildium reads "
           "them back in a different form than it takes them, so putting them back is "
           "to be done by hand")


def plan_undo(index: SpecIndex, change: dict[str, Any], now: Any = None) -> Plan:
    """How to reverse `change`. `now` is the record as it is, if it was read.

    Raises CannotUndo with the reason.
    """
    method, path = change["method"], change["path"]
    before = change.get("before")
    if change["result"] == FAILED:
        raise CannotUndo("Buildium refused this change, so there is nothing to undo.")
    last = path.rpartition("/")[2]

    if method == "POST":
        if last in _OPPOSITE:
            return _plan_switch(path, last, before)
        if is_upsert(path):
            return _plan_edit(index, change, now)
        return _plan_uncreate(index, change)

    if method == "DELETE":
        return _plan_recreate(index, change)

    if before is None:
        # The edit created it: a listing, or a set of meter readings.
        if "before" in change and may_be_absent(method, path):
            return Plan("DELETE", path, change.get("state_query") or {},
                        notes=["There was nothing here before, so undoing deletes it."])
        raise CannotUndo("What was here before is not in the change log.")
    if last != "order" and change.get("state_path") != path:
        raise CannotUndo(f"{BY_HAND}.")
    return _plan_edit(index, change, now)


def _plan_switch(path: str, last: str, before: Any) -> Plan:
    was_active = before.get("IsActive") if isinstance(before, dict) else None
    if was_active is (last == "reactivationrequest"):
        raise CannotUndo("It was already in that state, so the change did nothing.")
    return Plan("POST", path.removesuffix(last) + _OPPOSITE[last])


def _plan_edit(index: SpecIndex, change: dict[str, Any], now: Any) -> Plan:
    resolved = index.resolve_path(change["method"], change["path"])
    if resolved is None:
        raise CannotUndo(f"{change['method']} {change['path']} is not in this version's "
                         "Buildium spec.")
    schema = index.body_schema(resolved[0])
    missing: list[str] = []
    now = now if now is not None else change.get("after")
    shown = _shown(index, change.get("state_path") or change["path"])
    wanted = rebuild(index, schema, change["before"], missing=missing, shown=shown)
    current = rebuild(index, schema, now, shown=shown) if now is not None else {}
    sent = change.get("body")

    if isinstance(wanted, list):
        # Custom field values: the ones that were added are cleared.
        had = {row.get("DefinitionId") for row in wanted}
        wanted += [{**row, "RawValue": None} for row in current
                   if row.get("DefinitionId") not in had]
        return Plan("POST", change["path"], body=wanted)

    body = _settle(wanted, current)
    if change["method"] == "PATCH":
        # A PATCH touches only what it names, and so does its reverse.
        keys = set(sent) if isinstance(sent, dict) else set()
        body = {k: v for k, v in body.items() if k in keys}
        missing = [m for m in missing if re.split(r"[.\[ ]", m)[0] in keys]
    if not body:
        raise CannotUndo("Buildium does not show the fields this changed, so what they "
                         f"were is not known: {', '.join(missing) or 'none are recorded'}.")

    notes = []
    posted = [name for name in missing if _HAPPENS_ONCE.match(name)
              and _dig(sent, name) not in (_MISSING, None, False)]
    if posted:
        notes.append(f"{', '.join(posted)} was acted on when the change was made, and an "
                     "undo cannot take that back. It is not sent again.")
    missing = [name for name in missing if not _HAPPENS_ONCE.match(name)]
    kept = _keep_unreadable(body, sent, missing)
    if kept:
        notes.append(f"Buildium does not show {', '.join(kept)} in full, so the undo "
                     "leaves what the edit set.")
    lost = [name for name in missing if name not in kept]
    if lost and change["method"] == "PUT":
        notes.append(f"Buildium does not show {', '.join(lost)} in full, so if there was "
                     "a value, neither the edit nor this undo carries it. Check it in "
                     "Buildium.")
    return Plan(change["method"], change["path"], change.get("query") or {}, body,
                not_restorable=missing, notes=notes)


def _shown(index: SpecIndex, path: str) -> Any:
    resolved = index.resolve_path("GET", path)
    return index.reply_schema(resolved[0]) if resolved else None


def _keep_unreadable(body: dict[str, Any], sent: Any, missing: list[str]) -> list[str]:
    """Carry over what the edit sent for fields that cannot be read.

    Left out of a PUT they would be cleared, which is neither the old value nor
    the new one.
    """
    kept = []
    for name in missing:
        parts = name.split(".")
        if "[" in name or " " in name:
            continue
        value = _dig(sent, name)
        if value is _MISSING or value is None:
            continue
        node = body
        for part in parts[:-1]:
            child = node.get(part)
            node = node.setdefault(part, {}) if child is None else child
        node[parts[-1]] = value
        kept.append(name)
    return kept


def _plan_uncreate(index: SpecIndex, change: dict[str, Any]) -> Plan:
    path = change["path"]
    uploaded = _UPLOAD.search(path)
    if uploaded:
        parent = path.removesuffix("/uploads")
        if not (index.resolve_path("GET", parent)
                and index.resolve_path("DELETE", f"{parent}/1")):
            raise CannotUndo("Buildium's API cannot delete a file from here. Delete it in "
                             "Buildium itself.")
        return Plan("DELETE", parent, find_upload=change.get("physical_file_name") or "")
    if change["result"] == UNKNOWN:
        raise CannotUndo("It is not known whether this was created, or under which ID. "
                         "Look for it in Buildium.")
    created = change.get("created_path")
    if created:
        return Plan("DELETE", created)
    raise CannotUndo(_no_delete(index, change))


def _no_delete(index: SpecIndex, change: dict[str, Any]) -> str:
    """Why a create stays, and the nearest thing to undoing it."""
    reason = "Buildium's API cannot delete this kind of record."
    after = change.get("after")
    record_id = after.get("Id") if isinstance(after, dict) else None
    if record_id is not None:
        address = f"{change['path']}/{record_id}"
        if index.resolve_path("PUT", address):
            return f"{reason} It can be edited, at {address}, or deleted in Buildium itself."
    return f"{reason} Remove or reverse it in Buildium itself."


def _plan_recreate(index: SpecIndex, change: dict[str, Any]) -> Plan:
    path, before = change["path"], change.get("before")
    if before is None:
        raise CannotUndo("What was deleted is not in the change log.")
    if change.get("saved_file"):
        parent = path.rpartition("/")[0] + "/uploads"
        return Plan("POST", parent, saved_file=change["saved_file"],
                    body=rebuild(index, _post_schema(index, parent), before),
                    notes=["The file is uploaded again, under a new ID."])
    if is_stored_file(path):
        raise CannotUndo("There was no file here to keep a copy of, only a link.")
    missing: list[str] = []
    shown = _shown(index, change.get("state_path") or path)
    in_place = index.resolve_path("PUT", path)
    if in_place and not re.search(r"/\d+$", path):
        body = rebuild(index, index.body_schema(in_place[0]), before, missing=missing,
                       shown=shown)
        return Plan("PUT", path, body=_settle(body, None), not_restorable=missing)

    parent = path.rpartition("/")[0]
    notes = ["It is created again, under a new ID. Anything that pointed to the old one "
             "still does."]
    if parent == "/v1/customfields/definitions":
        parent = f"/v1/customfields/entityType/{before.get('EntityTypeName')}/definitions"
        notes.append("The values records had in this field are gone, and do not come back.")
    schema = _post_schema(index, parent)
    body = rebuild(index, schema, before, missing=missing, shown=shown)
    return Plan("POST", parent, body=_settle(body, None), not_restorable=missing, notes=notes)


def _post_schema(index: SpecIndex, path: str) -> Any:
    resolved = index.resolve_path("POST", path)
    if resolved is None:
        raise CannotUndo("Buildium has no way to create this again.")
    return index.body_schema(resolved[0])


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def _files_dir() -> Path:
    folder = paths.deleted_files_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        folder.chmod(0o700)  # one that was already there; the names say a lot
    return folder


def keep_file(record: Any, data: bytes) -> str:
    """Store the bytes of a file about to be deleted. Returns the copy's name."""
    name = (record or {}).get("PhysicalFileName") or (record or {}).get("Title") or "file"
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(name))[-100:].lstrip(".") or "file"
    target = _files_dir() / f"{secrets.token_hex(6)}-{safe}"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    return target.name


def kept_file(name: str) -> tuple[bytes, str]:
    """A copy's bytes, and the name the file had.

    Only from the folder the copies are in. The name comes from the log, and an
    edited one must not turn an undo into an upload of some other file.
    """
    target = paths.deleted_files_dir() / name
    if Path(name).name != name or target.is_symlink() or not target.is_file():
        raise CannotUndo(f"There is no copy of the deleted file named {name!r} in "
                         f"{paths.deleted_files_dir()}.")
    return target.read_bytes(), name.split("-", 1)[-1]


def drop_file(name: str) -> None:
    """Remove the copy of a file that was not deleted after all."""
    with contextlib.suppress(OSError):
        (paths.deleted_files_dir() / Path(name).name).unlink()


# ---------------------------------------------------------------------------
# Showing it
# ---------------------------------------------------------------------------

_HIDE = re.compile(r"AccountNumberUnmasked|RoutingNumber|TaxPayerId|TaxId|SSN", re.I)


def presentable(value: Any, name: str = "", bank: bool = False) -> Any:
    """`value` for showing: account, routing and tax numbers but for the end.

    The log has them whole, because putting one back needs all of it. `bank`
    says that AccountNumber is a bank's, not a ledger account's.
    """
    if isinstance(value, dict):
        bank = bank or "RoutingNumber" in value or "AccountNumberUnmasked" in value
        return {k: presentable(v, str(k), bank) for k, v in value.items()}
    if isinstance(value, list):
        return [presentable(v, name, bank) for v in value]
    hide = _HIDE.fullmatch(name) or (bank and name == "AccountNumber")
    if hide and isinstance(value, (str, int)) and value and not _MASKED.search(str(value)):
        return "*" * max(len(str(value)) - 4, 4) + str(value)[-4:]
    return value
