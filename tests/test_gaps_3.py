"""Behaviour the last mutation run could change without a test noticing."""

from __future__ import annotations

import httpx
import pytest
from test_adversarial import P, start  # noqa: F401 (fixture)
from test_answers import buildium, collection  # noqa: F401 (fixture)
from test_hardening import index  # noqa: F401 (fixture)

from buildium_mcp import runtime, server
from buildium_mcp.client import ReadOnlyViolation
from buildium_mcp.config import without_userinfo


def raising(exc_type, text=""):
    def reply(request):
        raise exc_type(text, request=request)
    return reply


# -- totals and positions ----------------------------------------------------------------


async def test_all_pages_reports_the_total_it_read_up_to(buildium):
    buildium(collection(200))
    for result in (await server.get_endpoint("/v1/leases", all_pages=True),
                   await server.list_leases(all_pages=True)):
        assert result["total_count"] == 200
        assert result["complete"] is True and "next_offset" not in result


async def test_starting_past_the_end_still_reports_the_total(buildium):
    buildium(collection(240))
    result = await server.list_leases(offset=5000, all_pages=True)
    assert result["count"] == 0 and result["total_count"] == 240


async def test_running_out_is_placed_in_the_whole_collection(buildium):
    def handler(request):
        offset = int(request.url.params["offset"])
        return httpx.Response(200, json=[{"Id": i} for i in range(offset, 1500)],
                              headers={"X-Total-Count": "2300"})

    buildium(handler)
    result = await server.list_leases(offset=1000, all_pages=True)
    assert "after 1500" in result["truncation_note"]


async def test_stopping_short_of_a_moving_collection_says_both(buildium):
    def handler(request):
        offset = int(request.url.params["offset"])
        return httpx.Response(200, json=[{"Id": 1}] if offset == 0 else [],
                              headers={"X-Total-Count": "5" if offset == 0 else "6"})

    buildium(handler)
    note = (await server.list_leases(count_only=True))["truncation_note"]
    assert "ran out" in note and "also added or removed" in note
    assert "lower bound" not in note


# -- after a failure -----------------------------------------------------------------------

UNSURE = "may have gone through"


@pytest.mark.parametrize("exc_type, says, silent", [
    (httpx.ConnectTimeout, "not sent", UNSURE), (httpx.ConnectError, "not sent", UNSURE),
    (httpx.ReadTimeout, UNSURE, "not sent"),
])
async def test_a_failed_write_says_whether_it_was_sent(start, exc_type, says, silent):
    start(production=False, reply=raising(exc_type))
    error = (await server.call_endpoint(
        "POST", "/v1/vendors/categories", body={"Name": f"{P}x"}))["error"]
    assert says in error and silent not in error


async def test_a_failed_download_request_has_nothing_to_check(start):
    """It is a POST, but asking twice for a download changes nothing."""
    start(production=False, reply=lambda r: httpx.Response(504))
    error = (await server.call_endpoint("POST", "/v1/files/5/downloadrequest"))["error"]
    assert UNSURE not in error


async def test_a_web_page_is_recognised_after_blank_lines(start):
    start(production=False, reply=lambda r: httpx.Response(200, text="\n\n  <html>down</html>"))
    result = await server.call_endpoint(
        "POST", "/v1/vendors/categories", body={"Name": f"{P}x"})
    assert result["ok"] is False and UNSURE in result["error"]


# -- credentials and hosts -------------------------------------------------------------------


async def test_a_credential_with_a_quote_in_it_is_scrubbed_as_it_is(start):
    secret = 'SECRET"VALUE1'
    start(production=False, BUILDIUM_CLIENT_SECRET=secret,
          reply=raising(httpx.ReadError, f"bad header {secret}"))
    assert "VALUE1" not in (await server.get_endpoint("/v1/rentals"))["error"]


async def test_the_read_only_transport_is_pinned_without_the_hook(monkeypatch):
    """Two layers: this is the one that holds if the other is lost."""
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "x")
    monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "y")
    monkeypatch.setenv("BUILDIUM_DEPLOYMENT_MODE", "production-readonly")
    monkeypatch.setenv("BUILDIUM_BASE_URL", "https://api.buildium.com")
    runtime.reset()
    http = runtime.get_runtime().client._client
    http.event_hooks = {"request": []}

    async def unreachable(request):
        raise AssertionError("it was sent")

    monkeypatch.setattr(http._transport._inner, "handle_async_request", unreachable)
    with pytest.raises(ReadOnlyViolation):
        await http.get("https://apisandbox.buildium.com/v1/leases")


def test_everything_before_the_last_at_sign_is_hidden():
    assert without_userinfo("https://me@x:hunter2@api.buildium.com") == "https://api.buildium.com"


async def test_an_upper_case_url_is_a_url_too(start, monkeypatch):
    start(production=False, reply=lambda r: httpx.Response(200, json=[]))

    def boom(*a, **k):
        raise KeyError("HTTPS://storage.example/f?X-Amz-Signature=SIG")

    monkeypatch.setattr(server, "_list_result", boom)
    assert "SIG" not in (await server.list_rentals())["error"]


# -- the guard ---------------------------------------------------------------------------------


async def test_the_sandbox_may_use_the_switches(start):
    sent = start(production=False)
    result = await server.call_endpoint("POST", "/v1/leases", body={
        "SendWelcomeEmail": True, "Tenants": [{"FirstName": f"{P}x"}]})
    assert result["ok"] is True and len(sent) == 1


@pytest.mark.parametrize("production, method, path, body, allowed", [
    # The name of someone's emergency contact is not the tenant's.
    (True, "PUT", "/v1/leases/tenants/9", {"EmergencyContact": {"Name": f"{P}x"}}, False),
    (True, "PUT", "/v1/leases/tenants/9", {"FirstName": f"{P}x"}, True),
    # A PATCH leaves alone what it does not mention.
    (True, "PATCH", "/v1/customfields/groups/9", {}, True),
    (False, "PUT", "/v1/leases/tenants/9", {"LastName": "x"}, True),
])
async def test_an_update_keeps_the_record_identifiable(
        start, production, method, path, body, allowed):
    sent = start(production=production)
    runtime.get_runtime().tracker.record(path.rpartition("/")[0], 9)
    result = await server.call_endpoint(method, path, body=body)
    writes = [r for r in sent if r.method != "GET"]
    assert result["ok"] is allowed and len(writes) == int(allowed), result


# -- notes ---------------------------------------------------------------------------------------


async def test_a_query_note_is_only_for_an_answered_read(start):
    start(production=False, reply=lambda r: httpx.Response(501))
    query = {"frompaiddate": "2026-01-01", "topaiddate": "2026-02-01"}
    assert "query_note" not in await server.get_endpoint("/v1/bills", query=query)

    start(production=False)
    created = await server.call_endpoint("POST", "/v1/bills", body={"Memo": "x"})
    assert created["ok"] is True and "query_note" not in created


@pytest.mark.parametrize("path, words", [
    ("/v1/bills", "paidstatus=Unpaid"), ("/v1/leases", "latest END date")])
def test_describe_says_what_the_date_filters_mean(index, path, words):
    assert any(words in note for note in index.describe("GET", path)["notes"])


# -- the roster ------------------------------------------------------------------------------------


@pytest.mark.parametrize("on_lease, words", [
    ([{"Id": 1, "Status": "MovedOut"}], "moved out"), ([], "lists no tenants")])
async def test_an_empty_lease_is_explained_from_the_lease_itself(buildium, on_lease, words):
    """The tenant list sent nobody, so only the lease can say."""
    buildium(lambda r: httpx.Response(200, json=[] if r.url.path.endswith("tenants") else {
        "Id": 80, "UnitId": 1, "LeaseStatus": "Active", "PropertyId": 5, "Tenants": on_lease}))
    assert words in (await server.lease_roster(lease_id=80))["roster_note"]


async def test_an_empty_lease_is_explained_from_the_tenants_too(buildium):
    lease = {"Id": 80, "UnitId": 1, "LeaseStatus": "Active", "PropertyId": 5}
    tenant = {"Id": 1, "Leases": [{**lease, "Tenants": [{"Id": 1, "Status": "MovedOut"}]}]}
    buildium(lambda r: httpx.Response(
        200, json=[tenant] if r.url.path.endswith("tenants") else lease))
    assert "moved out" in (await server.lease_roster(lease_id=80))["roster_note"]


async def test_an_excluded_fixture_is_not_also_counted_as_moved_out(buildium):
    lease = {"Id": 80, "LeaseStatus": "Active", "Tenants": [{"Id": 1, "Status": "MovedOut"}]}
    buildium(lambda r: httpx.Response(
        200, json=[{"Id": 1, "FirstName": f"{P}x", "Leases": [lease]}]))
    assert "moved_out_excluded" in await server.lease_roster()
    assert "moved_out_excluded" not in await server.lease_roster(exclude_fixtures=True)


# -- query values -------------------------------------------------------------------------------------


@pytest.mark.parametrize("path, query, words", [
    ("/v1/workorders", {"amountfrom": "lots"}, "a number"),
    ("/v1/leases", {"propertyids": "9" * 30}, "a whole number"),
    ("/v1/leases", {"tenantname": " "}, "is empty"),
    ("/v1/bankaccounts", {"routingnumbers": ["1", None]}, "empty item"),
])
async def test_a_value_that_would_not_filter_is_refused(buildium, path, query, words):
    requests = buildium(collection(3))
    result = await server.get_endpoint(path, query=query)
    assert result["ok"] is False and requests == [] and words in result["error"]


async def test_a_negative_amount_is_an_amount(buildium):
    requests = buildium(collection(3))
    assert (await server.get_endpoint("/v1/workorders", query={"amountfrom": -5.5}))["ok"] is True
    assert requests[0].url.params["amountfrom"] == "-5.5"
