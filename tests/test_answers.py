"""An answer that is partial, empty or filtered must say so.

Every test here pins a case where a read tool returned a wrong or incomplete
answer that looked complete. Offline, like test_units: Buildium is a fake.
"""

from __future__ import annotations

from datetime import date

import httpx
import pytest

from buildium_mcp import paths, runtime, server
from buildium_mcp.shaping import list_result, project
from buildium_mcp.spec import load_index


@pytest.fixture
def buildium(monkeypatch):
    """Install a fake Buildium; returns the list of requests it receives."""
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "x")
    monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "y")
    runtime.reset()

    def install(handler):
        requests: list[httpx.Request] = []

        def record(request):
            requests.append(request)
            return handler(request)

        runtime.get_runtime().client._client._transport = httpx.MockTransport(record)
        return requests

    yield install
    runtime.reset()


def collection(total, *, max_limit=1000, header=True):
    """A handler serving `total` records the way Buildium does."""
    def handler(request):
        limit = min(int(request.url.params.get("limit", 50)), max_limit)
        offset = int(request.url.params.get("offset", 0))
        rows = [{"Id": i} for i in range(offset, min(offset + limit, total))]
        return httpx.Response(
            200, json=rows, headers={"X-Total-Count": str(total)} if header else {})
    return handler


# -- buildium_get says when there is more -----------------------------------------


async def test_get_reports_that_a_list_continues(buildium):
    """50 of 240 leases came back with nothing to say there were more."""
    buildium(collection(240))
    result = await server.get_endpoint("/v1/leases")
    assert result["count"] == 50 and result["total_count"] == 240
    assert result["has_more"] is True and result["next_offset"] == 50


async def test_get_reports_the_last_page_as_the_last(buildium):
    buildium(collection(240))
    result = await server.get_endpoint("/v1/leases", query={"limit": 100, "offset": 200})
    assert result["count"] == 40
    assert result["has_more"] is False and result["next_offset"] is None


async def test_get_infers_more_when_buildium_sends_no_total(buildium):
    buildium(collection(240, header=False))
    result = await server.get_endpoint("/v1/leases")
    assert result["has_more"] is True and "total_count" not in result


async def test_get_of_a_single_record_has_no_paging_fields(buildium):
    buildium(lambda r: httpx.Response(200, json={"Id": 7}))
    result = await server.get_endpoint("/v1/leases/7")
    assert result == {"ok": True, "status": 200, "data": {"Id": 7}}


# -- the total Buildium sends is used ---------------------------------------------


async def test_list_tools_report_the_total(buildium):
    buildium(collection(240))
    result = await server.list_leases(limit=10)
    assert result["total_count"] == 240


async def test_a_full_last_page_is_not_reported_as_having_more(buildium):
    buildium(collection(50))
    result = await server.list_leases(limit=50)
    assert result["has_more"] is False and result["next_offset"] is None


async def test_paging_stops_at_the_total_without_an_extra_request(buildium):
    requests = buildium(collection(200, max_limit=100))
    result = await server.get_endpoint("/v1/leases", all_pages=True)
    assert result["count"] == 200 and result["complete"] is True
    assert len(requests) == 2


async def test_paging_survives_a_server_that_clamps_the_page_size(buildium):
    """A clamped page is short but not the last one."""
    buildium(collection(250, max_limit=20))
    result = await server.get_endpoint("/v1/leases", count_only=True)
    assert result["count"] == 250 and result["complete"] is True


async def test_paging_is_incomplete_when_pages_run_out_before_the_total(buildium):
    def handler(request):
        rows = [{"Id": 1}] if request.url.params["offset"] == "0" else []
        return httpx.Response(200, json=rows, headers={"X-Total-Count": "5"})

    buildium(handler)
    result = await server.get_endpoint("/v1/leases", all_pages=True)
    assert result["count"] == 1 and result["complete"] is False
    assert result["truncated_at"] == 1, "where it stopped, not the cap"

    result = await server.list_leases(all_pages=True)
    assert result["truncated_at"] == 1
    result = await server.list_leases(count_only=True)
    assert result["truncated_at"] == 1 and "5 records, but they ran out after 1" in result["truncation_note"]
    result = await server.lease_roster(lease_status="Active")
    assert result["truncated_at"] == 1 and "5 records, but they ran out after 1" in result["truncation_note"]


async def test_a_total_smaller_than_what_arrived_is_ignored(buildium):
    """Believing it would stop early and call the result complete."""
    def handler(request):
        response = collection(250, header=False)(request)
        response.headers["X-Total-Count"] = "0"
        return response

    buildium(handler)
    result = await server.get_endpoint("/v1/leases")
    assert result["has_more"] is True and "total_count" not in result


def test_the_total_is_omitted_when_fixtures_are_left_out():
    """It counts them, so beside a filtered count it would mislead."""
    rows = [{"Name": "ZZ-MCPTEST-a"}, {"Name": "Real"}]
    out = list_result(rows, 2, 0, fixture_prefix="ZZ-MCPTEST-",
                      exclude_fixtures=True, total=9)
    assert "total_count" not in out and out["next_offset"] == 2


def test_an_empty_page_inside_a_collection_does_not_contradict_itself():
    out = list_result([], limit=50, offset=100, total=240)
    assert out["next_offset"] is None and out["has_more"] is False
    assert "240" in out["truncation_note"]
    out = list_result([], limit=50, offset=0, total=240, exclude_fixtures=True)
    assert "240" in out["truncation_note"], "nothing else shows it"
    assert "truncation_note" not in list_result([], limit=50, offset=300, total=240)
    assert "truncation_note" not in list_result([], limit=50, offset=0, total=0)


def test_an_empty_page_never_points_back_at_itself():
    """limit=0 returned has_more with next_offset 0: an endless loop."""
    out = list_result([], limit=0, offset=0)
    assert out["has_more"] is False and out["next_offset"] is None
    assert list_result([], limit=0, offset=0, total=240)["next_offset"] is None


# -- something that is not a list is not an empty list ------------------------------


@pytest.mark.parametrize("flag", ["all_pages", "count_only"])
async def test_a_single_record_is_not_counted_as_zero(buildium, flag):
    buildium(lambda r: httpx.Response(200, json={"Id": 7}))
    result = await server.get_endpoint("/v1/leases/7", **{flag: True})
    assert result["ok"] is False
    assert "count" not in result and "single" in result["error"]


@pytest.mark.parametrize("flags", [{}, {"all_pages": True}, {"count_only": True}])
async def test_a_redirect_is_an_error_not_an_empty_answer(buildium, flags):
    buildium(lambda r: httpx.Response(302, headers={"Location": "/elsewhere"}))
    result = await server.get_endpoint("/v1/leases", **flags)
    assert result["ok"] is False and result["status"] == 302


# -- the roster -------------------------------------------------------------------


def _tenant(tid, *leases):
    return {"Id": tid, "FirstName": f"T{tid}", "LastName": "", "Email": None,
            "Leases": [{"Id": i, "PropertyId": p, "LeaseStatus": s} for i, p, s in leases]}


ROSTER = [
    _tenant(1, (50, 5, "Active"), (70, 7, "Past")),   # moved from property 7 to 5
    _tenant(2, (51, 5, "Active")),                    # fixed term over, never left
    _tenant(3, (52, 5, "Past")),
    _tenant(4, (71, 7, "Active")),
]


def _roster_handler(request):
    """Buildium's filters, including the one that caused the bug:
    leasetermstatuses=Active leaves out tenant 2, whose lease is active but
    whose fixed term has ended."""
    params = request.url.params
    rows = ROSTER
    if "propertyids" in params:
        rows = [t for t in rows
                if any(str(x["PropertyId"]) == params["propertyids"] for x in t["Leases"])]
    if params.get("leasetermstatuses") == "Active":
        rows = [t for t in rows if t["Id"] in (1, 4)]
    return httpx.Response(200, json=rows, headers={"X-Total-Count": str(len(rows))})


async def test_active_roster_keeps_tenants_whose_fixed_term_has_ended(buildium):
    buildium(_roster_handler)
    result = await server.lease_roster(lease_status="Active")
    assert [x["LeaseId"] for x in result["roster"]] == [50, 51, 71]
    assert result["lease_count"] == 3 and result["tenants_seen"] == 3


async def test_property_roster_leaves_out_the_tenants_other_properties(buildium):
    buildium(_roster_handler)
    result = await server.lease_roster(property_id=5)
    assert [x["LeaseId"] for x in result["roster"]] == [50, 51, 52]


async def test_roster_combines_property_and_status(buildium):
    buildium(_roster_handler)
    result = await server.lease_roster(property_id=7, lease_status="Past")
    assert [x["LeaseId"] for x in result["roster"]] == [70]
    assert result["tenants_seen"] == 1


def _roommates(lease_status):
    """Two people on lease 80; tenant 9 has moved out of it."""
    lease = {"Id": 80, "PropertyId": 5, "LeaseStatus": lease_status,
             "Tenants": [{"Id": 8, "Status": "Current"}, {"Id": 9, "Status": "MovedOut"}]}
    rows = [{"Id": i, "FirstName": f"T{i}", "Leases": [lease]} for i in (8, 9)]
    return lambda r: httpx.Response(200, json=rows)


@pytest.mark.parametrize("filters", [{}, {"lease_status": "Active"}, {"property_id": 5}])
async def test_a_roommate_who_moved_out_is_not_on_an_active_lease(buildium, filters):
    """A lease stays Active, and keeps naming everyone ever on it, when one of
    several tenants leaves."""
    buildium(_roommates("Active"))
    result = await server.lease_roster(**filters)
    assert [t["TenantId"] for t in result["roster"][0]["Tenants"]] == [8]
    assert result["multi_tenant_lease_count"] == 0
    assert result["moved_out_excluded"] == 1


async def test_moved_out_excluded_counts_only_the_lease_asked_about(buildium):
    here = {"Id": 80, "LeaseStatus": "Active",
            "Tenants": [{"Id": 8, "Status": "Current"}, {"Id": 9, "Status": "MovedOut"}]}
    elsewhere = {"Id": 81, "LeaseStatus": "Active", "Tenants": [{"Id": 8, "Status": "MovedOut"}]}
    rows = [{"Id": 8, "Leases": [here, elsewhere]}, {"Id": 9, "Leases": [here]}]
    buildium(lambda r: httpx.Response(
        200, json=rows if r.url.path.endswith("tenants") else {"Id": 80}))
    result = await server.lease_roster(lease_id=80)
    assert result["moved_out_excluded"] == 1 and result["tenants_seen"] == 1


async def test_a_past_lease_keeps_the_people_who_moved_out(buildium):
    """Everyone has moved out of a past lease; they are who was on it."""
    buildium(_roommates("Past"))
    result = await server.lease_roster(lease_status="Past")
    assert result["roster"][0]["TenantCount"] == 2
    assert "moved_out_excluded" not in result


async def test_the_roster_says_what_state_a_lease_is_in(buildium):
    """Unfiltered, a past lease looked just like a current one."""
    lease = {"Id": 61, "LeaseStatus": "Active", "Tenants": [
        {"Id": 1, "Status": "Current"}, {"Id": 2, "Status": "Future"}]}
    past = {"Id": 60, "LeaseStatus": "Past", "Tenants": [{"Id": 1, "Status": "MovedOut"}]}
    buildium(lambda r: httpx.Response(200, json=[
        {"Id": 1, "Leases": [lease, past]}, {"Id": 2, "Leases": [lease]}]))
    rows = {x["LeaseId"]: x for x in (await server.lease_roster())["roster"]}
    assert rows[60]["LeaseStatus"] == "Past" and rows[61]["LeaseStatus"] == "Active"
    assert [t["Status"] for t in rows[61]["Tenants"]] == ["Current", "Future"]
    assert [t["Status"] for t in rows[60]["Tenants"]] == ["MovedOut"]


async def test_a_fixture_beside_two_real_tenants_is_still_a_genuine_co_tenancy(buildium):
    lease = {"Id": 61, "LeaseStatus": "Active"}
    buildium(lambda r: httpx.Response(200, json=[
        {"Id": i, "FirstName": name, "Leases": [lease]}
        for i, name in enumerate(["Ann", "Bo", "ZZ-MCPTEST-c"])]))
    result = await server.lease_roster()
    assert result["multi_tenant_lease_count_excluding_fixtures"] == 1
    assert "0 of the 1 multi-tenant" in result["fixture_note"]


async def test_figures_agree_when_fixtures_are_excluded(buildium):
    def lease(status):
        return {"Id": 61, "LeaseStatus": "Active", "Tenants": [
            {"Id": i, "Status": status if i == 3 else "Current"} for i in (1, 2, 3)]}

    for status in ("Current", "MovedOut"):
        rows = [{"Id": i, "FirstName": "ZZ-MCPTEST-c" if i == 3 else "Ann", "Leases": [lease(status)]}
                for i in (1, 2, 3)]
        buildium(lambda r, rows=rows: httpx.Response(200, json=rows))
        shown = await server.lease_roster(lease_status="Active")
        hidden = await server.lease_roster(lease_status="Active", exclude_fixtures=True)
        assert hidden["tenants_seen"] == hidden["roster"][0]["TenantCount"] == 2
        assert shown.get("fixture_tenants") == hidden.get("fixture_tenants")


async def test_a_roster_that_stops_short_offers_no_offset(buildium, monkeypatch):
    monkeypatch.setattr(server, "MAX_SCAN_RECORDS", 100)
    buildium(collection(250))
    assert "next_offset" not in await server.lease_roster()


@pytest.mark.parametrize("arguments, tenants, words", [
    ({}, [], "no tenants"),
    ({"exclude_fixtures": True}, [{"Id": 1, "FirstName": "ZZ-MCPTEST-a", "Leases": [{"Id": 80}]}],
     "test"),
    ({"lease_status": "Active"}, [_tenant(1, (80, 5, "Past"))], "filters"),
    ({"lease_status": "Past"}, [], "no tenants"),
])
async def test_the_reason_a_lease_is_empty_is_the_real_one(buildium, arguments, tenants, words):
    buildium(lambda r: httpx.Response(200, json=(
        {"Id": 80, "LeaseStatus": "Past", "PropertyId": 5}
        if r.url.path == "/v1/leases/80" else tenants)))
    note = (await server.lease_roster(lease_id=80, **arguments))["roster_note"]
    assert words in note


@pytest.mark.parametrize("fixture_status, words", [
    ("Current", "test records"), ("MovedOut", "moved out")])
async def test_a_lease_left_by_everyone_real_says_so(buildium, fixture_status, words):
    lease = {"Id": 80, "LeaseStatus": "Active", "PropertyId": 5, "Tenants": [
        {"Id": 1, "Status": "MovedOut"}, {"Id": 2, "Status": fixture_status}]}
    rows = [{"Id": 1, "FirstName": "Ann", "Leases": [lease]},
            {"Id": 2, "FirstName": "ZZ-MCPTEST-b", "Leases": [lease]}]
    buildium(lambda r: httpx.Response(
        200, json=lease if r.url.path == "/v1/leases/80" else rows))
    result = await server.lease_roster(lease_id=80, exclude_fixtures=True)
    assert words in result["roster_note"]


@pytest.mark.parametrize("status", ["Current", "Future"])
async def test_a_lease_that_names_a_tenant_is_not_said_to_be_empty(buildium, status):
    lease = {"Id": 80, "LeaseStatus": "Active", "PropertyId": 5,
             "Tenants": [{"Id": 1, "Status": status}, {"Id": 2, "Status": "MovedOut"}]}
    buildium(lambda r: httpx.Response(
        200, json=lease if r.url.path == "/v1/leases/80" else []))
    note = (await server.lease_roster(lease_id=80))["roster_note"]
    assert "moved out" not in note and "buildium_get_lease" in note


async def test_a_total_the_records_contradict_is_not_reported(buildium):
    def handler(request):
        reply = collection(1500, header=False)(request)
        reply.headers["X-Total-Count"] = "0"
        return reply

    buildium(handler)
    assert "total_count" not in await server.list_leases(all_pages=True)


async def test_a_whole_number_written_as_a_decimal_is_a_whole_number(buildium):
    """Some JSON clients write 50 as 50.0."""
    requests = buildium(collection(240))
    result = await server.get_endpoint("/v1/leases", query={"limit": 100.0, "offset": 0.0})
    assert result["limit"] == 100 and requests[0].url.params["limit"] == "100"


async def test_a_comma_in_free_text_is_text(buildium):
    requests = buildium(collection(3))
    result = await server.get_endpoint("/v1/leases", query={"tenantname": "Smith,"})
    assert result["ok"] is True and requests[0].url.params["tenantname"] == "Smith,"


async def test_a_tenant_who_left_and_came_back_is_there(buildium):
    lease = {"Id": 61, "LeaseStatus": "Active", "Tenants": [
        {"Id": 1, "Status": "MovedOut"}, {"Id": 1, "Status": "Current"}]}
    buildium(lambda r: httpx.Response(200, json=[{"Id": 1, "Leases": [lease]}]))
    result = await server.lease_roster()
    assert result["roster"][0]["Tenants"][0]["Status"] == "Current"


async def test_a_missing_name_is_not_the_word_none(buildium):
    buildium(lambda r: httpx.Response(200, json=[
        {"Id": 1, "FirstName": None, "LastName": "Smith", "Leases": [{"Id": 2}]}]))
    assert (await server.lease_roster())["roster"][0]["Tenants"][0]["Name"] == "Smith"


async def test_an_empty_roster_for_one_lease_says_why(buildium):
    def handler(request):
        if request.url.path == "/v1/leases/80":
            return httpx.Response(200, json={
                "Id": 80, "UnitId": 1, "LeaseStatus": "Past", "PropertyId": 5})
        return httpx.Response(200, json=[_tenant(1, (80, 5, "Past"))])

    buildium(handler)
    result = await server.lease_roster(lease_id=80, lease_status="Active")
    assert result["lease_count"] == 0 and "Past" in result["roster_note"]


# -- a collection that changes while it is read --------------------------------------


@pytest.mark.parametrize("after", [2498, 2501])
async def test_a_change_during_a_scan_is_not_called_complete(buildium, after):
    def handler(request):
        total = 2500 if request.url.params["offset"] == "0" else after
        return collection(total)(request)

    buildium(handler)
    result = await server.list_leases(count_only=True)
    assert result["complete"] is False and result["truncated_at"] is None
    assert "while this was being read" in result["truncation_note"]
    assert "lower bound" not in result["truncation_note"]


async def test_a_total_that_stops_being_sent_is_remembered(buildium):
    def handler(request):
        offset = int(request.url.params["offset"])
        rows = [{"Id": i} for i in range({0: 1000, 1000: 10}.get(offset, 0))]
        return httpx.Response(
            200, json=rows, headers={} if offset else {"X-Total-Count": "1500"})

    buildium(handler)
    result = await server.list_leases(count_only=True)
    assert result["complete"] is False


async def test_a_tenant_read_twice_is_one_tenant(buildium):
    lease = {"Id": 61, "LeaseStatus": "Active"}
    row = {"Id": 1, "FirstName": "Ann", "Leases": [lease]}
    buildium(lambda r: httpx.Response(200, json=[row, row]))
    result = await server.lease_roster()
    assert result["multi_tenant_lease_count"] == 0 and result["tenants_seen"] == 1


# -- filters ---------------------------------------------------------------------------


@pytest.mark.parametrize("query, named", [
    ({"status": "Active"}, "status"), ({"leaseids": 5}, "leaseids"),
    ({"leasestatuses": "Expired"}, "Expired"),
    ({"leasestatuses": "Active,Expired"}, "Expired"),
    ({"leasestatuses": ["Active", "Expired"]}, "Expired"),
])
@pytest.mark.parametrize("flags", [{}, {"all_pages": True}, {"count_only": True}])
async def test_a_filter_buildium_would_ignore_is_refused(buildium, query, named, flags):
    """Buildium ignores a name it does not know and returns everything: 240
    leases for one lease ID."""
    requests = buildium(collection(240))
    result = await server.get_endpoint("/v1/leases", query=query, **flags)
    assert result["ok"] is False and requests == []
    assert named in result["error"] and "leasestatuses" in result["error"].lower()


async def test_a_filter_name_is_sent_in_the_case_buildium_reads(buildium):
    """LeaseStatuses=Active is ignored too, and returned all 240."""
    requests = buildium(collection(3))
    result = await server.get_endpoint(
        "/v1/leases", query={"LeaseStatuses": "active, past", "PropertyIds": [1, 2],
                             "leasetypes": ["fixed"]})
    assert result["ok"] is True
    params = requests[0].url.params
    assert params["leasestatuses"] == "Active,Past" and params["leasetypes"] == "Fixed"
    assert params.get_list("propertyids") == ["1", "2"]


@pytest.mark.parametrize("empty", [[], "", (), " ", "1,", ["1", ""], [None]])
async def test_an_empty_filter_is_not_no_filter(buildium, empty):
    """From a lookup that found nothing, [] was dropped and returned everything."""
    requests = buildium(collection(240))
    for name in ("propertyids", "leasestatuses"):
        result = await server.get_endpoint("/v1/leases", query={name: empty}, all_pages=True)
        assert result["ok"] is False and requests == [], name
        assert name in result["error"]


@pytest.mark.parametrize("query", [
    {"limit": 0}, {"limit": -1}, {"offset": -5}, {"limit": "lots"}, {"offset": 1.5}, {"limit": True},
])
async def test_a_page_that_cannot_exist_is_refused(buildium, query):
    requests = buildium(collection(240))
    result = await server.get_endpoint("/v1/leases", query=query)
    assert result["ok"] is False and requests == []


@pytest.mark.parametrize("name, value", [
    ("leasedateto", "soon"), ("leasedateto", "2026-02-30"), ("leasedateto", "01/31/2027"),
    ("leasedateto", 20270131), ("lastupdatedfrom", "yesterday"), ("propertyids", "Gold St"),
    ("lastupdatedfrom", "2026-06-01T00"), ("propertyids", 2**31), ("offset", 2**31),
    ("propertyids", "1,x"), ("propertyids", ["1", "x"]), ("propertyids", 1.5),
    ("propertyids", True),
])
async def test_a_value_buildium_cannot_read_is_refused(buildium, name, value):
    """leasedateto=soon came back with all 240 leases."""
    requests = buildium(collection(240))
    result = await server.get_endpoint("/v1/leases", query={name: value})
    assert result["ok"] is False and requests == []
    assert name in result["error"]


@pytest.mark.parametrize("path, query, sent", [
    ("/v1/leases", {"leasedateto": "2027-01-31"}, {"leasedateto": "2027-01-31"}),
    ("/v1/leases", {"lastupdatedfrom": "2026-01-31T00:00:00Z"},
     {"lastupdatedfrom": "2026-01-31T00:00:00Z"}),
    ("/v1/leases", {"lastupdatedfrom": "2026-01-31"}, {"lastupdatedfrom": "2026-01-31"}),
    *[("/v1/leases", {"lastupdatedfrom": t}, {"lastupdatedfrom": t}) for t in (
        "2026-06-01T00:00Z", "2026-06-01 00:00:00", "2026-06-01T00:00:00.000Z",
        "2026-06-01T00:00:00-09:00", "2026-06-01T00:00:00+0000")],
    ("/v1/leases", {"propertyids": 2**31 - 1}, {"propertyids": "2147483647"}),
    ("/v1/leases", {"propertyids": "1, 2"}, {"propertyids": "1,2"}),
    ("/v1/leases", {"propertyids": 7.0}, {"propertyids": "7"}),
    ("/v1/leases", {"unitnumber": "12, rear"}, {"unitnumber": "12, rear"}),
    ("/v1/workorders", {"isbilled": True}, {"isbilled": "true"}),
    ("/v1/workorders", {"isbilled": "False"}, {"isbilled": "false"}),
    ("/v1/workorders", {"amountfrom": 10.5}, {"amountfrom": "10.5"}),
])
async def test_ordinary_values_are_sent(buildium, path, query, sent):
    requests = buildium(collection(3))
    result = await server.get_endpoint(path, query=query)
    assert result["ok"] is True, result
    assert {k: requests[0].url.params[k] for k in sent} == sent


@pytest.mark.parametrize("value", ["Paid,Unpaid", ["Paid", "Unpaid"]])
async def test_a_filter_that_takes_one_value_is_given_one(buildium, value):
    requests = buildium(collection(3))
    result = await server.get_endpoint("/v1/bills", query={"paidstatus": value})
    assert result["ok"] is False and requests == [] and "one value" in result["error"]
    result = await server.get_endpoint("/v1/bills", query={"paidstatus": ["Unpaid"]})
    assert result["ok"] is True and requests[0].url.params["paidstatus"] == "Unpaid"


# -- filters that do not mean what they look like -----------------------------------------


async def test_lease_dates_are_explained_where_they_mislead(buildium):
    """Read as a range, they answered "leases ending in 60 days" with none, of 3."""
    buildium(collection(0))
    both = {"leasedatefrom": "2026-12-24", "leasedateto": "2027-02-22"}
    for flags in ({}, {"all_pages": True}, {"count_only": True}):
        result = await server.get_endpoint("/v1/leases", query=both, **flags)
        assert "START" in result["query_note"]
        assert {"LeaseToDate", "LeaseFromDate"} <= set(result["query_note"].split())
    result = await server.get_endpoint("/v1/leases", query={"leasedateto": "2027-02-22"})
    assert "query_note" not in result


async def test_a_bills_answer_says_what_it_leaves_out(buildium):
    """"A vendor's bills last year" was missing the ones not paid yet."""
    buildium(collection(2))
    paid = {"frompaiddate": "2025-01-01", "topaiddate": "2025-12-31"}
    result = await server.get_endpoint("/v1/bills", query={**paid, "vendorid": 5})
    assert "paidstatus=Unpaid" in result["query_note"]
    result = await server.get_endpoint("/v1/bills", query={"paidstatus": "Unpaid"})
    assert "query_note" not in result


async def test_one_filter_given_twice_is_refused(buildium):
    requests = buildium(collection(3))
    result = await server.get_endpoint(
        "/v1/leases", query={"propertyids": 1, "PropertyIds": 2})
    assert result["ok"] is False and requests == []


async def test_a_filter_left_empty_is_not_sent(buildium):
    requests = buildium(collection(3))
    assert (await server.get_endpoint("/v1/leases", query={"propertyids": None}))["ok"] is True
    assert "propertyids" not in requests[0].url.params


# -- paging arguments -------------------------------------------------------------------


@pytest.mark.parametrize("call", [
    lambda: server.list_leases(offset=1000, all_pages=True),
    lambda: server.get_endpoint("/v1/leases", query={"offset": 1000}, all_pages=True),
])
async def test_all_pages_carries_on_from_an_offset(buildium, call):
    """The obvious next step after truncated_at: 1000 returned the same
    thousand records again."""
    buildium(collection(2300))
    result = await call()
    assert result["data"][0]["Id"] == 1000 and result["count"] == 1000
    assert result["offset"] == 1000 and result["next_offset"] == 2000


async def test_paging_on_works_where_only_a_total_is_declared(buildium):
    """This endpoint's spec has a total and no offset; next_offset looped."""
    buildium(collection(2300))
    seen, offset = [], 0
    for _ in range(4):
        page = await server.get_endpoint("/v1/tasks/rentalownerrequests",
                                         query={"offset": offset}, all_pages=True)
        seen += [r["Id"] for r in page["data"]]
        offset = page.get("next_offset")
        if offset is None:
            break
    assert seen == list(range(2300))


async def test_an_offset_an_endpoint_ignores_is_not_reported(buildium):
    buildium(lambda r: httpx.Response(200, json=[{"Id": 1}]))
    result = await server.get_endpoint("/v1/creditcardaccounts", query={"offset": 5}, all_pages=True)
    assert result["count"] == 1 and "offset" not in result


async def test_a_total_that_is_too_high_does_not_loop(buildium):
    def handler(request):
        reply = collection(200)(request)
        reply.headers["X-Total-Count"] = "240"
        return reply

    buildium(handler)
    result = await server.list_leases(offset=200, all_pages=True)
    assert result["complete"] is False and "next_offset" not in result


async def test_all_pages_reports_the_total(buildium):
    """Across chained calls, a total that moved is the only sign of a change."""
    buildium(collection(2300))
    assert (await server.list_leases(all_pages=True))["total_count"] == 2300
    assert "total_count" not in await server.list_leases(all_pages=True, exclude_fixtures=True)


async def test_a_stop_and_a_change_together_give_advice_that_works(buildium, monkeypatch):
    monkeypatch.setattr(server, "MAX_SCAN_RECORDS", 2000)
    buildium(lambda r: collection(
        2500 if r.url.params["offset"] == "0" else 2600)(r))
    note = (await server.list_leases(count_only=True))["truncation_note"]
    assert "Narrow the query" in note and "Run it again" not in note
    assert "lower bound" not in note, "an insert can make it too high"


async def test_count_only_counts_everything_whatever_the_offset(buildium):
    buildium(collection(300))
    assert (await server.list_leases(offset=100, count_only=True))["count"] == 300


@pytest.mark.parametrize("flags", [{}, {"all_pages": True}, {"count_only": True}])
async def test_an_endpoint_that_does_not_page_is_read_once(buildium, flags):
    """It ignores offset and sends no total. A full page of 50, or of 1000 when
    following pages, read as the first of an endless list."""
    size = 1000 if flags else 50
    rows = [{"Id": i} for i in range(size)]
    requests = buildium(lambda r: httpx.Response(200, json=rows))
    result = await server.get_endpoint("/v1/creditcardaccounts", **flags)
    assert result["count"] == size and len(requests) == 1
    assert result.get("complete", True) is True and not result.get("has_more")


async def test_a_list_tool_treats_an_empty_reply_as_an_empty_list(buildium):
    buildium(lambda r: httpx.Response(204))
    result = await server.list_leases()
    assert result["count"] == 0 and result["data"] == []


async def test_a_list_tool_given_something_else_says_so(buildium):
    buildium(lambda r: httpx.Response(200, text="<html>maintenance</html>"))
    assert (await server.list_leases())["ok"] is False


async def test_limits_are_bounded_in_the_schema():
    for tool in await server.mcp.list_tools():
        limit = tool.parameters.get("properties", {}).get("limit")
        assert limit is None or limit["minimum"] == 1, tool.name
        offset = tool.parameters.get("properties", {}).get("offset")
        assert offset is None or (offset["minimum"], offset["maximum"]) == (0, 2**31 - 1), tool.name


def test_search_refuses_a_method_that_does_not_exist():
    assert server.search_endpoints("leases", method="fetch")["ok"] is False


# -- lease_status ------------------------------------------------------------------


@pytest.mark.parametrize("tool", [server.list_leases, server.lease_roster])
async def test_an_unknown_lease_status_is_refused(buildium, tool):
    """Buildium answers leasestatuses=Expired with an empty list, not an error."""
    requests = buildium(collection(3))
    result = await tool(lease_status="Expired")
    assert result["ok"] is False and requests == []
    assert "Active, Past, Future" in result["error"] and "LeaseToDate" in result["error"]


async def test_a_refused_status_has_a_readable_type(buildium):
    buildium(collection(1))
    assert (await server.list_leases(lease_status="x"))["type"] == "InvalidArgument"


async def test_lease_status_takes_several_values_in_any_case(buildium):
    requests = buildium(collection(3))
    await server.list_leases(lease_status="active, Future")
    assert requests[0].url.params["leasestatuses"] == "Active,Future"

    buildium(_roster_handler)
    result = await server.lease_roster(lease_status="active,past")
    assert result["lease_count"] == 5


async def test_no_tool_offers_the_expired_status():
    for tool in await server.mcp.list_tools():
        described = tool.parameters.get("properties", {}).get("lease_status", {})
        assert "Expired" not in described.get("description", ""), tool.name


# -- fixtures ---------------------------------------------------------------------


async def test_the_fixture_note_only_offers_what_the_tool_has(buildium):
    """buildium_get has no exclude_fixtures, and was told to pass it."""
    rows = [{"Name": "ZZ-MCPTEST-a"}, {"Name": "Real"}]
    buildium(lambda r: httpx.Response(200, json=rows))
    note = (await server.get_endpoint("/v1/vendors", count_only=True))["fixture_note"]
    assert "exclude_fixtures" not in note and "1 of these 2" in note
    note = (await server.list_rentals(count_only=True))["fixture_note"]
    assert "exclude_fixtures=true" in note


# -- fields -----------------------------------------------------------------------


LEASE = {"Id": 1, "AccountDetails": {"Rent": 900, "SecurityDeposit": 500},
         "Tenants": [{"Id": 4, "Status": "Current"}, {"Id": 5, "Status": "Past"}]}


def test_project_reaches_into_nested_fields():
    assert project([LEASE], ["Id", "AccountDetails.Rent", "Tenants.Id"]) == [
        {"Id": 1, "AccountDetails": {"Rent": 900}, "Tenants": [{"Id": 4}, {"Id": 5}]}]


def test_project_prefers_the_whole_field_over_a_part_of_it():
    for fields in (["AccountDetails", "AccountDetails.Rent"],
                   ["AccountDetails.Rent", "AccountDetails"]):
        assert project(LEASE, fields) == {"AccountDetails": LEASE["AccountDetails"]}


def test_project_keeps_a_null_parent():
    assert project({"Id": 1, "AccountDetails": None}, ["AccountDetails.Rent"]) == {
        "AccountDetails": None}


@pytest.mark.parametrize("call", [
    lambda f: server.list_leases(fields=f),
    lambda f: server.list_leases(fields=f, all_pages=True),
    lambda f: server.get_endpoint("/v1/leases", fields=f),
    lambda f: server.get_endpoint("/v1/leases", fields=f, all_pages=True),
])
async def test_fields_that_match_nothing_are_reported(buildium, call):
    buildium(lambda r: httpx.Response(200, json=[LEASE], headers={"X-Total-Count": "1"}))
    result = await call(["Id", "Rent", "AccountDetails.Rnet"])
    assert result["data"] == [{"Id": 1, "AccountDetails": {}}]
    assert result["fields_not_found"] == ["Rent", "AccountDetails.Rnet"]


async def test_fields_not_found_covers_single_records(buildium):
    buildium(lambda r: httpx.Response(200, json=LEASE))
    result = await server.get_lease(1, fields=["Rent"])
    assert result["data"] == {} and result["fields_not_found"] == ["Rent"]


async def test_fields_that_exist_are_not_reported(buildium):
    """A field only some records carry, or below a null, does exist."""
    rows = [LEASE, {"Id": 2, "AccountDetails": None}]
    buildium(lambda r: httpx.Response(200, json=rows))
    result = await server.list_leases(fields=["Id", "Tenants.Status", "AccountDetails.Rent"])
    assert "fields_not_found" not in result

    buildium(lambda r: httpx.Response(200, json=[]))
    assert "fields_not_found" not in await server.list_leases(fields=["Id"])


async def test_a_null_beside_a_misspelling_does_not_hide_it(buildium):
    rows = [{"AccountDetails": {"Rent": 9}}, {"AccountDetails": None}]
    buildium(lambda r: httpx.Response(200, json=rows))
    result = await server.list_leases(fields=["AccountDetails.Rnet"])
    assert result["fields_not_found"] == ["AccountDetails.Rnet"]


# -- retired endpoints -------------------------------------------------------------


@pytest.fixture(scope="module")
def appliances():
    return load_index(paths.packaged_spec_path()).get("get", "/v1/rentals/appliances")


def test_a_retired_endpoint_is_not_called_live(appliances):
    notice = appliances.deprecation_notice(today=date(2026, 10, 19))
    assert "still" not in notice and "Do not abandon" not in notice
    assert "410 Gone" in notice and "2026-10-19" in notice
    assert "/v1/inventoryassets" in notice


def test_an_endpoint_not_yet_retired_is_still_called_live(appliances):
    assert "still live" in appliances.deprecation_notice(today=date(2026, 10, 18))
