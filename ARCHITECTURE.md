# Architecture

Why this server is shaped the way it is. For what it *does*, see the README;
for what it deliberately does not do, see [KNOWN-LIMITATIONS.md](KNOWN-LIMITATIONS.md).

## 22 tools, not 462

One tool per operation is the obvious design and it fails at this size. The
Buildium spec is 298 paths, 462 operations, 519 schemas; the tool list alone
would burn tens of thousands of context tokens before the model does any work,
and selection accuracy collapses well before that.

So the spec is indexed at runtime and navigated in three steps:

```
search_endpoints("work orders")      → ranked candidates
describe_endpoint("POST", "/v1/...") → params + body schema, $refs resolved
get("/v1/...") / call_endpoint(…)    → the actual read / write
```

The last step is two tools, not one, so that read-only annotations can mean
something: a client can approve `buildium_get` once and still be asked about
each write through `buildium_call_endpoint`.

Ten curated shortcuts cover the reads that come up constantly, so routine
questions skip the dance. Two file tools exist because Buildium's file flow
cannot be expressed through the gateway at all.

Indexing the whole 2.7MB document costs well under a tenth of a second at
startup, so nothing here is lazy for performance reasons. `$ref` resolution *is*
on demand, capped at depth 6 with cycle breaking, because a fully resolved
schema graph is both enormous and circular.

## Layers

```
server.py    22 @mcp.tool functions; no logic beyond shaping a response
runtime.py   staged, deferred startup; the only place tools get their state
config.py    modes, host allowlist, the download allowlist, the one decision fn
client.py    HTTP, auth, retries, pagination, the transport guard
changes.py   the change log, and how to reverse what is in it
guards.py    write-mode enforcement and the fixture tracker
spec.py      OpenAPI indexing, search, path matching, $ref resolution
hints.py     limits Buildium enforces but its spec omits
shaping.py   pure response projection and fixture partitioning
paths.py     where .env, the spec, the logs and downloads live
banner.py    the startup banner (pure render + an emit)
```

`shaping.py` is separate and import-free on purpose: it is the part that can be
unit-tested without constructing a config.

## Three enforcement points, one decision

`config.request_permitted(mode, method, path)` is the only function that decides
whether a request may leave the process. Three places call it:

1. **`ReadOnlyTransportGuard`** (`client.py`) — the real boundary. A transport
   is the last code that runs before httpx opens a socket, so this cannot be
   bypassed by calling `client.post()`, by hand-building a `Request` and calling
   `send()`, or by reaching past `BuildiumClient` entirely. It judges methods by
   allowlist — only `GET`, `HEAD` and `OPTIONS` pass — so `TRACE`, `PROPFIND` or
   a mistyped `P0ST` are refused rather than waved through as "not a write". It
   is installed only in the two read-only modes; in `sandbox` and
   `production-write` the client talks to httpx's default transport. In every
   mode a request hook refuses anything not going to Buildium over https.
2. **`BuildiumClient.request`** — advisory. Runs on the caller's un-normalized
   string purely to produce a clean error and an audit record, so it may be
   marginally stricter than the transport. That is fine.
3. **`guards.check_write`** — the write-mode layer, which also has to know that
   a permitted download is not a "write" for fixture purposes.

Having one function rather than three conditionals is the point: three copies of
a security decision drift, and the drift is silent.

### Why the guard reads `raw_path`

The guard matches `request.url.raw_path`, not `url.path`. `raw_path` is what
goes on the wire and is still percent-encoded, so `%2f`, `%2e%2e` and `%00`
cannot become separators and dot segments *after* the allowlist has approved
the string. `url.path` is decoded, which would let `%2f..%2fleases` turn into
`/../leases` inside a value already judged safe.

It also binds the host and scheme, for every method. An absolute URL handed
to httpx retargets the request away from `base_url`, so a path-only allowlist
would let a caller aim a permitted download path at a server of their choosing —
and since the client's default headers carry the credentials, a retargeted `GET`
would hand them to that server.

### The file helpers are confined separately

`buildium_download_file` and `buildium_upload_file` take their request path from
the caller, and they bypass the spec lookup and fixture tracker that
`call_endpoint` applies. So `BuildiumClient.download_file` refuses any path that
is not one of the seven download endpoints, and `upload_file` any path that is
not one of the seven upload endpoints, in every mode and before any request is
built. Without that, in a write-capable mode the read-only-annotated download
tool was an arbitrary empty-body `POST`.

## Policy and scope are kept apart

Which modes may download is a property on `DeploymentMode`. What counts as a
download is `DOWNLOAD_REQUEST_PATHS` plus an anchored regex. Keeping them in
separate places means widening one cannot accidentally widen the other, and it
makes the matcher a pure function of a string — which is what lets it be fuzzed
without constructing a client.

The path set is re-derived from the spec by a test, so a spec revision that adds
an eighth download endpoint fails the build rather than quietly leaving that
file type unreachable.

## A change is recorded before it is made

`run.log` says what was sent, which is not enough to undo anything: a `PUT`
replaces a record, and what it replaced is gone. `changes.log` holds both.

- **The intent is on disk before the request is sent**, with the record as it was,
  and the outcome is a second line. A process that dies between the two leaves a
  change listed as `unknown`, not one that nobody knows about. If the record cannot
  be read, or the line cannot be written, the request is not sent.
- **An undo does not send back what was read.** Buildium's requests and replies name
  things differently (`CategoryId`, `Category.Id`), and it shows some values masked.
  `changes.rebuild` makes a request body from the request's own schema, and reports
  the fields it cannot fill. A masked tax ID sent back would become the tax ID.
- **Two readings are compared only in what the request can write**, or would wipe. A bank
  balance moves by itself, and the rows of a bill get new IDs each time it is saved. A
  second office number has no place in the request, and would be lost, so it counts.
- **A row's hidden value stays with its row.** Rows are matched by the account and entity
  they name, never by position. Otherwise a rent charge could get parking's due date.
- **An undo is an ordinary write.** It goes through `check_write`, is recorded, and
  can be undone. It is sent only if the record still is as the change left it, read
  again just before sending. If what the change left was never recorded, the preview says
  so instead.

`tests/test_changes_spec.py` makes a plan for the reverse of every write in the spec
and checks that Buildium's own schema would accept it. Whether the record really
comes back is what `tests/undo_live.py` looks at, in a sandbox. It is where
`tests/test_undo_live_findings.py` comes from: what Buildium does and does not document.

## The enum fails closed

`writes_allowed` is an allowlist — `self in (SANDBOX, PRODUCTION_WRITE)`, not
`self is not PRODUCTION_READONLY`. Phrased as a denylist, adding a mode silently
grants it write access, because every site that decides whether to install a
guard asks `writes_allowed` and nothing iterates the enum. That is not
hypothetical: it is exactly what happened when `production-readonly-files` was
first added, and the fix is why two tests now iterate every member and assert
exact sets.

## Two factors to reach production

`BUILDIUM_DEPLOYMENT_MODE` grants *permission*. `BUILDIUM_BASE_URL` chooses the
*target*. Neither alone reaches live data, and the host check runs in every mode.

This is what survives of the original design, in which the mode was a source
constant no environment variable could touch. That guarantee was genuinely
stronger and genuinely unusable for anyone installing from PyPI, since it made
production access mean editing a file inside `site-packages`. The replacement is
narrower but honest: a safe default, exactly one variable that moves it, a hard
error on a typo, and a loud banner naming the mode and its source on every
start.

## Startup is staged and deferred

Four stages that fail independently:

| stage | produces | fails on |
|---|---|---|
| A | mode, paths, env files | a malformed mode value |
| B | `Config` | missing credentials, a host that is not Buildium's, a URL that is not https |
| C | `SpecIndex` | missing or corrupt spec |
| D | client, fixture tracker | needs B; bad TLS or proxy settings |

C depends on A but **not** on B, which is worth the plumbing: with no
credentials at all, the four spec-only tools still work, so an agent can explore
the API and tell the user exactly what to set instead of failing blank.

Tools are wrapped by `_guarded`, which catches `StartupError` and returns it as
data — `{"ok": false, "remedy": ...}` — rather than letting it surface as a
transport failure the model can only report as "the server is broken". The
wrapper is signature-transparent via `functools.wraps`; without that, FastMCP
sees `(*args, **kwargs)` and rejects every tool.

`main()` deliberately does not exit non-zero on a configuration failure. A
non-zero exit makes the MCP client mark the server dead, and the user never
reaches `buildium_health` to find out why.

## Credentials never leave Buildium's hosts

Auth is two static headers; there is no OAuth flow. File transfers use separate
clients with **no default headers**, because the signed URL names a third-party
storage host — sending the client secret to a host named by an API response
would leak it wherever that response pointed. Signed URLs are scheme-checked
before use.

The audit log records method, path, query, body, status and timing. Headers are
never in a record, and signed URLs are replaced by a placeholder.

## Pagination reports its own honesty

`BuildiumClient.scan` ends where Buildium's `X-Total-Count` header says the
collection does, and reports the result as incomplete if the records run out
sooner or the total moves between pages. Without that header it infers the end
from a short page, and at the record cap issues a `limit=1` probe to determine
whether the result is *actually* truncated. Either way a partial answer is
labelled rather than silently wrong, and a response that is not a list is an
error rather than an empty page. Fixture exclusion is computed from server rows,
not kept rows, so filtering cannot corrupt the offsets.
