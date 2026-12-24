"""Ways past the write guard, credentials in the clear, and unclear failures.

Each test pins a hole or a misleading message found in review. Offline: the
network is a fake, and a test that must send nothing checks that it sent
nothing.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from buildium_mcp import client as client_mod
from buildium_mcp import paths, runtime, server
from buildium_mcp.client import BuildiumClient
from buildium_mcp.config import ConfigError, load_config
from buildium_mcp.spec import load_index

PREFIX = "ZZ-MCPTEST-"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def index():
    return load_index(paths.packaged_spec_path())


def _install(monkeypatch, *, sandbox: bool, write_mode: str = "fixtures"):
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "x")
    monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "y")
    monkeypatch.setenv("BUILDIUM_WRITE_MODE", write_mode)
    if not sandbox:
        monkeypatch.setenv("BUILDIUM_DEPLOYMENT_MODE", "production-write")
        monkeypatch.setenv("BUILDIUM_BASE_URL", "https://api.buildium.com")
    runtime.reset()
    sent: list[str] = []

    def handler(request):
        sent.append(f"{request.method} {request.url.raw_path.decode()}")
        return httpx.Response(201 if request.method == "POST" else 200, json={"Id": 9})

    runtime.get_runtime().client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url=runtime.get_runtime().config.base_url)
    return sent


@pytest.fixture
def production(monkeypatch):
    return _install(monkeypatch, sandbox=False)


@pytest.fixture
def production_open(monkeypatch):
    return _install(monkeypatch, sandbox=False, write_mode="open")


@pytest.fixture
def sandbox(monkeypatch):
    return _install(monkeypatch, sandbox=True)


# -- an ID is a plain number ---------------------------------------------------------

DISGUISED = ["%31%32%33", "123%20", " 123", "+123", "-123", "123;x", "123?x=1", "123#x",
             "..", "%2e%2e", "\u0661\u0662\u0663", "\uff11\uff12\uff13", "123\n", "abc", "{leaseId}"]


@pytest.mark.parametrize("lease", DISGUISED)
async def test_a_disguised_id_never_reaches_buildium(production, lease):
    """Buildium reads /v1/leases/%31%32%33 as lease 123; the guard did not see
    a record there at all, so a create under a live lease went through."""
    result = await server.call_endpoint(
        "POST", f"/v1/leases/{lease}/renewals",
        body={"Tenants": [{"FirstName": f"{PREFIX}x"}]})
    assert result["ok"] is False and production == []
    assert "plain number" in result["error"]


@pytest.mark.parametrize("lease", DISGUISED)
async def test_a_disguised_id_is_refused_in_open_mode_too(production_open, lease):
    result = await server.call_endpoint("PUT", f"/v1/leases/{lease}", body={})
    assert result["ok"] is False and production_open == []


@pytest.mark.parametrize("path", ["/v1/leases/%31%32%33", "/v1/leases?limit=5", "/v1/leases/{leaseId}"])
async def test_a_path_that_cannot_be_read_says_what_a_path_is(production, path):
    result = await server.get_endpoint(path)
    assert result["ok"] is False and production == []
    assert "plain number" in result["error"] and "`query`" in result["error"]


@pytest.mark.parametrize("path, sent", [
    ("/v1/leases/123", "/v1/leases/123"),
    ("v1/leases/123/", "/v1/leases/123"),
    ("/leases/123", "/v1/leases/123"),
    ("/v1/LEASES/123", "/v1/leases/123"),
    ("/v1/customfields/entitytype/Lease/definitions",
     "/v1/customfields/entityType/Lease/definitions"),
])
async def test_ordinary_paths_still_work(production, path, sent):
    assert (await server.get_endpoint(path))["ok"] is True
    assert production == [f"GET {sent}"]


async def test_a_method_the_path_does_not_have_is_named_as_the_problem(production_open):
    result = await server.call_endpoint("DELETE", "/v1/vendors/9", confirm=True)
    assert result["ok"] is False and production_open == []
    assert "no DELETE" in result["error"] and "GET, PUT" in result["error"]
    assert "plain number" not in result["error"]


def test_a_literal_segment_is_not_mistaken_for_an_id(index):
    """/images/order was described as /images/{imageId}, a different contract."""
    endpoint, _ = index.resolve_path("PUT", "/v1/rentals/5/images/order")
    assert endpoint.path == "/v1/rentals/{propertyId}/images/order"


def test_every_endpoint_resolves_to_itself(index):
    for ep in index.endpoints:
        concrete = "/".join(
            ("Lease" if s == "{entityType}" else "7") if s.startswith("{") else s
            for s in ep.path.split("/"))
        assert index.resolve_path(ep.method, concrete) == (ep, concrete)
        assert index.describe(ep.method, ep.path)["path"] == ep.path


def test_describe_takes_any_placeholder_name(index):
    assert index.describe("GET", "/v1/leases/{id}")["path"] == "/v1/leases/{leaseId}"


async def test_a_record_created_under_another_spelling_is_still_ours(production):
    await server.call_endpoint("POST", "/v1/Vendors/", body={"FirstName": f"{PREFIX}x"})
    result = await server.call_endpoint("PUT", "/v1/vendors/9", body={"FirstName": f"{PREFIX}y"})
    assert result["ok"] is True, result


# -- only a name Buildium will keep makes a record identifiable -----------------------


@pytest.mark.parametrize("extra", [
    {"Name": f"{PREFIX}x"}, {"Title": f"{PREFIX}x"}, {"Extra": {"Name": f"{PREFIX}x"}},
    {"Lines": [{"Name": f"{PREFIX}x"}]},
])
async def test_an_invented_name_does_not_make_a_record_identifiable(production, extra):
    """A journal entry has no name. Adding one satisfied the guard, and
    Buildium has nowhere to keep it."""
    body = {"Date": "2026-01-01", "Memo": "m", "Lines": [], **extra}
    result = await server.call_endpoint("POST", "/v1/generalledger/journalentries", body=body)
    assert result["ok"] is False and production == []
    assert "is not a field" in result["error"]


async def test_a_create_with_nothing_to_carry_the_prefix_is_refused(production):
    result = await server.call_endpoint(
        "POST", "/v1/generalledger/journalentries", body={"Date": "2026-01-01", "Lines": []})
    assert result["ok"] is False and production == []
    assert "no name field" in result["error"]


async def test_a_real_name_field_still_works_in_production(production):
    result = await server.call_endpoint(
        "POST", "/v1/vendors/categories", body={"Name": f"{PREFIX}x"})
    assert result["ok"] is True and production == ["POST /v1/vendors/categories"]


async def test_a_nested_name_field_still_works_in_production(production):
    body = {"UnitId": 1, "Tenants": [{"FirstName": f"{PREFIX}a"}, {"FirstName": f"{PREFIX}b"}]}
    assert (await server.call_endpoint("POST", "/v1/leases", body=body))["ok"] is True


@pytest.mark.parametrize("body", [
    {"name": "Real category"},
    {"Name": f"{PREFIX}x", "name": "Real category"},
    {"NAME": "Real category"},
])
async def test_a_name_is_checked_in_any_case(production, body):
    """JSON binding commonly ignores case, so "name" may set Name."""
    result = await server.call_endpoint("POST", "/v1/vendors/categories", body=body)
    assert result["ok"] is False and production == []
    assert "is not a field" in result["error"]


@pytest.mark.parametrize("body", [
    {"Name": f"{PREFIX}x", "name": "Real category"}, {"NAME": "Real category"}])
async def test_the_sandbox_checks_a_name_in_any_case(sandbox, body):
    result = await server.call_endpoint("POST", "/v1/vendors/categories", body=body)
    assert result["ok"] is False and sandbox == []
    assert "must start with" in result["error"]


async def test_nameless_creates_are_still_allowed_in_the_sandbox(sandbox):
    result = await server.call_endpoint(
        "POST", "/v1/generalledger/journalentries", body={"Lines": []})
    assert result["ok"] is True


# -- credentials only travel over https ----------------------------------------------


@pytest.mark.parametrize("url", [
    "http://api.buildium.com", "HTTP://api.buildium.com", "ftp://api.buildium.com",
    "//api.buildium.com", "http://apisandbox.buildium.com",
])
def test_a_base_url_that_is_not_https_is_refused(monkeypatch, url):
    """The client secret is a header on every request."""
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "x")
    monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "y")
    monkeypatch.setenv("BUILDIUM_DEPLOYMENT_MODE", "production-write")
    monkeypatch.setenv("BUILDIUM_BASE_URL", url)
    with pytest.raises(ConfigError, match="https"):
        load_config()
    runtime.reset()
    health = server.health()
    assert health["stage"] == "base_url" and "https://" in health["remedy"]


# -- file transfers fail as results, not exceptions ----------------------------------

SIGNED = "https://storage.example/f?X-Amz-Signature=SIGNATURE"


@pytest.fixture
def files(monkeypatch, tmp_path):
    """The ticket request works; `storage` decides what the storage host does."""
    monkeypatch.setenv("BUILDIUM_DOWNLOAD_DIR", str(tmp_path / "dl"))
    source = tmp_path / "in.txt"
    source.write_text("hello")

    def install(storage):
        _install(monkeypatch, sandbox=True)
        real = httpx.AsyncClient
        runtime.get_runtime().client._client = real(
            base_url="https://apisandbox.buildium.com",
            transport=httpx.MockTransport(lambda r: httpx.Response(
                201, json={"DownloadUrl": SIGNED, "UploadUrl": SIGNED})))
        hops: list[str] = []

        def record(request):
            hops.append(str(request.url))
            return storage(request)

        monkeypatch.setattr(client_mod.httpx, "AsyncClient", lambda **kw: real(
            transport=httpx.MockTransport(record), **kw))
        return hops

    async def run(kind):
        if kind == "download":
            return await server.download_file(5)
        return await server.upload_file(str(source), f"{PREFIX}t", 1)

    install.run = run
    return install


def _drop(request):
    raise httpx.ConnectError(f"cannot reach {request.url}", request=request)


@pytest.mark.parametrize("kind", ["download", "upload"])
async def test_a_dropped_transfer_is_an_error_result(files, kind):
    files(_drop)
    result = await files.run(kind)
    assert result["ok"] is False and kind in result["error"]
    log = (Path(os.environ["BUILDIUM_STATE_DIR"]) / "run.log").read_text()
    assert "ConnectError" in log
    assert "SIGNATURE" not in result["error"] and "SIGNATURE" not in log


@pytest.mark.parametrize("kind", ["download", "upload"])
async def test_a_transfer_the_storage_host_redirects_nowhere_did_not_happen(files, kind):
    files(lambda r: httpx.Response(307, text="moved"))
    result = await files.run(kind)
    assert result["ok"] is False and "307" in result["error"]


async def test_a_download_does_not_follow_a_redirect_off_https(files):
    hops = files(lambda r: httpx.Response(302, headers={"Location": "http://plain.example/f"}))
    result = await files.run("download")
    assert result["ok"] is False and "https" in result["error"]
    assert hops == [SIGNED]


async def test_a_download_still_follows_an_https_redirect(files):
    def storage(request):
        if request.url.host == "storage.example":
            return httpx.Response(302, headers={"Location": "https://cdn.example/f"})
        return httpx.Response(200, content=b"bytes", headers={"content-type": "text/plain"})

    files(storage)
    result = await files.run("download")
    assert result["ok"] is True and Path(result["saved_to"]).read_bytes() == b"bytes"


# -- health describes the configuration it actually has -------------------------------


@pytest.fixture
def env_file(monkeypatch, tmp_path):
    def write(text):
        env = tmp_path / ".env"
        env.write_text(text)
        monkeypatch.setattr(paths, "env_file_candidates", lambda: [env])
        # Set then deleted, so monkeypatch also undoes what loading the file sets.
        for line in text.splitlines():
            name = line.partition("=")[0]
            monkeypatch.setenv(name, "")
            monkeypatch.delenv(name)
        runtime.reset()
        return str(env)
    return write


def test_health_reports_the_mode_an_env_file_sets_when_startup_fails(env_file):
    """It said "sandbox, writes allowed" of a server set to read production."""
    env = env_file("BUILDIUM_DEPLOYMENT_MODE=production-readonly\n"
                   "BUILDIUM_BASE_URL=https://api.buildium.com\n")
    health = server.health()
    assert health["ok"] is False and health["stage"] == "credentials"
    assert health["deployment_mode"] == "production-readonly"
    assert health["writes_allowed"] is False
    assert health["base_url"] == "https://api.buildium.com"
    assert health["env_files_loaded"] == [env]


def test_health_names_a_bad_mode_from_an_env_file(env_file):
    env = env_file("BUILDIUM_DEPLOYMENT_MODE=prod\n")
    health = server.health()
    assert health["stage"] == "mode" and "production-readonly" in health["remedy"]
    assert health["env_files_loaded"] == [env]


def test_health_survives_an_unreadable_env_file(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b"\xff\xfe\x00bad")
    monkeypatch.setattr(paths, "env_file_candidates", lambda: [env])
    runtime.reset()
    assert server.health()["ok"] is False


def test_health_does_not_claim_the_credentials_work(sandbox):
    """Nothing has tried them. "ok" sent people looking elsewhere."""
    text = server.health()["checks"]["credentials"]
    assert "set" in text and "not verified" in text


def test_health_lists_where_it_looked_for_a_configuration(env_file):
    """The credentials error sends people here for the search path."""
    env = env_file("BUILDIUM_WRITE_MODE=fixtures\n")
    health = server.health()
    assert health["env_files_searched"] == [env]
    assert "Claude Desktop" in health["remedy"] and "buildium_health" in health["error"]


def test_health_says_why_there_is_no_request_log(monkeypatch):
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "x")
    monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "y")
    monkeypatch.setenv("BUILDIUM_RUN_LOG", "off")
    runtime.reset()
    health = server.health()
    assert health["audit_log"] is None
    assert "BUILDIUM_RUN_LOG" in health["audit_log_disabled_reason"]
    assert health["checks"]["audit_log"] != "ok"


def test_created_fixtures_has_no_log_when_logging_is_off(monkeypatch):
    monkeypatch.setenv("BUILDIUM_CLIENT_ID", "x")
    monkeypatch.setenv("BUILDIUM_CLIENT_SECRET", "y")
    monkeypatch.setenv("BUILDIUM_ARTIFACT_LOG", "off")
    runtime.reset()
    assert server.created_fixtures()["log"] is None


def test_the_server_reports_its_own_version():
    from buildium_mcp import __version__

    assert server.mcp.version == __version__


# -- date limits are known before the call, and stated correctly ---------------------


def _refused(value):
    return str(BuildiumClient._translate(
        BuildiumClient.__new__(BuildiumClient), 422,
        {"UserMessage": "failed", "Errors": [{"Key": "StartDate", "Value": value}]},
        "GET", "/v1/communications/emails"))


@pytest.mark.parametrize("days", [90, 365])
def test_a_date_range_error_names_the_cap_that_applied(days):
    message = _refused(f"The time range must be less than or equal to {days} days.")
    assert f"at most {days} days" in message
    assert "every date-range filter" not in message


@pytest.mark.parametrize("path, words", [
    ("/v1/generalledger", "365 days"),
    ("/v1/bankaccounts/{bankAccountId}/transactions", "365 days"),
    ("/v1/communications/emails", "90 days"),
    ("/v1/bills", "topaiddate"),
])
def test_describe_states_limits_the_spec_leaves_out(index, path, words):
    assert any(words in note for note in index.describe("GET", path)["notes"])


def test_describe_stays_quiet_without_a_known_limit(index):
    assert "notes" not in index.describe("GET", "/v1/vendors")
    assert "notes" not in index.describe("POST", "/v1/bills")


def test_known_limits_name_real_endpoints(index):
    from buildium_mcp import hints

    for path in [*hints.DATE_RANGE_CAPS, *hints.KNOWN_REQUIRED_HINTS]:
        assert index.get("GET", path), path


# -- search finds what people ask for --------------------------------------------------


@pytest.mark.parametrize("query, path, within", [
    ("late fees", "/v1/leases/{leaseId}/charges", 5),
    ("eviction", "/v1/leases", 5),
    ("who owes rent", "/v1/leases/outstandingbalances", 3),
    ("tenant balance", "/v1/leases/outstandingbalances", 3),
    ("delinquent tenants", "/v1/leases/outstandingbalances", 3),
    ("lease ledger", "/v1/leases/{leaseId}/transactions", 3),
    ("rent roll", "/v1/leases/rent", 3),
    ("maintenance requests", "/v1/workorders", 5),
    ("invoices", "/v1/bills", 3),
    # These worked before and must keep working.
    ("work order", "/v1/workorders", 4),
    ("work orders", "/v1/workorders", 1),
    ("lease transactions", "/v1/leases/{leaseId}/transactions", 3),
    ("gl accounts", "/v1/glaccounts", 3),
    ("move out", "/v1/leases/{leaseId}/moveouts", 3),
    ("bank account", "/v1/bankaccounts", 4),
    ("pay a bill", "/v1/bills/payments", 3),
    ("write a check", "/v1/bankaccounts/{bankAccountId}/checks", 3),
    ("chart of accounts", "/v1/glaccounts", 3),
    ("unpaid bills", "/v1/bills", 2),
    ("overdue bills", "/v1/bills", 2),
    ("gl activity for a property", "/v1/generalledger/transactions", 4),
    ("property photos", "/v1/rentals/{propertyId}/images", 3),
    ("outstanding balances", "/v1/leases/outstandingbalances", 3),
])
def test_search_finds(index, query, path, within):
    found = [ep.path for ep in index.search(query, limit=within)]
    assert path in found, found


def test_search_still_returns_nothing_for_nonsense(index):
    assert index.search("xyzzy") == []


# -- the live scripts stop at the sandbox -----------------------------------------------


@pytest.mark.parametrize("script", [
    "explore_sandbox.py", "stdio_check.py", "coverage_matrix.py", "coverage_writes.py",
    "demo_readonly.py",
])
def test_live_scripts_refuse_production(script, tmp_path):
    """A checkout's .env can point at production. explore_sandbox would have
    written its tenants to a file, and stdio_check carried on after noticing."""
    snapshot = ROOT / "sandbox-snapshot.json"
    before = snapshot.stat().st_mtime_ns if snapshot.exists() else None
    # Nothing may leave this machine even if the check is missing.
    (tmp_path / "sitecustomize.py").write_text(
        "import socket\n"
        "def _blocked(*a, **k): raise OSError('network blocked by the test')\n"
        "socket.getaddrinfo = _blocked\n"
        "socket.socket.connect = socket.socket.connect_ex = _blocked\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BUILDIUM_")}
    env.update(BUILDIUM_CLIENT_ID="x", BUILDIUM_CLIENT_SECRET="y",
               BUILDIUM_DEPLOYMENT_MODE="production-readonly",
               BUILDIUM_BASE_URL="https://api.buildium.com",
               BUILDIUM_STATE_DIR=str(tmp_path / "state"),
               # The checkout too, so a server the script starts is this one.
               PYTHONPATH=os.pathsep.join([str(tmp_path), str(ROOT / "src")]))
    # -O: the check must not be an assert, which -O removes.
    done = subprocess.run([sys.executable, "-O", str(ROOT / "tests" / script)], env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode != 0
    assert "sandbox" in (done.stdout + done.stderr).lower()
    assert "refusing" in (done.stdout + done.stderr).lower()
    assert not (tmp_path / "state" / "run.log").exists(), "it made a request"
    assert (snapshot.stat().st_mtime_ns if snapshot.exists() else None) == before
