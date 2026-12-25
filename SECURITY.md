# Security Policy

This server holds credentials for a property-management system: tenant names
and contact details, lease terms, bank accounts, and financial ledgers. Please
treat findings here as you would for any system holding personal and financial
records.

## Reporting a vulnerability

**Do not open a public issue.** Report privately through GitHub's
[Security Advisories](https://github.com/blackwaxxx/Buildium-MCP/security/advisories/new)
so a fix can ship before details are public.

Please include the deployment mode, the version, and a reproduction if you have
one. Expect an acknowledgement within a few days.

## What is in scope

- Any way to make a mutating request from `production-readonly` or
  `production-readonly-files`, including reaching past `BuildiumClient`.
- Any path that widens the download carve-out beyond the seven endpoints in
  `DOWNLOAD_REQUEST_PATHS`, or aims one at a host outside the allowlist.
- Any way to make `buildium_download_file` or `buildium_upload_file` send a
  request to an endpoint outside `DOWNLOAD_REQUEST_PATHS` /
  `UPLOAD_REQUEST_PATHS`, in any mode.
- `buildium_download_file` writing outside its download folder, or replacing an
  existing file without `overwrite=true`.
- `buildium_upload_file` reading a hidden file, a `*.env` file, or anything in
  this server's configuration or log folders.
- `buildium_get` sending anything but a `GET`.
- Any way to reach a production host without both `BUILDIUM_DEPLOYMENT_MODE`
  and a production `BUILDIUM_BASE_URL`.
- Credentials sent over anything but https.
- A path whose ID is written so that the write guard reads it differently from
  Buildium (percent-encoded, padded, or in non-ASCII digits).
- A request body that `fixtures` mode takes for an identifiable record off the
  sandbox when it is not one.
- Anything that changes the write mode of a running server.
- Credentials appearing in `run.log`, in tool output, in the startup banner, or
  in any request to a non-Buildium host.
- A `fixtures`-mode update or delete of a record the process did not create,
  or, off the sandbox, a create under one (a `POST` whose path names it).
- A `.env` file setting anything other than a `BUILDIUM_*` variable, or being
  read from anywhere other than the three locations listed in the README.
- A write reaching Buildium before what it replaces is in `changes.log`, unless
  `BUILDIUM_CHANGE_LOG` is off.
- An undo that does what the write mode would refuse as an ordinary write, that is
  sent without `confirm=true` or in another account, or that uploads a file from
  anywhere but the folder of deleted ones.
- A blank or missing fixture prefix letting a `fixtures`-mode create through.

## What is not

- `production-write` doing what it says. It is documented as unguarded; the
  protection there is `BUILDIUM_WRITE_MODE=fixtures`, which is the default.
- Vulnerabilities in the Buildium API itself — report those to Buildium.
- The bundled OpenAPI document being out of date. Use `BUILDIUM_SPEC_PATH`.

## What is kept on this machine

In the state directory, readable by its owner only:

- `run.log`: every request, with the body of each write.
- `changes.log`: every changed record **in full**, before and after, so that it can be
  put back. That includes names, contact details and whole bank account and routing
  numbers. Tool results show those numbers masked but for the last four digits; the
  file does not.
- `deleted-files/`: a copy of each file or image deleted through this server.

Nothing removes them. To clear them, stop the server and delete them; changes made
until then can no longer be undone. `BUILDIUM_CHANGE_LOG=off` keeps neither
`changes.log` nor the copies. Buildium credentials and signed file URLs are in none of
them.

## Known design limits

These are deliberate, documented, and not vulnerabilities on their own. See
[KNOWN-LIMITATIONS.md](KNOWN-LIMITATIONS.md) for the reasoning.

- Fixture-name enforcement inspects five name-like fields, at any depth.
  Records a payload merely references (a new lease's `UnitId`, an upload's
  `EntityId`) are not checked for ownership; records in the path are.
- The "records created this session" set is in memory only and is empty after a
  restart.
- `run.log` records request bodies, which for writes include record data.
- `buildium_upload_file` refuses credential locations by denylist, so an
  ordinary file holding a secret can still be uploaded. The MCP client decides
  who may call it.
