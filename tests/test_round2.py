"""Behaviour the second mutation run could change without a test noticing."""

from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
from test_adversarial import P, start  # noqa: F401 (fixture)
from test_answers import buildium, collection  # noqa: F401 (fixture)
from test_hardening import files, index  # noqa: F401 (fixtures)

from buildium_mcp import config as cfg
from buildium_mcp import paths, runtime, server

# -- paging ----------------------------------------------------------------------------


async def test_a_total_too_small_does_not_stop_a_scan_after_a_page(buildium):
    """Pages hold 1000, so this needs more than that to reach a second one."""
    def handler(request):
        response = collection(2500, header=False)(request)
        response.headers["X-Total-Count"] = "0"
        return response

    buildium(handler)
    result = await server.list_leases(count_only=True)
    assert result["count"] == 2500


async def test_truncated_at_counts_from_the_start_of_the_collection(buildium):
    buildium(collection(2300))
    result = await server.list_leases(offset=1000, all_pages=True)
    assert result["truncated_at"] == 2000


async def test_a_partial_count_offers_no_next_page(buildium):
    buildium(lambda r: httpx.Response(
        200, json=[{"Id": 1}] if r.url.params["offset"] == "0" else [],
        headers={"X-Total-Count": "5"}))
    result = await server.list_leases(count_only=True)
    assert result["complete"] is False and "next_offset" not in result


async def test_an_endpoint_without_offset_ignores_one_it_is_given(buildium):
    requests = buildium(lambda r: httpx.Response(200, json=[{"Id": 1}]))
    result = await server.get_endpoint(
        "/v1/creditcardaccounts", query={"limit": 10, "offset": 1000}, all_pages=True)
    assert result["count"] == 1 and "offset" not in result


@pytest.mark.parametrize("total, more", [(None, False), (240, True)])
async def test_a_full_page_from_an_endpoint_without_offset(buildium, total, more):
    """Fifty rows and no total is all there is; a total says otherwise."""
    headers = {"X-Total-Count": str(total)} if total else {}
    buildium(lambda r: httpx.Response(200, json=[{"Id": i} for i in range(50)], headers=headers))
    assert (await server.get_endpoint("/v1/creditcardaccounts"))["has_more"] is more


async def test_fixtures_excluded_is_false_where_the_tool_cannot_exclude(buildium):
    buildium(lambda r: httpx.Response(200, json=[{"Name": f"{P}a"}]))
    result = await server.get_endpoint("/v1/vendors", count_only=True)
    assert result["fixtures_excluded"] is False


# -- query parameters -------------------------------------------------------------------


@pytest.mark.parametrize("query", [
    {"leasestatuses": "Active,Past"}, {"leasestatuses": "Active, past"},
    {"leasestatuses": ["Active", "Past"]}, {"leasestatuses": None},
])
async def test_listed_values_are_accepted_however_they_are_given(buildium, query):
    buildium(collection(3))
    assert (await server.get_endpoint("/v1/leases", query=query))["ok"] is True


async def test_a_refused_value_comes_with_the_ones_that_work(buildium):
    buildium(collection(3))
    result = await server.get_endpoint("/v1/leases", query={"leasestatuses": "Expired"})
    assert "Active" in result["error"] and "Future" in result["error"]


async def test_a_single_valued_filter_is_checked_too(buildium):
    requests = buildium(collection(3))
    result = await server.get_endpoint("/v1/rentals", query={"status": "Current"})
    assert result["ok"] is False and requests == []


async def test_a_path_parameter_is_not_a_filter(buildium):
    requests = buildium(collection(3))
    result = await server.get_endpoint("/v1/leases/5/transactions", query={"leaseId": 6})
    assert result["ok"] is False and requests == []


# -- the roster -------------------------------------------------------------------------


async def test_the_roster_leaves_out_fixtures_when_asked(buildium):
    lease = {"Id": 61, "LeaseStatus": "Active"}
    rows = [{"Id": 1, "FirstName": "Ann", "Leases": [lease]},
            {"Id": 2, "FirstName": f"{P}b", "Leases": [lease]}]
    buildium(lambda r: httpx.Response(200, json=[*rows, rows[1]]))   # one arrives twice
    result = await server.lease_roster(exclude_fixtures=True)
    assert [t["TenantId"] for t in result["roster"][0]["Tenants"]] == [1]
    assert result["multi_tenant_lease_count"] == 0
    assert result["fixture_tenants"] == 1 and result["fixtures_excluded"] is True

    result = await server.lease_roster()
    assert result["roster"][0]["TenantCount"] == 2 and result["fixture_tenants"] == 1


async def test_a_tenant_whose_status_is_not_given_has_none(buildium):
    buildium(lambda r: httpx.Response(200, json=[
        {"Id": 1, "FirstName": "Ann", "Leases": [{"Id": 61, "LeaseStatus": "Active"}]}]))
    result = await server.lease_roster()
    assert "Status" not in result["roster"][0]["Tenants"][0]


async def test_the_roster_survives_fields_of_the_wrong_kind(buildium):
    buildium(lambda r: httpx.Response(200, json=[
        {"Id": 1, "Leases": 5}, {"Id": 2, "Leases": [{"Id": 61, "Tenants": 5}]}]))
    result = await server.lease_roster()
    assert result["ok"] is True and result["lease_count"] == 1


async def test_only_an_empty_roster_is_explained(buildium):
    def handler(request):
        lease = {"Id": 80, "UnitId": 1, "LeaseStatus": "Active", "PropertyId": 5}
        return httpx.Response(200, json=[{"Id": 1, "Leases": [lease]}]
                              if request.url.path.endswith("tenants") else lease)

    buildium(handler)
    assert "roster_note" not in await server.lease_roster(lease_id=80)


async def test_a_lease_that_arrives_empty_does_not_break_the_roster(buildium):
    buildium(lambda r: httpx.Response(200, json=[]) if r.url.path.endswith("tenants")
             else httpx.Response(200))
    assert (await server.lease_roster(lease_id=80))["ok"] is True


# -- what leaves the process ------------------------------------------------------------


async def test_the_shortest_real_credential_is_scrubbed(start):
    def fail(request):
        raise httpx.ConnectError("quoting EIGHT888", request=request)

    start(production=False, reply=fail, BUILDIUM_CLIENT_SECRET="EIGHT888")
    assert "EIGHT888" not in (await server.get_endpoint("/v1/rentals"))["error"]


def test_a_password_in_a_url_that_is_not_https_is_not_repeated(monkeypatch):
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "x")
    monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "y")
    monkeypatch.setenv("BUILDIUM_BASE_URL", "http://me:hunter2@api.buildium.com")
    with pytest.raises(cfg.ConfigError) as caught:
        cfg.load_config()
    assert "hunter2" not in str(caught.value)


def test_a_missing_credential_is_named_and_the_other_is_not_shown(monkeypatch):
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "my-client-id")
    with pytest.raises(cfg.ConfigError) as caught:
        cfg.load_config()
    assert "id is set, secret is missing" in str(caught.value)
    assert "my-client-id" not in str(caught.value)


async def test_a_storage_error_names_the_code_the_host_gave(files):
    files(lambda r: httpx.Response(403, text="<Error><Code>AccessDenied</Code></Error>"))
    assert "AccessDenied" in (await files.run("upload"))["error"]


async def test_an_unexpected_failure_keeps_credentials_out(start, monkeypatch):
    start(production=False, reply=lambda r: httpx.Response(200, json=[]),
          BUILDIUM_CLIENT_SECRET="SECRETVALUE1")

    def boom(*a, **k):
        raise KeyError("SECRETVALUE1")

    monkeypatch.setattr(server, "_list_result", boom)
    result = await server.list_rentals()
    assert result["type"] == "KeyError" and "SECRETVALUE1" not in result["error"]


def test_a_failure_before_there_is_a_configuration_is_a_result(monkeypatch):
    def boom():
        raise KeyError("bug")

    monkeypatch.setattr(server, "get_index", boom)
    assert server.list_tags()["type"] == "KeyError"


async def test_a_failed_tool_says_to_check_only_if_it_may_have_written(start, monkeypatch, tmp_path):
    start(production=False)

    def boom(*a, **k):
        raise KeyError("bug")

    monkeypatch.setattr(runtime.get_runtime().index, "resolve_path", boom)
    source = tmp_path / "in.txt"
    source.write_text("x")
    for result, writes in (
        (await server.call_endpoint("POST", "/v1/vendors", body={}), True),
        (await server.upload_file(str(source), f"{P}x", 1), True),
        (await server.get_endpoint("/v1/vendors"), False),
    ):
        assert ("check whether it happened" in result["error"]) is writes


# -- replies that are not ordinary JSON ---------------------------------------------------


@pytest.mark.parametrize("raw", [b'{"Id": 9, "Note": "\\uD800"}', b"[" * 200_000])
async def test_a_create_whose_reply_cannot_be_read_still_succeeded(start, raw):
    from fastmcp import Client

    start(production=False, reply=lambda r: httpx.Response(201, content=raw))
    async with Client(server.mcp) as client:
        result = await client.call_tool("buildium_call_endpoint", {
            "method": "POST", "path": "/v1/vendors/categories", "body": {"Name": f"{P}x"}})
    assert result.data["ok"] is True


async def test_an_error_page_keeps_its_status(start):
    start(production=False, reply=lambda r: httpx.Response(501, text="<html>down</html>"))
    assert (await server.get_endpoint("/v1/rentals"))["status"] == 501


# -- the guard ---------------------------------------------------------------------------


async def test_the_sandbox_may_send_messages(start):
    sent = start(production=False)
    await server.call_endpoint("POST", "/v1/communications/emails", body={"Subject": f"{P}x"})
    assert len(sent) == 1


async def test_a_patch_cannot_rename_our_record_either(start):
    sent = start()
    runtime.get_runtime().tracker.record("/v1/customfields/groups", 9, {"Name": f"{P}x"})
    result = await server.call_endpoint(
        "PATCH", "/v1/customfields/groups/9", body={"Name": "Real"})
    assert result["ok"] is False and "must start with" in result["error"] and sent == []


async def test_health_reports_the_write_mode_in_force(start, monkeypatch):
    start()
    monkeypatch.setenv("BUILDIUM_WRITE_MODE", "open")
    assert server.health()["write_mode"] == "fixtures"


def test_env_files_are_read_once(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("")
    monkeypatch.setattr(paths, "env_file_candidates", lambda: [env])
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "x")
    monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "y")
    reads = []
    monkeypatch.setattr(cfg, "import_env_file", lambda path, environ: reads.append(path))
    runtime.reset()
    assert server.health()["ok"] is True and server.health()["ok"] is True
    assert reads == [env]


def test_health_without_a_base_url_says_none(monkeypatch):
    monkeypatch.delenv("BUILDIUM_BASE_URL", raising=False)
    health = server.health()
    assert health["ok"] is False and health["base_url"] is None


# -- files -------------------------------------------------------------------------------


async def test_more_spellings_of_this_servers_own_files_are_refused(start, tmp_path):
    state, config, logs = tmp_path / "state", tmp_path / "config", tmp_path / "logs"
    for folder in (state, config / "nested", logs):
        folder.mkdir(parents=True)
    start(production=False, BUILDIUM_STATE_DIR=str(state), BUILDIUM_CONFIG_DIR=str(config),
          BUILDIUM_ARTIFACT_LOG=str(logs / "created.txt"))
    (logs / "created.txt").write_text("x")
    (config / "nested" / "notes.txt").write_text("x")
    (config / "keys.txt").write_text("x")
    os.link(config / "keys.txt", tmp_path / "innocent.txt")
    for path in (logs / "created.txt", config / "nested" / "notes.txt", tmp_path / "innocent.txt"):
        result = await server.upload_file(str(path), f"{P}x", 1)
        assert "Refusing" in result["error"], path


@pytest.fixture
def downloads(start, monkeypatch, tmp_path):
    folder = tmp_path / "dl"
    folder.mkdir()
    monkeypatch.setenv("BUILDIUM_DOWNLOAD_DIR", str(folder))
    return folder, start(production=False, reply=lambda r: httpx.Response(500))


@pytest.mark.parametrize("save_to, says", [
    ("taken.txt", "overwrite=true"), ("taken.txt/deep/inside", "Cannot save to"),
    ("~nosuchuser/x", "Cannot save to"), ("a\x00b", "Cannot save to"),
])
async def test_a_save_location_is_refused_with_the_reason_and_no_request(downloads, save_to, says):
    folder, sent = downloads
    (folder / "taken.txt").write_text("x")
    result = await server.download_file(5, save_to=save_to)
    assert result["ok"] is False and says in result["error"] and sent == []


async def test_a_file_at_the_default_name_without_its_ending_is_no_obstacle(
        files, monkeypatch, tmp_path):
    files(lambda r: httpx.Response(200, content=b"x", headers={"content-type": "text/plain"}))
    (tmp_path / "dl").mkdir()
    (tmp_path / "dl" / "buildium-file-5").write_text("old")
    result = await files.run("download")
    assert result["ok"] is True and Path(result["saved_to"]).name == "buildium-file-5.txt"


# -- search ------------------------------------------------------------------------------


def test_search_takes_a_method_in_any_case():
    assert server.search_endpoints("leases", method="GET")["count"] > 0


def test_documents_are_files(index):
    assert index.search("documents")[0].path == "/v1/files"


def test_a_word_that_only_names_a_field_weighs_least(index):
    """Any endpoint with a DueDate came before the ones about balances."""
    found = [ep.path for ep in index.search("balance due", limit=2)]
    assert "/v1/leases/outstandingbalances" in found and "/v1/glaccounts/balances" in found
