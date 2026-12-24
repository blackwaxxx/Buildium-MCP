"""Make every kind of change in a real Buildium sandbox, undo it, and look.

    .venv/bin/python tests/undo_live.py --check      # the keys, and nothing else
    .venv/bin/python tests/undo_live.py              # everything
    .venv/bin/python tests/undo_live.py --only lease # one group, after a full run

Offline tests can show that an undo sends what it should. Only Buildium can show
that the record comes back. So for each record it can edit, this reads it, edits
it through the server's own tools, undoes that, reads it again, and compares:
once with an edit that keeps the other fields and once with one that leaves them
out.

SAFETY
  - keys come from .env.sandbox only. Blank ones, or ones also in .env, stop it.
  - the host must be the sandbox's.
  - it changes only records it created, and builds a property, lease, association
    and bank account of its own to do that in. A sandbox cannot be reset.
  - nothing that sends a message is called, and no switch that would is on. Tasks
    need somebody to be assigned to, and go to the account's first active user.

Groups run side by side in their own processes, three at a time. What each did is
in sandbox-state/, with a change log of its own.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

STATE = ROOT / "sandbox-state"
SANDBOX = "https://apisandbox.buildium.com"
P = "ZZ-MCPTEST-"
TODAY = date.today()
ADDRESS = {"AddressLine1": "1 Test Way", "City": "Boston", "State": "MA",
           "PostalCode": "02110", "Country": "UnitedStates"}
AT_ONCE = 3  # five went over the rate limit, ten requests a second

# Not called, whatever else runs. Everything else without a result is reported
# as missing, not as skipped.
NEVER = [
    (r"/communications/(emails|announcements)", "messages people, and cannot be recalled"),
    (r"/retailcashusers/", "enrols a person with an outside payment service"),
    (r"/finalizerequest$", "closes a reconciliation for good"),
    (r"/administration/", "a setting of the whole account, not a record of ours"),
    (r"/(rentals|associations)/appliances", "retired by Buildium on 2026-10-19"),
    (r"/applications/", "needs a rental application, which only an applicant can submit"),
    (r"/tasks/[^/]+/history/[^/]+$",
     "posts a message to a task, which may tell the people on it"),
    (r"/contributiondata$", "needs a contribution request made in Buildium itself"),
]
MESSAGES = re.compile(r"Send|Notify|ShareWith|ReplaceExisting")


class Stop(SystemExit):
    pass


def load_keys(group: str = "shared") -> None:
    """Put the sandbox configuration, and only that, in the environment."""
    path = ROOT / ".env.sandbox"
    keys = dotenv_values(path) if path.is_file() else {}
    production = dotenv_values(ROOT / ".env") if (ROOT / ".env").is_file() else {}
    for name in ("BUILDIUM_CLIENT_ID", "BUILDIUM_CLIENT_SECRET"):
        if not (keys.get(name) or "").strip():
            raise Stop(f"{name} is blank in {path}. Paste the sandbox key there.")
        if keys[name] == production.get(name):
            raise Stop(f"{name} in {path} is the same as in .env, which is production. "
                       "The sandbox is a separate account with keys of its own.")
    if (keys.get("BUILDIUM_BASE_URL") or SANDBOX).rstrip("/") != SANDBOX:
        raise Stop(f"BUILDIUM_BASE_URL in {path} is not {SANDBOX}.")
    for name in [n for n in os.environ if n.startswith("BUILDIUM_")]:
        del os.environ[name]
    own = STATE / f"log-{group}"  # undos that share a log wait for each other
    own.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.environ.update(
        BUILDIUM_CLIENT_ID=keys["BUILDIUM_CLIENT_ID"].strip(),
        BUILDIUM_CLIENT_SECRET=keys["BUILDIUM_CLIENT_SECRET"].strip(),
        BUILDIUM_BASE_URL=SANDBOX, BUILDIUM_DEPLOYMENT_MODE="sandbox",
        BUILDIUM_WRITE_MODE="open", BUILDIUM_STATE_DIR=str(own),
        BUILDIUM_DOWNLOAD_DIR=str(STATE / "downloads"))
    from buildium_mcp import paths
    paths.env_file_candidates = lambda: []  # not .env, which is production


class Live:
    def __init__(self, group: str, ctx: dict[str, Any]):
        from buildium_mcp import changes, runtime, server
        self.server, self.changes = server, changes
        self.rt = runtime.get_runtime()
        if not self.rt.config.is_sandbox or self.rt.config.base_url != SANDBOX:
            raise Stop("not the sandbox")
        self.group, self.ctx = group, ctx
        self.results: list[dict[str, Any]] = []
        self.mine: set[str] = set(ctx.get("mine", []))

    # -- plumbing ----------------------------------------------------------------

    def note(self, op: str, state: str, detail: Any = "") -> None:
        self.results.append({"op": op, "state": state, "detail": detail, "group": self.group})
        print(f"  {state.upper():9} {op}  {str(detail)[:300]}", flush=True)

    def key(self, method: str, path: str) -> str:
        found = self.rt.index.resolve_path(method, path)
        return found[0].key if found else f"{method} {path}"

    def _allowed(self, method: str, path: str, body: Any) -> None:
        for pattern, why in NEVER:
            if re.search(pattern, path):
                raise Stop(f"{method} {path}: {why}")
        ids = re.findall(r"/(\d+)", path)
        if ids and ids[0] not in self.mine:
            raise Stop(f"{method} {path}: record {ids[0]} is not ours")
        pending = [body]
        while pending:
            node = pending.pop()
            if isinstance(node, dict):
                for k, v in node.items():
                    if MESSAGES.match(k) and v not in (None, False):
                        raise Stop(f"{method} {path}: {k} is on")
                pending += node.values()
            elif isinstance(node, list):
                pending += node

    async def get(self, path: str, **query: Any) -> Any:
        for attempt in range(3):
            result = await self.server.get_endpoint(path, query=query or None)
            if result["ok"] or result.get("status") not in (429, 500, 502, 503, None):
                break
            await asyncio.sleep(2 + 3 * attempt)
        return result.get("data") if result["ok"] else None

    async def is_gone(self, path: str, **query: Any) -> bool:
        """A 404, and nothing else. An error is no proof of absence."""
        for _ in range(4):
            result = await self.server.get_endpoint(path, query=query or None)
            if result["ok"]:
                return False
            if result.get("status") == 404:
                return True
            await asyncio.sleep(3)
        return False

    def mistake(self, method: str, path: str, body: Any) -> str | None:
        """What is wrong with a request of this script's, by Buildium's own spec. A
        refusal by Buildium should mean something about Buildium."""
        found = self.rt.index.resolve_path(method, path)
        if found is None:
            return "no such request"
        if body is None:
            return None
        index, schema = self.rt.index, self.rt.index.body_schema(found[0])
        unknown = index.unknown_field(found[0], body)
        if unknown:
            return f"{unknown} is not a field"
        pending = [("", schema, body)]
        while pending:
            where, node, value = pending.pop()
            properties, items, _open = index.shape(node)
            if isinstance(value, list):
                pending += [(f"{where}[{i}]", items, v) for i, v in enumerate(value)]
            elif isinstance(value, dict):
                lacking = [n for n in self._required(node) if value.get(n) is None]
                # An edit's are read from Buildium, which is then the one to ask.
                if lacking and method == "POST":
                    return f"{where or 'the body'} lacks {', '.join(sorted(lacking))}"
                pending += [(f"{where}.{k}", properties.get(k), v) for k, v in value.items()]
            elif isinstance(value, str) and index.values(node) and (
                    value not in index.values(node)):
                return f"{where} cannot be {value!r}"
        return None

    async def write(self, method: str, path: str, body: Any = None, *,
                    quiet: bool = False, query: Any = None) -> dict[str, Any]:
        self._allowed(method, path, body)
        wrong = self.mistake(method, path, body)
        if wrong:
            self.note(self.key(method, path), "failed", f"a mistake in this script: {wrong}")
            return {"ok": False, "error": wrong}
        result = await self.server.call_endpoint(
            method, path, query=query, body=body, confirm=True)
        if not result["ok"] and not (quiet and result.get("status") == 422):
            self.note(self.key(method, path), "refused", result["error"])
        return result

    async def create(self, path: str, body: Any, *, name: str | None = None,
                     quiet: bool = False) -> Any:
        """Create a record of ours. Returns it, or None."""
        result = await self.write("POST", path, body)
        if not result["ok"]:
            return None
        data = result.get("data")
        first = (data[0] if data else {}) if isinstance(data, list) else data
        first = first if isinstance(first, dict) else {}
        if isinstance(first, dict) and first.get("Id") is not None:
            self.mine.add(str(first["Id"]))
            if name:
                self.ctx[name] = first["Id"]
        if not quiet:
            self.note(self.key("POST", path), "passed", {"undo": result["change"]["undo"][:90]})
        if "Id" not in first and "/moveouts" not in path:
            self.note(self.key("POST", path), "failed", "the answer has no Id")
            return None
        return {"record": first, "change": result["change"], "all": data}

    def changed(self, a: Any, b: Any) -> list[tuple[str, Any, Any]]:
        """Differences, but for the IDs of rows, which are new each time it is saved."""
        return [d for d in self.changes.differences(a, b) if not d[0].endswith("].Id")]

    # -- the checks ----------------------------------------------------------------

    async def _undo(self, op: str, change: dict[str, Any], what: str) -> dict[str, Any] | None:
        if change["undo"] != "available":
            self.note(op, "no-undo", {"edit": what, "why": change["undo"]})
            return None
        preview = await self.server.undo_change(change["id"])
        if not preview["ok"] or preview["applied"]:
            self.note(op, "failed", {"edit": what, "preview": preview.get("error", "applied")})
            return None
        result = await self.server.undo_change(change["id"], confirm=True)
        if not result["ok"]:
            self.note(op, "failed", {"edit": what, "undo": result["error"]})
            return None
        return result

    def _body(self, method: str, path: str, record: Any) -> tuple[dict[str, Any], Any]:
        """The record as the request that writes it, and that request's schema."""
        endpoint = self.rt.index.resolve_path(method, path)[0]
        schema = self.rt.index.body_schema(endpoint)
        body = self.changes.view(self.rt.index, {
            "method": method, "path": path,
            "state_path": self.changes.state_path(self.rt.index, method, path)}, record)
        return self.changes.fit(self.changes._settle(body, None), record), schema

    def _required(self, schema: Any) -> set[str]:
        names, pending = set(), [schema]
        while pending:
            node = self.rt.index._follow(pending.pop())
            names |= set(node.get("required") or [])
            pending += node.get("allOf") or []
        return names

    async def edit(self, path: str, change: dict[str, Any], *, method: str = "PUT",
                   also: dict[str, Any] | None = None) -> None:
        """Edit, undo, compare. `also` is what the request needs and a reading
        does not give."""
        op = self.key(method, path)
        state = self.changes.state_path(self.rt.index, method, path)
        for what in ("keeping the rest",) if method == "PATCH" else (
                "keeping the rest", "leaving the rest out"):
            before = await self.get(state)
            if before is None:
                self.note(op, "failed", f"{state} cannot be read")
                return
            full, schema = self._body(method, path, before)
            if method == "PATCH":
                body = change
            elif what == "keeping the rest":
                body = {**full, **(also or {}), **change}
            else:
                needed = self._required(schema)
                body = {**{k: v for k, v in full.items() if k in needed},
                        **(also or {}), **change}
            made = await self.write(method, path, body, quiet=what == "leaving the rest out")
            if not made["ok"]:
                if what == "leaving the rest out" and made.get("status") == 422:
                    self.note(op, "required", made["error"][-260:])
                continue
            edited = await self.get(state)
            touched = [f for f, _a, _b in self.changed(before, edited)]
            if not touched:
                self.note(op, "failed", {"edit": what, "problem": "the edit changed nothing"})
                continue
            result = await self._undo(op, made["change"], what)
            if result is None:
                continue
            now = await self.get(state)
            left = ([("the record", None, "could not be read")] if now is None
                    else self.changed(now, before))
            # What it said it could not put back is not a broken promise.
            stated = left and result.get("not_restored") and result["matches_original"] is not True
            self.note(op, "stated" if stated else "failed" if left else "passed", {
                "edit": what, "touched": touched[:12],
                **({"not_back": left[:6]} if left else {}),
                **({"not_restored": result["not_restored"]} if result.get("not_restored")
                   else {})})

    async def create_and_undo(self, path: str, body: Any) -> None:
        """For what Buildium can delete: create, undo, see that it is gone."""
        op = self.key("POST", path)
        made = await self.create(path, body, quiet=True)
        if made is None:
            return
        address = self.rt.changes.get(made["change"]["id"]).get("created_path")
        if await self._undo(op, made["change"], "create") is None:
            return
        gone = await self.is_gone(address)
        self.note(op, "passed" if gone else "failed", {"edit": "create", "gone": gone})

    async def delete_and_undo(self, path: str, new_parent: str | None = None) -> None:
        """Delete, undo, and compare what comes back but for its ID."""
        op = self.key("DELETE", path)
        before = await self.get(path)
        made = await self.write("DELETE", path)
        if not made["ok"]:
            return
        result = await self._undo(op, made["change"], "delete")
        if result is None:
            return
        address = path
        if result.get("new_id"):
            self.mine.add(str(result["new_id"]))
            address = f"{new_parent or path.rpartition('/')[0]}/{result['new_id']}"
        back = await self.get(address)
        # Its own ID, and those of the rows in it, are new.
        left = [("the record", before, None)] if back is None else [
            d for d in self.changes.differences(before, back)
            if d[0] != "Id" and not d[0].endswith("].Id")]
        self.note(op, "failed" if left else "passed", {"edit": "delete", "not_back": left[:6]})

    async def notes(self, parent: str) -> None:
        made = await self.create(f"{parent}/notes", {"Note": f"{P}note"})
        address = f"{parent}/notes/{made['record']['Id']}" if made else ""
        if made and self.rt.index.resolve_path("PUT", address):  # an applicant's has none
            await self.edit(address, {"Note": f"{P}edited"})

    async def upload(self, path: str, data: bytes, name: str, **kw: Any) -> dict[str, Any] | None:
        self._allowed("POST", path, None)
        source = STATE.parent / "sandbox-state-files"
        source.mkdir(exist_ok=True)
        (source / name).write_bytes(data)
        result = await self.server.upload_file(
            str(source / name), f"{P}{name}", self.ctx["file_category"], upload_path=path, **kw)
        (source / name).unlink()
        if not result["ok"]:
            self.note(self.key("POST", path), "refused", result["error"])
            return None
        return result

    async def appear(self, folder: str, physical: str, **query: Any) -> dict[str, Any] | None:
        """Buildium lists an upload when it gets to it: after two seconds, or minutes."""
        for _ in range(150):
            for row in await self.get(folder, **query) or []:
                if row.get("PhysicalFileName") == physical:
                    self.mine.add(str(row["Id"]))
                    return row
            await asyncio.sleep(2)
        return None

    async def files(self, folder: str, name: str, data: bytes) -> None:
        """Upload, undo it, upload again, delete, undo that, compare the bytes."""
        up = f"{folder}/uploads"
        for step in ("undo", "delete"):
            made = await self.upload(up, data, f"{step}-{name}")
            if made is None:
                return
            row = await self.appear(folder, made["physical_file_name"])
            if row is None:
                self.note(self.key("POST", up), "failed", "the upload never appeared")
                return
            address = f"{folder}/{row['Id']}"
            if step == "undo":
                if await self._undo(self.key("POST", up), made["change"], "upload"):
                    gone = await self.is_gone(address)
                    self.note(self.key("POST", up), "passed" if gone else "failed",
                              {"gone": gone})
                continue
            if folder.endswith("/images"):
                await self.edit(address, {"Description": f"{P}edited"})
            gone = await self.write("DELETE", address)
            if not gone["ok"]:
                return
            undone = await self._undo(self.key("DELETE", address), gone["change"], "delete")
            if undone is None:
                return
            change = self.rt.changes.get(undone["change"]["id"])
            back = await self.appear(folder, change["physical_file_name"])
            ending = next(e for e in ("downloadrequest", "downloadrequests")
                          if self.rt.index.resolve_path("POST", f"{folder}/1/{e}"))
            same = False
            if back:
                path = f"{folder}/{back['Id']}/{ending}"
                got = await self.server.download_file(
                    back["Id"], f"{self.group}-{back['Id']}", path, overwrite=True)
                same = got["ok"] and Path(got["saved_to"]).read_bytes() == data
                self.note(self.key("POST", path), "passed" if same else "failed",
                          got.get("error", "same bytes" if same else "different bytes"))
            self.note(self.key("DELETE", address), "passed" if same else "failed",
                      {"back": back is not None, "same_bytes": same})


# ---------------------------------------------------------------------------
# What the groups share
# ---------------------------------------------------------------------------


async def setup(live: Live) -> None:
    ctx, stamp = live.ctx, live.ctx["stamp"]
    accounts = await live.get("/v1/glaccounts", limit=1000) or []

    def account(kind: str, *names: str) -> int | None:
        rows = [a for a in accounts if a.get("Type") == kind]
        named = [a for n in names for a in rows if n.lower() in (a.get("Name") or "").lower()]
        return next((a["Id"] for a in named + rows if not a.get("IsBankAccount")), None)

    users = await live.get("/v1/users", limit=100) or []
    ctx.update(income=account("Income", "Rent Income"), expense=account("Expense", "Repairs"),
               liability=account("Liability", "Security Deposit Liability"),
               user=next((u["Id"] for u in users if u.get("IsActive", True)), None),
               asset_category=((await live.get("/v1/assetcategories") or [{}])[0]).get("Id"))

    async def need(name: str, path: str, body: Any) -> int:
        made = await live.create(path, body, name=name)
        if made is None:
            raise Stop(f"setup failed at {path}, so nothing else can run")
        return ctx[name]

    for n in (1, 2):
        await need(f"bank{n}", "/v1/bankaccounts", {
            "Name": f"{P}bank{n}-{stamp}", "BankAccountType": "Checking",
            "Country": "UnitedStates", "Description": "test", "RoutingNumber": "021000021",
            "AccountNumber": f"00012345{n}"})
    prop = await need("property", "/v1/rentals", {
        "Name": f"{P}property-{stamp}", "RentalSubType": "MultiFamily", "Address": ADDRESS,
        "OperatingBankAccountId": ctx["bank1"], "YearBuilt": 1990, "Reserve": 100,
        "StructureDescription": "brick"})
    for n in (1, 2, 3):
        await need(f"unit{n}", "/v1/rentals/units", {
            "PropertyId": prop, "UnitNumber": f"{P}U{n}", "Address": ADDRESS, "UnitSize": 700,
            "MarketRent": 1000, "UnitBedrooms": "TwoBed", "UnitBathrooms": "OneBath",
            "Description": "test"})
    await need("vendor_category", "/v1/vendors/categories", {"Name": f"{P}vc-{stamp}"})
    await need("vendor", "/v1/vendors", {
        "IsCompany": True, "CompanyName": f"{P}vendor-{stamp}", "Address": ADDRESS,
        "CategoryId": ctx["vendor_category"], "PrimaryEmail": f"vendor-{stamp}@example.com",
        "PhoneNumbers": {"Work": "617-555-0100", "Mobile": "617-555-0101"},
        "ExpenseGlAccountId": ctx["expense"], "AccountNumber": "ACCT-1",
        "Website": "https://example.com", "Comments": "test",
        "TaxInformation": {"TaxPayerType": "EIN", "TaxPayerId": "123456789",
                           "TaxPayerName1": "Test"}})
    await need("lease", "/v1/leases", {
        "UnitId": ctx["unit1"], "LeaseType": "Fixed", "LeaseFromDate": TODAY.isoformat(),
        "LeaseToDate": (TODAY + timedelta(days=365)).isoformat(), "SendWelcomeEmail": False,
        "Tenants": [{"FirstName": f"{P}Ann", "LastName": "One", "Address": ADDRESS},
                    {"FirstName": f"{P}Bob", "LastName": "Two", "Address": ADDRESS}],
        "Rent": {"Cycle": "Monthly", "Charges": [{
            "Amount": 1000, "GlAccountId": ctx["income"],
            "NextDueDate": (TODAY + timedelta(days=30)).isoformat()}]}})
    lease = await live.get(f"/v1/leases/{ctx['lease']}")
    ctx["tenants"] = [t["Id"] for t in lease["CurrentTenants"] or lease.get("Tenants") or []]
    live.mine |= {str(t) for t in ctx["tenants"]}
    association = await need("association", "/v1/associations", {
        "Name": f"{P}association-{stamp}", "OperatingBankAccountId": ctx["bank1"],
        "Address": ADDRESS, "YearBuilt": 1980, "Description": "test"})
    await need("association_unit", "/v1/associations/units", {
        "AssociationId": association, "UnitNumber": f"{P}A1", "Address": ADDRESS})
    await need("ownership", "/v1/associations/ownershipaccounts", {
        "UnitId": ctx["association_unit"], "DateOfPurchase": TODAY.isoformat(),
        "AssociationOwners": [{"FirstName": f"{P}Cat", "LastName": "Owner",
                               "PrimaryAddress": ADDRESS, "IsOwnerOccupied": True}],
        "SendWelcomeEmail": False, "ReplaceExistingOwnershipAccount": False})
    account_ = await live.get(f"/v1/associations/ownershipaccounts/{ctx['ownership']}")
    ctx["association_owner"] = (account_.get("AssociationOwnerIds") or [None])[0]
    live.mine.add(str(ctx["association_owner"]))
    await need("file_category", "/v1/files/categories", {"Name": f"{P}fc-{stamp}"})


# ---------------------------------------------------------------------------
# The groups
# ---------------------------------------------------------------------------


async def rental(live: Live) -> None:
    c = live.ctx
    prop, unit = f"/v1/rentals/{c['property']}", f"/v1/rentals/units/{c['unit3']}"
    await live.edit(prop, {"Name": f"{P}renamed-{c['stamp']}"})
    await live.edit(unit, {"UnitNumber": f"{P}U3b"})
    await live.notes(prop)
    await live.notes(unit)
    await live.edit(f"{prop}/amenities", {"Features": ["Elevator"]})
    await live.edit(f"{unit}/amenities", {"Features": ["CableReady"]})
    await live.edit(f"{prop}/vendors", {"VendorIds": [c["vendor"]]})
    await live.edit(f"{prop}/epaysettings", {"OfflinePayments": {
        "DisplayInfoInResidentCenter": True, "DisplayCompanyAddress": False,
        "PaymentInstructions": "test"}})
    contact = await live.create("/v1/rentals/units/listingcontacts", {
        "Name": f"{P}contact-{c['stamp']}", "Email": f"contact-{c['stamp']}@example.com", "PhoneNumber": "617-555-0100"})
    if contact:
        await live.edit(f"/v1/rentals/units/listingcontacts/{contact['record']['Id']}",
                        {"Name": f"{P}contact2-{c['stamp']}"}, also={"Email": f"contact-{c['stamp']}@example.com"})
        listing = {"AvailableDate": (TODAY + timedelta(days=60)).isoformat(), "Rent": 1100,
                   "Deposit": 500, "LeaseTerms": "1 year", "IsManagedExternally": False,
                   "ContactId": contact["record"]["Id"]}
        made = await live.write("PUT", f"{unit}/listing", listing)
        if made["ok"]:
            if await live._undo(live.key("PUT", f"{unit}/listing"), made["change"], "new listing"):
                gone = await live.is_gone(f"{unit}/listing")
                live.note(live.key("PUT", f"{unit}/listing"), "passed" if gone else "failed",
                          {"edit": "new listing", "gone": gone})
            await live.write("PUT", f"{unit}/listing", listing)
            await live.edit(f"{unit}/listing", {"Rent": 1200},
                            also={"ContactId": contact["record"]["Id"]})
            await live.delete_and_undo(f"{unit}/listing")
    owner = await live.create("/v1/rentals/owners", {
        "IsCompany": False, "FirstName": f"{P}Dee", "LastName": "Owner", "Address": ADDRESS,
        "PropertyIds": [c["property"]], "DateOfBirth": "1980-01-01", "Comment": "test",
        "Email": f"owner-{c['stamp']}@example.com", "PhoneNumbers": {"Home": "617-555-0100"}})
    if owner:
        address = f"/v1/rentals/owners/{owner['record']['Id']}"
        await live.edit(address, {"LastName": "Changed"}, also={"FirstName": f"{P}Dee"})
        await live.notes(address)
    group = await live.create("/v1/propertygroups", {
        "Name": f"{P}group-{c['stamp']}", "PropertyIds": [c["property"]], "Description": "test"})
    if group:
        await live.edit(f"/v1/propertygroups/{group['record']['Id']}",
                        {"Name": f"{P}group2-{c['stamp']}"})
    spare = await live.create("/v1/rentals", {
        "Name": f"{P}spare-{c['stamp']}", "RentalSubType": "SingleFamily", "Address": ADDRESS,
        "OperatingBankAccountId": c["bank1"]}, quiet=True)
    if spare:
        await switch(live, f"/v1/rentals/{spare['record']['Id']}")
    asset = {"EntityType": "Rental", "EntityId": c["property"], "UnitId": c["unit3"],
             "Name": f"{P}asset", "CategoryId": c["asset_category"], "ItemType": "Asset",
             "Status": "Installed", "Make": "Test", "Model": "1", "Description": "test"}
    await live.create_and_undo("/v1/inventoryasset", asset)
    made = await live.create("/v1/inventoryasset", asset, quiet=True)
    if made:
        address = f"/v1/inventoryasset/{made['record']['Id']}"
        await live.edit(address, {"Model": "2"},
                        also={"EntityType": "Rental", "EntityId": c["property"]})
        await live.create(f"/v1/assetservicehistory/{made['record']['Id']}", {
            "EventType": "Serviced", "EventDate": TODAY.isoformat(), "Details": f"{P}x"})
        await live.delete_and_undo(address)
    await meters(live, prop, c["unit3"])


async def partial_payments(live: Live, path: str) -> None:
    now = await live.get(path) or {}
    await live.edit(path, {"RequirePaymentsInFull": not now.get("RequirePaymentsInFull")},
                    method="PATCH")


async def switch(live: Live, record: str) -> None:
    """Inactivate and reactivate."""
    for ending in ("inactivationrequest", "reactivationrequest"):
        path = f"{record}/{ending}"
        was = (await live.get(record) or {}).get("IsActive")
        made = await live.write("POST", path)
        if made["ok"] and await live._undo(live.key("POST", path), made["change"], ending):
            now = (await live.get(record) or {}).get("IsActive")
            live.note(live.key("POST", path), "passed" if now is was else "failed",
                      {"was": was, "now": now})
        await live.write("POST", path)  # and leave it so for the other direction


async def meters(live: Live, parent: str, unit: int) -> None:
    path = f"{parent}/meterreadings/summary"
    op = live.key("PUT", path)
    query = {"readingdate": TODAY.isoformat(), "metertype": "Water"}

    def body(value: int) -> dict[str, Any]:
        return {"ReadingDate": TODAY.isoformat(), "MeterType": "Water",
                "Details": [{"UnitId": unit, "PriorValue": 1, "Value": value}]}

    made = await live.write("PUT", path, body(10))
    if not made["ok"]:
        return
    undone = await live._undo(op, made["change"], "new readings")
    if undone:
        # What Buildium answers for a day without readings is not known: a 404,
        # none, or an earlier day's.
        left = await live.get(path, **query)
        own = [row for row in (left or {}).get("Details") or []
               if str(row.get("ReadingDate") or TODAY)[:10] == TODAY.isoformat()]
        gone = not own and (left is not None or await live.is_gone(path, **query))
        live.note(op, "passed" if gone else "failed", {"edit": "new readings", "left": left})
    await live.write("PUT", path, body(10))
    before = await live.get(path, **query)
    changed = body(20)  # without the row's ID it is a 409, "details already exist"
    for row, old in zip(changed["Details"], (before or {}).get("Details") or []):
        row["Id"] = old.get("Id")
    made = await live.write("PUT", path, changed, query=query)
    if made["ok"] and await live._undo(op, made["change"], "changed readings"):
        left = live.changed(await live.get(path, **query), before)
        live.note(op, "failed" if left else "passed", {"edit": "changed", "not_back": left[:5]})
    gone = await live.server.call_endpoint("DELETE", path, query=query, confirm=True)
    if gone["ok"] and await live._undo(live.key("DELETE", path), gone["change"], "delete"):
        left = [d for d in live.changes.differences(await live.get(path, **query), before)
                if not d[0].endswith(".Id")]
        live.note(live.key("DELETE", path), "failed" if left else "passed",
                  {"not_back": left[:5]})


async def lease(live: Live) -> None:
    c = live.ctx
    path = f"/v1/leases/{c['lease']}"
    await live.edit(path, {"LeaseToDate": (TODAY + timedelta(days=400)).isoformat()})
    await live.notes(path)
    await live.edit(f"{path}/epaysettings", {"OfflinePayments": {
        "DisplayInfoInResidentCenter": True, "DisplayCompanyAddress": False,
        "PaymentInstructions": "test"}})
    await partial_payments(live, f"{path}/partialpaymentsettings")
    tenant = await live.create("/v1/leases/tenants", {
        "LeaseId": c["lease"], "FirstName": f"{P}Eve", "LastName": "Three", "Address": ADDRESS,
        "Email": f"tenant-{c['stamp']}@example.com", "Comment": "test", "DateOfBirth": "1990-02-03",
        "TaxId": "123456789", "MailingPreference": "PrimaryAddress",
        "PhoneNumbers": {"Home": "617-555-0100", "Mobile": "617-555-0102"},
        "EmergencyContact": {"Name": f"{P}Sam", "RelationshipDescription": "friend",
                             "Phone": "617-555-0103"}})
    if tenant:
        address = f"/v1/leases/tenants/{tenant['record']['Id']}"
        await live.edit(address, {"LastName": "Changed"})
        await live.notes(address)
    if c["tenants"]:
        await live.create_and_undo(f"{path}/moveouts", {
            "TenantId": c["tenants"][0], "NoticeGivenDate": TODAY.isoformat(),
            "MoveOutDate": (TODAY + timedelta(days=30)).isoformat()})
        made = await live.write("POST", f"{path}/moveouts", {
            "TenantId": c["tenants"][0], "NoticeGivenDate": TODAY.isoformat(),
            "MoveOutDate": (TODAY + timedelta(days=30)).isoformat()})
        if made["ok"]:
            await live.delete_and_undo(f"{path}/moveouts/{c['tenants'][0]}")
    line = {"Amount": 25, "GLAccountId": c["income"]}
    charge = await live.create(f"{path}/charges", {
        "Date": TODAY.isoformat(), "Memo": f"{P}charge", "Lines": [line]})
    if charge:
        await live.edit(f"{path}/charges/{charge['record']['Id']}", {"Memo": f"{P}changed"})
    pay = {"Date": TODAY.isoformat(), "PaymentMethod": "Check", "Memo": f"{P}payment",
           "SendEmailReceipt": False}
    payment = await live.create(f"{path}/payments", {**pay, "Lines": [line]})
    if payment:
        address = f"{path}/payments/{payment['record']['Id']}"
        await live.edit(address, {"Memo": f"{P}changed"})
        await live.edit(address, {"Lines": [{"Amount": 30, "GLAccountId": c["income"]}]})
        # Only a payment that has been deposited can be reversed.
        await live.create(f"/v1/bankaccounts/{c['bank1']}/deposits", {
            "EntryDate": TODAY.isoformat(), "Memo": f"{P}deposit",
            "PaymentTransactionIds": [payment["record"]["Id"]]}, quiet=True)
        await live.create(f"{path}/reversepayments", {
            "EntryDate": TODAY.isoformat(), "PaymentTransactionId": payment["record"]["Id"]})
    # A deposit to withhold from, then the withholding.
    await live.create(f"{path}/payments", {
        **pay, "Lines": [{"Amount": 50, "GLAccountId": c["liability"]}]}, quiet=True)
    held = {"EntryDate": TODAY.isoformat(), "DepositLiabilityGLAccountId": c["liability"],
            "Memo": f"{P}withheld", "Lines": [line]}
    made = await live.create(f"{path}/applieddeposits", held)
    if made:
        address = f"{path}/applieddeposits/{made['record']['Id']}"
        await live.edit(address, {"Memo": f"{P}changed"},
                        also={"DepositLiabilityGLAccountId": c["liability"]})
    if c["tenants"]:
        await live.create(f"{path}/refunds", {
            "Date": TODAY.isoformat(), "PayeeUserIds": [c["tenants"][0]], "Memo": f"{P}refund",
            "BankAccountId": c["bank1"], "Address": ADDRESS, "Lines": [
                {"Amount": 1, "GLAccountId": c["liability"]}]})
    await live.create(f"{path}/autoallocatedpayments", {**pay, "TotalAmount": 5})
    await live.create(f"{path}/credits", {
        "Date": TODAY.isoformat(), "CreditType": "WaiveUnpaid", "Memo": f"{P}credit",
        "Lines": [{"Amount": 1, "GlAccountId": c["income"]}]})
    recurring = {"PostDaysInAdvance": 5, "Frequency": "Monthly", "Duration": "SpecificNumber",
                 "NumberOfOccurrences": 2, "Memo": f"{P}recurring",
                 "FirstOccurrenceDate": (TODAY + timedelta(days=60)).isoformat()}
    await live.create(f"{path}/recurringcharges", {**recurring, **line})
    await live.create(f"{path}/recurringcredits", {
        **recurring, "CreditType": "WaiveUnpaid", "Lines": [line]})
    await live.create(f"{path}/recurringpayments", {
        **recurring, "PaymentMethod": "Check", "Lines": [line]})
    rent = await live.create(f"{path}/rent", {
        "StartDate": (TODAY + timedelta(days=90)).isoformat(), "RentCycle": "Monthly",
        "BackdateCharges": False, "Charges": [{
            "GlAccountId": c["income"], "Amount": 1100, "Memo": f"{P}rent",
            "PostDaysInAdvance": 5,
            "NextDueDate": (TODAY + timedelta(days=90)).isoformat()}]})
    if rent:
        await live.edit(f"{path}/rent/{rent['record']['Id']}", {"Charges": [{
            "GlAccountId": c["income"], "Amount": 1150, "Memo": f"{P}rent",
            "PostDaysInAdvance": 5,
            "NextDueDate": (TODAY + timedelta(days=90)).isoformat()}]},
            also={"BackdateCharges": False})
    # Last, because it ends the lease as the rest of this group knew it.
    await live.create(f"{path}/renewals", {
        "LeaseType": "Fixed", "LeaseToDate": (TODAY + timedelta(days=800)).isoformat(),
        "SendWelcomeEmail": False, "TenantIds": c["tenants"],
        "AutomaticallyMoveOutTenants": False, "Rent": {"Cycle": "Monthly", "Charges": [{
                "Amount": 1200, "GlAccountId": c["income"],
                "NextDueDate": (TODAY + timedelta(days=430)).isoformat()}]}})


async def association(live: Live) -> None:
    c = live.ctx
    path, unit = f"/v1/associations/{c['association']}", c["association_unit"]
    account = f"/v1/associations/ownershipaccounts/{c['ownership']}"
    owner = f"/v1/associations/owners/{c['association_owner']}"
    await live.edit(path, {"Description": "changed"})
    await live.edit(f"/v1/associations/units/{unit}", {"UnitNumber": f"{P}A1b"})
    await live.edit(account, {"DateOfPurchase": (TODAY - timedelta(days=1)).isoformat()})
    await live.edit(owner, {"LastName": "Changed"})
    seat = f"{owner}/units/{unit}"
    lives = (await live.get(seat) or {}).get("IsOccupied")
    await live.edit(seat, {"IsOccupied": not lives})
    for parent in (path, f"/v1/associations/units/{unit}", account, owner):
        await live.notes(parent)
    await live.edit(f"{path}/vendors", {"VendorIds": [c["vendor"]]})
    await live.edit(f"{path}/epaysettings", {"OfflinePayments": {
        "DisplayInfoInResidentCenter": True, "DisplayCompanyAddress": False,
        "PaymentInstructions": "test"}})
    await partial_payments(live, f"{account}/partialpaymentsettings")
    member = {"AssociationOwnerId": c["association_owner"], "BoardPositionType": "Treasurer",
              "StartDate": TODAY.isoformat(),
              "EndDate": (TODAY + timedelta(days=365)).isoformat()}
    await live.create_and_undo(f"{path}/boardmembers", member)
    made = await live.create(f"{path}/boardmembers", member, quiet=True)
    if made:
        address = f"{path}/boardmembers/{made['record']['Id']}"
        await live.edit(address, {"BoardPositionType": "Secretary"})
        await live.delete_and_undo(address)
    tenant = await live.create("/v1/associations/tenants", {
        "OwnershipAccountId": c["ownership"], "FirstName": f"{P}Fay", "LastName": "Renter",
        "PrimaryAddress": ADDRESS, "DateOfBirth": "1990-02-03", "Comment": "test"})
    if tenant:
        address = f"/v1/associations/tenants/{tenant['record']['Id']}"
        await live.edit(address, {"LastName": "Changed"})
        await live.notes(address)
    await live.create("/v1/associations/owners", {
        "OwnershipAccountId": c["ownership"], "FirstName": f"{P}Gus", "LastName": "Owner",
        "PrimaryAddress": ADDRESS, "IsOwnerOccupied": False, "SendWelcomeEmail": False})
    line = {"Amount": 25, "GlAccountId": c["income"]}
    charge = await live.create(f"{account}/charges", {
        "Date": TODAY.isoformat(), "Memo": f"{P}charge", "Lines": [line]})
    if charge:
        await live.edit(f"{account}/charges/{charge['record']['Id']}", {"Memo": f"{P}changed"})
    paid = {"Date": TODAY.isoformat(), "PaymentMethod": "Check", "Memo": f"{P}payment"}
    lines = [{"Amount": 25, "GLAccountId": c["income"]}]
    made = await live.create(f"{account}/payments", {
        **paid, "SendEmailReceipt": False, "Lines": lines})
    if made:
        address = f"{account}/payments/{made['record']['Id']}"
        await live.edit(address, {"Memo": f"{P}changed"})
    await live.create(f"{account}/payments", {**paid, "SendEmailReceipt": False, "Lines": [
        {"Amount": 50, "GLAccountId": c["liability"]}]}, quiet=True)
    held = {"EntryDate": TODAY.isoformat(), "DepositLiabilityGLAccountId": c["liability"],
            "Memo": f"{P}withheld", "Lines": lines}
    made = await live.create(f"{account}/applieddeposits", held)
    if made:
        await live.edit(f"{account}/applieddeposits/{made['record']['Id']}",
                        {"Memo": f"{P}changed"},
                        also={"DepositLiabilityGLAccountId": c["liability"]})
    await live.create(f"{account}/autoallocatedpayments", {
        **paid, "SendEmailReceipt": False, "TotalAmount": 5})
    recurring = {"PostDaysInAdvance": 5, "Frequency": "Monthly", "Duration": "SpecificNumber",
                 "NumberOfOccurrences": 2, "Memo": f"{P}recurring",
                 "FirstOccurrenceDate": (TODAY + timedelta(days=60)).isoformat()}
    await live.create(f"{account}/recurringcharges", {**recurring, **lines[0]})
    await live.create(f"{account}/recurringcredits", {
        **recurring, "CreditType": "WaiveUnpaid", "Lines": lines})
    await live.create(f"{account}/recurringpayments", {
        **recurring, "PaymentMethod": "Check", "Lines": lines})
    await live.create(f"{account}/refunds", {
        "Date": TODAY.isoformat(), "PayeeUserIds": [c["association_owner"]],
        "BankAccountId": c["bank1"], "Address": ADDRESS, "Memo": f"{P}refund",
        "Lines": [{"Amount": 1, "GLAccountId": c["income"]}]})
    await live.create(f"{account}/credits", {
        "Date": TODAY.isoformat(), "CreditType": "WaiveUnpaid", "Lines": [line]})
    request = await live.create("/v1/associations/ownershipaccounts/architecturalrequests", {
        "AssociationId": c["association"], "OwnershipAccountId": c["ownership"],
        "Name": f"{P}request-{c['stamp']}", "SubmittedDateTime": f"{TODAY}T00:00:00Z", "Status": "New",
        "Decision": "Pending"})
    if request:
        folder = ("/v1/associations/ownershipaccounts/architecturalrequests/"
                  f"{request['record']['Id']}/files")
        made = await live.upload(f"{folder}/uploads", b"test\n", "request.txt")
        if made:
            live.note(live.key("POST", f"{folder}/uploads"), "passed", made["change"]["undo"][:80])
    spare = await live.create("/v1/associations", {
        "Name": f"{P}spare-association-{c['stamp']}", "OperatingBankAccountId": c["bank1"],
        "Address": ADDRESS}, quiet=True)
    if spare:
        await switch(live, f"/v1/associations/{spare['record']['Id']}")
    await meters(live, path, unit)


async def money(live: Live) -> None:
    c = live.ctx
    bank = f"/v1/bankaccounts/{c['bank1']}"
    entity = {"Id": c["property"], "AccountingEntityType": "Rental"}
    line = {"GLAccountId": c["expense"], "AccountingEntity": entity, "Amount": 10,
            "Memo": f"{P}line"}
    await live.edit(f"/v1/bankaccounts/{c['bank2']}", {"Description": "changed"})
    today = TODAY.isoformat()
    for kind, body in {
        "quickdeposits": {"EntryDate": today, "OffsetGLAccountId": c["income"], "Amount": 500,
                          "Memo": f"{P}deposit", "AccountingEntity": entity},
        "withdrawals": {"EntryDate": today, "OffsetGLAccountId": c["expense"], "Amount": 5,
                        "Memo": f"{P}withdrawal", "AccountingEntity": entity},
        "transfers": {"EntryDate": today, "TransferToBankAccountId": c["bank2"],
                      "TotalAmount": 5, "Memo": f"{P}transfer", "AccountingEntity": entity},
        "deposits": {"EntryDate": today, "Memo": f"{P}deposit",
                     "Lines": [{**line, "GLAccountId": c["income"]}]},
        "checks": {"EntryDate": today, "Memo": f"{P}check", "Lines": [line],
                   "Payee": {"Id": c["vendor"], "Type": "Vendor"}},
    }.items():
        made = await live.create(f"{bank}/{kind}", body)
        if made:
            address = f"{bank}/{kind}/{made['record']['Id']}"
            await live.edit(address, {"Memo": f"{P}changed"})
    bill = {"VendorId": c["vendor"], "Date": today, "Memo": f"{P}bill",
            "DueDate": (TODAY + timedelta(days=30)).isoformat(), "ReferenceNumber": c["stamp"],
            "Lines": [{"AccountingEntity": entity, "GlAccountId": c["expense"], "Amount": 12.5,
                       "Memo": f"{P}line"},
                      {"AccountingEntity": entity, "GlAccountId": c["expense"], "Amount": 7,
                       "Memo": f"{P}second"}]}
    made = await live.create("/v1/bills", bill)
    if made:
        address = f"/v1/bills/{made['record']['Id']}"
        await live.edit(address, {"Memo": f"{P}changed"})
        await live.edit(address, {"Lines": bill["Lines"][:1]})
        await live.edit(address, {"Memo": f"{P}patched"}, method="PATCH")
        lines = (await live.get(address) or {}).get("Lines") or []
        if lines:
            await live.create(f"{address}/payments", {
                "BankAccountId": c["bank1"], "EntryDate": today, "Memo": f"{P}paid",
                "Lines": [{"BillLineId": row["Id"], "Amount": row["Amount"]} for row in lines]})
    second = await live.create("/v1/bills", {**bill, "Memo": f"{P}bill2"}, quiet=True)
    if second:
        await live.create("/v1/bills/payments", {
            "BankAccountId": c["bank1"], "EntryDate": today, "QueueChecksForPrinting": False,
            "BillIds": [second["record"]["Id"]]})
    await live.create(f"/v1/vendors/{c['vendor']}/credits", {
        "EntryDate": today, "Memo": f"{P}credit", "Lines": [line]})
    await live.create(f"/v1/vendors/{c['vendor']}/refunds", {
        "EntryDate": today, "BankAccountId": c["bank1"], "PaymentMethod": "Check",
        "Memo": f"{P}refund", "Lines": [line]})
    entry = {"AccountingEntity": entity, "Date": today, "Memo": f"{P}journal", "Lines": [
        {"GLAccountId": c["expense"], "PostingType": "Debit", "Amount": 3},
        {"GLAccountId": c["income"], "PostingType": "Credit", "Amount": 3}]}
    made = await live.create("/v1/generalledger/journalentries", entry)
    if made:
        address = f"/v1/generalledger/journalentries/{made['record']['Id']}"
        changed = await live.write("PUT", address, {**entry, "Memo": f"{P}changed"})
        if changed["ok"]:
            live.note(live.key("PUT", address), "passed" if "by hand" in changed["change"]["undo"]
                      else "failed", changed["change"]["undo"][:80])
    made = await live.create("/v1/glaccounts", {
        "Name": f"{P}gl-{c['stamp']}", "AccountNumber": f"9{c['stamp']}"[:10],
        "SubType": "CurrentAsset", "IsCashAsset": False, "IsContraAccount": False,
        "Description": "test"})
    if made:
        await live.edit(f"/v1/glaccounts/{made['record']['Id']}", {"Description": "changed"},
                        also={"IsCashAsset": False, "AccountNumber": f"9{c['stamp']}"[:10]})
    made = await live.create("/v1/creditcardaccounts", {
        "Name": f"{P}card-{c['stamp']}", "PaymentDueDay": 15, "CreditLimit": 1000})
    if made:
        card = f"/v1/creditcardaccounts/{made['record']['Id']}"
        await live.edit(card, {"Description": "changed"})
        bought = await live.create(f"{card}/purchases", {
            "EntryDate": today, "PayeeUserId": c["vendor"], "Memo": f"{P}buy", "Lines": [line]})
        if bought:
            await live.edit(f"{card}/purchases/{bought['record']['Id']}", {"Memo": f"{P}changed"})
        paid = await live.create(f"{card}/payments", {
            "BankAccountId": c["bank1"], "EntryDate": today, "Memo": f"{P}pay",
            "Lines": [{"AccountingEntity": entity, "Amount": 10}]})
        if paid:
            await live.edit(f"{card}/payments/{paid['record']['Id']}", {"Memo": f"{P}changed"})
    months = {(date(2000, n, 1)).strftime("%B"): 1 for n in range(1, 13)}
    made = await live.create("/v1/budgets", {
        "Name": f"{P}budget-{c['stamp']}", "PropertyId": c["property"], "StartMonth": "January",
        "FiscalYear": TODAY.year + 1,
        "Details": [{"GLAccountId": c["income"], "MonthlyAmounts": months}]})
    if made:
        await live.edit(f"/v1/budgets/{made['record']['Id']}",
                        {"Name": f"{P}budget2-{c['stamp']}"})
    made = await live.create(f"/v1/bankaccounts/{c['bank2']}/reconciliations", {
        "StatementEndingDate": today, "EndingBalance": 0, "TotalChecksAndWithdrawals": 0,
        "TotalDepositsAndAdditions": 0})
    if made:
        address = f"/v1/bankaccounts/{c['bank2']}/reconciliations/{made['record']['Id']}"
        await live.edit(address, {"StatementEndingDate": (
            TODAY - timedelta(days=1)).isoformat()})
        await live.edit(f"{address}/balances", {"EndingBalance": 5})
        rows = await live.get(f"{address}/transactions") or []
        ids = {"TransactionIds": [r["Id"] for r in rows if isinstance(r, dict) and r.get("Id")][:1]}
        for ending in ("cleartransactionsrequest", "uncleartransactionsrequest"):
            if ids["TransactionIds"]:
                done = await live.write("POST", f"{address}/{ending}", ids)
                op = live.key("POST", f"{address}/{ending}")
                if done["ok"] and await live._undo(op, done["change"], ending):
                    live.note(op, "passed", "undone; not compared, as nothing shows it")
                    await live.write("POST", f"{address}/{ending}", ids)


async def office(live: Live) -> None:
    """Vendors, tasks, work orders, applicants, custom fields, files, images."""
    c, stamp = live.ctx, live.ctx["stamp"]
    vendor = f"/v1/vendors/{c['vendor']}"
    await live.edit(vendor, {"Comments": "changed"},
                    also={"CompanyName": (await live.get(vendor) or {}).get("CompanyName")})
    await live.notes(vendor)
    await live.edit(f"/v1/vendors/categories/{c['vendor_category']}", {"Name": f"{P}vc2-{stamp}"})
    await live.edit(f"/v1/files/categories/{c['file_category']}", {"Name": f"{P}fc2-{stamp}"})
    category = await live.create("/v1/tasks/categories", {"Name": f"{P}tc-{stamp}"})
    if category:
        await live.edit(f"/v1/tasks/categories/{category['record']['Id']}",
                        {"Name": f"{P}tc2-{stamp}"})
    task = {"Title": f"{P}task", "Description": "test", "TaskStatus": "New", "Priority": "Low",
            "AssignedToUserId": c["user"], "PropertyId": c["property"],
            "DueDate": (TODAY + timedelta(days=30)).isoformat(),
            **({"CategoryId": category["record"]["Id"]} if category else {})}
    for kind, extra in {
        "todorequests": {},
        "contactrequests": {"ContactDetail": {"FirstName": f"{P}Hal", "LastName": "Caller"}},
        "residentrequests": {"UnitAgreementId": c["lease"], "ShareWithRentalOwners": False,
                             "RequestedByEntityId": (c["tenants"] or [None])[0]},
    }.items():
        body = {**task, **extra}
        if kind == "residentrequests":
            body.pop("PropertyId")
        made = await live.create(f"/v1/tasks/{kind}", body)
        if not made:
            continue
        await live.edit(f"/v1/tasks/{kind}/{made['record']['Id']}", {"Title": f"{P}changed"})
    owner = await live.create("/v1/rentals/owners", {
        "IsCompany": True, "CompanyName": f"{P}asker-{stamp}", "Address": ADDRESS,
        "PropertyIds": [c["property"]]}, quiet=True)
    if owner:
        made = await live.create("/v1/tasks/rentalownerrequests", {
            **task, "RequestedByRentalOwnerId": owner["record"]["Id"]})
        if made:
            await live.edit(f"/v1/tasks/rentalownerrequests/{made['record']['Id']}",
                            {"Title": f"{P}changed"})
    order = await live.create("/v1/workorders", {
        "Title": f"{P}order", "WorkDetails": "test", "EntryAllowed": "No", "VendorNotes": "test",
        "VendorId": c["vendor"], "LineItems": [
            {"Quantity": 1, "UnitPrice": 2, "GlAccountId": c["expense"], "Memo": f"{P}x"}],
        "Task": {"Title": f"{P}order", "Priority": "Low", "Status": "New",
                 "AssignedToUserId": c["user"], "PropertyId": c["property"]}})
    if order:
        await live.edit(f"/v1/workorders/{order['record']['Id']}", {"WorkDetails": "changed"})
    log = await live.create("/v1/communications/phonelogs", {
        "Participant": {"EntityType": "Vendor", "EntityId": c["vendor"]},
        "Subject": f"{P}call", "Description": "test", "CallDateTime": f"{TODAY}T12:00:00Z"})
    if log:
        await live.edit(f"/v1/communications/phonelogs/{log['record']['Id']}",
                        {"Description": "changed"})
    person = {"FirstName": f"{P}Ira", "LastName": "Applicant", "UnitId": c["unit2"],
              "PhoneNumbers": {"Mobile": "617-555-0100"}, "SendRentalApplicationEmail": False}
    applicant = await live.create("/v1/applicants", person)
    if applicant:
        address = f"/v1/applicants/{applicant['record']['Id']}"
        await live.edit(address, {"LastName": "Changed"}, also={"UnitId": c["unit2"]})
        await live.notes(address)
        second = await live.create("/v1/applicants", {**person, "FirstName": f"{P}Jo"}, quiet=True)
        group = second and await live.create("/v1/applicants/groups", {
            "UnitId": c["unit2"],
            "ApplicantIds": [applicant["record"]["Id"], second["record"]["Id"]]})
        if group:
            await live.edit(f"/v1/applicants/groups/{group['record']['Id']}",
                            {"ApplicantGroupStatus": "Approved"})
            await live.notes(f"/v1/applicants/groups/{group['record']['Id']}")
    await custom_fields(live)


async def files(live: Live) -> None:
    """Every kind of upload, side by side, because Buildium lists each when it gets
    to it: after seconds, or several minutes."""
    c, today, data = live.ctx, TODAY.isoformat(), bytes(range(256))
    entity = {"Id": c["property"], "AccountingEntityType": "Rental"}
    line = {"AccountingEntity": entity, "Amount": 1, "Memo": f"{P}line"}
    check = await live.create(f"/v1/bankaccounts/{c['bank1']}/checks", {
        "EntryDate": today, "Memo": f"{P}check", "Lines": [{**line, "GLAccountId": c["expense"]}],
        "Payee": {"Id": c["vendor"], "Type": "Vendor"}}, quiet=True)
    bill = await live.create("/v1/bills", {
        "VendorId": c["vendor"], "Date": today, "DueDate": today, "Memo": f"{P}bill",
        "ReferenceNumber": c["stamp"], "Lines": [{**line, "GlAccountId": c["expense"]}]},
        quiet=True)
    task = await live.create("/v1/tasks/todorequests", {
        "Title": f"{P}files", "TaskStatus": "New", "Priority": "Low",
        "AssignedToUserId": c["user"], "PropertyId": c["property"]}, quiet=True)
    work = [library(live), request_files(live)]
    if check:
        work.append(live.files(f"/v1/bankaccounts/{c['bank1']}/checks/{check['record']['Id']}/files",
                               "check.txt", b"check" + data))
    if bill:
        work.append(live.files(f"/v1/bills/{bill['record']['Id']}/files", "bill.txt",
                               b"bill" + data))
    steps = task and await live.get(f"/v1/tasks/{task['record']['Id']}/history")
    if steps:
        live.mine.add(str(steps[0]["Id"]))
        work.append(live.files(
            f"/v1/tasks/{task['record']['Id']}/history/{steps[0]['Id']}/files", "task.txt",
            b"task" + data))
    work += [pictures(live, f"/v1/rentals/{c['property']}/images", "property"),
             pictures(live, f"/v1/rentals/units/{c['unit3']}/images", "unit")]
    for problem in await asyncio.gather(*work, return_exceptions=True):
        if isinstance(problem, BaseException):
            live.note("files", "stopped", f"{type(problem).__name__}: {problem}")


async def request_files(live: Live) -> None:
    """An architectural request's file can be sent and fetched, and not deleted."""
    c = live.ctx
    request = await live.create("/v1/associations/ownershipaccounts/architecturalrequests", {
        "AssociationId": c["association"], "OwnershipAccountId": c["ownership"],
        "Name": f"{P}files-{c['stamp']}", "SubmittedDateTime": f"{TODAY}T00:00:00Z",
        "Status": "New", "Decision": "Pending"}, quiet=True)
    if not request:
        return
    folder = ("/v1/associations/ownershipaccounts/architecturalrequests/"
              f"{request['record']['Id']}/files")
    made = await live.upload(f"{folder}/uploads", b"request", "request-files.txt")
    row = made and await live.appear(folder, made["physical_file_name"])
    if row:
        path = f"{folder}/{row['Id']}/downloadrequests"
        got = await live.server.download_file(row["Id"], f"request-{row['Id']}", path,
                                              overwrite=True)
        same = got["ok"] and Path(got["saved_to"]).read_bytes() == b"request"
        live.note(live.key("POST", path), "passed" if same else "failed", got.get("error", ""))


async def library(live: Live) -> None:
    c, stamp = live.ctx, live.ctx["stamp"]
    data = f"{P}{stamp}\n".encode() + bytes(range(256))
    made = await live.upload("/v1/files/uploads", data, f"library-{stamp}.txt",
                             entity_type="Rental", entity_id=c["property"], description="test")
    if made:
        live.note(live.key("POST", "/v1/files/uploads"), "passed", made["change"]["undo"][:80])
        row = await live.appear("/v1/files", made["physical_file_name"],
                                entitytype="Rental", entityid=c["property"], limit=1000)
        if row:
            address = f"/v1/files/{row['Id']}"
            await live.edit(address, {"Title": f"{P}retitled"})
            await sharing(live, f"{address}/sharing")
            got = await live.server.download_file(row["Id"], f"library-{row['Id']}",
                                                  overwrite=True)
            same = got["ok"] and Path(got["saved_to"]).read_bytes() == data
            live.note(live.key("POST", f"{address}/downloadrequest"),
                      "passed" if same else "failed", got.get("error", ""))


async def pictures(live: Live, folder: str, name: str) -> None:
    await live.files(folder, f"{name}.png", PNG)
    op = live.key("POST", f"{folder}/videolinkrequests")
    link = await live.create(f"{folder}/videolinkrequests", {
        "VideoUrl": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "ShowInListing": False},
        quiet=True)
    if link and await live._undo(op, link["change"], "video link"):
        gone = await live.is_gone(f"{folder}/{link['record']['Id']}")
        live.note(op, "passed" if gone else "failed", {"gone": gone})
    # A second one, to change the order of. The first is the one files() put back.
    made = await live.upload(f"{folder}/uploads", PNG, f"{name}-second.png")
    if made and await live.appear(folder, made["physical_file_name"]):
        ids = [row["Id"] for row in await live.get(folder) or []]
        live.mine |= {str(i) for i in ids}
        if len(ids) > 1:
            await live.edit(f"{folder}/order", {"Ids": ids[::-1]})


async def sharing(live: Live, path: str) -> None:
    """Buildium takes only the settings of the file's own kind, so edit() will not
    do. The property's owners are this script's, at example.com."""
    before, op = await live.get(path), live.key("PUT", path)
    made = await live.write("PUT", path, {"Rental": {"RentalOwners": True, "Tenants": False}})
    if made["ok"] and await live._undo(op, made["change"], "sharing"):
        left = live.changed(await live.get(path), before)
        live.note(op, "failed" if left else "passed", {"not_back": left[:4]})


PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae426082")


async def custom_fields(live: Live) -> None:
    c, stamp = live.ctx, live.ctx["stamp"]
    base = "/v1/customfields/entityType/Vendors"
    group = await live.create(f"{base}/groups", {"Name": f"{P}g-{stamp}", "EntityType": "Vendors"})
    if group:
        await live.edit(f"/v1/customfields/groups/{group['record']['Id']}",
                        {"Name": f"{P}g2-{stamp}"}, method="PATCH")
    body = {"Name": f"{P}field-{stamp}", "IsRequired": False,
            "Configuration": {"FieldType": "ShortText"},
            **({"GroupId": group["record"]["Id"]} if group else {})}
    await live.create_and_undo(f"{base}/definitions", body)
    made = await live.create(f"{base}/definitions", {**body, "Name": f"{P}field2-{stamp}"},
                             quiet=True)
    if not made:
        return
    field = made["record"]["Id"]
    address = f"/v1/customfields/definitions/{field}"
    await live.edit(address, {"Name": f"{P}field3-{stamp}"}, method="PATCH")
    values = f"{base}/entityId/{c['vendor']}/values"
    op = live.key("POST", values)

    async def now() -> dict[int, dict[str, Any]]:
        return {row["DefinitionId"]: row for row in await live.get(values) or []}

    for text in ("first", "second"):
        had = (await now()).get(field) or {}
        row = {"DefinitionId": field, "RawValue": text, **(
            {"Id": had["Id"]} if had else {})}  # a value it has is known by its ID
        made = await live.write("POST", values, [row])
        if made["ok"] and await live._undo(op, made["change"], text):
            back = ((await now()).get(field) or {}).get("RawValue")
            live.note(op, "passed" if back == had.get("RawValue") else "failed",
                      {"value": text, "was": had.get("RawValue"), "is": back})
        had = (await now()).get(field) or {}
        await live.write("POST", values, [{**row, **({"Id": had["Id"]} if had else {})}])
    await live.delete_and_undo(address, "/v1/customfields/definitions")


GROUPS = {"rental": rental, "lease": lease, "association": association, "money": money,
          "office": office, "files": files}


# ---------------------------------------------------------------------------
# Running them
# ---------------------------------------------------------------------------


async def run_group(name: str) -> int:
    shared = STATE / "context.json"
    ctx = ({"stamp": time.strftime("%m%d%H%M%S")} if name == "setup"
           else json.loads(shared.read_text()))
    ctx["stamp"] = time.strftime("%m%d%H%M%S")  # names of its own for each run
    live = Live(name, ctx)
    try:
        await (setup if name == "setup" else GROUPS[name])(live)
    except Stop as exc:
        live.note(name, "stopped", str(exc))
    except Exception as exc:  # a mistake in one group must not lose the others
        live.note(name, "stopped", f"{type(exc).__name__}: {exc}")
    ctx["mine"] = sorted(live.mine)
    if name == "setup":
        shared.write_text(json.dumps(ctx))
    (STATE / f"result-{name}.json").write_text(json.dumps(live.results, default=str, indent=1))
    await live.rt.client.aclose()
    return int(any(r["state"] == "stopped" for r in live.results))


def report() -> int:
    from buildium_mcp.runtime import get_index
    rows: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(STATE.glob("result-*.json")):
        for row in json.loads(path.read_text()):
            rows.setdefault(row["op"], []).append(row)
    counts: dict[str, list[str]] = {}
    for ep in get_index().endpoints:
        if ep.method == "get":
            continue
        # "required": Buildium wants the fields that attempt left out.
        states = {r["state"] for r in rows.get(ep.key, [])} - {"required"}
        never = next((why for pattern, why in NEVER if re.search(pattern, ep.path)), None)
        state = ("not called: " + never if never and not states else
                 "FAILED" if "failed" in states else
                 "undone, but for what it said it could not" if states & {"stated"} else
                 "passed in part, see below" if "passed" in states and len(states) > 1 else
                 "passed" if "passed" in states else
                 "refused by Buildium" if "refused" in states else
                 "changed, no undo" if "no-undo" in states else "NOT TESTED")
        counts.setdefault(state, []).append(ep.key)
    print("\n" + "=" * 70)
    for state, keys in sorted(counts.items(), key=lambda kv: -len(kv[1])):
        print(f"{len(keys):4}  {state}")
        if state != "passed" and not state.startswith("not called"):
            for key in keys:
                print(f"        {key}")
    for key in counts.get("passed in part, see below", []):
        for row in rows[key]:
            if row["state"] != "passed":
                print(f"PART  {key}: {row['state']}: {str(row['detail'])[:300]}")
    stopped = [r for group in rows.values() for r in group if r["state"] == "stopped"]
    for row in stopped:
        print(f"STOPPED {row['group']}: {row['detail']}")
    # Whatever neither passed nor was left out on purpose is something to look at.
    return int(bool(stopped) or any(
        state != "passed" and not state.startswith("not called") for state in counts))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--check", action="store_true", help="check the keys and stop")
    parser.add_argument("--only", choices=GROUPS, help="one group, reusing the last setup")
    parser.add_argument("--group", help=argparse.SUPPRESS)
    args = parser.parse_args()
    load_keys(args.group or "shared")
    if args.group:
        return asyncio.run(run_group(args.group))
    if args.check:
        async def look() -> int:
            live = Live("check", {})
            result = await live.server.get_endpoint("/v1/rentals", query={"limit": 1})
            await live.rt.client.aclose()
            print("The sandbox keys work." if result["ok"] else result["error"])
            return int(not result["ok"])
        return asyncio.run(look())

    def start(name: str) -> subprocess.Popen:
        out = (STATE / f"{name}.txt").open("w")
        return subprocess.Popen([sys.executable, __file__, "--group", name], stdout=out,
                                stderr=subprocess.STDOUT)

    # A result of an earlier run would pass for one of this.
    for old in [STATE / f"result-{args.only}.json"] if args.only else [
            *STATE.glob("result-*.json")]:
        old.unlink(missing_ok=True)
    crashed = []
    if not args.only:
        print("setup ...", flush=True)
        if start("setup").wait():
            print((STATE / "setup.txt").read_text()[-3000:])
            return 1
    waiting, running = [args.only] if args.only else list(GROUPS), {}
    while waiting or running:
        while waiting and len(running) < AT_ONCE:
            name = waiting.pop(0)
            running[name] = start(name)
        for name, process in list(running.items()):
            if process.poll() is not None:
                print(f"{name} finished", flush=True)
                if process.returncode:
                    crashed.append(name)
                del running[name]
        time.sleep(0.5)
    failed = report()
    for name in crashed:
        print(f"{name} did not finish properly. See {STATE / (name + '.txt')}.")
    return int(bool(failed or crashed))


if __name__ == "__main__":
    sys.exit(main())
