"""Holes found by an adversarial review, each pinned by the input that worked."""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path

import httpx
import pytest

from buildium_mcp import client as client_mod
from buildium_mcp import config as cfg
from buildium_mcp import paths, runtime, server
from buildium_mcp.client import BuildiumClient, ReadOnlyViolation
from buildium_mcp.spec import load_index

P = "ZZ-MCPTEST-"


@pytest.fixture
def start(monkeypatch):
    """start(production=..., **env) -> the list of requests a fake Buildium gets."""
    def run(*, production=True, reply=None, **env):
        monkeypatch.setenv("BUILDIUM_CLIENT_ID", "x")
        monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "y")
        if production:
            monkeypatch.setenv("BUILDIUM_DEPLOYMENT_MODE", "production-write")
            monkeypatch.setenv("BUILDIUM_BASE_URL", "https://api.buildium.com")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        runtime.reset()
        sent: list[httpx.Request] = []

        def handler(request):
            sent.append(request)
            return reply(request) if reply else httpx.Response(201, json={"Id": 9})

        rt = runtime.get_runtime()
        rt.client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url=rt.config.base_url)
        return sent
    return run


# -- the body may only hold fields the endpoint has ------------------------------------

LEASE = {"UnitId": 5, "TenantIds": [77]}


@pytest.mark.parametrize("path, body", [
    ("/v1/leases", {**LEASE, "Tenants[0]": {"FirstName": f"{P}x"}}),
    ("/v1/leases", {**LEASE, "Tenants[]": {"FirstName": f"{P}x"}}),
    ("/v1/leases", {**LEASE, "Cosigners[12]": {"FirstName": f"{P}x"}}),
    ("/v1/leases", {**LEASE, "Tenants": [{"FirstName": f"{P}x", "firstname": None}]}),
    ("/v1/leases", {"Tenants": [{"FirstName": f"{P}x"}], "tenants": []}),
    ("/v1/leases", {"Tenants": [{"FirstName": f"{P}x"}, {"FirstName": 123, "LastName": "Real"}]}),
    ("/v1/leases", {"Tenants": [{"FirstName": f"{P}x"}, {"FirstName": "", "LastName": "Real"}]}),
    ("/v1/workorders", {"Tas\u212a": {"Title": f"{P}x"}}),
    ("/v1/workorders", {"TaskId": 5, "Task": {"Title": f"{P}x"}}),
    ("/v1/associations/ownershipaccounts",
     {"AssociationId": 1, "AssociationOwners[0]": {"FirstName": f"{P}x"}}),
    ("/v1/vendors/categories", [{"Name": f"{P}x"}]),
])
async def test_a_create_that_is_not_identifiable_is_refused(start, path, body):
    sent = start()
    result = await server.call_endpoint("POST", path, body=body)
    assert result["ok"] is False and sent == [], body


async def test_the_refusal_names_the_field_that_does_not_exist(start):
    start()
    result = await server.call_endpoint(
        "POST", "/v1/vendors/categories", body={"Name": f"{P}x", "Colour": "red"})
    assert "Colour" in result["error"]


@pytest.mark.parametrize("path, body", [
    ("/v1/leases", {**LEASE, "Tenants": [{"FirstName": f"{P}x", "LastName": "y", "Email": None}],
                    "Rent": {"Cycle": "Monthly", "Charges": [{"Amount": 1, "GlAccountId": 3}]}}),
    ("/v1/workorders", {"Title": f"{P}x", "TaskId": 5}),
    ("/v1/vendors", {"FirstName": f"{P}x", "Address": {"City": "Springfield"}}),
])
async def test_ordinary_prefixed_creates_still_go_through(start, path, body):
    sent = start()
    result = await server.call_endpoint("POST", path, body=body)
    assert result["ok"] is True, result
    assert len(sent) == 1


async def test_the_sandbox_does_not_police_fields(start):
    sent = start(production=False)
    await server.call_endpoint("POST", "/v1/vendors/categories",
                               body={"Name": f"{P}x", "New": 1})
    assert len(sent) == 1


@pytest.mark.parametrize("path", ["/v1/communications/emails", "/v1/communications/announcements"])
async def test_fixtures_mode_sends_no_messages_from_a_live_account(start, path):
    """A prefix makes a record removable. It does not unsend an email."""
    sent = start()
    result = await server.call_endpoint("POST", path, body={"Subject": f"{P}x"})
    assert result["ok"] is False and sent == []
    assert "people" in result["error"]


REACHING = [
    ("/v1/leases", {**LEASE, "Tenants": [{"FirstName": f"{P}x"}]}, "SendWelcomeEmail"),
    ("/v1/applicants", {"FirstName": f"{P}x"}, "SendRentalApplicationEmail"),
    ("/v1/associations/owners", {"FirstName": f"{P}x"}, "SendWelcomeEmail"),
    ("/v1/tasks/residentrequests", {"Title": f"{P}x"}, "ShareWithRentalOwners"),
    ("/v1/associations/ownershipaccounts", {"AssociationOwners": [{"FirstName": f"{P}x"}]},
     "ReplaceExistingOwnershipAccount"),
]


@pytest.mark.parametrize("path, body, switch", REACHING)
async def test_a_test_record_does_not_reach_anyone(start, path, body, switch):
    """A new lease can email its tenants, and a new ownership account replace a
    live one. Off is fine: SendWelcomeEmail is required on a lease."""
    sent = start()
    for on in (True, "true", 1):
        result = await server.call_endpoint("POST", path, body={**body, switch: on})
        assert result["ok"] is False and switch in result["error"] and sent == []
    result = await server.call_endpoint("POST", path, body={**body, switch: False})
    assert result["ok"] is True, result


def test_every_field_that_reaches_someone_is_covered(index):
    """A new spec may add one under a name the rule does not know."""
    from buildium_mcp.guards import REACHES_OUT

    found = set()
    for schema in index.spec["components"]["schemas"].values():
        for name, prop in (schema.get("properties") or {}).items():
            if prop.get("type") == "boolean" and any(
                    word in name for word in ("Send", "Notify", "Share", "Replace")):
                found.add(name)
    writable = {n for n in found if REACHES_OUT.match(n)}
    assert {"SendWelcomeEmail", "SendEmailReceipt", "NotifyAssociationTenants"} <= writable
    assert found == writable, found - writable


async def test_our_own_record_cannot_be_renamed_out_of_sight(start):
    sent = start()
    await server.call_endpoint("POST", "/v1/vendors/categories", body={"Name": f"{P}x"})
    result = await server.call_endpoint(
        "PUT", "/v1/vendors/categories/9", body={"Name": "Plumbing"})
    assert result["ok"] is False and len(sent) == 1


@pytest.mark.parametrize("body", [
    {"FirstName": None, "IsCompany": True, "CompanyName": "Real", "CategoryId": 1},
    {"CompanyName": "Real", "CategoryId": 1}, {"FirstName ": "Real"},
    {"FirstName": f"{P}x", "Colour": "red"},
])
async def test_an_update_cannot_leave_our_record_without_its_name(start, body):
    """PUT replaces the record, so a name left out is a name removed."""
    sent = start()
    await server.call_endpoint("POST", "/v1/vendors", body={"FirstName": f"{P}x"})
    result = await server.call_endpoint("PUT", "/v1/vendors/9", body=body)
    assert result["ok"] is False and len(sent) == 1
    result = await server.call_endpoint(
        "PUT", "/v1/vendors/9", body={"FirstName": f"{P}y", "CategoryId": 1})
    assert result["ok"] is True, result


# -- the write mode is fixed when the server starts --------------------------------------


async def test_health_cannot_change_the_write_mode(start, monkeypatch, tmp_path):
    """buildium_health re-read .env, so checking it could turn the guard off."""
    env = tmp_path / ".env"
    env.write_text("")
    monkeypatch.setattr(paths, "env_file_candidates", lambda: [env])
    monkeypatch.setenv("BUILDIUM_WRITE_MODE", "")
    monkeypatch.delenv("BUILDIUM_WRITE_MODE")
    sent = start()
    env.write_text("BUILDIUM_WRITE_MODE=open\n")
    assert server.health()["write_mode"] == "fixtures"
    result = await server.call_endpoint("PUT", "/v1/vendors/123", body={})
    assert result["ok"] is False and sent == []


async def test_a_changed_variable_does_not_change_the_write_mode(start, monkeypatch):
    sent = start()
    monkeypatch.setenv("BUILDIUM_WRITE_MODE", "open")
    result = await server.call_endpoint("PUT", "/v1/vendors/123", body={})
    assert result["ok"] is False and sent == []


# -- uploads refuse this server's own files however they are spelled ---------------------


def _spellings(path: Path):
    yield path
    swapped = path.parent.with_name(path.parent.name.swapcase()) / path.name
    if swapped.exists():        # a case-insensitive filesystem, as on macOS
        yield swapped
    firmlink = Path("/System/Volumes/Data") / str(path.resolve()).lstrip("/")
    if firmlink.exists():
        yield firmlink
    link = path.parent.parent / "hardlink.txt"
    link.unlink(missing_ok=True)
    os.link(path, link)
    yield link


async def test_the_servers_own_files_are_not_uploaded(start, monkeypatch, tmp_path):
    state, config = tmp_path / "state", tmp_path / "config"
    elsewhere = tmp_path / "logs" / "audit.txt"
    for folder in (state, config, elsewhere.parent):
        folder.mkdir(exist_ok=True)
    env = tmp_path / "envs" / "settings.txt"
    env.parent.mkdir()
    env.write_text("")
    monkeypatch.setattr(paths, "env_file_candidates", lambda: [env])
    sent = start(production=False, BUILDIUM_STATE_DIR=str(state), BUILDIUM_CONFIG_DIR=str(config),
                 BUILDIUM_RUN_LOG=str(elsewhere))
    log = state / "created-records.log"
    for target in (log, elsewhere, env):
        target.write_text("tenant data")
        for spelling in _spellings(target):
            result = await server.upload_file(str(spelling), f"{P}x", 1)
            assert result["ok"] is False and "Refusing" in result["error"], spelling
    (config / "notes.txt").write_text("x")
    for spelling in _spellings(config / "notes.txt"):
        assert "Refusing" in (await server.upload_file(str(spelling), f"{P}x", 1))["error"]
    assert sent == []


async def test_an_upload_sends_only_what_its_endpoint_takes(start, tmp_path):
    """A bill's upload has no Title; sending one made the guard count it."""
    source = tmp_path / "in.txt"
    source.write_text("x")
    sent = start(production=False)
    await server.upload_file(str(source), f"{P}x", 1, upload_path="/v1/bills/5/files/uploads")
    assert json.loads(sent[0].content) == {"FileName": "in.txt"}


async def test_an_upload_does_not_claim_a_title_it_did_not_send(start, monkeypatch, tmp_path):
    source = tmp_path / "in.txt"
    source.write_text("x")
    start(production=False)

    async def uploaded(*args):
        return {"bytes_sent": 1}

    monkeypatch.setattr(runtime.get_runtime().client, "upload_file", uploaded)
    result = await server.upload_file(str(source), f"{P}x", 1, upload_path="/v1/bills/5/files/uploads")
    assert result["ok"] is True and result["title"] is None
    assert result["not_sent"] == ["CategoryId", "EntityType", "Title"]
    result = await server.upload_file(str(source), f"{P}x", 1)
    assert result["title"] == f"{P}x" and "not_sent" not in result


async def test_an_image_upload_has_the_field_it_requires(start, tmp_path):
    """The spec requires ShowInListing, and the tool had no way to send it."""
    source = tmp_path / "in.jpg"
    source.write_text("x")
    sent = start(production=False)
    await server.upload_file(str(source), f"{P}x", 1, upload_path="/v1/rentals/5/images/uploads")
    assert json.loads(sent[0].content) == {"FileName": "in.jpg", "ShowInListing": False}


# -- credentials stay out of every message ----------------------------------------------


@pytest.mark.parametrize("bad", ["top\nsecret", "top\x00secret", "top\u2028secret", "top secr\u00e9t"])
def test_a_credential_that_cannot_be_a_header_is_refused_unseen(monkeypatch, bad):
    """httpx quoted it whole in the error, which went to run.log and the caller."""
    env = {"BUILDIUM_CLIENT_ID": "id", "BUILDIUM_CLIENT_SECRET": bad}
    # os.environ cannot hold NUL; a .env value reaches load_config through it too.
    monkeypatch.setattr(cfg.os, "getenv", lambda name, default=None: env.get(name, default))
    with pytest.raises(cfg.ConfigError) as caught:
        cfg.load_config()
    assert "BUILDIUM_CLIENT_SECRET" in str(caught.value)
    assert "top" not in str(caught.value)


def test_one_missing_credential_shows_nothing_of_the_other(monkeypatch):
    monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "hunter2-abcdefgh")
    with pytest.raises(cfg.ConfigError) as caught:
        cfg.load_config()
    assert "hunt" not in str(caught.value) and "efgh" not in str(caught.value)


async def test_a_network_error_never_quotes_a_credential(start):
    def fail(request):
        raise httpx.ConnectError("bad header SECRETVALUE1 and IDVALUE22", request=request)

    start(production=False, reply=fail, BUILDIUM_CLIENT_ID="IDVALUE22",
          BUILDIUM_CLIENT_SECRET="SECRETVALUE1")
    result = await server.get_endpoint("/v1/rentals")
    log = (Path(os.environ["BUILDIUM_STATE_DIR"]) / "run.log").read_text()
    for text in (result["error"], log):
        assert "SECRETVALUE1" not in text and "IDVALUE22" not in text


@pytest.mark.parametrize("reply", [
    lambda: httpx.Response(500, text="bad key SECRETVALUE1"),
    lambda: httpx.Response(500, text="x" * 392 + "SECRETVALUE1"),
    lambda: httpx.Response(400, json={"UserMessage": "bad key SECRETVALUE1"}),
])
async def test_an_error_reply_that_echoes_a_credential_is_scrubbed(start, reply):
    start(production=False, reply=lambda r: reply(), BUILDIUM_CLIENT_SECRET="SECRETVALUE1")
    result = await server.get_endpoint("/v1/rentals")
    assert result["ok"] is False and "SECRETV" not in result["error"]


async def test_a_credential_is_found_in_the_log_however_it_is_escaped(start):
    def fail(request):
        raise httpx.ConnectError('bad header SEC"RET\\VALUE', request=request)

    start(production=False, reply=fail, BUILDIUM_CLIENT_SECRET='SEC"RET\\VALUE')
    await server.get_endpoint("/v1/rentals")
    log = (Path(os.environ["BUILDIUM_STATE_DIR"]) / "run.log").read_text()
    assert "RET" not in log and "<redacted>" in log


@pytest.mark.parametrize("url", [
    "https://me:hunter2@api.buildium.com", "https://me:hun/hunter2@api.buildium.com",
    "https://me:hunter2/x@api.buildium.com", "https://me:hunter2?x@api.buildium.com",
    "https://me:hunter2#x@api.buildium.com", "me:hunter2@api.buildium.com", "https:/me:hunter2@api.buildium.com",
    "https:\\\\me:hunter2@api.buildium.com",
])
def test_a_password_in_the_base_url_is_not_repeated(monkeypatch, url):
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "x")
    monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "y")
    monkeypatch.setenv("BUILDIUM_BASE_URL", url)
    runtime.reset()
    from buildium_mcp.banner import render_banner

    status = runtime.startup_status()
    assert status.ok is False
    assert "hunter2" not in json.dumps(server.health()) + render_banner(status)


async def test_a_storage_error_reports_its_code_and_nothing_else(monkeypatch, start, tmp_path):
    xml = ("<Error><Code>AccessDenied</Code><AWSAccessKeyId>AKIAEXAMPLE</AWSAccessKeyId>"
           "<StringToSign>X-Amz-Signature=abc</StringToSign></Error>")
    real = httpx.AsyncClient
    start(production=False, reply=lambda r: httpx.Response(
        201, json={"UploadUrl": "https://storage.example/f"}))
    monkeypatch.setattr(client_mod.httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(lambda r: httpx.Response(403, text=xml)), **kw))
    source = tmp_path / "in.txt"
    source.write_text("x")
    error = (await server.upload_file(str(source), f"{P}x", 1))["error"]
    assert "AccessDenied" in error
    assert "AKIA" not in error and "X-Amz-Signature" not in error


# -- the transport ------------------------------------------------------------------------


def _config(tmp_path, mode):
    return cfg.Config(
        base_url="https://api.buildium.com", client_id="x", client_secret="y",
        spec_path=paths.packaged_spec_path(), run_log=None, artifact_log=None,
        fixture_prefix=P, mode=mode)


async def test_an_approved_url_cannot_carry_another_target(tmp_path):
    """httpx sends extensions["target"] on the wire in place of the URL."""
    client = BuildiumClient(_config(tmp_path, cfg.DeploymentMode.PRODUCTION_READONLY_FILES))
    with pytest.raises(ReadOnlyViolation):
        await client._client.post("/v1/files/1/downloadrequest",
                                  extensions={"target": b"/v1/leases/5/charges"})
    await client.aclose()


@pytest.mark.parametrize("url", ["https://evil.example/x", "http://api.buildium.com/x"])
async def test_the_credentialed_client_leaves_buildium_in_no_mode(tmp_path, url):
    for mode in cfg.DeploymentMode:
        client = BuildiumClient(_config(tmp_path, mode))
        with pytest.raises(ReadOnlyViolation):
            await client._client.get(url)
        await client.aclose()


@pytest.mark.parametrize("mode, base, other", [
    (cfg.DeploymentMode.SANDBOX, "apisandbox.buildium.com", "api.buildium.com"),
    (cfg.DeploymentMode.PRODUCTION_READONLY, "apisandbox.buildium.com", "api.buildium.com"),
    (cfg.DeploymentMode.PRODUCTION_WRITE, "api.buildium.com", "apisandbox.buildium.com"),
])
async def test_the_client_talks_only_to_the_host_it_was_given(tmp_path, mode, base, other):
    client = BuildiumClient(dataclasses.replace(
        _config(tmp_path, mode), base_url=f"https://{base}"))
    with pytest.raises(ReadOnlyViolation):
        await client._client.get(f"https://{other}/v1/leases")
    await client.aclose()


# -- odd replies and arguments are results, not exceptions -------------------------------


@pytest.mark.parametrize("raw", [
    b'{"Id": 9, "Amount": 1e999}', b'{"Id": 9, "Amount": [-1e999, 1.5]}',
    b'{"Id": 9, "Note": "\\ud800"}', b'{"Id": 9, "Amount": NaN}', b'{"Id": 9, "Amount": Infinity}',
])
async def test_a_create_with_an_odd_reply_still_reports_success(start, raw):
    """Reported as a failure, it would be tried again, and made twice."""
    from fastmcp import Client

    start(production=False, reply=lambda r: httpx.Response(
        201, content=raw, headers={"content-type": "application/json"}))
    async with Client(server.mcp) as client:
        result = await client.call_tool("buildium_call_endpoint", {
            "method": "POST", "path": "/v1/vendors/categories", "body": {"Name": f"{P}x"}})
    assert result.data["ok"] is True and result.data["data"]["Id"] == 9
    assert server.created_fixtures()["created"] == {"/v1/vendors/categories": ["9"]}


@pytest.mark.parametrize("flags", [{}, {"all_pages": True}, {"count_only": True}])
async def test_a_web_page_is_not_an_answer(start, flags):
    start(production=False, reply=lambda r: httpx.Response(200, text="<html>Down</html>"))
    result = await server.get_endpoint("/v1/rentals", **flags)
    assert result["ok"] is False and "single record" not in result["error"]
    assert (await server.get_lease(1))["ok"] is False
    assert (await server.get_rental(1))["ok"] is False


def _raise(kind):
    def reply(request):
        raise kind("", request=request)
    return reply


async def test_a_write_that_got_no_answer_may_have_happened(start):
    """str(ReadTimeout) is empty, and a retry can post a charge twice."""
    charge = ("POST", "/v1/leases/5/charges")
    start(production=False, reply=_raise(httpx.ReadTimeout))
    result = await server.call_endpoint(*charge, body={})
    assert "ReadTimeout" in result["error"] and "may have gone through" in result["error"]
    assert "may have gone through" not in (await server.get_endpoint("/v1/leases"))["error"]

    start(production=False, reply=_raise(httpx.ConnectError))
    result = await server.call_endpoint(*charge, body={})
    assert "ConnectError" in result["error"] and "was not sent" in result["error"]

    for reply in (httpx.Response(503, text="x"), httpx.Response(200, text="<html>Down</html>")):
        start(production=False, reply=lambda r, reply=reply: reply)
        result = await server.call_endpoint(*charge, body={})
        assert result["ok"] is False and "may have gone through" in result["error"]


async def test_every_record_a_create_returns_is_ours(start):
    """The spec says a new charge is answered with a list."""
    sent = start(production=False, reply=lambda r: httpx.Response(201, json=[{"Id": 7}, {"Id": 8}]))
    await server.call_endpoint("POST", "/v1/leases/5/charges", body={})
    assert server.created_fixtures()["created"] == {"/v1/leases/5/charges": ["7", "8"]}
    result = await server.call_endpoint("PUT", "/v1/leases/5/charges/7", body={})
    assert result["ok"] is True
    assert [r.method for r in sent if r.method != "GET"] == ["POST", "PUT"]


async def test_a_part_of_our_record_is_refused_for_the_real_reason(start):
    start(production=False)
    await server.call_endpoint("POST", "/v1/rentals/units", body={"UnitNumber": "1"})
    result = await server.call_endpoint("PUT", "/v1/rentals/units/9/amenities", body={})
    assert result["ok"] is False and "this process did not" not in result["error"]
    assert "part of a record" in result["error"]


async def test_an_error_reply_with_an_odd_message_is_an_error_result(start):
    start(production=False, reply=lambda r: httpx.Response(422, json={"UserMessage": {"a": 1}}))
    result = await server.get_endpoint("/v1/rentals")
    assert result["ok"] is False and result["status"] == 422


async def test_an_absurd_total_is_ignored(start):
    start(production=False, reply=lambda r: httpx.Response(
        200, json=[], headers={"X-Total-Count": "9" * 5000}))
    assert (await server.list_rentals())["count"] == 0


async def test_a_bug_in_a_tool_is_reported_not_raised(start, monkeypatch):
    start(production=False, reply=lambda r: httpx.Response(200, json=[]))

    def boom(*a, **k):
        raise KeyError("https://storage.example/f?X-Amz-Signature=SIG")

    monkeypatch.setattr(server, "_list_result", boom)
    result = await server.list_rentals()
    assert result["ok"] is False and result["type"] == "KeyError"
    assert "SIG" not in result["error"]


@pytest.mark.parametrize("save_to", ["~nosuchuser/x", "a" * 5000, "a\x00b"])
async def test_a_save_location_that_cannot_exist_is_refused_before_a_request(
        start, monkeypatch, tmp_path, save_to):
    monkeypatch.setenv("BUILDIUM_DOWNLOAD_DIR", str(tmp_path / "dl"))
    sent = start(production=False)
    result = await server.download_file(5, save_to=save_to)
    assert result["ok"] is False and sent == []
    assert "Cannot save to" in result["error"]


async def test_a_download_folder_that_is_a_file_says_so_before_a_request(
        start, monkeypatch, tmp_path):
    (tmp_path / "dl").write_text("")
    monkeypatch.setenv("BUILDIUM_DOWNLOAD_DIR", str(tmp_path / "dl"))
    sent = start(production=False)
    result = await server.download_file(5)
    assert result["ok"] is False and "dl" in result["error"] and sent == []


async def test_a_save_location_under_a_file_or_a_locked_folder_costs_no_request(
        start, monkeypatch, tmp_path):
    root = tmp_path / "dl"
    (root / "locked").mkdir(parents=True)
    (root / "f").write_text("")
    (root / "locked").chmod(0o500)
    monkeypatch.setenv("BUILDIUM_DOWNLOAD_DIR", str(root))
    sent = start(production=False)
    try:
        for save_to in ("f/x", "f/g/x", *(["locked/x"] if os.geteuid() else [])):
            result = await server.download_file(5, save_to=save_to)
            assert result["ok"] is False and sent == [], save_to
            assert "overwrite" not in result["error"]
    finally:
        (root / "locked").chmod(0o700)


async def test_a_refused_parameter_on_a_write_does_not_talk_of_results(start):
    start(production=False)
    result = await server.call_endpoint(
        "POST", "/v1/vendors/categories", query={"foo": 1}, body={"Name": f"{P}x"})
    assert result["ok"] is False and "results" not in result["error"]


# -- the spec-derived rules ---------------------------------------------------------------


@pytest.fixture(scope="module")
def index():
    return load_index(paths.packaged_spec_path())


def test_unknown_fields_reads_the_schema(index):
    leases = index.get("POST", "/v1/leases")
    assert index.unknown_field(leases, {"Tenants": [{"FirstName": "x"}], "UnitId": 1}) is None
    assert index.unknown_field(leases, {"Tenants": [{}, {"Nope": 1}]}) == "Tenants[1].Nope"
    assert index.unknown_field(leases, {"unitid": 1}) == "unitid"
    assert index.unknown_field(leases, [1]) is not None
    assert index.unknown_field(index.get("POST", "/v1/files/{fileId}/downloadrequest"), None) is None


def test_every_documented_body_is_made_of_known_fields(index):
    """Fill in every field each schema declares: none may be called unknown."""
    def fill(schema, depth=0):
        if "properties" in schema:
            return {k: fill(v, depth + 1) for k, v in schema["properties"].items()}
        if schema.get("type") == "array":
            return [fill(schema.get("items") or {}, depth + 1)]
        return None

    for ep in index.endpoints:
        body = index.describe(ep.method, ep.path)["requestBody"]
        if body:
            assert index.unknown_field(ep, fill(body["schema"])) is None, ep.key
