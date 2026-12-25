"""What a review found in the code written after the live test."""

import json

import httpx
import pytest
from test_changes import (  # noqa: F401 (fixtures)
    VENDOR,
    edit,
    start,
)
from test_undo_findings import body, ok, undo
from test_undo_live_findings import GROUP, VALUES, forgetful

from buildium_mcp import server

TASK = "/v1/tasks/todorequests/4"
OWNER = "/v1/rentals/owners/8"
ADDRESS = {"AddressLine1": "1 Way", "AddressLine2": None, "City": "Boston"}


@pytest.mark.parametrize("path, record, sent", [
    # Its only effect is one no reading shows.
    (OWNER, {"Id": 8, "FirstName": "A", "Address": ADDRESS},
     {"FirstName": "A", "DateOfBirth": "1990-01-01", "Address": {"AddressLine1": "1 Way"}}),
    (TASK, {"Id": 4, "Title": "a", "DueDate": "2026-12-30"},
     {"Title": "a", "DueDate": "2026-12-30T00:00:00", "Message": "Hello"}),
    # The same, said another way.
    (TASK, {"Id": 4, "Title": "a", "DueDate": "2026-12-30", "AssignedToUserId": 2},
     {"Title": "a", "DueDate": "2026-12-30T00:00:00Z", "AssignedToUserId": "2"}),
    ("/v1/vendors/5", VENDOR, {"CompanyName": "Old Plumbing", "TaxInformation": {
        "TaxPayerId": "12-3456789", "TaxPayerType": "EIN"}}),
    ("/v1/bills/9", {"Id": 9, "Memo": "a", "Lines": [
        {"Id": 1, "Amount": 5.0, "Memo": None, "GLAccount": {"Id": 7}}]},
     {"Memo": "a", "Lines": [{"Amount": 5, "GlAccountId": 7}]}),
])
async def test_an_edit_that_worked_is_not_doubted(start, path, record, sent):
    """A warning here had people send it again, and a message twice."""
    fake = start({path: record})
    fake.on["PUT", path] = ok({})
    assert "warning" not in (await edit(path, body=sent))["change"]


async def test_the_warning_does_not_say_to_send_it_again(start):
    fake = start({GROUP: {"Id": 3, "Name": "old"}})
    forgetful(fake, times=1)
    warning = (await edit(GROUP, body={"Name": "new"}))["change"]["warning"]
    assert "send the edit again" not in warning and "Look at the record" in warning


async def test_a_dropped_custom_field_value_and_a_dropped_switch_are_pointed_out(start):
    path = "/v1/rentals/6/inactivationrequest"
    fake = start({VALUES: [], "/v1/rentals/6": {"Id": 6, "IsActive": True}})
    fake.on["POST", VALUES], fake.on["POST", path] = ok([]), httpx.Response(204)
    row = [{"DefinitionId": 7, "RawValue": "x"}]
    assert "warning" in (await edit(VALUES, "POST", row))["change"]
    assert "warning" in (await edit(path, "POST", {}))["change"]
    fake.records["/v1/rentals/6"]["IsActive"] = False
    assert "warning" not in (await edit(path, "POST", {}))["change"]
    fake.records[VALUES] = [{"Id": 1, **row[0]}]
    assert "warning" not in (await edit(VALUES, "POST", [{"Id": 1, **row[0]}]))["change"]


async def test_an_undo_with_nothing_visible_to_restore_is_sent_once(start):
    """The tax ID it cannot restore is not a reason to try three times."""
    tax = {"TaxPayerIdType": "EIN", "TaxPayerId": "*****6789"}
    fake = start({"/v1/vendors/5": {**VENDOR, "TaxInformation": tax}})

    def put(request):
        sent = json.loads(request.content)
        fake.records["/v1/vendors/5"]["TaxInformation"] = {
            **tax, "TaxPayerId": "*****" + sent["TaxInformation"]["TaxPayerId"][-4:]}
        return ok({})

    fake.on["PUT", "/v1/vendors/5"] = put
    made = await edit(body={"CompanyName": "Old Plumbing", "TaxInformation": {
        "TaxPayerId": "98-7654321", "TaxPayerType": "EIN"}})
    result = await undo(made)
    assert len(fake.sent("PUT")) == 2
    assert not any("did not change" in note for note in result.get("notes", []))


async def test_an_ignored_undo_does_not_count_as_one(start):
    fake = start({GROUP: {"Id": 3, "Name": "old"}})
    made = await edit(GROUP, body={"Name": "new"})
    forgetful(fake, times=3)
    failed = await undo(made)
    assert failed["ok"] is False and "did not change" in failed["error"]
    rows = {c["id"]: c for c in server.list_changes()["changes"]}
    assert "undone_by" not in rows[made["change"]["id"]]
    tries = [c for c in rows.values() if c.get("undoes")]
    assert [c["result"] for c in tries] == ["ignored"] * 3
    assert all("not available" in c["undo"] for c in tries)
    assert (await undo(made))["matches_original"] is True


@pytest.mark.parametrize("second", [httpx.ReadTimeout("slow"), httpx.Response(500, json={})])
async def test_a_second_try_that_worked_without_an_answer_is_the_undo(start, second):
    fake = start({GROUP: {"Id": 3, "Name": "old"}})
    made = await edit(GROUP, body={"Name": "new"})
    tries = []

    def put(request):
        tries.append(1)
        if len(tries) == 1:
            return ok({})
        fake.records[GROUP] = {"Id": 3, **json.loads(request.content)}
        if isinstance(second, Exception):
            raise second
        return second

    fake.on["PUT", GROUP] = put
    result = await undo(made)
    assert result["ok"] is True and result["matches_original"] is True
    row = server.list_changes(change_id=made["change"]["id"])["change"]
    assert row["undone_by"] == result["change"]["id"]
    del fake.on["PUT", GROUP]
    assert (await undo(result["change"]["id"]))["ok"] is True


async def test_a_second_try_that_failed_says_what_happened_to_the_first(start):
    fake = start({GROUP: {"Id": 3, "Name": "old"}})
    made = await edit(GROUP, body={"Name": "new"})
    answers = iter([ok({}), httpx.Response(422, json={"UserMessage": "locked"})])
    fake.on["PUT", GROUP] = lambda r: next(answers)
    result = await undo(made)
    assert result["ok"] is False
    assert "locked" in result["error"] and "accepted" in result["error"]


@pytest.mark.parametrize("sent", [
    {"rental": {"RentalOwners": True}}, {"Rental": {"RentalOwners": True}, "Lease": None}])
async def test_sharing_is_undone_however_the_edit_was_written(start, sent):
    path = "/v1/files/4/sharing"
    off = {"Rental": {"RentalOwners": False}, "Lease": {"RentalOwners": False}}
    on = {"Rental": {"RentalOwners": True}, "Lease": {"RentalOwners": True}}
    fake = start({path: off})
    states = iter([on, off])
    fake.on["PUT", path] = lambda r: fake.records.update({path: next(states)}) or ok({})
    await undo(await edit(path, body=sent))
    assert body(fake, "PUT") == {"Rental": {"RentalOwners": False}}
