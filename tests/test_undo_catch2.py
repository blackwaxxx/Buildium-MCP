"""More of what test_undo_catch holds in place."""

import json

import httpx
import pytest
from test_changes import (  # noqa: F401 (fixtures)
    VENDOR,
    Fake,
    edit,
    log_lines,
    start,
    storage,
)

from buildium_mcp import changes, paths, server

P = "/v1/vendors/5"
B = "/v1/associations/3/boardmembers"


async def test_h_only_the_uploaded_file_is_deleted(start, storage, tmp_path):
    s = tmp_path / "i.pdf"
    s.write_bytes(b"x")
    f = "/v1/bills/9/files"
    files = [
        {"Id": 39, "PhysicalFileName": "someone-elses.pdf"},
        {"Id": 40, "PhysicalFileName": "abc.pdf"},
    ]
    fake = start({f: files, f + "/39": files[0], f + "/40": files[1]})
    for i in (39, 40):
        fake.on["POST", f"{f}/{i}/downloadrequest"] = httpx.Response(
            201, json={"DownloadUrl": "https://s3.example/x"}
        )
    fake.on["POST", f + "/uploads"] = httpx.Response(
        201, json={"UploadUrl": "https://s3.example/x", "PhysicalFileName": "abc.pdf"}
    )
    m = await server.upload_file(str(s), "I", 1, upload_path=f + "/uploads")
    await server.undo_change(m["change"]["id"], confirm=True)
    assert [r.url.path for r in fake.sent("DELETE")] == [f + "/40"]
    fake.records[f] = files[:1]
    m = await server.upload_file(str(s), "I", 1, upload_path=f + "/uploads")
    assert (await server.undo_change(m["change"]["id"], confirm=True))["ok"] is False and len(
        fake.sent("DELETE")
    ) == 1


async def test_h_a_refused_undo_can_be_tried_again(start):
    fake = start({P: VENDOR})
    c = (await edit())["change"]["id"]
    fake.on["PUT", P] = httpx.Response(422, json={"UserMessage": "no"})
    assert not (await server.undo_change(c, confirm=True))["ok"]
    del fake.on["PUT", P]
    assert (await server.undo_change(c, confirm=True))["ok"] is True


async def test_h_a_refused_delete_is_not_offered(start):
    fake = start({B + "/8": {"Id": 8}})
    fake.on["DELETE", B + "/8"] = httpx.Response(422, json={})
    await edit(B + "/8", "DELETE", {}, confirm=True)
    assert "refused" in server.list_changes()["changes"][0]["undo"]


async def test_h_an_undo_sends_no_null_for_what_is_empty(start):
    fake = start({P: VENDOR})
    c = (await edit())["change"]["id"]
    body = (await server.undo_change(c))["would_send"]["body"]
    assert "FirstName" not in body and None not in body.values()


async def test_h_a_phone_number_the_edit_added_is_cleared(start):
    fake = start({P: {**VENDOR, "PhoneNumbers": [{"Number": "1", "Type": "Office"}]}})
    c = (await edit(body={"CompanyName": "N", "PhoneNumbers": {"Work": "1", "Fax": "2"}}))[
        "change"
    ]["id"]
    assert (await server.undo_change(c))["would_send"]["body"]["PhoneNumbers"] == {
        "Work": "1",
        "Fax": None,
    }


async def test_h_an_edit_that_created_a_listing_is_undone_by_deleting_it(start):
    p = "/v1/rentals/units/4/listing"
    fake = start({})
    fake.on["PUT", p] = lambda r: (
        fake.records.update({p: {"Rent": 5.0}}) or httpx.Response(200, json={"Rent": 5.0})
    )
    c = await edit(p, body={"Rent": 5.0})
    assert c["change"]["undo"] == "available"
    r = await server.undo_change(c["change"]["id"], confirm=True)
    assert r["ok"] and p not in fake.records


async def test_h_three_undos_in_a_row(start):
    start({P: VENDOR})
    ids = [(await edit())["change"]["id"]]
    for _ in range(3):
        ids.append((await server.undo_change(ids[-1], confirm=True))["change"]["id"])
    rows = {c["id"]: c["undo"] for c in server.list_changes()["changes"]}
    assert ["already" in rows[i] for i in ids] == [True, False, True, False]


async def test_h_a_restored_file_keeps_a_safe_name(start, storage):
    p = "/v1/bills/9/files/40"
    fake = start({p: {"Id": 40, "PhysicalFileName": "../../roof.pdf"}})
    fake.on["POST", p + "/downloadrequest"] = httpx.Response(
        201, json={"DownloadUrl": "https://s3.example/old"}
    )
    g = await edit(p, "DELETE", {}, confirm=True)
    saved = server.list_changes(change_id=g["change"]["id"])["change"]["saved_file"]
    assert (
        str(paths.deleted_files_dir()) in saved
        and ".." not in saved.rsplit("/", 1)[0]
        and saved.endswith("roof.pdf")
    )
    body = (await server.undo_change(g["change"]["id"]))["would_send"]["body"]
    assert body["FileName"].endswith("roof.pdf")
    import os

    os.remove(saved)
    r = await server.undo_change(g["change"]["id"])
    assert "no copy" in r["error"]


async def test_h_a_failed_read_back_is_noted(start):
    fake = start({P: VENDOR})
    n = []

    def get(r):
        n.append(1)
        return (
            httpx.Response(500, json={})
            if len(n) == 2
            else httpx.Response(200, json=fake.records[P])
        )

    fake.on["GET", P] = get
    c = (await edit())["change"]["id"]
    d = server.list_changes(change_id=c)["change"]
    assert "after" not in d and d["after_error"]
    assert any("cannot be told apart" in x for x in (await server.undo_change(c))["notes"])


async def test_h_unknown_create_says_look(start):
    fake = start({})
    fake.on["POST", B] = httpx.Response(500, json={})
    await edit(B, "POST", {"BoardPositionType": "President"})
    assert "not known whether this was created" in server.list_changes()["changes"][0]["undo"]


async def test_h_a_create_names_where_it_can_be_edited(start):
    start({})
    m = await edit("/v1/vendors", "POST", {"CompanyName": "X"})
    assert f"/v1/vendors/{m['data']['Id']}" in m["change"]["undo"]


async def test_h_patch_lists_only_its_own_fields(start):
    start({"/v1/bills/9": {"Id": 9, "Memo": "old"}})
    m = await edit("/v1/bills/9", "PATCH", {"Memo": "new"})
    assert "not_restorable" not in m["change"]


@pytest.mark.parametrize("name", ["AccountNumber", "RoutingNumber", "TaxId", "SSN"])
@pytest.mark.parametrize("value", ["****1234", "XXXX1234", "x-1234", "\u2022\u20221234"])
def test_h_every_masked_form_is_seen(name, value):
    assert (
        changes._is_masked(name, value)
        and not changes._is_masked("Memo", value)
        and not changes._is_masked(name, "1234")
    )


async def test_h_a_deleted_field_warns_about_its_values(start):
    p = "/v1/customfields/definitions/8"
    start({p: {"Id": 8, "Name": "Pet", "EntityTypeName": "Rental"}})
    g = await edit(p, "DELETE", {}, confirm=True)
    assert any(
        "do not come back" in n for n in (await server.undo_change(g["change"]["id"]))["notes"]
    )


async def test_h_vendor_order_and_ids(start):
    p = "/v1/rentals/6/images/order"
    g = "/v1/rentals/6/images"
    fake = start({g: [{"Id": 1}, {"Id": 2}]})
    fake.on["PUT", p] = lambda r: (
        fake.records.update({g: [{"Id": i} for i in json.loads(r.content)["Ids"]]})
        or httpx.Response(200, json=[])
    )
    c = (await edit(p, body={"Ids": [2, 1]}))["change"]["id"]
    await server.undo_change(c, confirm=True)
    assert fake.records[g] == [{"Id": 1}, {"Id": 2}]
