"""What a second review found, after the fixes for the first."""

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
from test_undo_findings import Tax, body, meters, ok, tax_start, undo  # noqa: F401

from buildium_mcp import runtime, server

P = "/v1/vendors/5"
BOARD = "/v1/associations/3/boardmembers"
V = {k: v for k, v in VENDOR.items() if k != "TaxInformation"}
FULL = {"IsCompany": True, "CompanyName": "New", "CategoryId": 3,
        "PhoneNumbers": {"Work": "555-0100", "Mobile": "555-0101"}}


async def test_a_deleted_record_is_brought_back_by_one_change_only(start):
    """Delete, undo, undo that: gone again, and two changes say so."""
    fake = start({f"{BOARD}/8": {"Id": 8, "BoardPositionType": "President"}})
    first = await edit(f"{BOARD}/8", "DELETE", {}, confirm=True)
    third = await undo(await undo(first))
    refused = await undo(first)
    assert refused["ok"] is False and third["change"]["id"] in refused["error"]
    listed = server.list_changes(change_id=first["change"]["id"])["change"]
    assert listed["undo"] != "available"
    assert (await undo(third))["ok"] is True and len(fake.records) == 1


@pytest.mark.parametrize("kind", ["Office", "Other"])
async def test_a_colleagues_extra_phone_number_is_seen(start, kind):
    fake = start({P: V})
    made = await edit(body=FULL)
    fake.records[P]["PhoneNumbers"].append({"Number": "555-9999", "Type": kind})
    result = await undo(made)
    assert result["ok"] is False and "PhoneNumbers" in result["error"]


async def test_a_value_that_cannot_be_sent_is_still_compared(start):
    path = "/v1/creditcardaccounts/4"
    fake = start({path: {"Id": 4, "Name": "Visa", "PaymentDueDay": "15th"}})
    made = await edit(path, body={"Name": "Visa 2", "PaymentDueDay": 15})
    fake.records[path]["PaymentDueDay"] = "28th"
    result = await undo(made)
    assert result["ok"] is False and "PaymentDueDay" in result["error"]


def charges(fake, path, *rows):
    """A record whose rows have something Buildium never shows."""
    hidden = {"NextDueDate", "ReferenceNumber"}
    name = "Charges" if "/rent/" in path else "Lines"

    def put(request):
        sent = json.loads(request.content)
        fake.records[path] = {**fake.records[path], name: [
            {("GLAccountId" if k == "GlAccountId" else k): v for k, v in row.items()
             if k not in hidden} for row in sent[name]]}
        return ok({})

    fake.records[path] = {"Id": 3, "RentCycle": "Monthly", "Date": "2026-01-01", name: [
        {"GLAccountId": a, "Amount": b} for a, b in rows]}
    fake.on["PUT", path] = put


async def test_a_row_does_not_get_another_rows_hidden_value(start):
    fake = start({})
    path = "/v1/leases/2/rent/3"
    charges(fake, path, (1, 1000.0))
    made = await edit(path, body={"RentCycle": "Monthly", "Charges": [
        {"GlAccountId": 2, "Amount": 50.0, "NextDueDate": "2027-06-15"}]})
    assert "requires Charges[0].NextDueDate" in made["change"]["undo"]


async def test_a_hidden_value_follows_its_row_when_rows_move(start):
    fake = start({})
    path = "/v1/leases/2/charges/3"
    charges(fake, path, (1, 100.0), (2, 50.0))
    made = await edit(path, body={"Date": "2026-01-01", "Lines": [
        {"Amount": 55.0, "GLAccountId": 2, "ReferenceNumber": "PARKING"},
        {"Amount": 100.0, "GLAccountId": 1, "ReferenceNumber": "RENT"}]})
    await undo(made)
    assert [(r["GLAccountId"], r["ReferenceNumber"]) for r in body(fake, "PUT")["Lines"]] == [
        (1, "RENT"), (2, "PARKING")]


async def test_a_check_attachment_is_uploaded_the_way_its_ticket_says(
        start, monkeypatch, tmp_path):
    """This one endpoint answers with a form to post, not an address to put to."""
    folder = "/v1/bankaccounts/1/checks/2/files"
    source = tmp_path / "check.pdf"
    source.write_bytes(b"the bytes")
    fake = start({folder: [{"Id": 4, "PhysicalFileName": "y.pdf"}]})
    fake.on["POST", f"{folder}/uploads"] = ok({
        "BucketUrl": "https://s3.example/bucket", "FormData": {"key": "k/y.pdf", "policy": "p"},
        "PhysicalFileName": "y.pdf"}, 201)
    sent = []
    real = httpx.AsyncClient.__init__

    def to_storage(self, *a, **kw):
        if "base_url" not in kw:
            kw["transport"] = httpx.MockTransport(
                lambda r: sent.append((r.method, r.read())) or httpx.Response(204))
        real(self, *a, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", to_storage)
    made = await server.upload_file(str(source), "Check", 1, upload_path=f"{folder}/uploads")
    assert made["ok"] is True and made["change"]["undo"] == "available"
    [(method, content)] = sent
    assert method == "POST" and b"the bytes" in content
    assert content.index(b'name="policy"') < content.index(b'name="file"'), "S3 wants it last"


async def test_an_upload_with_no_address_did_not_happen(start, tmp_path):
    source = tmp_path / "a.pdf"
    source.write_bytes(b"x")
    fake = start({})
    fake.on["POST", "/v1/files/uploads"] = ok({"PhysicalFileName": "y.pdf"}, 201)
    assert (await server.upload_file(str(source), "A", 1))["ok"] is False
    assert server.list_changes()["changes"][0]["result"] == "failed"


async def test_readings_are_not_moved_onto_a_day_that_has_some(start):
    fake = start({})
    path = meters(fake)
    fake.m["2026-02-28", "Gas"] = [{"Id": 2, "UnitId": 9, "PriorValue": 150, "Value": 230}]
    fake.m["2026-03-01", "Gas"] = [{"Id": 3, "UnitId": 9, "PriorValue": 230, "Value": 231}]
    result = await edit(path, body={"ReadingDate": "2026-03-01", "MeterType": "Gas", "Details": [
        {"Id": 2, "UnitId": 9, "PriorValue": 150, "Value": 230}]},
        query={"readingdate": "2026-02-28", "metertype": "Gas"})
    assert result["ok"] is False and "already has readings" in result["error"]
    assert not fake.sent("PUT")


async def test_a_removed_option_is_said_to_come_back_as_a_new_one(start):
    path = "/v1/customfields/definitions/8"
    options = [{"Id": 1, "Text": "Cat"}, {"Id": 2, "Text": "Dog"}]
    fake = start({path: {"Id": 8, "Name": "Pet", "EntityTypeName": "Rental", "Configuration": {
        "FieldType": "Dropdown", "Options": options}}})
    made = await edit(path, "PATCH", {"Configuration": {
        "FieldType": "Dropdown", "Options": options[:1]}})
    preview = await undo(made, False)
    sent = preview["would_send"]["body"]["Configuration"]["Options"]
    assert [row.get("Id") for row in sent] == [1, None]
    assert any("new" in note and "option" in note for note in preview["notes"])
    assert fake.records[path]


async def test_the_original_is_not_said_to_be_back_when_part_is_not_known(start):
    path = "/v1/rentals/owners/7"
    fake = start({path: {"Id": 7, "FirstName": "Ann", "LastName": "Smith"}})
    fake.on["PUT", path] = lambda r: fake.records.update({path: {"Id": 7, **{
        k: v for k, v in json.loads(r.content).items() if k != "DateOfBirth"}}}) or ok({})
    result = await undo(await edit(path, body={
        "FirstName": "Ann", "LastName": "Jones", "DateOfBirth": "1999-09-09"}))
    assert result["matches_original"] != True and "not_restored" in result["matches_original"]  # noqa: E712


async def test_two_numbers_of_a_kind_do_not_both_come_back_and_it_says_so(start):
    fake = start({P: {**V, "PhoneNumbers": [{"Number": "1", "Type": "Office"},
                                            {"Number": "2", "Type": "Office"}]}})
    result = await undo(await edit())
    assert result["matches_original"] is False
    assert fake.records[P]["PhoneNumbers"] == [{"Number": "1", "Type": "Office"}]


@pytest.mark.parametrize("sent", [
    {"FirstName": "Ann", "LastName": "Smith"},
    {"FirstName": "Ann", "LastName": "Smith", "DateOfBirth": "1999-09-09"},
    {"firstName": "Ann", "lastName": "Smith", "dateOfBirth": "1999-09-09"},
])
async def test_an_edit_nobody_can_see_is_not_called_one_that_never_happened(start, sent):
    path = "/v1/rentals/owners/7"
    fake = start({path: {"Id": 7, "FirstName": "Ann", "LastName": "Smith"}})
    fake.on["PUT", path] = ok({})
    result = await undo(await edit(path, body=sent))
    assert "never took effect" not in result["error"] and "DateOfBirth" in result["error"]


async def test_a_masked_tax_id_is_left_out_not_cleared(start):
    fake = tax_start(start, True, {"TaxPayerIdType": "EIN", "TaxPayerId": "12-3456789",
                                   "TaxPayerName1": "Old"})
    await undo(await edit(body={"IsCompany": True, "CompanyName": "New", "CategoryId": 3}))
    assert "TaxPayerId" not in body(fake, "PUT").get("TaxInformation", {})
    assert fake.records[P]["TaxInformation"]["TaxPayerId"] == "12-3456789"


async def test_a_patch_is_judged_only_on_what_it_changed(start):
    path = "/v1/bills/9"
    fake = start({path: {"Id": 9, "Memo": "old", "ReferenceNumber": "R1"}})
    made = await edit(path, "PATCH", {"Memo": "new"})
    fake.records[path]["ReferenceNumber"] = "R2"
    result = await undo(made)
    assert result["ok"] is True and [r["field"] for r in result["restores"]] == ["Memo"]
    assert fake.records[path] == {"Id": 9, "Memo": "old", "ReferenceNumber": "R2"}


async def test_the_list_says_when_an_unanswered_undo_is_in_the_way(start):
    fake = start({f"{BOARD}/8": {"Id": 8, "BoardPositionType": "President"}})
    gone = await edit(f"{BOARD}/8", "DELETE", {}, confirm=True)
    fake.on["POST", BOARD] = httpx.Response(500, json={})
    await undo(gone)
    row = server.list_changes(change_id=gone["change"]["id"])["change"]
    assert "never got an answer" in row["undo"]


async def test_a_listing_can_be_put_back_after_an_unanswered_try(start):
    """It returns to the same address, so a second try cannot make two."""
    path = "/v1/rentals/units/4/listing"
    fake = start({path: {"Rent": 5.0, "AvailableDate": "2027-01-01"}})
    gone = await edit(path, "DELETE", {}, confirm=True)
    fake.on["PUT", path] = httpx.Response(500, json={})
    await undo(gone)
    fake.on["PUT", path] = lambda r: fake.records.update({path: json.loads(r.content)}) or ok({})
    assert (await undo(gone))["ok"] is True and fake.records[path]["Rent"] == 5.0


async def test_a_switch_that_did_not_switch_says_so(start):
    fake = start({"/v1/rentals/6": {"Id": 6, "IsActive": True}})
    fake.on["POST", "/v1/rentals/6/inactivationrequest"] = lambda r: (
        fake.records["/v1/rentals/6"].update(IsActive=False) or httpx.Response(204))
    fake.on["POST", "/v1/rentals/6/reactivationrequest"] = httpx.Response(204)
    result = await undo(await edit("/v1/rentals/6/inactivationrequest", "POST", {}))
    assert result["ok"] is False and "did not change" in result["error"]


async def test_undos_of_different_records_wait_for_each_other(start):
    fake = start({P: V, "/v1/vendors/6": {**V, "Id": 6}})
    one, two = await edit(), await edit("/v1/vendors/6")

    async def slowly(request):
        await asyncio.sleep(0.02)
        return fake(request)

    runtime.get_runtime().client._client._transport = httpx.MockTransport(slowly)
    results = await asyncio.gather(undo(one), undo(two))
    assert [r["ok"] for r in results] == [True, True]


async def test_an_edit_on_top_of_an_unanswered_one_is_pointed_out(start):
    """Nobody recorded what the change left, so it cannot be refused, but a value
    that is neither the old one nor the one sent is somebody else's."""
    fake = start({P: V})

    def put(_request):
        fake.records[P] = {**V, "CompanyName": "New"}
        return httpx.Response(500, json={})

    fake.on["PUT", P] = put
    await edit(body={**FULL, "Website": "old.example"})
    del fake.on["PUT", P]
    fake.records[P]["Website"] = "colleague.example"
    preview = await undo(server.list_changes()["changes"][0]["id"], False)
    assert any("Website" in n and "somebody else" in n for n in preview["notes"])
    assert not any("CompanyName" in n for n in preview["notes"])
