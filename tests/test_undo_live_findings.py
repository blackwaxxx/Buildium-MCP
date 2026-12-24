"""What a real sandbox did that the documentation did not say."""

import json

import httpx
import pytest
from test_changes import (  # noqa: F401 (fixtures)
    edit,
    start,
)
from test_undo_findings import body, ok, undo

ASSET = "/v1/inventoryasset/3"


@pytest.mark.parametrize("kind, sent", [("Asset", False), ("Inventory", True)])
@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_an_assets_quantity_is_shown_and_not_accepted(start, kind, sent, method):
    """422 "Quantity must be empty for Asset items", of a reading that says 1."""
    record = {"Id": 3, "Name": "a", "CategoryId": 2, "ItemType": kind, "Status": "InService",
              "PropertyId": 6, "Quantity": 1, "MinimumQuantityInStorage": None}
    fake = start({ASSET: record, "/v1/rentals/6": {"Id": 6}})
    fake.on["PUT", ASSET] = lambda r: fake.records.update(
        {ASSET: {**record, "Name": json.loads(r.content)["Name"]}}) or ok({})
    fake.on["POST", "/v1/inventoryasset"] = httpx.Response(201, json={"Id": 4})
    made = await edit(ASSET, method, {"Name": "b"}, confirm=True)
    await undo(made)
    assert ("Quantity" in body(fake, "PUT" if method == "PUT" else "POST")) is sent


# -- PATCH -------------------------------------------------------------------------


async def test_a_patch_goes_out_as_buildium_wants_it(start):
    """The spec shows an object. The sandbox refused one, "The provided JSON patch
    document is invalid", and took a list of operations."""
    fake = start({"/v1/bills/9": {"Id": 9, "Memo": "old", "VendorId": 5}})
    fake.on["PATCH", "/v1/bills/9"] = patched(fake, "/v1/bills/9")
    made = await edit("/v1/bills/9", "PATCH", {"Memo": "new", "VendorId": None})
    assert json.loads(fake.sent("PATCH")[-1].content) == [
        {"op": "replace", "path": "/Memo", "value": "new"},
        {"op": "replace", "path": "/VendorId", "value": None}]
    result = await undo(made)
    assert result["matches_original"] is True
    assert fake.records["/v1/bills/9"] == {"Id": 9, "Memo": "old", "VendorId": 5}


def patched(fake, path):
    def apply(request):
        for step in json.loads(request.content):
            fake.records[path][step["path"][1:]] = step["value"]
        return ok(fake.records[path])
    return apply


async def test_a_patch_written_as_operations_is_the_same_patch(start):
    fake = start({"/v1/bills/9": {"Id": 9, "Memo": "old"}})
    fake.on["PATCH", "/v1/bills/9"] = patched(fake, "/v1/bills/9")
    made = await edit("/v1/bills/9", "PATCH", [{"op": "replace", "path": "/Memo", "value": "x"}])
    assert made["ok"] is True and made["change"]["undo"] == "available"
    assert (await undo(made))["matches_original"] is True


@pytest.mark.parametrize("operations", [
    [{"op": "replace", "path": "/Configuration/Options/0/Text", "value": "x"}],
    [{"op": "move", "from": "/a", "path": "/b"}], [{"op": "test", "path": "/Memo", "value": 1}],
    ["Memo"], [{"op": "replace"}],
])
async def test_operations_that_cannot_be_checked_are_refused(start, operations):
    fake = start({"/v1/bills/9": {"Id": 9, "Memo": "old"}})
    result = await edit("/v1/bills/9", "PATCH", operations)
    assert result["ok"] is False and "object" in result["error"] and not fake.requests


async def test_a_patch_as_operations_does_not_get_past_the_name_check(start):
    path = "/v1/customfields/groups/9"
    fake = start({path: {"Id": 9, "Name": "ZZ-MCPTEST-a"}}, BUILDIUM_WRITE_MODE="fixtures")
    server_tracker().record("/v1/customfields/groups", 9)
    result = await edit(path, "PATCH", [{"op": "replace", "path": "/Name", "value": "Real"}])
    assert result["type"] == "GuardViolation" and not fake.requests


def server_tracker():
    from buildium_mcp import runtime
    return runtime.get_runtime().tracker


# -- readings that differ from requests ---------------------------------------------


VALUES = "/v1/customfields/entityType/Vendors/entityId/5/values"


async def test_a_cleared_custom_field_value_is_an_empty_one(start):
    """Buildium keeps the row, with no value, and wants its ID the next time."""
    fake = start({VALUES: []})

    def upsert(request):
        rows = {r["DefinitionId"]: r for r in fake.records[VALUES]}
        for row in json.loads(request.content):
            old = rows.get(row["DefinitionId"])
            if old and row.get("Id") != old["Id"]:
                return httpx.Response(422, json={
                    "UserMessage": "Value already exists for this definition ID."})
            rows[row["DefinitionId"]] = {"Id": 15, **row}
        fake.records[VALUES] = list(rows.values())
        return ok(fake.records[VALUES])

    fake.on["POST", VALUES] = upsert
    made = await edit(VALUES, "POST", [{"DefinitionId": 487, "RawValue": "first"}])
    undone = await undo(made)
    assert undone["ok"] is True and undone["matches_original"] is True
    redone = await undo(undone)
    assert redone["ok"] is True and fake.records[VALUES][0]["RawValue"] == "first"


async def test_a_recreated_field_has_no_empty_options(start):
    """422 "Options are only supported for the DropDown field type", of []."""
    path = "/v1/customfields/definitions/8"
    start({path: {"Id": 8, "Name": "a", "EntityTypeName": "Vendors", "IsRequired": False,
                  "Configuration": {"FieldType": "ShortText"}}})
    gone = await edit(path, "DELETE", {}, confirm=True)
    sent = (await undo(gone, False))["would_send"]["body"]
    assert sent["Configuration"] == {"FieldType": "ShortText"}


async def test_only_the_sharing_that_changed_is_put_back(start):
    """Every kind is shown, and only the file's own is accepted."""
    path = "/v1/files/4/sharing"
    off = {"Rental": {"RentalOwners": False, "Tenants": False},
           "Lease": {"Tenants": False, "RentalOwners": False},
           "Account": {"AllResidents": False, "PropertyIds": []}}
    fake = start({path: off})
    fake.on["PUT", path] = lambda r: fake.records.update(
        {path: {**fake.records[path], **json.loads(r.content)}}) or ok({})
    made = await edit(path, body={"Rental": {"RentalOwners": True, "Tenants": False}})
    result = await undo(made)
    assert body(fake, "PUT") == {"Rental": {"RentalOwners": False, "Tenants": False}}
    assert result["matches_original"] is True


def transaction(memo, *lines, **more):
    return {"Id": 77, "Date": "2026-12-24", "TotalAmount": -sum(a for _g, a in lines),
            "CheckNumber": "1001", "PaymentMethod": "Check", **more, "Journal": {
                "Memo": memo, "Lines": [{
                    "GLAccount": {"Id": g, "Name": "Rent", "AccountNumber": None},
                    "Amount": -a, "ReferenceNumber": "", "Memo": ""} for g, a in lines]}}


@pytest.mark.parametrize("parent, payee", [
    ("/v1/leases/2", "PayeeTenantId"),
    ("/v1/associations/ownershipaccounts/2", "PayeeAssociationOwnerId")])
async def test_a_payment_edit_can_be_undone(start, parent, payee):
    """Read as a transaction, in other words and with the signs turned."""
    path, read = f"{parent}/payments/77", f"{parent}/transactions/77"
    fake = start({read: transaction("old", (3, 25.0), (4, 10.0), **{payee: 9})})
    fake.on["PUT", path] = lambda r: put(json.loads(r.content))

    def put(b):
        fake.records[read] = transaction(
            b.get("Memo"), *((x["GLAccountId"], x["Amount"]) for x in b["Lines"]),
            **{payee: b.get("PayeeUserId")})
        return ok({})

    made = await edit(path, body={"Date": "2026-12-24", "PaymentMethod": "Check", "Memo": "new",
                                  "Lines": [{"GLAccountId": 3, "Amount": 30.0}]})
    assert made["change"]["undo"] == "available"
    result = await undo(made)
    sent = body(fake, "PUT")
    assert sent["Lines"] == [{"GLAccountId": 3, "Amount": 25.0}, {"GLAccountId": 4, "Amount": 10.0}]
    assert (sent["Memo"], sent["PayeeUserId"], sent["ReferenceNumber"]) == ("old", 9, "1001")
    assert result["matches_original"] is True


async def test_a_withheld_deposit_keeps_the_account_the_edit_named(start):
    path, read = "/v1/leases/2/applieddeposits/77", "/v1/leases/2/transactions/77"
    fake = start({read: transaction("old", (3, 25.0))})
    fake.on["PUT", path] = lambda r: fake.records.update({read: transaction(
        json.loads(r.content)["Memo"], (3, 25.0))}) or ok({})
    given = {"EntryDate": "2026-12-24", "DepositLiabilityGLAccountId": 5, "Memo": "new",
             "Lines": [{"GLAccountId": 3, "Amount": 25.0}]}
    result = await undo(await edit(path, body=given))
    assert body(fake, "PUT") == {**given, "Memo": "old"}
    assert "DepositLiabilityGLAccountId" in result["not_restored"]


async def test_sharing_mirrored_to_other_kinds_is_undone_with_the_one_that_was_sent(start):
    path = "/v1/files/4/sharing"
    fake = start({path: {"Rental": {"RentalOwners": False}, "Lease": {"RentalOwners": False}}})

    def put(request):
        sent = json.loads(request.content)
        if set(sent) != {"Rental"}:
            return httpx.Response(422, json={
                "UserMessage": "Can only update Rental file settings due to the file type."})
        fake.records[path] = {"Rental": sent["Rental"], "Lease": sent["Rental"]}
        return ok({})

    fake.on["PUT", path] = put
    result = await undo(await edit(path, body={"Rental": {"RentalOwners": True}}))
    assert result["ok"] is True and result["matches_original"] is True


# -- a write Buildium says it made, and did not -------------------------------------


GROUP = "/v1/propertygroups/3"


def forgetful(fake, *, times):
    """Answers 200 and keeps the old record, as the sandbox did for one edit in ten
    that came right after another."""
    left = [times]

    def put(request):
        if left[0]:
            left[0] -= 1
        else:
            fake.records[GROUP] = {**fake.records[GROUP], **json.loads(request.content)}
        return ok(json.loads(request.content))

    fake.on["PUT", GROUP] = put


async def test_an_undo_buildium_ignored_is_sent_again(start):
    fake = start({GROUP: {"Id": 3, "Name": "old"}})
    made = await edit(GROUP, body={"Name": "new"})
    forgetful(fake, times=1)
    result = await undo(made)
    assert result["matches_original"] is True and fake.records[GROUP]["Name"] == "old"
    assert len(fake.sent("PUT")) == 3


async def test_an_undo_buildium_keeps_ignoring_says_so(start):
    fake = start({GROUP: {"Id": 3, "Name": "old"}})
    made = await edit(GROUP, body={"Name": "new"})
    forgetful(fake, times=99)
    result = await undo(made)
    assert result["matches_original"] is False
    assert any("did not change" in note for note in result["notes"])
    assert len(fake.sent("PUT")) == 4, "the edit, the undo, and two more tries"


async def test_an_undo_is_not_sent_again_over_somebody_elses_edit(start):
    fake = start({GROUP: {"Id": 3, "Name": "old"}})
    made = await edit(GROUP, body={"Name": "new"})
    fake.on["PUT", GROUP] = lambda r: fake.records[GROUP].update(Name="theirs") or ok({})
    result = await undo(made)
    assert result["matches_original"] is False and len(fake.sent("PUT")) == 2


async def test_an_edit_that_left_no_trace_is_pointed_out(start):
    fake = start({GROUP: {"Id": 3, "Name": "old"}})
    forgetful(fake, times=1)
    ignored = await edit(GROUP, body={"Name": "new"})
    assert ignored["ok"] is True and "reads the same as before" in ignored["change"]["warning"]
    taken = await edit(GROUP, body={"Name": "new"})
    assert "warning" not in taken["change"]


async def test_an_edit_that_asked_for_nothing_new_is_not(start):
    start({GROUP: {"Id": 3, "Name": "old"}})
    made = await edit(GROUP, body={"Name": "old"})
    assert "warning" not in made["change"]


async def test_an_ignored_switch_is_sent_again(start):
    fake = start({"/v1/rentals/6": {"Id": 6, "IsActive": True}})
    fake.on["POST", "/v1/rentals/6/inactivationrequest"] = lambda r: (
        fake.records["/v1/rentals/6"].update(IsActive=False) or httpx.Response(204))
    tries = []

    def reactivate(_request):
        tries.append(1)
        if len(tries) > 1:
            fake.records["/v1/rentals/6"].update(IsActive=True)
        return httpx.Response(204)

    fake.on["POST", "/v1/rentals/6/reactivationrequest"] = reactivate
    result = await undo(await edit("/v1/rentals/6/inactivationrequest", "POST", {}))
    assert result["matches_original"] is True and len(tries) == 2
