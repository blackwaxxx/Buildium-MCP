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
    requests = buildium(collection(200))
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
    assert result["truncated_at"] == 1 and "after 1 records" in result["truncation_note"]
    result = await server.lease_roster(lease_status="Active")
    assert result["truncated_at"] == 1 and "after 1 tenants" in result["truncation_note"]


async def test_a_total_smaller_than_what_arrived_is_ignored(buildium):
    """Believing it would stop early and call the result complete."""
    def handler(request):
        response = collection(250, header=False)(request)
        response.headers["X-Total-Count"] = "0"
        return response

    buildium(handler)
    result = await server.get_endpoint("/v1/leases", all_pages=True)
    assert result["count"] == 250 and result["complete"] is True
    result = await server.get_endpoint("/v1/leases")
    assert result["has_more"] is True and "total_count" not in result


def test_the_total_is_omitted_when_fixtures_are_left_out():
    """It counts them, so beside a filtered count it would mislead."""
    rows = [{"Name": "ZZ-MCPTEST-a"}, {"Name": "Real"}]
    out = list_result(rows, 2, 0, fixture_prefix="ZZ-MCPTEST-",
                      exclude_fixtures=True, total=9)
    assert "total_count" not in out and out["next_offset"] == 2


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
    assert result["moved_out_excluded"] == 1 and result["tenants_seen"] == 2


async def test_a_past_lease_keeps_the_people_who_moved_out(buildium):
    """Everyone has moved out of a past lease; they are who was on it."""
    buildium(_roommates("Past"))
    result = await server.lease_roster(lease_status="Past")
    assert result["roster"][0]["TenantCount"] == 2
    assert "moved_out_excluded" not in result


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
