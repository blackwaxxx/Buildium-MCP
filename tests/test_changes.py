"""Every write is recorded with what was there before, and can be undone from that.

The fake here keeps records the way Buildium does, a PUT replacing the whole
record included, because an undo is only right if it is right about state.
"""

from __future__ import annotations

import copy
import json
import re

import httpx
import pytest

from buildium_mcp import paths, runtime, server

VENDOR = {
    "Id": 5, "IsCompany": True, "IsActive": True, "FirstName": None, "LastName": None,
    "CompanyName": "Old Plumbing", "PrimaryEmail": "old@example.com",
    "PhoneNumbers": [{"Number": "555-0100", "Type": "Office"},
                     {"Number": "555-0101", "Type": "Cell"}],
    "Category": {"Id": 3, "Name": "Plumbing"}, "ExpenseGLAccountId": 70,
    "TaxInformation": {"TaxPayerIdType": "EIN", "TaxPayerId": "*****6789",
                       "TaxPayerName1": "Old Plumbing LLC"},
    "Comments": None, "Website": "old.example",
}


def plain(content):
    """A request's body. A PATCH is a list of operations; as what it sets."""
    sent = json.loads(content) if content else None
    if isinstance(sent, list) and sent and all(isinstance(x, dict) and "op" in x for x in sent):
        return {step["path"][1:]: step["value"] for step in sent}
    return sent


class Fake:
    """Records by path. Enough of Buildium's behaviour to undo against."""

    def __init__(self, records):
        self.records = copy.deepcopy(records)
        self.requests: list[httpx.Request] = []
        self.next_id = 900
        self.on: dict[tuple[str, str], object] = {}

    def __call__(self, request):
        self.requests.append(request)
        method, path = request.method, request.url.path
        special = self.on.get((method, path))
        if special is not None:
            return special(request) if callable(special) else special
        body = plain(request.content)
        if method == "GET":
            if path in self.records:
                return httpx.Response(200, json=self.records[path])
            return httpx.Response(404, json={"UserMessage": "no such record"})
        if method in ("PUT", "PATCH"):
            old = self.records.get(path)
            if old is None:
                return httpx.Response(404, json={"UserMessage": "no such record"})
            self.records[path] = {**(old if method == "PATCH" else {"Id": old.get("Id")}),
                                  **self._stored(body)}
            return httpx.Response(200, json=self.records[path])
        if method == "DELETE":
            if self.records.pop(path, None) is None:
                return httpx.Response(404, json={"UserMessage": "no such record"})
            return httpx.Response(204)
        self.next_id += 1
        self.records[f"{path}/{self.next_id}"] = {"Id": self.next_id, **self._stored(body or {})}
        return httpx.Response(201, json=self.records[f"{path}/{self.next_id}"])

    @staticmethod
    def _stored(body):
        """What a body looks like when read back, for the fields that differ."""
        out = dict(body)
        out.pop("Message", None)  # goes into a task's history, not the task
        if isinstance(out.get("PhoneNumbers"), dict):
            types = {"Home": "Home", "Work": "Office", "Mobile": "Cell", "Fax": "Fax"}
            out["PhoneNumbers"] = [{"Number": v, "Type": types[k]}
                                   for k, v in out["PhoneNumbers"].items() if v]
        if "CategoryId" in out:
            out["Category"] = {"Id": out.pop("CategoryId"), "Name": "Plumbing"}
        if "ExpenseGlAccountId" in out:
            out["ExpenseGLAccountId"] = out.pop("ExpenseGlAccountId")
        return out

    def sent(self, method):
        return [r for r in self.requests if r.method == method]


@pytest.fixture
def start(monkeypatch):
    def begin(records=None, **env):
        monkeypatch.setenv("BUILDIUM_CLIENT_ID", "id-for-tests")
        monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "secret-for-tests")
        monkeypatch.setenv("BUILDIUM_WRITE_MODE", "open")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        runtime.reset()
        fake = Fake(records or {})
        runtime.get_runtime().client._client._transport = httpx.MockTransport(fake)
        return fake
    yield begin
    runtime.reset()


def log_lines():
    path = runtime.get_runtime().config.change_log
    return [json.loads(line) for line in path.read_text().splitlines()]


async def edit(path="/v1/vendors/5", method="PUT", body=None, **kw):
    return await server.call_endpoint(
        method, path, body=body if body is not None else
        {"IsCompany": True, "CompanyName": "New Plumbing", "CategoryId": 3}, **kw)


# -- what is recorded -------------------------------------------------------------


async def test_an_edit_records_the_record_before_and_after(start):
    start({"/v1/vendors/5": VENDOR})
    result = await edit()
    assert result["ok"] is True and result["change"]["id"]
    detail = server.list_changes(change_id=result["change"]["id"])["change"]
    assert detail["before"]["CompanyName"] == "Old Plumbing"
    assert detail["after"]["CompanyName"] == "New Plumbing"
    assert detail["result"] == "done"
    assert {"field": "CompanyName", "before": "Old Plumbing", "after": "New Plumbing"} in (
        detail["changed"])


async def test_the_intent_is_on_disk_before_the_write_is_sent(start):
    """A crash between the two must leave something to look at."""
    fake = start({"/v1/vendors/5": VENDOR})
    seen = []

    def put(request):
        seen.extend(log_lines())
        return httpx.Response(200, json={"Id": 5})

    fake.on["PUT", "/v1/vendors/5"] = put
    await edit()
    assert len(seen) == 1 and seen[0]["before"]["CompanyName"] == "Old Plumbing"


async def test_reads_are_not_recorded(start):
    start({"/v1/vendors/5": VENDOR})
    await server.get_endpoint("/v1/vendors/5")
    assert not runtime.get_runtime().config.change_log.exists()


async def test_the_change_log_is_private(start):
    start({"/v1/vendors/5": VENDOR})
    await edit()
    assert runtime.get_runtime().config.change_log.stat().st_mode & 0o077 == 0


async def test_the_change_log_never_holds_the_credentials(start):
    start({"/v1/vendors/5": {**VENDOR, "Comments": "secret-for-tests"}})
    await edit()
    assert "secret-for-tests" not in runtime.get_runtime().config.change_log.read_text()


async def test_a_write_is_not_sent_if_the_old_record_cannot_be_read(start):
    fake = start({"/v1/vendors/5": VENDOR})
    fake.on["GET", "/v1/vendors/5"] = httpx.Response(500, json={})
    result = await edit()
    assert result["ok"] is False and "not sent" in result["error"].lower()
    assert not fake.sent("PUT")


async def test_a_write_is_not_sent_if_the_log_cannot_be_written(start, monkeypatch):
    fake = start({"/v1/vendors/5": VENDOR})

    def full(_path):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(paths, "open_private_append", full)
    result = await edit()
    assert result["ok"] is False and "No space left" in result["error"]
    assert not fake.sent("PUT")


async def test_recording_can_be_turned_off_on_purpose(start):
    fake = start({"/v1/vendors/5": VENDOR}, BUILDIUM_CHANGE_LOG="off")
    result = await edit()
    assert result["ok"] is True and "off" in result["change"]["undo"]
    assert len(fake.requests) == 1
    assert server.health()["change_log"] is None
    assert "BUILDIUM_CHANGE_LOG" in server.health()["change_log_disabled_reason"]


@pytest.mark.parametrize("reply, recorded", [
    (httpx.Response(422, json={"UserMessage": "no"}), "failed"),
    (httpx.Response(500, json={}), "unknown"),
    (httpx.Response(200, text="<html>maintenance</html>"), "unknown"),
    (httpx.ReadTimeout("slow"), "unknown"),
    (httpx.ConnectError("refused"), "failed"),
])
async def test_the_outcome_is_recorded_as_it_was(start, reply, recorded):
    fake = start({"/v1/vendors/5": VENDOR})

    def put(_request):
        if isinstance(reply, Exception):
            raise reply
        return reply

    fake.on["PUT", "/v1/vendors/5"] = put
    result = await edit()
    assert result["ok"] is False
    assert server.list_changes()["changes"][0]["result"] == recorded


async def test_a_half_written_line_does_not_hide_the_rest(start):
    start({"/v1/vendors/5": VENDOR})
    first = (await edit())["change"]["id"]
    with runtime.get_runtime().config.change_log.open("a") as fh:
        fh.write('{"id": "broken')
    second = (await edit(body={"CompanyName": "Third"}))["change"]["id"]
    listed = server.list_changes()
    assert [c["id"] for c in listed["changes"]] == [second, first]
    assert listed["unreadable_lines"] == 1


async def test_changes_are_listed_newest_first_and_limited(start):
    start({"/v1/vendors/5": VENDOR})
    ids = [(await edit(body={"CompanyName": f"n{i}"}))["change"]["id"] for i in range(4)]
    listed = server.list_changes(limit=2)
    assert [c["id"] for c in listed["changes"]] == [ids[3], ids[2]]
    assert listed["total"] == 4
    assert "before" not in listed["changes"][0], "a record is large; details are per change"


# -- undoing an edit ---------------------------------------------------------------


async def test_an_undo_is_previewed_first(start):
    fake = start({"/v1/vendors/5": VENDOR})
    change = (await edit())["change"]["id"]
    before = len(fake.sent("PUT"))
    preview = await server.undo_change(change)
    assert preview["ok"] is True and preview["applied"] is False
    assert len(fake.sent("PUT")) == before
    assert {"field": "CompanyName", "now": "New Plumbing", "restored_to": "Old Plumbing"} in (
        preview["restores"])


async def test_an_edit_can_be_undone(start):
    fake = start({"/v1/vendors/5": VENDOR})
    change = (await edit())["change"]["id"]
    result = await server.undo_change(change, confirm=True)
    assert result["ok"] is True and result["applied"] is True
    now = fake.records["/v1/vendors/5"]
    assert now["CompanyName"] == "Old Plumbing"
    assert now["PrimaryEmail"] == "old@example.com", "the edit left it out, which cleared it"
    assert now["Category"]["Id"] == 3 and now["ExpenseGLAccountId"] == 70
    assert now["PhoneNumbers"] == VENDOR["PhoneNumbers"]


async def test_a_masked_value_is_never_written_back(start):
    """Buildium returns a tax ID as *****6789. Sent back, that would become it."""
    fake = start({"/v1/vendors/5": VENDOR})
    result = await edit()
    assert "TaxInformation.TaxPayerId" in result["change"]["not_restorable"]
    undone = await server.undo_change(result["change"]["id"], confirm=True)
    assert "TaxInformation.TaxPayerId" in undone["not_restored"]
    assert b"****" not in fake.sent("PUT")[-1].content


async def test_a_field_buildium_never_returns_is_kept_as_the_edit_set_it(start):
    record = {"Id": 7, "FirstName": "Ann", "LastName": "Smith"}
    fake = start({"/v1/rentals/owners/7": record})
    result = await edit("/v1/rentals/owners/7", body={
        "FirstName": "Bob", "LastName": "Smith", "DateOfBirth": "1980-01-01"})
    assert "DateOfBirth" in result["change"]["not_restorable"]
    fake.records["/v1/rentals/owners/7"].pop("DateOfBirth")
    # As Buildium would: the read after the edit did not show it either.
    log = runtime.get_runtime().config.change_log
    lines = log_lines()
    lines[-1]["after"].pop("DateOfBirth")
    log.write_text("".join(json.dumps(line) + "\n" for line in lines))
    await server.undo_change(result["change"]["id"], confirm=True)
    sent = json.loads(fake.sent("PUT")[-1].content)
    assert sent["FirstName"] == "Ann" and sent["DateOfBirth"] == "1980-01-01"


async def test_a_value_the_edit_added_is_cleared(start):
    fake = start({"/v1/vendors/5": VENDOR})
    change = (await edit(body={"CompanyName": "Old Plumbing", "Comments": "added"}))["change"]
    await server.undo_change(change["id"], confirm=True)
    assert json.loads(fake.sent("PUT")[-1].content)["Comments"] is None


async def test_a_patch_is_undone_with_only_what_it_changed(start):
    bill = {"Id": 9, "Memo": "old", "ReferenceNumber": "R1", "VendorId": 5}
    fake = start({"/v1/bills/9": bill})
    change = (await edit("/v1/bills/9", "PATCH", {"Memo": "new"}))["change"]["id"]
    await server.undo_change(change, confirm=True)
    assert plain(fake.sent("PATCH")[-1].content) == {"Memo": "old"}
    assert fake.records["/v1/bills/9"] == bill


async def test_an_undo_is_refused_if_the_record_changed_since(start):
    fake = start({"/v1/vendors/5": VENDOR})
    change = (await edit())["change"]["id"]
    fake.records["/v1/vendors/5"]["CompanyName"] = "Changed in Buildium"
    puts = len(fake.sent("PUT"))
    result = await server.undo_change(change, confirm=True)
    assert result["ok"] is False and "CompanyName" in result["error"]
    assert len(fake.sent("PUT")) == puts


async def test_a_timestamp_alone_is_not_a_later_change(start):
    task = {"Id": 4, "Title": "old", "LastUpdatedDateTime": "2026-12-01T00:00:00Z"}
    fake = start({"/v1/tasks/todorequests/4": task})
    change = (await edit("/v1/tasks/todorequests/4", body={"Title": "new"}))["change"]["id"]
    fake.records["/v1/tasks/todorequests/4"]["LastUpdatedDateTime"] = "2026-12-24T00:00:00Z"
    assert (await server.undo_change(change, confirm=True))["ok"] is True


async def test_an_undo_happens_once_and_can_itself_be_undone(start):
    fake = start({"/v1/vendors/5": VENDOR})
    change = (await edit())["change"]["id"]
    undo = await server.undo_change(change, confirm=True)
    again = await server.undo_change(change, confirm=True)
    assert again["ok"] is False and undo["change"]["id"] in again["error"]
    assert server.list_changes()["changes"][1]["undone_by"] == undo["change"]["id"]
    redo = await server.undo_change(undo["change"]["id"], confirm=True)
    assert redo["ok"] is True
    assert fake.records["/v1/vendors/5"]["CompanyName"] == "New Plumbing"
    # And with the undo undone, the change stands and can be undone again.
    assert (await server.undo_change(change, confirm=True))["ok"] is True


async def test_an_undo_says_what_is_still_different(start):
    """Buildium may accept an undo and not apply all of it."""
    fake = start({"/v1/vendors/5": VENDOR})
    change = (await edit())["change"]["id"]

    def stubborn(request):
        fake.records["/v1/vendors/5"]["CompanyName"] = "Old Plumbing"
        return httpx.Response(200, json={"Id": 5})

    fake.on["PUT", "/v1/vendors/5"] = stubborn
    result = await server.undo_change(change, confirm=True)
    assert result["applied"] is True and result["matches_original"] is False
    assert "PrimaryEmail" in [d["field"] for d in result["still_different"]]


async def test_a_change_that_never_happened_is_not_undone(start):
    fake = start({"/v1/vendors/5": VENDOR})
    fake.on["PUT", "/v1/vendors/5"] = httpx.Response(500, json={})
    await edit()
    change = server.list_changes()["changes"][0]["id"]
    del fake.on["PUT", "/v1/vendors/5"]
    result = await server.undo_change(change, confirm=True)
    assert result["ok"] is False and "never took effect" in result["error"]
    assert len(fake.sent("PUT")) == 1


async def test_a_change_cut_off_midway_can_be_undone(start):
    """No outcome on record: the process died. The record itself says what happened."""
    fake = start({"/v1/vendors/5": VENDOR})
    change = (await edit())["change"]["id"]
    log = runtime.get_runtime().config.change_log
    log.write_text(log.read_text().splitlines()[0] + "\n")
    assert server.list_changes()["changes"][0]["result"] == "unknown"
    result = await server.undo_change(change, confirm=True)
    assert result["ok"] is True
    assert fake.records["/v1/vendors/5"]["CompanyName"] == "Old Plumbing"


# -- the right account, and the guard ------------------------------------------------


@pytest.mark.parametrize("env, words", [
    ({"BUILDIUM_BASE_URL": "https://api.buildium.com",
      "BUILDIUM_DEPLOYMENT_MODE": "production-write"}, "apisandbox.buildium.com"),
    ({"BUILDIUM_CLIENT_ID": "another-account"}, "different"),
])
async def test_an_undo_is_refused_in_another_account(start, monkeypatch, env, words):
    """Record 5 there is somebody else's record 5."""
    start({"/v1/vendors/5": VENDOR})
    change = (await edit())["change"]["id"]
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    runtime.reset()
    fake = Fake({"/v1/vendors/5": VENDOR})
    runtime.get_runtime().client._client._transport = httpx.MockTransport(fake)
    result = await server.undo_change(change, confirm=True)
    assert result["ok"] is False and words in result["error"]
    assert not fake.requests


async def test_an_undo_obeys_the_write_guard(start, monkeypatch):
    start({"/v1/vendors/5": VENDOR})
    change = (await edit())["change"]["id"]
    edited = server.list_changes(change_id=change)["change"]["after"]
    monkeypatch.setenv("BUILDIUM_WRITE_MODE", "fixtures")
    runtime.reset()
    fake = Fake({"/v1/vendors/5": edited})
    runtime.get_runtime().client._client._transport = httpx.MockTransport(fake)
    result = await server.undo_change(change, confirm=True)
    assert result["ok"] is False and result["type"] == "GuardViolation"
    assert not fake.sent("PUT")


async def test_an_unknown_change_is_named(start):
    start()
    result = await server.undo_change("nope")
    assert result["ok"] is False and "nope" in result["error"]


# -- creating and deleting ------------------------------------------------------------


async def test_a_create_that_can_be_deleted_is_undone_by_deleting(start):
    fake = start({})
    made = await edit("/v1/associations/3/boardmembers", "POST",
                      {"AssociationOwnerId": 1, "BoardPositionType": "President"})
    path = f"/v1/associations/3/boardmembers/{made['data']['Id']}"
    assert path in fake.records
    assert made["change"]["undo"] == "available"
    result = await server.undo_change(made["change"]["id"], confirm=True)
    assert result["ok"] is True and path not in fake.records


async def test_a_create_buildium_cannot_delete_says_so_at_once(start):
    fake = start({})
    made = await edit("/v1/vendors", "POST", {"IsCompany": True, "CompanyName": "X"})
    assert made["ok"] is True and "cannot delete" in made["change"]["undo"]
    result = await server.undo_change(made["change"]["id"], confirm=True)
    assert result["ok"] is False and not fake.sent("DELETE")


async def test_a_created_record_edited_since_is_not_deleted(start):
    fake = start({})
    made = await edit("/v1/associations/3/boardmembers", "POST",
                      {"AssociationOwnerId": 1, "BoardPositionType": "President"})
    fake.records[f"/v1/associations/3/boardmembers/{made['data']['Id']}"][
        "BoardPositionType"] = "Secretary"
    result = await server.undo_change(made["change"]["id"], confirm=True)
    assert result["ok"] is False and not fake.sent("DELETE")


async def test_a_delete_is_undone_by_creating_it_again_under_a_new_id(start):
    member = {"Id": 8, "BoardPositionType": "President", "StartDate": "2026-01-01"}
    fake = start({"/v1/associations/3/boardmembers/8": member})
    gone = await edit("/v1/associations/3/boardmembers/8", "DELETE", {}, confirm=True)
    preview = await server.undo_change(gone["change"]["id"])
    assert any("new ID" in note for note in preview["notes"])
    result = await server.undo_change(gone["change"]["id"], confirm=True)
    assert result["ok"] is True
    [(path, made)] = fake.records.items()
    assert re.fullmatch(r"/v1/associations/3/boardmembers/9\d\d", path)
    assert made["BoardPositionType"] == "President"


async def test_a_deleted_listing_is_put_back_at_the_same_address(start):
    listing = {"AvailableDate": "2027-01-01", "Rent": 1500.0, "Contact": {"Id": 6}}
    fake = start({"/v1/rentals/units/4/listing": listing})
    gone = await edit("/v1/rentals/units/4/listing", "DELETE", {}, confirm=True)
    fake.on["PUT", "/v1/rentals/units/4/listing"] = lambda r: httpx.Response(200, json={})
    await server.undo_change(gone["change"]["id"], confirm=True)
    sent = json.loads(fake.sent("PUT")[-1].content)
    assert sent["Rent"] == 1500.0 and sent["ContactId"] == 6


async def test_a_moveout_is_undone_by_its_tenant(start):
    """A move-out has no Id. It is deleted by the tenant's."""
    fake = start({})
    fake.on["POST", "/v1/leases/2/moveouts"] = lambda r: (
        fake.records.update({"/v1/leases/2/moveouts/31": json.loads(r.content)})
        or httpx.Response(201, json=json.loads(r.content)))
    made = await edit("/v1/leases/2/moveouts", "POST",
                      {"TenantId": 31, "MoveOutDate": "2027-01-31"})
    await server.undo_change(made["change"]["id"], confirm=True)
    assert fake.sent("DELETE")[-1].url.path == "/v1/leases/2/moveouts/31"


async def test_inactivating_a_property_is_undone_by_reactivating_it(start):
    fake = start({"/v1/rentals/6": {"Id": 6, "Name": "Elm", "IsActive": True}})
    for name, value in (("inactivationrequest", False), ("reactivationrequest", True)):
        fake.on["POST", f"/v1/rentals/6/{name}"] = lambda r, v=value: (
            fake.records["/v1/rentals/6"].update(IsActive=v) or httpx.Response(204))
    off = await edit("/v1/rentals/6/inactivationrequest", "POST", {})
    assert off["change"]["undo"] == "available"
    assert (await server.undo_change(off["change"]["id"], confirm=True))["ok"] is True
    assert fake.records["/v1/rentals/6"]["IsActive"] is True


async def test_inactivating_what_was_already_inactive_is_not_reversed(start):
    fake = start({"/v1/rentals/6": {"Id": 6, "IsActive": False}})
    fake.on["POST", "/v1/rentals/6/inactivationrequest"] = httpx.Response(204)
    off = await edit("/v1/rentals/6/inactivationrequest", "POST", {})
    result = await server.undo_change(off["change"]["id"], confirm=True)
    assert result["ok"] is False and len(fake.sent("POST")) == 1


async def test_custom_field_values_are_put_back(start):
    path = "/v1/customfields/entityType/Rental/entityId/6/values"
    fake = start({path: [{"Id": 1, "DefinitionId": 10, "RawValue": "old"}]})

    def upsert(request):
        rows = {r["DefinitionId"]: r for r in fake.records[path]}
        for row in json.loads(request.content):
            rows[row["DefinitionId"]] = {"Id": row["DefinitionId"] - 9, **row}
        fake.records[path] = [r for r in rows.values() if r["RawValue"] is not None]
        return httpx.Response(200, json=fake.records[path])

    fake.on["POST", path] = upsert
    change = await edit(path, "POST", [{"DefinitionId": 10, "RawValue": "new"},
                                       {"DefinitionId": 11, "RawValue": "added"}])
    await server.undo_change(change["change"]["id"], confirm=True)
    assert [(r["DefinitionId"], r["RawValue"]) for r in fake.records[path]] == [(10, "old")]


async def test_an_edit_with_no_direct_read_still_records_the_old_values(start):
    """A journal entry has no GET of its own; the transaction it is does, but that
    does not say which side of it is the debit."""
    fake = start({"/v1/generalledger/transactions/77": {"Id": 77, "TotalAmount": 100.0}})
    path = "/v1/generalledger/journalentries/77"
    fake.on["PUT", path] = lambda r: httpx.Response(200, json={"Id": 77})
    result = await edit(path, body={"Memo": "x"})
    detail = server.list_changes(change_id=result["change"]["id"])["change"]
    assert detail["before"]["TotalAmount"] == 100.0
    assert "by hand" in result["change"]["undo"]


# -- files ---------------------------------------------------------------------------


@pytest.fixture
def storage(monkeypatch):
    """The storage host behind a signed URL."""
    from buildium_mcp.client import BuildiumClient

    held: dict[str, bytes] = {}

    async def transfer(self, method, url, purpose, request_path, **kwargs):
        if method == "PUT":
            held[url] = kwargs["content"]
            return httpx.Response(200)
        return httpx.Response(200, content=held.get(url, b"original bytes"),
                              headers={"content-type": "application/pdf"})

    monkeypatch.setattr(BuildiumClient, "_transfer", transfer)
    return held


async def test_an_upload_is_recorded_and_undone_by_deleting_the_file(start, storage, tmp_path):
    source = tmp_path / "invoice.pdf"
    source.write_bytes(b"pdf")
    fake = start({"/v1/bills/9/files": []})

    def ticket(request):
        fake.records["/v1/bills/9/files"] = [{"Id": 40, "PhysicalFileName": "abc.pdf"}]
        fake.records["/v1/bills/9/files/40"] = {"Id": 40, "PhysicalFileName": "abc.pdf"}
        return httpx.Response(201, json={"UploadUrl": "https://s3.example/x",
                                         "PhysicalFileName": "abc.pdf"})

    fake.on["POST", "/v1/bills/9/files/uploads"] = ticket
    fake.on["POST", "/v1/bills/9/files/40/downloadrequest"] = httpx.Response(
        201, json={"DownloadUrl": "https://s3.example/x"})
    made = await server.upload_file(str(source), "Invoice", 1,
                                    upload_path="/v1/bills/9/files/uploads")
    assert made["ok"] is True and made["change"]["undo"] == "available"
    result = await server.undo_change(made["change"]["id"], confirm=True)
    assert result["ok"] is True
    assert fake.sent("DELETE")[-1].url.path == "/v1/bills/9/files/40"


async def test_an_upload_to_the_file_library_cannot_be_undone_and_says_so(
        start, storage, tmp_path):
    source = tmp_path / "lease.pdf"
    source.write_bytes(b"pdf")
    fake = start({})
    fake.on["POST", "/v1/files/uploads"] = httpx.Response(
        201, json={"UploadUrl": "https://s3.example/x", "PhysicalFileName": "abc.pdf"})
    made = await server.upload_file(str(source), "Lease", 1)
    assert made["ok"] is True and "cannot delete" in made["change"]["undo"]


async def test_a_deleted_file_is_kept_and_uploaded_again(start, storage):
    record = {"Id": 40, "Title": "invoice.pdf", "PhysicalFileName": "abc.pdf"}
    fake = start({"/v1/bills/9/files/40": record})
    fake.on["POST", "/v1/bills/9/files/40/downloadrequest"] = httpx.Response(
        201, json={"DownloadUrl": "https://s3.example/old"})
    gone = await edit("/v1/bills/9/files/40", "DELETE", {}, confirm=True)
    assert gone["change"]["undo"] == "available"
    saved = server.list_changes(change_id=gone["change"]["id"])["change"]["saved_file"]
    with open(saved, "rb") as fh:
        assert fh.read() == b"original bytes"
    fake.on["POST", "/v1/bills/9/files/uploads"] = httpx.Response(
        201, json={"UploadUrl": "https://s3.example/new", "PhysicalFileName": "def.pdf"})
    result = await server.undo_change(gone["change"]["id"], confirm=True)
    assert result["ok"] is True and storage["https://s3.example/new"] == b"original bytes"


async def test_a_file_that_cannot_be_kept_is_not_deleted(start, storage):
    fake = start({"/v1/bills/9/files/40": {"Id": 40}})
    fake.on["POST", "/v1/bills/9/files/40/downloadrequest"] = httpx.Response(500, json={})
    result = await edit("/v1/bills/9/files/40", "DELETE", {}, confirm=True)
    assert result["ok"] is False and not fake.sent("DELETE")


async def test_the_change_log_cannot_be_uploaded(start, tmp_path):
    log = tmp_path / "elsewhere.log"
    start({"/v1/vendors/5": VENDOR}, BUILDIUM_CHANGE_LOG=str(log))
    await edit()
    result = await server.upload_file(str(log), "x", 1)
    assert result["ok"] is False and "Refusing to upload" in result["error"]


async def test_a_message_is_not_posted_again_by_an_undo(start):
    """It went into the task's history when the edit was made. It is not a
    field of the task, and sending it back would tell people twice."""
    fake = start({"/v1/tasks/todorequests/4": {"Id": 4, "Title": "old"}})
    made = await edit("/v1/tasks/todorequests/4", body={"Title": "new", "Message": "Hello"})
    result = await server.undo_change(made["change"]["id"], confirm=True)
    sent = json.loads(fake.sent("PUT")[-1].content)
    assert sent["Title"] == "old" and "Message" not in sent
    assert any("Message" in note for note in result["notes"])


@pytest.mark.parametrize("shown, sent", [("15", 15), ("Last day", None)])
async def test_a_number_shown_as_text_goes_back_as_a_number(start, shown, sent):
    card = {"Id": 3, "Name": "Card", "PaymentDueDay": shown}
    fake = start({"/v1/creditcardaccounts/3": card})
    made = await edit("/v1/creditcardaccounts/3", body={"Name": "New"})
    await server.undo_change(made["change"]["id"], confirm=True)
    assert json.loads(fake.sent("PUT")[-1].content).get("PaymentDueDay") == sent


def test_empty_is_empty_however_buildium_writes_it():
    from buildium_mcp.changes import differences
    assert differences({"a": None, "b": []}, {"a": "", "c": {}}) == []
    assert differences({"a": 0}, {"a": None}) == [("a", 0, None)]
    assert differences({"a": False}, {"a": None}) == [("a", False, None)]


# -- found by review ---------------------------------------------------------------


@pytest.mark.parametrize("provider, kept", [("None", True), (None, True), ("YouTube", False)])
async def test_an_image_buildium_hosts_is_kept_before_it_is_deleted(
        start, storage, provider, kept):
    """The spec's word for "hosted here" is the text "None"."""
    path = "/v1/rentals/9/images/40"
    fake = start({path: {"Id": 40, "PhysicalFileName": "k.jpg", "Provider": provider}})
    fake.on["POST", f"{path}/downloadrequests"] = httpx.Response(
        201, json={"DownloadUrl": "https://s3.example/old"})
    gone = await edit(path, "DELETE", {}, confirm=True)
    assert (gone["change"]["undo"] == "available") is kept


async def test_a_long_list_is_recorded_whole(start):
    """Buildium sends fifty at a time unless asked for more."""
    fake = start({})
    vendors = [{"Id": i} for i in range(1, 81)]
    path = "/v1/rentals/9/vendors"

    def page(request):
        limit = int(request.url.params.get("limit", 50))
        offset = int(request.url.params.get("offset", 0))
        return httpx.Response(200, json=vendors[offset:offset + limit],
                              headers={"X-Total-Count": str(len(vendors))})

    def put(request):
        vendors[:] = [{"Id": i} for i in json.loads(request.content)["VendorIds"]]
        return httpx.Response(200, json=vendors[:50])

    fake.on["GET", path], fake.on["PUT", path] = page, put
    change = (await edit(path, body={"VendorIds": [1]}))["change"]["id"]
    await server.undo_change(change, confirm=True)
    assert len(vendors) == 80


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_a_record_that_cannot_be_found_is_not_changed(start, method):
    """Its undo would have been to delete it: there was "nothing here before"."""
    fake = start({})
    fake.on[method, "/v1/inventoryasset/7"] = httpx.Response(200, json={"Id": 7})
    result = await edit("/v1/inventoryasset/7", method, {"Name": "x"}, confirm=True)
    assert result["ok"] is False and result["status"] == 404
    assert not fake.sent(method)


async def test_an_undo_that_got_no_answer_can_be_tried_again(start):
    fake = start({"/v1/vendors/5": VENDOR})
    change = (await edit())["change"]["id"]

    def timeout(_request):
        raise httpx.ReadTimeout("slow")

    fake.on["PUT", "/v1/vendors/5"] = timeout
    assert (await server.undo_change(change, confirm=True))["ok"] is False
    del fake.on["PUT", "/v1/vendors/5"]
    assert (await server.undo_change(change, confirm=True))["ok"] is True
    assert fake.records["/v1/vendors/5"]["CompanyName"] == "Old Plumbing"


async def test_a_recreation_that_got_no_answer_is_not_repeated(start):
    """The new record has an ID nobody saw, so a second try could make two."""
    fake = start({"/v1/associations/3/boardmembers/8": {"Id": 8, "StartDate": "2026-01-01"}})
    gone = await edit("/v1/associations/3/boardmembers/8", "DELETE", {}, confirm=True)

    def timeout(_request):
        raise httpx.ReadTimeout("slow")

    fake.on["POST", "/v1/associations/3/boardmembers"] = timeout
    await server.undo_change(gone["change"]["id"], confirm=True)
    result = await server.undo_change(gone["change"]["id"], confirm=True)
    assert result["ok"] is False and "never got an answer" in result["error"]
    assert len(fake.sent("POST")) == 1


async def test_a_signed_upload_url_is_not_recorded(start):
    fake = start({})
    fake.on["POST", "/v1/bills/9/files/uploads"] = httpx.Response(201, json={
        "UploadUrl": "https://s3.example/x?sig=SIGNED", "PhysicalFileName": "abc.pdf",
        "Headers": {"x-amz-security-token": "TOKEN"}})
    await edit("/v1/bills/9/files/uploads", "POST", {"FileName": "a.pdf"})
    text = runtime.get_runtime().config.change_log.read_text()
    assert "SIGNED" not in text and "TOKEN" not in text and "abc.pdf" in text


@pytest.mark.parametrize("where", ["{tmp}/id_rsa", "../../id_rsa", "link"])
async def test_an_undo_uploads_only_from_its_own_folder(start, storage, tmp_path, where):
    record = {"Id": 40, "Title": "invoice.pdf", "PhysicalFileName": "abc.pdf"}
    fake = start({"/v1/bills/9/files/40": record})
    fake.on["POST", "/v1/bills/9/files/40/downloadrequest"] = httpx.Response(
        201, json={"DownloadUrl": "https://s3.example/old"})
    gone = await edit("/v1/bills/9/files/40", "DELETE", {}, confirm=True)
    fake.on["POST", "/v1/bills/9/files/uploads"] = httpx.Response(
        201, json={"UploadUrl": "https://s3.example/new", "PhysicalFileName": "def.pdf"})
    (tmp_path / "id_rsa").write_text("PRIVATE")
    if where == "link":
        (paths.deleted_files_dir() / "link").symlink_to(tmp_path / "id_rsa")
    log = runtime.get_runtime().config.change_log
    lines = log_lines()
    lines[0]["saved_file"] = where.format(tmp=tmp_path)
    log.write_text("".join(json.dumps(line) + "\n" for line in lines))
    result = await server.undo_change(gone["change"]["id"], confirm=True)
    assert result["ok"] is False and b"PRIVATE" not in storage.values()


async def test_the_copy_is_dropped_if_buildium_refuses_the_delete(start, storage):
    fake = start({"/v1/bills/9/files/40": {"Id": 40, "PhysicalFileName": "abc.pdf"}})
    fake.on["POST", "/v1/bills/9/files/40/downloadrequest"] = httpx.Response(
        201, json={"DownloadUrl": "https://s3.example/old"})
    fake.on["DELETE", "/v1/bills/9/files/40"] = httpx.Response(422, json={})
    await edit("/v1/bills/9/files/40", "DELETE", {}, confirm=True)
    assert not list(paths.deleted_files_dir().iterdir())


async def test_a_call_cancelled_after_the_answer_keeps_the_answer(start):
    import asyncio
    fake = start({})
    reached = asyncio.Event()
    path = "/v1/associations/3/boardmembers"
    client = runtime.get_runtime().client
    real = client.request

    async def request(method, where, **kw):
        if method == "GET" and where.startswith(path):
            reached.set()
            await asyncio.sleep(60)
        return await real(method, where, **kw)

    client.request = request
    task = asyncio.create_task(edit(path, "POST", {"BoardPositionType": "President"}))
    await reached.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    client.request = real
    change = server.list_changes()["changes"][0]
    assert change["result"] == "done" and change["undo"] == "available"
    assert len(fake.sent("POST")) == 1


async def test_account_numbers_are_not_shown_whole(start):
    bank = {"Id": 2, "Name": "Old", "AccountNumber": "****7890",
            "AccountNumberUnmasked": "1234567890", "RoutingNumber": "021000021"}
    fake = start({"/v1/bankaccounts/2": bank})
    change = (await edit("/v1/bankaccounts/2", body={"Name": "New"}))["change"]["id"]
    shown = json.dumps(server.list_changes(change_id=change))
    shown += json.dumps(await server.undo_change(change))
    assert "1234567890" not in shown and "021000021" not in shown and "7890" in shown
    await server.undo_change(change, confirm=True)
    assert json.loads(fake.sent("PUT")[-1].content)["AccountNumber"] == "1234567890"


async def test_a_slow_write_does_not_hold_up_another_record(start):
    import asyncio
    fake = start({"/v1/vendors/5": VENDOR, "/v1/vendors/6": {**VENDOR, "Id": 6}})
    client = runtime.get_runtime().client
    real, hold = client.request, asyncio.Event()

    async def request(method, where, **kw):
        if where == "/v1/vendors/5" and method == "PUT":
            await hold.wait()
        return await real(method, where, **kw)

    client.request = request
    slow = asyncio.create_task(edit())
    await asyncio.sleep(0)
    done = await asyncio.wait_for(edit("/v1/vendors/6"), 2)
    assert done["ok"] is True and not slow.done()
    hold.set()
    assert (await slow)["ok"] is True
    assert len(fake.sent("PUT")) == 2


async def test_an_edit_made_during_an_undo_is_not_overwritten(start):
    fake = start({"/v1/vendors/5": VENDOR})
    change = (await edit())["change"]["id"]
    client = runtime.get_runtime().client
    real, reads = client.request, []

    async def request(method, where, **kw):
        answer = await real(method, where, **kw)
        if method == "GET":
            reads.append(where)
            if len(reads) == 1:  # after the undo looked, before it wrote
                fake.records["/v1/vendors/5"] = {
                    **fake.records["/v1/vendors/5"], "Comments": "a colleague's"}
        return answer

    client.request = request
    result = await server.undo_change(change, confirm=True)
    assert result["ok"] is False and "Comments" in result["error"]
    assert fake.records["/v1/vendors/5"]["Comments"] == "a colleague's"


async def test_two_servers_do_not_undo_one_change_twice(start):
    fake = start({"/v1/associations/3/boardmembers/8": {"Id": 8, "StartDate": "2026-01-01"}})
    gone = await edit("/v1/associations/3/boardmembers/8", "DELETE", {}, confirm=True)
    log = runtime.get_runtime().changes
    wait = log.sole_undo
    log.sole_undo = lambda: wait(0.1)
    async with wait():  # another process, undoing
        result = await server.undo_change(gone["change"]["id"], confirm=True)
    assert result["ok"] is False and "another" in result["error"].lower()
    assert not fake.sent("POST")
    assert (await server.undo_change(gone["change"]["id"], confirm=True))["ok"] is True


async def test_a_create_edited_since_is_kept_even_if_it_was_never_read_back(start):
    fake = start({})
    path = "/v1/associations/3/boardmembers"
    fake.on["GET", f"{path}/901"] = httpx.Response(500, json={})
    made = await edit(path, "POST", {"BoardPositionType": "President"})
    del fake.on["GET", f"{path}/901"]
    fake.records[f"{path}/901"]["BoardPositionType"] = "Secretary"
    result = await server.undo_change(made["change"]["id"], confirm=True)
    assert result["ok"] is False and not fake.sent("DELETE")


@pytest.mark.parametrize("line", [
    '{"id": "a"}', '{"id": 5}', "[]", "null", '"x"', "[" * 100_000,
    '{"id": "a", "ts": "t", "host": "h", "account": "a", "method": "PUT", "path": 5}',
    '{"id": "a", "ts": "t", "host": "h", "account": "a", "method": "PUT", "path": "/v1/x",'
    ' "undoes": ["x"]}',
    '{"outcome_of": "nothing"}', '{"outcome_of": ["x"]}',
])
async def test_a_strange_line_does_not_break_the_log(start, line):
    start({"/v1/vendors/5": VENDOR})
    change = (await edit())["change"]["id"]
    with runtime.get_runtime().config.change_log.open("a") as fh:
        fh.write(line + "\n")
    listed = server.list_changes()
    assert [c["id"] for c in listed["changes"]] == [change]
    assert listed["unreadable_lines"] == 1
    assert (await server.undo_change(change, confirm=True))["ok"] is True


async def test_another_accounts_change_is_marked_so(start, monkeypatch):
    start({"/v1/vendors/5": VENDOR})
    await edit()
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "another-account")
    runtime.reset()
    row = server.list_changes()["changes"][0]
    assert "different Buildium client ID" in row["undo"]


async def test_a_refusal_that_could_not_be_recorded_says_so(start, monkeypatch):
    fake = start({"/v1/vendors/5": VENDOR})
    fake.on["PUT", "/v1/vendors/5"] = httpx.Response(422, json={"UserMessage": "no"})
    log, lines = runtime.get_runtime().changes, []
    real = log._append

    def append(line):
        lines.append(line)
        if len(lines) > 1:
            raise OSError(28, "No space left on device")
        real(line)

    monkeypatch.setattr(log, "_append", append)
    result = await edit()
    assert result["status"] == 422 and "No space left" in result["change"]["warning"]


async def test_a_key_that_may_not_read_is_told_what_is_wrong(start):
    fake = start({"/v1/vendors/5": VENDOR})
    fake.on["GET", "/v1/vendors/5"] = httpx.Response(403, json={})
    result = await edit()
    assert result["status"] == 403 and not fake.sent("PUT")


# -- reading the history ---------------------------------------------------------------


@pytest.mark.parametrize("record, name", [
    ({"CompanyName": "Acme", "Category": {"Name": "Plumbing"}}, "Acme"),
    ({"FirstName": "Ann", "LastName": "Smith"}, "Ann Smith"),
    ({"Name": "Elm"}, "Elm"), ({"Category": {"Name": "Plumbing"}}, "New Plumbing"),
])
async def test_a_change_is_listed_under_the_records_own_name(start, record, name):
    start({"/v1/vendors/5": {"Id": 5, **record}})
    await edit()
    row = server.list_changes()["changes"][0]
    assert row["name"] == name


async def test_a_listed_change_says_which_fields(start):
    start({"/v1/vendors/5": VENDOR})
    await edit()
    row = server.list_changes()["changes"][0]
    assert "CompanyName" in row["changed"] and "PrimaryEmail" in row["changed"]
    assert row["host"] == "apisandbox.buildium.com"


async def test_the_list_can_start_at_a_date(start):
    start({"/v1/vendors/5": VENDOR})
    await edit()
    assert server.list_changes(since="2000-01-01")["total"] == 1
    assert server.list_changes(since="2999-01-01")["changes"] == []
    assert "2026-12-24" in server.list_changes(since="last week")["error"]


async def test_a_change_with_no_reading_after_it_is_not_shown_as_a_wipe(start):
    fake = start({"/v1/vendors/5": VENDOR})
    fake.on["PUT", "/v1/vendors/5"] = httpx.Response(500, json={})
    await edit()
    change = server.list_changes(change_id=server.list_changes()["changes"][0]["id"])["change"]
    assert "changed" not in change


async def test_a_blocked_undo_names_the_later_change(start):
    start({"/v1/vendors/5": VENDOR})
    first = (await edit())["change"]["id"]
    second = (await edit(body={"CompanyName": "Third"}))["change"]["id"]
    refused = await server.undo_change(first, confirm=True)
    assert refused["ok"] is False and second in refused["error"]
    assert (await server.undo_change(second, confirm=True))["ok"] is True
    assert (await server.undo_change(first, confirm=True))["ok"] is True


async def test_an_upload_storage_never_confirmed_can_be_looked_for(start, tmp_path, monkeypatch):
    from buildium_mcp.client import BuildiumClient, BuildiumError
    source = tmp_path / "a.pdf"
    source.write_bytes(b"x")
    folder = "/v1/bills/9/files"
    fake = start({folder: [{"Id": 40, "PhysicalFileName": "abc.pdf"}]})
    fake.on["POST", f"{folder}/uploads"] = httpx.Response(
        201, json={"UploadUrl": "https://s3.example/x", "PhysicalFileName": "abc.pdf"})

    async def cut_off(self, *a, **k):
        raise BuildiumError("cut off", uncertain=True)

    monkeypatch.setattr(BuildiumClient, "_transfer", cut_off)
    made = await server.upload_file(str(source), "A", 1, upload_path=f"{folder}/uploads")
    preview = await server.undo_change(made["change"]["id"])
    assert preview["ok"] is True and preview["would_send"]["path"] == f"{folder}/40"


async def test_clearing_transactions_is_undone_by_unclearing_them(start):
    base = "/v1/bankaccounts/2/reconciliations/3"
    fake = start({})
    for ending in ("cleartransactionsrequest", "uncleartransactionsrequest"):
        fake.on["POST", f"{base}/{ending}"] = httpx.Response(204)
    made = await edit(f"{base}/cleartransactionsrequest", "POST", {"TransactionIds": [7, 8]})
    result = await server.undo_change(made["change"]["id"], confirm=True)
    assert result["ok"] is True and result["notes"]
    last = fake.sent("POST")[-1]
    assert last.url.path.endswith("/uncleartransactionsrequest")
    assert json.loads(last.content) == {"TransactionIds": [7, 8]}


async def test_an_action_is_not_called_a_record(start):
    path = "/v1/bankaccounts/2/reconciliations/3/finalizerequest"
    fake = start({})
    fake.on["POST", path] = httpx.Response(204)
    made = await edit(path, "POST", {})
    assert "delete" not in made["change"]["undo"] and "reverses" in made["change"]["undo"]


async def test_undoing_a_create_shows_what_will_go(start):
    start({})
    made = await edit("/v1/associations/3/boardmembers", "POST", {"BoardPositionType": "President"})
    preview = await server.undo_change(made["change"]["id"])
    assert preview["deletes"]["BoardPositionType"] == "President"


async def test_an_unusable_log_is_not_an_empty_one(start, tmp_path):
    (tmp_path / "file").write_text("x")
    start({}, BUILDIUM_CHANGE_LOG=str(tmp_path / "file" / "x.log"))
    assert server.list_changes()["ok"] is False
    assert (await server.undo_change("x"))["ok"] is False


def test_a_listed_value_goes_back_as_the_request_spells_it():
    from buildium_mcp.changes import rebuild
    index = runtime.get_index()
    schema = index.body_schema(index.get("PUT", "/v1/bankaccounts/{bankAccountId}"))
    assert rebuild(index, schema, {"BankAccountType": "checking"}) == {
        "BankAccountType": "Checking"}
    assert rebuild(index, schema, {"BankAccountType": "Offshore"}) == {}
