"""Buildium MCP server.

Exposes the whole Buildium API (462 operations) through a small tool surface:
search -> describe -> get (reads) or call (writes). A handful of curated
shortcuts cover the workflows that come up constantly, so common questions
don't need the three-step dance.

Tool names carry a `buildium_` prefix because this server is expected to run
alongside others; bare names like `health` would collide.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import mimetypes
import os
import re
from pathlib import Path
from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from . import __version__, changes, paths
from .banner import configure_logging, emit_banner
from .changes import CannotUndo, NotRecorded
from .client import BuildiumError, Response, Scan
from .config import is_download_request_path, is_upload_request_path
from .guards import GuardViolation, check_write
from .hints import query_note
from .runtime import (
    Runtime,
    StartupError,
    get_index,
    get_runtime,
    startup_status,
)
from .spec import HTTP_METHODS, Endpoint
from .shaping import (
    is_fixture as _is_fixture,
    list_result as _list_result,
    split_fixtures as _split_fixtures,
    with_data as _with_data,
)

mcp = FastMCP("buildium_mcp", version=__version__)


def _startup_err(exc: StartupError) -> dict[str, Any]:
    """What a tool returns when the server is not configured.

    A dict, not an exception: the point of deferring startup is that the model
    gets something it can act on and relay, rather than a transport-level
    failure it can only report as "the server is broken".
    """
    return {
        "ok": False,
        "error": str(exc),
        "type": "StartupError",
        "stage": exc.stage,
        "remedy": exc.remedy,
    }


def _tool_failed(name: str, exc: Exception) -> dict[str, Any]:
    """An exception nothing expected, as a result.

    The text loses its URLs, because a signed one is a credential for the file
    behind it, and the API credentials.
    """
    text = re.sub(r"(?i)https?://\S+", "<url>", str(exc))
    try:
        text = get_runtime().client.scrub(text)
    except StartupError:
        pass
    advice = (" If this was a write, check whether it happened before trying it again."
              if name in ("call_endpoint", "upload_file", "undo_change") else "")
    return {"ok": False, "error": f"The tool failed: {text}.{advice}",
            "type": type(exc).__name__}


def _guarded(fn):
    """Catch StartupError, and anything unexpected, and return it as data.

    Wrapped with functools.wraps and deliberately *signature-preserving*:
    FastMCP derives each tool's JSON schema by inspecting the callable, so
    adding a parameter here — for instance injecting the runtime — would leak
    it into the tool's public schema. A test asserts the schemas are unchanged.
    """
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except StartupError as exc:
                return _startup_err(exc)
            except Exception as exc:
                return _tool_failed(fn.__name__, exc)
        return wrapper

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except StartupError as exc:
            return _startup_err(exc)
        except Exception as exc:
            return _tool_failed(fn.__name__, exc)
    return wrapper


READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
             "openWorldHint": True}
LOCAL_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
              "openWorldHint": False}
WRITE_CAPABLE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False,
                 "openWorldHint": True}


# Parameter descriptions. They land in each tool's JSON schema, which is where
# an MCP client shows them and where the model looks when filling a call; a
# docstring reaches the model only as one long block of prose. The shared ones
# are aliases so that the eight tools that page cannot drift apart.
ApiPath = Annotated[str, Field(
    description='Buildium API path, e.g. "/v1/vendors" or "/v1/leases/12345".')]
Query = Annotated[dict[str, Any] | None, Field(
    description='Query-string parameters, e.g. {"leasestatuses": "Active"}. One the '
                "endpoint does not have is refused, because Buildium would ignore it "
                "and return everything. Some endpoints "
                "cap a date range at 365 or 90 days; buildium_describe_endpoint says "
                "which.")]
Fields = Annotated[list[str] | None, Field(
    description='Keep only these fields in each record, e.g. ["Id", "Name"]; a dot '
                'reaches a nested one, e.g. "AccountDetails.Rent". Names no record has '
                "come back in fields_not_found. Buildium records are large and carry "
                "tax IDs and addresses you may not need.")]
AllPages = Annotated[bool, Field(
    description="Follow pagination and return the records, up to 1000 from offset. Use it for "
                "totals and other aggregates; a figure from one page is wrong "
                "whenever there is more than one page.")]
CountOnly = Annotated[bool, Field(
    description="Follow every page, up to 100,000 records, and return only how many "
                'there are, whatever offset says. Use it for "how many" questions.')]
ExcludeFixtures = Annotated[bool, Field(
    description="Leave out test records, whose names start with the fixture prefix "
                "(see buildium_health). When any are present the response says so "
                "either way.")]
Limit = Annotated[int, Field(ge=1, description="Records per page, 1-1000.")]
Offset = Annotated[int, Field(
    ge=0, le=2**31 - 1,
    description="How many records to skip. Use next_offset from the previous page.")]
PropertyId = Annotated[int | None, Field(description="Only this rental property.")]

LEASE_STATUSES = ("Active", "Past", "Future")


class InvalidArgument(ValueError):
    """An argument that cannot mean anything, refused before a request."""


def _lease_statuses(value: str | None) -> list[str]:
    """The statuses in a comma-separated filter, spelled as Buildium does.

    Buildium answers a status it does not know with an empty list, which reads
    as "there are none", so an unknown one is refused here instead.
    """
    known = {status.lower(): status for status in LEASE_STATUSES}
    wanted = [part.strip() for part in (value or "").split(",") if part.strip()]
    for part in wanted:
        if part.lower() not in known:
            raise InvalidArgument(
                f"{part!r} is not a lease status. Use {', '.join(LEASE_STATUSES)}, "
                "or several separated by commas. A lease past its end date whose "
                "tenants have not moved out is still Active; find those by "
                "comparing LeaseToDate with today."
            )
    return [known[part.lower()] for part in wanted]


def _err(exc: Exception) -> dict[str, Any]:
    """Return errors as data. Raising gives the model a stack trace; this gives
    it something it can act on."""
    out = {
        "ok": False,
        "error": str(exc),
        "type": type(exc).__name__,
        "status": getattr(exc, "status", None),
    }
    if getattr(exc, "change", None):
        out["change"] = exc.change
    return out


# ---------------------------------------------------------------------------
# Core gateway
# ---------------------------------------------------------------------------


# Deliberately not wrapped by _guarded: this is the one tool that must answer
# when everything else cannot, so it reports status rather than raising.
@mcp.tool(name="buildium_health", annotations=LOCAL_ONLY)
def health() -> dict[str, Any]:
    """Report which Buildium environment this server is bound to (sandbox,
    production read-only, production read-only with file downloads, or
    production with writes), the active write mode, how many operations are
    indexed, where downloads go, and — if the server is not configured —
    exactly what to set.

    Only needed before a WRITE, when the environment is genuinely in doubt, or
    when another tool reports a startup problem. Read-only questions do not
    require it."""
    status = startup_status()
    payload: dict[str, Any] = {"ok": status.ok}
    payload.update(status.as_dict())
    payload["download_dir"] = str(paths.download_dir())
    if not status.ok:
        payload["stage"] = status.stage
        payload["error"] = status.error
        payload["remedy"] = status.remedy
    else:
        try:
            payload["fixture_prefix"] = get_runtime().config.fixture_prefix
        except StartupError:
            pass
    return payload


@mcp.tool(name="buildium_list_tags", annotations=LOCAL_ONLY)
@_guarded
def list_tags() -> dict[str, Any]:
    """List every resource area in the Buildium API with its operation count
    (Leases, Work Orders, General Ledger, ...). Use this to orient before
    searching."""
    index = get_index()
    return {"ok": True, "tags": index.tags}


@mcp.tool(name="buildium_search_endpoints", annotations=LOCAL_ONLY)
@_guarded
def search_endpoints(
    query: Annotated[str, Field(description='Natural keywords, e.g. "work orders", "lease transactions", "gl accounts".')],
    method: Annotated[str | None, Field(description="Only endpoints with this HTTP method: get, post, put, patch or delete.")] = None,
    limit: Annotated[int, Field(ge=1, description="Most results to return.")] = 25,
) -> dict[str, Any]:
    """Find Buildium API endpoints by keyword.

    Searches paths, summaries, tags, operation IDs and field names across all
    462 operations, and knows common synonyms. Start here when you don't
    already know the exact path.
    """
    if method and method.lower() not in HTTP_METHODS:
        return _err(InvalidArgument(
            f"{method!r} is not a method. Use {', '.join(HTTP_METHODS)}, or leave it out."))
    index = get_index()
    results = index.search(query, limit=limit, method=method)
    return {"ok": True, "count": len(results), "results": [ep.brief() for ep in results]}


@mcp.tool(name="buildium_describe_endpoint", annotations=LOCAL_ONLY)
@_guarded
def describe_endpoint(
    method: Annotated[str, Field(description="HTTP method: GET, POST, PUT, PATCH or DELETE.")],
    path: ApiPath,
) -> dict[str, Any]:
    """Show the full contract for one endpoint: parameters, request body schema,
    and success response schema, with $refs resolved.

    Call this before buildium_call_endpoint on anything non-trivial — especially
    writes, where the body schema tells you which fields are required.
    """
    index = get_index()
    detail = index.describe(method, path)
    if detail is None:
        return {
            "ok": False,
            "error": f"No such endpoint: {method.upper()} {path}",
            "did_you_mean": [ep.brief() for ep in index.search(path, limit=5)],
        }
    return {"ok": True, **detail}


@mcp.tool(name="buildium_describe_schema", annotations=LOCAL_ONLY)
@_guarded
def describe_schema(
    name: Annotated[str, Field(description='Schema name from the spec, e.g. "LeasePostMessage".')],
) -> dict[str, Any]:
    """Expand a named schema from the spec. Useful when
    buildium_describe_endpoint hit its depth limit and emitted a bare $ref."""
    index = get_index()
    schema = index.schema(name)
    if schema is None:
        return {
            "ok": False,
            "error": f"No schema named {name!r}",
            "did_you_mean": index.schema_names(name, limit=10),
        }
    return {"ok": True, "name": name, "schema": schema}


@mcp.tool(name="buildium_get", annotations=READ_ONLY)
@_guarded
async def get_endpoint(
    path: ApiPath,
    query: Query = None,
    fields: Fields = None,
    all_pages: AllPages = False,
    count_only: CountOnly = False,
) -> dict[str, Any]:
    """Read any Buildium endpoint (GET). Cannot change anything.

    Use this for every read that has no curated shortcut. It is a separate
    tool from buildium_call_endpoint so that a client can approve reads once
    and still ask about each write.
    """
    return await _call(get_runtime(), "GET", path, query, None, fields,
                       confirm=False, all_pages=all_pages, count_only=count_only)


@mcp.tool(name="buildium_call_endpoint", annotations=WRITE_CAPABLE)
@_guarded
async def call_endpoint(
    method: Annotated[str, Field(description="POST, PUT, PATCH or DELETE. GET also works, but buildium_get is the tool for reads.")],
    path: ApiPath,
    query: Query = None,
    body: Annotated[dict[str, Any] | list[Any] | None, Field(description="JSON request body. Usually an object; a few endpoints, such as custom field values, take a list. buildium_describe_endpoint shows which.")] = None,
    fields: Fields = None,
    confirm: Annotated[bool, Field(description="Must be true for DELETE.")] = False,
    all_pages: Annotated[bool, Field(description="GET only; see buildium_get.")] = False,
    count_only: Annotated[bool, Field(description="GET only; see buildium_get.")] = False,
) -> dict[str, Any]:
    """Call any Buildium endpoint: the tool for writes.

    For reads use buildium_get, which is read-only and so can be approved
    once.

    Write guardrails apply — see buildium_health for the active mode. In the
    default 'fixtures' mode, every name in a create payload must carry the
    fixture prefix, nested ones included; a create whose payload has no name
    field at all is allowed against the sandbox but refused against production,
    since nothing on it could carry the prefix. Updates and deletes only work
    on records created this session, and off the sandbox so do creates under
    an existing record, such as a lease renewal. Also refused off the sandbox:
    fields the endpoint does not declare, and anything that would message real
    people.

    Every write is recorded with what it replaced. `change` in the result has
    its ID, and says whether buildium_undo_change can reverse it. Most creates
    cannot be: Buildium's API has no delete for them.
    """
    return await _call(get_runtime(), method, path, query, body, fields,
                       confirm=confirm, all_pages=all_pages, count_only=count_only)


async def _call(
    rt: Runtime, method: str, path: str, query: dict[str, Any] | None,
    body: dict[str, Any] | list[Any] | None, fields: list[str] | None, *,
    confirm: bool, all_pages: bool, count_only: bool,
) -> dict[str, Any]:
    """What buildium_get and buildium_call_endpoint share: spec lookup, the
    write guard, pagination, and fixture tracking."""
    resolved = rt.index.resolve_path(method, path)
    others = rt.index.methods_at(path) if resolved is None else []
    if others:
        return {"ok": False,
                "error": f"Buildium has no {method.upper()} for {path}; it has "
                         f"{', '.join(others)}."}
    if resolved is None or "{" in resolved[1]:
        return {
            "ok": False,
            "error": f"{method.upper()} {path} is not in the Buildium spec. An ID in "
                     "a path must be a plain number, and query parameters go in "
                     "`query`, not in the path.",
            "did_you_mean": [e.brief() for e in rt.index.search(path, limit=5)],
        }
    endpoint, request_path = resolved

    if method.upper() == "PATCH" and isinstance(body, list):
        body = changes.plain_patch(body)
        if body is None:
            return _err(InvalidArgument(
                "Give the fields to change as an object, such as {\"Memo\": \"new\"}. It is sent "
                "as the JSON Patch Buildium wants. Of operations, only adding, replacing and "
                "removing a whole field can be checked and recorded."))

    # Guards and tracking operate on the concrete path — the templated spec path
    # has no record ID in it, so ownership could never be established from it.
    try:
        check_write(method, request_path, body, rt.tracker, confirm=confirm,
                    declared_names=rt.index.name_fields(endpoint),
                    unknown_field=rt.index.unknown_field(endpoint, body))
    except GuardViolation as exc:
        return _err(exc)

    query, problem = rt.index.check_query(endpoint, query)
    if problem:
        return _err(InvalidArgument(problem))
    result = await _send(rt, endpoint, method.upper(), request_path, query, body, fields,
                         all_pages=all_pages, count_only=count_only)
    note = query_note(method, endpoint.path, query)
    if note and result["ok"]:
        result["query_note"] = note
    return result


async def _send(
    rt: Runtime, endpoint: Endpoint, method: str, request_path: str,
    query: dict[str, Any], body: Any, fields: list[str] | None, *,
    all_pages: bool, count_only: bool,
) -> dict[str, Any]:
    """The request itself, once everything about it has been checked."""
    # Where the spec declares no offset there are no pages to follow.
    pages = "offset" in endpoint.query_params

    if (all_pages or count_only) and method != "GET":
        flag = "count_only" if count_only else "all_pages"
        return {"ok": False,
                "error": f"{flag} applies to GET only; "
                         f"{method} returns a single result."}

    if count_only:
        return await _count_all(rt, request_path, query, pages=pages)

    if all_pages:
        try:
            scan = await rt.client.scan(
                request_path, query, start=int(query.get("offset", 0)), pages=pages,
                max_records=MAX_AUTO_RECORDS)
        except BuildiumError as exc:
            return _err(exc)
        out = {"ok": True, "count": len(scan.records), **_completeness(scan),
               **_page_position(scan), "pages_followed": True}
        if scan.total is not None:
            out["total_count"] = scan.total
        return _with_data(out, scan.records, fields)

    change = None
    try:
        if method == "GET" or is_download_request_path(request_path):
            resp = await rt.client.request(method, request_path, query=query, body=body)
        else:
            async with rt.changes.lock(request_path):
                resp, change = await _write(rt, method, request_path, query, body)
    except (BuildiumError, NotRecorded) as exc:
        return _err(exc)

    # A web page is no answer to anything. Other text is not one to a read; to a
    # write it is a reply that could not be parsed, and the write happened.
    if isinstance(resp.data, str) and (method == "GET" or resp.data.lstrip().startswith("<")):
        return {**_err(rt.client.not_json(request_path, resp.status, method)),
                **({"change": change} if change else {})}

    # A list is one page of a collection. Say so, or 50 of 240 leases reads as
    # all of them.
    if method == "GET" and isinstance(resp.data, list):
        if pages or resp.total is not None:
            page = _list_result(resp.data, int(query.get("limit", DEFAULT_PAGE_SIZE)),
                                int(query.get("offset", 0)), fields, total=resp.total)
        else:
            everything = len(resp.data)
            page = _list_result(resp.data, everything, 0, fields, total=everything)
        return {"ok": True, "status": resp.status, **page}

    out = {"ok": True, "status": resp.status}
    if change:
        out["change"] = change
    return _with_data(out, resp.data, fields)


# What Buildium returns when a request names no limit.
DEFAULT_PAGE_SIZE = 50


@mcp.tool(name="buildium_created_fixtures", annotations=LOCAL_ONLY)
@_guarded
def created_fixtures() -> dict[str, Any]:
    """List records created during this session, grouped by collection. These are
    the only records that updates and deletes are permitted against in 'fixtures'
    mode. Also appended to a file, named in `log`, so they can be cleaned up
    after the process is gone."""
    rt = get_runtime()
    log = rt.config.artifact_log
    return {"ok": True, "created": rt.tracker.summary(), "log": str(log) if log else None}


# ---------------------------------------------------------------------------
# Changes — what each write replaced, and putting it back
# ---------------------------------------------------------------------------


# In the sandbox, one edit in ten that came within a second or so of another to the
# same record was answered with a 200 and dropped.
UNDO_RETRIES = 2
UNDO_RETRY_S = 2.0


async def _read_state(rt: Runtime, path: str, query: dict[str, Any]) -> Any:
    """A record as it is now, whole, or None if there is none."""
    resolved = rt.index.resolve_path("GET", path)
    try:
        if resolved and rt.index.shape(rt.index.reply_schema(resolved[0]))[1] is not None:
            # A list comes fifty at a time unless its pages are followed.
            scan = await rt.client.scan(path, query, max_records=MAX_SCAN_RECORDS,
                                        pages="offset" in resolved[0].query_params)
            if not scan.complete:
                raise BuildiumError(f"GET {path} could not be read in full: "
                                    f"{scan.stopped or 'it changed during the read'}.")
            return scan.records
        resp = await rt.client.request("GET", path, query=query)
    except BuildiumError as exc:
        if exc.status == 404:
            return None
        raise
    if isinstance(resp.data, str):
        raise rt.client.not_json(path, resp.status)
    if isinstance(resp.data, dict) and path.endswith("/meterreadings/summary"):
        return changes.readings_of(resp.data, query.get("readingdate"))
    if isinstance(resp.data, dict) and re.search(r"/inventoryasset/\d+$", path):
        return await _with_owner(rt, resp.data)
    return resp.data


async def _with_owner(rt: Runtime, asset: dict[str, Any]) -> dict[str, Any]:
    """An asset, with whose it is as a request says it. A reading has only the
    property's ID, which does not say whether that is a rental's."""
    if asset.get("EntityId") or not asset.get("PropertyId"):
        return asset
    try:
        await rt.client.request("GET", f"/v1/rentals/{asset['PropertyId']}")
        kind = "Rental"
    except BuildiumError as exc:
        if exc.status != 404:
            return asset
        kind = "Association"
    return {**asset, "EntityType": kind, "EntityId": asset["PropertyId"]}


async def _keep_file(rt: Runtime, path: str, record: Any) -> str | None:
    """Copy a file that is about to be deleted. None if it is only a link."""
    if isinstance(record, dict) and record.get("Provider") in ("YouTube", "Vimeo"):
        return None
    for ending in ("downloadrequest", "downloadrequests"):
        request = f"{path}/{ending}"
        if rt.index.resolve_path("POST", request):
            data, _type = await rt.client.download_file(request)
            return changes.keep_file(record, data)
    raise BuildiumError(f"Buildium has no way to download {path}, to keep a copy.")


async def _write(
    rt: Runtime, method: str, path: str, query: dict[str, Any], body: Any, *,
    upload: tuple[bytes, str] | None = None, undoes: str | None = None,
    expected: Any = None,
) -> tuple[Any, dict[str, Any]]:
    """Send one write, recorded on both sides. The caller holds the record's lock.

    Returns the reply and what to say about the change. `upload` is a file's
    bytes and name; then `body` is its metadata, and the reply a dict. An undo
    passes the record it looked at as `expected`, and is not sent if somebody
    has changed it in the meantime.
    """
    async def send() -> Any:
        if upload is not None:
            return await rt.client.upload_file(path, body, *upload)
        return await rt.client.request(method, path, query=query, body=body)

    log = rt.changes
    log.ensure_usable()
    if log.off:
        reply = await send()
        _remember(rt, method, path, body, reply)
        return reply, {"undo": "not recorded, because BUILDIUM_CHANGE_LOG is off"}

    entry: dict[str, Any] = {"method": method, "path": path, "query": query, "body": body}
    if undoes:
        entry["undoes"] = undoes
    state = changes.state_path(rt.index, method, path)
    state_query = changes.state_query(method, path, query, body)
    # Readings given another day.
    after_query = changes.state_query(method, path, {}, body)
    moved_to = after_query if after_query != state_query else {}
    if state:
        try:
            before = await _read_state(rt, state, state_query)
            if moved_to and await _read_state(rt, state, moved_to) is not None:
                raise BuildiumError(
                    f"{moved_to['readingdate']} already has readings, which this would replace. "
                    "Change that day's instead.")
            if before is None and not changes.may_be_absent(method, path):
                raise BuildiumError(f"GET {state} found nothing.", status=404)
            if expected is not None:
                _refuse_if_changed(changes.edited_differences(
                    rt.index, {"method": method, "path": path, "state_path": state,
                               "body": body}, expected, before))
            if method == "DELETE" and changes.is_stored_file(path):
                entry["saved_file"] = await _keep_file(rt, path, before)
        except (BuildiumError, OSError) as exc:
            raise NotRecorded(
                f"Not sent: what {method} {path} would replace could not be read or kept "
                f"first, so it could not be undone. {exc}",
                status=getattr(exc, "status", None)) from exc
        entry.update(state_path=state, state_query=state_query, before=before)

    change_id = log.begin(entry)
    try:
        reply = await send()
    except BuildiumError as exc:
        result = changes.UNKNOWN if exc.uncertain else changes.FAILED
        problem = log.finish(change_id, {"result": result, "status": exc.status,
                                         "error": str(exc),
                                         **({"physical_file_name": exc.physical_file_name}
                                            if exc.physical_file_name else {})})
        if exc.uncertain or problem:
            exc.change = {"id": change_id, "result": result,
                          **({"warning": problem} if problem else {})}
        if entry.get("saved_file") and not exc.uncertain:
            changes.drop_file(entry["saved_file"])
        raise
    except BaseException:  # cancelled, say, with the request already out
        log.finish(change_id, {"result": changes.UNKNOWN})
        raise

    # At once, before anything else can go wrong: Buildium has answered, and for
    # a create this is the only place the new ID exists.
    _remember(rt, method, path, body, reply)
    outcome = _outcome(rt, method, path, body, reply)
    if moved_to:
        outcome["after_query"] = moved_to
    problem = log.finish(change_id, outcome)
    look = outcome.get("created_path") or (state if method != "DELETE" else None)
    if look and rt.index.resolve_path("GET", look):
        # Read back, not taken from the reply: an undo compares the record with
        # this, and the two must have been read the same way.
        try:
            after = await _read_state(rt, look, moved_to or state_query)
            seen = {"after": after} if after is not None else {
                "after_error": f"GET {look} found nothing right after the change."}
        except BuildiumError as exc:
            seen = {"after_error": str(exc)}
        problem = log.finish(change_id, seen) or problem
        outcome.update(seen)
    change = {"id": change_id, "host": rt.config.host, "account": log.account,
              **entry, **outcome}
    if not undoes and not problem and outcome["result"] == changes.DONE and (
            changes.left_no_trace(rt.index, change)):
        problem = ("Buildium answered that this was done, but the record reads the same as "
                   "before. It sometimes drops an edit that follows another closely. Look at "
                   "the record before relying on it.")
    return reply, {"id": change_id, **_undo_outlook(rt, change),
                   **({"warning": problem} if problem else {})}


def _remember(rt: Runtime, method: str, path: str, body: Any, reply: Any) -> None:
    """Note anything created, so updates and deletes on it are permitted later.
    Some creates, a lease charge among them, are answered with a list."""
    if method != "POST" or not isinstance(reply, Response):
        return
    for made in reply.data if isinstance(reply.data, list) else [reply.data]:
        if isinstance(made, dict):
            rt.tracker.record(path, made.get("Id"), body)


def _outcome(rt: Runtime, method: str, path: str, body: Any, reply: Any) -> dict[str, Any]:
    """What to record about a write as soon as it is answered."""
    if not isinstance(reply, Response):
        return {"result": changes.DONE, "status": reply.get("storage_status"),
                "physical_file_name": reply.get("physical_file_name")}
    data = reply.data
    out: dict[str, Any] = {"result": changes.DONE, "status": reply.status}
    if isinstance(data, str) and data.lstrip().startswith("<"):
        out["result"] = changes.UNKNOWN
    if path.endswith("/uploads"):
        # The rest of a ticket is a signed URL, which is a credential.
        if isinstance(data, dict):
            out["physical_file_name"] = data.get("PhysicalFileName")
    elif method == "POST":
        out["after"] = data
        created = changes.created_path(rt.index, path, body, data)
        if created:
            out["created_path"] = created
    return out


def _refuse_if_changed(later: list[tuple[str, Any, Any]], by: str | None = None) -> None:
    if later:
        fields = ", ".join(f for f, _a, _b in later[:8])
        raise CannotUndo(
            f"The record has been changed since: {fields}. Undoing would discard that too. "
            + (f"This server made a later change to it, {by}: undo that one first, or "
               if by else "") +
            "buildium_list_changes with this change_id shows the old values, to put back "
            "the ones you want with an ordinary edit.")


def _later_change(rt: Runtime, change: dict[str, Any]) -> str | None:
    """The newest change to the same record that still stands."""
    recorded, _unreadable = rt.changes.read()
    ids = [c["id"] for c in recorded]
    for c in reversed(recorded[ids.index(change["id"]) + 1:]):
        if (c["path"] == change["path"] and c["result"] == changes.DONE
                and not c.get("undone_by") and not c.get("undoes")):
            return c["id"]
    return None


def _wrong_account(rt: Runtime, change: dict[str, Any]) -> str | None:
    if change["host"] != rt.config.host:
        return (f"This change was made on {change['host']}, and this server is now connected "
                f"to {rt.config.host}.")
    if change["account"] != rt.changes.account:
        return ("This change was made with a different Buildium client ID, so it may be "
                "another account's record. Connect with that one to undo it.")
    return None


def _undo_outlook(rt: Runtime, change: dict[str, Any]) -> dict[str, Any]:
    """Whether a change can be undone, for the result of making it."""
    if change.get("undone_by"):
        return {"undo": f"already undone, by {change['undone_by']}"}
    elsewhere = _wrong_account(rt, change)
    if elsewhere:
        return {"undo": f"not available: {elsewhere}"}
    try:
        _refuse_second_recreation(change)
        plan = changes.plan_undo(rt.index, change)
    except CannotUndo as exc:
        return {"undo": f"not available: {exc}"}
    out: dict[str, Any] = {"undo": "available"}
    if plan.not_restorable:
        out["not_restorable"] = plan.not_restorable
    return out


@mcp.tool(name="buildium_list_changes", annotations=LOCAL_ONLY)
@_guarded
def list_changes(
    change_id: Annotated[str | None, Field(description="One change, with the record before and after it. Omit for the list.")] = None,
    limit: Annotated[int, Field(ge=1, le=500, description="Most changes to list.")] = 20,
    since: Annotated[str | None, Field(description="Only changes made on or after this date, written 2026-12-24.")] = None,
) -> dict[str, Any]:
    """List the changes this server has made in Buildium, newest first: what was
    sent, whether it worked, and whether it can be undone.

    Covers earlier sessions too. A result of "unknown" means Buildium never
    answered properly, so the change may or may not have happened. Reads only
    the log on this machine; edits made in Buildium itself are not in it.
    """
    rt = get_runtime()
    try:
        _log_or_refuse(rt)
        if change_id:
            return {"ok": True, "change": _detail(rt, rt.changes.get(change_id))}
    except (CannotUndo, NotRecorded) as exc:
        return _err(exc)
    if since and not re.fullmatch(r"\d{4}-\d\d-\d\d", since):
        return _err(InvalidArgument(f"{since!r} is not a date. Write it like 2026-12-24."))
    recorded, unreadable = rt.changes.read()
    # Days as they were here, not in the log's UTC.
    recorded = [c for c in recorded if not since or changes.local_day(c["ts"]) >= since]
    rows = [{"id": c["id"], "when": c["ts"], "host": c["host"],
             "what": f"{c['method']} {c['path']}",
             "name": changes.name_of(c.get("before")) or changes.name_of(c.get("body")),
             "result": c["result"], **_changed_fields(rt, c), **_undo_outlook(rt, c),
             **{k: c[k] for k in ("undoes", "undone_by") if c.get(k)}}
            for c in reversed(recorded[-limit:])]
    out = {"ok": True, "total": len(recorded), "changes": rows, "log": str(rt.changes.path)}
    if unreadable:
        out["unreadable_lines"] = unreadable
    return out


def _log_or_refuse(rt: Runtime) -> None:
    if rt.changes.off:
        raise CannotUndo("BUILDIUM_CHANGE_LOG is off, so changes are not recorded.")
    rt.changes.ensure_usable()


def _changed_fields(rt: Runtime, change: dict[str, Any]) -> dict[str, list[str]]:
    """The names of the fields an edit changed, if it was read before and after."""
    if change.get("before") is None or change.get("after") is None:
        return {}
    found = changes.edited_differences(rt.index, change, change["before"], change["after"])
    return {"changed": [name for name, _a, _b in found][:12]}


def _detail(rt: Runtime, change: dict[str, Any]) -> dict[str, Any]:
    out = {**changes.presentable(change), **_undo_outlook(rt, change)}
    del out["account"]  # a fingerprint; `host` is what means something
    if change.get("saved_file"):
        out["saved_file"] = str(paths.deleted_files_dir() / change["saved_file"])
    if change.get("before") is not None and change.get("after") is not None:
        out["changed"] = _listed(change, changes.differences(
            change["before"], change["after"]), "before", "after")
    return out


def _listed(change: dict[str, Any], found: list[tuple[str, Any, Any]], first: str,
            second: str) -> list[dict[str, Any]]:
    """Differences in what `change` was made to, for a result."""
    bank = "/bankaccounts" in change["path"]
    out = []
    for name, a, b in found:
        leaf = re.split(r"[.\[\]]+", name)[-1]
        out.append({"field": name, first: changes.presentable(a, leaf, bank),
                    second: changes.presentable(b, leaf, bank)})
    return out


@mcp.tool(name="buildium_undo_change", annotations=WRITE_CAPABLE)
@_guarded
async def undo_change(
    change_id: Annotated[str, Field(description="The change's ID, from buildium_list_changes or the `change` in a write's result.")],
    confirm: Annotated[bool, Field(description="False shows what undoing would do and sends nothing. True does it.")] = False,
) -> dict[str, Any]:
    """Undo one change this server made, by putting back what it replaced.

    Call it without confirm first and show the user what it would restore. An
    edit is undone by writing the old values, a create by deleting the record
    where Buildium allows that, a delete by creating the record again under a
    new ID.

    Refused if the record has changed since, because undoing would discard that
    too, and if the change was made in another Buildium account. The same write
    guardrails apply as to any write, and an undo is itself recorded and can be
    undone.
    """
    rt = get_runtime()
    try:
        _log_or_refuse(rt)
        if not confirm:
            return await _undo(rt, change_id, confirm)
        path = rt.changes.get(change_id)["path"]
        async with rt.changes.lock(path):
            async with rt.changes.sole_undo():
                return await _undo(rt, change_id, confirm)
    except (CannotUndo, GuardViolation, NotRecorded, BuildiumError) as exc:
        return _err(exc)


def _refuse_second_recreation(change: dict[str, Any]) -> None:
    """A deleted record comes back under a new ID, so nothing at the old address
    says that it has. Only the log does."""
    if change["method"] != "DELETE" or not changes.returns_elsewhere(change["path"]):
        return
    if change.get("gone_again_by"):
        raise CannotUndo("The record was brought back and then deleted again, by "
                         f"{change['gone_again_by']}. Undo that one.")
    if change.get("undo_unanswered"):
        raise CannotUndo(f"An earlier undo, {change['undo_unanswered']}, never got an answer, so "
                         "the record may be back under a new ID. Look for it in Buildium. If it "
                         "is not there, create it again from what is under `before`.")


def _undone(change: dict[str, Any]) -> str:
    return (f"This change was already undone, by {change['undone_by']}. Undo that one to bring "
            "it back.")


async def _undo(rt: Runtime, change_id: str, confirm: bool) -> dict[str, Any]:
    change = rt.changes.get(change_id)
    elsewhere = _wrong_account(rt, change)
    if elsewhere:
        raise CannotUndo(elsewhere)
    # For an edit, the record itself says whether the undo took. Nothing does for a
    # record made again under another ID.
    if change.get("undone_by") and (
            change["method"] == "DELETE" or not change.get("state_path")):
        raise CannotUndo(_undone(change))
    _refuse_second_recreation(change)

    changes.plan_undo(rt.index, change)  # the reason it cannot be, before any request
    now, notes = await _state_to_undo(rt, change)
    plan = changes.plan_undo(rt.index, change, now)
    if plan.find_upload is not None:
        plan.path = await _find_upload(rt, plan.path, plan.find_upload)
    upload = None
    if plan.saved_file:
        upload = changes.kept_file(plan.saved_file)
        plan.body = {**(plan.body or {}), "FileName": upload[1]}

    resolved = rt.index.resolve_path(plan.method, plan.path)
    if resolved is None:
        raise CannotUndo(f"Buildium has no {plan.method} for {plan.path}.")
    check_write(plan.method, plan.path, plan.body, rt.tracker, confirm=True,
                declared_names=rt.index.name_fields(resolved[0]),
                unknown_field=rt.index.unknown_field(resolved[0], plan.body))

    before = change.get("before")
    edit = plan.method in ("PUT", "PATCH") or changes.is_upsert(plan.path)
    out: dict[str, Any] = {"ok": True, "applied": False,
                           "undoing": f"{change['method']} {change['path']}"}
    if edit:
        lost = plan.not_restorable
        out["restores"] = _listed(
            change, [d for d in changes.edited_differences(rt.index, change, now, before)
             if d[0] not in lost], "now", "restored_to")
    elif plan.method == "DELETE" and now is not None:
        out["deletes"] = changes.presentable(now)
    notes += plan.notes
    if notes:
        out["notes"] = notes
    if plan.not_restorable:
        out["not_restored"] = plan.not_restorable
    if not confirm:
        out["would_send"] = {"method": plan.method, "path": plan.path, "query": plan.query,
                             "body": changes.presentable(plan.body)}
        out["next"] = "Nothing was sent. Call again with confirm=true to do this."
        return out

    switch = plan.path.endswith("activationrequest")

    def is_back(state: Any) -> bool:
        if switch:
            return state.get("IsActive") == before.get("IsActive")
        return not changes.edited_differences(rt.index, change, state, before)

    # What a second try could bring back. Not a field the undo knows it cannot.
    lost = {name.split(".")[0].split("[")[0].split(" ")[0] for name in plan.not_restorable}
    worth_it = now is not None and not is_back(now) and (switch or edit and any(
        re.split(r"[.\[]", d["field"])[0] not in lost for d in out["restores"]))

    def ignored(done: dict[str, Any]) -> bool:
        """Buildium took it, and the record is as it was a moment ago."""
        after = done.get("after")
        if not worth_it or done["result"] != changes.DONE or after is None:
            return False
        if switch:
            return not is_back(after)
        return not changes.edited_differences(rt.index, change, now, after)

    for attempt in range(1 + UNDO_RETRIES):
        if attempt:
            await asyncio.sleep(UNDO_RETRY_S)
        try:
            reply, made = await _write(rt, plan.method, plan.path, plan.query, plan.body,
                                       upload=upload, undoes=change_id, expected=now)
        except (BuildiumError, NotRecorded, CannotUndo) as exc:
            if not attempt:
                raise
            # The try before was accepted and not made. This one may have worked
            # without saying so, or that one after all.
            state = await _read_state(rt, change["state_path"], change.get("after_query")
                                      or change.get("state_query") or {})
            if state is None or not is_back(state):
                exc.args = (f"Buildium accepted this undo and did not make it, and then: {exc}",)
                raise
            worked = (getattr(exc, "change", None) or made)["id"]
            rt.changes.finish(worked, {"result": changes.DONE, "after": state})
            out.update(applied=True, change={"id": worked, "undo": "available"},
                       matches_original=True)
            return out
        done = rt.changes.get(made["id"])
        if not ignored(done):
            break
        rt.changes.finish(made["id"], {"result": changes.IGNORED})
    else:
        raise CannotUndo(f"Buildium accepted this {1 + UNDO_RETRIES} times and the record did "
                         "not change. Try again later, or put it back in Buildium itself.")
    if done["result"] != changes.DONE:
        return {**_err(rt.client.not_json(plan.path, reply.status, plan.method)),
                "change": {"id": made["id"], "result": done["result"]}}
    out.update(applied=True, change=made)
    if isinstance(reply, Response) and plan.method == "POST" and isinstance(reply.data, dict):
        out["new_id"] = reply.data.get("Id")
    if switch and done.get("after"):
        out["matches_original"] = done["after"].get("IsActive") == before.get("IsActive")
    if edit:
        if "after_error" in done:
            out.setdefault("notes", []).append(
                "Buildium accepted this, but the record could not be read afterwards to check it.")
            return out
        # Of a PATCH too the whole record, or a field it did not name would be
        # said to be back when it is not.
        left = changes.edited_differences(rt.index, change, done.get("after"), before,
                                          whole=True)
        out["matches_original"] = not left
        if not left and plan.not_restorable:
            out["matches_original"] = "as far as Buildium shows; see not_restored"
        if left:
            out["still_different"] = _listed(change, left, "now", "original")
    return out


async def _state_to_undo(rt: Runtime, change: dict[str, Any]) -> tuple[Any, list[str]]:
    """The record as it is now, having checked that the change still stands and
    nothing has been done to it since."""
    method, path = change["method"], change["path"]
    look = change.get("state_path") or change.get("created_path")
    if not look or not rt.index.resolve_path("GET", look):
        return None, []
    now = await _read_state(
        rt, look, change.get("after_query") or change.get("state_query") or {})
    before, after = change.get("before"), change.get("after")
    done = change["result"] == changes.DONE

    if method == "DELETE":
        if now is not None:
            raise CannotUndo("The record is there, so the delete never took effect or has "
                             "been reversed already.")
        return None, []
    if now is None and (after is not None or before is not None):
        raise CannotUndo("The record is no longer there.")
    if change.get("undone_by") and ("after" not in change or changes.edited_differences(
            rt.index, change, after, now)):
        raise CannotUndo(_undone(change))  # else Buildium took the undo and ignored it
    if change.get("state_path") and not changes.edited_differences(
            rt.index, change, before, now):
        hidden = changes.hidden_fields(rt.index, change)
        if hidden and done:
            raise CannotUndo("Everything Buildium shows is as it was before this change, so there "
                             f"is nothing to put back. It does not show {', '.join(hidden)} in "
                             "full, which the change may have altered.")
        raise CannotUndo("The record is as it was before this change, so the change never took "
                         "effect or has been reversed already.")
    if path.endswith("activationrequest"):
        return now, []  # only whether it is active is being put back
    if not done or "after" not in change:
        notes = ["What this change left behind was not recorded, so it cannot be told "
                 "apart from later edits. Check that nothing listed here is somebody "
                 "else's work."]
        theirs = changes.strangers(rt.index, change, now)
        if theirs:
            notes.append(f"{', '.join(theirs)}: neither what was there before nor what this "
                         "change sent, so probably somebody else's.")
        return now, notes
    _refuse_if_changed(changes.edited_differences(rt.index, change, after, now)
                       if change.get("state_path") else
                       changes.created_differences(rt.index, change, after, now),
                       by=_later_change(rt, change))
    return now, []


async def _find_upload(rt: Runtime, folder: str, name: str) -> str:
    """The address of an uploaded file. Buildium answers an upload with the name
    it stores the file under, not with an ID."""
    rows = await _read_state(rt, folder, {})
    for row in rows if isinstance(rows, list) else []:
        if name and row.get("PhysicalFileName") == name:
            return f"{folder}/{row['Id']}"
    raise CannotUndo("The uploaded file is not listed there. Buildium can take several "
                     "minutes to list an upload, so try again later. Otherwise it has been "
                     "deleted already.")


# ---------------------------------------------------------------------------
# Files — Buildium's two-step signed-URL flow
# ---------------------------------------------------------------------------


def _upload_refusal(source: Path) -> str | None:
    """Why this local file must not be uploaded, or None.

    The upload tool reads any file it is pointed at, and an instruction
    planted in Buildium data can do the pointing. This refuses the places
    credentials live: hidden files and folders (~/.ssh, ~/.aws, .env), files
    named *.env, and this server's own configuration and logs. It is a
    denylist, so it narrows the risk rather than closing it; KNOWN-LIMITATIONS
    says so.
    """
    resolved = source.resolve()
    hidden = [part for part in resolved.parts if part.startswith(".")]
    if hidden:
        return (f"{hidden[0]!r} is hidden, and hidden files and folders are "
                "where credentials live (~/.ssh, ~/.aws, .env)")
    if resolved.suffix.lower() == ".env":
        return "files named *.env hold credentials"
    # Compared as files, not as strings: on macOS another case, or a path
    # through /System/Volumes/Data, names the same file and resolves unchanged.
    config = get_runtime().config
    for own in (*paths.env_file_candidates(), config.run_log, config.artifact_log,
                config.change_log):
        if own is not None and _same_file(resolved, own):
            return "it is one of this server's own .env or log files"
    for folder in (paths.config_dir(), paths.state_dir()):
        folder = folder.expanduser()
        if any(_same_file(parent, folder) for parent in resolved.parents) or (
                # A second name for a file in there is a hard link.
                resolved.stat().st_nlink > 1 and folder.is_dir()
                and any(_same_file(resolved, f) for f in folder.rglob("*"))):
            return f"it is inside {folder}, where this server keeps its own configuration and logs"
    return None


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b.expanduser())
    except OSError:
        return False


@mcp.tool(name="buildium_upload_file", annotations=WRITE_CAPABLE)
@_guarded
async def upload_file(
    file_path: Annotated[str, Field(description="Path to the file on this machine. Hidden files, *.env files and this server's own configuration are refused.")],
    title: Annotated[str, Field(description="The file's title in Buildium. In 'fixtures' write mode it must start with the fixture prefix (see buildium_health). Only /v1/files/uploads keeps one; not_sent in the result lists what another upload path does not take.")],
    category_id: Annotated[int, Field(description="File category, from GET /v1/files/categories. Buildium rejects the upload without a real one.")],
    entity_type: Annotated[str, Field(description="What the file is attached to: Rental, Lease, Tenant, Vendor, Association, RentalOwner, RentalUnit, and so on.")] = "Rental",
    entity_id: Annotated[int | None, Field(description="The ID of that record.")] = None,
    description: Annotated[str | None, Field(description="Optional description stored with the file.")] = None,
    upload_path: Annotated[str, Field(description='For a file belonging to a bill, check or task history, that resource\'s own uploads path, e.g. "/v1/bills/123/files/uploads". Only Buildium\'s seven upload endpoints are accepted.')] = "/v1/files/uploads",
) -> dict[str, Any]:
    """Upload a local file to Buildium, handling both steps of its upload flow.

    Bytes do not travel through the Buildium API. Buildium issues a short-lived
    AWS presigned PUT URL, and the file is sent there directly. Doing that by
    hand with buildium_call_endpoint does not work — it would post the
    metadata and hand you a URL it cannot then PUT to. Use this instead.
    """
    rt = get_runtime()
    if not is_upload_request_path(upload_path if upload_path.startswith("/")
                                  else "/" + upload_path):
        return {
            "ok": False,
            "error": f"{upload_path!r} is not one of Buildium's upload-request "
                     "endpoints (…/files/uploads or …/images/uploads with numeric "
                     "ids). This tool only starts uploads; use "
                     "buildium_call_endpoint for other requests.",
        }
    source = Path(file_path).expanduser()
    if not source.is_file():
        return {"ok": False, "error": f"No file at {source}"}
    refusal = _upload_refusal(source)
    if refusal:
        return {"ok": False,
                "error": f"Refusing to upload {source}: {refusal}. Copy the file "
                         "somewhere ordinary first if it really belongs in Buildium."}

    metadata: dict[str, Any] = {
        "EntityType": entity_type,
        "FileName": source.name,
        "Title": title,
        "CategoryId": category_id,
    }
    if entity_id is not None:
        metadata["EntityId"] = entity_id
    if description:
        metadata["Description"] = description

    # Only what this endpoint takes. The one for a bill has no Title, so a
    # prefix in one would identify nothing.
    resolved = rt.index.resolve_path("POST", upload_path)
    assert resolved is not None, "an upload path is always in the spec"
    endpoint, upload_path = resolved
    not_sent = sorted(name for name in metadata
                      if rt.index.unknown_field(endpoint, {name: metadata[name]}))
    metadata = {name: value for name, value in metadata.items() if name not in not_sent}
    # Images require it. Off, so that an upload never publishes anything.
    if rt.index.unknown_field(endpoint, {"ShowInListing": False}) is None:
        metadata["ShowInListing"] = False

    try:
        check_write("POST", upload_path, metadata, rt.tracker, confirm=False,
                    declared_names=rt.index.name_fields(endpoint))
    except GuardViolation as exc:
        return _err(exc)

    try:
        payload = source.read_bytes()
    except OSError as exc:
        return {"ok": False, "error": f"Could not read {source}: {exc}"}

    try:
        async with rt.changes.lock(upload_path):
            result, change = await _write(rt, "POST", upload_path, {}, metadata,
                                          upload=(payload, source.name))
    except (BuildiumError, NotRecorded) as exc:
        return _err(exc)
    return {"ok": True, **result, "title": metadata.get("Title"), "change": change,
            "note": "Buildium lists a new file after anything from seconds to several minutes. "
                    "Do not upload it again because it is not there yet.",
            **({"not_sent": not_sent} if not_sent else {})}


_TAKEN = "{} already exists. Pass overwrite=true to replace it, or choose another name."


class _DownloadRefused(ValueError):
    """The requested save location is outside the download folder."""


def _download_target(save_to: str | None, default_name: str) -> Path:
    """Where to write a download: always inside paths.download_dir().

    A relative save_to is taken relative to that folder, not to the process
    working directory, which for the Claude Desktop extension is the
    extension's own install folder. Symlinks are resolved before the check, so
    a link inside the folder cannot point the write somewhere else.
    """
    root = paths.download_dir().expanduser()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = root.resolve()
    wanted = Path(save_to).expanduser() if save_to else Path(default_name)
    target = wanted if wanted.is_absolute() else root / wanted
    if target.is_dir():
        target = target / default_name
    target = target.resolve()
    if not target.is_relative_to(root) or target == root:
        raise _DownloadRefused(
            f"{target} is outside the download folder {root}. Downloads are "
            "confined to that folder so that nothing in Buildium can direct a "
            "write elsewhere on this machine. Pass a name or a path inside it, "
            "or set BUILDIUM_DOWNLOAD_DIR to move the folder."
        )
    return target


def _write_download(target: Path, data: bytes, overwrite: bool) -> None:
    """Create the file owner-only, refusing to replace one unless asked.

    O_EXCL makes "does it exist" and "create it" a single step, and refuses a
    symlink sitting at the name as well as a file. O_NOFOLLOW does the same
    for the final component when overwriting.
    """
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    flags |= os.O_TRUNC if overwrite else os.O_EXCL
    fd = os.open(target, flags, 0o600)
    paths.make_private(fd)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def _default_download_name(file_id: int, content_type: str) -> str:
    base = content_type.split(";", 1)[0].strip().lower()
    return f"buildium-file-{file_id}{mimetypes.guess_extension(base) or ''}"


@mcp.tool(name="buildium_download_file", annotations=WRITE_CAPABLE)
@_guarded
async def download_file(
    file_id: Annotated[int, Field(description="The file's ID, from GET /v1/files.")],
    save_to: Annotated[str | None, Field(description="A file name, or a path inside the download folder; relative paths are taken relative to it. Omit to save as buildium-file-<id> with an extension from the content type.")] = None,
    download_path: Annotated[str | None, Field(description='For a file belonging to a bill, check or task history, that resource\'s own download path, e.g. "/v1/bills/123/files/456/downloadrequest". Only Buildium\'s seven download endpoints are accepted.')] = None,
    overwrite: Annotated[bool, Field(description="Replace a file that already exists at that name.")] = False,
) -> dict[str, Any]:
    """Download a Buildium file to this machine, handling both steps.

    Buildium issues a download URL that expires after five minutes and serves
    the bytes from separate storage, so this cannot be done with
    buildium_get.

    Files are written only inside the download folder — ~/Downloads/Buildium
    unless BUILDIUM_DOWNLOAD_DIR moves it; buildium_health reports where. An
    existing file is never replaced unless overwrite is true.

    Note this is refused when the server runs in production-readonly mode:
    Buildium models a download request as a POST, and that mode blocks every
    POST at the transport layer without exception. Reading file *metadata* via
    GET /v1/files/{id} still works.
    """
    rt = get_runtime()
    path = download_path or f"/v1/files/{file_id}/downloadrequest"
    if not path.startswith("/"):
        path = "/" + path
    if not is_download_request_path(path):
        return {
            "ok": False,
            "error": f"{path!r} is not one of Buildium's download-request "
                     "endpoints (…/downloadrequest or …/downloadrequests with "
                     "numeric ids). This tool only fetches files; use "
                     "buildium_get for other reads.",
        }

    # Checked before anything is fetched, so a location that cannot be used
    # costs no request.
    try:
        target = _download_target(save_to, _default_download_name(file_id, ""))
        taken = target.exists()
        # Folders below the download folder are made when writing.
        folder = next(p for p in target.parents if p.exists())
        if not folder.is_dir() or not os.access(folder, os.W_OK):
            raise NotADirectoryError(f"{folder} is not a folder this server can write to")
    except _DownloadRefused as exc:
        return {"ok": False, "error": str(exc)}
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "error": f"Cannot save to {save_to or paths.download_dir()}: "
                                      f"{exc}"}
    if taken and save_to and not overwrite:
        return {"ok": False, "error": _TAKEN.format(target)}

    try:
        data, content_type = await rt.client.download_file(path)
    except BuildiumError as exc:
        return _err(exc)

    try:
        target = _download_target(save_to, _default_download_name(file_id, content_type))
        _write_download(target, data, overwrite)
    except _DownloadRefused as exc:
        return {"ok": False, "error": str(exc)}
    except FileExistsError:
        return {"ok": False, "error": _TAKEN.format(target)}
    except OSError as exc:
        return {"ok": False, "error": f"Downloaded {len(data)} bytes but could not "
                                      f"write them: {exc}"}
    return {"ok": True, "saved_to": str(target), "bytes": len(data),
            "content_type": content_type}


# ---------------------------------------------------------------------------
# Curated shortcuts — the handful of reads that come up constantly
# ---------------------------------------------------------------------------


# Ceiling on an auto-paginated fetch that returns records. A context limit,
# not an API one: a lease record is about 1.6 KB, so a thousand of them is
# already far more than an MCP client accepts as one tool result.
MAX_AUTO_RECORDS = 1000

# Ceiling on a fetch that keeps almost nothing per record: count_only, and
# lease_roster. Its only job is to stop a runaway loop — 100 requests at
# Buildium's maximum page size. Real portfolios, past tenants included, fit.
MAX_SCAN_RECORDS = 100_000


def _completeness(scan: Scan, effect: str = "", advice: str = "") -> dict[str, Any]:
    """The part of a result that says whether it is everything, and if not, why.

    `effect` is what stopping short does to this answer, and `advice` how to
    avoid it.
    """
    end = scan.start + len(scan.records)
    out: dict[str, Any] = {
        "complete": scan.complete,
        "truncated_at": end if scan.stopped else None,
    }
    if scan.changed:
        # Then the effect is unknown: a record read twice can outweigh the rest.
        effect = ("Records were also added or removed during the read."
                  if scan.stopped else
                  "Records were added or removed while this was being read, so one may "
                  "be missing or repeated.")
    if scan.stopped:
        out["truncation_note"] = " ".join(filter(None, (scan.stopped, effect, advice)))
    elif scan.changed:
        out["truncation_note"] = f"{effect} Run it again for an exact answer."
    return out


def _page_position(scan: Scan) -> dict[str, Any]:
    """Where a result that lists its records sits in the collection."""
    out: dict[str, Any] = {}
    if scan.start:
        out["offset"] = scan.start
    # Not where nothing arrived, which would send the caller back here.
    if scan.stopped and scan.records:
        out["next_offset"] = scan.start + len(scan.records)
    return out


async def _count_all(
    rt: Runtime, path: str, query: dict[str, Any] | None,
    exclude_fixtures: bool | None = None, pages: bool = True,
) -> dict[str, Any]:
    """Follow every page and return only how many records there are.

    `exclude_fixtures` is None for a tool that has no such parameter.

    Keeps one boolean per record, so it can read MAX_SCAN_RECORDS without
    holding them. Before this, "how many active leases" in a 5,000-lease
    account meant five calls with limit and offset, because all_pages stops at
    MAX_AUTO_RECORDS to keep its answer small enough to return.
    """
    prefix = rt.config.fixture_prefix
    try:
        scan = await rt.client.scan(
            path, query, max_records=MAX_SCAN_RECORDS, pages=pages,
            keep=lambda record: _is_fixture(record, prefix),
        )
    except BuildiumError as exc:
        return _err(exc)
    flags = scan.records

    fixtures = sum(flags)
    result: dict[str, Any] = {
        "ok": True,
        "count": len(flags) - fixtures if exclude_fixtures else len(flags),
        **_completeness(scan, "So the count is a lower bound.",
                        "Narrow the query with a filter."),
        "pages_followed": True,
        "count_only": True,
    }
    if fixtures:
        result["fixture_count"] = fixtures
        result["fixtures_excluded"] = bool(exclude_fixtures)
        if not exclude_fixtures:
            result["fixture_note"] = (
                f"{fixtures} of these {len(flags)} records are test fixtures "
                f"(name starts with {prefix!r}). "
                + ("Subtract them to count only genuine data."
                   if exclude_fixtures is None else
                   "Pass exclude_fixtures=true to count only genuine data.")
            )
    return result


async def _get_list(
    rt: Runtime,
    path: str, limit: int, offset: int, extra: dict[str, Any] | None = None,
    fields: list[str] | None = None, all_pages: bool = False,
    exclude_fixtures: bool = False, count_only: bool = False,
) -> dict[str, Any]:
    query: dict[str, Any] = {k: v for k, v in (extra or {}).items() if v is not None}

    if count_only:
        return await _count_all(rt, path, query, exclude_fixtures)

    if all_pages:
        try:
            scan = await rt.client.scan(path, query, start=offset,
                                        max_records=MAX_AUTO_RECORDS)
        except BuildiumError as exc:
            return _err(exc)
        records = scan.records
        real, fixtures = _split_fixtures(records, rt.config.fixture_prefix)
        kept = real if exclude_fixtures else records
        result: dict[str, Any] = {
            "ok": True,
            "count": len(kept),
            **_completeness(scan),
            **_page_position(scan),
            "pages_followed": True,
        }
        if scan.total is not None and not exclude_fixtures:
            result["total_count"] = scan.total
        _with_data(result, kept, fields)
        if fixtures:
            result["fixture_count"] = len(fixtures)
            result["fixtures_excluded"] = exclude_fixtures
            if not exclude_fixtures:
                result["fixture_note"] = (
                    f"{len(fixtures)} of these {len(records)} records are test "
                    f"fixtures (name starts with {rt.config.fixture_prefix!r}). "
                    "Pass exclude_fixtures=true to count only genuine data."
                )
        return result

    query.update({"limit": limit, "offset": offset})
    try:
        resp = await rt.client.request("GET", path, query=query)
    except BuildiumError as exc:
        return _err(exc)
    rows = [] if resp.data is None else resp.data
    if not isinstance(rows, list):
        return _err(rt.client.not_json(path, resp.status))
    return _list_result(rows, limit, offset, fields,
                        fixture_prefix=rt.config.fixture_prefix,
                        exclude_fixtures=exclude_fixtures, total=resp.total)


@mcp.tool(name="buildium_list_rentals", annotations=READ_ONLY)
@_guarded
async def list_rentals(limit: Limit = 50, offset: Offset = 0,
                       fields: Fields = None,
                       all_pages: AllPages = False,
                       exclude_fixtures: ExcludeFixtures = False,
                       count_only: CountOnly = False) -> dict[str, Any]:
    """List rental properties. Pass `fields` to narrow large records.

    To count, use count_only; for totals, all_pages."""
    rt = get_runtime()
    return await _get_list(rt, "/v1/rentals", limit, offset, fields=fields,
                           all_pages=all_pages,
                           exclude_fixtures=exclude_fixtures,
                           count_only=count_only)


@mcp.tool(name="buildium_get_rental", annotations=READ_ONLY)
@_guarded
async def get_rental(
    rental_id: Annotated[int, Field(description="The rental property's ID.")],
    fields: Fields = None,
) -> dict[str, Any]:
    """Get one rental property by ID."""
    rt = get_runtime()
    path = f"/v1/rentals/{rental_id}"
    try:
        resp = await rt.client.request("GET", path)
    except BuildiumError as exc:
        return _err(exc)
    if isinstance(resp.data, str):
        return _err(rt.client.not_json(path, resp.status))
    return _with_data({"ok": True}, resp.data, fields)


@mcp.tool(name="buildium_list_units", annotations=READ_ONLY)
@_guarded
async def list_units(property_id: PropertyId = None,
                     limit: Limit = 50, offset: Offset = 0,
                     fields: Fields = None,
                     all_pages: AllPages = False,
                     exclude_fixtures: ExcludeFixtures = False,
                     count_only: CountOnly = False) -> dict[str, Any]:
    """List rental units, optionally filtered to one property.

    To count, use count_only; for totals, all_pages."""
    rt = get_runtime()
    return await _get_list(rt, "/v1/rentals/units", limit, offset,
                           {"propertyids": property_id}, fields, all_pages,
                           exclude_fixtures=exclude_fixtures,
                           count_only=count_only)


@mcp.tool(name="buildium_list_leases", annotations=READ_ONLY)
@_guarded
async def list_leases(property_id: PropertyId = None,
                      lease_status: Annotated[str | None, Field(description="Active, Past or Future, or several separated by commas. A lease past its end date is still Active until its tenants move out.")] = None,
                      limit: Limit = 50, offset: Offset = 0,
                      fields: Fields = None,
                      all_pages: AllPages = False,
                      exclude_fixtures: ExcludeFixtures = False,
                      count_only: CountOnly = False) -> dict[str, Any]:
    """List leases.

    Each row already carries the rent terms under `AccountDetails` (including
    `AccountDetails.Rent`, the current rent for one rent cycle, usually a
    month) and the lease dates: for leases ending soon, read LeaseToDate here.
    You do NOT need to open the transaction ledger to read a lease's rent —
    buildium_list_lease_transactions is for actual posted charges and payments,
    which is a different question.

    For who is on each lease, use buildium_lease_roster.

    To count, use count_only; for totals, all_pages."""
    rt = get_runtime()
    try:
        statuses = _lease_statuses(lease_status)
    except InvalidArgument as exc:
        return _err(exc)
    return await _get_list(rt, "/v1/leases", limit, offset,
                           {"propertyids": property_id,
                            "leasestatuses": ",".join(statuses) or None},
                           fields, all_pages, exclude_fixtures, count_only)


@mcp.tool(name="buildium_get_lease", annotations=READ_ONLY)
@_guarded
async def get_lease(
    lease_id: Annotated[int, Field(description="The lease's ID.")],
    fields: Fields = None,
) -> dict[str, Any]:
    """Get one lease by ID, including tenants and rent terms."""
    rt = get_runtime()
    path = f"/v1/leases/{lease_id}"
    try:
        resp = await rt.client.request("GET", path)
    except BuildiumError as exc:
        return _err(exc)
    if isinstance(resp.data, str):
        return _err(rt.client.not_json(path, resp.status))
    return _with_data({"ok": True}, resp.data, fields)


@mcp.tool(name="buildium_list_lease_transactions", annotations=READ_ONLY)
@_guarded
async def list_lease_transactions(lease_id: Annotated[int, Field(description="The lease's ID.")],
                                  limit: Limit = 50, offset: Offset = 0,
                                  fields: Fields = None,
                                  all_pages: AllPages = False,
                                  exclude_fixtures: ExcludeFixtures = False,
                                  count_only: CountOnly = False) -> dict[str, Any]:
    """List financial transactions (posted charges and payments) for a lease.

    For the lease's recurring rent amount use buildium_list_leases instead —
    it is already on every row under AccountDetails.Rent.

    Set all_pages=true when totalling a ledger, and count_only=true to learn
    only how many transactions there are."""
    rt = get_runtime()
    return await _get_list(rt, f"/v1/leases/{lease_id}/transactions", limit, offset,
                           fields=fields, all_pages=all_pages,
                           exclude_fixtures=exclude_fixtures,
                           count_only=count_only)


@mcp.tool(name="buildium_list_work_orders", annotations=READ_ONLY)
@_guarded
async def list_work_orders(limit: Limit = 50, offset: Offset = 0,
                           fields: Fields = None,
                           all_pages: AllPages = False,
                           exclude_fixtures: ExcludeFixtures = False,
                           count_only: CountOnly = False) -> dict[str, Any]:
    """List work orders (maintenance jobs).

    To count, use count_only; for totals, all_pages."""
    rt = get_runtime()
    return await _get_list(rt, "/v1/workorders", limit, offset, fields=fields,
                           all_pages=all_pages,
                           exclude_fixtures=exclude_fixtures,
                           count_only=count_only)


@mcp.tool(name="buildium_list_tenants", annotations=READ_ONLY)
@_guarded
async def list_tenants(limit: Limit = 50, offset: Offset = 0,
                       fields: Fields = None,
                       all_pages: AllPages = False,
                       exclude_fixtures: ExcludeFixtures = False,
                       count_only: CountOnly = False) -> dict[str, Any]:
    """List rental tenants.

    To count, use count_only; for totals, all_pages."""
    rt = get_runtime()
    return await _get_list(rt, "/v1/leases/tenants", limit, offset, fields=fields,
                           all_pages=all_pages,
                           exclude_fixtures=exclude_fixtures,
                           count_only=count_only)


def _status_on(lease: dict[str, Any], tenant_id: Any) -> str | None:
    """What a lease says of one of its tenants: Current, Future or MovedOut.

    A lease names everyone ever on it. Someone who left and came back is there
    twice, and is there.
    """
    entries = lease.get("Tenants")
    statuses = [t.get("Status") for t in (entries if isinstance(entries, list) else [])
                if isinstance(t, dict) and t.get("Id") == tenant_id]
    return next((status for status in statuses if status != "MovedOut"),
                statuses[0] if statuses else None)


# Above this many leases the per-lease detail and the lease id lists are left
# out. At roughly 250 bytes a lease, a few hundred is already more than an MCP
# client will accept as one tool result; the counts stay, and those are what a
# whole-portfolio question needs.
ROSTER_DETAIL_MAX_LEASES = 300


@mcp.tool(name="buildium_lease_roster", annotations=READ_ONLY)
@_guarded
async def lease_roster(
    lease_id: Annotated[int | None, Field(description="Only this lease. Reads just that lease's unit: two requests however large the account.")] = None,
    property_id: PropertyId = None,
    lease_status: Annotated[str | None, Field(description='Only leases in this state: Active, Past or Future, or several separated by commas. Active is usually what "who lives here" means, and includes tenants who stayed on after their fixed term ended.')] = None,
    limit: Annotated[int, Field(ge=1, description="Page size used while reading tenants, 1-1000. It does not cap the roster.")] = 1000,
    exclude_fixtures: Annotated[bool, Field(description="Leave out tenants created by test tooling, whose names start with the fixture prefix (see buildium_health). When any are present the response says so either way.")] = False,
) -> dict[str, Any]:
    """Who is on which lease — the lease-to-tenant join, done in one call.

    Use this for any "who lives in / who is on lease X" question, and for
    counting co-tenants.

    Buildium makes this awkward: the lease list does not reliably populate tenant
    names, and the tenant endpoint has no lease filter — so answering it directly
    means pulling every lease one at a time. Tenant records do carry their lease
    membership, so this reads them and inverts the mapping locally.

    Every matching tenant is read, following pagination; `complete` says
    whether that covered them all. Someone who has moved out of a lease that is
    still active is left out and counted in moved_out_excluded. Above 300
    leases only the counts are returned (multi_tenant_lease_count and friends);
    narrow with property_id or lease_id for lease ids and names.
    """
    rt = get_runtime()
    try:
        statuses = _lease_statuses(lease_status)
    except InvalidArgument as exc:
        return _err(exc)

    # The status is applied below, to each tenant's own leases, and not sent as
    # leasetermstatuses. That filter judges the term, not the lease: a tenant
    # still living there after a fixed term ended has a Past term on an Active
    # lease, and was missing from the Active roster with nothing to say so.
    query: dict[str, Any] = {}
    if property_id is not None:
        query["propertyids"] = property_id

    # A lease's tenants all belong to its unit, and the tenant endpoint can
    # filter by unit. That turns a whole-portfolio scan into two requests.
    if lease_id is not None:
        try:
            lease = await rt.client.request("GET", f"/v1/leases/{lease_id}")
        except BuildiumError as exc:
            return _err(exc)
        unit_id = lease.data.get("UnitId") if isinstance(lease.data, dict) else None
        if unit_id is not None:
            query["unitids"] = unit_id

    prefix = rt.config.fixture_prefix
    filtered = bool(statuses) or property_id is not None or lease_id is not None

    def wanted(lease: Any) -> bool:
        """A tenant arrives with every lease they have ever had, so matching
        the query says nothing about any one of them."""
        if not isinstance(lease, dict) or lease.get("Id") is None:
            return False
        if lease_id is not None and lease["Id"] != lease_id:
            return False
        if statuses and lease.get("LeaseStatus") not in statuses:
            return False
        return property_id is None or lease.get("PropertyId", property_id) == property_id

    def compact(tenant: Any) -> tuple[dict[str, Any], list[tuple]] | None:
        """Keep what the roster needs, and drop the rest of a ~2.5 KB record
        before the next page arrives. Each lease is (ID, its status, this
        tenant's status on it)."""
        if not isinstance(tenant, dict):
            return None
        names = (tenant.get("FirstName"), tenant.get("LastName"))
        person: dict[str, Any] = {
            "TenantId": tenant.get("Id"),
            "Name": " ".join(str(name) for name in names if name).strip(),
            "Email": tenant.get("Email"),
        }
        if _is_fixture(tenant, prefix):
            person["IsFixture"] = True
        leases = tenant.get("Leases")
        found = [
            (lease["Id"], lease.get("LeaseStatus"), _status_on(lease, tenant.get("Id")))
            for lease in (leases if isinstance(leases, list) else []) if wanted(lease)
        ]
        # Read, but not on any lease that was asked about.
        if not found and filtered:
            return None
        return person, found

    # All pages, not one: a lease's tenants can sit anywhere in the tenant
    # list, so a single page undercounts every portfolio larger than it and
    # answers a lease_id question with an empty roster.
    try:
        scan = await rt.client.scan(
            "/v1/leases/tenants", query,
            page_size=min(max(limit, 1), 1000), max_records=MAX_SCAN_RECORDS,
            keep=compact,
        )
    except BuildiumError as exc:
        return _err(exc)

    # Keyed by ID throughout: a tenant read twice, because the list shifted
    # between pages, is still one tenant.
    seen: dict[Any, dict[str, Any]] = {}
    roster: dict[int, dict[Any, dict[str, Any]]] = {}
    lease_states: dict[int, str | None] = {}
    left: set[tuple[int, Any]] = set()
    for person, found in (row for row in scan.records if row is not None):
        tenant_id = person["TenantId"]
        staying = [item for item in found
                   # Everyone has left a past lease, and they are who was on it.
                   # Any other lease stays open when one of its tenants leaves.
                   if item[2] != "MovedOut" or item[1] == "Past"]
        if staying or not filtered:
            seen[tenant_id] = person
        if person.get("IsFixture") and exclude_fixtures:
            continue
        left.update((item[0], tenant_id) for item in found if item not in staying)
        for lid, lease_state, status in staying:
            lease_states[lid] = lease_state
            roster.setdefault(lid, {})[tenant_id] = (
                {**person, "Status": status} if status else person)

    fixture_tenants = sum(1 for person in seen.values() if person.get("IsFixture"))
    multi = sorted(k for k, v in roster.items() if len(v) > 1)
    genuine_multi = [k for k in multi
                     if sum(not t.get("IsFixture") for t in roster[k].values()) > 1]
    detail = len(roster) <= ROSTER_DETAIL_MAX_LEASES

    out: dict[str, Any] = {
        "ok": True,
        **_completeness(scan, "So leases may be missing or undercounted.",
                        "Pass property_id to narrow the query."),
        "lease_count": len(roster),
        "tenants_seen": len(seen) - (fixture_tenants if exclude_fixtures else 0),
        "multi_tenant_lease_count": len(multi),
    }
    if detail:
        out["multi_tenant_leases"] = multi
        out["roster"] = [
            {"LeaseId": k, "LeaseStatus": lease_states[k], "TenantCount": len(v),
             "Tenants": list(v.values())}
            for k, v in sorted(roster.items())
        ]
    else:
        # The id lists go too: 30,000 co-tenant lease ids is itself a result
        # no client will take, and the counts answer the portfolio question.
        out["roster_omitted"] = True
        out["roster_note"] = (
            f"{len(roster)} leases is too many to list in one result, so only "
            "the counts are included. Narrow it with property_id, lease_status or "
            "lease_id for lease ids and names."
        )
    if lease_id is not None and not roster and isinstance(lease.data, dict):
        if not wanted({"Id": lease_id, **lease.data}):
            why = "It does not match the other filters."
        elif fixture_tenants:
            why = "The only tenants still on it are test records, which were left out."
        elif any(isinstance(t, dict) and t.get("Status") != "MovedOut"
                 for t in lease.data.get("Tenants") or []):
            why = ("It names tenants that Buildium's tenant list did not return; "
                   "buildium_get_lease shows them.")
        elif left or lease.data.get("Tenants"):
            why = "Everyone on it has moved out."
        else:
            why = "Buildium lists no tenants on it."
        out["roster_note"] = (
            f"Lease {lease_id} exists: it is {lease.data.get('LeaseStatus')}, at "
            f"property {lease.data.get('PropertyId')}. {why}"
        )
    if left:
        out["moved_out_excluded"] = len(left)
    if fixture_tenants:
        out["fixture_tenants"] = fixture_tenants
        out["fixtures_excluded"] = exclude_fixtures
        if not exclude_fixtures:
            out["multi_tenant_lease_count_excluding_fixtures"] = len(genuine_multi)
            if detail:
                out["multi_tenant_leases_excluding_fixtures"] = genuine_multi
            out["fixture_note"] = (
                f"{fixture_tenants} of {len(seen)} tenants are test fixtures "
                f"(name starts with {prefix!r}), and {len(multi) - len(genuine_multi)} of "
                f"the {len(multi)} multi-tenant leases exist only because of them. "
                "Counting genuine portfolio data means using "
                "multi_tenant_lease_count_excluding_fixtures, or passing "
                "exclude_fixtures=true."
            )
    return out


@mcp.tool(name="buildium_list_gl_accounts", annotations=READ_ONLY)
@_guarded
async def list_gl_accounts(limit: Limit = 100, offset: Offset = 0,
                           fields: Fields = None,
                           all_pages: AllPages = False,
                           exclude_fixtures: ExcludeFixtures = False,
                           count_only: CountOnly = False) -> dict[str, Any]:
    """List general ledger accounts. You need these IDs to post rent charges and
    other financial transactions.

    To count, use count_only; for totals, all_pages."""
    rt = get_runtime()
    return await _get_list(rt, "/v1/glaccounts", limit, offset, fields=fields,
                           all_pages=all_pages,
                           exclude_fixtures=exclude_fixtures,
                           count_only=count_only)


def main() -> None:
    """Start the server.

    Deliberately does not sys.exit on a configuration failure. A non-zero exit
    makes the MCP client mark the server dead, and the user never gets to call
    buildium_health to find out why. Instead: say what is wrong on stderr, start
    anyway, and let every tool return the remedy.
    """
    configure_logging()
    try:
        emit_banner(startup_status())
    except Exception as exc:  # the banner must never stop the server
        logging.getLogger("buildium_mcp").warning("could not render banner: %s", exc)
    mcp.run()


if __name__ == "__main__":
    main()
