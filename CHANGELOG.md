# Changelog

## Unreleased

### Added
- Every write is recorded with what it replaced, in `changes.log`, and can be undone where
  Buildium allows it. `buildium_list_changes` lists changes, from earlier sessions too, and
  `buildium_undo_change` shows what undoing one would restore, then does it. The result of
  a write has the change's ID and says at once whether it can be undone. Most creates
  cannot: Buildium has no delete for them.
- A file or image is copied to this machine before it is deleted, so that it can be
  uploaded again.
- `tests/undo_live.py` makes every kind of change in a sandbox, undoes it, and compares.

### Fixed
- `PATCH` never worked: Buildium answered 422 "The provided JSON patch document is
  invalid". Its documentation shows an object, and it takes a list of operations. The
  fields to change are still given as an object, and sent as the list. This is the only
  way to change a custom field definition or group, and partial payment settings.
- A file for a check could not be uploaded. That one endpoint answers with a form to post
  rather than an address.
- An edit that Buildium accepted and did not make is pointed out, in `change.warning`.
- A server error from an upload request no longer says the upload may have gone through.

### Changed
- A write is not sent if the record it would change cannot be read first, or the change log
  cannot be written. An edit takes three requests rather than one, and an API key needs read
  access to what it writes. `BUILDIUM_CHANGE_LOG=off` turns this off, and undo with it.

## 0.3.0 — 2026-12-24

### Security
- An ID in a path must be plain ASCII digits. `/v1/leases/%31%32%33/renewals` is
  lease 123 to Buildium, but the write guard saw no record there, so in
  `fixtures` mode a create could be added to a live lease. Query strings,
  fragments and unfilled `{placeholders}` in a path are refused too.
- In `fixtures` mode off the sandbox, a name counts as identifying a record only
  if the endpoint's body has that field. Adding a prefixed `Name` to a journal
  entry, which has none, used to get it created. A body with anything the
  endpoint does not declare is refused there, which also stops a key spelled
  `Tenants[0]` or `firstname` from passing for a name. A name given as a number
  or as "" is refused rather than skipped, a record with a name of its own must
  carry the prefix there, and a `PUT` that leaves the name out is refused. An
  update may not rename a record out of the prefix, on the sandbox either.
- `fixtures` mode sends nothing to real people from a live account. Emails and
  announcements are refused, and so is any body with a switch that would do it
  (`SendWelcomeEmail`, `SendEmailReceipt`, `ShareWithRentalOwners` and the like)
  or replace a live record (`ReplaceExistingOwnershipAccount`) turned on.
- `buildium_health` re-read the `.env` files on every call, so checking it could
  switch `BUILDIUM_WRITE_MODE` to `open` in a running server. Configuration is
  now read once.
- `buildium_upload_file` recognised this server's own logs and configuration by
  their path as text. On macOS another case, or a path through
  `/System/Volumes/Data`, got past that, as did a log kept outside the usual
  folder. They are now compared as files.
- A key or secret with a line break in it was quoted whole in the error message
  and `run.log`. It is refused at startup, unseen, and credentials are removed
  from the log and from every error message. A partly configured server no
  longer shows the ends of the secret, nor a password written into
  `BUILDIUM_BASE_URL`, and a storage error reports its code rather than text
  that quotes the access key.
- The credentialed HTTP client refuses any request that is not to the configured
  Buildium host over https in every mode, and one that sets httpx's `target`
  extension.
- `BUILDIUM_BASE_URL` must be https. An `http://` address was accepted in the
  modes that allow writes, and sent the client secret unencrypted.
- A file download no longer follows a redirect to a plain-http address, and a
  failed transfer never quotes the signed URL.
- Requires certifi 2026.10.19 or later, which drops certificate authorities with
  compromised keys, and FastMCP 4.1.2 or later.

### Fixed
- A dropped connection during an upload or download raised an exception out of
  the tool. It is now an error result that says what to do next. An upload the
  storage host answered with a redirect was reported as done; it is an error.
- `buildium_health` called a server that failed to start a writable sandbox when
  its mode came from a `.env` file, and blamed the credentials for a bad mode
  there. It also no longer says credentials are "ok", since nothing has tried
  them.
- The date-range advice said every filter is capped at 365 days. Most have no
  cap, and emails are capped at 90. The advice now gives the cap that applied,
  and `buildium_describe_endpoint` states it before the call, under `notes`,
  along with parameters Buildium requires but does not mark required.
- `buildium_search_endpoints` finds "late fees", "eviction", "who owes rent",
  "lease ledger" and the like: it folds plurals, knows common synonyms, looks at
  the fields an endpoint returns, and weighs rare words above common ones.
- A write that got no answer, a server error or a web page back says that it may
  have gone through, so that a charge is not posted twice. A timeout is named;
  its message was blank.
- Records created by an endpoint that answers with a list, such as a lease
  charge, can be updated and deleted in `fixtures` mode.
- Asking for a method a path does not have names those it does.
- `/v1/rentals/{propertyId}/images/order` was described as the image whose ID is
  "order".
- The live test scripts refuse to run against anything but the sandbox, and
  `stdio_check.py` uses the endpoints that replaced the retired appliance ones.
- An unexpected exception in a tool is returned as an error, with URLs and
  credentials removed. A create whose reply held NaN or a broken character was
  reported as failed. A save location that cannot be used is refused before the
  file is fetched.

Read tools that returned a partial or wrong answer with nothing to say so:
- `buildium_get` and `buildium_call_endpoint` passed on any query parameter.
  Buildium ignores one it does not know and returns everything, so `leaseids=5`
  on `/v1/leases` came back with all the leases, and so did `LeaseStatuses`,
  which it reads only in lower case. A parameter or listed value the endpoint
  does not have is now refused, with the valid ones, and names are sent in the
  case Buildium reads. So is an empty filter: `propertyids: []`, from a lookup
  that found nothing, was no filter at all. And so is a value of the wrong kind:
  `leasedateto=soon` returned every lease. Dates are written `2026-01-31`, a
  time needs its minutes, and a whole number stops at 2147483647, beyond which
  Buildium ignores it.
- Two filters that do not mean what they look like now come with a `query_note`
  in the result, and a note in `buildium_describe_endpoint`. `leasedatefrom` and
  `leasedateto` on `/v1/leases` are a start date and an end date, not a range,
  so "leases ending in the next 60 days" came back empty. `/v1/bills` returns
  only bills paid between its dates, leaving out unpaid ones.
- A collection that changed while its pages were being read was called complete.
  `complete` is now false when Buildium's total moves between pages, and
  `truncation_note` says why.
- `offset` was ignored with `all_pages`, so asking for the next thousand records
  returned the first thousand again.
- Endpoints that do not page were read as if they did, and could return the same
  records over and over.
- `buildium_lease_roster` did not say whether a lease was active, past or
  future. Each row has a `LeaseStatus` and each tenant a `Status`.
- `multi_tenant_lease_count_excluding_fixtures` left out a lease with two real
  tenants and a test one. A tenant with no first name was called "None".
- `buildium_lease_roster` with `lease_status=Active` left out tenants who stayed
  on after their fixed term ended. Buildium's tenant filter judges the term, not
  the lease, so the status is now matched against each tenant's leases. This
  reads past tenants too, so the call costs more requests in a large account.
- `buildium_lease_roster` with `property_id` or `lease_status` also listed those
  tenants' other leases, at other properties or in another state.
- `buildium_lease_roster` listed people who had moved out of a lease that others
  still hold. They are left out, and counted in `moved_out_excluded`.
- `buildium_get` on a collection returned one page, 50 records by default, and
  did not say there were more. It now reports `count`, `has_more`, `next_offset`
  and `total_count`, as the list tools do.
- `all_pages` and `count_only` on an endpoint that returns a single record
  answered `count: 0, complete: true`. They now return an error. So does a
  redirect, which used to pass as an empty success.
- `fields` silently dropped a name it did not recognise, including the
  `AccountDetails.Rent` form this server's own descriptions use. Dotted names
  now work, and names no record has are listed in `fields_not_found`.
- `lease_status` offered `Expired`, which Buildium does not have and answers
  with an empty list. An unknown status is now refused, with the valid ones.
- The sixteen appliance operations Buildium retired on 2026-10-19 were still
  described as live. From its retirement date a notice says so.
- `buildium_get` with `count_only` advised passing `exclude_fixtures`, which it
  does not have.
- With the request log turned off, `buildium_health` gave no reason.
  `buildium_created_fixtures` gave the string "None" as the log's path.
- The setup error pointed to `buildium_health` for where a `.env` is looked for,
  which did not say. It is under `env_files_searched`.
- The Claude Desktop setting "Allow changes in production" referred to the wrong
  toggle for editing existing records.
- `limit=0` returned a `next_offset` pointing back at the same page. The least
  is now 1.

### Changed
- `total_count`, `has_more` and `complete` come from Buildium's `X-Total-Count`
  header. The code assumed there was no total. Paging also no longer needs an
  extra request to find the end of a collection.
- `truncated_at` is where reading stopped, which is the cap only if that is why.
- `all_pages` always reads 1000 records a page, whatever `limit` says. A result
  that stops short has `next_offset` and a `truncation_note`.
- `buildium_search_endpoints` refuses a `method` that does not exist, and
  `offset` may not be negative.
- A read answered with a web page or text is an error, not a record.
- `buildium_upload_file` sends only the fields its endpoint takes, lists the
  rest under `not_sent`, and sends the `ShowInListing: false` that image uploads
  need.
- `buildium_lease_roster` says in `roster_note` when a lease exists but nobody
  on it matches.
- The roster's `tenants_seen` counts tenants on the leases asked about, not
  every tenant read on the way.
- The server reports its own version to MCP clients rather than FastMCP's.
- Requires httpx 0.28 or later.

## 0.2.1 — 2026-09-23

### Security
- Every GitHub Action in CI and in the PyPI release workflow is pinned to a
  full commit SHA. A tag such as `@v4` can be moved by the action's owner, and
  these workflows build the released `.mcpb` and publish to PyPI. A test
  refuses an unpinned `uses:`.

### Changed
- Every tool parameter carries a description in its JSON schema (85 of them),
  so a client can show what each one means and the model no longer has to
  find it in a paragraph of the tool description. Tool descriptions are shorter
  for it, and an implementation note that had leaked into `buildium_health`'s
  is gone.
- The Claude Desktop setting "Allow changes in production" no longer says
  Claude can edit live records. With the write-mode toggle off it can create
  prefixed test records and work on those only; editing existing records takes
  both toggles, and the text now says so.
- Every startup error says to restart the server after fixing it.
  Configuration is read once, at startup, so a fix did nothing until then and
  looked like it had failed.

### Fixed
- `buildium_call_endpoint` accepts a list as `body`. `POST
  /v1/customfields/entityType/{entityType}/entityId/{entityId}/values` takes an
  array and could not be called at all.

## 0.2.0 — 2026-09-23

### Security
- `buildium_download_file` writes only inside one folder:
  `~/Downloads/Buildium`, or `BUILDIUM_DOWNLOAD_DIR`. A path outside it is
  refused before anything is fetched, symlinks included, and an existing file is
  replaced only with `overwrite=true`. It used to write wherever it was told, so
  an instruction planted in a work order, plus a file a tenant uploaded, could
  overwrite `~/.zshrc`. It is also no longer annotated read-only, so a client
  that auto-approves read-only tools asks about it.
- `buildium_upload_file` refuses hidden files and folders (`~/.ssh`, `.env`),
  files named `*.env`, and this server's own configuration and logs.
- `fixtures` mode, off the sandbox, now requires a create under an existing
  record (a lease renewal, a charge or note on a lease) to hang off a record
  this process created. A renewal with prefixed tenant names used to renew a
  real lease.
- Audit logs and downloads are created readable by their owner only, and a log
  left readable by an earlier version is tightened on the next write. This
  mattered on Linux, where `~/.local/state` is usually world-readable.
- CI runs with a read-only token, and the extension packer is pinned to
  `@anthropic-ai/mcpb@2.1.2` instead of whatever npm published last.

### Added
- `buildium_get`: a read-only tool for any `GET`, with `fields`, `all_pages` and
  `count_only`. A client can approve it once and still be asked about every
  write through `buildium_call_endpoint`, which used to carry reads too and so
  asked every time. `buildium_call_endpoint` still accepts `GET`.
- `buildium_health` reports `download_dir`.
- `buildium_download_file` can pick its own file name (`buildium-file-<id>`
  plus an extension from the content type), or save into a folder given as
  `save_to`.

### Changed
- `buildium_download_file`: `save_to` is optional and relative to the download
  folder, and a path outside that folder is an error. Set
  `BUILDIUM_DOWNLOAD_DIR` if you saved files elsewhere.
- Fixtures-mode refusals name the Claude Desktop toggle as well as the variable.
- Error messages use the real tool names (`buildium_search_endpoints`, not
  `search_endpoints`).

## 0.1.2 — 2026-09-23

### Added
- `count_only=true` on every list tool and on `buildium_call_endpoint` for any
  `GET` collection. It follows every page, up to 100,000 records, and returns
  only the count (honouring `exclude_fixtures`). `all_pages` stops at 1000
  records because it returns them, so counting a larger collection used to
  take several calls with `limit` and `offset`.

### Security
- A `.env` file now supplies only `BUILDIUM_*` variables. Everything else in
  it used to be imported too, and httpx honours `HTTPS_PROXY` and
  `SSL_CERT_FILE`, so a `.env` setting both could route the request carrying
  the client secret through a proxy that could read it.
- The working directory is no longer searched for a `.env`. MCP clients start
  the server wherever they like (Claude Code uses the open project), so that
  search read other projects' files and ranked them above your own
  configuration. A checkout's own `.env` is still found.
- Installing into another project's virtualenv no longer makes that project's
  `.env` look like this checkout's.
- A blank `BUILDIUM_FIXTURE_PREFIX` falls back to the default. Every name
  starts with an empty string, so a blank prefix turned the fixtures-mode name
  check off, and the guard now refuses outright if it ever sees one.
- `fixtures` mode checks every name in a create payload, nested ones included
  (a lease's `Tenants[].FirstName`), and refuses creates with no name field
  against production.

### Fixed
- `buildium_lease_roster` read one page of tenants (100) and said nothing, so
  any larger portfolio was undercounted and a `lease_id` whose tenants sat past
  that page returned an empty roster. It now follows every page, up to 100,000
  tenants, and reports `complete`. Given a `lease_id` it reads only that
  lease's unit (two requests). A new `lease_status` filter skips past tenants.
  Above 300 leases it returns counts (`multi_tenant_lease_count`,
  `multi_tenant_lease_count_excluding_fixtures`) instead of the per-lease
  listing, which no client would accept as one result. `limit` is now the page
  size, default 1000.
- A `Retry-After` header in HTTP-date form raised `ValueError` out of the tool.
- `all_pages` with a `limit` above 1000 sent that limit to Buildium, which
  rejects it. The page size is now clamped to 1000.
- A failure while building the HTTP client (for example a stale
  `SSL_CERT_FILE`) crashed every tool, `buildium_health` included. It is now a
  startup error with a remedy, like a missing key.

### Changed
- The README installs from GitHub. The package is not on PyPI yet, and
  `pip install buildium-mcp` would install whatever someone else publishes
  under that name.

## 0.1.1 — 2026-09-18

### Changed
- Claude Desktop extension: the deployment mode is now three on/off toggles
  ("Connect to production", "Allow changes in production", "Allow file
  downloads in production") plus one for the write mode, instead of free-text
  fields. The form has no dropdown, and typing `production-readonly-files` is
  not a reasonable ask. The bundle's launcher translates the toggles into the
  same two variables the server has always read; the server is unchanged.
- The version string has one source (`buildium_mcp.__version__`); the banner
  and the User-Agent header read it.

### Fixed
- The extension launcher cleared its environment before reading it, so the
  credentials from the settings form were discarded. Caught by the bundle
  smoke test.

## 0.1.0 — 2026-09-17

First public release.

### Added
- A Claude Desktop extension bundle (`.mcpb`, built by `mcpb/build.py`). Uses
  the `uv` runtime, so Claude Desktop provisions Python and dependencies
  itself and asks for the Buildium keys in a settings form. Ships unsigned;
  see KNOWN-LIMITATIONS.md for why.
- `BUILDIUM_DEPLOYMENT_MODE` selects the deployment mode. Previously this was a
  source constant, which a `pip install` user could only change by editing a
  file inside `site-packages`.
- `production-readonly-files`: a read-only mode that permits Buildium's seven
  file-download endpoints and nothing else. Buildium models a download as a
  POST, so strict read-only cannot fetch a lease PDF.
- Startup is deferred and staged. A missing API key no longer kills the process
  at import; `buildium_health` reports what is missing and how to fix it, and
  the four spec-only tools keep working without credentials.
- A startup banner on stderr naming the active mode and where it came from.
- `tests/conftest.py` isolates the offline suite from any `.env` on the machine.

### Changed
- The OpenAPI spec ships inside the package, so one code path serves both a
  wheel and an editable checkout.
- `.env` and the audit logs resolve to platform config/state directories
  instead of a repo root. Overridable per-file.
- `DeploymentMode.writes_allowed` and `.is_production` are allowlists rather
  than denylists, so a new mode is powerless until explicitly named.
- An unwritable log directory now degrades visibly — `buildium_health` reports
  the reason — instead of silently swallowing every `OSError` at the write site.

### Fixed
- `buildium_download_file` and `buildium_upload_file` accepted any request path.
  In `sandbox` and `production-write` mode that made the read-only-annotated
  download tool an arbitrary empty-body `POST`, and the upload tool an arbitrary
  `POST` with a metadata body, bypassing the spec lookup and the fixture
  tracker. Both helpers are now confined to Buildium's seven download / seven
  upload endpoints in every mode.
- The read-only transport guard refused `POST`/`PUT`/`PATCH`/`DELETE` and let
  every other verb through. It now allows only `GET`, `HEAD` and `OPTIONS`, and
  checks host and scheme for every request rather than only for writes.
- README claimed 43 resource areas; the spec declares 42.
- README and COVERAGE.md claimed all 238 GET operations executed. 208 were
  sent and 178 verified; the rest are `needs-setup` for want of a record id.
