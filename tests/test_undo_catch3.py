"""The last of what deliberate breaks of the undo code showed no test holding."""

import asyncio
import json

import httpx
import pytest
from test_changes import (  # noqa: F401 (fixtures)
    VENDOR,
    edit,
    start,
    storage,
)

from buildium_mcp import paths, runtime, server

RENT = "/v1/leases/2/rent/3"
BOARD = "/v1/associations/3/boardmembers"
ASSET = "/v1/inventoryasset/3"


def rent(amount):
    return {"Id": 3, "RentCycle": "Monthly", "BackdateCharges": False,
            "Charges": [{"Id": 1, "GLAccountId": 5, "Amount": amount}]}


def renting(start):
    fake = start({RENT: rent(1000.0)})
    fake.on["PUT", RENT] = lambda r: fake.records.update(
        {RENT: rent(json.loads(r.content)["Charges"][0]["Amount"])}) or httpx.Response(200, json={})
    return fake


async def test_no_undo_is_offered_that_lacks_what_buildium_requires(start):
    renting(start)
    made = await edit(RENT, body={"RentCycle": "Monthly", "Charges": [
        {"GlAccountId": 5, "Amount": 1100.0}]})
    assert "requires Charges[0].NextDueDate" in made["change"]["undo"]


async def test_backdated_charges_are_said_to_stay(start):
    renting(start)
    body = {"RentCycle": "Monthly", "BackdateCharges": True, "Charges": [
        {"GlAccountId": 5, "Amount": 1100.0, "NextDueDate": "2027-02-01"}]}
    made = await edit(RENT, body=body)
    preview = await server.undo_change(made["change"]["id"])
    assert any("stay posted" in note for note in preview["notes"])
    made = await edit(RENT, body={**body, "BackdateCharges": False})
    preview = await server.undo_change(made["change"]["id"])
    assert not any("stay posted" in note for note in preview.get("notes", []))


@pytest.mark.parametrize("method", ["POST", "DELETE"])
async def test_a_create_or_delete_is_not_undone_twice(start, method):
    fake = start({f"{BOARD}/8": {"Id": 8, "StartDate": "2026-01-01"}})
    made = await edit(BOARD if method == "POST" else f"{BOARD}/8", method,
                      {"StartDate": "2026-01-01"}, confirm=True)
    undo = await server.undo_change(made["change"]["id"], confirm=True)
    sent = len(fake.requests)
    again = await server.undo_change(made["change"]["id"], confirm=True)
    assert undo["ok"] is True and undo["change"]["id"] in again["error"]
    assert not [r for r in fake.requests[sent:] if r.method != "GET"]


async def test_undoing_an_ordinary_create_does_not_talk_about_fields(start):
    fake = start({})
    made = await edit(BOARD, "POST", {"StartDate": "2026-01-01"})
    notes = (await server.undo_change(made["change"]["id"]))["notes"]
    assert notes == ["Anything added to the record since goes with it."]
    made = await edit("/v1/customfields/entityType/Rental/definitions", "POST", {"Name": "X"})
    fake.records[f"/v1/customfields/definitions/{made['data']['Id']}"] = made["data"]
    notes = (await server.undo_change(made["change"]["id"]))["notes"]
    assert "on any record" in notes[0]


async def test_a_list_that_cannot_be_read_whole_stops_the_write(start):
    fake = start({})
    path = "/v1/rentals/9/vendors"

    def page(request):
        offset = int(request.url.params["offset"])
        rows = [{"Id": i} for i in range(offset, min(offset + 1000, 2001))]
        return httpx.Response(200, json=rows, headers={  # one is added during the read
            "X-Total-Count": "2001" if offset else "2000"})

    fake.on["GET", path] = page
    result = await edit(path, body={"VendorIds": [1]})
    assert result["ok"] is False and "in full" in result["error"] and not fake.sent("PUT")


@pytest.mark.parametrize("status, kind", [(200, "Rental"), (404, "Association"), (500, None)])
async def test_whose_an_asset_is(start, status, kind):
    fake = start({ASSET: {"Id": 3, "Name": "a", "PropertyId": 6}})
    fake.on["GET", "/v1/rentals/6"] = httpx.Response(status, json={})
    made = await edit(ASSET, body={"Name": "b"})
    before = server.list_changes(change_id=made["change"]["id"])["change"]["before"]
    assert before.get("EntityType") == kind


async def test_a_call_cancelled_on_its_way_is_unknown(start):
    start({"/v1/vendors/5": VENDOR})
    client, out = runtime.get_runtime().client, asyncio.Event()
    real = client.request

    async def request(method, where, **kw):
        if method == "PUT":
            out.set()
            await asyncio.sleep(60)
        return await real(method, where, **kw)

    client.request = request
    task = asyncio.create_task(edit())
    await out.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    lines = runtime.get_runtime().config.change_log.read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[1])["result"] == "unknown"


async def test_a_patch_says_only_its_own_fields_are_lost(start):
    start({"/v1/bills/9": {"Id": 9, "Memo": "a", "VendorId": 5, "ReferenceNumber": "<redacted>"}})
    made = await edit("/v1/bills/9", "PATCH", {"Memo": "b"})
    assert "not_restorable" not in made["change"]


async def test_rows_are_not_matched_when_there_are_more_of_them(start):
    """The edit's second charge says nothing about what the first one was."""
    renting(start)
    row = {"GlAccountId": 5, "Amount": 1100.0, "NextDueDate": "2027-02-01"}
    made = await edit(RENT, body={"RentCycle": "Monthly", "Charges": [row, row]})
    assert "requires" in made["change"]["undo"]


async def test_the_later_change_named_is_to_this_record_and_still_stands(start):
    fake = start({"/v1/vendors/5": VENDOR, "/v1/vendors/6": {**VENDOR, "Id": 6}})
    first = (await edit())["change"]["id"]
    other = (await edit("/v1/vendors/6"))["change"]["id"]
    fake.records["/v1/vendors/5"]["CompanyName"] = "By hand"
    refused = await server.undo_change(first)
    assert other not in refused["error"] and "later change" not in refused["error"]


async def test_a_kept_file_has_an_ending_and_a_private_folder(start, storage):
    paths.deleted_files_dir().mkdir(parents=True, mode=0o755)
    path = "/v1/bills/9/files/40"
    fake = start({path: {"Id": 40, "Title": "March invoice", "PhysicalFileName": "x1.pdf"}})
    fake.on["POST", f"{path}/downloadrequest"] = httpx.Response(
        201, json={"DownloadUrl": "https://s3.example/old"})
    gone = await edit(path, "DELETE", {}, confirm=True)
    preview = await server.undo_change(gone["change"]["id"])
    assert preview["would_send"]["body"]["FileName"] == "March invoice.pdf"
    assert paths.deleted_files_dir().stat().st_mode & 0o077 == 0


async def test_a_ledger_account_number_is_not_hidden(start):
    start({"/v1/glaccounts/4": {"Id": 4, "Name": "a", "AccountNumber": "10001000"}})
    made = await edit("/v1/glaccounts/4", body={"Name": "b", "AccountNumber": "20002000"})
    shown = json.dumps(server.list_changes(change_id=made["change"]["id"]))
    assert "10001000" in shown and "20002000" in shown


async def test_undoing_a_switch_twice_is_refused(start):
    fake = start({"/v1/rentals/6": {"Id": 6, "IsActive": True}})
    for name, value in (("inactivationrequest", False), ("reactivationrequest", True)):
        fake.on["POST", f"/v1/rentals/6/{name}"] = lambda r, v=value: (
            fake.records["/v1/rentals/6"].update(IsActive=v) or httpx.Response(204))
    off = await edit("/v1/rentals/6/inactivationrequest", "POST", {})
    assert (await server.undo_change(off["change"]["id"], confirm=True))["ok"] is True
    again = await server.undo_change(off["change"]["id"], confirm=True)
    assert "already undone" in again["error"] and len(fake.sent("POST")) == 2


async def test_a_new_record_buildium_does_not_show_yet_is_still_known(start):
    """What the create answered is kept, and an undo still compares with it."""
    fake = start({})
    fake.on["GET", f"{BOARD}/901"] = httpx.Response(404, json={})
    made = await edit(BOARD, "POST", {"BoardPositionType": "President"})
    del fake.on["GET", f"{BOARD}/901"]
    change = server.list_changes(change_id=made["change"]["id"])["change"]
    assert change["after"]["BoardPositionType"] == "President"
    assert (await server.undo_change(made["change"]["id"], confirm=True))["ok"] is True
