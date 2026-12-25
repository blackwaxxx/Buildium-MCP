"""HTTP client for the Buildium API: auth, error mapping, and audit logging.

Buildium authenticates with two static headers — there is no OAuth flow, no
token endpoint, and no refresh. Errors are translated into messages a model can
act on, because a raw traceback tells it nothing about which field was wrong.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from . import __version__, paths
from .config import (
    SAFE_METHODS,
    Config,
    DeploymentMode,
    is_download_request_path,
    is_upload_request_path,
    request_permitted,
)
from .hints import KNOWN_REQUIRED_HINTS, date_range_advice


class ReadOnlyViolation(RuntimeError):
    """A mutating request was stopped before a socket was opened.

    Raised in the read-only deployment modes. This is not a policy check that a
    caller can talk its way past — see ReadOnlyTransportGuard.
    """


def _wire_path(request: httpx.Request) -> str:
    """The exact bytes httpx will send as the request target, minus the query.

    Deliberately ``raw_path`` and not ``url.path``: raw_path is what goes on the
    wire and is still percent-encoded, so ``%2f``, ``%2e%2e`` and ``%00`` cannot
    masquerade as separators or dot segments *after* the allowlist has approved
    the string. ``url.path`` is percent-decoded, which would turn
    ``%2f..%2fleases`` into ``/../leases`` inside a value we had already judged
    safe.
    """
    raw = request.url.raw_path.split(b"?", 1)[0]
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError:
        # Never matches the anchored ASCII allowlist, so this fails closed.
        return "\ufffd"


class ReadOnlyTransportGuard(httpx.AsyncBaseTransport):
    """Refuse every mutating HTTP method at the transport layer.

    This is what makes the read-only modes structural rather than advisory. A
    transport is the last code that runs before httpx opens a socket, so this
    guard cannot be bypassed by calling ``client.post()`` directly, by building
    an ``httpx.Request`` by hand and calling ``send()``, or by reaching past
    BuildiumClient entirely. Every route to the network passes through here.

    The host and scheme are checked for *every* request, not only mutating
    ones, because an *absolute* URL handed to httpx retargets the request away
    from base_url — and the client's default headers carry the API credentials.
    Without that check a caller who reached the underlying client could aim an
    allowlisted download path, or a credentialed GET, at a host of their
    choosing.

    Methods are judged by allowlist (config.SAFE_METHODS), so an unknown or
    malformed verb is refused rather than waved through as "not a write".
    """

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        *,
        mode: DeploymentMode,
        allowed_hosts: frozenset[str],
    ):
        self._inner = inner
        self._mode = mode
        self._allowed_hosts = allowed_hosts

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        method = request.method.strip().upper()
        path = _wire_path(request)
        _refuse_elsewhere(request, self._allowed_hosts)
        if not request_permitted(self._mode, method, path):
            hint = (
                " Buildium issues file downloads as a POST; set "
                "BUILDIUM_DEPLOYMENT_MODE=production-readonly-files to permit "
                "those seven endpoints and nothing else."
                if method == "POST" and is_download_request_path(path)
                else ""
            )
            raise ReadOnlyViolation(
                f"{method} {path} blocked: this server is running in "
                f"{self._mode.value} mode, where only GET, HEAD and OPTIONS "
                f"leave the process. Refused at the transport layer; no request "
                f"was sent.{hint}"
            )
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class BuildiumError(RuntimeError):
    """An API error already translated into something actionable."""

    physical_file_name: str | None = None
    # What to tell the caller about the change log entry of a failed write.
    change: dict[str, Any] | None = None

    def __init__(self, message: str, *, status: int | None = None, uncertain: bool = False):
        super().__init__(message)
        self.status = status
        # The request may have been acted on, although no proper answer came.
        self.uncertain = uncertain or (status is not None and not 400 <= status < 500)


@dataclass
class Response:
    status: int
    data: Any
    headers: dict[str, str]

    @property
    def total(self) -> int | None:
        """Records in the whole collection, from X-Total-Count.

        Buildium sends it on list endpoints, counting what the query's filters
        match and not just this page. None when absent or unreadable.
        """
        value = self.headers.get("x-total-count", "").strip()
        # Bounded, because int() refuses a string of thousands of digits.
        return int(value) if re.fullmatch(r"[0-9]{1,18}", value) else None


# The most Buildium returns for one request.
MAX_PAGE_SIZE = 1000


@dataclass(frozen=True)
class Scan:
    """What following a collection's pages produced, and whether it is all."""

    records: list[Any]
    # Why reading ended before the end of the collection, or None if it did not.
    stopped: str | None = None
    # Buildium's total moved between pages. Offsets shift with it, so a record
    # can be missed or read twice even though every page arrived.
    changed: bool = False
    # Where reading began, and the last total Buildium sent.
    start: int = 0
    total: int | None = None

    @property
    def complete(self) -> bool:
        return self.stopped is None and not self.changed


def _refuse_elsewhere(request: httpx.Request, allowed: frozenset[str]) -> None:
    """Raise unless this request goes to the configured Buildium host over https.

    An *absolute* URL handed to httpx retargets the request away from base_url,
    and extensions["target"] replaces the path on the wire, while the client's
    default headers carry the API credentials to wherever that is.
    """
    host = (request.url.host or "").lower()
    if (request.url.scheme != "https" or host not in allowed
            or "target" in request.extensions):
        raise ReadOnlyViolation(
            f"{request.method} blocked: {request.url.scheme}://{host} is not an approved "
            f"destination. This server talks only to https://{' or '.join(sorted(allowed))}, "
            "and only to the path in the URL. No request was sent."
        )


class BuildiumClient:
    def __init__(self, config: Config):
        self.config = config
        transport: httpx.AsyncBaseTransport | None = None
        if not config.writes_allowed:
            transport = ReadOnlyTransportGuard(
                httpx.AsyncHTTPTransport(),
                mode=config.mode,
                allowed_hosts=frozenset({config.host}),
            )
        self._client = httpx.AsyncClient(
            transport=transport,
            base_url=config.base_url,
            timeout=httpx.Timeout(30.0, connect=10.0),
            # The modes that write have no transport guard: replacing the
            # transport would also turn off the user's proxy settings.
            event_hooks={"request": [self._stay_on_buildium]},
            headers={
                "x-buildium-client-id": config.client_id,
                "x-buildium-client-secret": config.client_secret,
                "Accept": "application/json",
                "User-Agent": f"buildium-mcp/{__version__}",
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _stay_on_buildium(self, request: httpx.Request) -> None:
        _refuse_elsewhere(request, frozenset({self.config.host}))

    @staticmethod
    def not_json(path: str, status: int, method: str = "GET") -> BuildiumError:
        return BuildiumError(
            f"{method} {path} was answered with a page or text instead of data. Buildium "
            "may be down for maintenance; try again later."
            + _outcome_unknown(method, path), status=status)

    def scrub(self, text: str) -> str:
        """Take the credentials out of text that is about to leave the process.
        An httpx error can quote the header it choked on."""
        for value in (self.config.client_secret, self.config.client_id):
            if len(value) >= 8:  # shorter is a test value, and matches everything
                # As it is, and as JSON writes it.
                for form in (value, json.dumps(value)[1:-1]):
                    text = text.replace(form, "<redacted>")
        return text

    # -- audit -------------------------------------------------------------

    def _audit(self, record: dict[str, Any]) -> None:
        """Append one JSON line per request. Secrets are never included."""
        if self.config.run_log is None:
            # Audit logging is off, or the state directory is unwritable. The
            # reason is on Config.log_dir_error and reported by buildium_health,
            # so this is visible rather than merely silent.
            return
        record["ts"] = datetime.now(timezone.utc).isoformat()
        try:
            with paths.open_private_append(self.config.run_log) as fh:
                fh.write(self.scrub(json.dumps(record, default=str)) + "\n")
        except OSError:
            # An audit failure must not take down the call it was recording.
            pass

    # -- request -----------------------------------------------------------

    async def request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: Any = None,
        max_retries: int = 2,
    ) -> Response:
        method = method.strip().upper()
        if not path.startswith("/"):
            path = "/" + path

        # Advisory, not authoritative: the transport guard below is the real
        # boundary and sees the normalized wire path. This runs on the caller's
        # raw string purely to produce a clean message and an audit record, so
        # it may be marginally stricter — refusing odd input early is fine.
        if not request_permitted(self.config.mode, method, path):
            self._audit({"method": method, "path": path, "refused": "read_only_mode"})
            hint = (
                " Buildium issues file downloads as a POST; set "
                "BUILDIUM_DEPLOYMENT_MODE=production-readonly-files to permit those."
                if method == "POST" and is_download_request_path(path)
                else ""
            )
            raise BuildiumError(
                f"{method} {path} refused: BUILDIUM_DEPLOYMENT_MODE is "
                f"{self.config.mode.value!r}, which permits reads only. Writes are "
                f"blocked at the transport layer, so no request was sent.{hint}",
                status=None,
            )

        # The spec shows an object. Buildium refuses one, and takes a list of
        # operations; found in the sandbox.
        if method == "PATCH" and isinstance(body, dict):
            body = [{"op": "replace", "path": "/" + str(k).replace("~", "~0").replace("/", "~1"),
                     "value": v} for k, v in body.items()]

        params = {k: v for k, v in (query or {}).items() if v is not None}
        attempt = 0

        while True:
            attempt += 1
            started = time.monotonic()
            try:
                resp = await self._client.request(
                    method, path, params=params or None, json=body
                )
            except ReadOnlyViolation as exc:
                self._audit({"method": method, "path": path, "refused": "transport_guard"})
                raise BuildiumError(str(exc), status=None) from exc
            except httpx.RequestError as exc:
                self._audit(
                    {
                        "method": method,
                        "path": path,
                        "query": params,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                # The type, because a timeout has no text of its own.
                reason = f"{type(exc).__name__} {self.scrub(str(exc))}".strip()
                sent = not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                after = _outcome_unknown(method, path) if sent else " It was not sent."
                raise BuildiumError(
                    f"Network error calling {method} {path}: {reason}. Check "
                    f"connectivity and that the base URL is reachable.{after}",
                    uncertain=sent,
                ) from exc

            elapsed_ms = round((time.monotonic() - started) * 1000)

            data = _parse(resp)

            self._audit(
                {
                    "method": method,
                    "path": path,
                    "query": params,
                    "body": body,
                    "status": resp.status_code,
                    "elapsed_ms": elapsed_ms,
                    "attempt": attempt,
                    "response": data if resp.status_code >= 400 else "<ok>",
                }
            )

            # Rate limited — honour Retry-After, then retry.
            if resp.status_code == 429 and attempt <= max_retries:
                await _sleep(_retry_after_seconds(resp.headers.get("Retry-After")))
                continue

            # 3xx too: redirects are not followed, so there is no answer in one,
            # and passing it on made a redirected list look like an empty one.
            if resp.status_code >= 300:
                error = self._translate(resp.status_code, data, method, path)
                # A reply can quote the header it objects to.
                raise BuildiumError(self.scrub(str(error)), status=error.status)

            return Response(
                status=resp.status_code,
                data=data,
                headers=dict(resp.headers),
            )

    # -- pagination --------------------------------------------------------

    async def scan(
        self,
        path: str,
        query: dict[str, Any] | None = None,
        *,
        page_size: int = MAX_PAGE_SIZE,
        max_records: int = 1000,
        start: int = 0,
        pages: bool = True,
        keep: Callable[[Any], Any] | None = None,
    ) -> Scan:
        """Follow offset/limit from `start` until the collection is exhausted.

        The result says whether that is everything. An honest signal that an
        answer is partial matters more than the records themselves if a caller
        is about to count something.

        `keep`, if given, maps each record as its page arrives, and only the
        result is retained. A tenant record is about 2.5 KB; a scan that needs
        three fields of each should not hold every full record in memory.

        `pages` is False for an endpoint whose spec declares no offset. Unless
        it sends a total after all, its one reply is the whole collection, and
        asking for the next page would return the same records again.

        The end of a collection is where X-Total-Count says it is. Without that
        header it is a short page, so a collection whose size is an exact
        multiple of page_size costs one extra request; the alternative is
        silently stopping one page early.

        Raises BuildiumError if the endpoint returns something other than a
        list. Reading that as an empty page reported a lease that exists as
        "count 0, complete".
        """
        records: list[Any] = []
        offset = start
        known: int | None = None    # the last total Buildium sent
        changed = False
        problem = None
        while True:
            limit = min(page_size, max_records - len(records))
            resp = await self.request(
                "GET", path, query={**(query or {}), "limit": limit, "offset": offset}
            )
            page = [] if resp.data is None else resp.data
            if isinstance(page, str):
                raise self.not_json(path, resp.status)
            if not isinstance(page, list):
                raise BuildiumError(
                    f"GET {path} returns a single record, not a list, so there are "
                    "no pages to follow or records to count. Call it again without "
                    "all_pages or count_only.",
                    status=resp.status,
                )
            records.extend(map(keep, page) if keep else page)
            offset += len(page)

            total = resp.total
            if total is not None:
                changed = changed or known not in (None, total)
                known = total
            # A total the records already here contradict is no total.
            total = known if known is not None and (known >= offset or not page) else None

            if total is None:
                if not pages:
                    start = 0  # it ignored the offset too
                    break
                if len(page) < limit:
                    break
            elif offset >= total:
                break
            elif not page:
                problem = (f"Buildium says there are {total} records, but they ran out "
                           f"after {offset}.")
                break
            if len(records) >= max_records:
                # If no total says whether that truncated anything, one more
                # request does, so the caller is never left guessing.
                if total is None:
                    probe = await self.request(
                        "GET", path, query={**(query or {}), "limit": 1, "offset": offset})
                    if not probe.data:
                        break
                problem = f"Stopped after {len(records)} records with more remaining."
                break

        if records and known is not None and known < offset:
            known = None
        return Scan(records, stopped=problem, changed=changed, start=start, total=known)

    # -- files: Buildium's two-step signed-URL flow ------------------------
    #
    # Neither upload nor download moves bytes through the Buildium API. Both
    # hand back a short-lived URL on separate storage infrastructure, and the
    # caller transfers the bytes there directly.
    #
    #   upload    POST .../files/uploads {metadata}  -> {UploadUrl, Headers, ...}
    #             PUT the raw bytes to UploadUrl, sending every entry of
    #             Headers as an actual HTTP header. UploadUrl is an AWS S3
    #             presigned PUT whose X-Amz-SignedHeaders covers each
    #             x-amz-meta-* header, so omitting even one — or sending the
    #             bytes as multipart/form-data instead of raw — fails with
    #             SignatureDoesNotMatch.
    #
    #   download  POST .../downloadrequest           -> {DownloadUrl}
    #             GET DownloadUrl. Expires after five minutes.
    #
    # The signed URL points at third-party storage, so the Buildium client
    # id and secret must never be attached to it. _transfer below uses a
    # bare client with no default headers for exactly that reason; sending
    # our credentials to a host named by an API response would leak them to
    # wherever that response pointed.

    # The two helpers below take their request path from the MCP caller. Each
    # is confined to the endpoints it exists for, in every deployment mode:
    # otherwise "download this file" is an arbitrary empty-body POST and
    # "upload this file" an arbitrary POST with a metadata body, in any mode
    # where writes are allowed at all — skipping the spec lookup and the
    # fixture tracker that call_endpoint applies. The check happens before
    # any request is built, so nothing reaches the network.

    @staticmethod
    def _check_signed_url(url: str, purpose: str) -> None:
        parsed = urlparse(url)
        if parsed.scheme != "https":
            raise BuildiumError(
                f"Refusing to {purpose} over {parsed.scheme or 'an unknown scheme'}: "
                f"the {purpose} URL returned by Buildium is not https."
            )
        if not parsed.netloc:
            raise BuildiumError(f"Buildium returned an unusable {purpose} URL.")

    async def _transfer(
        self, method: str, url: str, purpose: str, request_path: str, *,
        sent: int | None = None, **kwargs: Any,
    ) -> httpx.Response:
        """Exchange bytes with the storage host behind a signed URL.

        The URL is itself a credential for the file, so neither it nor an
        exception's text, which can quote it, reaches the log or the caller.
        """
        self._check_signed_url(url, purpose)

        async def https_only(request: httpx.Request) -> None:
            # Runs for every redirect hop too.
            self._check_signed_url(str(request.url), purpose)

        audit = {"method": method, "path": f"<signed {purpose} url for {request_path}>"}
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(120.0), event_hooks={"request": [https_only]}
            ) as transfer:
                resp = await transfer.request(method, url, **kwargs)
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            self._audit({**audit, "error": type(exc).__name__})
            retry = (
                "The file may not have arrived. Look for it in GET /v1/files "
                "before sending it again."
                if purpose == "upload" else "Nothing was saved. Try again."
            )
            raise BuildiumError(
                f"The {purpose} failed on the way to the storage host "
                f"({type(exc).__name__}). {retry}",
                uncertain=True,
            ) from exc
        self._audit({**audit, "status": resp.status_code,
                     "bytes": len(resp.content) if sent is None else sent})
        return resp

    async def upload_file(
        self,
        request_path: str,
        metadata: dict[str, Any],
        file_bytes: bytes,
        file_name: str,
    ) -> dict[str, Any]:
        """Run both halves of an upload. Returns the ticket plus the storage
        response status, so a caller can prove the bytes actually landed."""
        request_path = _confined(request_path, is_upload_request_path, "upload")
        try:
            ticket = await self.request("POST", request_path, body=metadata)
        except BuildiumError as exc:
            exc.uncertain = False  # it only asks where to send the file
            raise
        data = ticket.data if isinstance(ticket.data, dict) else {}
        upload_url = data.get("UploadUrl") or data.get("BucketUrl")
        if not upload_url:
            raise BuildiumError(
                f"POST {request_path} returned no UploadUrl, so there is nowhere "
                f"to send the bytes, and nothing was uploaded. Response keys: {sorted(data)}",
            )
        if data.get("UploadUrl"):
            sending: dict[str, Any] = {
                "content": file_bytes,
                "headers": {k: str(v) for k, v in (data.get("Headers") or {}).items()}}
        else:
            # A check's file goes by the older S3 form, fields first, file last.
            sending = {"data": {k: str(v) for k, v in (data.get("FormData") or {}).items()},
                       "files": {"file": (file_name, file_bytes)}}
        try:
            resp = await self._transfer("PUT" if data.get("UploadUrl") else "POST", upload_url,
                                        "upload", request_path, sent=len(file_bytes), **sending)
        except BuildiumError as exc:
            # The only way to look for the file later.
            exc.physical_file_name = data.get("PhysicalFileName")
            raise
        # 3xx too: a PUT is not redirected, so the bytes landed nowhere.
        if resp.status_code >= 300:
            # Only the code: the rest of an S3 error quotes the access key and
            # what was signed.
            code = re.search(r"<Code>([A-Za-z0-9]{1,64})</Code>", resp.text)
            error = BuildiumError(
                f"Buildium accepted the upload request but the storage host "
                f"rejected the bytes with HTTP {resp.status_code}. "
                "SignatureDoesNotMatch here means the signed headers were not "
                "reproduced exactly — every entry of the ticket's Headers must "
                "be sent verbatim as an HTTP header."
                + (f" The host's code was {code[1]}." if code else ""),
                status=resp.status_code,
            )
            error.physical_file_name = data.get("PhysicalFileName")
            raise error
        return {
            "physical_file_name": data.get("PhysicalFileName"),
            "storage_status": resp.status_code,
            "bytes_sent": len(file_bytes),
        }

    async def download_file(self, request_path: str) -> tuple[bytes, str]:
        """Run both halves of a download. Returns (bytes, content-type)."""
        request_path = _confined(request_path, is_download_request_path, "download")
        ticket = await self.request("POST", request_path)
        data = ticket.data if isinstance(ticket.data, dict) else {}
        url = data.get("DownloadUrl")
        if not url:
            raise BuildiumError(
                f"POST {request_path} returned no DownloadUrl. "
                f"Response keys: {sorted(data)}",
                status=ticket.status,
            )
        resp = await self._transfer("GET", url, "download", request_path,
                                    follow_redirects=True)
        if resp.status_code >= 300:
            raise BuildiumError(
                f"The download URL Buildium issued returned HTTP "
                f"{resp.status_code}. These URLs expire after five minutes; "
                "request a fresh one and retry.",
                status=resp.status_code,
            )
        return resp.content, resp.headers.get("content-type", "application/octet-stream")

    # -- error translation -------------------------------------------------

    def _translate(self, status: int, data: Any, method: str, path: str) -> BuildiumError:
        detail = ""
        if isinstance(data, dict):
            user_msg = str(data.get("UserMessage") or data.get("Message") or "")
            errors = data.get("Errors") or []
            if isinstance(errors, list) and errors:
                parts = [
                    f"{e.get('Key')}: {e.get('Value')}"
                    for e in errors
                    if isinstance(e, dict)
                ]
                detail = f"{user_msg} [{'; '.join(parts)}]" if parts else user_msg
            else:
                detail = user_msg
        elif data:
            detail = self.scrub(str(data))[:400]  # scrubbed whole, then cut

        base = f"{method} {path} failed with HTTP {status}"

        if status == 401:
            return BuildiumError(
                f"{base}: credentials rejected. Verify BUILDIUM_CLIENT_ID and "
                "BUILDIUM_CLIENT_SECRET, and that the key belongs to this "
                "environment — sandbox keys do not work against production and "
                "vice versa.",
                status=status,
            )
        if status == 403:
            return BuildiumError(
                f"{base}: authenticated but not authorized. The API key exists "
                "but lacks the resource scope for this endpoint. Enable it in "
                "Buildium under Settings -> Developer Tools -> (your key) -> "
                f"resource permissions. {detail}",
                status=status,
            )
        if status == 404:
            return BuildiumError(
                f"{base}: not found. Either the record does not exist or the "
                f"path is wrong — use buildium_search_endpoints to confirm. {detail}",
                status=status,
            )
        if status in (400, 422):
            hint = KNOWN_REQUIRED_HINTS.get(path, "")
            hint_text = f" Hint: this endpoint {hint}." if hint else ""
            cap = re.search(r"time range must be less than or equal to (\d+) days", detail)
            if cap:
                hint_text += f" Hint: {date_range_advice(int(cap[1]))}"
            return BuildiumError(
                f"{base}: request validation failed. {detail}{hint_text} "
                "Call buildium_describe_endpoint to see required fields and types.",
                status=status,
            )
        if status == 429:
            return BuildiumError(
                f"{base}: rate limited and retries exhausted. Back off and retry.",
                status=status,
            )
        if status >= 500:
            return BuildiumError(
                f"{base}: Buildium server error. This is upstream, not a problem "
                f"with the request. {detail}{_outcome_unknown(method, path)}",
                status=status,
            )
        return BuildiumError(f"{base}. {detail}", status=status)


def _outcome_unknown(method: str, path: str) -> str:
    """What to say after a write that got no proper answer. Repeated blindly, a
    charge that did go through is posted twice."""
    if (method in SAFE_METHODS or is_download_request_path(path)
            or is_upload_request_path(path)):
        return ""
    return " It may have gone through: check before sending it again."


def _finite(text: str) -> float | None:
    """1e999 is valid JSON and overflows to infinity, which is not."""
    value = float(text)
    return value if math.isfinite(value) else None


def _parse(resp: httpx.Response) -> Any:
    """The body as JSON that can be passed on, else as text.

    NaN and Infinity, a lone surrogate, or nesting too deep to read would each
    fail later, while the answer is being sent, and report a create that
    happened as one that did not.
    """
    if not resp.content:
        return None
    try:
        data = json.loads(resp.content, parse_constant=lambda _name: None,
                          parse_float=_finite)
        if b"\\ud" in resp.content.lower():
            text = json.dumps(data, ensure_ascii=False)
            data = json.loads(text.encode("utf-8", "replace"))
        return data
    except (ValueError, RecursionError):
        return resp.text


def _confined(path: str, allowed, purpose: str) -> str:
    """Normalize a caller-supplied path and refuse it unless `allowed` says yes."""
    if not path.startswith("/"):
        path = "/" + path
    if not allowed(path):
        raise BuildiumError(
            f"{path} is not a Buildium {purpose}-request endpoint, so "
            f"{purpose}_file will not POST to it. This helper is confined to the "
            f"seven {purpose} endpoints in every deployment mode; for anything "
            "else use buildium_call_endpoint, which applies the write guardrails.",
            status=None,
        )
    return path


_RETRY_AFTER_DEFAULT = 2.0
_RETRY_AFTER_MAX = 30.0


def _retry_after_seconds(value: str | None) -> float:
    """Seconds to wait before retrying, from a Retry-After header.

    The header is either a number of seconds or an HTTP date (RFC 9110). Only
    the number was handled, so a date raised ValueError out of the tool call.
    Anything unparseable or non-finite gets the default; the result is clamped
    to [0, 30] so a hostile or mistaken header cannot stall a call.
    """
    if not value or not value.strip():
        return _RETRY_AFTER_DEFAULT
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return _RETRY_AFTER_DEFAULT
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(seconds):
        return _RETRY_AFTER_DEFAULT
    return min(max(seconds, 0.0), _RETRY_AFTER_MAX)


async def _sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)
