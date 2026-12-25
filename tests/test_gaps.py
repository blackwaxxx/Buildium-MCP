"""Behaviour that could be broken without a test noticing, found by mutating
the source and seeing what survived."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from buildium_mcp import hints, paths, runtime, server
from buildium_mcp.config import ConfigError, load_config
from buildium_mcp.shaping import list_result, with_data
from test_answers import buildium, collection  # noqa: F401 (fixtures)
from test_hardening import (  # noqa: F401 (fixtures)
    PREFIX, SIGNED, files, index, production, production_open)


@pytest.mark.parametrize("total, complete", [(1000, True), (1001, False)])
async def test_paging_at_the_cap_believes_the_total(buildium, total, complete):
    requests = buildium(collection(total))
    result = await server.get_endpoint("/v1/leases", all_pages=True)
    assert result["count"] == 1000 and result["complete"] is complete
    assert result["truncated_at"] == (None if complete else 1000)
    assert len(requests) == 1, "the total already answered it"


async def test_a_total_that_grows_while_paging_is_followed(buildium):
    def handler(request):
        offset = int(request.url.params["offset"])
        return collection(200 if offset == 0 else 250, max_limit=100)(request)
    buildium(handler)
    result = await server.get_endpoint("/v1/leases", all_pages=True)
    assert result["count"] == 250 and result["complete"] is False


async def test_an_empty_body_is_an_empty_list_when_paging(buildium):
    buildium(lambda r: httpx.Response(200))
    result = await server.get_endpoint("/v1/leases", all_pages=True)
    assert result["ok"] is True and result["count"] == 0


@pytest.mark.parametrize("value", ["", "many", "-1", "1.5"])
async def test_an_unreadable_total_is_no_total(buildium, value):
    buildium(lambda r: httpx.Response(200, json=[], headers={"X-Total-Count": value}))
    result = await server.get_endpoint("/v1/leases")
    assert result["ok"] is True and "total_count" not in result


async def test_fields_apply_to_a_single_record_from_get(buildium):
    buildium(lambda r: httpx.Response(200, json={"Id": 7, "TaxId": "1"}))
    for result in (await server.get_endpoint("/v1/rentals/7", fields=["Id", "Nmae"]),
                   await server.get_rental(7, fields=["Id", "Nmae"])):
        assert result["data"] == {"Id": 7} and result["fields_not_found"] == ["Nmae"]


@pytest.mark.parametrize("query, limit, offset, more", [
    ({"limit": 100}, 100, 0, True), ({"Limit": "100", "Offset": 200}, 100, 200, False),
    ({"limit": None, "offset": None}, 50, 0, True), (None, 50, 0, True),
])
async def test_get_reports_the_page_the_caller_asked_for(buildium, query, limit, offset, more):
    def handler(request):
        p = {k.lower(): v for k, v in request.url.params.items()}
        limit = p.get("limit", "")
        n, at = int(limit) if limit.isdigit() else 50, int(p.get("offset") or 0)
        return httpx.Response(200, json=[{"Id": i} for i in range(at, min(at + n, 240))])
    buildium(handler)
    result = await server.get_endpoint("/v1/leases", query=query)
    assert (result["limit"], result["offset"], result["has_more"]) == (limit, offset, more)


async def test_a_lowercase_get_still_reports_paging(buildium):
    buildium(collection(240))
    result = await server.call_endpoint("get", "/v1/leases")
    assert result["total_count"] == 240


async def test_a_list_returned_by_a_write_is_not_a_page(production_open):
    runtime.get_runtime().client._client._transport = httpx.MockTransport(
        lambda r: httpx.Response(200, json=[{"Id": 1}]))
    result = await server.call_endpoint("PUT", "/v1/rentals/5/vendors", body={})
    assert result.pop("change")
    assert result == {"ok": True, "status": 200, "data": [{"Id": 1}]}


async def test_truncated_at_counts_records_read_not_records_kept(buildium):
    rows = [{"Id": 1, "Name": f"{PREFIX}x"}, {"Id": 2, "Name": "Real"}]
    buildium(lambda r: httpx.Response(
        200, json=rows if r.url.params["offset"] == "0" else [],
        headers={"X-Total-Count": "5"}))
    result = await server.list_rentals(all_pages=True, exclude_fixtures=True)
    assert result["count"] == 1 and result["truncated_at"] == 2


async def test_no_lease_status_sends_no_status_filter(buildium):
    requests = buildium(collection(3))
    await server.list_leases()
    assert "leasestatuses" not in requests[0].url.params


async def test_a_trailing_comma_in_lease_status_is_harmless(buildium):
    requests = buildium(collection(3))
    await server.list_leases(lease_status="Active, ")
    assert requests[0].url.params["leasestatuses"] == "Active"


def _on(tid, status="Current", lease_status="Active", **lease):
    return {"Id": tid, "FirstName": f"T{tid}", "Leases": [
        {"Id": 80, "PropertyId": 5, "LeaseStatus": lease_status,
         "Tenants": [None, {"Id": tid, "Status": status}], **lease}]}


@pytest.mark.parametrize("tenant, listed", [
    (_on(8), True), (_on(8, "MovedOut"), False),
    (_on(8, "Future"), True),                       # joins an active lease later
    (_on(8, "MovedOut", "Future"), False),          # left before the lease began
])
async def test_only_a_tenant_who_moved_out_is_left_out(buildium, tenant, listed):
    buildium(lambda r: httpx.Response(200, json=[tenant]))
    result = await server.lease_roster()
    assert result["lease_count"] == int(listed)
    assert result.get("moved_out_excluded", 0) == int(not listed)


async def test_every_lease_a_tenant_left_is_counted(buildium):
    tenant = _on(8, "MovedOut")
    tenant["Leases"].append({**tenant["Leases"][0], "Id": 81})
    buildium(lambda r: httpx.Response(200, json=[tenant]))
    assert (await server.lease_roster())["moved_out_excluded"] == 2


async def test_tenants_seen_counts_only_tenants_on_a_lease_asked_about(buildium):
    rows = [_on(8), _on(9, "MovedOut"), {"Id": 10, "Leases": []}]
    buildium(lambda r: httpx.Response(200, json=rows))
    assert (await server.lease_roster(property_id=5))["tenants_seen"] == 1
    assert (await server.lease_roster())["tenants_seen"] == 3


async def test_roster_tolerates_leases_missing_parts(buildium):
    lease = {"Id": 80, "LeaseStatus": "Active"}      # Buildium already filtered by property
    tenant = {"Id": 8, "FirstName": "T", "Leases": [lease, None, {"Id": None}]}
    buildium(lambda r: httpx.Response(200, json=[tenant]))
    result = await server.lease_roster(property_id=5)
    assert [x["LeaseId"] for x in result["roster"]] == [80]


def test_a_field_below_a_null_or_in_a_later_record_is_found():
    assert "fields_not_found" not in with_data(
        {}, {"AccountDetails": None}, ["AccountDetails.Rent"])
    assert "fields_not_found" not in with_data({}, [{"Id": 1}, {"Id": 2, "Fax": 3}], ["Fax"])


def test_a_page_past_the_end_still_reports_the_total():
    out = list_result([], limit=50, offset=300, total=240)
    assert out["total_count"] == 240 and out["has_more"] is False


def test_a_page_longer_than_its_limit_is_not_a_reason_to_page_on():
    """An endpoint that ignores limit sent everything it has."""
    assert list_result([{"Id": i} for i in range(80)], limit=50, offset=0)["has_more"] is False


async def test_any_3xx_is_an_error(buildium):
    buildium(lambda r: httpx.Response(300))
    assert (await server.get_endpoint("/v1/leases", count_only=True))["ok"] is False


@pytest.mark.parametrize("url", ["api.buildium.com", "https://"])
def test_a_base_url_without_a_scheme_or_host_says_https(monkeypatch, url):
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "x")
    monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "y")
    monkeypatch.setenv("BUILDIUM_BASE_URL", url)
    with pytest.raises(ConfigError, match="must start with https://"):
        load_config()


def _ticket(**ticket):
    runtime.get_runtime().client._client._transport = httpx.MockTransport(
        lambda r: httpx.Response(201, json=ticket))


async def test_an_upload_puts_the_bytes_with_the_signed_headers(files):
    seen = []
    def storage(request):
        seen.append((request.method, request.content, request.headers.get("x-amz-acl")))
        return httpx.Response(200)
    files(storage)
    _ticket(UploadUrl=SIGNED, Headers={"x-amz-acl": "private"})
    result = await files.run("upload")
    assert result["ok"] is True and seen == [("PUT", b"hello", "private")]
    log = (Path(os.environ["BUILDIUM_STATE_DIR"]) / "run.log").read_text()
    last = json.loads(log.splitlines()[-1])
    assert (last["method"], last["status"], last["bytes"]) == ("PUT", 200, 5)
    assert "SIGNATURE" not in log


@pytest.mark.parametrize("kind", ["download", "upload"])
@pytest.mark.parametrize("url", ["http://storage.example/f?sig=SIGNATURE",
                                 "https://storage.example:bad/f?sig=SIGNATURE"])
async def test_a_bad_signed_url_is_an_error_and_sends_nothing(files, kind, url):
    hops = files(lambda r: httpx.Response(200))
    _ticket(UploadUrl=url, DownloadUrl=url)
    result = await files.run(kind)
    assert result["ok"] is False and hops == []
    assert "SIGNATURE" not in result["error"]


@pytest.mark.parametrize("kind, advice", [
    ("upload", "may not have arrived"), ("download", "Nothing was saved")])
async def test_a_dropped_transfer_says_whether_to_retry(files, kind, advice):
    def drop(request):
        raise httpx.ReadTimeout("", request=request)
    files(drop)
    assert advice in (await files.run(kind))["error"]


def test_an_env_file_that_does_not_exist_is_not_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "env_file_candidates", lambda: [tmp_path / "none"])
    runtime.reset()
    assert server.health()["env_files_loaded"] == []


async def test_a_name_inside_a_name_field_is_checked(production):
    body = {"Name": f"{PREFIX}x", "Title": {"Name": "Real"}}
    result = await server.call_endpoint("POST", "/v1/vendors/categories", body=body)
    assert result["ok"] is False and production == []


@pytest.mark.parametrize("path", [
    "/v1/leases/" + "9" * 20,
    "/v1/customfields/entityType/Lease%2F5/definitions",
    "/v1/customfields/entityType/Lease?x=1/definitions",
])
async def test_other_disguised_segments_are_refused(production_open, path):
    result = await server.get_endpoint(path)
    assert result["ok"] is False and production_open == []


async def test_the_version_prefix_takes_any_case(production):
    assert (await server.get_endpoint("/V1/leases/123"))["ok"] is True
    assert production == ["GET /v1/leases/123"]


async def test_an_unknown_path_suggests_real_ones(production):
    result = await server.get_endpoint("/v1/leasez/tenants")
    assert any(s["path"] == "/v1/leases/tenants" for s in result["did_you_mean"])


def test_date_caps_are_the_measured_ones():
    assert hints.DATE_RANGE_CAPS == {
        "/v1/associations/ownershipaccounts/recurringtransactions": 365,
        "/v1/bankaccounts/{bankAccountId}/checks": 365,
        "/v1/bankaccounts/{bankAccountId}/deposits": 365,
        "/v1/bankaccounts/{bankAccountId}/quickdeposits": 365,
        "/v1/bankaccounts/{bankAccountId}/transactions": 365,
        "/v1/bankaccounts/{bankAccountId}/transfers": 365,
        "/v1/bankaccounts/{bankAccountId}/withdrawals": 365,
        "/v1/bills": 365,
        "/v1/communications/emails": 90,
        "/v1/creditcardaccounts/{creditCardAccountId}/transactions": 365,
        "/v1/generalledger": 365,
        "/v1/leases/recurringtransactions": 365,
        "/v1/leases/renewalhistory": 365,
        "/v1/leases/rent": 365,
        "/v1/rentals/{propertyId}/meterreadings": 365,
        "/v1/vendors/{vendorId}/transactions": 365,
    }


@pytest.mark.parametrize("query, path, within", [
    ("arrears", "/v1/leases/outstandingbalances", 3),
    ("debts", "/v1/leases/outstandingbalances", 3),
    ("delinquencies", "/v1/leases/outstandingbalances", 3),
    ("overdue rent", "/v1/leases/outstandingbalances", 1),
    ("unpaid rent", "/v1/leases/outstandingbalances", 1),
    ("owed", "/v1/leases/outstandingbalances", 3),
    ("landlords", "/v1/rentals/owners", 2),
    ("repairs", "/v1/workorders", 1),
    ("renters", "/v1/leases/tenants", 4),
    ("lease ledger", "/v1/leases/{leaseId}/transactions", 1),
    ("companies", "/v1/rentals", 5),
    ("how many leases do i have", "/v1/leases", 1),
    ("bills", "/v1/bills", 1),
    ("properties", "/v1/rentals", 2),
])
def test_search_finds_more(index, query, path, within):
    found = [ep.path for ep in index.search(query, limit=within)]
    assert path in found, found


def test_search_lists_reads_before_writes_and_live_before_retired(index):
    assert [ep.method for ep in index.search("late fees", limit=2)] == ["get", "get"]
    assert "/v1/inventoryasset/{inventoryAssetId}" in [
        ep.path for ep in index.search("delete appliance", limit=3)]


def test_search_for_only_common_words_still_answers(index):
    assert index.search("what is the")
