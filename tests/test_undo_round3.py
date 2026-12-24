"""What a third review found."""

import json

import httpx
import pytest
from test_changes import (  # noqa: F401 (fixtures)
    VENDOR,
    edit,
    plain,
    start,
    storage,
)
from test_undo_findings import body, meters, ok, undo

from buildium_mcp import server

BOARD = "/v1/associations/3/boardmembers"
FILE = "/v1/bills/9/files/40"


@pytest.mark.parametrize("first", [0, 1])
async def test_a_delete_that_was_retried_is_one_delete(start, first):
    fake = start({f"{BOARD}/8": {"Id": 8, "BoardPositionType": "President"}})
    fake.on["DELETE", f"{BOARD}/8"] = httpx.Response(500, json={})
    await edit(f"{BOARD}/8", "DELETE", {}, confirm=True)
    del fake.on["DELETE", f"{BOARD}/8"]
    await edit(f"{BOARD}/8", "DELETE", {}, confirm=True)
    ids = [c["id"] for c in server.list_changes()["changes"]]
    if first:
        ids.reverse()
    assert (await undo(ids[0]))["ok"] is True
    again = await undo(ids[1])
    assert again["ok"] is False and len(fake.records) == 1
    assert server.list_changes(change_id=ids[1])["change"]["undo"] != "available"


async def test_a_delete_that_was_refused_does_not_count(start):
    fake = start({f"{BOARD}/8": {"Id": 8, "BoardPositionType": "President"}})
    fake.on["DELETE", f"{BOARD}/8"] = httpx.Response(422, json={})
    await edit(f"{BOARD}/8", "DELETE", {}, confirm=True)
    del fake.on["DELETE", f"{BOARD}/8"]
    gone = await edit(f"{BOARD}/8", "DELETE", {}, confirm=True)
    assert (await undo(gone))["ok"] is True


async def test_a_patch_that_filled_an_empty_field_is_undone_without_its_outcome(start):
    path = "/v1/bills/9"
    fake = start({path: {"Id": 9, "Memo": None, "ReferenceNumber": "R"}})
    fake.on["PATCH", path] = lambda r: fake.records[path].update(
        plain(r.content)) or httpx.Response(500, json={})
    await edit(path, "PATCH", {"Memo": "x"})
    del fake.on["PATCH", path]
    result = await undo(server.list_changes()["changes"][0]["id"])
    assert result["ok"] is True and body(fake, "PATCH") == {"Memo": None}


async def test_a_file_whose_upload_never_began_can_be_put_back_later(start, storage):
    fake = start({FILE: {"Id": 40, "Title": "a.pdf", "PhysicalFileName": "abc.pdf"}})
    fake.on["POST", f"{FILE}/downloadrequest"] = ok({"DownloadUrl": "https://s3.example/old"}, 201)
    gone = await edit(FILE, "DELETE", {}, confirm=True)
    fake.on["POST", "/v1/bills/9/files/uploads"] = httpx.Response(500, json={})
    failed = await undo(gone)
    assert failed["ok"] is False and "may have gone through" not in failed["error"]
    fake.on["POST", "/v1/bills/9/files/uploads"] = ok(
        {"UploadUrl": "https://s3.example/new", "PhysicalFileName": "d.pdf"}, 201)
    assert (await undo(gone))["ok"] is True


async def test_a_moveout_can_be_put_back_after_an_unanswered_try(start):
    path = "/v1/leases/2/moveouts"
    fake = start({f"{path}/31": {"TenantId": 31, "MoveOutDate": "2027-01-31"}})
    gone = await edit(f"{path}/31", "DELETE", {}, confirm=True)
    fake.on["POST", path] = httpx.Response(500, json={})
    await undo(gone)
    fake.on["POST", path] = ok({"TenantId": 31}, 201)
    assert (await undo(gone))["ok"] is True


async def test_a_new_board_member_can_go_although_the_owners_phone_changed(start):
    """The reading shows the owner's own details. They are not the board seat's."""
    fake = start({})
    fake.on["POST", BOARD] = lambda r: fake.records.update({f"{BOARD}/901": {
        "Id": 901, "PhoneNumbers": [], **json.loads(r.content)}}) or ok({"Id": 901}, 201)
    made = await edit(BOARD, "POST", {"AssociationOwnerId": 1, "BoardPositionType": "President"})
    fake.records[f"{BOARD}/901"]["PhoneNumbers"] = [{"Number": "1", "Type": "Home"}]
    assert (await undo(made, False))["ok"] is True
    fake.records[f"{BOARD}/901"]["BoardPositionType"] = "Secretary"
    assert (await undo(made, False))["ok"] is False


async def test_a_patch_is_not_said_to_be_wholly_undone_when_another_field_differs(start):
    path = "/v1/bills/9"
    fake = start({path: {"Id": 9, "Memo": "old", "ReferenceNumber": "R1"}})
    made = await edit(path, "PATCH", {"Memo": "new"})
    fake.records[path]["ReferenceNumber"] = "R2"
    result = await undo(made)
    assert result["matches_original"] is False
    assert [d["field"] for d in result["still_different"]] == ["ReferenceNumber"]


async def test_a_day_with_a_time_is_the_same_day(start):
    fake = start({})
    path = meters(fake)
    made = await edit(path, body={"ReadingDate": "2026-01-31T00:00:00Z", "MeterType": "Gas",
                                  "Details": [{"Id": 1, "UnitId": 9, "Value": 151}]},
                      query={"readingdate": "2026-01-31", "metertype": "Gas"})
    assert made.get("status") != 404 and "already has readings" not in str(made.get("error"))


async def test_two_old_rows_do_not_share_one_new_rows_hidden_value(start):
    path = "/v1/leases/2/charges/3"
    rows = [{"Amount": 1.0, "GLAccountId": 5}, {"Amount": 2.0, "GLAccountId": 5}]
    fake = start({path: {"Id": 3, "Date": "2026-01-01", "Lines": rows}})
    fake.on["PUT", path] = lambda r: fake.records[path].update(Lines=[{
        "Amount": 9.0, "GLAccountId": 5}]) or ok({})
    made = await edit(path, body={"Date": "2026-01-01", "Lines": [
        {"Amount": 9.0, "GLAccountId": 5, "ReferenceNumber": "NEW"}]})
    preview = await undo(made, False)
    assert "NEW" not in json.dumps(preview["would_send"])


async def test_a_disk_without_locks_does_not_stop_an_undo(start, monkeypatch):
    from buildium_mcp import changes
    if changes.fcntl is None:
        pytest.skip("no flock here to begin with")
    fake = start({"/v1/vendors/5": VENDOR})
    made = await edit()

    def unsupported(*_args):
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(changes.fcntl, "flock", unsupported)
    assert (await undo(made))["ok"] is True
    assert fake.records["/v1/vendors/5"]["CompanyName"] == "Old Plumbing"


async def test_storage_breaking_off_leaves_a_name_to_look_for(start, monkeypatch, tmp_path):
    from buildium_mcp.client import BuildiumClient
    source = tmp_path / "a.pdf"
    source.write_bytes(b"x")
    folder = "/v1/bills/9/files"
    fake = start({folder: [{"Id": 40, "PhysicalFileName": "abc.pdf"}]})
    fake.on["POST", f"{folder}/uploads"] = ok(
        {"UploadUrl": "https://s3.example/x", "PhysicalFileName": "abc.pdf"}, 201)

    async def busy(self, *a, **k):
        return httpx.Response(503)

    monkeypatch.setattr(BuildiumClient, "_transfer", busy)
    made = await server.upload_file(str(source), "A", 1, upload_path=f"{folder}/uploads")
    assert (await undo(made, False))["would_send"]["path"] == f"{folder}/40"
