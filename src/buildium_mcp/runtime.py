"""Deferred, staged startup.

The server used to build its config, spec index and HTTP client at import time.
That is fine when the only user is the person who wrote it — and hostile to
everyone else, because a missing API key then kills the process during import
and the operator sees a Python traceback in a log they may never read, rather
than a tool telling them what to set.

So startup happens on first use, in four stages that fail independently:

    A  mode, paths, env files      fails only on a malformed mode value
    B  Config                      fails on missing credentials or a bad host
    C  SpecIndex                   fails on a missing or corrupt spec
    D  client + fixture tracker    needs B

C depends on A but *not* on B. That is deliberate and worth the small amount of
plumbing it costs: with no credentials configured at all, the four spec-only
tools still work, so an agent can still explore the API surface and tell the
user exactly what is missing instead of failing blank.

Both success and failure are memoized. Without that, a broken configuration is
re-attempted once per tool call, which turns one clear error into one per tool.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import paths
from .changes import ChangeLog
from .client import BuildiumClient
from .config import (
    MODE_ENV_VAR,
    Config,
    ConfigError,
    DeploymentMode,
    load_config,
    load_env_files,
    parse_deployment_mode,
    without_userinfo,
    write_mode,
)
from .guards import FixtureTracker
from .spec import SpecIndex, load_index


# Startup is memoized, failure included, so fixing the configuration changes
# nothing until the process starts again. Every remedy has to say so, or the
# natural reading of "still broken after I fixed it" is that the fix was wrong.
RESTART_NOTE = (
    "Then restart the server: it reads its configuration once, when it starts. "
    "In Claude Desktop, turn the extension off and on again."
)


def _with_restart(remedy: str) -> str:
    return remedy if "restart" in remedy.lower() else f"{remedy.rstrip()} {RESTART_NOTE}"


class StartupError(RuntimeError):
    """Configuration is incomplete. Carries the fix, not just the complaint."""

    def __init__(self, message: str, *, remedy: str, stage: str):
        super().__init__(message)
        self.remedy = _with_restart(remedy)
        self.stage = stage


@dataclass(frozen=True)
class Runtime:
    config: Config
    index: SpecIndex
    client: BuildiumClient
    tracker: FixtureTracker
    changes: ChangeLog


_index: SpecIndex | None = None
_index_error: StartupError | None = None
_runtime: Runtime | None = None
_runtime_error: StartupError | None = None
_env_files: list[str] | None = None


def reset() -> None:
    """Drop every memoized stage. Tests only."""
    global _index, _index_error, _runtime, _runtime_error, _env_files
    _index = _index_error = _runtime = _runtime_error = _env_files = None


def _load_env_files() -> list[str]:
    """Read the .env files, once. buildium_health asks for the status on every
    call, and must not be a way to change the configuration."""
    global _env_files
    if _env_files is None:
        _env_files = load_env_files()
    return _env_files


def get_index() -> SpecIndex:
    """Stages A + C. Needs no credentials."""
    global _index, _index_error
    if _index is not None:
        return _index
    if _index_error is not None:
        raise _index_error

    try:
        spec_path = paths.resolve_spec_path()
        if not spec_path.is_file():
            raise StartupError(
                f"OpenAPI spec not found at {spec_path}",
                remedy=(
                    "The spec ships inside this package, so this usually means a "
                    "broken install. Reinstall buildium-mcp, or point "
                    "BUILDIUM_SPEC_PATH at a copy of the Buildium OpenAPI JSON."
                ),
                stage="spec",
            )
        _index = load_index(spec_path)
        return _index
    except StartupError as exc:
        _index_error = exc
        raise
    except Exception as exc:  # malformed JSON, unreadable file
        _index_error = StartupError(
            f"Could not load the OpenAPI spec: {exc}",
            remedy="Check BUILDIUM_SPEC_PATH, or reinstall buildium-mcp.",
            stage="spec",
        )
        raise _index_error from exc


def get_runtime() -> Runtime:
    """Stages A + B + C + D. Everything that talks to Buildium needs this."""
    global _runtime, _runtime_error
    if _runtime is not None:
        return _runtime
    if _runtime_error is not None:
        raise _runtime_error

    try:
        index = get_index()
        try:
            config = load_config(_load_env_files())
        except ConfigError as exc:
            raise StartupError(
                str(exc),
                remedy=_remedy_for(str(exc)),
                stage=_stage_for(str(exc)),
            ) from exc
        except Exception as exc:  # an unreadable .env, say
            raise StartupError(
                f"Could not load configuration: {type(exc).__name__}: {exc}",
                remedy="Check that every .env under env_files_searched is "
                       "readable.",
                stage="config",
            ) from exc
        # Anything that escapes here as a bare exception, rather than a
        # StartupError, is raised by every tool and by buildium_health too.
        # httpx reads SSL_CERT_FILE when the client is built, so a stale
        # path in the environment is enough.
        try:
            client = BuildiumClient(config)
        except Exception as exc:
            raise StartupError(
                f"Could not create the HTTP client: {type(exc).__name__}: {exc}",
                remedy=(
                    "This is almost always TLS or proxy configuration in the "
                    "server's environment. Check SSL_CERT_FILE, SSL_CERT_DIR and "
                    "HTTPS_PROXY in your MCP client's env block and your shell."
                ),
                stage="client",
            ) from exc
        _runtime = Runtime(
            config=config,
            index=index,
            client=client,
            tracker=FixtureTracker(config),
            changes=ChangeLog(config, client.scrub),
        )
        return _runtime
    except StartupError as exc:
        _runtime_error = exc
        raise


def _stage_for(message: str) -> str:
    """Name the thing that is actually wrong, not the stage that noticed."""
    if "host" in message or "BUILDIUM_BASE_URL" in message:
        return "base_url"
    return "credentials"


def _remedy_for(message: str) -> str:
    if "CLIENT_ID" in message or "CLIENT_SECRET" in message:
        return (
            "Set BUILDIUM_CLIENT_ID and BUILDIUM_CLIENT_SECRET. In Claude Desktop, "
            "enter them in the extension's settings. Otherwise pass them in your "
            "MCP client's env block, or put them in "
            f"{paths.config_dir() / '.env'}. Create a key in Buildium under "
            "Settings > Developer Tools (requires a Premium subscription with the "
            "Open API enabled)."
        )
    if "production host" in message:
        return (
            "Either point BUILDIUM_BASE_URL at the sandbox, or set "
            "BUILDIUM_DEPLOYMENT_MODE to production-readonly, "
            "production-readonly-files, or production-write."
        )
    if "unrecognized host" in message or "BUILDIUM_BASE_URL" in message:
        return "BUILDIUM_BASE_URL must be https://apisandbox.buildium.com or https://api.buildium.com."
    return "See the README for configuration."


@dataclass(frozen=True)
class StartupStatus:
    """A description of startup that is safe to render even when it failed."""

    mode: DeploymentMode
    mode_source: str
    ok: bool
    stage: str | None
    error: str | None
    remedy: str | None
    checks: dict[str, str]
    base_url: str | None
    spec_path: str
    operations: int | None
    run_log: str | None
    log_dir_error: str | None
    env_files_loaded: tuple[str, ...]
    write_mode: str
    writes_allowed: bool
    download_requests_allowed: bool
    change_log: str | None = None
    change_log_disabled_reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "deployment_mode": self.mode.value,
            "deployment_mode_source": self.mode_source,
            "environment": self.mode.label,
            "writes_allowed": self.writes_allowed,
            "download_requests_allowed": self.download_requests_allowed,
            "write_mode": self.write_mode,
            "base_url": self.base_url,
            "spec": self.spec_path,
            "operations_indexed": self.operations,
            "audit_log": self.run_log,
            "audit_log_disabled_reason": self.log_dir_error,
            "change_log": self.change_log,
            "change_log_disabled_reason": self.change_log_disabled_reason,
            "env_files_loaded": list(self.env_files_loaded),
            "env_files_searched": [str(p) for p in paths.env_file_candidates()],
            "checks": self.checks,
        }


def startup_status() -> StartupStatus:
    """Describe startup without raising, whatever state it is in.

    This is what buildium_health reports and what the banner renders. It must
    never raise: a server that cannot say why it is broken is worse than one
    that is broken.
    """
    import os

    checks: dict[str, str] = {}

    # First, because a .env may set the mode. Read afterwards, a server that
    # was configured read-only and then failed to start called itself a
    # writable sandbox. A file that cannot be read is reported by get_runtime.
    try:
        env_files = tuple(_load_env_files())
    except Exception:
        env_files = ()

    try:
        mode, mode_source = parse_deployment_mode(os.getenv(MODE_ENV_VAR))
        checks["mode"] = "ok"
    except ConfigError as exc:
        return StartupStatus(
            mode=DeploymentMode.SANDBOX, mode_source="default", ok=False,
            stage="mode", error=str(exc),
            remedy=_with_restart("Set BUILDIUM_DEPLOYMENT_MODE to one of: "
                                 + ", ".join(m.value for m in DeploymentMode) + "."),
            checks={"mode": str(exc)}, base_url=None,
            spec_path=str(paths.resolve_spec_path()), operations=None,
            run_log=None, log_dir_error=None, env_files_loaded=env_files,
            write_mode=write_mode(), writes_allowed=False,
            download_requests_allowed=False,
        )

    spec_path = paths.resolve_spec_path()
    operations: int | None = None
    try:
        operations = len(get_index().endpoints)
        checks["spec"] = f"ok ({operations} operations)"
    except StartupError as exc:
        checks["spec"] = str(exc)

    run_log, _artifact, log_dir_error = paths.resolve_log_paths()
    checks["audit_log"] = log_dir_error or "ok"
    change_log, change_log_error = paths.resolve_change_log()
    if change_log is None and change_log_error is None:
        change_log_error = "disabled by BUILDIUM_CHANGE_LOG: changes cannot be undone"
    checks["change_log"] = change_log_error or "ok"
    change_status = {"change_log": str(change_log) if change_log else None,
                     "change_log_disabled_reason": change_log_error}

    try:
        runtime = get_runtime()
    except StartupError as exc:
        checks.setdefault(exc.stage, str(exc))
        return StartupStatus(
            mode=mode, mode_source=mode_source, ok=False, stage=exc.stage,
            error=str(exc), remedy=exc.remedy, checks=checks,
            base_url=without_userinfo(os.getenv("BUILDIUM_BASE_URL") or "") or None,
            spec_path=str(spec_path),
            operations=operations, run_log=str(run_log) if run_log else None,
            log_dir_error=log_dir_error, env_files_loaded=env_files,
            write_mode=write_mode(), writes_allowed=mode.writes_allowed,
            download_requests_allowed=mode.download_requests_allowed,
            **change_status,
        )

    config = runtime.config
    # Present, not proven: this function makes no request.
    checks["credentials"] = "set (not verified: Buildium checks them on the first request)"
    return StartupStatus(
        mode=config.mode, mode_source=config.mode_source, ok=True, stage=None,
        error=None, remedy=None, checks=checks, base_url=config.base_url,
        spec_path=str(config.spec_path), operations=operations,
        run_log=str(config.run_log) if config.run_log else None,
        log_dir_error=config.log_dir_error,
        env_files_loaded=config.env_files_loaded,
        write_mode=config.write_mode, writes_allowed=config.writes_allowed,
        download_requests_allowed=config.download_requests_allowed,
        **change_status,
    )
