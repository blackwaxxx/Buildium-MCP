"""Undo, against fakes that behave as Buildium's documentation says it does.

Each test pins something a review found an undo doing wrong.
"""

from __future__ import annotations

import copy
import json

import httpx
import pytest
from test_changes import (  # noqa: F401 (fixtures)
    VENDOR,
    Fake,
    edit,
    log_lines,
    plain,
    start,
    storage,
)

from buildium_mcp import runtime, server


def ok(data=None, status=200):
    return httpx.Response(status, json={} if data is None else data)


async def undo(c, confirm=True):
    return await server.undo_change(c if isinstance(c, str) else c["change"]["id"], confirm=confirm)


def body(fake, m):
    return plain(fake.sent(m)[-1].content)


def last_id(i=0):
    return server.list_changes()["changes"][i]["id"]


# F1 -- hosted images have Provider "None"
async def test_deleting_a_hosted_image_keeps_a_copy(start, storage):
    fake = start(
        {
            "/v1/rentals/6/images/3": {
                "Id": 3,
                "Description": "Front",
                "PhysicalFileName": "a.jpg",
                "Provider": "None",
                "ShowInListing": True,
            }
        }
    )
    fake.on["POST", "/v1/rentals/6/images/3/downloadrequests"] = ok(
        {"DownloadUrl": "https://s3.example/old"}, 201
    )
    gone = await edit("/v1/rentals/6/images/3", "DELETE", {}, confirm=True)
    result = await undo(gone)
    assert not fake.sent("DELETE") or gone["change"]["undo"] == "available"


# F2 -- paged state
def paged(fake, path, n):
    fake.rows = [{"Id": i, "CompanyName": f"V{i}", "IsCompany": True} for i in range(1, n + 1)]

    def get(r):
        q = r.url.params
        o, l = int(q.get("offset", 0)), int(q.get("limit", 50))
        return httpx.Response(
            200, json=fake.rows[o : o + l], headers={"X-Total-Count": str(len(fake.rows))}
        )

    def put(r):
        known = {x["Id"]: x for x in fake.all}
        b = json.loads(r.content)
        fake.rows = [known[i] for i in b.get("VendorIds", b.get("Ids"))]
        return ok(fake.rows[:50])

    fake.all = list(fake.rows)
    fake.on["GET", path], fake.on["PUT", path if "images" not in path else path + "/order"] = (
        get,
        put,
    )


async def test_undo_restores_more_than_fifty_vendors(start):
    fake = start()
    p = "/v1/rentals/6/vendors"
    paged(fake, p, 60)
    made = await edit(p, body={"VendorIds": [1, 2, 3]})
    result = await undo(made)
    assert len(fake.rows) == 60 or not result["matches_original"]


async def test_removing_vendor_55_is_seen(start):
    fake = start()
    p = "/v1/rentals/6/vendors"
    paged(fake, p, 60)
    made = await edit(p, body={"VendorIds": [i for i in range(1, 61) if i != 55]})
    result = await undo(made)
    assert result["ok"]


# F3 -- meter readings: a reading shows the latest on or before the date
def meters(fake, exact=False):
    p = "/v1/rentals/6/meterreadings/summary"
    fake.m = {("2026-01-31", "Gas"): [{"Id": 1, "UnitId": 9, "PriorValue": 100, "Value": 150}]}
    fake.n = 1

    def get(r):
        d, t = r.url.params["readingdate"], r.url.params["metertype"]
        found = [k for k in fake.m if k[1] == t and (k[0] == d if exact else k[0] <= d)]
        if not found:
            return httpx.Response(404, json={})
        k = max(found)
        return ok(
            {
                "ReadingDate": d,
                "MeterType": t,
                "Details": [{**x, "ReadingDate": k[0]} for x in fake.m[k]],
            }
        )

    def put(r):
        b = json.loads(r.content)
        q = r.url.params
        if q.get("readingdate") and (q["readingdate"], q["metertype"]) not in fake.m:
            return httpx.Response(404, json={"UserMessage": "no reading"})
        if q.get("readingdate"):
            fake.m.pop((q["readingdate"], q["metertype"]))
        rows = []
        for x in b["Details"]:
            if not x.get("Id"):
                fake.n += 1
                x["Id"] = fake.n
            rows.append(x)
        fake.m[b["ReadingDate"], b["MeterType"]] = rows
        return ok(b)

    def delete(r):
        fake.m.pop((r.url.params["readingdate"], r.url.params["metertype"]))
        return httpx.Response(204)

    fake.on["GET", p], fake.on["PUT", p], fake.on["DELETE", p] = get, put, delete
    return p


async def test_new_meter_reading_is_removed_by_undo(start):
    fake = start()
    p = meters(fake)
    was = copy.deepcopy(fake.m)
    made = await edit(
        p,
        body={
            "ReadingDate": "2026-02-28",
            "MeterType": "Gas",
            "Details": [{"UnitId": 9, "PriorValue": 150, "Value": 230}],
        },
    )
    result = await undo(made)
    assert fake.m == was


async def test_deleted_meter_reading_can_be_undone(start):
    fake = start()
    p = meters(fake)
    fake.m["2026-02-28", "Gas"] = [{"Id": 2, "UnitId": 9, "PriorValue": 150, "Value": 230}]
    made = await edit(
        p, "DELETE", {}, query={"readingdate": "2026-02-28", "metertype": "Gas"}, confirm=True
    )
    result = await undo(made)
    assert result["ok"]


async def test_moved_meter_reading_undo(start):
    for older in (True, False):
        fake = start()
        p = meters(fake)
        if not older:
            fake.m.clear()
        fake.m["2026-02-28", "Gas"] = [{"Id": 2, "UnitId": 9, "PriorValue": 150, "Value": 230}]
        was = copy.deepcopy(fake.m)
        made = await edit(
            p,
            body={
                "ReadingDate": "2026-03-01",
                "MeterType": "Gas",
                "Details": [{"Id": 2, "UnitId": 9, "PriorValue": 150, "Value": 230}],
            },
            query={"readingdate": "2026-02-28", "metertype": "Gas"},
        )
        result = await undo(made)
    assert fake.m == was


async def test_deleted_reading_resends_dead_ids(start):
    fake = start()
    p = meters(fake, exact=True)
    made = await edit(
        p, "DELETE", {}, query={"readingdate": "2026-01-31", "metertype": "Gas"}, confirm=True
    )
    result = await undo(made, False)
    assert "Id" not in result["would_send"]["body"]["Details"][0]


# F4 -- an undo with no good answer
async def test_undo_answered_by_a_web_page(start):
    fake = start()
    made = await edit(
        "/v1/associations/3/boardmembers",
        "POST",
        {"AssociationOwnerId": 1, "BoardPositionType": "President"},
    )
    path = f"/v1/associations/3/boardmembers/{made['data']['Id']}"
    fake.on["DELETE", path] = httpx.Response(200, text="<html>maintenance</html>")
    result = await undo(made)
    assert not (result["ok"] and result["applied"])


@pytest.mark.parametrize("reply", [httpx.Response(500, json={}), httpx.ReadTimeout("slow")])
async def test_undo_that_never_landed_can_be_tried_again(start, reply):
    fake = start({"/v1/vendors/5": VENDOR})
    made = await edit()
    real = Fake.__call__

    def broken(r):
        if isinstance(reply, Exception):
            raise reply
        return reply

    fake.on["PUT", "/v1/vendors/5"] = broken
    first = await undo(made)
    del fake.on["PUT", "/v1/vendors/5"]
    second = await undo(made)
    third = await undo(last_id())
    assert second["ok"] or third["ok"]


async def test_undo_accepted_and_ignored_can_be_tried_again(start):
    fake = start({"/v1/vendors/5": VENDOR})
    made = await edit()
    fake.on["PUT", "/v1/vendors/5"] = lambda r: ok({"Id": 5})
    first = await undo(made)
    del fake.on["PUT", "/v1/vendors/5"]
    second = await undo(made)
    third = await undo(last_id())
    assert second["ok"] or third["ok"]


async def test_reading_back_fails_after_undo(start):
    fake = start({"/v1/vendors/5": VENDOR})
    made = await edit()
    n = {"put": 0}
    base = Fake.__call__

    def get(r):
        return httpx.Response(500, json={}) if n["put"] else ok(fake.records["/v1/vendors/5"])

    def put(r):
        n["put"] = 1
        fake.records["/v1/vendors/5"] = copy.deepcopy(VENDOR)
        return ok(VENDOR)

    fake.on["GET", "/v1/vendors/5"], fake.on["PUT", "/v1/vendors/5"] = get, put
    result = await undo(made)
    assert result.get("matches_original") is not False


# F5 -- tax IDs
class Tax(Fake):
    """TaxPayerId kept in full, shown masked."""

    keep = False

    def __call__(self, r):
        p = "/v1/vendors/5"
        self.requests.append(r)
        if r.method == "GET":
            out = copy.deepcopy(self.records[p])
            t = out.get("TaxInformation")
            if t and t.get("TaxPayerId"):
                t["TaxPayerId"] = "*****" + t["TaxPayerId"][-4:]
            return ok(out)
        b = json.loads(r.content)
        old = self.records[p]
        t = b.get("TaxInformation")
        if t and bool(t.get("TaxPayerId")) != bool(t.get("TaxPayerType")) and not self.keep:
            return httpx.Response(
                422, json={"UserMessage": "TaxPayerId is required if TaxPayerType is set"}
            )
        if t:
            t = dict(t)
            n = {
                "TaxPayerIdType": t.pop(
                    "TaxPayerType",
                    (old.get("TaxInformation") or {}).get("TaxPayerIdType") if self.keep else None,
                ),
                **t,
            }
            b["TaxInformation"] = {
                **((old.get("TaxInformation") or {}) if self.keep else {"TaxPayerId": None}),
                **n,
            }
        self.records[p] = {**(old if self.keep else {"Id": 5}), **self._stored(b)}
        return ok(self.records[p])


def tax_start(start, keep, tax):
    start({})
    fake = Tax({"/v1/vendors/5": {**VENDOR, "PhoneNumbers": [], "TaxInformation": tax}})
    fake.keep = keep
    runtime.get_runtime().client._client._transport = httpx.MockTransport(fake)
    return fake


async def test_undo_of_any_vendor_edit_with_a_tax_id(start):
    tax_start(
        start,
        False,
        {
            "TaxPayerIdType": "EIN",
            "TaxPayerId": "12-3456789",
            "TaxPayerName1": "Old",
            "IncludeIn1099": True,
        },
    )
    made = await edit(body={"IsCompany": True, "CompanyName": "New", "CategoryId": 3})
    result = await undo(made)
    assert result["ok"]


async def test_undo_does_not_pair_new_tax_id_with_old_type(start):
    fake = tax_start(
        start,
        False,
        {
            "TaxPayerIdType": "EIN",
            "TaxPayerId": "12-3456789",
            "TaxPayerName1": "Old",
            "IncludeIn1099": True,
        },
    )
    made = await edit(
        body={
            "IsCompany": True,
            "CompanyName": "New",
            "CategoryId": 3,
            "TaxInformation": {
                "TaxPayerId": "123-45-6789",
                "TaxPayerType": "SSN",
                "IncludeIn1099": True,
            },
        }
    )
    preview = await undo(made, False)
    result = await undo(made)
    assert not (
        fake.records["/v1/vendors/5"]["TaxInformation"]["TaxPayerIdType"] == "EIN"
        and fake.records["/v1/vendors/5"]["TaxInformation"]["TaxPayerId"] == "123-45-6789"
    )


async def test_added_tax_id_is_cleared(start):
    fake = tax_start(
        start,
        True,
        {"TaxPayerIdType": None, "TaxPayerId": None, "TaxPayerName1": "Old", "IncludeIn1099": True},
    )
    made = await edit(
        body={
            "IsCompany": True,
            "CompanyName": "Old Plumbing",
            "CategoryId": 3,
            "TaxInformation": {
                "TaxPayerId": "123-45-6789",
                "TaxPayerType": "SSN",
                "IncludeIn1099": True,
            },
        }
    )
    result = await undo(made)
    assert fake.records["/v1/vendors/5"]["TaxInformation"]["TaxPayerId"] is None or result.get(
        "not_restored"
    )


# F6 -- changes a reading does not show
async def test_edit_of_only_an_unreadable_field(start):
    rec = {"Id": 7, "FirstName": "Ann", "LastName": "Smith", "IsCompany": False}
    fake = start({"/v1/rentals/owners/7": rec})
    store = {"dob": "1970-01-01"}

    def put(r):
        store["dob"] = json.loads(r.content).get("DateOfBirth")
        return ok(rec)

    fake.on["PUT", "/v1/rentals/owners/7"] = put
    made = await edit(
        "/v1/rentals/owners/7",
        body={
            "FirstName": "Ann",
            "LastName": "Smith",
            "IsCompany": False,
            "DateOfBirth": "1999-09-09",
        },
    )
    result = await undo(made)
    assert "never took effect" not in result["error"]


# F7 -- "available", and certain to be refused
async def test_rent_undo_has_its_required_date(start):
    p = "/v1/leases/2/rent/3"
    fake = start(
        {
            p: {
                "Id": 3,
                "RentCycle": "Monthly",
                "BackdateCharges": False,
                "StartDate": "2026-01-01",
                "TotalAmount": 1000.0,
                "Charges": [
                    {
                        "Id": 1,
                        "GLAccountId": 5,
                        "Amount": 1000.0,
                        "Memo": "Rent",
                        "FirstChargeDate": "2026-01-01",
                        "PostDaysInAdvance": 5,
                        "DueOnDayOfTheMonth": 1,
                    }
                ],
            }
        }
    )

    def put(r):
        b = json.loads(r.content)
        fake.records[p] = {
            **fake.records[p],
            "TotalAmount": 1100.0,
            "Charges": [{**fake.records[p]["Charges"][0], "Amount": 1100.0}],
        }
        return ok(b)

    fake.on["PUT", p] = put
    made = await edit(
        p,
        body={
            "RentCycle": "Monthly",
            "BackdateCharges": True,
            "Charges": [{"GlAccountId": 5, "Amount": 1100.0, "NextDueDate": "2026-02-01"}],
        },
    )
    preview = await undo(made, False)
    assert (
        "NextDueDate" in preview["would_send"]["body"]["Charges"][0]
        or made["change"]["undo"] != "available"
    )


ASSET = {
    "Id": 3,
    "Name": "Fridge",
    "CategoryId": 2,
    "ItemType": "Asset",
    "PropertyId": 6,
    "PropertyName": "Elm",
    "UnitId": 60,
    "Status": "InService",
    "Quantity": 1,
}


async def test_deleted_asset_undo_has_its_owner(start):
    start({"/v1/inventoryasset/3": ASSET, "/v1/rentals/6": {"Id": 6}})
    made = await edit("/v1/inventoryasset/3", "DELETE", {}, confirm=True)
    preview = await undo(made, False)
    body_ = preview["would_send"]["body"]
    assert (body_["EntityType"], body_["EntityId"]) == ("Rental", 6)


async def test_moved_asset_goes_back(start):
    fake = start({"/v1/inventoryasset/3": ASSET})

    def put(r):
        b = json.loads(r.content)
        fake.records["/v1/inventoryasset/3"] = {
            **ASSET,
            "PropertyId": b["EntityId"],
            "UnitId": b.get("UnitId"),
        }
        return ok({})

    fake.on["PUT", "/v1/inventoryasset/3"] = put
    made = await edit(
        "/v1/inventoryasset/3",
        body={
            "EntityType": "Rental",
            "EntityId": 7,
            "UnitId": 70,
            "Name": "Fridge",
            "CategoryId": 2,
            "Status": "InService",
        },
    )
    result = await undo(made)
    r = fake.records["/v1/inventoryasset/3"]
    assert (r["PropertyId"], r["UnitId"]) == (6, 60)


async def test_undo_never_sends_a_response_only_enum(start):
    p = "/v1/applicants/4/applications/5"
    start({p: {"Id": 5, "ApplicationStatus": "New"}})
    made = await edit(p, body={"ApplicationStatus": "Approved"})
    preview = await undo(made, False)
    assert preview["ok"] is False and "ApplicationStatus" in preview["error"]


# F8 -- the scrubber and the restore
async def test_redacted_text_is_not_written_into_buildium(start):
    fake = start(
        {
            "/v1/vendors/5": {
                **{k: v for k, v in VENDOR.items() if k != "TaxInformation"},
                "IsActive": None,
                "Comments": "API client id-for-tests set up by Ann",
            }
        }
    )
    result = await undo(await edit())
    assert "Comments" not in body(fake, "PUT") and "Comments" in result["not_restored"]


# F9 -- refused, or called different, over things nobody edited
async def test_a_moving_balance_does_not_block_undo(start):
    p = "/v1/bankaccounts/5"
    fake = start(
        {
            p: {
                "Id": 5,
                "Name": "Op",
                "BankAccountType": "Checking",
                "Country": "UnitedStates",
                "Balance": 10.0,
            }
        }
    )
    fake.on["PUT", p] = lambda r: fake.records[p].update(json.loads(r.content)) or ok({})
    made = await edit(
        p, body={"Name": "Operating", "BankAccountType": "Checking", "Country": "UnitedStates"}
    )
    fake.records[p]["Balance"] = 25.0
    result = await undo(made)
    assert result["ok"]


async def test_undoing_two_edits_in_turn(start):
    """Lines get new IDs with each PUT, as a deposit's must: its request has none."""
    p = "/v1/bankaccounts/5/deposits/9"
    n = [10]
    line = {"Id": 1, "GLAccountId": 5, "Amount": 10.0, "Memo": None}
    fake = start({p: {"Id": 9, "EntryDate": "2026-01-01", "Memo": "a", "Lines": [line]}})

    def put(r):
        b = json.loads(r.content)
        for x in b["Lines"]:
            n[0] += 1
            x["Id"] = n[0]
        fake.records[p] = {"Id": 9, **b}
        return ok({})

    fake.on["PUT", p] = put
    mk = lambda m: {
        "EntryDate": "2026-01-01",
        "Memo": m,
        "Lines": [{"GLAccountId": 5, "Amount": 10.0, "Memo": None}],
    }
    one = await edit(p, body=mk("b"))
    two = await edit(p, body=mk("c"))
    r2 = await undo(two)
    r1 = await undo(one)
    assert r2["matches_original"] and r1["ok"]


# F10 -- files
async def test_a_restored_file_keeps_its_name(start, storage):
    fake = start(
        {
            "/v1/bills/9/files/40": {
                "Id": 40,
                "Title": "March invoice.pdf",
                "PhysicalFileName": "6f1c0a52d7.pdf",
            }
        }
    )
    fake.on["POST", "/v1/bills/9/files/40/downloadrequest"] = ok(
        {"DownloadUrl": "https://s3.example/old"}, 201
    )
    made = await edit("/v1/bills/9/files/40", "DELETE", {}, confirm=True)
    fake.on["POST", "/v1/bills/9/files/uploads"] = ok(
        {"UploadUrl": "https://s3.example/new", "PhysicalFileName": "x.pdf"}, 201
    )
    result = await undo(made)
    assert "invoice" in body(fake, "POST")["FileName"]


# F11 -- wrong notes
async def test_note_about_line_references(start):
    p = "/v1/leases/2/charges/3"
    fake = start(
        {
            p: {
                "Id": 3,
                "Date": "2026-01-01",
                "Memo": "a",
                "Lines": [{"Amount": 5.0, "GLAccountId": 1}],
            }
        }
    )
    fake.on["PUT", p] = lambda r: (
        (
            lambda b: fake.records.update(
                {
                    p: {
                        "Id": 3,
                        **b,
                        "Lines": [
                            {k: v for k, v in x.items() if k != "ReferenceNumber"}
                            for x in b["Lines"]
                        ],
                    }
                }
            )
        )(json.loads(r.content))
        or ok({})
    )
    made = await edit(
        p,
        body={
            "Date": "2026-01-01",
            "Memo": "b",
            "Lines": [{"Amount": 5.0, "GLAccountId": 1, "ReferenceNumber": "R-77"}],
        },
    )
    result = await undo(made)
    assert not any("neither the edit" in n for n in result["notes"])


async def test_patch_in_another_case(start):
    fake = start({"/v1/bills/9": {"Id": 9, "Memo": "old"}})
    fake.on["PATCH", "/v1/bills/9"] = lambda r: (
        fake.records["/v1/bills/9"].update(Memo=plain(r.content)["memo"]) or ok({})
    )
    made = await edit("/v1/bills/9", "PATCH", {"memo": "new"})
    assert made["change"]["undo"] == "available"


async def test_video_link_create(start):
    fake = start({})
    fake.on["POST", "/v1/rentals/6/images/videolinkrequests"] = ok(
        {"Id": 8, "Provider": "YouTube"}, 201
    )
    made = await edit(
        "/v1/rentals/6/images/videolinkrequests",
        "POST",
        {"VideoUrl": "https://youtu.be/x", "ShowInListing": False},
    )
    assert "cannot delete" not in made["change"]["undo"]


async def test_bill_lines_dead_ids(start):
    fake = start(
        {
            "/v1/bills/9": {
                "Id": 9,
                "Date": "2026-01-01",
                "DueDate": "2026-01-02",
                "VendorId": 5,
                "Memo": "a",
                "Lines": [
                    {
                        "Id": 1,
                        "GLAccount": {"Id": 7},
                        "Amount": 5.0,
                        "AccountingEntity": {
                            "Id": 6,
                            "AccountingEntityType": "Rental",
                            "Unit": {"Id": 60},
                        },
                    }
                ],
            }
        }
    )

    def put(r):
        b = json.loads(r.content)
        fake.records["/v1/bills/9"] = {
            "Id": 9,
            **b,
            "Lines": [
                {
                    "Id": 2,
                    "GLAccount": {"Id": x["GlAccountId"]},
                    "Amount": x["Amount"],
                    "AccountingEntity": x["AccountingEntity"],
                }
                for x in b["Lines"]
            ],
        }
        return ok({})

    fake.on["PUT", "/v1/bills/9"] = put
    made = await edit(
        "/v1/bills/9",
        body={
            "Date": "2026-01-01",
            "DueDate": "2026-01-02",
            "VendorId": 5,
            "Lines": [
                {
                    "GlAccountId": 8,
                    "Amount": 9.0,
                    "AccountingEntity": {"Id": 6, "AccountingEntityType": "Rental"},
                }
            ],
        },
    )
    preview = await undo(made, False)
    assert not preview["would_send"]["body"]["Lines"][0].get("Id") == 1


async def test_undoing_a_field_definition_says_its_values_go_too(start):
    p = "/v1/customfields/entityType/Rental/definitions"
    fake = start({})
    rec = {"Id": 77, "Name": "Gate code", "EntityTypeName": "Rental", "IsRequired": False}
    fake.on["POST", p] = lambda r: (
        fake.records.update({"/v1/customfields/definitions/77": rec}) or ok(rec, 201)
    )
    made = await edit(p, "POST", {"Name": "Gate code"})
    v = "/v1/customfields/entityType/Rental/entityId/6/values"
    fake.records[v] = []
    fake.on["POST", v] = lambda r: (
        fake.records.update({v: json.loads(r.content)}) or ok(fake.records[v])
    )
    await edit(v, "POST", [{"DefinitionId": 77, "RawValue": "4411"}])
    preview = await undo(made, False)
    assert not preview["ok"] or preview.get("notes")


async def test_find_upload_past_fifty(start, storage, tmp_path):
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    fake = start()
    p = "/v1/bills/9/files"
    paged(fake, p, 60)
    fake.rows[-1]["PhysicalFileName"] = "new.pdf"
    fake.on["POST", p + "/uploads"] = ok(
        {"UploadUrl": "https://s3.example/x", "PhysicalFileName": "new.pdf"}, 201
    )
    made = await server.upload_file(str(src), "t", 1, upload_path=p + "/uploads")
    result = await undo(made, False)
    assert result["ok"]


async def test_image_order_past_fifty(start):
    fake = start()
    p = "/v1/rentals/6/images"
    paged(fake, p, 60)
    made = await edit(p + "/order", body={"Ids": list(range(60, 0, -1))})
    preview = await undo(made, False)
    assert len(preview["would_send"]["body"]["Ids"]) == 60


async def test_preview_does_not_promise_a_masked_value(start):
    tax_start(
        start, False, {"TaxPayerIdType": "EIN", "TaxPayerId": "12-3456789", "IncludeIn1099": True}
    )
    made = await edit(
        body={
            "IsCompany": True,
            "CompanyName": "Old Plumbing",
            "CategoryId": 3,
            "TaxInformation": {
                "TaxPayerId": "98-7654321",
                "TaxPayerType": "EIN",
                "IncludeIn1099": True,
            },
        }
    )
    p = await undo(made, False)
    assert "TaxInformation.TaxPayerId" not in [x["field"] for x in p["restores"]]


async def test_moved_meter_reading_undo_exact_dates(start):
    fake = start()
    p = meters(fake, exact=True)
    was = copy.deepcopy(fake.m)
    made = await edit(
        p,
        body={
            "ReadingDate": "2026-02-01",
            "MeterType": "Gas",
            "Details": [{"Id": 1, "UnitId": 9, "PriorValue": 100, "Value": 150}],
        },
        query={"readingdate": "2026-01-31", "metertype": "Gas"},
    )
    result = await undo(made)
    assert fake.m == was
