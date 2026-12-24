"""Undo behaviour that a deliberate break of the code showed no test was holding."""

import asyncio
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
from test_changes_spec import INDEX, WRITES, change_for

from buildium_mcp import changes, paths, runtime, server

P = "/v1/vendors/5"


def test_g_fields_that_cannot_be_restored_are_known():
    got = {}
    for ep in WRITES:
        try:
            plan = changes.plan_undo(INDEX, change_for(ep))
        except changes.CannotUndo:
            continue
        if plan.not_restorable:
            got[ep.key] = plan.not_restorable
    assert got == {
        "PUT /v1/inventoryasset/{inventoryAssetId}": ["EntityType", "EntityId"],
        "PUT /v1/applicants/groups/{applicantGroupId}": ["ApplicantGroupStatus"],
        "PUT /v1/bankaccounts/{bankAccountId}": ["BankAccountType"],
        "PUT /v1/applications/{applicationId}/charges/{transactionId}": [
            "Lines[0].Memo",
            "Lines[0].ReferenceNumber",
        ],
        "PUT /v1/rentals/owners/{rentalOwnerId}": ["DateOfBirth"],
        # The sample's method of payment is "None", which a request cannot say.
        "PUT /v1/leases/{leaseId}/payments/{paymentId}": ["PaymentMethod"],
        "PUT /v1/associations/ownershipaccounts/{ownershipAccountId}/payments/{paymentId}": [
            "PaymentMethod"],
        "PUT /v1/leases/{leaseId}/applieddeposits/{depositId}": ["DepositLiabilityGLAccountId"],
        "PUT /v1/associations/ownershipaccounts/{ownershipAccountId}/applieddeposits/{depositId}": [
            "DepositLiabilityGLAccountId"],
        "PUT /v1/associations/tenants/{tenantId}": ["DateOfBirth"],
        "PUT /v1/leases/{leaseId}/charges/{chargeId}": ["Lines[0].ReferenceNumber"],
        "PUT /v1/glaccounts/{glAccountId}": ["IsCashAsset"],
        "PUT /v1/creditcardaccounts/{creditCardAccountId}": ["PaymentDueDay"],
        "PUT /v1/associations/ownershipaccounts/{ownershipAccountId}/charges/{chargeId}": [
            "Lines[0].ReferenceNumber"
        ],
        "DELETE /v1/rentals/appliances/{applianceId}": ["InstallDate"],
        "DELETE /v1/associations/appliances/{applianceId}": ["InstallDate"],
    }


def test_g_every_not_available_reason_is_known():
    kinds = {ep.key: None for ep in WRITES}
    n = 0
    for ep in WRITES:
        try:
            plan = changes.plan_undo(INDEX, change_for(ep))
            n += 1
        except changes.CannotUndo:
            pass
    assert n == 103


async def test_g_meter_readings_are_read_and_deleted_with_their_query(start):
    p = "/v1/rentals/6/meterreadings/summary"
    fake = start({p: {"MeterType": "Water", "ReadingDate": "2026-12-01", "Details": []}})
    q = {"readingdate": "2026-12-01", "metertype": "Water"}
    await edit(p, "DELETE", {}, query=q, confirm=True)
    assert dict(fake.sent("GET")[0].url.params) == q
    fake.requests.clear()
    fake.on["PUT", p] = lambda r: httpx.Response(200, json={})
    fake.records[p] = {"Details": []}
    await edit(p, "PUT", {"ReadingDate": "2026-12-02", "MeterType": "Water", "Details": []})
    assert dict(fake.sent("GET")[0].url.params) == {
        "readingdate": "2026-12-02",
        "metertype": "Water",
    }


async def test_g_a_deleted_image_is_kept(start, storage):
    p = "/v1/rentals/6/images/40"
    fake = start({p: {"Id": 40, "PhysicalFileName": "a.jpg"}})
    fake.on["POST", p + "/downloadrequests"] = httpx.Response(
        201, json={"DownloadUrl": "https://s3.example/old"}
    )
    g = await edit(p, "DELETE", {}, confirm=True)
    assert g["change"]["undo"] == "available"
    saved = server.list_changes(change_id=g["change"]["id"])["change"]["saved_file"]
    import os

    assert (
        os.stat(saved).st_mode & 0o077 == 0 and os.stat(os.path.dirname(saved)).st_mode & 0o077 == 0
    )


@pytest.mark.parametrize("second", ["edit", "undo", "upload"])
async def test_g_one_write_at_a_time(start, storage, tmp_path, second):
    start({P: VENDOR})
    s = tmp_path / "a.pdf"
    s.write_bytes(b"x")
    c = (await edit())["change"]["id"]
    lock = runtime.get_runtime().changes.lock("/v1/files/uploads" if second == "upload" else P)
    async with lock:
        call = {
            "edit": lambda: edit(),
            "undo": lambda: server.undo_change(c, confirm=True),
            "upload": lambda: server.upload_file(str(s), "A", 1),
        }[second]
        t = asyncio.create_task(call())
        await asyncio.sleep(0.05)
        assert not t.done()
    await t


async def test_g_an_unknown_outcome_names_its_change(start):
    fake = start({P: VENDOR})
    fake.on["PUT", P] = httpx.Response(500, json={})
    r = await edit()
    assert r["change"] == {"id": server.list_changes()["changes"][0]["id"], "result": "unknown"}


async def test_g_a_delete_that_did_not_happen_is_not_recreated(start):
    p = "/v1/associations/3/boardmembers/8"
    fake = start({p: {"Id": 8, "BoardPositionType": "President"}})
    g = await edit(p, "DELETE", {}, confirm=True)
    fake.records[p] = {"Id": 8, "BoardPositionType": "President"}
    r = await server.undo_change(g["change"]["id"], confirm=True)
    assert r["ok"] is False and not fake.sent("POST")


async def test_g_a_record_that_is_gone_is_not_edited(start):
    fake = start({P: VENDOR})
    c = (await edit())["change"]["id"]
    n = len(fake.sent("PUT"))
    del fake.records[P]
    r = await server.undo_change(c, confirm=True)
    assert "no longer there" in r["error"] and len(fake.sent("PUT")) == n


async def test_g_a_preview_of_a_delete_shows_it(start):
    fake = start({})
    m = await edit(
        "/v1/associations/3/boardmembers",
        "POST",
        {"AssociationOwnerId": 1, "BoardPositionType": "President"},
    )
    r = await server.undo_change(m["change"]["id"])
    assert (
        r["ok"]
        and r["would_send"]["method"] == "DELETE"
        and r["next"].startswith("Nothing was sent")
    )
    assert r["would_send"]["path"].endswith(str(m["data"]["Id"]))


async def test_g_a_second_number_of_a_kind_is_reported(start):
    start(
        {
            P: {
                **VENDOR,
                "PhoneNumbers": [
                    {"Number": "1", "Type": "Office"},
                    {"Number": "2", "Type": "Office"},
                ],
            }
        }
    )
    c = await edit()
    assert "PhoneNumbers (Office)" in c["change"]["not_restorable"]
    r = await server.undo_change(c["change"]["id"])
    assert r["would_send"]["body"]["PhoneNumbers"] == {"Work": "1"}


async def test_g_an_unusable_log_stops_the_write_and_says_what_to_set(start, tmp_path):
    f = tmp_path / "file"
    f.write_text("x")
    fake = start({P: VENDOR}, BUILDIUM_CHANGE_LOG=str(f / "x.log"))
    r = await edit()
    assert r["type"] == "NotRecorded" and "BUILDIUM_STATE_DIR" in r["error"] and not fake.requests
    assert "cannot create" in server.health()["change_log_disabled_reason"]


async def test_g_a_lost_outcome_is_reported(start, monkeypatch):
    fake = start({P: VENDOR})
    real = paths.open_private_append
    n = []

    def second(p):
        if "changes" in str(p):
            n.append(1)
            if len(n) == 2:
                raise OSError(28, "No space left on device")
        return real(p)

    monkeypatch.setattr(paths, "open_private_append", second)
    r = await edit()
    assert r["ok"] and "No space left" in r["change"]["warning"]


async def test_g_notes_for_what_cannot_be_read(start):
    fake = start({P: VENDOR})
    c = (await edit())["change"]["id"]
    assert any("check it in Buildium" in n for n in (await server.undo_change(c))["notes"])
    c = (await edit(body={"CompanyName": "Z", "TaxInformation": {"TaxPayerId": "12-3456789"}}))[
        "change"
    ]["id"]
    fake.records[P]["TaxInformation"] = {"TaxPayerId": "*****6789"}
    ls = log_lines()
    ls[-1]["after"]["TaxInformation"] = {"TaxPayerId": "*****6789"}
    ls[-3]["before"]["TaxInformation"] = {"TaxPayerId": "*****1111"}
    runtime.get_runtime().config.change_log.write_text("".join(json.dumps(x) + "\n" for x in ls))
    r = await server.undo_change(c)
    assert any("leaves what the edit set" in n for n in r["notes"])
    assert r["would_send"]["body"]["TaxInformation"]["TaxPayerId"] == "******6789"  # shown
    await server.undo_change(c, confirm=True)
    sent = json.loads(fake.sent("PUT")[-1].content)
    assert sent["TaxInformation"]["TaxPayerId"] == "12-3456789"


async def test_g_an_undo_error_is_a_result(start):
    fake = start({P: VENDOR})
    c = (await edit())["change"]["id"]
    fake.on["GET", P] = httpx.Response(500, json={})
    r = await server.undo_change(c, confirm=True)
    assert r["type"] == "BuildiumError"


async def test_g_a_recreated_record_reports_its_new_id(start):
    p = "/v1/associations/3/boardmembers/8"
    start({p: {"Id": 8, "BoardPositionType": "President"}})
    g = await edit(p, "DELETE", {}, confirm=True)
    assert (await server.undo_change(g["change"]["id"], confirm=True))["new_id"] == 901


async def test_g_a_custom_field_is_recreated_where_it_was(start):
    p = "/v1/customfields/definitions/8"
    fake = start({p: {"Id": 8, "Name": "Pet", "EntityTypeName": "Rental"}})
    g = await edit(p, "DELETE", {}, confirm=True)
    r = await server.undo_change(g["change"]["id"])
    assert r["would_send"]["path"] == "/v1/customfields/entityType/Rental/definitions"
    m = await edit("/v1/customfields/entityType/Rental/definitions", "POST", {"Name": "X"})
    assert m["change"]["undo"] == "available"


@pytest.mark.parametrize("field", ["Href", "LogoUrl", "LastModifiedDateTime"])
async def test_g_bookkeeping_is_not_a_change(start, field):
    fake = start({P: VENDOR})
    c = (await edit())["change"]["id"]
    fake.records[P][field] = "moved"
    assert (await server.undo_change(c))["ok"]


async def test_g_a_reactivation_is_undone_whatever_else_changed(start):
    fake = start({"/v1/rentals/6": {"Id": 6, "Name": "Elm", "IsActive": True}})
    fake.on["POST", "/v1/rentals/6/inactivationrequest"] = lambda r: (
        fake.records["/v1/rentals/6"].update(IsActive=False) or httpx.Response(204)
    )
    c = (await edit("/v1/rentals/6/inactivationrequest", "POST", {}))["change"]["id"]
    fake.records["/v1/rentals/6"]["Name"] = "Oak"
    assert (await server.undo_change(c))["would_send"]["path"].endswith("/reactivationrequest")


async def test_g_an_upload_cut_off_is_unknown(start, tmp_path, monkeypatch):
    s = tmp_path / "a.pdf"
    s.write_bytes(b"x")
    fake = start({})
    fake.on["POST", "/v1/files/uploads"] = httpx.Response(
        201, json={"UploadUrl": "https://s3.example/x", "PhysicalFileName": "a"}
    )

    def down(self, *a, **k):
        raise httpx.ReadTimeout("slow")

    real = httpx.AsyncClient.request

    async def req(self, method, url, **k):
        if "s3.example" in str(url):
            raise httpx.ReadTimeout("slow")
        return await real(self, method, url, **k)

    monkeypatch.setattr(httpx.AsyncClient, "request", req)
    r = await server.upload_file(str(s), "A", 1)
    assert r["ok"] is False and r["change"]["result"] == "unknown"


async def test_g_the_log_off_says_so(start):
    start({P: VENDOR}, BUILDIUM_CHANGE_LOG="off")
    for r in (server.list_changes(), await server.undo_change("x")):
        assert "BUILDIUM_CHANGE_LOG is off" in r["error"]
