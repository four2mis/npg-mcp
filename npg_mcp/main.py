"""NginxProxyGuard MCP server — streamable-http transport."""

from __future__ import annotations

import asyncio
import csv
import hmac
import io
import json
import logging
import os
import re
import secrets
import time
import warnings
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import quote

# Suppress MCP SDK v1.x pydantic-settings warning for unresolved forward
# reference in FastMCP.lifespan — harmless, fixed in MCP SDK 2.x
warnings.filterwarnings(
    "ignore",
    message=".*lifespan.*incomplete definition.*",
    category=UserWarning,
    module="pydantic_settings",
)

import httpx  # noqa: E402  (third-party import after filterwarnings setup)
from mcp.server import transport_security  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402

import npg_mcp.client as client_mod  # noqa: E402
import npg_mcp.resultcap as resultcap  # noqa: E402
import npg_mcp.scopefilter as scopefilter  # noqa: E402
import npg_mcp.toolsets as toolsets  # noqa: E402
from npg_mcp.upstream_models import _validate_kwargs  # noqa: E402

logger = logging.getLogger("npg_mcp.main")

# Context variable for per-request token (future use)
_current_token: ContextVar[str] = ContextVar("npg_token", default="")

# Context variable for the per-request correlation ID. Set once per inbound
# MCP request by _access_log_middleware; consumed by NPGClient per-call
# logging so inbound request lines and their outbound NPG API lines share a
# unique req=r-<8 hex> prefix. Default "" keeps code paths outside a request
# (startup, stdio transport, /health probe) logging cleanly without it.
_request_id: ContextVar[str] = ContextVar("npg_request_id", default="")

# Maximum bytes of an inbound request body the access-log middleware keeps for
# JSON-RPC method/tool-name extraction. JSON-RPC requests are tiny; anything
# bigger is a streaming payload (multipart uploads, base64 backup restore) and
# must not be duplicated in memory just to write a log line.
_LOG_BODY_CAP = 65536
# Longest caller-controlled log field (JSON-RPC method / tool name) written to
# a log line — bounds log volume and keeps one record on one line.
_LOG_FIELD_MAX = 120

# /health probe cache: one in-flight outbound probe at a time, result reused
# for this many seconds so anonymous health checks cannot stall the event loop
# or amplify probe traffic against the NPG API.
_HEALTH_PROBE_TTL_SECONDS = 5.0


def _setup_logging() -> None:
    """Configure stdlib logging for container output.

    Level is controlled by NPG_LOG_LEVEL (default INFO). INFO logs one line per
    inbound MCP request (RPC method, tool name, client IP, status, duration) and
    one line per outbound NPG API call. DEBUG surfaces library-level detail
    (uvicorn, mcp SDK, httpx) on top of the structured lines.
    """
    level_name = os.environ.get("NPG_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, None)
    if not isinstance(level, int):
        level = logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        # force=True replaces the plain "%(message)s" handler that FastMCP
        # installs at import time, so our timestamped format is used.
        force=True,
    )
    if level > logging.DEBUG:
        # These libraries log one INFO line per request/session, duplicating
        # our structured MCP request + NPG API lines. Keep >= WARNING unless
        # the user explicitly opts into DEBUG.
        for noisy in (
            "httpx",
            "httpcore",
            "sse_starlette.sse",
            "mcp.server.lowlevel.server",
            "mcp.server.streamable_http",
        ):
            logging.getLogger(noisy).setLevel(logging.WARNING)


def _sanitize_log_field(value: str) -> str:
    """Make a caller-controlled string safe for a single log line.

    JSON-RPC method and tool names come straight from the request body, so a
    caller can embed CR/LF/control characters to forge additional log lines or
    corrupt log-based monitoring. Collapse every control character to a space
    and cap the length so the note can never split or flood a log record.
    """
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", value)
    return cleaned[:_LOG_FIELD_MAX]


def _request_note(body: bytes) -> str:
    """Extract a short RPC/tool identifier from a JSON-RPC body for log lines.

    Only the JSON-RPC method and the tool name are read; argument payloads,
    headers, and tokens are never logged. The extracted values are sanitized
    (control characters removed, length capped) before they reach the log.
    Returns "" when the body is not parseable JSON-RPC.
    """
    if not body:
        return ""
    try:
        data = json.loads(body[:65536].decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    rpc = data.get("method")
    if rpc == "tools/call":
        params = data.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        if isinstance(name, str):
            return f" tool={_sanitize_log_field(name)}"
        return " rpc=tools/call"
    if isinstance(rpc, str):
        return f" rpc={_sanitize_log_field(rpc)}"
    return ""


def _new_request_id() -> str:
    """Generate a fresh, collision-resistant per-request correlation ID.

    Format ``r-<8 hex chars>`` — short enough for easy scanning in container
    logs, random enough that concurrent clients never share one. Derived from
    ``secrets.token_hex`` (NOT from any request content, token, or payload),
    so it never leaks sensitive material and appears only in log lines.
    """
    return f"r-{secrets.token_hex(4)}"


def _access_log_middleware(app):
    """Log one line per inbound HTTP request to the MCP endpoint.

    Each line carries the HTTP method/path, the JSON-RPC method and tool name
    (when the body is JSON-RPC), the client IP, the response status, and the
    duration — so users can debug what requests the server is getting and where
    they failed. A unique per-request correlation ID (``req=r-<8 hex>``) is
    generated for every inbound request and propagated through a ContextVar,
    so outbound NPG API calls made by the same request share the same
    ``req=`` prefix in their log lines. The request body is only snapshotted
    for tool-name extraction and forwarded to the app unchanged; headers,
    tokens, and argument payloads are never logged. Unhandled exceptions are
    logged with a traceback.
    """

    async def _middleware(scope, receive, send):
        if scope["type"] != "http":
            await app(scope, receive, send)
            return

        method = scope.get("method", "")
        path = scope.get("path", "")
        client = scope.get("client") or ("", 0)
        client_ip = str(client[0] or "")

        chunks: list[bytes] = []
        buffered = 0

        async def _tee_receive():
            nonlocal buffered
            message = await receive()
            if message["type"] == "http.request" and message.get("body"):
                room = _LOG_BODY_CAP - buffered
                if room > 0:
                    chunk = message["body"][:room]
                    chunks.append(chunk)
                    buffered += len(chunk)
            return message

        status = {"code": 0}
        start = time.perf_counter()

        async def _send(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        # One correlation ID per inbound request, propagated through the
        # ContextVar so NPGClient per-call logging emits the same req= prefix.
        request_id = _new_request_id()
        _request_id.set(request_id)
        client_mod.set_request_id(request_id)
        try:
            await app(scope, _tee_receive, _send)
        except Exception:
            ms = (time.perf_counter() - start) * 1000
            logger.exception(
                "MCP request %s %s req=%s client=%s -> unhandled error (%d ms)",
                method, path, request_id, client_ip, ms,
            )
            raise
        else:
            ms = (time.perf_counter() - start) * 1000
            note = _request_note(b"".join(chunks))
            logger.info(
                "MCP request %s %s%s req=%s client=%s -> %s (%d ms)",
                method, path, note, request_id, client_ip, status["code"] or "?", ms,
            )
        finally:
            _request_id.set("")
            client_mod.set_request_id("")

    return _middleware


def _probe_npg(timeout: float = 3.0) -> bool:
    """Return True when the NPG API is reachable with the configured token.

    Uses a short-lived throwaway httpx client (NOT the pooled singleton, whose
    30s timeout would block health checks) to GET /api/v1/settings — a
    lightweight, side-effect-free endpoint that proves the NPG base URL is
    reachable and the API token is accepted. Any transport/HTTP error (NPG
    down, wrong URL, missing/expired token) is caught and reported as False;
    this function never raises. The probe path never logs tokens or secrets.
    """
    try:
        token = os.environ.get("NPG_API_TOKEN", "").strip()
        # Same cleartext-HTTP guard as NPGClient: an insecure base URL is a
        # configuration error, not a healthy deployment.
        client_mod.validate_base_url(client_mod.get_base_url(), token)
        client = httpx.Client(
            base_url=client_mod.get_base_url(),
            timeout=timeout,
            follow_redirects=True,
        )
        try:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            resp = client.get("/api/v1/settings", headers=headers)
            return resp.status_code < 500
        finally:
            client.close()
    except Exception:
        return False


def _health_app(exposed_tools: int):
    """Build a minimal Starlette app exposing the unauthenticated /health route.

    The route is plain HTTP — NOT an MCP tool — and is mounted OUTSIDE the
    bearer-auth middleware so a container healthcheck can call it without
    carrying MCP_API_TOKEN. Anonymous callers get only a minimal liveness
    body (``{"status": "ok"}`` / 503 ``{"status": "error"}``); the operational
    detail (tool count, NPG reachability, error reason) is returned only when
    the request carries the configured MCP_API_TOKEN as a bearer token.

    The NPG probe is offloaded with ``asyncio.to_thread`` (it is a blocking
    httpx call), single-flighted, and cached for
    ``_HEALTH_PROBE_TTL_SECONDS`` — anonymous callers cannot stall the event
    loop with repeated probes or amplify traffic against the NPG API. stdio
    transport never builds this app.
    """
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse

    probe_cache: dict = {"at": 0.0, "ok": False, "task": None}

    async def _cached_probe() -> bool:
        """Return the cached probe result, refreshing it at most every TTL."""
        now = time.monotonic()
        task = probe_cache["task"]
        if task is not None and now - probe_cache["at"] < _HEALTH_PROBE_TTL_SECONDS:
            return bool(probe_cache["ok"])
        if task is None or task.done():
            task = asyncio.ensure_future(asyncio.to_thread(_probe_npg))
            probe_cache["task"] = task
        try:
            ok = bool(await asyncio.shield(task))
        except Exception:
            ok = False
        probe_cache["at"] = time.monotonic()
        probe_cache["ok"] = ok
        return ok

    def _detail_authorized(request) -> bool:
        token = os.environ.get("MCP_API_TOKEN", "").strip()
        if not token:
            return False
        auth = request.headers.get("authorization", "")
        return hmac.compare_digest(auth, f"Bearer {token}")

    async def _health(request) -> JSONResponse:
        token_ok = bool(os.environ.get("NPG_API_TOKEN", "").strip())
        reachable = await _cached_probe()
        detailed = _detail_authorized(request)
        if not token_ok or not reachable:
            body: dict = {"status": "error"}
            if detailed:
                body = {
                    "status": "error",
                    "tools": exposed_tools,
                    "npg_reachable": reachable,
                    "error": (
                        "NPG_API_TOKEN not configured"
                        if not token_ok
                        else "NPG API unreachable"
                    ),
                }
            return JSONResponse(body, status_code=503)
        if detailed:
            return JSONResponse(
                {"status": "ok", "tools": exposed_tools, "npg_reachable": True}
            )
        return JSONResponse({"status": "ok"})

    app = Starlette()
    app.add_route("/health", _health, methods=["GET"])
    return app


def _load_transport_security() -> transport_security.TransportSecuritySettings:
    """Build scoped transport-security settings from env config.

    Restricts which Host headers and Origins the MCP endpoint will accept,
    and keeps DNS-rebinding protection enabled by default. Configure via:
      - MCP_ALLOWED_HOSTS   comma-separated "host:port" (e.g. "localhost:8081,proxy.example.com:443")
      - MCP_ALLOWED_ORIGINS comma-separated origins (e.g. "https://proxy.example.com")
      - MCP_REBINDING_PROTECTION  "true"/"false" (default true)
    """
    default_hosts = [
        f"127.0.0.1:{os.environ.get('MCP_PORT', '8081')}",
        f"localhost:{os.environ.get('MCP_PORT', '8081')}",
    ]
    hosts = os.environ.get("MCP_ALLOWED_HOSTS", "").strip()
    if hosts:
        host_list = [h.strip() for h in hosts.split(",") if h.strip()]
    else:
        host_list = list(default_hosts)

    origins = os.environ.get("MCP_ALLOWED_ORIGINS", "").strip()
    origin_list = [o.strip() for o in origins.split(",") if o.strip()] if origins else []

    rebinding = os.environ.get("MCP_REBINDING_PROTECTION", "true").lower() not in ("false", "0", "no")

    return transport_security.TransportSecuritySettings(
        enable_dns_rebinding_protection=rebinding,
        allowed_hosts=host_list,
        allowed_origins=origin_list,
    )


def _package_version() -> str:
    """The installed npg-mcp distribution version ("unknown" if not installed).

    Needed for ``initialize``→``serverInfo.version``: FastMCP has no ``version=``
    parameter in mcp 1.29/1.30 and never forwards one to the low-level server, so
    without this the SDK falls back to ``pkg_version("mcp")`` and reports the *MCP
    SDK's* version instead of ours — a client then cannot tell which npg-mcp build
    it is talking to. The version's single source of truth stays ``pyproject.toml``.
    """
    try:
        from importlib.metadata import version as _dist_version

        return _dist_version("npg-mcp")
    except Exception:  # bare source checkout without installed metadata
        return "unknown"


mcp = FastMCP(
    name="npg-mcp",
    instructions=(
        "Manage NginxProxyGuard reverse proxy hosts, certificates, and nginx configuration. "
        "When the server runs with NPG_DRY_RUN=1, mutating tools return the exact request "
        "they WOULD send ({\"dry_run\": true, \"method\", \"path\", \"body\", ...}) instead of "
        "executing — no changes are applied."
    ),
    stateless_http=True,
    host=os.environ.get("MCP_HOST", "0.0.0.0"),
    port=int(os.environ.get("MCP_PORT", "8081")),
    transport_security=_load_transport_security(),
)

# FastMCP does not forward a server version to the low-level MCP server (the
# instance above has no `version=` parameter), so `initialize`→`serverInfo.version`
# fell back to the mcp SDK's own package version. Brand the low-level server with
# npg-mcp's version so clients can identify the build they are connected to.
mcp._mcp_server.version = _package_version()


def _get_client() -> client_mod.NPGClient:
    """Get NPG client authenticated with an API token.

    Auth priority (highest first):
    1. NPG_API_TOKEN env var — long-lived API token (ng_... format).
       Immune to password changes; preferred for production.
       Uses a module-level singleton client with a persistent httpx connection
       pool, reused across all tool calls instead of opening a new TCP
       connection per request.
    2. Per-request ContextVar token (set by MCP middleware).
       Creates a throwaway client (the token changes per request).
    """
    # 1. Long-lived API token — use pooled singleton
    api_token = os.environ.get("NPG_API_TOKEN", "").strip()
    if api_token:
        return client_mod.get_singleton(api_token)

    # 2. Per-request token from ContextVar — fresh client each time
    token = client_mod.get_token()
    if token:
        return client_mod.NPGClient(token=token)

    raise RuntimeError(
        "NPG_API_TOKEN environment variable not set."
    )


async def _api(callable_, *args, **kwargs):
    """Run a blocking NPGClient HTTP call in a worker thread.

    Every outbound NPG API call goes through here so a slow endpoint
    (long timeout, log/backup download, full sync) cannot stall the single
    asyncio event loop while other MCP requests are in flight.
    ContextVars propagate into the thread automatically, so per-request
    token/request-id correlation keeps working unchanged.
    """
    return await asyncio.to_thread(callable_, *args, **kwargs)


# Concurrency caps for the bulk fan-out tools. All caps are per-call (one
# bulk tool invocation), never global: the shared client is a thin wrapper
# over httpx and the NPG API rate-limits by request, so the goal is to keep
# each batch's in-flight request count bounded and predictable.
_BULK_WRITE_CONCURRENCY = 8    # parallel PUT/DELETE per bulk mutator batch
_BULK_RENEW_CONCURRENCY = 4    # ACME-friendly cap for bulk certificate renewals
_BULK_HOST_CONCURRENCY = 16    # concurrent per-host workers in npg_bulk_get_proxy_host_full
_BULK_SECTION_CONCURRENCY = 8  # concurrent section GETs per host worker (two-level cap)
# Concurrency cap for the bulk upstream probe. Each unit of work here is a
# real network dial to a backend (not a cheap config GET): the API's probe
# spends up to 5s per host and may retry private targets via curl inside the
# nginx container, so the cap stays below _BULK_SECTION_CONCURRENCY.
_BULK_PROBE_CONCURRENCY = 6


async def _gather_bounded(limit: int, coros) -> list:
    """Gather coroutines with a hard concurrency cap of ``limit``.

    Uses a per-call ``asyncio.Semaphore`` (created inside the running loop —
    a module-level semaphore binds to whichever loop first awaits it and
    raises ``RuntimeError`` when reused from another loop, so it must be
    per-call). ``asyncio.gather`` preserves input order in its result list
    regardless of completion order, so callers consume results positionally
    exactly like the sequential loop they replace (byte-identical response
    shapes). Exceptions propagate from gather — each coroutine must handle
    its own errors when per-entry failure isolation is required, which every
    bulk tool here does.
    """
    sem = asyncio.Semaphore(limit)

    async def _run(coro):
        async with sem:
            return await coro

    return await asyncio.gather(*(_run(coro) for coro in coros))


def _id_path(id_val) -> str:
    """Convert an ID (int or str) to a URL-safe string for path interpolation.

    Percent-encodes every URL-unsafe character (``safe=""``) so a stray ``/``,
    space, or ``#`` in an identifier can never be reinterpreted as path
    structure by httpx or the API — a malformed id fails as a clean 404
    instead of hitting a different endpoint. UUIDs, digits, and typical slugs
    contain only quote-invariant characters, so real ids pass through
    byte-for-byte unchanged.
    """
    return quote(str(id_val), safe="")


def _id_str(id_val) -> str:
    """Convert an ID (int or str) to a plain string for NON-URL contexts.

    Use for JSON body values (``certificate_id`` etc.), response dict keys,
    and display strings — these must stay raw; a ``%XX``-encoded value sent
    in a body would not match the id the API stored.
    """
    return str(id_val)


# Static, machine-readable hints attached to error results. Each hint is a
# fixed string keyed by the SANITIZED exception's status class — never derived
# from upstream response bodies — so adding hints cannot leak API error text.
_ERROR_HINT_400 = (
    "Request rejected by the NPG API (400). Check the nested 'error' detail and "
    "compare each field against the tool's REQUIRED params — the most common "
    "cause is a field-name mismatch or a value the API rejects."
)
_ERROR_HINT_401_403 = (
    "Authentication/permission failure. Verify NPG_API_TOKEN is set to a valid "
    "ng_... API token with the required permissions (tokens survive password "
    "changes; browser sessions do not)."
)
_ERROR_HINT_404 = (
    "Endpoint not found. The target may be absent in the bridged NPG release "
    "or the ID may not exist — call npg_get_server_info to check the NPG "
    "version, then list resources to confirm the ID."
)
_ERROR_HINT_409 = (
    "Conflict. The resource may already exist or still be referenced by "
    "another object — list current resources before retrying."
)
_ERROR_HINT_429 = (
    "Rate-limited by the NPG API. The client already retried with backoff; "
    "wait ~5 minutes for the window to reset before retrying."
)
_ERROR_HINT_5XX = (
    "NPG API server error (5xx) — transient or an upstream bug. Retry once, "
    "then run npg_system_self_check to diagnose the NPG subsystems."
)
_ERROR_HINT_RETRIES = (
    "NPG API unreachable after retries — the client retried connect/read/"
    "timeout errors automatically. Check that the NPG API is up and reachable; "
    "npg_get_server_info reports reachability."
)
_ERROR_HINT_TRANSPORT = (
    "Transport failure reaching the NPG API (connection error or timeout). "
    "Check that the NPG API is running; npg_get_server_info reports "
    "reachability."
)
_ERROR_HINT_TOKEN = (
    "Server configuration error: NPG_API_TOKEN is not set. The operator must "
    "configure a long-lived ng_... API token before tools can call the NPG API."
)
_ERROR_HINT_INPUT = (
    "Invalid input — the request failed local validation before any API call. "
    "Fix the value named in 'error' (see the tool's REQUIRED params) and retry."
)
_ERROR_HINT_DEFAULT = (
    "Unexpected MCP-layer failure. Retry the call once; if it persists, report "
    "the tool name and 'error' text to the npg-mcp maintainers."
)


def _error_hint(e: Exception) -> str:
    """Map a sanitized exception to a static playbook hint string.

    Pure function of the exception text — never inspects upstream response
    bodies (those never reach the exception: NPGClient sanitizes them into
    ``NPG API returned HTTP <status>[: <detail>]``) and never performs I/O.
    The status is read from the client's own fixed message prefix, so hints
    stay static strings keyed by status class.
    """
    text = str(e)
    m = re.search(r"NPG API returned HTTP (\d{3})", text)
    if m:
        status = int(m.group(1))
        if status == 429:
            return _ERROR_HINT_429
        if 500 <= status <= 599:
            return _ERROR_HINT_5XX
        if status in (401, 403):
            return _ERROR_HINT_401_403
        if status == 404:
            return _ERROR_HINT_404
        if status == 409:
            return _ERROR_HINT_409
        return _ERROR_HINT_400
    if "failed after retries" in text:
        return _ERROR_HINT_RETRIES
    if "NPG API request failed" in text:
        return _ERROR_HINT_TRANSPORT
    if "NPG_API_TOKEN" in text:
        return _ERROR_HINT_TOKEN
    if isinstance(e, (ValueError, TypeError)):
        return _ERROR_HINT_INPUT
    return _ERROR_HINT_DEFAULT


def _error_result(e: Exception) -> dict:
    """Build the standard failure envelope with a machine-readable hint.

    Every tool's ``except Exception`` block returns this so clients always get
    ``{"success": False, "error": str(e), "hint": <static playbook string>}``.
    Adding the ``hint`` key is backward-compatible: callers checking only
    ``success``/``error`` are unaffected.
    """
    return {"success": False, "error": str(e), "hint": _error_hint(e)}


def _entry_error(entry: dict, exc: Exception) -> dict:
    """Record a per-item bulk failure with the standard static hint.

    Bulk tools isolate failures per item, so a partial batch must carry the
    same ``error`` + ``hint`` pair a single-tool failure exposes through
    :func:`_error_result` — otherwise the status->playbook mapping (401/403
    token scope, 404 missing id, 409 conflict, 429 rate limit, 5xx upstream)
    is lost exactly when per-entry guidance matters most. Purely additive:
    callers keying on ``success``/``error``/``result`` are unaffected.
    """
    entry["error"] = str(exc)
    entry["hint"] = _error_hint(exc)
    return entry


def _mutate_result(data, message: str | None = None) -> dict:
    """Normalize a mutating tool's result shape.

    Normal mode: returns ``message`` when given (deletes, bare sync calls —
    matching the pre-feature shape), otherwise the API's ``data``.
    Dry-run mode (NPG_DRY_RUN=1): the client returns a structured payload
    instead of executing; surface it as ``data`` so callers can inspect the
    exact request that WOULD have been sent.

    Every delete-family tool passes a ``message``; ``tests/test_delete_response_shape.py``
    enforces it. ``NPGClient.delete()`` returns ``None`` for a 204, so a raw
    ``{"success": True, "data": data}`` return would surface ``data: null``.
    """
    if isinstance(data, dict) and data.get(client_mod.DRY_RUN_KEY):
        return {"success": True, "data": data}
    if message is not None:
        return {"success": True, "message": message}
    return {"success": True, "data": data}


# Local-variable names that must never leak into an API request body.
_INTERNAL_BODY_KEYS = frozenset({"self", "c", "body"})

# Hard cap on host_ids per bulk call. A bulk tool replaces N sequential MCP
# calls — it is not meant to sweep the whole inventory in one shot, so any
# call asking for more than this is rejected outright (ValueError) instead of
# being partially executed.
_BULK_HOST_LIMIT = 50

# Hard cap on host_ids per bulk EXPORT call. An export bundle carries all 11
# config sections of one host, so batches are deliberately smaller than the
# 50-host read cap: 20 bundles is already a multi-megabyte payload and the
# result cap kicks in well before a whole-inventory sweep could fit.
_BULK_EXPORT_HOST_LIMIT = 20

# Hard cap on cert_ids per bulk renewal call. Renewals hit Let's Encrypt/ACME
# rate limits, so batches stay far below the 50-host bulk cap to avoid
# exhausting quotas for the whole deployment.
_BULK_CERT_LIMIT = 20

# Cap on raw text returned inside one npg_download_log_file tool result. A
# multi-MB access log inside a single MCP response is a JSON-RPC framing / SSE
# parsing hazard and instantly floods any agent's context window. Responses at
# or below the cap pass through unchanged; larger ones return the first cap
# bytes plus truncation metadata (see the tool's description). Paging deeper
# into the remainder is what npg_view_log_file(offset/lines) is for.
_LOG_DOWNLOAD_MAX_BYTES = 262144  # 256 KB

# ── Log filter enums (client-side validation) ─────────────────────────────
# The NPG API DROPS an unrecognised log filter instead of rejecting it: the
# swagger for GET /logs says log_type/severity/block_reason outside their enum
# and unparseable numbers/timestamps are "silently ignored -- the response is
# then *less* filtered than requested", and sort_by falls back to created_at
# DESC. A typo is therefore indistinguishable from a working filter, and
# log_type=<typo> returns MORE rows than log_type=access (every log type).
# Only the status-code filters are validated upstream (400). Validating here
# turns a silently wrong count into an actionable error naming the accepted
# values. Drift: swagger.yaml `GET /logs` parameters -> *.enum is the source
# of truth; extend these sets when a new NPG release adds a value.
#
# These filters stay declared ``str | None`` and are validated in the tool body
# rather than typed ``Literal[...]``: a pydantic Literal rejects ``""`` at the
# transport layer, but a blank value must keep meaning "not set" (the request
# stays byte-identical for callers that build params conditionally), and the
# rejection has to arrive as the {"success": False, "error", "hint"} envelope
# agents already parse instead of an opaque validation error.
_BLOCK_REASONS = frozenset({
    "blocked", "none", "waf", "bot_filter", "rate_limit", "geo_block",
    "exploit_block", "banned_ip", "uri_block", "cloud_provider_challenge",
    "cloud_provider_block", "access_denied", "filter_subscription",
})
_SEVERITIES = frozenset({
    "debug", "info", "notice", "warn", "error", "crit", "alert", "emerg",
})
_SORT_BY = frozenset({
    "created_at", "timestamp", "body_bytes_sent", "request_time",
    "status_code", "client_ip", "host",
})
_STATUS_CLASSES = frozenset({"1xx", "2xx", "3xx", "4xx", "5xx"})
_LOG_TYPES = frozenset({"access", "error", "modsec", "stream"})
_SORT_ORDERS = frozenset({"asc", "desc"})
_HTTP_METHODS = frozenset({
    "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "CONNECT",
    "TRACE",
})

# ``GET /logs/stats`` takes the ``/logs`` filter set minus pagination and
# sorting, and since NPG 2.75.0 that includes proxy_host_id, rule_id, severity,
# upstream_addr and upstream_status (#429). Up to 2.74.2 those five were
# SILENTLY IGNORED there — probed against the running API, the stats endpoint
# answered with the UNFILTERED count while the same filter narrowed GET /logs —
# so this tool rejected them rather than hand an agent a confidently wrong
# number. Upstream fixed it; probed again on 2.75.0 (baseline 5: severity=crit
# 2/2 on both endpoints, the other four 0 vs 5), so they are forwarded now.
# Re-probe before trusting any filter added here later.

# MCP parameter name -> API body field for npg_update_proxy_host's PARTIAL
# update. Hoisted out of the tool body because npg_bulk_update_proxy_hosts
# applies one such field set to many hosts: two copies would drift, so both
# tools build their body from this single constant (pinned by
# tests/test_bulk_update.py::test_field_map_matches_update_signature).
# Keys are MCP parameter names (what the descriptions and agent knowledge
# use); values are the NPG API's field names where they differ
# (ssl_forced -> ssl_force_https, ssl_cert_id -> certificate_id).
_PROXY_HOST_UPDATE_FIELD_MAP: dict[str, str] = {
    "domain_names": "domain_names",
    "forward_host": "forward_host",
    "forward_port": "forward_port",
    "forward_scheme": "forward_scheme",
    "waf_enabled": "waf_enabled",
    "waf_mode": "waf_mode",
    "waf_use_global": "waf_use_global",
    "waf_paranoia_level": "waf_paranoia_level",
    "waf_anomaly_threshold": "waf_anomaly_threshold",
    "ssl_forced": "ssl_force_https",
    "ssl_enabled": "ssl_enabled",
    "ssl_cert_id": "certificate_id",
    "cache_enabled": "cache_enabled",
    "cache_static_only": "cache_static_only",
    "cache_ttl": "cache_ttl",
    "advanced_config": "advanced_config",
    "enabled": "enabled",
    "ssl_http2": "ssl_http2",
    "ssl_http3": "ssl_http3",
    "block_exploits": "block_exploits",
    "block_exploits_exceptions": "block_exploits_exceptions",
    "allow_websocket_upgrade": "allow_websocket_upgrade",
    "proxy_connect_timeout": "proxy_connect_timeout",
    "proxy_send_timeout": "proxy_send_timeout",
    "proxy_read_timeout": "proxy_read_timeout",
    "proxy_buffering": "proxy_buffering",
    "proxy_request_buffering": "proxy_request_buffering",
    "client_max_body_size": "client_max_body_size",
    "proxy_max_temp_file_size": "proxy_max_temp_file_size",
    "access_list_id": "access_list_id",
    "auth_provider_id": "auth_provider_id",
    "auth_bypass_paths": "auth_bypass_paths",
    "ddns_enabled": "ddns_enabled",
    "ddns_provider_id": "ddns_provider_id",
    "ddns_proxied": "ddns_proxied",
    "forward_container_name": "forward_container_name",
    "forward_container_network": "forward_container_network",
    "proxy_type": "proxy_type",
    "stream_listen_host": "stream_listen_host",
    "stream_listen_port": "stream_listen_port",
    "stream_protocol": "stream_protocol",
    "stream_ssl_preread": "stream_ssl_preread",
    "stream_accept_proxy_protocol": "stream_accept_proxy_protocol",
    "stream_send_proxy_protocol": "stream_send_proxy_protocol",
    "stream_proxy_connect_timeout": "stream_proxy_connect_timeout",
    "stream_proxy_timeout": "stream_proxy_timeout",
    "tags": "tags",
}

# Fields coerced through _id_str (int -> raw string). Body values are NEVER
# percent-encoded — URLs use _id_path, bodies use _id_str.
_PROXY_HOST_UPDATE_ID_FIELDS: frozenset[str] = frozenset(
    {"ssl_cert_id", "access_list_id", "auth_provider_id", "ddns_provider_id"}
)


def _build_body(vars_dict: dict, mapping: dict, id_fields: set | frozenset | None = None) -> dict:
    """Build an API request body dict from local variables, keeping only non-None values.

    Eliminates the repeated ``if x is not None: body["api_field"] = x`` pattern
    across create/update tools. ``mapping`` is a dict of local-variable name ->
    API field name. Internal keys (``self``/``c``/``body``), values that are
    None, and variables absent from ``vars_dict`` are skipped. All other values
    are passed through unchanged (including list[str] and list[dict] params),
    except fields listed in ``id_fields`` which are coerced via ``_id_str``
    (int -> str, raw — body values must NOT be percent-encoded; URLs use
    ``_id_path`` which encodes, bodies use ``_id_str`` which does not).
    """
    body: dict = {}
    id_fields = id_fields or set()
    for var_name, api_field in mapping.items():
        if var_name in _INTERNAL_BODY_KEYS:
            continue
        if var_name not in vars_dict:
            continue
        value = vars_dict[var_name]
        if value is None:
            continue
        if var_name in id_fields:
            body[api_field] = _id_str(value)
        else:
            body[api_field] = value
    return body


def _validate_id(name: str, value) -> None:
    """Validate a required ID parameter before any API call is made.

    Accepts a positive integer or a non-empty string (UUIDs, slugs, etc.).
    String ids must not be dot-segments or contain path separators: ids are
    interpolated into API paths with ``quote(..., safe="")``, and a literal
    ``..`` survives that quoting and is then collapsed by urllib's
    ``urljoin`` — letting a caller shift the outbound request to a sibling
    API path. Rejecting those values locally keeps every request on its
    intended endpoint.
    Raises ValueError with a clear message — each tool's ``except Exception``
    block catches it and returns ``{"success": False, "error": str(e)}``.
    This runs BEFORE ``_get_client()`` so no connection is wasted on bad input.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(f"{name} is required (got: empty string)")
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{name} is required (got: {value!r})")
    if isinstance(value, int) and value <= 0:
        raise ValueError(f"{name} is required (got: {value!r})")
    if isinstance(value, str):
        text = value.strip()
        # A literal "." or ".." (alone or as a "/"-separated path segment,
        # e.g. "../users") would survive quote(safe="") and be collapsed by
        # urljoin — reject those; ordinary slug characters (including an
        # encoded "/" inside one segment) stay allowed.
        if any(part in (".", "..") for part in text.replace("\\", "/").split("/")):
            raise ValueError(
                f"{name} must be a plain identifier (got: {value!r}) — "
                "dot-segment values are not allowed"
            )


def _reject_empty_optional_id(name: str, value) -> None:
    """Reject an explicitly EMPTY optional id, which some endpoints cannot clear.

    ``None`` means "omit the field" and passes through untouched. A blank
    string, however, is not "clear it": upstream models decode ids as UUIDs and
    answer HTTP 400 ``Invalid identifier format`` (verified live 2.72.0 on
    ``PUT /redirect-hosts/{id}`` with ``certificate_id: ""``). Failing locally
    gives the caller an actionable message instead of an opaque API 400.
    """
    if isinstance(value, str) and not value.strip():
        raise ValueError(
            f"{name} cannot be an empty string: the NPG API rejects an empty id "
            f"(HTTP 400 'Invalid identifier format'). Omit it to leave the stored "
            f"value unchanged."
        )


def _validate_required(name: str, value) -> None:
    """Validate a required (non-ID) parameter before any API call is made.

    Rejects None, empty strings, empty lists, and empty dicts. Non-empty
    values of any type pass through. Raises ValueError (caught by each tool's
    ``except Exception`` block) with a clear message.
    """
    if value is None:
        raise ValueError(f"{name} is required (got: empty string)")
    if isinstance(value, str):
        if not value.strip():
            raise ValueError(f"{name} is required (got: empty string)")
    elif isinstance(value, (list, dict)) and len(value) == 0:
        raise ValueError(f"{name} is required (got: empty string)")


def _validate_query_int(name: str, value: int | None) -> None:
    """Validate an optional pagination/filter integer query param.

    None is allowed (param omitted from the query string); a value must be
    a non-negative integer (negative limits/offsets/pages are invalid and
    would otherwise surface as an opaque HTTP 400/500 from the API).
    """
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a non-negative integer (got: {value!r})")
    if value < 0:
        raise ValueError(f"{name} must be a non-negative integer (got: {value!r})")


def _validate_enum(
    name: str, value, allowed: frozenset[str], *, blank_ok: bool = True
) -> None:
    """Reject an out-of-enum filter value locally, before the API call.

    Upstream silently DROPS such a filter (see ``_BLOCK_REASONS``), so a typo
    comes back as HTTP 200 with a *less* filtered result set. ``None`` and (by
    default) a blank string keep meaning "not set", so an omitted param stays
    byte-identical to the pre-validation request. Raising ValueError lands in
    the tool's ``except`` block and surfaces as the standard
    ``{"success": False, "error": ..., "hint": ...}`` envelope, naming every
    accepted value so the caller can correct the call in one retry.
    """
    if value is None:
        return
    text = str(value).strip()
    if not text and blank_ok:
        return
    if text not in allowed:
        raise ValueError(
            f"invalid {name} {value!r}: expected one of "
            f"{', '.join(sorted(allowed))}. The NPG API would silently ignore "
            f"an unrecognised {name} and return UNFILTERED data, so it is "
            f"rejected here instead."
        )


# Scope of a per-host WAF rule exclusion (upstream 2.75.0 swagger,
# CreateWAFRuleExclusion.scope_type): ``host`` switches the rule off for the
# whole host, ``uri`` only under a path prefix, ``param`` only for one request
# argument. Stays ``str | None`` in the tool signatures (never ``Literal``) so
# an omitted/blank value keeps the request byte-identical to the unscoped call
# and a bad value lands in the standard {"success": False, "error", "hint"}
# envelope instead of an opaque transport-level validation error.
_WAF_EXCLUSION_SCOPES = frozenset({"host", "uri", "param"})


def _normalize_waf_exclusion_scope(
    scope_type: str | None, scope_value: str | None
) -> tuple[str | None, str | None]:
    """Validate and normalize a WAF exclusion (scope_type, scope_value) pair.

    Returns ``(None, None)`` when neither is given (the caller then sends NO
    body/params — the pre-existing host-wide call). Raises ValueError for the
    combinations upstream rejects or would silently ignore: an unknown
    scope_type, a scope_value without a scope_type, a non-empty scope_value
    on the ``host`` scope, a missing scope_value for ``uri``/``param``, or a
    ``uri`` value that does not start with ``/``.
    """
    stype = str(scope_type).strip() if scope_type is not None else ""
    svalue = str(scope_value).strip() if scope_value is not None else ""
    if not stype:
        if svalue:
            raise ValueError(
                "scope_value requires scope_type ('host', 'uri' or 'param')"
            )
        return None, None
    if stype not in _WAF_EXCLUSION_SCOPES:
        raise ValueError(
            f"invalid scope_type {scope_type!r}: expected one of "
            f"{', '.join(sorted(_WAF_EXCLUSION_SCOPES))}"
        )
    if stype == "host":
        if svalue:
            raise ValueError(
                "scope_type='host' takes no scope_value (it disables the rule "
                "for the whole host) — omit scope_value"
            )
        return "host", None
    if not svalue:
        what = "a path prefix starting with /" if stype == "uri" else "a request argument name"
        raise ValueError(
            f"scope_type={stype!r} requires a non-empty scope_value ({what})"
        )
    if stype == "uri" and not svalue.startswith("/"):
        raise ValueError(
            f"invalid scope_value {scope_value!r}: a uri scope must be a path "
            f"prefix starting with '/'"
        )
    return stype, svalue


def _normalize_uri_pattern(uri_pattern: str | None) -> str | None:
    """Normalize an exploit-rule exclusion ``uri_pattern`` before sending it.

    Upstream treats an empty or whitespace-only value as ABSENT (a rule-wide
    exclusion), so blank input is dropped here rather than sent as a body
    field or query param. The regex itself is deliberately NOT compiled here:
    upstream validates it (<=512 chars, no ``$``/``"``/newline/CR/tab/NUL, must
    compile as a regex) and answers HTTP 400 with the reason, which the tool
    forwards verbatim instead of swallowing.
    """
    if uri_pattern is None:
        return None
    pat = str(uri_pattern).strip()
    return pat or None


def _validate_enum_list(
    name: str, values: list[str] | None, allowed: frozenset[str]
) -> None:
    """Validate every entry of a repeatable enum filter (blank entries fail)."""
    for value in values or []:
        _validate_enum(f"{name} entry", value, allowed, blank_ok=False)


def _validate_status_code(name: str, value) -> None:
    """Reject a status filter that is not a real HTTP status code.

    Upstream ignores ``status_code <= 0`` (silently unfiltered) and answers 400
    for out-of-range entries in the LIST forms; range-checking both here names
    the parameter and keeps the failure inside the standard envelope.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"invalid {name} {value!r}: expected an HTTP status code 100-599"
        )
    if not 100 <= value <= 599:
        raise ValueError(
            f"invalid {name} {value!r}: expected an HTTP status code 100-599 "
            f"(omit the filter for all statuses). The NPG API would silently "
            f"ignore an out-of-range {name} and return UNFILTERED data."
        )


def _validate_status_codes(name: str, values: list[int] | None) -> None:
    """Validate every entry of a repeatable status-code filter."""
    for value in values or []:
        _validate_status_code(f"{name} entry", value)


def _validate_http_method(method: str) -> str:
    """Upper-case an HTTP verb and reject anything that is not one.

    Upstream compares ``method`` exactly, so a lower-case "get" matches no rows
    (a silent, wrong "no traffic" answer). Normalising fixes that; rejecting a
    non-verb keeps the filter from being dropped upstream.

    Returns the normalised (upper-case) verb to forward.
    """
    text = str(method).strip().upper()
    if text not in _HTTP_METHODS:
        raise ValueError(
            f"invalid method {method!r}: expected an HTTP verb "
            f"({', '.join(sorted(_HTTP_METHODS))}). An unrecognised verb "
            f"matches no rows, which reads as 'no traffic'; use one of the "
            f"listed verbs."
        )
    return text


def _list_params(limit: int | None, offset: int | None = None, page: int | None = None) -> dict:
    """Build a GET query-params dict from provided pagination values only.

    Naming follows the swagger contract (page/limit/offset); the running NPG
    fork's proxy-hosts and logs endpoints honor ``per_page`` (page size) and
    ``page`` instead of ``limit``/``offset``, so callers of this helper must
    remap: ``limit`` -> ``per_page`` and ``offset`` -> ``page`` (offset // page
    size + 1) before/after calling it where the fork differs. audit-logs and
    system-logs honor ``limit``/``offset`` directly.
    """
    params: dict = {}
    if page is not None:
        _validate_query_int("page", page)
        params["page"] = page
    if limit is not None:
        _validate_query_int("limit", limit)
        params["limit"] = limit
    if offset is not None:
        _validate_query_int("offset", offset)
        params["offset"] = offset
    return params


def _list_params_per_page(limit: int | None = None, offset: int | None = None, page: int | None = None) -> dict:
    """Like ``_list_params`` but maps to the running fork's ``per_page``/``page``
    scheme used by /proxy-hosts and /logs: ``limit`` becomes ``per_page`` and
    ``offset`` becomes ``page = offset // page_size + 1`` (default size 50).
    """
    params: dict = {}
    if page is not None:
        _validate_query_int("page", page)
        params["page"] = page
    if limit is not None:
        _validate_query_int("limit", limit)
        params["per_page"] = limit
    if offset is not None:
        _validate_query_int("offset", offset)
        page_size = limit if limit is not None else 50
        params["page"] = (offset // page_size) + 1
    return params


def _log_filter_params(
    *,
    log_type: str | None = None,
    host: str | None = None,
    hosts: list[str] | None = None,
    client_ip: str | None = None,
    client_ips: list[str] | None = None,
    uri: str | None = None,
    uris: list[str] | None = None,
    user_agent: str | None = None,
    user_agents: list[str] | None = None,
    status: int | None = None,
    method: str | None = None,
    status_classes: list[str] | None = None,
    status_codes: list[int] | None = None,
    exclude_status_codes: list[int] | None = None,
    exclude_status_classes: list[str] | None = None,
    severity: str | None = None,
    rule_id: str | None = None,
    proxy_host_id: str | None = None,
    geo_country_code: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    search: str | None = None,
    min_size: int | None = None,
    max_size: int | None = None,
    min_request_time: int | None = None,
    upstream_addr: str | None = None,
    upstream_status: str | None = None,
    block_reason: str | None = None,
    bot_category: str | None = None,
    exploit_rule: str | None = None,
    exclude_ips: list[str] | None = None,
    exclude_user_agents: list[str] | None = None,
    exclude_uris: list[str] | None = None,
    exclude_hosts: list[str] | None = None,
    exclude_countries: list[str] | None = None,
) -> dict:
    """Build the query params shared by ``GET /logs`` and ``GET /logs/stats``.

    ``/logs/stats`` takes the ``/logs`` filter set minus pagination/sorting, so
    both tools build their filters here instead of copy-pasting ~35
    ``if x is not None`` blocks: parity is structural, not something two
    hand-maintained lists can drift out of. Every filter below is forwarded by
    both tools — NPG 2.75.0 applies the severity/rule_id/proxy_host_id/
    upstream_* set on the stats endpoint too (#429).

    Semantics are byte-identical to the pre-refactor ``npg_get_logs`` body:
    blank scalars mean "not set" (the key is omitted), list params stay lists
    (httpx repeats the query key), status codes are ints, ``status`` maps to the
    API's ``status_code``, ``method`` is upper-cased, and every enumeration is
    validated locally (see the ``_validate_*`` helpers) so a typo fails with the
    accepted values instead of upstream silently dropping the filter.

    Callers add their own extras: ``npg_get_logs`` prepends the paging keys and
    appends ``sort_by``/``sort_order``/``as_of``; ``/logs/stats`` accepts none of
    those (sending them is a silent no-op upstream).

    Raises ValueError on an invalid filter value — the tool bodies' ``except``
    turns that into the standard ``{"success": False, "error", "hint"}``
    envelope before any HTTP call is made.
    """
    params: dict = {}
    if log_type is not None:
        _validate_enum("log_type", log_type, _LOG_TYPES)
        params["log_type"] = log_type
    if host is not None and str(host).strip():
        params["host"] = str(host)
    if hosts:
        params["hosts"] = [str(v) for v in hosts]
    if client_ip is not None and str(client_ip).strip():
        params["client_ip"] = str(client_ip)
    if client_ips:
        params["client_ips"] = [str(v) for v in client_ips]
    if uri is not None and str(uri).strip():
        params["uri"] = str(uri)
    if uris:
        params["uris"] = [str(v) for v in uris]
    if user_agent is not None and str(user_agent).strip():
        params["user_agent"] = str(user_agent)
    if user_agents:
        params["user_agents"] = [str(v) for v in user_agents]
    if status is not None:
        _validate_query_int("status", status)
        _validate_status_code("status", status)
        params["status_code"] = status
    if method is not None and str(method).strip():
        params["method"] = _validate_http_method(method)
    if status_classes:
        _validate_enum_list("status_classes", status_classes, _STATUS_CLASSES)
        params["status_classes"] = [str(v).strip() for v in status_classes]
    if status_codes:
        _validate_status_codes("status_codes", status_codes)
        params["status_codes"] = [int(v) for v in status_codes]
    if exclude_status_codes:
        _validate_status_codes("exclude_status_codes", exclude_status_codes)
        params["exclude_status_codes"] = [int(v) for v in exclude_status_codes]
    if exclude_status_classes:
        _validate_enum_list(
            "exclude_status_classes", exclude_status_classes, _STATUS_CLASSES
        )
        params["exclude_status_classes"] = [str(v).strip() for v in exclude_status_classes]
    if severity is not None and str(severity).strip():
        _validate_enum("severity", severity, _SEVERITIES)
        params["severity"] = str(severity)
    if rule_id is not None and str(rule_id).strip():
        params["rule_id"] = str(rule_id)
    if proxy_host_id is not None and str(proxy_host_id).strip():
        params["proxy_host_id"] = str(proxy_host_id)
    if geo_country_code is not None and str(geo_country_code).strip():
        params["geo_country_code"] = str(geo_country_code)
    if start_time is not None and str(start_time).strip():
        params["start_time"] = str(start_time)
    if end_time is not None and str(end_time).strip():
        params["end_time"] = str(end_time)
    if search is not None and str(search).strip():
        params["search"] = str(search)
    if min_size is not None:
        _validate_query_int("min_size", min_size)
        params["min_size"] = min_size
    if max_size is not None:
        _validate_query_int("max_size", max_size)
        params["max_size"] = max_size
    if min_request_time is not None:
        _validate_query_int("min_request_time", min_request_time)
        params["min_request_time"] = min_request_time
    if upstream_addr is not None and str(upstream_addr).strip():
        params["upstream_addr"] = str(upstream_addr)
    if upstream_status is not None and str(upstream_status).strip():
        params["upstream_status"] = str(upstream_status)
    if block_reason is not None and str(block_reason).strip():
        _validate_enum("block_reason", block_reason, _BLOCK_REASONS)
        params["block_reason"] = str(block_reason)
    if bot_category is not None and str(bot_category).strip():
        params["bot_category"] = str(bot_category)
    if exploit_rule is not None and str(exploit_rule).strip():
        params["exploit_rule"] = str(exploit_rule)
    if exclude_ips:
        params["exclude_ips"] = [str(v) for v in exclude_ips]
    if exclude_user_agents:
        params["exclude_user_agents"] = [str(v) for v in exclude_user_agents]
    if exclude_uris:
        params["exclude_uris"] = [str(v) for v in exclude_uris]
    if exclude_hosts:
        params["exclude_hosts"] = [str(v) for v in exclude_hosts]
    if exclude_countries:
        params["exclude_countries"] = [str(v) for v in exclude_countries]
    return params


def _mcp_slice_response(data, limit: int | None, offset: int | None, unit: str = "items", key: str = "data") -> tuple[object, dict | None]:
    """MCP-side limit/offset paging for list endpoints whose upstream API
    ignores pagination query params (verified per-endpoint against the live
    API: the response is byte-identical with and without ?limit=&offset=).

    Applies the page to the upstream result locally: ``data[key]`` when the
    response is a dict holding a list under ``key`` (or the whole value when
    the upstream returns a bare list). Category-grouped payloads (dicts with
    a ``categories`` list whose entries each hold a ``rules`` list — the
    exploit-rules and waf/rules shape) get the same window applied to EVERY
    category's rules with categories preserved. ``data`` is copied, never
    mutated.
    Returns ``(sliced_data, paging_meta)`` — paging_meta is None when neither
    param was provided so zero-arg responses stay byte-identical. Negative
    or non-int values raise ValueError (surfaces as a clean error envelope
    before any HTTP call).
    """
    if limit is None and offset is None:
        return data, None
    _validate_query_int("limit", limit)
    _validate_query_int("offset", offset)
    start = offset if offset is not None else 0
    end = start + limit if limit is not None else None
    meta_base = {"applied": "mcp-side (upstream returns the full list)", "unit": unit, "offset": start}

    def _win(arr):
        return arr[start:end] if end is not None else arr[start:]

    # Category-grouped payloads (exploit-rules, waf/rules): slice the rules
    # list inside every category object, preserve the outer structure.
    if isinstance(data, dict) and isinstance(data.get("categories"), list):
        out = dict(data)
        sliced_total = 0
        full_total = 0
        cats = []
        for cat in data["categories"]:
            if isinstance(cat, dict) and isinstance(cat.get("rules"), list):
                c2 = dict(cat)
                full_total += len(cat["rules"])
                c2["rules"] = _win(cat["rules"])
                sliced_total += len(c2["rules"])
                cats.append(c2)
            else:
                cats.append(cat)
        out["categories"] = cats
        return out, {**meta_base, "total": full_total, "returned": sliced_total}
    if isinstance(data, dict) and isinstance(data.get(key), list):
        arr = data[key]
        out = dict(data)
        out[key] = _win(arr)
        return out, {**meta_base, "total": len(arr), "returned": len(out[key])}
    if isinstance(data, list):
        page = _win(data)
        return page, {**meta_base, "total": len(data), "returned": len(page)}
    return data, {**meta_base, "applied": "none (unexpected upstream shape)"}


def _validate_paging_args(limit: int | None, offset: int | None) -> None:
    """Validate limit/offset up-front so a bad value surfaces as a clean
    error envelope BEFORE any HTTP call (the slice itself runs post-GET)."""
    _validate_query_int("limit", limit)
    _validate_query_int("offset", offset)


def _sliced_result(data, limit: int | None, offset: int | None, unit: str = "items", key: str = "data") -> dict:
    """Success envelope for the MCP-side-paged list tools.

    Zero-arg calls (no paging) return the exact pre-pagination shape
    ``{"success": True, "data": ...}``; when limit/offset are provided the
    tool adds a ``paging`` metadata dict (applied/total/offset/returned) so
    the agent can tell whether more items exist beyond the window.
    Failure envelopes come from the tool's own ``except`` block unchanged.
    """
    data, meta = _mcp_slice_response(data, limit, offset, unit=unit, key=key)
    if meta is not None:
        return {"success": True, "data": data, "paging": meta}
    return {"success": True, "data": data}


_COMPACT_DESCRIPTION_MAX = 160

# Fields a compact cloud-provider row keeps: identity plus configured state.
_COMPACT_CLOUD_PROVIDER_FIELDS = ("id", "slug", "name", "region", "enabled")


def _compact_cloud_provider(item):
    """Trim one cloud provider to identity + configured state.

    ``GET /api/v1/cloud-providers`` returns every provider with its complete
    ``ip_ranges`` list and untruncated ``description``; the built-in catalogue
    alone makes that roughly 700 KB (~170K token-equivalent) in a single call.
    Compact mode keeps the fields an agent needs to *choose* a provider (id,
    slug, name, region), its state (``enabled`` plus the derived
    ``ip_range_count`` so "configured with ranges" is still visible) and a
    ``description`` clipped to ``_COMPACT_DESCRIPTION_MAX`` chars — the full
    text is one ``compact=False`` call away.

    Non-dict entries are passed through untouched: compact mode narrows the
    payload, it never hides or renames a field the upstream contract changed.
    """
    if not isinstance(item, dict):
        return item
    out = {key: item[key] for key in _COMPACT_CLOUD_PROVIDER_FIELDS if key in item}
    ranges = item.get("ip_ranges")
    if isinstance(ranges, list):
        out["ip_range_count"] = len(ranges)
    description = item.get("description")
    if isinstance(description, str) and description.strip():
        clipped = description[: _COMPACT_DESCRIPTION_MAX - 1].rstrip()
        out["description"] = (
            description if len(description) <= _COMPACT_DESCRIPTION_MAX else clipped + "…"
        )
    return out


def _compact_cloud_provider_list(data):
    """Apply ``_compact_cloud_provider`` to a bare list or a list under a key.

    The running API answers with a bare list; the dict branch keeps compact
    mode safe if a future API revision wraps it (``providers``/``data``).
    Anything else is returned unchanged.
    """
    if isinstance(data, list):
        return [_compact_cloud_provider(item) for item in data]
    if isinstance(data, dict):
        for key in ("providers", "data"):
            if isinstance(data.get(key), list):
                out = dict(data)
                out[key] = [_compact_cloud_provider(item) for item in data[key]]
                return out
    return data


# ── Proxy Hosts ───────────────────────────────────────────────────────

@mcp.tool(name="npg_list_proxy_hosts", description="LIST proxy hosts. Optional: page, limit, search (domain/forward text), tags (list, AND), domain (parent-domain bucket, not substring), upstream (exact forward_host), enabled, protection (off|minimal|normal|strong|custom|log_only|blocking; custom/log_only/blocking hide default-inheriting hosts without waf:read), sort_by (name|created|updated), sort_order (asc|desc). Paginated metadata: total, page, per_page. Zero-arg = full list. expand lifts the cap.")
async def npg_list_proxy_hosts(
    page: int | None = None,
    limit: int | None = None,
    search: str | None = None,
    tags: list[str] | None = None,
    domain: str | None = None,
    upstream: str | None = None,
    enabled: bool | None = None,
    protection: str | None = None,
    sort_by: str | None = None,
    sort_order: str | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(limit=limit, page=page)
        if search is not None and str(search).strip():
            params["search"] = str(search)
        if tags:
            params["tag"] = [str(t) for t in tags]
        if domain is not None and str(domain).strip():
            params["domain"] = str(domain)
        if upstream is not None and str(upstream).strip():
            params["upstream"] = str(upstream)
        if enabled is not None:
            params["enabled"] = "true" if enabled else "false"
        if protection is not None and str(protection).strip():
            pv = str(protection).strip()
            if pv not in _PROTECTION_FILTER_VALUES:
                raise ValueError(
                    f"invalid protection {protection!r}: expected one of "
                    f"{', '.join(sorted(_PROTECTION_FILTER_VALUES))}"
                )
            params["protection"] = pv
        if sort_by is not None and str(sort_by).strip():
            params["sort_by"] = str(sort_by)
        if sort_order is not None and str(sort_order).strip():
            params["sort_order"] = str(sort_order)
        data = await _api(c.get, "/api/v1/proxy-hosts", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_list_proxy_host_groups", description="LIST filter groups for npg_list_proxy_hosts: tag counts, distinct domains, distinct upstreams, enabled/disabled counts. Optional: limit/offset — MCP-side window on the tags list only (other counts always complete). Read-only; feed the values back as npg_list_proxy_hosts filters. expand=true lifts the result cap.")
async def npg_list_proxy_host_groups(limit: int | None = None, offset: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, offset)
        data = await _api(c.get, "/api/v1/proxy-hosts/groups")
        return _sliced_result(data, limit, offset, unit="tags", key="tags")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_proxy_host", description="Get a single proxy host by its ID. REQUIRED: host_id. protection {level, waf, sensitivity, score, block_exploits, source, since} = the protection level AS NGINX RUNS IT (read-only, absent for TCP/UDP hosts); waf_effective {enabled, mode} = the WAF once waf_use_global is resolved. The stored waf_* columns are the requested values, not what nginx runs. expand=true lifts the result cap.")
async def npg_get_proxy_host(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_proxy_host_by_domain", description="LOOK UP the proxy host serving a domain. v2.72.9+: an exact domain name wins; otherwise the match ignores case and a wildcard domain (*.example.com) covers its subdomains, the longest wildcard winning. REQUIRED: domain. NOTE: success:false for a missing domain is the correct post-DELETE verification signal (delete with npg_delete_proxy_host, then confirm here). expand lifts cap.")
async def npg_get_proxy_host_by_domain(domain: str, expand: bool = False) -> dict:
    try:
        _validate_required("domain", domain)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/by-domain/{_id_path(domain)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_precheck_proxy_host", description="PREVIEW what creating a web host with these names and this backend would meet — changes nothing. REQUIRED: domain_names (<=20), backend '[http://|https://]host[:port]' (no scheme tries both). Returns names[] (valid, taken_by, resolves), https.method (existing|web|dns|self_signed|none) and backend.answers. The backend check sends the first non-wildcard domain as Host/TLS SNI. Next: npg_create_proxy_host / npg_enable_proxy_host_https.")
async def npg_precheck_proxy_host(domain_names: list[str], backend: str) -> dict:
    try:
        _validate_required("domain_names", domain_names)
        _validate_required("backend", backend)
        c = _get_client()
        data = await _api(
            c.post,
            "/api/v1/proxy-hosts/precheck",
            {"domain_names": domain_names, "backend": backend},
        )
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_proxy_host_monitor", description="GET whether a proxy host's backend answers. REQUIRED: host_id. Returns proxy_host_id, alerts, watched, down, reason (backend_connect|backend_gateway), since. Switch watching with npg_update_proxy_host_monitor; fleet-wide view with npg_get_dashboard_attention. expand=true lifts the result cap.")
async def npg_get_proxy_host_monitor(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/monitor")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_proxy_host_monitor", description="WATCH a proxy host's backend for outages, or leave it alone. REQUIRED: host_id, alerts (required upstream — omitting it is HTTP 400). alerts=true checks the host and feeds npg_get_dashboard_attention; false stops watching. Returns the monitor state. Web hosts are watched by default, TCP/UDP hosts are not.")
async def npg_update_proxy_host_monitor(host_id: str | int, alerts: bool) -> dict:
    try:
        _validate_id("host_id", host_id)
        if not isinstance(alerts, bool):
            raise ValueError(f"alerts must be a boolean (got: {alerts!r})")
        c = _get_client()
        data = await _api(
            c.put,
            f"/api/v1/proxy-hosts/{_id_path(host_id)}/monitor",
            {"alerts": alerts},
        )
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_enable_proxy_host_https", description="TURN HTTPS on for a web host that has none, or retry after a certificate failed — auto_https for an existing host. REQUIRED: host_id. dns_provider_id checks the names through that provider (DNS-01) instead of port 80. Answers before the certificate; poll npg_get_proxy_host https (active|waiting|failed). 400 code: not_public|needs_dns_provider|private_address; 403 needs certificate:write.")
async def npg_enable_proxy_host_https(host_id: str | int, dns_provider_id: str | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        body: dict = {}
        if dns_provider_id is not None:
            _validate_id("dns_provider_id", dns_provider_id)
            body["dns_provider_id"] = _id_str(dns_provider_id)
        c = _get_client()
        data = await _api(
            c.post, f"/api/v1/proxy-hosts/{_id_path(host_id)}/https", body
        )
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Protection levels (NPG 3.0.0) ──────────────────────────────────────
#
# A protection level is a NAME for six proxy-host columns (`block_exploits`,
# `waf_use_global`, `waf_enabled`, `waf_mode`, `waf_paranoia_level`,
# `waf_anomaly_threshold`) — nothing is stored under the name. `minimal` is
# exploit blocking only, `normal`/`strong` add the WAF at sensitivity 1/2 with
# score 5, `custom` is any other mix.

# Levels a change request may NAME (a host can also resolve to `custom`).
_PROTECTION_SET_LEVELS = frozenset({"off", "minimal", "normal", "strong"})

# Values the `protection` query filter of GET /proxy-hosts accepts — the four
# levels plus `custom` plus the two WAF states.
_PROTECTION_FILTER_VALUES = frozenset(
    {"off", "minimal", "normal", "strong", "custom", "log_only", "blocking"}
)

# WAF states a change may switch between (keeps the rest of the host as is).
_PROTECTION_WAF_STATES = frozenset({"log_only", "blocking"})

# The six columns a stored protection value carries (upstream StoredProtection
# — no field is omitempty, so a real answer always has all six).
_STORED_PROTECTION_KEYS = frozenset(
    {
        "block_exploits",
        "waf_use_global",
        "waf_enabled",
        "waf_mode",
        "waf_paranoia_level",
        "waf_anomaly_threshold",
    }
)

_PROTECTION_HOST_LIMIT = 1000  # upstream MaxProtectionHosts


def _validate_stored_protection(label: str, mapping) -> dict:
    """Check a ``values`` / ``expected`` map (host id -> StoredProtection).

    Upstream requires all six columns and rejects out-of-range numbers; a
    missing key would arrive as a zero value (paranoia 0) and 400 with "these
    are not values a host had". Checking here names the offending host and
    key instead. The map itself is passed through untouched.
    """
    if not isinstance(mapping, dict):
        raise ValueError(
            f"{label} must be a dict of host_id -> stored protection values"
        )
    for hid, values in mapping.items():
        _validate_id(f"{label} host id", hid)
        if not isinstance(values, dict):
            raise ValueError(
                f"{label}[{hid}] must be an object with "
                f"{', '.join(sorted(_STORED_PROTECTION_KEYS))}"
            )
        missing = sorted(_STORED_PROTECTION_KEYS - set(values))
        if missing:
            raise ValueError(
                f"{label}[{hid}] is missing {', '.join(missing)} — send the "
                f"`stored` or `written` object an earlier answer gave"
            )
        pl = values.get("waf_paranoia_level")
        at = values.get("waf_anomaly_threshold")
        if not isinstance(pl, int) or isinstance(pl, bool) or not 1 <= pl <= 4:
            raise ValueError(
                f"{label}[{hid}].waf_paranoia_level must be an integer 1-4 "
                f"(got: {pl!r})"
            )
        if not isinstance(at, int) or isinstance(at, bool) or not 1 <= at <= 100:
            raise ValueError(
                f"{label}[{hid}].waf_anomaly_threshold must be an integer 1-100 "
                f"(got: {at!r})"
            )
    return dict(mapping)


@mcp.tool(name="npg_get_protection_overview", description="GET how every proxy host is protected, as nginx runs it: default, defaults {country, cloud, bots, rate_limit, headers}, hosts[] {id, name, enabled, proxy_type, config_status, tags, protection {level, waf, sensitivity, score, block_exploits, source, since}, states}. level=off|minimal|normal|strong|custom; waf=off|log_only|blocking. default+defaults omitted without waf:read. Change with npg_update_proxy_host_protection. expand lifts the cap.")
async def npg_get_protection_overview(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/proxy-hosts/protection")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_update_proxy_host_protection", description="CHANGE the protection of 1-1000 proxy hosts in ONE nginx reload (all or none). Needs host_ids (max 1000) and EXACTLY ONE of use_default=true (optionally with block_exploits=true), level=off|minimal|normal|strong, or values={host_id: stored values} (+expected=current values), which names its own hosts — or waf=log_only|blocking alone. dry_run=true plans only. 200={changes[], skipped[]}; 422 nginx_refused=nothing changed; 409 stored, nginx refused.")
async def npg_update_proxy_host_protection(
    host_ids: list[str] | None = None,
    use_default: bool | None = None,
    block_exploits: bool | None = None,
    level: str | None = None,
    waf: str | None = None,
    values: dict | None = None,
    expected: dict | None = None,
    dry_run: bool = False,
) -> dict:
    try:
        lvl = str(level).strip() if level is not None else ""
        waf_state = str(waf).strip() if waf is not None else ""
        if lvl and lvl not in _PROTECTION_SET_LEVELS:
            raise ValueError(
                f"invalid level {level!r}: expected one of "
                f"{', '.join(sorted(_PROTECTION_SET_LEVELS))}"
            )
        if waf_state and waf_state not in _PROTECTION_WAF_STATES:
            raise ValueError(
                f"invalid waf {waf!r}: expected one of "
                f"{', '.join(sorted(_PROTECTION_WAF_STATES))}"
            )
        has_values = bool(values)
        ways = sum([use_default is True, bool(lvl), has_values])
        if ways > 1 or (ways == 0 and not waf_state):
            raise ValueError(
                "give exactly one of use_default=true, level or values — or "
                "waf alone (switches only between logging and blocking)"
            )
        if expected and not has_values:
            raise ValueError("expected goes with values")
        if block_exploits is not None and use_default is not True:
            raise ValueError(
                "block_exploits only goes with use_default=true (it turns "
                "exploit blocking on for the hosts)"
            )
        ids = [_id_str(h) for h in (host_ids or [])]
        for hid in ids:
            _validate_id("host_ids", hid)
        if has_values:
            if ids:
                raise ValueError("values name their hosts themselves — omit host_ids")
            values = _validate_stored_protection("values", values)
            if expected:
                expected = _validate_stored_protection("expected", expected)
        else:
            if not ids:
                raise ValueError(
                    "host_ids is required (1-1000 host UUIDs) — only `values` "
                    "names its hosts itself"
                )
            if len(ids) > _PROTECTION_HOST_LIMIT:
                raise ValueError(
                    f"at most {_PROTECTION_HOST_LIMIT} hosts at once "
                    f"(got {len(ids)})"
                )
        body: dict = {}
        if ids:
            body["host_ids"] = ids
        if use_default is True:
            body["use_default"] = True
        if block_exploits is not None:
            body["block_exploits"] = bool(block_exploits)
        if lvl:
            body["level"] = lvl
        if waf_state:
            body["waf"] = waf_state
        if has_values:
            body["values"] = values
        if expected:
            body["expected"] = expected
        if dry_run:
            body["dry_run"] = True
        c = _get_client()
        data = await _api(c.put, "/api/v1/proxy-hosts/protection", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_add_proxy_host_priority_address", description="LET one address in on ONE proxy host (priority address): it skips the country, cloud and bot rules and, unless a domain name, the WAF. REQUIRED: host_id, address (IP, CIDR or domain name). Single-entry write of the host's geo allowed_ips/allowed_hostnames — creates the disabled geo row when absent and keeps the rest of it. 204 (also when it was there already); 400 address_invalid; 400 stream_host for TCP/UDP hosts; 422 nginx_refused = list unchanged.")
async def npg_add_proxy_host_priority_address(host_id: str | int, address: str) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_required("address", address)
        c = _get_client()
        data = await _api(
            c.post,
            f"/api/v1/proxy-hosts/{_id_path(host_id)}/priority-addresses",
            {"address": str(address).strip()},
        )
        return _mutate_result(
            data,
            f"Priority address {str(address).strip()} added for host {_id_str(host_id)}",
        )
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_remove_proxy_host_priority_address", description="TAKE one address off a proxy host's priority list (the list npg_add_proxy_host_priority_address and the host's geo allowed_ips/allowed_hostnames hold). REQUIRED: host_id, address (IP, CIDR or domain name). 204 (also when it was not there); 400 address_invalid; 400 stream_host for TCP/UDP hosts; 422 nginx_refused = the list is as it was.")
async def npg_remove_proxy_host_priority_address(host_id: str | int, address: str) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_required("address", address)
        c = _get_client()
        data = await _api(
            c.delete,
            f"/api/v1/proxy-hosts/{_id_path(host_id)}/priority-addresses",
            body={"address": str(address).strip()},
        )
        return _mutate_result(
            data,
            f"Priority address {str(address).strip()} removed for host {_id_str(host_id)}",
        )
    except Exception as e:
        return _error_result(e)

_PROXY_HOST_SECTION_NAMES = (
    "host",
    "rate_limit",
    "bot_filter",
    "security_headers",
    "upstream",
    "geo",
    "challenge",
    "fail2ban",
    "cloud_blocking",
    "waf",
    "uri_block",
)


def _proxy_host_section_paths(hid: str) -> dict[str, str]:
    """Build the 11 per-host GET paths composed by npg_get_proxy_host_full.

    Shared by ``npg_get_proxy_host_full`` and ``npg_bulk_get_proxy_host_full``
    so both tools expose the same section names and endpoints from one source
    of truth.
    """
    return {
        "host": f"/api/v1/proxy-hosts/{hid}",
        "rate_limit": f"/api/v1/proxy-hosts/{hid}/rate-limit",
        "bot_filter": f"/api/v1/proxy-hosts/{hid}/bot-filter",
        "security_headers": f"/api/v1/proxy-hosts/{hid}/security-headers",
        "upstream": f"/api/v1/proxy-hosts/{hid}/upstream",
        "geo": f"/api/v1/proxy-hosts/{hid}/geo",
        "challenge": f"/api/v1/proxy-hosts/{hid}/challenge",
        "fail2ban": f"/api/v1/proxy-hosts/{hid}/fail2ban",
        "cloud_blocking": f"/api/v1/proxy-hosts/{hid}/blocked-cloud-providers",
        "waf": f"/api/v1/waf/hosts/{hid}/config",
        "uri_block": f"/api/v1/proxy-hosts/{hid}/uri-block",
    }


def _select_section_paths(
    section_paths: dict[str, str], sections: list[str]
) -> dict[str, str]:
    """Validate a sections subset against section_paths and filter it.

    Raises ValueError on unknown section names; dedupes preserving order.
    """
    invalid = sorted({s for s in sections if s not in section_paths})
    if invalid:
        raise ValueError(f"Invalid section name(s): {invalid}. Valid sections: {list(section_paths)}")
    seen: set[str] = set()
    selected = []
    for s in sections:
        if s not in seen:
            seen.add(s)
            selected.append(s)
    return {s: section_paths[s] for s in selected}


# Severity ranking for the derived proxy-host diagnosis, most to least urgent.
# Findings are sorted by this rank (then by section, then by check name) and the
# tool reports one count per severity — never any other value.
_DIAG_SEVERITIES = ("critical", "warning", "info")

# The per-host WAF column defaults the API writes on create. Those columns are
# only honoured when ``waf_use_global`` is false; a stored value that differs
# from these defaults is evidence the caller tried to tune the host's own WAF,
# which is a silent no-op while the host inherits the global WAF.
_WAF_HOST_DEFAULTS: dict[str, object] = {
    "waf_enabled": False,
    "waf_mode": "blocking",
    "waf_paranoia_level": 1,
    "waf_anomaly_threshold": 5,
}

# Bot-filter switches that actually do something. ``allow_search_engines`` is
# deliberately absent: it is an exemption, not a blocking mode.
_BOT_FILTER_MODES = (
    "block_bad_bots",
    "block_ai_bots",
    "block_suspicious_clients",
    "challenge_suspicious",
)

# Global fail2ban jail defaults (NPG 2.72.x). A per-host row with
# ``use_global=True`` runs with THESE max_retries/find_time/ban_time values and
# silently ignores its own stored ones — the basis of the diagnosis warning.
_FAIL2BAN_GLOBAL_DEFAULTS = {
    "max_retries": 5,
    "find_time": 600,
    "ban_time": 3600,
}


def _finding(severity: str, check: str, section: str, detail: str) -> dict:
    """Build one diagnosis finding (uniform shape for every check)."""
    return {
        "severity": severity,
        "check": check,
        "section": section,
        "detail": detail,
    }


def _diagnose_proxy_host_sections(
    sections: dict, sections_failed: list[str] | None = None
) -> list[dict]:
    """Derive misconfiguration findings from already-fetched section payloads.

    Pure function over the raw payloads returned by
    :func:`_proxy_host_section_paths` (the ``data`` part of each section GET);
    it performs no I/O, so every check is unit-testable without a server.

    Each finding is ``{severity, check, section, detail}`` with ``severity`` in
    :data:`_DIAG_SEVERITIES` and ``section`` naming the payload it came from.

    Two rules keep the output trustworthy:

    * **Never a false positive.** A check emits only when the fields it needs
      are present in the payload; an absent key, a failed section or a
      non-dict payload means the check is skipped (and a failed section is
      itself reported as a ``section_unavailable`` warning so the caller knows
      the diagnosis is partial). A missing field never escalates.
    * **Conservative severities.** ``critical`` is reserved for states that
      break traffic or produce an upstream error (no upstream target, TLS
      without a certificate, a geo whitelist that admits nobody, a challenge
      that cannot verify anyone). Advisory states are ``info``.
    """
    findings: list[dict] = []

    def sec(name: str) -> dict | None:
        value = sections.get(name)
        return value if isinstance(value, dict) else None

    host = sec("host")
    if host is not None:
        if "enabled" in host and host.get("enabled") is False:
            findings.append(
                _finding(
                    "warning",
                    "host_disabled",
                    "host",
                    "proxy host is disabled; nginx renders no server block for it "
                    "(enable it with npg_update_proxy_host enabled=true)",
                )
            )
        # The API omits certificate_id entirely when no certificate row exists
        # (a default certificate is auto-assigned at create time), so only an
        # explicitly empty value is evidence of a TLS host without a cert.
        if (
            host.get("ssl_enabled") is True
            and "certificate_id" in host
            and not host.get("certificate_id")
        ):
            findings.append(
                _finding(
                    "critical",
                    "tls_without_certificate",
                    "host",
                    "ssl_enabled=true but certificate_id is empty — TLS termination "
                    "has no certificate (npg_list_certificates, then "
                    "npg_update_proxy_host ssl_cert_id)",
                )
            )
        if (
            "forward_host" in host
            and "forward_port" in host
            and str(host.get("proxy_type") or "http") == "http"
        ):
            host_empty = not str(host.get("forward_host") or "").strip()
            port_missing = host.get("forward_port") in (0, None)
            if host_empty or port_missing:
                findings.append(
                    _finding(
                        "critical",
                        "no_upstream_target",
                        "host",
                        "forward_host is empty or forward_port is 0/None — nginx has "
                        "no upstream to proxy to",
                    )
                )
        if host.get("waf_use_global") is True:
            tuned = sorted(
                key
                for key, default in _WAF_HOST_DEFAULTS.items()
                if key in host and host.get(key) != default
            )
            if tuned:
                findings.append(
                    _finding(
                        "info",
                        "waf_use_global_ignores_host_waf",
                        "host",
                        "waf_use_global=true, so the stored per-host WAF fields "
                        f"({', '.join(tuned)}) are ignored — the global WAF applies. "
                        "Send waf_use_global=false in the same npg_update_proxy_host "
                        "call to make them effective",
                    )
                )

    challenge = sec("challenge")
    if challenge is not None and challenge.get("enabled") is True:
        secret_missing = (
            "has_secret_key" in challenge and challenge.get("has_secret_key") is False
        )
        site_missing = "site_key" in challenge and not str(
            challenge.get("site_key") or ""
        ).strip()
        if secret_missing or site_missing:
            findings.append(
                _finding(
                    "critical",
                    "challenge_keys_incomplete",
                    "challenge",
                    "challenge is enabled but its CAPTCHA credentials are incomplete "
                    f"(site_key {'empty' if site_missing else 'set'}, "
                    f"secret_key {'missing' if secret_missing else 'set'}) — "
                    "npg_verify_challenge then answers 503 'CAPTCHA is not configured'",
                )
            )
        if "challenge_type" in challenge and not str(
            challenge.get("challenge_type") or ""
        ).strip():
            findings.append(
                _finding(
                    "warning",
                    "challenge_type_missing",
                    "challenge",
                    "challenge is enabled but challenge_type is empty — pick "
                    "recaptcha_v2/recaptcha_v3/hcaptcha/turnstile",
                )
            )

    geo = sec("geo")
    if geo is not None and geo.get("enabled") is True:
        countries = geo.get("countries")
        mode = str(geo.get("mode") or "").strip().lower()
        if isinstance(countries, list) and not countries:
            if mode == "whitelist":
                findings.append(
                    _finding(
                        "critical",
                        "geo_whitelist_empty",
                        "geo",
                        "geo restriction is enabled in whitelist mode with no "
                        "countries — every visitor is blocked. Add countries with "
                        "npg_update_proxy_host_geo or disable the restriction",
                    )
                )
            elif mode == "blacklist":
                findings.append(
                    _finding(
                        "warning",
                        "geo_blacklist_empty",
                        "geo",
                        "geo restriction is enabled in blacklist mode with no "
                        "countries — no visitor is blocked (no-op)",
                    )
                )

    uri_block = sec("uri_block")
    if uri_block is not None and uri_block.get("enabled") is True:
        rules = uri_block.get("rules")
        if isinstance(rules, list) and not rules:
            findings.append(
                _finding(
                    "warning",
                    "uri_block_no_rules",
                    "uri_block",
                    "uri_block is enabled with no rules — no-op (add rules with "
                    "npg_add_proxy_host_uri_block_rule, or disable it)",
                )
            )

    rate_limit = sec("rate_limit")
    if rate_limit is not None and rate_limit.get("enabled") is True:
        if "requests_per_second" in rate_limit and not rate_limit.get(
            "requests_per_second"
        ):
            findings.append(
                _finding(
                    "warning",
                    "rate_limit_no_threshold",
                    "rate_limit",
                    "rate_limit is enabled but requests_per_second is 0/unset — "
                    "no request is ever limited (no-op)",
                )
            )

    bot_filter = sec("bot_filter")
    if bot_filter is not None and bot_filter.get("enabled") is True:
        modes = [bot_filter.get(key) for key in _BOT_FILTER_MODES if key in bot_filter]
        if modes and not any(mode is True for mode in modes):
            findings.append(
                _finding(
                    "warning",
                    "bot_filter_no_mode",
                    "bot_filter",
                    "bot_filter is enabled but every blocking mode is false "
                    f"({', '.join(_BOT_FILTER_MODES)}) — no-op",
                )
            )

    fail2ban = sec("fail2ban")
    if fail2ban is not None and fail2ban.get("enabled") is True:
        if "fail_codes" in fail2ban:
            codes = fail2ban.get("fail_codes")
            if isinstance(codes, list):
                empty_codes = not codes
            else:
                empty_codes = not str(codes or "").strip()
            if empty_codes:
                findings.append(
                    _finding(
                        "warning",
                        "fail2ban_no_fail_codes",
                        "fail2ban",
                        "fail2ban is enabled but fail_codes is empty — no response "
                        "code can ever trigger a ban (no-op)",
                    )
                )
        if fail2ban.get("use_global") is True:
            tuned = [
                f"{key}={fail2ban[key]}"
                for key, default in _FAIL2BAN_GLOBAL_DEFAULTS.items()
                if fail2ban.get(key) is not None and fail2ban[key] != default
            ]
            if tuned:
                findings.append(
                    _finding(
                        "warning",
                        "fail2ban_use_global_ignores_values",
                        "fail2ban",
                        "use_global=true so the jail runs with the global "
                        "max_retries/find_time/ban_time — the stored per-host "
                        f"values are ignored ({', '.join(tuned)}); set "
                        "use_global=false to use them",
                    )
                )

    waf = sec("waf")
    if (
        host is not None
        and waf is not None
        and host.get("waf_use_global") is False
        and host.get("waf_enabled") is True
        and waf.get("waf_enabled") is False
    ):
        findings.append(
            _finding(
                "warning",
                "waf_not_effective",
                "waf",
                "the host stores waf_enabled=true but its effective WAF config reports "
                "waf_enabled=false — regenerate and sync (npg_regenerate_config, "
                "npg_sync_proxy_hosts), then re-check",
            )
        )

    for section in sections_failed or []:
        findings.append(
            _finding(
                "warning",
                "section_unavailable",
                str(section),
                f"section '{section}' could not be fetched — its checks were skipped, "
                "so this diagnosis is incomplete. Retry, or inspect it directly with "
                "npg_get_proxy_host_full",
            )
        )

    severity_rank = {name: i for i, name in enumerate(_DIAG_SEVERITIES)}
    section_rank = {name: i for i, name in enumerate(_PROXY_HOST_SECTION_NAMES)}
    findings.sort(
        key=lambda f: (
            severity_rank.get(f["severity"], len(severity_rank)),
            section_rank.get(f["section"], len(section_rank)),
            f["check"],
        )
    )
    return findings


@mcp.tool(name="npg_get_proxy_host_full", description="GET the COMPLETE config of one proxy host in one call — 11 per-host GETs: host, rate_limit, bot_filter, security_headers, upstream, geo, challenge, fail2ban, cloud_blocking, waf, uri_block. REQUIRED: host_id. OPTIONAL: sections=[...] subset; omit = all. Failed sections go to sections_failed. waf section = EFFECTIVE config; the stored per-host WAF values and the read-only protection level live in the host section. expand=true lifts the result cap.")
async def npg_get_proxy_host_full(host_id: str | int, sections: list[str] | None = None, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        hid = _id_path(host_id)  # URL context only — used solely for section paths
        section_paths = _proxy_host_section_paths(hid)
        if sections is not None:
            section_paths = _select_section_paths(section_paths, sections)
        data: dict = {}
        failed: list[str] = []

        async def _fetch(section: str, path: str):
            try:
                return section, {"success": True, "data": await _api(c.get, path)}
            except Exception as se:
                return section, {"success": False, "error": str(se), "hint": _error_hint(se)}

        # Independent GETs — gather concurrently so wall time ~= slowest
        # single section instead of the sum of all sections. Results are
        # consumed in section_paths order, so key order and sections_failed
        # ordering stay deterministic (identical to the sequential version).
        results = await asyncio.gather(
            *(_fetch(section, path) for section, path in section_paths.items())
        )
        for section, payload in results:
            data[section] = payload
            if not payload["success"]:
                failed.append(section)
        return {"success": True, "data": data, "sections_failed": failed}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_proxy_host_diagnosis", description="GET a DERIVED diagnosis of a proxy host: runs npg_get_proxy_host_full's section GETs and returns ranked findings (critical/warning/info) for SILENT misconfigs — challenge without CAPTCHA keys, geo whitelist with no countries, uri_block/rate_limit/bot_filter/fail2ban on but empty, waf/fail2ban use_global ignoring host values, TLS without a cert. REQUIRED: host_id. OPTIONAL: sections=[...] subset; omit = all. expand=true lifts the cap. Read-only.")
async def npg_get_proxy_host_diagnosis(host_id: str | int, sections: list[str] | None = None, expand: bool = False) -> dict:
    """Report misconfigurations derived from the per-host config sections.

    Read-only: every request is a GET, so the tool is valid in the ``read``
    tool tier. The diagnosis is the product — the raw section payloads stay
    out of the response (``npg_get_proxy_host_full`` is the raw view), which
    keeps the result small. ``expand`` follows the shared read-tool contract
    and only lifts the result cap (the result-cap wrapper consumes it before
    the body runs). Findings are produced by the pure, side-effect-free
    :func:`_diagnose_proxy_host_sections`, which skips any check whose inputs
    are missing rather than guessing.
    """
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        hid = _id_path(host_id)  # URL context only — used solely for section paths
        section_paths = _proxy_host_section_paths(hid)
        if sections is not None:
            section_paths = _select_section_paths(section_paths, sections)
        payloads: dict = {}
        failed: list[str] = []

        async def _fetch(section: str, path: str):
            try:
                return section, {"success": True, "data": await _api(c.get, path)}
            except Exception as se:
                return section, {"success": False, "error": str(se), "hint": _error_hint(se)}

        # Same bounded fan-out as npg_get_proxy_host_full, and the same
        # per-section failure isolation: one unavailable section degrades into
        # a `section_unavailable` finding instead of failing the whole call.
        results = await _gather_bounded(
            _BULK_SECTION_CONCURRENCY,
            [_fetch(section, path) for section, path in section_paths.items()],
        )
        for section, envelope in results:
            if envelope["success"]:
                payloads[section] = envelope["data"]
            else:
                failed.append(section)

        findings = _diagnose_proxy_host_sections(payloads, failed)
        host_section = payloads.get("host")
        host: dict = host_section if isinstance(host_section, dict) else {}
        data: dict = {
            "host_id": _id_str(host_id),
            "domain_names": host.get("domain_names") or [],
            "findings": findings,
            "counts": {
                severity: sum(1 for f in findings if f["severity"] == severity)
                for severity in _DIAG_SEVERITIES
            },
            "sections_checked": [s for s in section_paths if s not in failed],
            "sections_failed": failed,
        }
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_get_proxy_hosts_diagnosis", description="GET ranked misconfig findings (critical/warning/info) for MANY proxy hosts in one call — fleet-wide form of npg_get_proxy_host_diagnosis, findings only (raw sections: npg_bulk_get_proxy_host_full). REQUIRED: host_ids (list, max 50). OPTIONAL: sections subset of the 11 section names; severities filter (critical/warning/info; empty rejected). Failed hosts go to hosts_failed; one bad host never aborts the batch. Read-only. expand=true lifts the cap.")
async def npg_get_proxy_hosts_diagnosis(
    host_ids: list[str | int],
    sections: list[str] | None = None,
    severities: list[str] | None = None,
    expand: bool = False,
) -> dict:
    """Report misconfigurations across MANY proxy hosts in one call.

    Fleet-wide form of :func:`npg_get_proxy_host_diagnosis`: the same 11
    section GETs and the same pure :func:`_diagnose_proxy_host_sections`
    checks, run per host, but only the ranked findings come back — the raw
    section payloads would be far too large to read by hand for a whole fleet
    (``npg_bulk_get_proxy_host_full`` is that raw view).

    Read-only: every request is a GET, so the tool is valid in the ``read``
    tool tier. ``expand`` follows the shared read-tool contract and only lifts
    the result cap (the cap wrapper consumes it before this body runs).

    Failure isolation is two-level, identical to the other bulk tools: one bad
    host never aborts the batch (its id lands in ``data.hosts_failed`` with the
    status-classified ``error`` + ``hint``), and one unavailable section only
    degrades that host's diagnosis into a ``section_unavailable`` warning. A
    host whose core ``host`` GET failed (nonexistent id) has no config to
    diagnose, so it counts as a failed host rather than a pile of section
    warnings.

    ``severities`` filters the returned ``findings`` AND the ``counts`` block,
    so the two always agree; an explicitly empty list is rejected (ambiguous)
    instead of being silently treated as "no filter". Top-level
    ``sections_checked`` lists the sections fetched successfully for EVERY
    checked host and ``sections_failed`` any section that failed for at least
    one host — per-host detail stays in ``hosts``.
    """
    try:
        _validate_required("host_ids", host_ids)
        if len(host_ids) > _BULK_HOST_LIMIT:
            raise ValueError(
                f"host_ids exceeds the limit of {_BULK_HOST_LIMIT} hosts per bulk call "
                f"(got {len(host_ids)})"
            )
        # Validate the section names ONCE against a representative map: an
        # unknown name must raise a single clear error, not one per host.
        if sections is not None:
            _select_section_paths(_proxy_host_section_paths("validation"), sections)
        severity_filter: frozenset[str] | None = None
        if severities is not None:
            _validate_required("severities", severities)
            invalid_severities = sorted(
                {s for s in severities if s not in _DIAG_SEVERITIES}
            )
            if invalid_severities:
                raise ValueError(
                    f"Invalid severity value(s): {invalid_severities}. "
                    f"Valid severities: {list(_DIAG_SEVERITIES)}"
                )
            severity_filter = frozenset(severities)
        c = _get_client()

        # Dedupe on the URL-encoded id in first-seen order (the same key each
        # section URL interpolates) and keep the raw spelling for the response
        # — identical contract to npg_bulk_get_proxy_host_full.
        seen: set[str] = set()
        ordered: list[tuple[str, str]] = []
        for host_id in host_ids:
            key = _id_path(host_id)
            if key not in seen:
                seen.add(key)
                ordered.append((key, _id_str(host_id)))

        async def _one(hid: str, display: str) -> tuple[str, dict]:
            try:
                section_paths = _proxy_host_section_paths(hid)
                if sections is not None:
                    section_paths = _select_section_paths(section_paths, sections)

                async def _fetch(section: str, path: str):
                    try:
                        return section, {"success": True, "data": await _api(c.get, path)}
                    except Exception as se:
                        return section, {"success": False, "error": str(se), "hint": _error_hint(se)}

                results = await _gather_bounded(
                    _BULK_SECTION_CONCURRENCY,
                    [_fetch(section, path) for section, path in section_paths.items()],
                )
                payloads: dict = {}
                failed: list[str] = []
                host_error: dict | None = None
                for section, envelope in results:
                    if envelope["success"]:
                        payloads[section] = envelope["data"]
                    else:
                        failed.append(section)
                        if section == "host":
                            host_error = envelope
                # No host config -> nothing to diagnose. Escalate the whole
                # per-host entry to a failure (mirrors npg_bulk_get_proxy_host_full)
                # and reuse the section-level, status-classified hint.
                if host_error is not None:
                    error_text = host_error.get("error", "host section failed")
                    return display, {
                        "host_id": display,
                        "success": False,
                        "error": error_text,
                        "hint": host_error.get("hint") or _error_hint(RuntimeError(error_text)),
                    }
                findings = _diagnose_proxy_host_sections(payloads, failed)
                if severity_filter is not None:
                    findings = [f for f in findings if f["severity"] in severity_filter]
                host_section = payloads.get("host")
                host: dict = host_section if isinstance(host_section, dict) else {}
                domain_names = host.get("domain_names") or []
                # Flatten with the host identity attached so a caller never has
                # to join findings against the per-host summaries.
                annotated = [
                    {"host_id": display, "domain_names": domain_names, **finding}
                    for finding in findings
                ]
                summary = {
                    "host_id": display,
                    "domain_names": domain_names,
                    "counts": {
                        severity: sum(1 for f in findings if f["severity"] == severity)
                        for severity in _DIAG_SEVERITIES
                    },
                    "sections_checked": [s for s in section_paths if s not in failed],
                    "sections_failed": failed,
                }
                return display, {"success": True, "findings": annotated, "summary": summary}
            except Exception as he:
                entry = {"host_id": display, "success": False}
                _entry_error(entry, he)
                return display, entry

        # Same two-level bounded fan-out as npg_bulk_get_proxy_host_full:
        # <=16 host workers, each holding <=8 section GETs at once.
        results = await _gather_bounded(
            _BULK_HOST_CONCURRENCY, (_one(hid, disp) for hid, disp in ordered)
        )
        hosts: list[dict] = []
        hosts_failed: list[dict] = []
        all_findings: list[dict] = []
        for display, entry in results:
            if entry.get("success"):
                hosts.append(entry["summary"])
                all_findings.extend(entry["findings"])
            else:
                hosts_failed.append(
                    {
                        "host_id": entry.get("host_id", display),
                        "error": entry.get("error", ""),
                        "hint": entry.get("hint", ""),
                    }
                )

        # Deterministic order: severity rank, then host id, then the canonical
        # section order, then the check name — the single-host tool's sort with
        # host identity as the tiebreaker.
        severity_rank = {name: i for i, name in enumerate(_DIAG_SEVERITIES)}
        section_rank = {name: i for i, name in enumerate(_PROXY_HOST_SECTION_NAMES)}
        all_findings.sort(
            key=lambda f: (
                severity_rank.get(f["severity"], len(severity_rank)),
                f["host_id"],
                section_rank.get(f["section"], len(section_rank)),
                f["check"],
            )
        )
        hosts.sort(key=lambda h: h["host_id"])
        hosts_failed.sort(key=lambda h: h["host_id"])

        requested = [
            s
            for s in _PROXY_HOST_SECTION_NAMES
            if sections is None or s in set(sections)
        ]
        sections_checked = [
            s for s in requested if all(s in h["sections_checked"] for h in hosts)
        ]
        sections_failed = [
            s for s in requested if any(s in h["sections_failed"] for h in hosts)
        ]
        data: dict = {
            "hosts_checked": len(hosts),
            "hosts_failed": hosts_failed,
            "counts": {
                severity: sum(1 for f in all_findings if f["severity"] == severity)
                for severity in _DIAG_SEVERITIES
            },
            "findings": all_findings,
            "sections_checked": sections_checked,
            "sections_failed": sections_failed,
            "hosts": hosts,
        }
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_proxy_host", description="CREATE a reverse proxy. REQUIRED: domain_names, forward_host, forward_port. Omitted fields inherit global defaults; hardcoded true: enabled, ssl_forced, ssl_http2, block_exploits, waf_use_global; proxy_type='http'. auto_https=true gets HTTPS by itself (web host only): ssl_enabled is dropped from the body, ssl_cert_id rejected (upstream 400); poll get https. Also: tags, ssl_http3, cache, timeouts, buffering, access, auth, ddns, stream_*.")
async def npg_create_proxy_host(
    domain_names: list[str],
    forward_host: str,
    forward_port: int,
    forward_scheme: str | None = None,
    waf_enabled: bool | None = None,
    ssl_enabled: bool = True,
    ssl_forced: bool = True,
    ssl_http2: bool = True,
    ssl_http3: bool | None = None,
    ssl_cert_id: str | int | None = None,
    cache_enabled: bool | None = None,
    cache_static_only: bool | None = None,
    cache_ttl: str | None = None,
    advanced_config: str | None = None,
    block_exploits: bool = True,
    block_exploits_exceptions: str | None = None,
    allow_websocket_upgrade: bool = True,
    waf_use_global: bool = True,
    waf_paranoia_level: int | None = None,
    waf_anomaly_threshold: int | None = None,
    waf_mode: str | None = None,
    proxy_connect_timeout: int | None = None,
    proxy_send_timeout: int | None = None,
    proxy_read_timeout: int | None = None,
    proxy_buffering: str | None = None,
    proxy_request_buffering: str | None = None,
    client_max_body_size: str | None = None,
    proxy_max_temp_file_size: str | None = None,
    access_list_id: str | int | None = None,
    auth_provider_id: str | int | None = None,
    auth_bypass_paths: list[str] | None = None,
    ddns_enabled: bool | None = None,
    ddns_provider_id: str | int | None = None,
    ddns_proxied: bool | None = None,
    forward_container_name: str | None = None,
    forward_container_network: str | None = None,
    proxy_type: str = "http",
    enabled: bool = True,
    tags: list[str] | None = None,
    stream_listen_host: str | None = None,
    stream_listen_port: int | None = None,
    stream_protocol: str = "tcp",
    stream_ssl_preread: bool | None = None,
    stream_accept_proxy_protocol: bool | None = None,
    stream_send_proxy_protocol: bool | None = None,
    stream_proxy_connect_timeout: int | None = None,
    stream_proxy_timeout: int | None = None,
    auto_https: bool | None = None,
) -> dict:
    try:
        _validate_required("domain_names", domain_names)
        _validate_required("forward_host", forward_host)
        _validate_required("forward_port", forward_port)
        # auto_https is upstream's "get HTTPS by itself" instruction and is NOT
        # storable: the API answers 400 when it is combined with ssl_enabled or
        # certificate_id. ssl_enabled defaults to True in this tool, so that
        # hardcoded default must be dropped from the body whenever the caller
        # asks for auto_https (otherwise every auto_https call would 400);
        # an explicit ssl_cert_id is a caller mistake and is rejected locally.
        if auto_https:
            if ssl_cert_id is not None:
                raise ValueError(
                    "auto_https cannot be combined with ssl_cert_id "
                    "(upstream 400: auto_https cannot be combined with "
                    "ssl_enabled or certificate_id)"
                )
            ssl_enabled = None  # type: ignore[assignment]
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "domain_names": "domain_names",
                "forward_host": "forward_host",
                "forward_port": "forward_port",
                "forward_scheme": "forward_scheme",
                "auto_https": "auto_https",
                "waf_enabled": "waf_enabled",
                "ssl_enabled": "ssl_enabled",
                "ssl_forced": "ssl_force_https",
                "ssl_http2": "ssl_http2",
                "ssl_http3": "ssl_http3",
                "ssl_cert_id": "certificate_id",
                "cache_enabled": "cache_enabled",
                "cache_static_only": "cache_static_only",
                "cache_ttl": "cache_ttl",
                "advanced_config": "advanced_config",
                "block_exploits": "block_exploits",
                "block_exploits_exceptions": "block_exploits_exceptions",
                "allow_websocket_upgrade": "allow_websocket_upgrade",
                "waf_use_global": "waf_use_global",
                "waf_paranoia_level": "waf_paranoia_level",
                "waf_anomaly_threshold": "waf_anomaly_threshold",
                "waf_mode": "waf_mode",
                "proxy_connect_timeout": "proxy_connect_timeout",
                "proxy_send_timeout": "proxy_send_timeout",
                "proxy_read_timeout": "proxy_read_timeout",
                "proxy_buffering": "proxy_buffering",
                "proxy_request_buffering": "proxy_request_buffering",
                "client_max_body_size": "client_max_body_size",
                "proxy_max_temp_file_size": "proxy_max_temp_file_size",
                "access_list_id": "access_list_id",
                "auth_provider_id": "auth_provider_id",
                "auth_bypass_paths": "auth_bypass_paths",
                "ddns_enabled": "ddns_enabled",
                "ddns_provider_id": "ddns_provider_id",
                "ddns_proxied": "ddns_proxied",
                "forward_container_name": "forward_container_name",
                "forward_container_network": "forward_container_network",
                "proxy_type": "proxy_type",
                "enabled": "enabled",
                "tags": "tags",
                "stream_listen_host": "stream_listen_host",
                "stream_listen_port": "stream_listen_port",
                "stream_protocol": "stream_protocol",
                "stream_ssl_preread": "stream_ssl_preread",
                "stream_accept_proxy_protocol": "stream_accept_proxy_protocol",
                "stream_send_proxy_protocol": "stream_send_proxy_protocol",
                "stream_proxy_connect_timeout": "stream_proxy_connect_timeout",
                "stream_proxy_timeout": "stream_proxy_timeout",
            },
            id_fields={"ssl_cert_id", "access_list_id", "auth_provider_id", "ddns_provider_id"},
        )

        data = await _api(c.post, "/api/v1/proxy-hosts", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_proxy_host", description="UPDATE a proxy host (partial update: omitted fields unchanged). REQUIRED: host_id. tags: omit=unchanged, []=clear. ids ''=clear (incl. ssl_cert_id). SSL: ssl_enabled/ssl_forced/ssl_http2/ssl_http3. Stream: proxy_type + stream_* (listen_port, protocol, timeouts). waf_mode only when waf_use_global=false. skip_nginx=true skips regen. DESTRUCTIVE: ddns_remove_provider=true deletes provider-side DNS records for a host left DDNS-unmanaged - irreversible.")
async def npg_update_proxy_host(
    host_id: str | int,
    domain_names: list[str] | None = None,
    forward_host: str | None = None,
    forward_port: int | None = None,
    forward_scheme: str | None = None,
    waf_enabled: bool | None = None,
    waf_mode: str | None = None,
    waf_use_global: bool | None = None,
    waf_paranoia_level: int | None = None,
    waf_anomaly_threshold: int | None = None,
    ssl_forced: bool | None = None,
    ssl_enabled: bool | None = None,
    ssl_cert_id: str | int | None = None,
    cache_enabled: bool | None = None,
    cache_static_only: bool | None = None,
    cache_ttl: str | None = None,
    advanced_config: str | None = None,
    enabled: bool | None = None,
    ssl_http2: bool | None = None,
    ssl_http3: bool | None = None,
    block_exploits: bool | None = None,
    block_exploits_exceptions: str | None = None,
    allow_websocket_upgrade: bool | None = None,
    proxy_connect_timeout: int | None = None,
    proxy_send_timeout: int | None = None,
    proxy_read_timeout: int | None = None,
    proxy_buffering: str | None = None,
    proxy_request_buffering: str | None = None,
    client_max_body_size: str | None = None,
    proxy_max_temp_file_size: str | None = None,
    access_list_id: str | int | None = None,
    auth_provider_id: str | int | None = None,
    auth_bypass_paths: list[str] | None = None,
    ddns_enabled: bool | None = None,
    ddns_provider_id: str | int | None = None,
    ddns_proxied: bool | None = None,
    forward_container_name: str | None = None,
    forward_container_network: str | None = None,
    proxy_type: str | None = None,
    stream_listen_host: str | None = None,
    stream_listen_port: int | None = None,
    stream_protocol: str | None = None,
    stream_ssl_preread: bool | None = None,
    stream_accept_proxy_protocol: bool | None = None,
    stream_send_proxy_protocol: bool | None = None,
    stream_proxy_connect_timeout: int | None = None,
    stream_proxy_timeout: int | None = None,
    tags: list[str] | None = None,
    skip_nginx: bool = False,
    ddns_remove_provider: bool | None = None,
) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        body = _build_body(
            locals(),
            _PROXY_HOST_UPDATE_FIELD_MAP,
            id_fields=_PROXY_HOST_UPDATE_ID_FIELDS,
        )

        params = {"skip_nginx": "true"} if skip_nginx else None
        if ddns_remove_provider: params = {**(params or {}), "ddns_remove_provider": "true"}
        data = await _api(c.put, f"/api/v1/proxy-hosts/{_id_path(host_id)}", body, params=params)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_proxy_host_simple", description="CREATE a proxy host with common settings. REQUIRED: domain_names, forward_host, forward_port. Optional: forward_scheme (default 'http'), ssl_enabled, ssl_forced, enabled, block_exploits, waf_enabled, waf_use_global (all default true). For cache/streaming/DDNS use npg_create_proxy_host.")
async def npg_create_proxy_host_simple(
    domain_names: list[str],
    forward_host: str,
    forward_port: int,
    forward_scheme: str | None = None,
    ssl_enabled: bool = True,
    ssl_forced: bool = True,
    enabled: bool = True,
    block_exploits: bool = True,
    waf_enabled: bool = True,
    waf_use_global: bool = True,
) -> dict:
    try:
        _validate_required("domain_names", domain_names)
        _validate_required("forward_host", forward_host)
        _validate_required("forward_port", forward_port)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "domain_names": "domain_names",
                "forward_host": "forward_host",
                "forward_port": "forward_port",
                "forward_scheme": "forward_scheme",
                "ssl_enabled": "ssl_enabled",
                "ssl_forced": "ssl_force_https",
                "enabled": "enabled",
                "block_exploits": "block_exploits",
                "waf_enabled": "waf_enabled",
                "waf_use_global": "waf_use_global",
            },
        )

        data = await _api(c.post, "/api/v1/proxy-hosts", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_proxy_host_simple", description="UPDATE a proxy host's common settings (partial update - omitted fields left as-is). REQUIRED: host_id. Optional: domain_names, forward_host, forward_port, forward_scheme, enabled, ssl_enabled, ssl_forced, ssl_cert_id. For advanced options use npg_update_proxy_host.")
async def npg_update_proxy_host_simple(
    host_id: str | int,
    domain_names: list[str] | None = None,
    forward_host: str | None = None,
    forward_port: int | None = None,
    forward_scheme: str | None = None,
    enabled: bool | None = None,
    ssl_forced: bool | None = None,
    ssl_enabled: bool | None = None,
    ssl_cert_id: str | int | None = None,
) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "domain_names": "domain_names",
                "forward_host": "forward_host",
                "forward_port": "forward_port",
                "forward_scheme": "forward_scheme",
                "enabled": "enabled",
                "ssl_forced": "ssl_force_https",
                "ssl_enabled": "ssl_enabled",
                "ssl_cert_id": "certificate_id",
            },
            id_fields={"ssl_cert_id"},
        )

        data = await _api(c.put, f"/api/v1/proxy-hosts/{_id_path(host_id)}", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_proxy_host", description="PERMANENTLY delete a proxy host by ID. REQUIRED: host_id. DESTRUCTIVE: removes the host row, its generated nginx config and per-host sub-configs (geo, rate limit, challenge, etc.), then reloads nginx. Verify the domain is gone afterwards with npg_get_proxy_host_by_domain (success:false = deleted).")
async def npg_delete_proxy_host(host_id: str | int) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/proxy-hosts/{_id_path(host_id)}")
        return _mutate_result(data, f"Proxy host {_id_str(host_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_test_proxy_host", description="RUN the full end-to-end test through a proxy host (POST /proxy-hosts/{id}/test): live GET with SSL, HTTP/2-3, cache and security-header findings plus DDNS. REQUIRED: host_id. Optional url: absolute http(s) URL sent as a QUERY param, requested verbatim (bare path rejected). via_nginx=true = the public address was unreachable, so nginx answered instead (public_url_error says why); never set with an explicit url. Upstream-only probe: npg_probe_upstream.")
async def npg_test_proxy_host(host_id: str | int, url: str | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        # The upstream handler takes `url` as an in=query parameter (absolute URL,
        # used verbatim). A bare path silently produces "unsupported protocol
        # scheme" inside the API, so reject it here with a useful message.
        if url is not None and not url.startswith(("http://", "https://")):
            raise ValueError(
                "url must be an absolute http(s) URL (e.g. 'https://example.com/api/health'); "
                "the NPG test endpoint does not accept a bare path"
            )
        c = _get_client()
        params = {"url": url} if url else None
        data = await _api(c.post, f"/api/v1/proxy-hosts/{_id_path(host_id)}/test", None, params)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_regenerate_config", description="Regenerate nginx config for a specific proxy host without touching others. REQUIRED: host_id.")
async def npg_regenerate_config(host_id: str | int) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/proxy-hosts/{_id_path(host_id)}/regenerate")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_sync_proxy_hosts", description="SYNC every enabled proxy host's nginx config (regenerate, nginx -t, reload once) — the REQUIRED follow-up after creating/modifying proxy hosts. Returns per-host results; a per-host failure does not fail the batch. Validate-only via npg_validate_nginx_config. There is no reload-only operation upstream — sync always regenerates all hosts first.")
async def npg_sync_proxy_hosts() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/proxy-hosts/sync")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_clone_proxy_host", description="Clone a proxy host to new domains. REQUIRED: host_id, domain_names. Copies the source's protection (WAF-use-global, fail2ban, opt-outs, ForwardAuth); a load-balanced source's servers are not copied (3.0.0), its cert never: without certificate_id/cert_provider/auto_https the clone is SSL-disabled; an Authelia/Authentik source 409s. certificate_id reuses a cert; cert_provider=letsencrypt|selfsigned mints one; auto_https=true gets HTTPS itself (web only).")
async def npg_clone_proxy_host(
    host_id: str | int,
    domain_names: list[str],
    certificate_id: str | None = None,
    cert_provider: str | None = None,
    dns_provider_id: str | None = None,
    auto_https: bool | None = None,
) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_required("domain_names", domain_names)
        # Client-side enum gate: upstream treats any non-"selfsigned" non-empty
        # value as letsencrypt, so a typo would silently mint an ACME cert.
        if cert_provider is not None and cert_provider not in ("letsencrypt", "selfsigned"):
            raise ValueError("cert_provider must be one of: letsencrypt, selfsigned")
        # auto_https picks the certificate itself: upstream answers 400 when it
        # is combined with certificate_id or cert_provider (ErrAutoHTTPSRequest).
        if auto_https and (certificate_id is not None or cert_provider is not None):
            raise ValueError(
                "auto_https cannot be combined with certificate_id or "
                "cert_provider (upstream 400: auto_https cannot be combined "
                "with ssl_enabled or certificate_id)"
            )
        # Additive-only body: a bare call must stay byte-identical to the
        # pre-feature payload ({"domain_names": [...]} and nothing else), so
        # omitted certificate params are never sent as null/"".
        body: dict = {"domain_names": domain_names}
        if auto_https is not None:
            body["auto_https"] = auto_https
        if certificate_id is not None:
            _validate_id("certificate_id", certificate_id)
            body["certificate_id"] = _id_str(certificate_id)
        if cert_provider is not None:
            body["cert_provider"] = cert_provider
        if dns_provider_id is not None:
            _validate_id("dns_provider_id", dns_provider_id)
            body["dns_provider_id"] = _id_str(dns_provider_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/proxy-hosts/{_id_path(host_id)}/clone", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_bulk_apply_certificate", description="Apply one certificate to multiple proxy hosts. REQUIRED: cert_id, host_ids (UUID list, max 50). Per-host results: success:true/result or success:false/error+hint - one failure does not abort the batch. ssl_cert_id maps to API certificate_id. Over the 50-host cap raises ValueError; empty rejected.")
async def npg_bulk_apply_certificate(cert_id: str | int, host_ids: list[str | int]) -> dict:
    try:
        _validate_id("cert_id", cert_id)
        _validate_required("host_ids", host_ids)
        if len(host_ids) > _BULK_HOST_LIMIT:
            raise ValueError(
                f"host_ids exceeds the limit of {_BULK_HOST_LIMIT} hosts per bulk call "
                f"(got {len(host_ids)})"
            )
        c = _get_client()

        # Per-host worker; exceptions are caught per entry so one failing
        # host never aborts the batch (same isolation as the sequential
        # version). Runs under a semaphore-capped gather — at most
        # _BULK_WRITE_CONCURRENCY PUTs in flight (order preserved, so the
        # response list matches host_ids order exactly as before).
        async def _apply(host_id) -> dict:
            entry: dict = {"host_id": _id_str(host_id)}
            try:
                _validate_id("host_id", host_id)
                data = await _api(c.put,
                    f"/api/v1/proxy-hosts/{_id_path(host_id)}",
                    {"certificate_id": _id_str(cert_id)},
                )
                entry["success"] = True
                entry["result"] = data
            except Exception as e:
                entry["success"] = False
                _entry_error(entry, e)
            return entry

        results = await _gather_bounded(_BULK_WRITE_CONCURRENCY,
                                        (_apply(h) for h in host_ids))
        return {"success": True, "data": results}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_bulk_delete_proxy_hosts", description="DESTRUCTIVE: DELETE multiple proxy hosts in one call; sub-configs (WAF, geo, fail2ban) cascade-delete. REQUIRED: host_ids (UUID list, max 50). Per-host deleted/error+hint results, 50-host cap (ValueError) and empty rejection: same bulk semantics as npg_bulk_apply_certificate.")
async def npg_bulk_delete_proxy_hosts(host_ids: list[str | int]) -> dict:
    try:
        _validate_required("host_ids", host_ids)
        if len(host_ids) > _BULK_HOST_LIMIT:
            raise ValueError(
                f"host_ids exceeds the limit of {_BULK_HOST_LIMIT} hosts per bulk call "
                f"(got {len(host_ids)})"
            )
        c = _get_client()

        # Per-host worker with per-entry error isolation (same as the
        # sequential version). DRY_RUN passthrough preserved per entry.
        # Semaphore-capped gather — at most _BULK_WRITE_CONCURRENCY DELETEs
        # in flight; order preserved so the response list matches host_ids.
        async def _delete_one(host_id) -> dict:
            entry: dict = {"host_id": _id_str(host_id)}
            try:
                _validate_id("host_id", host_id)
                data = await _api(c.delete, f"/api/v1/proxy-hosts/{_id_path(host_id)}")
                entry["success"] = True
                entry["result"] = {"deleted": True}
                if isinstance(data, dict) and data.get(client_mod.DRY_RUN_KEY):
                    entry["result"] = {"deleted": True, "dry_run": data}
            except Exception as e:
                entry["success"] = False
                _entry_error(entry, e)
            return entry

        results = await _gather_bounded(_BULK_WRITE_CONCURRENCY,
                                        (_delete_one(h) for h in host_ids))
        return {"success": True, "data": results}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_bulk_set_proxy_hosts_enabled", description="BULK ENABLE/DISABLE proxy hosts in one call. REQUIRED: host_ids (list, max 50), enabled (bool). Per-host result + hint on failure; one failure doesn't abort. Duplicates deduped; empty rejected. skip_nginx=true (default) persists without nginx regen — call npg_sync_proxy_hosts once after; skip_nginx=false regens+reloads per host. Disabling hosts takes them offline at once (reversible).")
async def npg_bulk_set_proxy_hosts_enabled(host_ids: list[str | int], enabled: bool, skip_nginx: bool = True) -> dict:
    try:
        _validate_required("host_ids", host_ids)
        if len(host_ids) > _BULK_HOST_LIMIT:
            raise ValueError(
                f"host_ids exceeds the limit of {_BULK_HOST_LIMIT} hosts per bulk call "
                f"(got {len(host_ids)})"
            )
        c = _get_client()

        # Dedupe preserving first-seen order, keyed on the URL-encoded form
        # (_id_path) like npg_bulk_get_proxy_host_full — quote-variant
        # spellings of one id must not PUT the same host twice. The raw
        # spelling is kept for the response's host_id display field.
        seen: set[str] = set()
        ordered: list[str | int] = []
        for host_id in host_ids:
            key = _id_path(host_id)
            if key not in seen:
                seen.add(key)
                ordered.append(host_id)

        # Per-host worker with per-entry error isolation (same as the other
        # bulk mutators). Body is the minimal partial update — exactly
        # {"enabled": bool}, never a full-replace body. skip_nginx is a QUERY
        # param on PUT /proxy-hosts/{id} (mirrors npg_update_proxy_host),
        # so a batch never triggers per-host nginx regen/reload; the caller
        # runs npg_sync_proxy_hosts once at the end.
        params = {"skip_nginx": "true"} if skip_nginx else None

        async def _set_one(host_id) -> dict:
            entry: dict = {"host_id": _id_str(host_id)}
            try:
                # Validate the RAW id (not the display string) so a None /
                # blank entry is rejected instead of PUT to a garbage path.
                _validate_id("host_id", host_id)
                data = await _api(c.put,
                    f"/api/v1/proxy-hosts/{_id_path(host_id)}",
                    {"enabled": enabled},
                    params=params,
                )
                entry["success"] = True
                entry["result"] = data
            except Exception as e:
                entry["success"] = False
                _entry_error(entry, e)
            return entry

        # Semaphore-capped gather — at most _BULK_WRITE_CONCURRENCY PUTs in
        # flight; order preserved so the response list matches host_ids.
        results = await _gather_bounded(_BULK_WRITE_CONCURRENCY,
                                        (_set_one(h) for h in ordered))
        hosts_failed = sorted(entry["host_id"] for entry in results if not entry["success"])
        return {"success": True, "data": results, "hosts_failed": hosts_failed}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_bulk_update_proxy_hosts", description="BULK UPDATE: apply ONE field set to many proxy hosts (mass write). REQUIRED: host_ids (max 50), fields = dict of npg_update_proxy_host param names, e.g. {client_max_body_size: '25m'}. PARTIAL: omitted host fields stay untouched. Unknown keys/empty fields rejected before any write. Per-host result + hosts_failed (one failure never aborts), duplicates deduped. skip_nginx=true (default): run npg_sync_proxy_hosts once after. NPG_DRY_RUN=1 previews each PUT.")
async def npg_bulk_update_proxy_hosts(host_ids: list[str | int], fields: dict, skip_nginx: bool = True) -> dict:
    try:
        _validate_required("host_ids", host_ids)
        if len(host_ids) > _BULK_HOST_LIMIT:
            raise ValueError(
                f"host_ids exceeds the limit of {_BULK_HOST_LIMIT} hosts per bulk call "
                f"(got {len(host_ids)})"
            )
        _validate_required("fields", fields)
        # Explicit allowlist: `fields` is NOT a raw body passthrough. A typo'd or
        # upstream-only key must fail the whole call — silently dropping it
        # would "succeed" with a half-applied fleet change. ddns_remove_provider
        # is absent on purpose: it is a PUT *query* param on the single-host
        # tool, not a body field, and its effect is irreversible.
        unknown = sorted(str(key) for key in set(fields) - set(_PROXY_HOST_UPDATE_FIELD_MAP))
        if unknown:
            raise ValueError(
                f"fields contains unsupported key(s) {unknown} — pass npg_update_proxy_host "
                f"parameter names; allowed: {sorted(_PROXY_HOST_UPDATE_FIELD_MAP)}"
            )
        # One body for the batch: the map translates MCP param names to the
        # API's (ssl_forced -> ssl_force_https, ssl_cert_id -> certificate_id)
        # and _id_str-coerces instance ids. Partial-update semantics come from
        # the upstream endpoint (pointer fields + COALESCE): every key present
        # here is written, everything else is left as stored.
        body = _build_body(fields, _PROXY_HOST_UPDATE_FIELD_MAP, _PROXY_HOST_UPDATE_ID_FIELDS)
        if not body:
            raise ValueError(
                "fields produced an empty update body (every value was None) — pass at least "
                "one non-null field; '' or [] clears a stored value, null is ignored"
            )
        c = _get_client()

        # Dedupe preserving first-seen order, keyed on the URL-encoded form
        # (_id_path) like the other bulk mutators — quote-variant spellings of
        # one id must not PUT the same host twice. The raw spelling is kept for
        # the response's host_id display field.
        seen: set[str] = set()
        ordered: list[str | int] = []
        for host_id in host_ids:
            key = _id_path(host_id)
            if key not in seen:
                seen.add(key)
                ordered.append(host_id)

        # Skip-nginx is a QUERY param on PUT /proxy-hosts/{id}, so a batch never
        # triggers per-host nginx regen/reload by default; the caller runs
        # npg_sync_proxy_hosts once at the end.
        params = {"skip_nginx": "true"} if skip_nginx else None

        async def _update_one(host_id) -> dict:
            entry: dict = {"host_id": _id_str(host_id)}
            try:
                # Validate the RAW id (not the display string) so a None /
                # blank entry is rejected instead of PUT to a garbage path.
                _validate_id("host_id", host_id)
                data = await _api(c.put,
                    f"/api/v1/proxy-hosts/{_id_path(host_id)}",
                    body,
                    params=params,
                )
                entry["success"] = True
                entry["result"] = data
            except Exception as e:
                entry["success"] = False
                _entry_error(entry, e)
            return entry

        # Semaphore-capped gather — at most _BULK_WRITE_CONCURRENCY PUTs in
        # flight; order preserved so the response list matches host_ids.
        results = await _gather_bounded(_BULK_WRITE_CONCURRENCY,
                                        (_update_one(h) for h in ordered))
        hosts_failed = sorted(entry["host_id"] for entry in results if not entry["success"])
        return {"success": True, "data": results, "hosts_failed": hosts_failed}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_bulk_get_proxy_host_full", description="GET complete config of MANY proxy hosts in one call (fleet-wide audit). REQUIRED: host_ids (list, max 50). OPTIONAL: sections subset of host, rate_limit, bot_filter, security_headers, upstream, geo, challenge, fail2ban, cloud_blocking, waf, uri_block; omit = all. Failed hosts land in hosts_failed with error+hint; one bad host never aborts the batch. protection is in the host section. expand=true lifts the result cap.")
async def npg_bulk_get_proxy_host_full(host_ids: list[str | int], sections: list[str] | None = None, expand: bool = False) -> dict:
    try:
        _validate_required("host_ids", host_ids)
        if len(host_ids) > _BULK_HOST_LIMIT:
            raise ValueError(
                f"host_ids exceeds the limit of {_BULK_HOST_LIMIT} hosts per bulk call "
                f"(got {len(host_ids)})"
            )
        if sections is not None:
            _select_section_paths(_proxy_host_section_paths("validation"), sections)
        c = _get_client()

        # Dedupe preserving first-seen order so the same id is fetched once.
        # Key on the URL-encoded form (_id_path) — identical to what
        # npg_get_proxy_host_full interpolates into section URLs — so
        # quote-variant spellings of one id cannot fetch different URLs.
        # The raw spelling is kept separately for response dict keys, which
        # are non-URL display context and must echo the caller's id (_id_str).
        seen: set[str] = set()
        ordered: list[tuple[str, str]] = []
        for host_id in host_ids:
            key = _id_path(host_id)
            if key not in seen:
                seen.add(key)
                ordered.append((key, _id_str(host_id)))

        async def _one(hid: str, display: str) -> tuple[str, dict]:
            entry: dict = {"success": True, "data": {}, "sections_failed": []}
            try:
                section_paths = _proxy_host_section_paths(hid)
                if sections is not None:
                    section_paths = _select_section_paths(section_paths, sections)

                async def _fetch(section: str, path: str):
                    try:
                        return section, {"success": True, "data": await _api(c.get, path)}
                    except Exception as se:
                        return section, {"success": False, "error": str(se), "hint": _error_hint(se)}

                results = await _gather_bounded(
                    _BULK_SECTION_CONCURRENCY,
                    (_fetch(section, path) for section, path in section_paths.items())
                )
                for section, payload in results:
                    entry["data"][section] = payload
                    if not payload["success"]:
                        entry["sections_failed"].append(section)
                # A host whose core "host" GET failed (e.g. nonexistent id ->
                # 404) has no real config to audit: escalate the whole per-host
                # entry to a failure so it lands in hosts_failed. Sub-section
                # failures (geo/challenge not configured, etc.) stay in
                # sections_failed with the host still marked healthy — this
                # mirrors npg_get_proxy_host_full semantics.
                host_payload = entry["data"].get("host")
                if isinstance(host_payload, dict) and not host_payload.get("success"):
                    entry["success"] = False
                    entry["error"] = host_payload.get("error", "host section failed")
                    # Reuse the section-level hint (already status-classified)
                    # so the host-level failure carries guidance too.
                    entry["hint"] = host_payload.get("hint") or _error_hint(
                        RuntimeError(entry["error"])
                    )
            except Exception as he:
                entry["success"] = False
                _entry_error(entry, he)
            return display, entry

        # Two-level bounded fan-out: at most _BULK_HOST_CONCURRENCY host
        # workers run concurrently and each worker issues at most
        # _BULK_SECTION_CONCURRENCY section GETs at once, so a full 50-host
        # call holds <= 16*8 = 128 outstanding NPG API calls (previously up
        # to 550 uncapped gathers -> 429-storm risk against a rate-limited
        # API). Per-host results stay keyed by host id exactly as before.
        results = await _gather_bounded(_BULK_HOST_CONCURRENCY,
                                        (_one(h, disp) for h, disp in ordered))
        data = {_id_str(hid): entry for hid, entry in results}
        hosts_failed = sorted(_id_str(h) for h, entry in data.items() if not entry.get("success"))
        return {"success": True, "data": data, "hosts_failed": hosts_failed}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_bulk_export_proxy_hosts", description="EXPORT MANY proxy hosts' full configs in one call (fleet disaster recovery / migration). REQUIRED: host_ids (list, max 20). OPTIONAL: sections subset of host, rate_limit, bot_filter, security_headers, upstream, geo, challenge, fail2ban, cloud_blocking, waf, uri_block; omit = all. Each bundle feeds npg_import_proxy_host unchanged; a failed host lands in hosts_failed without aborting the batch. Read-only. expand=true lifts the result cap.")
async def npg_bulk_export_proxy_hosts(host_ids: list[str | int], sections: list[str] | None = None, expand: bool = False) -> dict:
    try:
        _validate_required("host_ids", host_ids)
        if len(host_ids) > _BULK_EXPORT_HOST_LIMIT:
            raise ValueError(
                f"host_ids exceeds the limit of {_BULK_EXPORT_HOST_LIMIT} hosts per bulk export "
                f"(got {len(host_ids)})"
            )
        if sections is not None:
            _select_section_paths(_proxy_host_section_paths("validation"), sections)
        c = _get_client()

        # Dedupe on the URL-encoded id in first-seen order (the same key each
        # section URL interpolates) and keep the raw spelling — the bundle
        # helper encodes it once, so passing an encoded id here would
        # double-encode the path — identical contract to
        # npg_bulk_get_proxy_host_full.
        seen: set[str] = set()
        ordered: list[str] = []
        for host_id in host_ids:
            key = _id_path(host_id)
            if key not in seen:
                seen.add(key)
                ordered.append(_id_str(host_id))

        async def _one(display: str) -> tuple[str, dict]:
            entry: dict = {"success": True, "bundle": {}, "sections_failed": []}
            try:
                res = await _build_export_bundle(c, display, sections)
                entry["bundle"] = res["bundle"]
                entry["sections_failed"] = res["sections_failed"]
                # A bundle without its core "host" section is not importable,
                # so that host counts as failed (mirrors
                # npg_bulk_get_proxy_host_full). Sub-section failures (geo or
                # challenge simply not configured, ...) stay in
                # sections_failed while the host still exports.
                if "host" not in (res["bundle"].get("sections") or {}):
                    msg = res["section_errors"].get("host", "host section failed")
                    entry["success"] = False
                    entry["error"] = msg
                    entry["hint"] = _error_hint(RuntimeError(msg))
            except Exception as he:
                entry["success"] = False
                entry["error"] = str(he)
                entry["hint"] = _error_hint(he)
            return display, entry

        # Same two-level bounded fan-out as npg_bulk_get_proxy_host_full:
        # <=16 host workers, each holding <=8 section GETs, so a 20-host
        # export never exceeds 128 in-flight NPG API calls.
        results = await _gather_bounded(_BULK_HOST_CONCURRENCY,
                                        (_one(disp) for disp in ordered))
        data = {display: entry for display, entry in results}
        hosts_failed = sorted(display for display, entry in data.items() if not entry.get("success"))
        return {"success": True, "data": data, "hosts_failed": hosts_failed}
    except Exception as e:
        return _error_result(e)


_HOST_CREATE_BODY_FIELDS = (
    # host-section API field -> same-named field in the POST /proxy-hosts body.
    # Field names are the API's (ssl_force_https, not the MCP ssl_forced alias).
    "forward_scheme",
    "ssl_enabled",
    "ssl_force_https",
    "ssl_http2",
    "ssl_http3",
    "cache_enabled",
    "cache_static_only",
    "cache_ttl",
    "block_exploits",
    "waf_enabled",
    "waf_mode",
    "waf_paranoia_level",
    "waf_anomaly_threshold",
    "waf_use_global",
    "enabled",
    "ddns_enabled",
    "ddns_proxied",
    "stream_ssl_preread",
    "stream_accept_proxy_protocol",
    "stream_send_proxy_protocol",
    "stream_protocol",
    "allow_websocket_upgrade",
    "proxy_type",
)

# Metadata/derived keys stripped from section payloads when building an
# export bundle (or an import sub-config body): per-section row ids, the
# parent host id, timestamps, and server-computed display fields.
_EXPORT_STRIP_KEYS = frozenset({
    "id", "proxy_host_id", "created_at", "updated_at", "meta", "config_status",
    "is_favorite", "has_secret_key", "proxy_host_name", "exclusions",
    "exclusion_count",
})

# Keys referencing instance-scoped resources (UUIDs of certificates, access
# lists, auth providers, DDNS providers on the source NPG instance). Export
# moves them to external_refs instead of copying blind; import never
# auto-applies them — the caller must re-resolve them on the target instance.
_EXTERNAL_REF_KEYS = frozenset({
    "certificate_id", "access_list_id", "auth_provider_id", "ddns_provider_id",
})


def _extract_bundle_sections(bundle: dict) -> tuple[int | None, dict]:
    """Extract (schema_version, sections) from an export bundle.

    Accepts three shapes, most ergonomic first: the full npg_export_proxy_host
    result ({"success", "data": {...}}), its bare "data" object, or a bare
    sections dict. Raises ValueError on anything unparseable or carrying an
    unsupported schema_version, so a bogus bundle fails before any mutation.
    """
    if not isinstance(bundle, dict):
        raise ValueError("bundle must be a dict — pass the npg_export_proxy_host result (or its 'data' object)")
    candidate = bundle
    data = bundle.get("data")
    if isinstance(data, dict) and isinstance(data.get("sections"), dict):
        candidate = data
    elif not isinstance(bundle.get("sections"), dict) and not (
        isinstance(bundle.get("host"), dict)
    ):
        raise ValueError(
            "bundle must contain a 'sections' dict (npg_export_proxy_host result, "
            "its 'data' object, or bare sections) — got none of them"
        )
    sv = candidate.get("schema_version")
    sections = candidate.get("sections") or candidate
    if not isinstance(sections, dict) or not isinstance(sections.get("host"), dict):
        raise ValueError(
            "bundle sections must include a 'host' dict — re-export with npg_export_proxy_host"
        )
    # A schema_version may also hide inside the sections dict (hand-built
    # bundles). An unknown version must fail closed wherever it appears,
    # before any mutation — and must not leak into skipped_sections as a
    # fake section name, so work on a shallow copy.
    sections = dict(sections)
    hidden_sv = sections.pop("schema_version", None)
    if sv is None and hidden_sv is not None:
        sv = hidden_sv
    if sv is not None and sv != 1:
        raise ValueError(f"unsupported bundle schema_version {sv!r} (supported: 1)")
    return (sv if isinstance(sv, int) else None), sections


def _should_apply_section(name: str, payload: dict) -> bool:
    """Decide whether an exported sub-config should be applied on import.

    Rule mirrors the tri-state inherit semantics: a section whose stored state
    equals 'unconfigured/inherit' is SKIPPED so the new host keeps inheriting
    the global default; an explicit override or explicit disable is applied.
    """
    if name == "upstream":
        return bool(payload.get("servers")) or bool(payload.get("health_check_enabled"))
    if name == "geo":
        return bool(payload.get("enabled")) and bool(payload.get("countries"))
    if name == "cloud_blocking":
        return bool(payload.get("blocked_providers")) or bool(payload.get("challenge_mode")) or bool(payload.get("cloud_disable_global"))
    if name in ("rate_limit", "bot_filter", "security_headers"):
        # enabled=true = override; enabled=false + disable_global=true = explicit disable
        return bool(payload.get("enabled")) or bool(payload.get("disable_global"))
    # fail2ban / challenge / uri_block: apply only when explicitly enabled
    return bool(payload.get("enabled"))


async def _build_export_bundle(c, host_id, sections: list[str] | None = None) -> dict:
    """Fetch one host's 11 section GETs and assemble a portable export bundle.

    Shared implementation behind ``npg_export_proxy_host`` (one host) and
    ``npg_bulk_export_proxy_hosts`` (bounded fan-out), so both produce the
    identical bundle shape, ``sections_failed`` list, and warning order.
    Section GETs run under ``_BULK_SECTION_CONCURRENCY`` so the bulk tool's
    two-level ceiling holds (16 host workers x 8 sections = 128 in flight).

    Returns ``{"bundle", "sections_failed", "section_errors"}``. Per-section
    failures never raise — they are recorded in ``sections_failed`` plus a
    bundle ``warning`` — while an unknown ``sections`` name raises
    ``ValueError`` before any HTTP call.
    """
    hid = _id_str(host_id)  # raw: goes into bundle["source_host_id"] metadata
    section_paths = _proxy_host_section_paths(_id_path(host_id))  # URLs encode
    if sections is not None:
        section_paths = _select_section_paths(section_paths, sections)

    async def _fetch(section: str, path: str):
        try:
            return section, await _api(c.get, path)
        except Exception as se:
            return section, {"__export_error__": str(se)}

    results = await _gather_bounded(
        _BULK_SECTION_CONCURRENCY,
        (_fetch(section, path) for section, path in section_paths.items()),
    )
    sections_out: dict = {}
    failed: list[str] = []
    section_errors: dict[str, str] = {}
    warnings: list[str] = []
    external_refs: dict = {}
    for section, payload in results:
        if not isinstance(payload, dict) or "__export_error__" in payload:
            failed.append(section)
            err = payload.get("__export_error__", "unknown error") if isinstance(payload, dict) else "unexpected payload"
            section_errors[section] = err
            warnings.append(f"section {section} not exported: {err}")
            continue
        cleaned: dict = {}
        for key, value in payload.items():
            if key in _EXPORT_STRIP_KEYS:
                continue
            if key in _EXTERNAL_REF_KEYS:
                if value:
                    external_refs[key] = _id_str(value)
                    warnings.append(
                        f"instance-scoped ref {key} moved to external_refs — import flags it, "
                        "never copies it blind; re-resolve on the target instance"
                    )
                continue
            cleaned[key] = value
        if section == "host" and cleaned.get("custom_locations"):
            warnings.append(
                "custom_locations is present but not applied by npg_import_proxy_host "
                "(no create-time parameter); re-add it manually after import"
            )
        sections_out[section] = cleaned
    bundle: dict = {
        "schema_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "source_host_id": hid,
        "sections": sections_out,
    }
    if external_refs:
        bundle["external_refs"] = external_refs
    if warnings:
        bundle["warnings"] = warnings
    return {"bundle": bundle, "sections_failed": failed, "section_errors": section_errors}


@mcp.tool(name="npg_export_proxy_host", description="EXPORT a proxy host's complete config as a portable bundle for npg_import_proxy_host (clone across hosts / disaster recovery). Composes the same 11 section GETs as npg_get_proxy_host_full, strips instance-scoped metadata (ids, timestamps), and moves cross-instance UUID refs (certificate_id etc.) to external_refs. REQUIRED: host_id. Read-only — never touches the source host. expand=true lifts the result cap.")
async def npg_export_proxy_host(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        res = await _build_export_bundle(c, host_id)
        return {"success": True, "data": res["bundle"], "sections_failed": res["sections_failed"]}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_import_proxy_host", description="IMPORT an npg_export_proxy_host bundle as a NEW proxy host (config clone / disaster recovery). REQUIRED: bundle (export result, its 'data' object, or bare sections), domain_names (new domains). apply=true creates the host + sub-configs; default apply=false = dry-run plan. skip_nginx=true (default) does NOT regenerate nginx — run npg_sync_proxy_hosts after. Inherit-state sections skipped; source host untouched.")
async def npg_import_proxy_host(bundle: dict, domain_names: list[str], apply: bool = False, skip_nginx: bool = True) -> dict:
    try:
        _validate_required("bundle", bundle)
        _validate_required("domain_names", domain_names)
        schema_version, sections = _extract_bundle_sections(bundle)
        host_sec = sections["host"]

        # 1. Build the create body from the exported host core fields.
        create_body: dict = {"domain_names": list(domain_names)}
        for api_field in _HOST_CREATE_BODY_FIELDS:
            if api_field in host_sec and host_sec[api_field] is not None:
                create_body[api_field] = host_sec[api_field]
        for req_field in ("forward_host", "forward_port"):
            if create_body.get(req_field) is None and host_sec.get(req_field) is not None:
                create_body[req_field] = host_sec[req_field]
        if "forward_host" not in create_body or "forward_port" not in create_body:
            raise ValueError(
                "bundle host section lacks forward_host/forward_port — add them to "
                "bundle['sections']['host'] before importing"
            )

        # 2. Plan per-host sub-config requests from exported section payloads.
        sub_requests: list[dict] = []
        skipped: list[str] = []
        for name, payload in sections.items():
            if name == "host" or name == "waf":
                continue
            if not isinstance(payload, dict):
                skipped.append(name)
                continue
            cleaned = {k: v for k, v in payload.items() if k not in _EXPORT_STRIP_KEYS and k not in _EXTERNAL_REF_KEYS}
            if not _should_apply_section(name, cleaned):
                skipped.append(name)
                continue
            if name == "geo":
                sub_requests.append({
                    "section": name, "method": "POST",
                    "path": "/api/v1/proxy-hosts/{new_host_id}/geo",
                    "body": {
                        "enabled": cleaned.get("enabled", True),
                        "mode": cleaned.get("mode", "blacklist"),
                        "countries": cleaned.get("countries", []),
                        "allowed_ips": cleaned.get("allowed_ips", []),
                        "allow_private_ips": cleaned.get("allow_private_ips", True),
                        "allow_search_bots": cleaned.get("allow_search_bots", True),
                        "challenge_mode": cleaned.get("challenge_mode", False),
                        "disable_global": cleaned.get("disable_global", False),
                    },
                })
            else:
                sub_path = {
                    "rate_limit": "rate-limit", "bot_filter": "bot-filter",
                    "security_headers": "security-headers", "upstream": "upstream",
                    "challenge": "challenge", "fail2ban": "fail2ban",
                    "uri_block": "uri-block", "cloud_blocking": "blocked-cloud-providers",
                }.get(name)
                if sub_path is None:
                    skipped.append(name)
                    continue
                sub_requests.append({
                    "section": name, "method": "PUT",
                    "path": f"/api/v1/proxy-hosts/{{new_host_id}}/{sub_path}",
                    "body": cleaned,
                })

        warnings = list(bundle.get("warnings") or [])
        ext_refs = bundle.get("external_refs") or {}
        if isinstance(sections.get("waf"), dict) and sections["waf"].get("exclusion_count"):
            warnings.append(
                "per-host WAF rule exclusions are not re-applied by import — "
                "re-disable the rules via npg_disable_waf_rule after import"
            )
        if ext_refs:
            warnings.append(
                f"external_refs {sorted(ext_refs)} are instance-scoped and were NOT applied — "
                "re-resolve them on the target instance (e.g. npg_bulk_apply_certificate)"
            )

        sync_step = {"method": "POST", "path": "/api/v1/proxy-hosts/sync"} if not skip_nginx else None

        if not apply:
            return {"success": True, "data": {
                "dry_run": True,
                "schema_version": schema_version,
                "create": {"method": "POST", "path": "/api/v1/proxy-hosts", "body": create_body},
                "sub_configs": sub_requests,
                "skipped_sections": skipped,
                "sync": sync_step,
                "warnings": warnings,
            }}

        # 3. Execute: create host, then apply sub-configs sequentially.
        c = _get_client()
        created = await _api(c.post, "/api/v1/proxy-hosts", create_body)
        new_id = created.get("id") if isinstance(created, dict) else None
        if not new_id:
            raise ValueError(f"host created but response carried no id: {str(created)[:200]}")
        results: list[dict] = []
        for req in sub_requests:
            path = req["path"].replace("{new_host_id}", _id_path(new_id))
            entry: dict = {"section": req["section"], "method": req["method"], "path": path}
            try:
                if req["method"] == "POST":
                    entry["result"] = await _api(c.post, path, req["body"])
                else:
                    entry["result"] = await _api(c.put, path, req["body"])
                entry["success"] = True
            except Exception as se:
                entry["success"] = False
                entry["error"] = str(se)
            results.append(entry)
        synced = False
        if not skip_nginx:
            await _api(c.post, "/api/v1/proxy-hosts/sync")
            synced = True
        return {"success": True, "data": {
            "dry_run": False,
            "schema_version": schema_version,
            "host_id": _id_str(new_id),
            "created": created,
            "sub_configs": results,
            "skipped_sections": skipped,
            "synced": synced,
            "warnings": warnings,
        }}
    except Exception as e:
        return _error_result(e)


# Columns accepted by npg_bulk_import_proxy_hosts beyond the required three.
# Keys are CSV column names; values are the kwargs of npg_create_proxy_host
# they map to (identity mapping kept explicit so renames are caught here).
_BULK_IMPORT_OPTIONAL_COLUMNS: dict[str, str] = {
    "forward_scheme": "forward_scheme",
    "ssl_enabled": "ssl_enabled",
    "ssl_forced": "ssl_forced",
    "ssl_http2": "ssl_http2",
    "ssl_http3": "ssl_http3",
    "ssl_cert_id": "ssl_cert_id",
    "cache_enabled": "cache_enabled",
    "cache_ttl": "cache_ttl",
    "block_exploits": "block_exploits",
    "waf_enabled": "waf_enabled",
    "waf_use_global": "waf_use_global",
    "waf_paranoia_level": "waf_paranoia_level",
    "waf_mode": "waf_mode",
    "client_max_body_size": "client_max_body_size",
    "advanced_config": "advanced_config",
    "access_list_id": "access_list_id",
    "auth_provider_id": "auth_provider_id",
    "proxy_type": "proxy_type",
    "enabled": "enabled",
}

_TRUTHY = frozenset({"true", "1", "yes", "on"})
_FALSY = frozenset({"false", "0", "no", "off"})


def _parse_csv_cell(name: str, value) -> Any:
    """Convert one CSV cell to the Python value npg_create_proxy_host expects.

    Empty/whitespace cells -> None (field omitted; global defaults inherit).
    Comma-separated cells (domain_names) -> list[str].
    true/false/1/0/yes/no/on/off (case-insensitive) -> bool for bool columns;
    anything else on a known-bool column raises ValueError so a typo like
    'ture' fails that row instead of being sent as a bogus string.
    """
    text = (value or "").strip()
    if not text:
        return None
    if name in ("domain_names",):
        items = [part.strip() for part in text.split(",") if part.strip()]
        if not items:
            return None
        return items
    if name in (
        "ssl_enabled", "ssl_forced", "ssl_http2", "ssl_http3", "cache_enabled",
        "block_exploits", "waf_enabled", "waf_use_global", "enabled",
    ):
        lowered = text.lower()
        if lowered in _TRUTHY:
            return True
        if lowered in _FALSY:
            return False
        raise ValueError(f"column {name}: expected true/false, got {value!r}")
    if name == "waf_paranoia_level":
        try:
            return int(text)
        except ValueError:
            raise ValueError(f"column {name}: expected an integer, got {value!r}") from None
    return value


def _parse_import_csv(csv_data: str) -> tuple[list[str], list[dict]]:
    """Parse bulk-import CSV into (header, rows-as-dicts).

    Raises ValueError with a clear message when the payload has no header or
    is missing any required column — before any API call is attempted.
    """
    reader = csv.DictReader(io.StringIO(csv_data))
    fieldnames = [fn.strip() for fn in (reader.fieldnames or [])]
    if not fieldnames:
        raise ValueError(
            "csv_data must be CSV with a header row containing at least "
            "domain_names, forward_host, forward_port"
        )
    missing = [
        col for col in ("domain_names", "forward_host", "forward_port")
        if col not in fieldnames
    ]
    if missing:
        raise ValueError(
            f"csv_data header is missing required column(s): {', '.join(missing)}"
        )
    rows: list[dict] = []
    # Normalize keys/values: strip whitespace around header names and cells.
    for raw in reader:
        row = {
            (k or "").strip(): v for k, v in raw.items() if k is not None
        }
        row.pop(None, None)  # extra unnamed cells from ragged lines
        rows.append(row)
    return fieldnames, rows


@mcp.tool(name="npg_bulk_import_proxy_hosts", description="BULK CREATE proxy hosts from CSV in ONE call. REQUIRED: csv_data - header: domain_names, forward_host, forward_port. Optional columns mirror npg_create_proxy_host (forward_scheme, ssl_*, cache_*, block_exploits, waf_*, client_max_body_size, advanced_config, access_list_id, auth_provider_id, proxy_type, enabled); other columns ignored. Multi-domain cells: quoted CSV. skip_nginx=true (default) skips nginx regen. Max 50 rows; bad rows fail individually.")
async def npg_bulk_import_proxy_hosts(csv_data: str, skip_nginx: bool = True) -> dict:
    try:
        _validate_required("csv_data", csv_data)
        _, rows = _parse_import_csv(csv_data)
        if len(rows) > _BULK_HOST_LIMIT:
            raise ValueError(
                f"csv_data exceeds the limit of {_BULK_HOST_LIMIT} hosts per bulk call "
                f"(got {len(rows)} data rows)"
            )
        results: list[dict] = []
        created_any = False
        # Kept deliberately SEQUENTIAL (not _gather_bounded): rows are not
        # independent — each create may trigger reconciliation on the NPG
        # side and callers expect row-ordered results; creates are also the
        # heaviest operations. Revisit only if a concrete workload proves
        # the sequential round-trip sum is a problem.
        for idx, row in enumerate(rows, start=1):
            entry: dict = {"row": idx}
            try:
                create_kwargs: dict = {}
                for column, kwarg in _BULK_IMPORT_OPTIONAL_COLUMNS.items():
                    if column in row and row.get(column) is not None:
                        parsed = _parse_csv_cell(column, row[column])
                        if parsed is not None:
                            create_kwargs[kwarg] = parsed
                domain_cell = _parse_csv_cell("domain_names", row.get("domain_names"))
                if not domain_cell:
                    raise ValueError("column domain_names is required (got: empty string)")
                assert isinstance(domain_cell, list)  # narrow Any for type checkers
                result = await npg_create_proxy_host(
                    domain_names=domain_cell,
                    forward_host=(row.get("forward_host") or "").strip(),
                    forward_port=int(str(row.get("forward_port") or "").strip()),
                    **create_kwargs,
                )
                # The create tool wraps the client return as
                # {"success": True, "data": <client payload>} — in dry-run
                # mode that inner payload is the would-be-request structure.
                payload = result.get("data") if isinstance(result, dict) else None
                if isinstance(payload, dict) and payload.get(client_mod.DRY_RUN_KEY):
                    entry["success"] = True
                    entry["result"] = {"dry_run": payload}
                elif isinstance(result, dict) and result.get("success"):
                    created_any = True
                    entry["success"] = True
                    entry["result"] = result.get("data")
                else:
                    entry["success"] = False
                    _entry_error(
                        entry,
                        RuntimeError(
                            str(
                                (result or {}).get("error", "unknown error")
                                if isinstance(result, dict)
                                else "unknown error"
                            )
                        ),
                    )
                    # npg_create_proxy_host already classified this failure —
                    # keep its status-aware hint rather than the generic
                    # RuntimeError fallback.
                    if isinstance(result, dict) and result.get("hint"):
                        entry["hint"] = result["hint"]
            except Exception as rexc:
                entry["success"] = False
                _entry_error(entry, rexc)
            results.append(entry)
        summary: dict = {
            "rows": len(results),
            "created": sum(1 for r in results if r.get("success")),
            "failed": sum(1 for r in results if not r.get("success")),
        }
        sync_result = None
        if created_any and not skip_nginx:
            c = _get_client()
            sync_result = await _api(c.post, "/api/v1/proxy-hosts/sync")
        return {"success": True, "summary": summary, "data": results,
                "sync": sync_result}
    except Exception as e:
        return _error_result(e)


# ── Certificates ──────────────────────────────────────────────────────

@mcp.tool(name="npg_list_certificates", description="LIST SSL/TLS certificates. Optional filters: search (domain substring), status (pending/issued/expired/error/renewing), provider (letsencrypt/selfsigned/custom), sort_by (domain/expires/created), sort_order (asc/desc). Paging (page/limit, per_page 1-100 default 20, metadata) and zero-arg behaviour: same as npg_list_redirect_hosts. expand=true lifts the result cap.")
async def npg_list_certificates(
    page: int | None = None,
    limit: int | None = None,
    search: str | None = None,
    status: Literal["pending", "issued", "expired", "error", "renewing"] | None = None,
    provider: Literal["letsencrypt", "selfsigned", "custom"] | None = None,
    sort_by: Literal["domain", "expires", "created"] | None = None,
    sort_order: Literal["asc", "desc"] | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(limit=limit, page=page)
        if search is not None and str(search).strip():
            params["search"] = str(search)
        if status is not None:
            params["status"] = str(status)
        if provider is not None:
            params["provider"] = str(provider)
        if sort_by is not None:
            params["sort_by"] = str(sort_by)
        if sort_order is not None:
            params["sort_order"] = str(sort_order)
        data = await _api(c.get, "/api/v1/certificates", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_certificate", description="Get a certificate by its ID. REQUIRED: cert_id. expand=true lifts the result cap.")
async def npg_get_certificate(cert_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("cert_id", cert_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/certificates/{_id_path(cert_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_certificate", description="Request a new certificate (ACME account email comes from system settings — set it via npg_update_system_settings(acme_email=...)). REQUIRED: domain_names=[\"sub.example.com\"]. Optional: provider (letsencrypt|selfsigned|custom, default letsencrypt), dns_provider_id, key_type (rsa2048|ec256|ec384). Only letsencrypt honours ec256/ec384 as ECDSA P-256/P-384 and keeps them on renew; other providers stay rsa2048. Omit it for the upstream default.")
async def npg_create_certificate(
    domain_names: list[str],
    provider: str = "letsencrypt",
    dns_provider_id: str | None = None,
    key_type: str | None = None,
) -> dict:
    try:
        _validate_required("domain_names", domain_names)
        c = _get_client()
        body = {
            "domain_names": domain_names,
            "provider": provider,
            "dns_provider_id": dns_provider_id,
        }
        if key_type is not None:
            body["key_type"] = key_type
        data = await _api(c.post, "/api/v1/certificates", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_certificate", description="Delete a certificate by its ID. REQUIRED: cert_id.")
async def npg_delete_certificate(cert_id: str | int) -> dict:
    try:
        _validate_id("cert_id", cert_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/certificates/{_id_path(cert_id)}")
        return _mutate_result(data, f"Certificate {_id_str(cert_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_renew_certificate", description="Renew a certificate by its ID. REQUIRED: cert_id.")
async def npg_renew_certificate(cert_id: str | int) -> dict:
    try:
        _validate_id("cert_id", cert_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/certificates/{_id_path(cert_id)}/renew")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_bulk_renew_certificates", description="RENEW multiple certificates in one call. REQUIRED: cert_ids (UUID list, max 20). Per-cert success:true/error+hint results, one-failure isolation and empty rejection: same as npg_bulk_apply_certificate; the 20-cert cap raises ValueError before any renewal. Watch ACME/Let's Encrypt rate limits.")
async def npg_bulk_renew_certificates(cert_ids: list[str | int]) -> dict:
    try:
        _validate_required("cert_ids", cert_ids)
        if len(cert_ids) > _BULK_CERT_LIMIT:
            raise ValueError(
                f"cert_ids exceeds the limit of {_BULK_CERT_LIMIT} certificates per bulk call "
                f"(got {len(cert_ids)})"
            )
        c = _get_client()

        # Per-cert worker with per-entry error isolation. Capped at
        # _BULK_RENEW_CONCURRENCY (4) — deliberately lower than the write
        # cap so a batch of ACME renewals respects Let's Encrypt rate
        # limits instead of fully parallelizing.
        async def _renew(cert_id) -> dict:
            entry: dict = {"cert_id": _id_str(cert_id)}
            try:
                _validate_id("cert_id", cert_id)
                data = await _api(c.post, f"/api/v1/certificates/{_id_path(cert_id)}/renew")
                entry["success"] = True
                entry["result"] = data
            except Exception as e:
                entry["success"] = False
                _entry_error(entry, e)
            return entry

        results = await _gather_bounded(_BULK_RENEW_CONCURRENCY,
                                        (_renew(cid) for cid in cert_ids))
        return {"success": True, "data": results}
    except Exception as e:
        return _error_result(e)


# ── Nginx ─────────────────────────────────────────────────────────────

@mcp.tool(name="npg_probe_upstream", description="PROBE only the proxy host's upstream connectivity (POST /test/proxy-host/{id}) — fast HEAD/dial, no SSL/cache/header findings. REQUIRED: host_id. Returns 200 with status ok|error even when unreachable (failure is DATA, not a tool error). Sends the host's first non-wildcard domain as Host/TLS SNI. A loopback forward_host (127.0.0.1, ::1, localhost) is dialled from inside nginx — the API container cannot answer for it. Full test: npg_test_proxy_host.")
async def npg_probe_upstream(host_id: str | int) -> dict:
    """Lightweight upstream-only connectivity probe (5s timeout)."""
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/test/proxy-host/{_id_path(host_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_bulk_probe_upstreams", description="PROBE upstream reachability across MANY hosts in one call (POST /test/proxy-host/{id}: HEAD, TLS verify off, 5s timeout; private IPs retried in nginx; Host/TLS SNI = first non-wildcard domain). REQUIRED: host_ids (max 50). status ok|error is DATA — unreachable is NOT success:false; only transport/404s reach hosts_failed. One bad host never aborts. Loopback forward_host dials in nginx: can read false-red. Single: npg_probe_upstream.")
async def npg_bulk_probe_upstreams(host_ids: list[str | int]) -> dict:
    """Probe many hosts' upstream reachability with bounded concurrency."""
    try:
        _validate_required("host_ids", host_ids)
        if len(host_ids) > _BULK_HOST_LIMIT:
            raise ValueError(
                f"host_ids exceeds the limit of {_BULK_HOST_LIMIT} hosts per bulk call "
                f"(got {len(host_ids)})"
            )
        c = _get_client()

        # Dedupe on the URL-encoded id in first-seen order — identical contract
        # to npg_bulk_get_proxy_host_full: the encoded form is what the probe
        # URL interpolates, the raw spelling is echoed back as host_id.
        seen: set[str] = set()
        ordered: list[tuple[str, str]] = []
        for host_id in host_ids:
            key = _id_path(host_id)
            if key not in seen:
                seen.add(key)
                ordered.append((key, _id_str(host_id)))

        async def _one(hid: str, display: str) -> dict:
            entry: dict = {"host_id": display, "success": True}
            try:
                data = await _api(c.post, f"/api/v1/test/proxy-host/{hid}")
                entry["data"] = data
                # status ok|error is DATA, not an envelope failure: an
                # unreachable backend answers 200 with status="error" and the
                # probe itself succeeded. Only transport/404 failures mark the
                # entry unsuccessful and reach hosts_failed. Stream hosts
                # answer with upstream + response_time_ms and no status_code —
                # passed through untouched.
                entry["status"] = data.get("status") if isinstance(data, dict) else None
            except Exception as he:
                entry["success"] = False
                _entry_error(entry, he)
            return entry

        # Bounded fan-out: each in-flight call is a 5s-ceiling network dial
        # (plus a possible private-IP retry inside nginx), so the cap is
        # _BULK_PROBE_CONCURRENCY rather than the write/section caps.
        results = await _gather_bounded(_BULK_PROBE_CONCURRENCY,
                                        (_one(h, disp) for h, disp in ordered))
        hosts_failed = sorted(entry["host_id"] for entry in results if not entry["success"])
        dead = sorted(entry["host_id"] for entry in results
                      if entry["success"] and entry.get("status") == "error")
        return {"success": True, "data": results,
                "hosts_failed": hosts_failed, "dead": dead}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_validate_nginx_config", description="VALIDATE the running nginx config via dry-run `nginx -t` — NO reload, no changes (POST /test/nginx-config). Read-only. Returns status=ok on valid, or success=false with the raw error output. Use npg_sync_proxy_hosts first if you just edited hosts.")
async def npg_validate_nginx_config() -> dict:
    """Dry-run validate nginx config — never reloads."""
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/test/nginx-config") or {}
        if isinstance(data, dict) and data.get(client_mod.DRY_RUN_KEY):
            return _mutate_result(data)
        return {"success": True, "data": {"valid": True, "status": data.get("status", "ok"), "message": data.get("message")}}
    except Exception as e:
        return {**_error_result(e), "data": {"valid": False}}


# ── Redirect Hosts ────────────────────────────────────────────────────

@mcp.tool(name="npg_list_redirect_hosts", description="LIST redirect hosts. Optional: page, limit (per_page, API clamps to 1-100, default 20), search (<=255 chars; matches source domains and the target as the list shows it — scheme://domain/path, auto shown as https; % _ \\ literal; control chars or oversize 400). Paginated responses include metadata. Zero-arg returns the full list. expand lifts the cap.")
async def npg_list_redirect_hosts(page: int | None = None, limit: int | None = None, search: str | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(limit=limit, page=page)
        if search is not None and str(search).strip():
            params["search"] = str(search)
        data = await _api(c.get, "/api/v1/redirect-hosts", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_redirect_host", description="Get a redirect host by its ID. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_redirect_host(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/redirect-hosts/{_id_path(host_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_redirect_host", description="CREATE a redirect host. REQUIRED: domain_names, forward_domain_name. Optional: forward_scheme (auto/http/https, default auto), forward_path (appended to target), preserve_path (default True), redirect_code (301/302/307/308, default 301), ssl_enabled, ssl_cert_id (uuid), ssl_force_https, enabled, block_exploits. 409 when a proxy or redirect host already answers to one of the domains (case-insensitive). Verify with npg_get_redirect_host.")
async def npg_create_redirect_host(
    domain_names: list[str],
    forward_domain_name: str,
    forward_scheme: str = "auto",
    preserve_path: bool = True,
    redirect_code: Literal[301, 302, 307, 308] = 301,
    forward_path: str | None = None,
    ssl_enabled: bool | None = None,
    ssl_cert_id: str | int | None = None,
    ssl_force_https: bool | None = None,
    enabled: bool | None = None,
    block_exploits: bool | None = None,
) -> dict:
    try:
        _validate_required("domain_names", domain_names)
        _validate_required("forward_domain_name", forward_domain_name)
        _reject_empty_optional_id("ssl_cert_id", ssl_cert_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "domain_names": "domain_names",
                "forward_domain_name": "forward_domain_name",
                "forward_scheme": "forward_scheme",
                "preserve_path": "preserve_path",
                "redirect_code": "redirect_code",
                "forward_path": "forward_path",
                "ssl_enabled": "ssl_enabled",
                "ssl_cert_id": "certificate_id",
                "ssl_force_https": "ssl_force_https",
                "enabled": "enabled",
                "block_exploits": "block_exploits",
            },
            id_fields={"ssl_cert_id"},
        )
        data = await _api(c.post, "/api/v1/redirect-hosts", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_redirect_host", description="UPDATE a redirect host (partial: omitted fields unchanged). REQUIRED: host_id. Fields: domain_names, forward_domain_name, forward_scheme, forward_path, preserve_path, redirect_code (301/302/307/308 only), ssl_enabled, ssl_cert_id (uuid; empty rejected — omit to keep), ssl_force_https, enabled, block_exploits. Verify with npg_get_redirect_host.")
async def npg_update_redirect_host(
    host_id: str | int,
    domain_names: list[str] | None = None,
    forward_domain_name: str | None = None,
    forward_scheme: str | None = None,
    preserve_path: bool | None = None,
    redirect_code: int | None = None,
    forward_path: str | None = None,
    ssl_enabled: bool | None = None,
    ssl_cert_id: str | int | None = None,
    ssl_force_https: bool | None = None,
    enabled: bool | None = None,
    block_exploits: bool | None = None,
) -> dict:
    try:
        _validate_id("host_id", host_id)
        _reject_empty_optional_id("ssl_cert_id", ssl_cert_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "domain_names": "domain_names",
                "forward_domain_name": "forward_domain_name",
                "forward_scheme": "forward_scheme",
                "preserve_path": "preserve_path",
                "redirect_code": "redirect_code",
                "forward_path": "forward_path",
                "ssl_enabled": "ssl_enabled",
                "ssl_cert_id": "certificate_id",
                "ssl_force_https": "ssl_force_https",
                "enabled": "enabled",
                "block_exploits": "block_exploits",
            },
            id_fields={"ssl_cert_id"},
        )
        data = await _api(c.put, f"/api/v1/redirect-hosts/{_id_path(host_id)}", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_redirect_host", description="Delete a redirect host by its ID. REQUIRED: host_id.")
async def npg_delete_redirect_host(host_id: str | int) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/redirect-hosts/{_id_path(host_id)}")
        return _mutate_result(data, f"Redirect host {_id_str(host_id)} deleted")
    except Exception as e:
        return _error_result(e)


# ── Security Features (per proxy host) ────────────────────────────────

@mcp.tool(name="npg_get_proxy_host_rate_limit", description="GET rate limit configuration for a proxy host. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_proxy_host_rate_limit(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/rate-limit")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_proxy_host_rate_limit", description="UPDATE rate limit for a proxy host (partial update). REQUIRED: host_id. Optional: enabled, requests_per_second, burst_size, zone_size, limit_by (ip/uri/ip_uri), limit_response, disable_global (omit=inherit, false=inherit, true=disable), whitelist_ips (omit=keep stored list), whitelist_hostnames (domain/DDNS names whose addresses count as whitelist_ips; omit=keep, []=clear — a domain name sent in whitelist_ips now 400s hostname_in_ip_field).")
async def npg_update_proxy_host_rate_limit(host_id: str | int, enabled: bool | None = None, requests_per_second: int | None = None, burst_size: int | None = None, zone_size: str | None = None, limit_by: str | None = None, limit_response: int | None = None, disable_global: bool | None = None, whitelist_ips: str | None = None, whitelist_hostnames: list[str] | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "requests_per_second": "requests_per_second",
                "burst_size": "burst_size",
                "zone_size": "zone_size",
                "limit_by": "limit_by",
                "limit_response": "limit_response",
                "disable_global": "disable_global",
                "whitelist_ips": "whitelist_ips",
                "whitelist_hostnames": "whitelist_hostnames",
            },
        )
        data = await _api(c.put, f"/api/v1/proxy-hosts/{_id_path(host_id)}/rate-limit", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_proxy_host_bot_filter", description="GET bot filter configuration for a proxy host. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_proxy_host_bot_filter(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/bot-filter")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_proxy_host_bot_filter", description="UPDATE bot filter for a proxy host (partial update). REQUIRED: host_id. Optional: enabled, block_bad_bots, block_ai_bots, allow_search_engines, block_suspicious_clients, challenge_suspicious, custom_blocked/allowed_agents (csv), disable_global (omit=inherit, false=inherit, true=disable). skip_reload=true saves without nginx regen for this host — batch changes then call npg_sync_proxy_hosts once.")
async def npg_update_proxy_host_bot_filter(host_id: str | int, enabled: bool | None = None, block_bad_bots: bool | None = None, block_ai_bots: bool | None = None, allow_search_engines: bool | None = None, block_suspicious_clients: bool | None = None, challenge_suspicious: bool | None = None, disable_global: bool | None = None, custom_blocked_agents: str | None = None, custom_allowed_agents: str | None = None, skip_reload: bool | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "block_bad_bots": "block_bad_bots",
                "block_ai_bots": "block_ai_bots",
                "allow_search_engines": "allow_search_engines",
                "block_suspicious_clients": "block_suspicious_clients",
                "challenge_suspicious": "challenge_suspicious",
                "disable_global": "disable_global",
                "custom_blocked_agents": "custom_blocked_agents",
                "custom_allowed_agents": "custom_allowed_agents",
            },
        )
        params = {"skip_reload": "true"} if skip_reload else None
        data = await _api(c.put, f"/api/v1/proxy-hosts/{_id_path(host_id)}/bot-filter", body, params=params)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_proxy_host_security_headers", description="GET security headers configuration for a proxy host. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_proxy_host_security_headers(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/security-headers")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

# Fields accepted by PUT /proxy-hosts/{id}/security-headers. The endpoint is a
# hybrid upsert: boolean fields are pointers (omitted = keep), but
# content_security_policy / permissions_policy / custom_headers are ALWAYS
# written, so omitting them CLEARS the stored value (verified against the live
# 2.72.0 API). The tool therefore GETs the current row and merges before PUT —
# otherwise updating one header would silently wipe an existing CSP.
_SECURITY_HEADERS_BODY_FIELDS: tuple[str, ...] = (
    "enabled",
    "hsts_enabled",
    "hsts_max_age",
    "hsts_include_subdomains",
    "hsts_preload",
    "x_frame_options",
    "x_content_type_options",
    "x_xss_protection",
    "referrer_policy",
    "content_security_policy",
    "permissions_policy",
    "custom_headers",
    "disable_global",
)

@mcp.tool(name="npg_update_proxy_host_security_headers", description="UPDATE security headers (partial: omitted fields keep their value). REQUIRED: host_id. Optional: enabled, hsts_*, x_frame_options (DENY/SAMEORIGIN), x_content_type_options, x_xss_protection, referrer_policy, content_security_policy, permissions_policy, disable_global (omit/false=inherit, true=disable). Merges the stored row (API clears CSP/permissions_policy if omitted). Applies at once, no sync; 409 nginx_reload_rejected = saved, nginx refused the config.")
async def npg_update_proxy_host_security_headers(host_id: str | int, enabled: bool | None = None, hsts_enabled: bool | None = None, hsts_max_age: int | None = None, hsts_include_subdomains: bool | None = None, hsts_preload: bool | None = None, x_frame_options: str | None = None, x_content_type_options: bool | None = None, x_xss_protection: bool | None = None, referrer_policy: str | None = None, content_security_policy: str | None = None, disable_global: bool | None = None, permissions_policy: str | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        path = f"/api/v1/proxy-hosts/{_id_path(host_id)}/security-headers"
        current = await _api(c.get, path)
        body: dict = {}
        if isinstance(current, dict):
            body = {k: current[k] for k in _SECURITY_HEADERS_BODY_FIELDS if k in current}
        body.update(
            _build_body(
                locals(),
                {
                    "enabled": "enabled",
                    "hsts_enabled": "hsts_enabled",
                    "hsts_max_age": "hsts_max_age",
                    "hsts_include_subdomains": "hsts_include_subdomains",
                    "hsts_preload": "hsts_preload",
                    "x_frame_options": "x_frame_options",
                    "x_content_type_options": "x_content_type_options",
                    "x_xss_protection": "x_xss_protection",
                    "referrer_policy": "referrer_policy",
                    "content_security_policy": "content_security_policy",
                    "permissions_policy": "permissions_policy",
                    "disable_global": "disable_global",
                },
            )
        )
        data = await _api(c.put, path, body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_apply_security_header_preset", description="APPLY a security header preset to a proxy host; every preset sets enabled=true. preset: moderate, relaxed, or strict. REQUIRED: host_id. Applies at once (an enabled host is regenerated+reloaded before the response — no npg_sync_proxy_hosts). 409 nginx_reload_rejected: change saved but nginx refused the config, details=its message.")
async def npg_apply_security_header_preset(host_id: str | int, preset: Literal["moderate", "relaxed", "strict"]) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_required("preset", preset)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/proxy-hosts/{_id_path(host_id)}/security-headers/preset/{preset}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_proxy_host_upstream", description="GET upstream/load balancing configuration for a proxy host. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_proxy_host_upstream(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/upstream")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

# Fields accepted by PUT /proxy-hosts/{id}/upstream. This endpoint is a
# FULL-REPLACE upsert: every column is overwritten, so omitting `servers`
# empties the pool and omitting the scalars restores round_robin/30/5/"/"/200/32
# (verified against the live 2.72.0 API). The tool GETs the stored upstream and
# re-sends it before PUT so omitted fields survive.
_UPSTREAM_BODY_FIELDS: tuple[str, ...] = (
    "name",
    "scheme",
    "servers",
    "load_balance",
    "health_check_enabled",
    "health_check_interval",
    "health_check_timeout",
    "health_check_path",
    "health_check_expected_status",
    "keepalive",
)

# Subset of a stored server entry the API accepts back on PUT. Read-only
# bookkeeping (is_healthy, created_at, ...) is dropped before re-sending.
_UPSTREAM_SERVER_FIELDS: tuple[str, ...] = (
    "address",
    "port",
    "weight",
    "max_fails",
    "fail_timeout",
    "is_backup",
    "is_down",
)

@mcp.tool(name="npg_update_proxy_host_upstream", description="UPDATE upstream/load-balancing for a proxy host (partial: tool GETs the row, merges and re-sends — endpoint is full-replace). REQUIRED: host_id. Optional: scheme (http/https), servers (FULL-list replace; [{address, port, weight, max_fails, fail_timeout, is_backup, is_down}]), load_balance, keepalive, name (^[A-Za-z0-9_]+$), health_check_* (stored only, no effect; deprecated 3.0.1, still accepted). Whitespace/quotes/; in a value → 400.")
async def npg_update_proxy_host_upstream(host_id: str | int, scheme: str | None = None, servers: list[dict] | None = None, load_balance: str | None = None, health_check_enabled: bool | None = None, health_check_path: str | None = None, health_check_interval: int | None = None, health_check_timeout: int | None = None, health_check_expected_status: int | None = None, keepalive: int | None = None, name: str | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        if name is not None and not re.fullmatch(r"[A-Za-z0-9_]+", name):
            raise ValueError("name must match ^[A-Za-z0-9_]+$ (nginx upstream block name)")
        c = _get_client()
        path = f"/api/v1/proxy-hosts/{_id_path(host_id)}/upstream"
        current = await _api(c.get, path)
        body: dict = {}
        if isinstance(current, dict):
            for field in _UPSTREAM_BODY_FIELDS:
                value = current.get(field)
                if value is None:
                    continue
                if field == "servers":
                    body["servers"] = [
                        {k: s[k] for k in _UPSTREAM_SERVER_FIELDS if k in s} for s in value
                    ]
                else:
                    body[field] = value
        body.update(
            _build_body(
                locals(),
                {
                    "name": "name",
                    "scheme": "scheme",
                    "servers": "servers",
                    "load_balance": "load_balance",
                    "health_check_enabled": "health_check_enabled",
                    "health_check_path": "health_check_path",
                    "health_check_interval": "health_check_interval",
                    "health_check_timeout": "health_check_timeout",
                    "health_check_expected_status": "health_check_expected_status",
                    "keepalive": "keepalive",
                },
            )
        )
        data = await _api(c.put, path, body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_proxy_host_uri_block", description="GET URI block configuration for a proxy host. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_proxy_host_uri_block(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/uri-block")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_proxy_host_uri_block", description="UPDATE URI block config (partial update). REQUIRED: host_id. Optional: enabled, rules (each {id, pattern, match_type exact|prefix|regex, description, enabled, exception_ips}), exception_ips (block-wide), allow_private_ips, exception_hostnames (domains counted as exception_ips; omit=keep, []=clear; a domain in exception_ips 400s), skip_reload. A rule's own exception_ips (<=100) let IPs through that rule only — distinct from block-wide exception_ips.")
async def npg_update_proxy_host_uri_block(host_id: str | int, enabled: bool | None = None, rules: list[dict] | None = None, exception_ips: list[str] | None = None, allow_private_ips: bool | None = None, skip_reload: bool | None = None, exception_hostnames: list[str] | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "rules": "rules",
                "exception_ips": "exception_ips",
                "allow_private_ips": "allow_private_ips",
                "exception_hostnames": "exception_hostnames",
            },
        )
        params = {"skip_reload": "true"} if skip_reload else None
        data = await _api(c.put, f"/api/v1/proxy-hosts/{_id_path(host_id)}/uri-block", body, params=params)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_confirm_proxy_host_dns", description="Re-allow a needs_review domain in a proxy host's exception lists (URI block, priority allow, rate-limit exceptions). REQUIRED: host_id, hostname, expected_addresses, expected_canonical_name — same shapes, re-lookup (<=3s) and 400/403/409 semantics as npg_confirm_trusted_dns.")
async def npg_confirm_proxy_host_dns(host_id: str | int, hostname: str, expected_addresses: list[str], expected_canonical_name: str) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_required("hostname", hostname)
        _validate_required("expected_canonical_name", expected_canonical_name)
        if not expected_addresses:
            raise ValueError("expected_addresses is required (list of observed addresses)")
        c = _get_client()
        body = {"hostname": hostname, "expected_addresses": expected_addresses, "expected_canonical_name": expected_canonical_name}
        data = await _api(c.post, f"/api/v1/proxy-hosts/{_id_path(host_id)}/dns-confirm", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Settings ──────────────────────────────────────────────────────────

@mcp.tool(name="npg_get_settings", description="GET the global nginx settings object (workers, gzip, SSL, proxy buffers, etc. — one flattened row). Update individual fields with npg_update_settings; presets via npg_get_settings_presets + npg_apply_settings_preset. expand=true lifts the result cap.")
async def npg_get_settings(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_settings", description="Update global NPG settings (nginx worker/gzip/SSL/proxy/buffer/DDoS etc.). Pass only fields to change in kwargs. worker_shutdown_timeout = seconds an old worker waits for its connections before exiting (0 = wait forever, max 86400). Unknown fields rejected unless strict=false. See npg_get_settings for current values.")
async def npg_update_settings(kwargs: dict | None = None, strict: bool = True) -> dict:
    _validate_kwargs("npg_update_settings", kwargs, strict)
    c = _get_client()
    try:
        data = await _api(c.put, "/api/v1/settings", kwargs or {})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_system_settings", description="GET system settings (GeoIP, ACME, notifications, retention, bot-filter defaults, WAF auto-ban, trusted IPs + hostnames, dns_entry_settings, UI, instance_name). NOTE: no server name / timezone / locale exist in this object; for the version, nginx_version and instance_name use npg_get_instance. Update with npg_update_system_settings. expand=true lifts the result cap.")
async def npg_get_system_settings(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/system-settings")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_instance", description="GET what this NPG reports about itself: version, nginx_version (absent when it cannot be read), instance_name (\"\" when unset; set it with npg_update_system_settings kwargs {instance_name}, <=32 chars). Needs a token but NO permission, so it still answers when other tools 403. NPG 2.69.0+. expand=true lifts the result cap.")
async def npg_get_instance(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/instance")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_system_settings", description="UPDATE system settings (GeoIP, ACME, notifications, retention, bot-filter defaults, WAF auto-ban, trusted IPs + global_trusted_hostnames (domains trusted like global_trusted_ips; omit=keep, []=clear; a domain in global_trusted_ips 400s), UI, dns_entry_settings, instance_name (<=32 chars, \"\"=none)). Partial: omitted keys keep stored values. Pass only changed fields in kwargs; unknown fields rejected unless strict=false.")
async def npg_update_system_settings(kwargs: dict | None = None, strict: bool = True) -> dict:
    _validate_kwargs("npg_update_system_settings", kwargs, strict)
    c = _get_client()
    try:
        data = await _api(c.put, "/api/v1/system-settings", kwargs or {})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_global_defaults_usage", description="GET how many proxy hosts each global security default reaches: total_hosts plus inherit/override/disable for waf, geo, bot_filter, rate_limit, cloud_providers, security_headers. Each feature's three numbers add up to total_hosts; every host counts whatever its type or enabled state. fail2ban is not included — a host without its own jail does not follow the global one. NPG 2.75.0+. expand lifts the cap.")
async def npg_get_global_defaults_usage(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/global-defaults/usage")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_confirm_trusted_dns", description="Re-allow a needs_review domain entry in the global trusted list (system-settings global_trusted_hostnames). REQUIRED: hostname, expected_addresses (observed IPs), expected_canonical_name (observed CNAME target; no CNAME = own target). Re-looks up (<=3s), publishes only if still matching. 400 not_in_list/not_in_review; 403 lacks write permission on another list using the domain; 409 lookup_unavailable/observation_changed/nginx_reload_rejected.")
async def npg_confirm_trusted_dns(hostname: str, expected_addresses: list[str], expected_canonical_name: str) -> dict:
    try:
        _validate_required("hostname", hostname)
        _validate_required("expected_canonical_name", expected_canonical_name)
        if not expected_addresses:
            raise ValueError("expected_addresses is required (list of observed addresses)")
        c = _get_client()
        body = {"hostname": hostname, "expected_addresses": expected_addresses, "expected_canonical_name": expected_canonical_name}
        data = await _api(c.post, "/api/v1/system-settings/trusted-dns-confirm", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_dashboard", description="Get dashboard data (summary of proxy hosts, certificates, etc.). Top client IPs come in two lists: top_ips (public only) and, NPG 2.69.3+, top_private_ips (loopback/Docker/private) — an empty top_ips on a LAN-heavy install is not \"no traffic\". expand=true lifts the result cap.")
async def npg_get_dashboard(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/dashboard")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_dashboard_health", description="GET a system health snapshot (nginx status/connections, DB, CPU/memory/disk). One sample — history via npg_get_dashboard_health_history, deep diagnostics via npg_get_health_detailed. expand=true lifts the result cap.")
async def npg_get_dashboard_health(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/dashboard/health")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_dashboard_geoip_stats", description="GET GeoIP statistics by country for the dashboard. Optional: hours (lookback window, API default 24). expand=true lifts the result cap.")
async def npg_get_dashboard_geoip_stats(hours: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if hours is not None:
            _validate_query_int("hours", hours)
            params["hours"] = hours
        data = await _api(c.get, "/api/v1/dashboard/geoip-stats", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_dashboard_attention", description="GET what needs attention now: proxy_down, down_hosts[] (reason backend_connect|backend_gateway), certificates expiring within 14 days or failed renewal, blocks (last hour vs usual), backup_failed, recorded {count, proxy_host_id, domain} = hosts whose WAF only logged for a week (needs waf:read + proxy:read). monitoring=false while the host monitor is off. Certificates/backup omitted without certificate:read / backup:read. expand lifts the cap.")
async def npg_get_dashboard_attention(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/dashboard/attention")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

# Statuses whose page an operator may replace (NPG 2.71.0+). The API rejects
# anything else with 400 "status must be one of 403, 502, 503, 504" — checking
# here turns that round-trip into a clear local error.
_ERROR_PAGE_STATUSES = frozenset({403, 502, 503, 504})


def _validate_error_page_status(status_code) -> None:
    """Validate the status whose error page is being read/written/deleted."""
    if isinstance(status_code, bool) or not isinstance(status_code, int):
        raise ValueError(f"status_code must be one of 403, 502, 503, 504 (got: {status_code!r})")
    if status_code not in _ERROR_PAGE_STATUSES:
        raise ValueError(f"status_code must be one of 403, 502, 503, 504 (got: {status_code!r})")


@mcp.tool(name="npg_get_error_pages", description="GET the replaceable error pages: statuses[] = which statuses may be replaced (403 = the block page, 502/503/504 = backend errors) and pages[] = the custom pages present, each {status_code, html, updated_at} — a status with no page serves NPG's built-in one. The 503 page doubles as a maintenance fallback. Write with npg_set_error_page, revert with npg_reset_error_page. expand=true lifts the result cap (up to 4 x 256 KB of HTML).")
async def npg_get_error_pages(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/error-pages")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_set_error_page", description="SET one custom error page, replacing NPG's built-in page for that status. REQUIRED: status_code (403, 502, 503 or 504 - anything else is rejected) and html (non-blank, <=256 KB, valid UTF-8, no NUL). Applies to every proxy host AND the default server: regenerates configs and RELOADS nginx on each, then returns the full page list. The 503 page is also the maintenance fallback. Revert with npg_reset_error_page.")
async def npg_set_error_page(status_code: int, html: str) -> dict:
    try:
        _validate_error_page_status(status_code)
        _validate_required("html", html)
        c = _get_client()
        data = await _api(c.put, f"/api/v1/settings/error-pages/{status_code}", {"html": html})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_reset_error_page", description="DELETE one custom error page and fall back to NPG's built-in page for that status. REQUIRED: status_code (403, 502, 503 or 504). Regenerates configs and RELOADS nginx on every host + the default server. Answers with a confirmation message, not the page list — re-read with npg_get_error_pages. Set a page with npg_set_error_page.")
async def npg_reset_error_page(status_code: int) -> dict:
    try:
        _validate_error_page_status(status_code)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/settings/error-pages/{status_code}")
        return _mutate_result(data, f"Error page for status {status_code} reset to the built-in page")
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_get_maintenance_page", description="GET the shared maintenance page: page {html, updated_at} = the operator's page, null while the built-in one is used; builtin = the built-in HTML (a starting point). A host in maintenance serves its own page, else this one, else the custom 503 error page (npg_set_error_page), else the builtin; nginx re-reads per request. Write with npg_set_maintenance_page, revert with npg_reset_maintenance_page. expand=true lifts the result cap (2 x 256 KB).")
async def npg_get_maintenance_page(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/maintenance-page")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_set_maintenance_page", description="SET the shared maintenance page served by every host in maintenance that has no page of its own and no custom 503 error page. REQUIRED: html (non-blank, <=256 KB, valid UTF-8, no NUL; scripts never run). Same rules as a custom error page; nginx reads it per request, so NO reload happens. Returns the page + builtin. Per-host pages: npg_update_proxy_host_maintenance. Revert with npg_reset_maintenance_page.")
async def npg_set_maintenance_page(html: str) -> dict:
    try:
        _validate_required("html", html)
        c = _get_client()
        data = await _api(c.put, "/api/v1/settings/maintenance-page", {"html": html})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_reset_maintenance_page", description="DELETE the shared maintenance page. Hosts in maintenance without their own page then fall back to the custom 503 error page (if set), else NPG's built-in one. No reload — nginx reads the page per request. Answers with a confirmation message, not the page list — re-read with npg_get_maintenance_page. Hosts that have a page of their own are unaffected; clear one with npg_update_proxy_host_maintenance(host_id, html=\"\").")
async def npg_reset_maintenance_page() -> dict:
    try:
        c = _get_client()
        data = await _api(c.delete, "/api/v1/settings/maintenance-page")
        return _mutate_result(data, "Shared maintenance page reset to the built-in page")
    except Exception as e:
        return _error_result(e)


# ── Access Lists ──────────────────────────────────────────────────────

@mcp.tool(name="npg_list_access_lists", description="LIST access lists (authentication/restriction lists). Each row carries items[] (IP/hostname rules) and auth_users[] ({id, username} — the password hash is never returned). Paging (page/limit, per_page 1-100 default 20, metadata) and zero-arg behaviour: same as npg_list_redirect_hosts. expand=true lifts the result cap.")
async def npg_list_access_lists(page: int | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(limit=limit, page=page)
        data = await _api(c.get, "/api/v1/access-lists", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_access_list", description="Get an access list by its ID. REQUIRED: list_id. Response carries items[] (IP/hostname rules) and auth_users[] ({id, username} — the password hash is never returned). expand=true lifts the result cap.")
async def npg_get_access_list(list_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("list_id", list_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/access-lists/{_id_path(list_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_access_list", description="CREATE an access list (IP rules + optional basic-auth accounts). REQUIRED: name. Optional: satisfy_any (default true = any rule/account admits; false = all must match), pass_auth (forward Authorization to the backend), description, items (dicts: directive=allow|deny, kind=address|hostname|legacy, address; no kind = IP/CIDR/all), auth_users (dicts {username, password}; username 1-64, no ':'/space/#, unique; password >=8 chars, required for a new account).")
async def npg_create_access_list(name: str, satisfy_any: bool | None = None, pass_auth: bool | None = None, description: str | None = None, items: list | None = None, auth_users: list | None = None) -> dict:
    try:
        _validate_required("name", name)
        c = _get_client()
        # Non-standard: pre-seeded required field + optional if-not-None — kept as-is (not _build_body).
        body: dict = {"name": name}
        if satisfy_any is not None: body["satisfy_any"] = satisfy_any
        if pass_auth is not None: body["pass_auth"] = pass_auth
        if description is not None: body["description"] = description
        if items is not None: body["items"] = items
        if auth_users is not None: body["auth_users"] = auth_users
        data = await _api(c.post, "/api/v1/access-lists", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_access_list", description="UPDATE an access list (partial: omitted fields kept). REQUIRED: list_id. Optional: name, satisfy_any, pass_auth (forward the Authorization header to the backend), description, items, auth_users (dicts {username, password}). auth_users REPLACES the whole account set: [] clears it (htpasswd file removed), an account sent without a password keeps its hash. 409 when a host using the list has a ForwardAuth auth provider and accounts were sent.")
async def npg_update_access_list(list_id: str | int, name: str | None = None, satisfy_any: bool | None = None, pass_auth: bool | None = None, description: str | None = None, items: list | None = None, auth_users: list | None = None) -> dict:
    try:
        _validate_id("list_id", list_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "name": "name",
                "satisfy_any": "satisfy_any",
                "pass_auth": "pass_auth",
                "description": "description",
                "items": "items",
                "auth_users": "auth_users",
            },
        )
        data = await _api(c.put, f"/api/v1/access-lists/{_id_path(list_id)}", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_access_list", description="Delete an access list by its ID. REQUIRED: list_id.")
async def npg_delete_access_list(list_id: str | int) -> dict:
    try:
        _validate_id("list_id", list_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/access-lists/{_id_path(list_id)}")
        return _mutate_result(data, f"Access list {_id_str(list_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_confirm_access_list_dns", description="Re-allow a domain entry that waits for review (needs_review) in an access list. REQUIRED: list_id, hostname, expected_addresses, expected_canonical_name — same shapes as npg_confirm_trusted_dns. 200 returns DNSEntryStatus; 400 not_in_list/not_in_review; 409 lookup_unavailable/observation_changed (with observed)/nginx_reload_rejected.")
async def npg_confirm_access_list_dns(list_id: str | int, hostname: str, expected_addresses: list[str], expected_canonical_name: str) -> dict:
    try:
        _validate_id("list_id", list_id)
        _validate_required("hostname", hostname)
        _validate_required("expected_canonical_name", expected_canonical_name)
        if not expected_addresses:
            raise ValueError("expected_addresses is required (list of observed addresses)")
        c = _get_client()
        body = {"hostname": hostname, "expected_addresses": expected_addresses, "expected_canonical_name": expected_canonical_name}
        data = await _api(c.post, f"/api/v1/access-lists/{_id_path(list_id)}/dns-confirm", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Domain Entries (DDNS) ─────────────────────────────────────────────

@mcp.tool(name="npg_get_dns_entries", description="GET the domain (DDNS) entry overview: effective domain-entry settings, env switches (env_disabled/env_interval_seconds), total_names, apply state, and per-domain entries (status, addresses, review_reason, uses). A use is listed only where the caller may read its list; others are counted in hidden_uses. 500 on read failure. expand=true lifts the result cap.")
async def npg_get_dns_entries(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/dns-entries")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_apply_dns_entries", description="Force-apply the domain (DDNS) entries to nginx NOW (writes include files, runs nginx -t + reload immediately, ignoring the retry schedule). No params. 200 returns DNSApplyResponse (outcome: accepted/unconfirmed/signalled/skipped/blocked/failed/not_up, with detail/blocking_file); 409 code=nginx_reload_rejected. Publishes or removes nothing — it applies what the DB already says.")
async def npg_apply_dns_entries() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/dns-entries/apply", {})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── DNS Providers ─────────────────────────────────────────────────────

@mcp.tool(name="npg_list_dns_providers", description="LIST DNS providers configured for DNS-01 challenges. Optional: page (upstream paginated, default 1). Use npg_create_dns_provider to add one; credentials are never echoed back. expand=true lifts the result cap.")
async def npg_list_dns_providers(page: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(page=page)
        data = await _api(c.get, "/api/v1/dns-providers", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_dns_provider", description="Get a DNS provider by its ID. REQUIRED: provider_id. expand=true lifts the result cap.")
async def npg_get_dns_provider(provider_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("provider_id", provider_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/dns-providers/{_id_path(provider_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_dns_provider", description="Create a DNS provider for DNS-01. REQUIRED: name, provider_type (cloudflare/route53/duckdns/dynu/infomaniak/ionos/manual/ovh). credentials: cloudflare {api_token}; ionos {api_key_prefix, api_key}; route53 {access_key_id, secret_access_key} or omit (AWS chain); infomaniak {username, password} (no colon); ovh {application_key, application_secret, consumer_key, endpoint?} ovh-eu|ovh-ca|ovh-us. Optional: is_default. DDNS: cloudflare/duckdns/dynu/infomaniak.")
async def npg_create_dns_provider(name: str, provider_type: str, credentials: dict | None = None, kwargs: dict | None = None, strict: bool = True) -> dict:
    try:
        _validate_required("name", name)
        _validate_required("provider_type", provider_type)
        _validate_kwargs("npg_create_dns_provider", kwargs, strict)
        c = _get_client()
        body: dict[str, Any] = {"name": name, "provider_type": provider_type}
        if credentials:
            body["credentials"] = credentials
        if kwargs:
            body.update(kwargs)
        data = await _api(c.post, "/api/v1/dns-providers", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_dns_provider", description="Update a DNS provider. Pass only fields to change in kwargs: name, credentials, is_default. route53 credentials may be {use_default_credentials: true} instead of an access key pair (AWS SDK default chain, no keys). REQUIRED: provider_id. strict kwargs validation: see npg_update_settings.")
async def npg_update_dns_provider(provider_id: str | int, kwargs: dict | None = None, strict: bool = True) -> dict:
    try:
        _validate_id("provider_id", provider_id)
        _validate_kwargs("npg_update_dns_provider", kwargs, strict)
        c = _get_client()
        data = await _api(c.put, f"/api/v1/dns-providers/{_id_path(provider_id)}", kwargs or {})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_dns_provider", description="Delete a DNS provider by its ID. REQUIRED: provider_id.")
async def npg_delete_dns_provider(provider_id: str | int) -> dict:
    try:
        _validate_id("provider_id", provider_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/dns-providers/{_id_path(provider_id)}")
        return _mutate_result(data, f"DNS provider {_id_str(provider_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_test_dns_provider", description="Test DNS provider credentials. Two modes. STORED: provider_id=<uuid> alone (body {id}) tests that provider's saved credentials. UNSAVED: REQUIRED name, provider_type (cloudflare|route53|duckdns|dynu|infomaniak|ionos|manual|ovh), credentials (cloudflare {api_token}; ionos {api_key_prefix, api_key}; route53 {access_key_id, secret_access_key}; infomaniak {username, password}; ovh {application_key, application_secret, consumer_key}).")
async def npg_test_dns_provider(name: str | None = None, provider_type: str | None = None, credentials: dict | None = None, is_default: bool | None = None, provider_id: str | None = None) -> dict:
    try:
        # Stored-provider mode: {"id": <uuid>} alone tests the credentials
        # already saved for that provider (upstream body is oneOf
        # [CreateDNSProvider, {id}]). Every other param is pointless there,
        # and mixing the two shapes is a caller mistake — reject it locally
        # instead of letting the API pick a branch.
        if provider_id is not None:
            _validate_id("provider_id", provider_id)
            if any(v is not None for v in (name, provider_type, credentials, is_default)):
                raise ValueError(
                    "provider_id tests a STORED provider and cannot be "
                    "combined with name, provider_type, credentials or is_default"
                )
            c = _get_client()
            data = await _api(
                c.post, "/api/v1/dns-providers/test", {"id": _id_str(provider_id)}
            )
            return {"success": True, "data": data}
        _validate_required("name", name)
        _validate_required("provider_type", provider_type)
        _validate_required("credentials", credentials)
        c = _get_client()
        body: dict = {"name": name, "provider_type": provider_type, "credentials": credentials}
        if is_default is not None:
            body["is_default"] = is_default
        data = await _api(c.post, "/api/v1/dns-providers/test", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Cloud Providers ───────────────────────────────────────────────────

@mcp.tool(name="npg_list_cloud_providers", description="LIST cloud providers (IP-range DB entries). Default compact=true returns id/slug/name/region/enabled/ip_range_count plus description clipped to 160 chars — the catalogue is ~700KB. compact=false returns complete objects (full ip_ranges, untruncated description) byte-for-byte as before. Optional limit/offset = MCP-side slice. One provider in full: npg_get_cloud_provider; region view: npg_list_cloud_providers_by_region. expand=true lifts the result cap.")
async def npg_list_cloud_providers(limit: int | None = None, offset: int | None = None, compact: bool = True, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, offset)
        data = await _api(c.get, "/api/v1/cloud-providers")
        if compact:
            data = _compact_cloud_provider_list(data)
        return _sliced_result(data, limit, offset, unit="providers")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_cloud_provider", description="GET one cloud provider (IP-range DB entry) by its slug. List slugs with npg_list_cloud_providers; region view with npg_list_cloud_providers_by_region. expand=true lifts the result cap.")
async def npg_get_cloud_provider(slug: str, expand: bool = False) -> dict:
    try:
        _validate_id("slug", slug)
        c = _get_client()
        # slug is free text (not a UUID) — percent-encode so '/', ' ', or '#'
        # inside it can never change which endpoint the request hits.
        data = await _api(c.get, f"/api/v1/cloud-providers/{_id_path(slug)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_cloud_provider", description="Create a cloud provider (IP-range database entry). Required: name, slug, ip_ranges (list of CIDR). Optional: region (us/eu/cn/kr/other), description, ip_ranges_url (kwargs extras rejected unless strict=false).")
async def npg_create_cloud_provider(name: str, slug: str, ip_ranges: list[str], region: str | None = None, description: str | None = None, kwargs: dict | None = None, strict: bool = True) -> dict:
    try:
        _validate_required("name", name)
        _validate_id("slug", slug)
        _validate_required("ip_ranges", ip_ranges)
        _validate_kwargs("npg_create_cloud_provider", kwargs, strict)
        c = _get_client()
        body = {"name": name, "slug": slug, "ip_ranges": ip_ranges}
        if region:
            body["region"] = region
        if description:
            body["description"] = description
        if kwargs:
            body.update(kwargs)
        data = await _api(c.post, "/api/v1/cloud-providers", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_cloud_provider", description="UPDATE a cloud provider (partial: only the kwargs keys you pass are sent) by slug. REQUIRED: slug. kwargs fields: name, description, ip_ranges, ip_ranges_url, enabled. region and slug are create-only and cannot be changed. strict kwargs validation: see npg_update_settings.")
async def npg_update_cloud_provider(slug: str, kwargs: dict | None = None, strict: bool = True) -> dict:
    try:
        _validate_id("slug", slug)
        _validate_kwargs("npg_update_cloud_provider", kwargs, strict)
        c = _get_client()
        data = await _api(c.put, f"/api/v1/cloud-providers/{_id_path(slug)}", kwargs or {})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_cloud_provider", description="PERMANENTLY delete a cloud provider (IP-range DB entry) by its slug — no confirmation. List slugs with npg_list_cloud_providers. NOTE: deleting a provider other than the built-in catalogue entries removes its ranges from cloud blocking.")
async def npg_delete_cloud_provider(slug: str) -> dict:
    try:
        _validate_id("slug", slug)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/cloud-providers/{_id_path(slug)}")
        return _mutate_result(data, f"Cloud provider {slug} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_proxy_host_cloud_blocking", description="GET per-host cloud provider blocking configuration. Returns blocked_providers, challenge_mode, allow_search_bots, cloud_disable_global. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_proxy_host_cloud_blocking(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/blocked-cloud-providers")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_proxy_host_cloud_blocking", description="UPDATE per-host cloud blocking (endpoint full-replaces; tool merges current + provided, so omitted fields left as-is). REQUIRED: host_id. Optional: blocked_providers (slugs), challenge_mode, allow_search_bots, cloud_disable_global (omit=inherit, false=inherit, true=disable). skip_reload=true saves without nginx regen for this host — batch changes then call npg_sync_proxy_hosts once.")
async def npg_update_proxy_host_cloud_blocking(host_id: str | int, blocked_providers: list[str] | None = None, challenge_mode: bool | None = None, allow_search_bots: bool | None = None, cloud_disable_global: bool | None = None, skip_reload: bool | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        # Read-modify-write: upstream SetBlockedProviders full-replaces all 4 fields.
        current = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/blocked-cloud-providers") or {}
        body = {
            "blocked_providers": blocked_providers if blocked_providers is not None else (current.get("blocked_providers") or []),
            "challenge_mode": challenge_mode if challenge_mode is not None else bool(current.get("challenge_mode", False)),
            "allow_search_bots": allow_search_bots if allow_search_bots is not None else bool(current.get("allow_search_bots", False)),
            "cloud_disable_global": cloud_disable_global if cloud_disable_global is not None else bool(current.get("cloud_disable_global", False)),
        }
        params = {"skip_reload": "true"} if skip_reload else None
        data = await _api(c.put, f"/api/v1/proxy-hosts/{_id_path(host_id)}/blocked-cloud-providers", body, params=params)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── GeoIP ─────────────────────────────────────────────────────────────

@mcp.tool(name="npg_get_geoip_status", description="GET GeoIP database status (enabled, active/inactive/updating/error, country_db/asn_db presence, last_updated). After npg_update_geoip, poll this until it leaves 'updating'. expand=true lifts the result cap.")
async def npg_get_geoip_status(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/system-settings/geoip/status")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_geoip", description="TRIGGER a GeoIP database update now (country/ASN DBs). Track the run with npg_get_geoip_status and npg_get_geoip_history.")
async def npg_update_geoip() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/system-settings/geoip/update")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_list_countries", description="List available country codes for GeoIP blocking. expand=true lifts the result cap.")
async def npg_list_countries(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/geo/countries")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_proxy_host_geo", description="GET geo restriction configuration for a proxy host. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_proxy_host_geo(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/geo")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_proxy_host_geo", description="CREATE geo restriction for a host. REQUIRED: host_id, countries (ISO). Optional: mode (whitelist|blacklist), allowed_ips, allowed_hostnames ([]=clear; a domain in allowed_ips 400s), challenge_mode, disable_global (true=disable, false=inherit), allow_private_ips (local nets only: 10/8,172.16/12,192.168/16,100.64/10,127/8,169.254/16,fc00::/7,::1,fe80::/10; unknown-country IPs blocked in whitelist), allow_search_bots, skip_reload (npg_sync_proxy_hosts).")
async def npg_create_proxy_host_geo(host_id: str | int, countries: list[str], mode: Literal["whitelist", "blacklist"] = "blacklist", enabled: bool = True, allowed_ips: list[str] | None = None, challenge_mode: bool = False, disable_global: bool = False, allow_private_ips: bool = True, allow_search_bots: bool = True, skip_reload: bool | None = None, allowed_hostnames: list[str] | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_required("countries", countries)
        c = _get_client()
        # Non-standard: pre-seeded defaults dict (create semantics) + conditional — kept as-is (not _build_body).
        body: dict = {"mode": mode, "countries": countries, "enabled": enabled, "challenge_mode": challenge_mode, "disable_global": disable_global, "allow_private_ips": allow_private_ips, "allow_search_bots": allow_search_bots}
        if allowed_ips is not None: body["allowed_ips"] = allowed_ips
        if allowed_hostnames is not None: body["allowed_hostnames"] = allowed_hostnames
        params = {"skip_reload": "true"} if skip_reload else None
        data = await _api(c.post, f"/api/v1/proxy-hosts/{_id_path(host_id)}/geo", body, params=params)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_proxy_host_geo", description="UPDATE geo restriction for a host. REQUIRED: host_id. Optional: enabled, mode (whitelist|blacklist), countries (ISO), allowed_ips, allowed_hostnames ([]=clear; a domain in allowed_ips 400s), challenge_mode, allow_private_ips (local only: 10/8,172.16/12,192.168/16,100.64/10,127/8,169.254/16,fc00::/7,::1,fe80::/10; unknown-country IPs blocked in whitelist), allow_search_bots, disable_global (false=inherit, true=disable). Re-allow: npg_confirm_proxy_host_dns.")
async def npg_update_proxy_host_geo(host_id: str | int, enabled: bool | None = None, mode: Literal["whitelist", "blacklist"] | None = None, countries: list[str] | None = None, allowed_ips: list[str] | None = None, challenge_mode: bool | None = None, disable_global: bool | None = None, allow_private_ips: bool | None = None, allow_search_bots: bool | None = None, allowed_hostnames: list[str] | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "mode": "mode",
                "countries": "countries",
                "allowed_ips": "allowed_ips",
                "challenge_mode": "challenge_mode",
                "disable_global": "disable_global",
                "allow_private_ips": "allow_private_ips",
                "allow_search_bots": "allow_search_bots",
                "allowed_hostnames": "allowed_hostnames",
            },
        )
        data = await _api(c.put, f"/api/v1/proxy-hosts/{_id_path(host_id)}/geo", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_proxy_host_geo", description="DELETE a proxy host's geo restriction, back to inherit. REQUIRED: host_id. Needs proxy:write only — NPG 2.75.1 fixed #434, so a proxy:write-only API token is enough (2.75.0 erroneously also demanded proxy:delete). skip_reload=true deletes without nginx regen for this host — batch changes then call npg_sync_proxy_hosts once.")
async def npg_delete_proxy_host_geo(host_id: str | int, skip_reload: bool | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        params = {"skip_reload": "true"} if skip_reload else None
        data = await _api(c.delete, f"/api/v1/proxy-hosts/{_id_path(host_id)}/geo", params=params)
        return _mutate_result(data, f"Geo restriction for host {_id_str(host_id)} deleted")
    except Exception as e:
        return _error_result(e)


# ── Fail2ban (per proxy host) ─────────────────────────────────────────

@mcp.tool(name="npg_get_proxy_host_fail2ban", description="GET fail2ban config for a proxy host: enabled, max_retries, find_time, ban_time, fail_codes, action, use_global (true=jail follows the global max_retries/find_time/ban_time). A host with no stored row returns synthesized defaults (fail_codes \"403\", action block, use_global true, id \"\") — not persisted. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_proxy_host_fail2ban(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/fail2ban")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_proxy_host_fail2ban", description="UPDATE fail2ban config (partial). Body: enabled, use_global (true=take max_retries/find_time/ban_time from the global jail; omit=keep stored; fail_codes/action stay the host's own), max_retries, find_time (sec), ban_time (sec, 0=permanent, negative 400, omit=keep stored — 3600 on first write), fail_codes (e.g. \"403\" — 401 is a normal auth step, counting it bans real clients), action (block|log|notify; invalid values/codes 400). REQUIRED: host_id.")
async def npg_update_proxy_host_fail2ban(host_id: str | int, enabled: bool | None = None, max_retries: int | None = None, find_time: int | None = None, ban_time: int | None = None, fail_codes: str | None = None, action: Literal["block", "log", "notify"] | None = None, use_global: bool | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "max_retries": "max_retries",
                "find_time": "find_time",
                "ban_time": "ban_time",
                "fail_codes": "fail_codes",
                "action": "action",
                "use_global": "use_global",
            },
        )
        data = await _api(c.put, f"/api/v1/proxy-hosts/{_id_path(host_id)}/fail2ban", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Maintenance mode (per proxy host) ─────────────────────────────────

@mcp.tool(name="npg_get_proxy_host_maintenance", description="GET a proxy host's maintenance mode: enabled, html (the host's own page; empty = the shared or built-in page) and updated_at (absent = never set). While enabled nginx answers every request with 503 + Retry-After 3600 and that page instead of the backend; ACME HTTP-01 and the global trusted IPs/domains still pass. Switch it with npg_update_proxy_host_maintenance. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_proxy_host_maintenance(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/maintenance")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_proxy_host_maintenance", description="UPDATE a proxy host's maintenance mode (partial — only provided fields change). enabled=true serves 503 + the maintenance page instead of the backend, applied at once (config regen + reload); html = the host's own page (<=256 KB, scripts never run; \"\" = fall back to the shared page). A TCP/UDP stream host answers 400; 409 nginx_reload_rejected = saved but not applied. REQUIRED: host_id.")
async def npg_update_proxy_host_maintenance(host_id: str | int, enabled: bool | None = None, html: str | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        body = _build_body(locals(), {"enabled": "enabled", "html": "html"})
        data = await _api(c.put, f"/api/v1/proxy-hosts/{_id_path(host_id)}/maintenance", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Challenge/CAPTCHA (per proxy host) ────────────────────────────────

@mcp.tool(name="npg_get_proxy_host_challenge", description="GET CAPTCHA/challenge configuration for a proxy host. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_proxy_host_challenge(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/proxy-hosts/{_id_path(host_id)}/challenge")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_proxy_host_challenge", description="UPDATE CAPTCHA/challenge config for a proxy host (partial — only provided fields change; omitted left as-is). REQUIRED: host_id. Optional: enabled, challenge_type (recaptcha_v2|recaptcha_v3|hcaptcha|turnstile), site_key, secret_key (required for verification — without it every verify is 503), token_validity (sec), min_score (recaptcha_v3), apply_to (bot_filter|geo_restriction|both), page_title + page_message (now rendered, NPG 2.79.0+), theme (light|dark).")
async def npg_update_proxy_host_challenge(
    host_id: str | int,
    enabled: bool | None = None,
    challenge_type: str | None = None,
    site_key: str | None = None,
    secret_key: str | None = None,
    token_validity: int | None = None,
    min_score: float | None = None,
    apply_to: str | None = None,
    page_title: str | None = None,
    page_message: str | None = None,
    theme: str | None = None,
) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "challenge_type": "challenge_type",
                "site_key": "site_key",
                "secret_key": "secret_key",
                "token_validity": "token_validity",
                "min_score": "min_score",
                "apply_to": "apply_to",
                "page_title": "page_title",
                "page_message": "page_message",
                "theme": "theme",
            },
        )
        data = await _api(c.put, f"/api/v1/proxy-hosts/{_id_path(host_id)}/challenge", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_proxy_host_challenge", description="DELETE a proxy host's CAPTCHA/challenge row, back to inherit. REQUIRED: host_id. Needs proxy:write only — NPG 2.75.1 fixed #434, so a proxy:write-only API token is enough (2.75.0 erroneously also demanded proxy:delete).")
async def npg_delete_proxy_host_challenge(host_id: str | int) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/proxy-hosts/{_id_path(host_id)}/challenge")
        return _mutate_result(data, f"Challenge configuration for host {_id_str(host_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_verify_challenge", description="VERIFY a CAPTCHA response, return a bypass token. Public (no auth). REQUIRED: token (CAPTCHA provider response, e.g. Turnstile/reCAPTCHA). Optional: proxy_host_id (UUID of the host that showed the challenge — selects its CAPTCHA keys; omit = global), challenge_reason (bot_filter|geo_restriction, logged). Rejected CAPTCHA = success:false + data.error. 400 = no token; 404 = proxy_host_id not found; 503 = challenge disabled/unconfigured.")
async def npg_verify_challenge(
    token: str,
    proxy_host_id: str | int | None = None,
    challenge_reason: str | None = None,
) -> dict:
    try:
        _validate_required("token", token)
        if proxy_host_id is not None:
            _validate_id("proxy_host_id", proxy_host_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "token": "token",
                "proxy_host_id": "proxy_host_id",
                "challenge_reason": "challenge_reason",
            },
            id_fields={"proxy_host_id"},
        )
        data = await _api(c.post, "/api/v1/challenge/verify", body)
        if isinstance(data, dict) and data.get("success") is False:
            return {
                "success": False,
                "error": data.get("error") or "CAPTCHA verification failed",
                "data": data,
            }
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Security (banned IPs, etc.) ───────────────────────────────────────

@mcp.tool(name="npg_list_banned_ips", description="LIST banned IP addresses. Optional: ban_type (all|auto|manual|waf|fail2ban|rate_limit|bot; auto|manual = how made, rest = reason; else 400), filter (global=unattached hosts, host=host-scoped), proxy_host_id (UUID), search (<=45 chars, only 0-9 A-F a-f . : /, case-insensitive address/CIDR substring, combines with filters; totals cover the searched list; else 400). Paging as npg_list_redirect_hosts (per_page 1-100, default 20). expand lifts the cap.")
async def npg_list_banned_ips(
    ban_type: Literal["all", "auto", "manual", "waf", "fail2ban", "rate_limit", "bot"]
    | None = None,
    filter: Literal["global", "host"] | None = None,
    proxy_host_id: str | None = None,
    search: str | None = None,
    page: int | None = None,
    limit: int | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(limit=limit, page=page)
        if filter is not None:
            params["filter"] = str(filter)
        if ban_type is not None:
            params["type"] = str(ban_type)
        if proxy_host_id is not None and str(proxy_host_id).strip():
            params["proxy_host_id"] = str(proxy_host_id)
        if search is not None and str(search).strip():
            params["search"] = str(search)
        data = await _api(c.get, "/api/v1/banned-ips", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_ban_ip", description="Ban an IP address. REQUIRED: ip_address. Optional: reason, ban_time (seconds, 0=permanent — default 3600), proxy_host_id — scope the ban to one proxy host; omit for a global ban. After banning, verify with npg_list_banned_ips (its proxy_host_id filter shows the scope); release with npg_unban_ip (by ID) or npg_unban_ip_by_address.")
async def npg_ban_ip(
    ip_address: str,
    reason: str = "Manual ban via API",
    ban_time: int = 3600,
    proxy_host_id: str | None = None,
) -> dict:
    """Ban an IP address. Optional: reason, ban_time (seconds, 0=permanent), proxy_host_id (host-scoped ban)."""
    try:
        _validate_required("ip_address", ip_address)
        c = _get_client()
        body: dict = {"ip_address": ip_address, "reason": reason, "ban_time": ban_time}
        # Omit the key entirely for a global ban — an empty string is NOT
        # "global" to the API, it fails the UUID parse on proxy_host_id.
        if proxy_host_id is not None and str(proxy_host_id).strip():
            body["proxy_host_id"] = _id_str(proxy_host_id).strip()
        data = await _api(c.post, "/api/v1/banned-ips", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_unban_ip", description="REMOVE a ban. REQUIRED: ip_id (the ban row's ID from npg_list_banned_ips — not the IP string). To shorten instead of lifting, use npg_update_ban_duration.")
async def npg_unban_ip(ip_id: str | int) -> dict:
    try:
        _validate_id("ip_id", ip_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/banned-ips/{_id_path(ip_id)}")
        return _mutate_result(data, f"IP ban {_id_str(ip_id)} removed")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_unban_ip_by_address", description="Unban an IP address without needing its ban record ID. REQUIRED: ip (the IP address string, e.g. '1.2.3.4').")
async def npg_unban_ip_by_address(ip: str) -> dict:
    try:
        _validate_required("ip", ip)
        c = _get_client()
        data = await _api(c.delete, "/api/v1/banned-ips", params={"ip": ip})
        return _mutate_result(data, f"IP {ip} unbanned")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_ban_duration", description="RE-DATE an existing ban: change how long it still runs. REQUIRED: ban_id (UUID), ban_time (seconds from NOW — counts from now, not from when the ban started; 0 = permanent ban). Does not regenerate nginx configs. Verify with npg_list_banned_ips.")
async def npg_update_ban_duration(ban_id: str | int, ban_time: int) -> dict:
    """Re-date an existing ban. ban_time is seconds from now; 0 makes it permanent."""
    try:
        _validate_id("ban_id", ban_id)
        c = _get_client()
        data = await _api(c.put, f"/api/v1/banned-ips/{_id_path(ban_id)}/duration", {"ban_time": ban_time})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_bots_known", description="GET the known bot user-agent signatures (good and bad) the bot filter matches against — reference when reading a bot-filter config or npg_get_logs bot entries. expand=true lifts the result cap.")
async def npg_get_bots_known(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/bots/known")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_security_headers_presets", description="LIST the built-in security header presets (moderate/relaxed/strict) — exactly these names are accepted by npg_apply_security_header_preset. expand=true lifts the result cap.")
async def npg_get_security_headers_presets(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/security-headers/presets")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Exploit Rules ─────────────────────────────────────────────────────

@mcp.tool(name="npg_list_exploit_rules", description="LIST the exploit block rules, grouped by category (block_exploits rule catalog). Optional: limit/offset — MCP-side slice of each category's rules list (upstream ignores paging). Zero-arg returns all. Create/modify with npg_create_exploit_rule / npg_update_exploit_rule; per-host exclusions via npg_get_exploit_rules_for_host. expand=true lifts the result cap.")
async def npg_list_exploit_rules(limit: int | None = None, offset: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, offset)
        data = await _api(c.get, "/api/v1/exploit-rules")
        return _sliced_result(data, limit, offset, unit="rules", key="rules")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_exploit_rule", description="Get an exploit rule by its ID. REQUIRED: rule_id. expand=true lifts the result cap.")
async def npg_get_exploit_rule(rule_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("rule_id", rule_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/exploit-rules/{_id_path(rule_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_exploit_rule", description="Create an exploit block rule. REQUIRED: category (sql_injection/xss/rfi/path_traversal/scanner/http_method/custom), name (max 100 chars), pattern, pattern_type (query_string/request_uri/user_agent/request_method — strictly enforced). severity: info|warning|critical (default warning). Optional: description; unknown kwargs rejected unless strict=false.")
async def npg_create_exploit_rule(category: str, name: str, pattern: str, pattern_type: str, severity: str | None = None, description: str | None = None, kwargs: dict | None = None, strict: bool = True) -> dict:
    try:
        _validate_required("category", category)
        _validate_required("name", name)
        _validate_required("pattern", pattern)
        _validate_required("pattern_type", pattern_type)
        _validate_kwargs("npg_create_exploit_rule", kwargs, strict)
        c = _get_client()
        body = {"category": category, "name": name, "pattern": pattern, "pattern_type": pattern_type}
        if severity:
            body["severity"] = severity
        if description:
            body["description"] = description
        if kwargs:
            body.update(kwargs)
        data = await _api(c.post, "/api/v1/exploit-rules", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_exploit_rule", description="Update an exploit rule. Pass only fields to change in kwargs: name (max 100 chars), pattern (validated), pattern_type (query_string/request_uri/user_agent/request_method — strictly enforced), description, severity (info|warning|critical — legacy low/medium/high now return HTTP 400, upstream v2.51.0), enabled. strict kwargs validation: see npg_update_settings. REQUIRED: rule_id.")
async def npg_update_exploit_rule(rule_id: str | int, kwargs: dict | None = None, strict: bool = True) -> dict:
    try:
        _validate_id("rule_id", rule_id)
        _validate_kwargs("npg_update_exploit_rule", kwargs, strict)
        c = _get_client()
        data = await _api(c.put, f"/api/v1/exploit-rules/{_id_path(rule_id)}", kwargs or {})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_exploit_rule", description="Delete an exploit rule by its ID. REQUIRED: rule_id.")
async def npg_delete_exploit_rule(rule_id: str | int) -> dict:
    try:
        _validate_id("rule_id", rule_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/exploit-rules/{_id_path(rule_id)}")
        return _mutate_result(data, f"Exploit rule {_id_str(rule_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_toggle_exploit_rule", description="Toggle an exploit rule's enabled status. REQUIRED: rule_id.")
async def npg_toggle_exploit_rule(rule_id: str | int) -> dict:
    try:
        _validate_id("rule_id", rule_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/exploit-rules/{_id_path(rule_id)}/toggle")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── WAF ───────────────────────────────────────────────────────────────

@mcp.tool(name="npg_list_waf_rules", description="LIST WAF (OWASP CRS) rules. Optional: proxy_host_id (UUID — return only that host's rules instead of the full 500+ rule set); limit/offset — MCP-side slice of the rules list in EACH category object (categories preserved; paging applied MCP-side — upstream ignores paging query params; combine with proxy_host_id for a bounded per-host view). Zero-arg returns all rules. control=true marks steering rules that never match. expand lifts the cap.")
async def npg_list_waf_rules(proxy_host_id: str | None = None, limit: int | None = None, offset: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, offset)
        params: dict = {}
        if proxy_host_id is not None and str(proxy_host_id).strip():
            params["proxy_host_id"] = str(proxy_host_id)
        data = await _api(c.get, "/api/v1/waf/rules", params=params or None)
        return _sliced_result(data, limit, offset, unit="rules", key="rules")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_waf_hosts", description="GET the WAF config for every proxy host (per-host effective view). One host deep-dive via npg_get_waf_host_config; rules via npg_list_waf_rules. expand=true lifts the result cap.")
async def npg_get_waf_hosts(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/waf/hosts")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_waf_host_config", description="GET a proxy host's WAF config. REQUIRED: host_id. NOTE: returns the EFFECTIVE (resolved) config — global values are merged in; for the host's STORED per-host WAF values use npg_get_proxy_host, for the level use npg_get_protection_overview. Verify rule state here after npg_disable_waf_rule / npg_add_waf_host_exclusions. expand=true lifts the result cap.")
async def npg_get_waf_host_config(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/waf/hosts/{_id_path(host_id)}/config")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_disable_waf_rule", description="Disable a WAF rule for one proxy host, optionally scoped. REQUIRED: host_id, rule_id from npg_list_waf_rules. Optional scope_type=host|uri|param + scope_value (uri = path prefix starting /, param = request argument name) skips the rule only in that scope; reason/rule_category/rule_description are stored on the exclusion. Omit scope for a host-wide disable. Verify with npg_get_waf_host_config.")
async def npg_disable_waf_rule(
    host_id: str | int,
    rule_id: str | int,
    scope_type: str | None = None,
    scope_value: str | None = None,
    reason: str | None = None,
    rule_category: str | None = None,
    rule_description: str | None = None,
) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_id("rule_id", rule_id)
        stype, svalue = _normalize_waf_exclusion_scope(scope_type, scope_value)
        body: dict = {}
        if stype is not None:
            body["scope_type"] = stype
        if svalue is not None:
            body["scope_value"] = svalue
        for key, val in (
            ("reason", reason),
            ("rule_category", rule_category),
            ("rule_description", rule_description),
        ):
            if val is not None and str(val).strip():
                body[key] = val
        c = _get_client()
        data = await _api(c.post, f"/api/v1/waf/hosts/{_id_path(host_id)}/rules/{_id_path(rule_id)}/disable", body or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_enable_waf_rule", description="RE-ENABLE a per-host WAF rule disabled with npg_disable_waf_rule (DELETE /waf/hosts/{host_id}/rules/{rule_id}/disable). REQUIRED: host_id, rule_id from npg_list_waf_rules. Optional scope_type=host|uri|param + scope_value remove ONLY that exclusion; omit them to remove every exclusion of the rule. Enabling a never-disabled rule returns upstream HTTP 500 — check npg_get_waf_host_config first.")
async def npg_enable_waf_rule(
    host_id: str | int,
    rule_id: str | int,
    scope_type: str | None = None,
    scope_value: str | None = None,
) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_id("rule_id", rule_id)
        stype, svalue = _normalize_waf_exclusion_scope(scope_type, scope_value)
        params: dict = {}
        if stype is not None:
            params["scope_type"] = stype
        if svalue is not None:
            params["scope_value"] = svalue
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/waf/hosts/{_id_path(host_id)}/rules/{_id_path(rule_id)}/disable", params=params or None)
        return _mutate_result(data, f"WAF rule {_id_str(rule_id)} re-enabled for host {_id_str(host_id)}")
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_add_waf_host_exclusions", description="EXCLUDE several WAF rules of ONE host in ONE scope, one nginx reload (bulk npg_disable_waf_rule). REQUIRED: host_id, rule_ids (1-50 ints from npg_list_waf_rules). Optional scope_type=host|uri|param (default host) + scope_value (uri = path prefix starting /, param = argument name), reason (single line). 201 {added[]}; 400 bad scope; 409 stored but nginx refused; 422 nginx_refused = nothing stored. Check npg_get_waf_host_config.")
async def npg_add_waf_host_exclusions(
    host_id: str | int,
    rule_ids: list[int],
    scope_type: str | None = None,
    scope_value: str | None = None,
    reason: str | None = None,
) -> dict:
    try:
        _validate_id("host_id", host_id)
        if not isinstance(rule_ids, list) or not rule_ids:
            raise ValueError("rule_ids must name 1 to 50 WAF rule ids (integers)")
        if len(rule_ids) > 50:
            raise ValueError(
                f"rule_ids must name 1 to 50 rules (got {len(rule_ids)})"
            )
        ids: list[int] = []
        for rid in rule_ids:
            if isinstance(rid, bool):
                raise ValueError(f"rule_ids must be integers (got: {rid!r})")
            if isinstance(rid, str) and rid.strip().isdigit():
                rid = int(rid.strip())
            if not isinstance(rid, int):
                raise ValueError(f"rule_ids must be integers (got: {rid!r})")
            ids.append(rid)
        stype, svalue = _normalize_waf_exclusion_scope(scope_type, scope_value)
        body: dict = {"rule_ids": ids}
        if stype is not None:
            body["scope_type"] = stype
        if svalue is not None:
            body["scope_value"] = svalue
        if reason is not None and str(reason).strip():
            body["reason"] = str(reason).strip()
        c = _get_client()
        data = await _api(
            c.post,
            f"/api/v1/waf/hosts/{_id_path(host_id)}/exclusions",
            body,
        )
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_get_exceptions", description="GET every allow/exception list in one reading: items[] {kind=trusted|priority|country|access_list|rate_limit|paths|waf_rule|exploit_rule|exploit_paths|bot|sign_in|blocklist, value, is_name, host_id, host, hosts, ref_id, ref_name, rule_id, scope_type, scope_value, reason, by, at, unused}, trusted_skip_waf, hidden{}. unused=host_off|feature_off|no_host|ignored says why a row does nothing. Needs waf:read. expand lifts the cap.")
async def npg_get_exceptions(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/exceptions")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_get_waf_observations", description="GET what each host's WAF met in the last 7 days, keyed by proxy host id: hosts{<id>: {would_block, matched, last_seen}}. For a host whose WAF only logs, would_block counts the requests blocking WOULD have stopped; matched = requests at least one rule matched. Cached 5 min upstream. Needs waf:read. Per-host detail with the offending requests: npg_get_waf_host_observation. expand=true lifts the cap.")
async def npg_get_waf_observations(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/waf/observations")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_get_waf_host_observation", description="GET what ONE host's log-only WAF would have blocked: would_block, matched, last_seen, since, fail2ban, one_address, auto_ban {addresses, from_home} (needs settings:read), groups[] {rules[], attack_type, path, requests, clients, verdict normal|unsure|attack, reasons[], allowed, offer {rule_ids, scope_type, scope_value}}. groups+one_address need logs:read. REQUIRED: host_id. Use offer with npg_add_waf_host_exclusions. expand lifts cap.")
async def npg_get_waf_host_observation(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/waf/hosts/{_id_path(host_id)}/observation")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Logs ──────────────────────────────────────────────────────────────

@mcp.tool(name="npg_get_logs", description="GET logs. log_type=access|error|modsec|stream; sort_by any enum column (timestamp needs as_of); sort_order asc|desc; limit<=200/offset, cursor=default sort. block_reason='blocked'(any)|none|waf|bot_filter|rate_limit|geo_block|exploit_block|banned_ip|uri_block|cloud_provider_*|access_denied|filter_subscription; other filters: see schema. Unknown enum is REJECTED (API drops it → UNFILTERED). expand lifts cap. 3.0.1+: a WAF block row has waf + rule_id.")
async def npg_get_logs(
    host: str | None = None,
    status: int | None = None,
    method: str | None = None,
    status_classes: list[str] | None = None,
    exclude_status_codes: list[int] | None = None,
    exclude_status_classes: list[str] | None = None,
    limit: int | None = None,
    offset: int | None = None,
    cursor: str | None = None,
    log_type: Literal["access", "error", "modsec", "stream"] | None = None,
    hosts: list[str] | None = None,
    client_ip: str | None = None,
    client_ips: list[str] | None = None,
    uri: str | None = None,
    uris: list[str] | None = None,
    user_agent: str | None = None,
    user_agents: list[str] | None = None,
    status_codes: list[int] | None = None,
    severity: str | None = None,
    rule_id: str | None = None,
    proxy_host_id: str | None = None,
    geo_country_code: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    search: str | None = None,
    min_size: int | None = None,
    max_size: int | None = None,
    min_request_time: int | None = None,
    upstream_addr: str | None = None,
    upstream_status: str | None = None,
    block_reason: str | None = None,
    bot_category: str | None = None,
    exploit_rule: str | None = None,
    exclude_ips: list[str] | None = None,
    exclude_user_agents: list[str] | None = None,
    exclude_uris: list[str] | None = None,
    exclude_hosts: list[str] | None = None,
    exclude_countries: list[str] | None = None,
    sort_by: str | None = None,
    sort_order: Literal["asc", "desc"] | None = None,
    as_of: str | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        # cursor = keyset paging: when present it replaces offset/page entirely
        # (upstream honors it only for the default created_at sort; the
        # sort_by=timestamp order pages by offset and ignores it — pin that
        # page stream with as_of, the value page 1 returns in data.as_of).
        params = _list_params_per_page(limit=limit, offset=None if cursor else offset)
        if cursor is not None and str(cursor).strip():
            params["cursor"] = str(cursor)
        params.update(
            _log_filter_params(
                log_type=log_type,
                host=host,
                hosts=hosts,
                client_ip=client_ip,
                client_ips=client_ips,
                uri=uri,
                uris=uris,
                user_agent=user_agent,
                user_agents=user_agents,
                status=status,
                method=method,
                status_classes=status_classes,
                status_codes=status_codes,
                exclude_status_codes=exclude_status_codes,
                exclude_status_classes=exclude_status_classes,
                severity=severity,
                rule_id=rule_id,
                proxy_host_id=proxy_host_id,
                geo_country_code=geo_country_code,
                start_time=start_time,
                end_time=end_time,
                search=search,
                min_size=min_size,
                max_size=max_size,
                min_request_time=min_request_time,
                upstream_addr=upstream_addr,
                upstream_status=upstream_status,
                block_reason=block_reason,
                bot_category=bot_category,
                exploit_rule=exploit_rule,
                exclude_ips=exclude_ips,
                exclude_user_agents=exclude_user_agents,
                exclude_uris=exclude_uris,
                exclude_hosts=exclude_hosts,
                exclude_countries=exclude_countries,
            )
        )
        if sort_by is not None and str(sort_by).strip():
            _validate_enum("sort_by", sort_by, _SORT_BY)
            params["sort_by"] = str(sort_by)
        if sort_order is not None:
            _validate_enum("sort_order", sort_order, _SORT_ORDERS)
            params["sort_order"] = sort_order
        if as_of is not None and str(as_of).strip():
            params["as_of"] = str(as_of)
        data = await _api(c.get, "/api/v1/logs", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_log_detail", description="GET the columns the log list leaves out for ONE row — request_protocol, http_referer, geo_city, geo_asn, rule_severity, attack_type, server_port (NPG 2.70.0+). REQUIRED: id (uuid) and created_at, both copied verbatim from a npg_get_logs row; created_at locates the row chunk, so a reformatted timestamp returns 404. Returns only the extra columns — merge with the list row yourself. Read-only. expand lifts cap.")
async def npg_get_log_detail(id: str | int, created_at: str, expand: bool = False) -> dict:
    try:
        _validate_id("id", id)
        _validate_required("created_at", created_at)
        c = _get_client()
        # created_at is the row's created_at exactly as GET /logs returned it:
        # the handler parses it as RFC3339Nano and uses it to pick the chunk, so
        # a reformatted or rounded timestamp misses the row (404 Log not found).
        data = await _api(
            c.get,
            f"/api/v1/logs/{_id_path(id)}",
            params={"created_at": created_at},
        )
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_log_settings", description="GET log settings: retention_days, cleanup_retention_days (GET only), max_logs_per_type, auto_cleanup_enabled. Since NPG 2.75.0 retention_days is STORED BUT UNUSED — nothing deletes by it. The deletion cut-off is cleanup_retention_days, the Maintenance access_log_retention_days (set via npg_update_system_settings). Update the rest with npg_update_log_settings. expand lifts the cap.")
async def npg_get_log_settings(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/logs/settings")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_log_settings", description="Update log settings via kwargs: retention_days, max_logs_per_type, auto_cleanup_enabled. WARNING (2.75.0+): retention_days no longer drives deletion — it is stored but unused; set the real cut-off with npg_update_system_settings(access_log_retention_days=…). Strict kwargs validation: see npg_update_settings.")
async def npg_update_log_settings(kwargs: dict | None = None, strict: bool = True) -> dict:
    _validate_kwargs("npg_update_log_settings", kwargs, strict)
    c = _get_client()
    try:
        data = await _api(c.put, "/api/v1/logs/settings", kwargs or {})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

# ── Access-log collection rules per host (NPG 2.69.0+, #347) ───────────

@mcp.tool(name="npg_list_log_rules", description="LIST every proxy host (http and stream) with its access-log collection rules: proxy_host_id, domain_names, proxy_type (http|stream), enabled, skip_all, skip_statuses, skip_methods, skip_paths, updated_at (absent when the host has no rules). Stream hosts match skip_all/skip_statuses only. NPG 2.69.0+. Lines NPG blocked are always stored and fail2ban counts every line. One host: npg_get_log_rules; change: npg_update_log_rules. expand lifts cap.")
async def npg_list_log_rules(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/log-rules")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_log_rules", description="GET one proxy host's access-log collection rules by host_id (UUID): skip_all, skip_statuses, skip_methods, skip_paths, plus domain_names, proxy_type (http|stream), enabled and updated_at (absent when no rules). Stream hosts (v2.72.x+) match skip_all/skip_statuses only. 404 = no such host. NPG 2.69.0+. Change with npg_update_log_rules; every host with npg_list_log_rules. expand lifts cap.")
async def npg_get_log_rules(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/log-rules/{_id_path(host_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_log_rules", description="REPLACE a host's access-log collection rules — full replace: an omitted list skips nothing. REQUIRED: host_id. Optional: skip_all (store no line of the host), skip_statuses (codes like 207 or classes like 3xx), skip_methods (upper case, e.g. PROPFIND), skip_paths (prefixes like /remote.php/dav/, <=256 bytes each). Each list <=50 entries; rules that skip nothing remove the host's rules. NPG 2.69.0+; token needs '*'. Applies at once (no sync needed).")
async def npg_update_log_rules(host_id: str | int, skip_all: bool | None = None, skip_statuses: list[str] | None = None, skip_methods: list[str] | None = None, skip_paths: list[str] | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        body = {
            "skip_all": bool(skip_all),
            "skip_statuses": skip_statuses or [],
            "skip_methods": skip_methods or [],
            "skip_paths": skip_paths or [],
        }
        data = await _api(c.put, f"/api/v1/log-rules/{_id_path(host_id)}", body)
        return _mutate_result(data)
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_log_stats", description="GET log stats — the ONLY trustworthy count (npg_get_logs.total saturates). log_type access|error|modsec|stream; filters are npg_get_logs' full set, incl. severity, rule_id, proxy_host_id, upstream_addr/status (honoured here since NPG 2.75.0) and start/end (default last 24h). access stats skip the internal requests the list hides: /health, /nginx_status, /.well-known/*, empty/localhost host. total_logs + top_*; expand lifts cap.")
async def npg_get_log_stats(
    log_type: Literal["access", "error", "modsec", "stream"] | None = None,
    host: str | None = None,
    hosts: list[str] | None = None,
    client_ip: str | None = None,
    client_ips: list[str] | None = None,
    uri: str | None = None,
    uris: list[str] | None = None,
    user_agent: str | None = None,
    user_agents: list[str] | None = None,
    status: int | None = None,
    method: str | None = None,
    status_classes: list[str] | None = None,
    status_codes: list[int] | None = None,
    exclude_status_codes: list[int] | None = None,
    exclude_status_classes: list[str] | None = None,
    geo_country_code: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    search: str | None = None,
    min_size: int | None = None,
    max_size: int | None = None,
    min_request_time: int | None = None,
    block_reason: str | None = None,
    bot_category: str | None = None,
    exploit_rule: str | None = None,
    exclude_ips: list[str] | None = None,
    exclude_user_agents: list[str] | None = None,
    exclude_uris: list[str] | None = None,
    exclude_hosts: list[str] | None = None,
    exclude_countries: list[str] | None = None,
    proxy_host_id: str | None = None,
    rule_id: str | None = None,
    severity: str | None = None,
    upstream_addr: str | None = None,
    upstream_status: str | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        # Filters come from the same builder npg_get_logs uses, so the two tools
        # cannot drift on the filters this endpoint honours.
        params = _log_filter_params(
            log_type=log_type,
            host=host,
            hosts=hosts,
            client_ip=client_ip,
            client_ips=client_ips,
            uri=uri,
            uris=uris,
            user_agent=user_agent,
            user_agents=user_agents,
            status=status,
            method=method,
            status_classes=status_classes,
            status_codes=status_codes,
            exclude_status_codes=exclude_status_codes,
            exclude_status_classes=exclude_status_classes,
            severity=severity,
            rule_id=rule_id,
            proxy_host_id=proxy_host_id,
            geo_country_code=geo_country_code,
            start_time=start_time,
            end_time=end_time,
            search=search,
            min_size=min_size,
            max_size=max_size,
            min_request_time=min_request_time,
            upstream_addr=upstream_addr,
            upstream_status=upstream_status,
            block_reason=block_reason,
            bot_category=bot_category,
            exploit_rule=exploit_rule,
            exclude_ips=exclude_ips,
            exclude_user_agents=exclude_user_agents,
            exclude_uris=exclude_uris,
            exclude_hosts=exclude_hosts,
            exclude_countries=exclude_countries,
        )
        data = await _api(c.get, "/api/v1/logs/stats", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_list_audit_logs", description="LIST audit log entries. The API reads only limit (default 50, max 100) and offset; alternatively pass page (1-based) and this tool converts it to offset=(page-1)*limit — pass only one of the two. Other filters: action, resource_type, search, user_id (UUID), start_time, end_time (RFC3339, passed verbatim). REQUIRED: none. expand=true lifts the result cap.")
async def npg_list_audit_logs(
    page: int | None = None,
    limit: int | None = None,
    action: str | None = None,
    resource_type: str | None = None,
    offset: int | None = None,
    search: str | None = None,
    user_id: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        if page is not None:
            _validate_query_int("page", page)
            if page < 1:
                raise ValueError("page must be >= 1 (page numbers start at 1)")
            if offset is not None:
                raise ValueError("pass either page or offset, not both")
            page_size = limit if limit is not None and limit > 0 else 50
            offset = (page - 1) * page_size
        params = _list_params(limit=limit, offset=offset)
        if action is not None and str(action).strip():
            params["action"] = str(action)
        if resource_type is not None and str(resource_type).strip():
            params["resource_type"] = str(resource_type)
        if search is not None and str(search).strip():
            params["search"] = str(search)
        if user_id is not None and str(user_id).strip():
            params["user_id"] = str(user_id)
        if start_time is not None and str(start_time).strip():
            params["start_time"] = str(start_time)
        if end_time is not None and str(end_time).strip():
            params["end_time"] = str(end_time)
        data = await _api(c.get, "/api/v1/audit-logs", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_list_system_logs", description="LIST system logs. Optional filters: source, level, container, component, search (text), start_time, end_time (RFC3339 strings passed verbatim), limit (default 100), offset. REQUIRED: none — zero-arg call returns the full system log set. expand=true lifts the result cap.")
async def npg_list_system_logs(
    source: str | None = None,
    level: str | None = None,
    limit: int | None = None,
    container: str | None = None,
    component: str | None = None,
    search: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    offset: int | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        params = _list_params(limit=limit, offset=offset)
        if source is not None and str(source).strip():
            params["source"] = str(source)
        if level is not None and str(level).strip():
            params["level"] = str(level)
        if container is not None and str(container).strip():
            params["container"] = str(container)
        if component is not None and str(component).strip():
            params["component"] = str(component)
        if search is not None and str(search).strip():
            params["search"] = str(search)
        if start_time is not None and str(start_time).strip():
            params["start_time"] = str(start_time)
        if end_time is not None and str(end_time).strip():
            params["end_time"] = str(end_time)
        data = await _api(c.get, "/api/v1/system-logs", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Backups ───────────────────────────────────────────────────────────

@mcp.tool(name="npg_list_backups", description="LIST backups. Paging (page/limit, per_page 1-100 default 20, metadata) and zero-arg behaviour: same as npg_list_redirect_hosts. expand=true lifts the result cap.")
async def npg_list_backups(page: int | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(limit=limit, page=page)
        data = await _api(c.get, "/api/v1/backups", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_backup", description="GET one backup row by its ID. REQUIRED: backup_id. This is also how you poll npg_create_backup until status leaves in_progress. Download the archive with npg_download_backup. expand=true lifts the result cap.")
async def npg_get_backup(backup_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("backup_id", backup_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/backups/{_id_path(backup_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_backup", description="CREATE a backup — returns immediately with status in_progress; the archive is written in the background. Poll with npg_get_backup(backup_id) until completed/failed, retrieve with npg_download_backup(backup_id), enumerate with npg_list_backups.")
async def npg_create_backup() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/backups")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_backup", description="Delete a backup by its ID. REQUIRED: backup_id.")
async def npg_delete_backup(backup_id: str | int) -> dict:
    try:
        _validate_id("backup_id", backup_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/backups/{_id_path(backup_id)}")
        return _mutate_result(data, f"Backup {_id_str(backup_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_restore_backup", description="RESTORE NPG state from a backup. Required: backup_id (from npg_list_backups). DESTRUCTIVE: verifies SHA-256, imports the DB, then restores files and regenerates nginx configs; upstream returns 206 when only part succeeded — inspect the result body, not just the status.")
async def npg_restore_backup(backup_id: str | int) -> dict:
    try:
        _validate_id("backup_id", backup_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/backups/{_id_path(backup_id)}/restore")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── API Tokens ────────────────────────────────────────────────────────

@mcp.tool(name="npg_list_api_tokens", description="LIST API tokens scoped to the caller's account (name + prefix only — secrets are never returned). Slicing (MCP-side limit/offset; upstream ignores paging) and zero-arg: same as npg_list_users. Create with npg_create_api_token, inspect usage with npg_get_audit_log_api_tokens. expand=true lifts the result cap.")
async def npg_list_api_tokens(limit: int | None = None, offset: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, offset)
        data = await _api(c.get, "/api/v1/api-tokens")
        return _sliced_result(data, limit, offset, unit="tokens")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_api_token", description="Get an API token by its ID. REQUIRED: token_id. expand=true lifts the result cap.")
async def npg_get_api_token(token_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("token_id", token_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/api-tokens/{_id_path(token_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_api_token", description="Create a new API token; the secret is returned ONLY by this call — store it. Required: name, permissions (array, e.g. ['*']). Optional: expires_in — '<n>'+unit ('30d','12h','1y') or 'never', omit=never; allowed_ips — exact IPs/CIDRs allowed to use it, omit or []=no IP restriction; rate_limit — positive int, per-token request-rate override, omit=global limit. Edit later with npg_update_api_token.")
async def npg_create_api_token(
    name: str,
    permissions: list[str],
    expires_in: str | None = None,
    allowed_ips: list[str] | None = None,
    rate_limit: int | None = None,
) -> dict:
    try:
        _validate_required("name", name)
        _validate_required("permissions", permissions)
        c = _get_client()
        body: dict = {"name": name, "permissions": permissions}
        if expires_in is not None:
            body["expires_in"] = expires_in
        if allowed_ips:
            body["allowed_ips"] = list(allowed_ips)
        if rate_limit is not None:
            # 0 would mean "no limit" upstream — refuse it so a typo cannot
            # silently disable throttling on a machine credential.
            if isinstance(rate_limit, bool) or not isinstance(rate_limit, int) or rate_limit < 1:
                raise ValueError(
                    f"rate_limit must be a positive integer (got: {rate_limit!r})"
                )
            body["rate_limit"] = rate_limit
        data = await _api(c.post, "/api/v1/api-tokens", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_api_token", description="Update an API token. Pass only fields to change in kwargs: name, permissions, allowed_ips, rate_limit, is_active. strict kwargs validation: see npg_update_settings. REQUIRED: token_id.")
async def npg_update_api_token(token_id: str | int, kwargs: dict | None = None, strict: bool = True) -> dict:
    try:
        _validate_id("token_id", token_id)
        _validate_kwargs("npg_update_api_token", kwargs, strict)
        c = _get_client()
        data = await _api(c.put, f"/api/v1/api-tokens/{_id_path(token_id)}", kwargs or {})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_revoke_api_token", description="Revoke an API token by its ID — it stops authenticating immediately (subsequent calls 401). REQUIRED: token_id. Optional: reason — free-text note recorded in the audit log as action api_token_revoked (default 'manually revoked'). Verify with npg_get_api_token (is_active=false); remove the row with npg_delete_api_token.")
async def npg_revoke_api_token(token_id: str | int, reason: str | None = None) -> dict:
    try:
        _validate_id("token_id", token_id)
        c = _get_client()
        body = {"reason": reason} if reason is not None else None
        data = await _api(c.post, f"/api/v1/api-tokens/{_id_path(token_id)}/revoke", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_api_token", description="Delete an API token by its ID. REQUIRED: token_id.")
async def npg_delete_api_token(token_id: str | int) -> dict:
    try:
        _validate_id("token_id", token_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/api-tokens/{_id_path(token_id)}")
        return _mutate_result(data, f"API token {_id_str(token_id)} deleted")
    except Exception as e:
        return _error_result(e)

# ── Notification Channels ──────────────────────────────────────────────

@mcp.tool(name="npg_list_notification_channels", description="LIST notification channels plus the server's event catalogue (valid `events` values) and digest clock — read the events list here before npg_create_notification_channel. Optional: limit/offset — MCP-side slice of the channels list only (same slicing as npg_list_users; events/timezone always complete). Zero-arg returns everything. expand=true lifts the result cap.")
async def npg_list_notification_channels(limit: int | None = None, offset: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, offset)
        data = await _api(c.get, "/api/v1/notification-channels")
        return _sliced_result(data, limit, offset, unit="channels")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_notification_channel", description="CREATE a notification channel. REQUIRED: name, channel_type (webhook/discord/telegram). Optional: config (dict: url for webhook/discord; bot_token+chat_id for telegram), events (at least one event or digest_enabled; pass-through keys, e.g. cert.renewed, host.down, host.recovered, ip.banned), allow_private_target, digest_enabled, digest_hour (0-23).")
async def npg_create_notification_channel(name: str, channel_type: str, config: dict | None = None, events: list[str] | None = None, allow_private_target: bool = False, digest_enabled: bool = False, digest_hour: int = 9) -> dict:
    try:
        _validate_required("name", name)
        _validate_required("channel_type", channel_type)
        c = _get_client()
        body = {"name": name, "type": channel_type, "allow_private_target": allow_private_target, "digest_enabled": digest_enabled, "digest_hour": digest_hour}
        if config:
            body["config"] = config
        if events:
            body["events"] = events
        data = await _api(c.post, "/api/v1/notification-channels", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_notification_channel", description="UPDATE a notification channel (read-modify-write; current channel fetched and merged before PUT). REQUIRED: channel_id. Optional: name, channel_type, config (url/bot_token/chat_id), events (e.g. host.down, host.recovered), enabled, digest_enabled, digest_hour, allow_private_target, rich_format, language, dashboard_url, template.")
async def npg_update_notification_channel(channel_id: str | int, name: str | None = None, channel_type: str | None = None, config: dict | None = None, events: list[str] | None = None, enabled: bool | None = None, digest_enabled: bool | None = None, digest_hour: int | None = None, allow_private_target: bool | None = None, rich_format: bool | None = None, language: str | None = None, dashboard_url: str | None = None, template: str | None = None) -> dict:
    try:
        _validate_id("channel_id", channel_id)
        c = _get_client()
        cid = _id_str(channel_id)
        # Read-modify-write: API is full-replace (UpdateNotificationChannelRequest = CreateNotificationChannelRequest)
        # There is no GET /:id endpoint, so we use the list endpoint and find by ID
        listing = await _api(c.get, "/api/v1/notification-channels")
        existing: dict = {}
        if listing and isinstance(listing, dict):
            for ch in listing.get("data", []):
                if ch.get("id") == cid:
                    existing = ch
                    break
        body: dict = {
            "name": existing.get("name", ""),
            "type": existing.get("type", "webhook"),
            "config": existing.get("config", {}),
            "events": existing.get("events", []),
            "digest_events": existing.get("digest_events", []),
            "rich_format": existing.get("rich_format", False),
            "language": existing.get("language", "en"),
            "dashboard_url": existing.get("dashboard_url", ""),
            "digest_enabled": existing.get("digest_enabled", False),
            "digest_hour": existing.get("digest_hour", 9),
            "allow_private_target": existing.get("allow_private_target", False),
            "template": existing.get("template", ""),
        }
        if enabled is not None: body["enabled"] = enabled
        # Overlay provided fields (read-modify-write pattern — kept as-is, not _build_body)
        if name is not None: body["name"] = name
        if channel_type is not None: body["type"] = channel_type
        if config is not None: body["config"] = config
        if events is not None: body["events"] = events
        if digest_enabled is not None: body["digest_enabled"] = digest_enabled
        if digest_hour is not None: body["digest_hour"] = digest_hour
        if allow_private_target is not None: body["allow_private_target"] = allow_private_target
        if rich_format is not None: body["rich_format"] = rich_format
        if language is not None: body["language"] = language
        if dashboard_url is not None: body["dashboard_url"] = dashboard_url
        if template is not None: body["template"] = template
        data = await _api(c.put, f"/api/v1/notification-channels/{_id_path(channel_id)}", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_notification_channel", description="Delete a notification channel by its ID. REQUIRED: channel_id.")
async def npg_delete_notification_channel(channel_id: str | int) -> dict:
    try:
        _validate_id("channel_id", channel_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/notification-channels/{_id_path(channel_id)}")
        return _mutate_result(data, f"Notification channel {_id_str(channel_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_test_notification_channel", description="Test a notification channel by sending a test message. REQUIRED: channel_id.")
async def npg_test_notification_channel(channel_id: str | int) -> dict:
    try:
        _validate_id("channel_id", channel_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/notification-channels/{_id_path(channel_id)}/test")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_notification_deliveries", description="GET delivery history for a notification channel — one page, newest first: {data,total,page,per_page,total_pages}. REQUIRED: channel_id. Optional page (default 1; >1000000 = 400) and per_page (default 50, clamps to 100). Without paging you get the 50 most recent rows as before. Needs settings:read. expand lifts the cap.")
async def npg_get_notification_deliveries(channel_id: str | int, page: int | None = None, per_page: int | None = None, expand: bool = False) -> dict:
    try:
        _validate_id("channel_id", channel_id)
        c = _get_client()
        params = _list_params_per_page(limit=per_page, page=page)
        data = await _api(
            c.get,
            f"/api/v1/notification-channels/{_id_path(channel_id)}/deliveries",
            params=params or None,
        )
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_detect_telegram_chats", description="DETECT available Telegram chats for notification delivery. Pass one of: bot_token (Telegram bot API token, sent in the request body) or channel_id (existing channel ID — reuses its stored token). Telegram must be reachable from the NPG server.")
async def npg_detect_telegram_chats(bot_token: str | None = None, channel_id: str | None = None) -> dict:
    c = _get_client()
    try:
        body = _build_body(
            locals(),
            {"bot_token": "bot_token", "channel_id": "channel_id"},
        )
        data = await _api(c.post, "/api/v1/notification-channels/detect-telegram-chats", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Users ──────────────────────────────────────────────────────────────

@mcp.tool(name="npg_list_users", description="LIST user accounts (no secrets in responses). Optional: limit/offset — MCP-side slice of the full list (upstream ignores paging query params). Zero-arg returns the full list. Get sign-in history, sessions and API tokens per account with npg_get_user(user_id); create with npg_create_user (role_id from npg_list_roles). expand=true lifts the result cap.")
async def npg_list_users(limit: int | None = None, offset: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, offset)
        data = await _api(c.get, "/api/v1/users")
        return _sliced_result(data, limit, offset, unit="users")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_user", description="Get a user by their ID. REQUIRED: user_id. expand=true lifts the result cap.")
async def npg_get_user(user_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("user_id", user_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/users/{_id_path(user_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_user", description="CREATE a new user. REQUIRED: username, email, password, role_id (UUID of a valid role — use npg_list_roles to find one). Created users are active immediately (upstream has no is_active option). The API rejects creation without a valid role_id (empty string causes 500).")
async def npg_create_user(username: str, email: str, password: str, role_id: str | int) -> dict:
    try:
        _validate_required("username", username)
        _validate_required("email", email)
        _validate_required("password", password)
        _validate_id("role_id", role_id)
        c = _get_client()
        body = {"username": username, "email": email, "password": password, "role_id": _id_str(role_id)}
        data = await _api(c.post, "/api/v1/users", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_set_user_password", description="Set/reset a user's password. Required: user_id, new_password.")
async def npg_set_user_password(user_id: str | int, new_password: str) -> dict:
    try:
        _validate_id("user_id", user_id)
        _validate_required("new_password", new_password)
        c = _get_client()
        data = await _api(c.put, f"/api/v1/users/{_id_path(user_id)}/password", {"password": new_password})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_end_user_sessions", description="End all sessions for a user (force logout). REQUIRED: user_id. Returns a message — the API answers 204 with no payload. Next: verify with npg_list_users.")
async def npg_end_user_sessions(user_id: str | int) -> dict:
    try:
        _validate_id("user_id", user_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/users/{_id_path(user_id)}/end-sessions")
        return _mutate_result(data, f"Ended all sessions for user {_id_str(user_id)}")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_user", description="PERMANENTLY delete a user account by ID. REQUIRED: user_id. Cascades the account's API tokens and sessions. Guards: cannot delete your own account or the last superuser. List accounts with npg_list_users.")
async def npg_delete_user(user_id: str | int) -> dict:
    try:
        _validate_id("user_id", user_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/users/{_id_path(user_id)}")
        return _mutate_result(data, f"User {_id_str(user_id)} deleted")
    except Exception as e:
        return _error_result(e)


# ── Roles ──────────────────────────────────────────────────────────────

@mcp.tool(name="npg_list_roles", description="LIST roles for RBAC (built-ins first, then by name). Slicing (MCP-side limit/offset; upstream ignores paging) and zero-arg: same as npg_list_users. Use a role's id as role_id in npg_create_user / npg_set_user_role; view its permission strings with npg_get_user. expand=true lifts the result cap.")
async def npg_list_roles(limit: int | None = None, offset: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, offset)
        data = await _api(c.get, "/api/v1/roles")
        return _sliced_result(data, limit, offset, unit="roles")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_role", description="CREATE a new role. REQUIRED: name. Optional: description, permissions (array of 'area:verb' strings, e.g. ['proxy:read','proxy:write']). Use npg_get_permission_areas to list valid areas and verbs.")
async def npg_create_role(name: str, permissions: list[str] | None = None, description: str = "") -> dict:
    try:
        _validate_required("name", name)
        c = _get_client()
        body = {"name": name, "description": description, "permissions": permissions or []}
        data = await _api(c.post, "/api/v1/roles", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_role", description="UPDATE a role (partial update — omitted fields left as-is). REQUIRED: role_id. Optional: name, description, permissions (array of 'area:verb' strings).")
async def npg_update_role(role_id: str | int, name: str | None = None, description: str | None = None, permissions: list[str] | None = None) -> dict:
    try:
        _validate_id("role_id", role_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {"name": "name", "description": "description", "permissions": "permissions"},
        )
        data = await _api(c.put, f"/api/v1/roles/{_id_path(role_id)}", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_role", description="Delete a role by its ID. REQUIRED: role_id.")
async def npg_delete_role(role_id: str | int) -> dict:
    try:
        _validate_id("role_id", role_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/roles/{_id_path(role_id)}")
        return _mutate_result(data, f"Role {_id_str(role_id)} deleted")
    except Exception as e:
        return _error_result(e)


# ── SSO Providers ──────────────────────────────────────────────────────

@mcp.tool(name="npg_list_sso_providers", description="LIST configured SSO (OIDC) providers. Slicing (MCP-side limit/offset; upstream ignores paging) and zero-arg: same as npg_list_users. client_secret always reads back as ********; use the derived callback_url shown here when registering the provider at your IdP. Test an issuer without saving via npg_test_sso_provider. expand=true lifts the result cap.")
async def npg_list_sso_providers(limit: int | None = None, offset: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, offset)
        data = await _api(c.get, "/api/v1/sso-providers")
        return _sliced_result(data, limit, offset, unit="providers")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_sso_provider", description="CREATE an SSO (OIDC) provider. REQUIRED: slug, name, issuer_url, client_id. Optional: client_secret (most IdPs need it), scopes (needs openid), trust_provider_email (only if you control the provider), allowed_email_domains, allowed_emails, group_claim (default groups, max 64 chars), required_group, default_role_id (existing role UUID). Gate = (email OR domain) AND required_group; no allowlist = nobody signs in. Verify via npg_list_sso_providers.")
async def npg_create_sso_provider(slug: str, name: str, issuer_url: str, client_id: str, client_secret: str | None = None, scopes: str | None = None, trust_provider_email: bool = False, allowed_email_domains: list[str] | None = None, allowed_emails: list[str] | None = None, group_claim: str | None = None, required_group: str | None = None, default_role_id: str | None = None) -> dict:
    try:
        _validate_id("slug", slug)
        _validate_required("name", name)
        _validate_required("issuer_url", issuer_url)
        _validate_id("client_id", client_id)
        c = _get_client()
        body = {"slug": slug, "name": name, "issuer_url": issuer_url, "client_id": client_id, "trust_provider_email": trust_provider_email}
        if client_secret is not None:
            body["client_secret"] = client_secret
        if scopes is not None:
            body["scopes"] = scopes
        if allowed_email_domains is not None:
            body["allowed_email_domains"] = allowed_email_domains
        if allowed_emails is not None:
            body["allowed_emails"] = allowed_emails
        if group_claim is not None:
            body["group_claim"] = group_claim
        if required_group is not None:
            body["required_group"] = required_group
        if default_role_id is not None:
            body["default_role_id"] = default_role_id
        data = await _api(c.post, "/api/v1/sso-providers", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_sso_provider", description="UPDATE an SSO provider (read-modify-write; full-replace API merged before PUT). REQUIRED: provider_id. Optional: name, slug, issuer_url, client_id, client_secret (masked), scopes, callback_base_url, enabled, allow_jit, trust_provider_email, allowed_email_domains, allowed_emails, group_claim (max 64 chars), required_group, default_role_id.")
async def npg_update_sso_provider(provider_id: str | int, name: str | None = None, slug: str | None = None, issuer_url: str | None = None, client_id: str | None = None, client_secret: str | None = None, scopes: str | None = None, callback_base_url: str | None = None, enabled: bool | None = None, allow_jit: bool | None = None, trust_provider_email: bool | None = None, allowed_email_domains: list[str] | None = None, allowed_emails: list[str] | None = None, group_claim: str | None = None, required_group: str | None = None, default_role_id: str | None = None) -> dict:
    try:
        _validate_id("provider_id", provider_id)
        c = _get_client()
        cid = _id_str(provider_id)
        # Read-modify-write: API PUT is full-replace (requires slug, issuer_url, client_id, client_secret)
        # No GET /sso-providers/{id} exists, so fetch the list and find by ID
        providers = await _api(c.get, "/api/v1/sso-providers")
        current = None
        if isinstance(providers, dict):
            items = providers.get("data", [])
        elif isinstance(providers, list):
            items = providers
        else:
            items = []
        for p in items:
            if p.get("id") == cid:
                current = p
                break
        if current is None:
            return _error_result(ValueError(f"SSO provider {cid} not found"))
        # Read-modify-write full-replace merge — kept as-is (not _build_body).
        # Start with current values for full-replace fields
        body: dict = {"slug": current.get("slug", ""), "issuer_url": current.get("issuer_url", ""), "client_id": current.get("client_id", ""), "client_secret": current.get("client_secret", "********")}
        # Merge all current non-replace fields (incl. trust_provider_email to avoid data-loss)
        for k in ("name", "scopes", "callback_base_url", "enabled", "allow_jit", "trust_provider_email", "allowed_email_domains", "allowed_emails", "group_claim", "required_group", "default_role_id"):
            if current.get(k) is not None:
                body[k] = current[k]
        # Override with provided values
        if name is not None: body["name"] = name
        if slug is not None: body["slug"] = slug
        if issuer_url is not None: body["issuer_url"] = issuer_url
        if client_id is not None: body["client_id"] = client_id
        if client_secret is not None: body["client_secret"] = client_secret
        if scopes is not None: body["scopes"] = scopes
        if callback_base_url is not None: body["callback_base_url"] = callback_base_url
        if enabled is not None: body["enabled"] = enabled
        if allow_jit is not None: body["allow_jit"] = allow_jit
        if trust_provider_email is not None: body["trust_provider_email"] = trust_provider_email
        if allowed_email_domains is not None: body["allowed_email_domains"] = allowed_email_domains
        if allowed_emails is not None: body["allowed_emails"] = allowed_emails
        if group_claim is not None: body["group_claim"] = group_claim
        if required_group is not None: body["required_group"] = required_group
        if default_role_id is not None: body["default_role_id"] = default_role_id
        data = await _api(c.put, f"/api/v1/sso-providers/{_id_path(provider_id)}", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_sso_provider", description="Delete an SSO provider by its ID. REQUIRED: provider_id.")
async def npg_delete_sso_provider(provider_id: str | int) -> dict:
    try:
        _validate_id("provider_id", provider_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/sso-providers/{_id_path(provider_id)}")
        return _mutate_result(data, f"SSO provider {_id_str(provider_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_test_sso_provider", description="Probe an OIDC issuer's discovery document without creating a provider. REQUIRED: issuer_url. Optional: scopes (space-separated, must contain 'openid', default 'openid profile email'). Returns endpoints, scopes_supported, supports_pkce, missing_scopes.")
async def npg_test_sso_provider(issuer_url: str, scopes: str | None = None) -> dict:
    try:
        _validate_required("issuer_url", issuer_url)
        c = _get_client()
        body: dict = {"issuer_url": issuer_url}
        if scopes is not None:
            body["scopes"] = scopes
        data = await _api(c.post, "/api/v1/sso-providers/test", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Log Files ──────────────────────────────────────────────────────────

@mcp.tool(name="npg_list_log_files", description="LIST raw nginx log files (access/error/stream — stream_raw.log is the TCP/UDP session log; rotated entries newest first). Optional: location ('local' default, 'archive' — upstream 409 when unavailable), limit (1-1000; omit = all), offset. Response includes disk-usage projection and archive status. Companion tools: npg_view_log_file, npg_download_log_file, npg_delete_log_file. expand lifts cap.")
async def npg_list_log_files(location: str = "local", limit: int | None = None, offset: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params: dict = {"location": location}
        if limit is not None:
            params["limit"] = limit
        if offset is not None:
            params["offset"] = offset
        data = await _api(c.get, "/api/v1/system-settings/log-files", params=params)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_download_log_file", description="Download a log file by filename (raw log names only: access_raw.log, error_raw.log, stream_raw.log or a rotated copy — upstream rejects anything else with 400). Optional: location ('local' default or 'archive'). Content is capped at 256 KB: at-or-below returned verbatim; larger logs return the FIRST 256 KB with truncated=true, total_bytes, returned_bytes and a hint to page the rest via npg_view_log_file.")
async def npg_download_log_file(filename: str, location: str = "local") -> dict:
    try:
        _validate_required("filename", filename)
        c = _get_client()
        data = await _api(c.get_text, f"/api/v1/system-settings/log-files/{_id_path(filename)}/download", params={"location": location})
        if isinstance(data, str) and len(data) > _LOG_DOWNLOAD_MAX_BYTES:
            return {"success": True, "data": data[:_LOG_DOWNLOAD_MAX_BYTES], "truncated": True, "total_bytes": len(data), "returned_bytes": _LOG_DOWNLOAD_MAX_BYTES, "hint": "Content truncated at 256 KB; page through the remainder with npg_view_log_file(filename, lines=..., location=...)"}
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_view_log_file", description="View the contents of a log file (raw log names only: access_raw.log, error_raw.log, stream_raw.log or a rotated copy — upstream rejects anything else with 400). REQUIRED: filename. Optional: lines (default 100), location ('local' default or 'archive'). Upstream responds 504 when reading takes longer than 60s. expand lifts cap.")
async def npg_view_log_file(filename: str, lines: int = 100, location: str = "local", expand: bool = False) -> dict:
    try:
        _validate_required("filename", filename)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/system-settings/log-files/{_id_path(filename)}/view", params={"lines": lines, "location": location})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_rotate_log_file", description="ROTATE all raw log files now — regenerates the logrotate config, force-rotates every raw log (no parameters; upstream also rotates hourly). Response {status: completed|skipped, reason: empty|already_rotated|busy} — 200 with status=skipped is NOT an error. HTTP 500 'logrotate failed' when raw log files are disabled in System Settings.")
async def npg_rotate_log_file() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/system-settings/log-files/rotate")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_log_file", description="PERMANENTLY delete a log file by its filename (no confirmation). DESTRUCTIVE: only rotated files can be deleted — the live access_raw.log/error_raw.log/stream_raw.log and symlinks are refused upstream by design. Optional: location ('local' default or 'archive'). Enumerate with npg_list_log_files.")
async def npg_delete_log_file(filename: str, location: str = "local") -> dict:
    try:
        _validate_required("filename", filename)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/system-settings/log-files/{_id_path(filename)}", params={"location": location})
        return _mutate_result(data, f"Log file {filename} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_check_log_archive", description="CHECK the raw log archive dir (NPG_RAW_LOG_ARCHIVE_DIR, default /archive): mount, fs type/size, marker, write test (writes nothing). status is 'ready' only when this install initialised it; others: disabled/not_mounted/not_initialized/foreign/unwritable/insufficient_space/stalled/log_dir. Upstream 409 when no archive support in this build. No parameters.")
async def npg_check_log_archive() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/system-settings/log-files/archive/check")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_init_log_archive", description="INITIALISE the raw log archive dir for this install: write test + marker file (.npg-raw-log-archive; overwrites foreign markers). Nothing is archived before this. Then enable via npg_update_system_settings(kwargs={'raw_log_archive_enabled': True}) — refused 400 unless ready (verify with npg_check_log_archive). Upstream 400 not mounted/writable, 503 share unresponsive. No params.")
async def npg_init_log_archive() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/system-settings/log-files/archive/init")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_run_log_archive", description="MOVE settled rotated raw logs to the archive now (202; mover also runs hourly after scheduled rotation; only files past the settle window move, compressed when enabled). Safe when archiving is disabled or unmounted — the response reports archive status. Upstream 409 when no archive support in this build. No parameters.")
async def npg_run_log_archive() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/system-settings/log-files/archive/run")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_raw_log_reclaim", description="GET the raw log reclaim job's status (job strips verbatim access/error lines from compressed log history; WAF events keep theirs). status: idle|running|paused|done|failed; supported=false = this DB cannot run it. Optional: estimate ('true'/'1') adds remaining work + DB free space (cached 10 min); without it, cheap enough to poll every few seconds. expand=true lifts the result cap.")
async def npg_get_raw_log_reclaim(estimate: str | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if estimate is not None:
            params["estimate"] = estimate
        data = await _api(c.get, "/api/v1/system-settings/log-storage/raw-reclaim", params=params)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_start_raw_log_reclaim", description="START the raw log reclaim job. DESTRUCTIVE + IRREVERSIBLE for the DB copy: verbatim access/error lines are removed from compressed log days (raw log files keep them); VACUUM FULL per day (~1 min) blocks that day's queries. Optional max_chunks caps days per request. Errors: 409 already_running, 400 max_chunks range, 412 cannot start. Track via npg_get_raw_log_reclaim / npg_stop_raw_log_reclaim.")
async def npg_start_raw_log_reclaim(max_chunks: int | None = None) -> dict:
    c = _get_client()
    try:
        body = {"max_chunks": max_chunks} if max_chunks is not None else {}
        data = await _api(c.post, "/api/v1/system-settings/log-storage/raw-reclaim/start", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_stop_raw_log_reclaim", description="PAUSE the raw log reclaim job: records 'paused', cancels the statement in flight (its transaction rolls back so the day keeps its state) — safe, a no-op (still 200) when nothing runs. Start continues later with npg_start_raw_log_reclaim. Takes no parameters.")
async def npg_stop_raw_log_reclaim() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/system-settings/log-storage/raw-reclaim/stop")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Certificates ───────────────────────────────────────────────────────

@mcp.tool(name="npg_get_expiring_certificates", description="GET certificates expiring within the lookahead window. Optional: days (integer lookahead, API default 30 — pass e.g. days=365 to catch far-future expiries the default window excludes). expand=true lifts the result cap.")
async def npg_get_expiring_certificates(days: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if days is not None:
            _validate_query_int("days", days)
            params["days"] = days
        data = await _api(c.get, "/api/v1/certificates/expiring", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_certificate_history", description="GET the certificate issuance/renewal history log. Optional: certificate_id (UUID — scope the log to one certificate, from npg_list_certificates), page (upstream paginated — default page 1), limit (per_page). Sent only when set; use npg_get_expiring_certificates for upcoming expiry dates. expand=true lifts the result cap.")
async def npg_get_certificate_history(certificate_id: str | None = None, page: int | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(limit=limit, page=page)
        if certificate_id is not None and str(certificate_id).strip():
            params["certificate_id"] = str(certificate_id)
        data = await _api(c.get, "/api/v1/certificates/history", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_upload_certificate", description="Upload a certificate file. Required: domain_names, cert_content, key_content.")
async def npg_upload_certificate(domain_names: list[str], cert_content: str, key_content: str) -> dict:
    try:
        _validate_required("domain_names", domain_names)
        _validate_required("cert_content", cert_content)
        _validate_required("key_content", key_content)
        c = _get_client()
        body = {"domain_names": domain_names, "certificate_pem": cert_content, "private_key_pem": key_content}
        data = await _api(c.post, "/api/v1/certificates/upload", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── URI Blocks ─────────────────────────────────────────────────────────

@mcp.tool(name="npg_list_uri_blocks", description="LIST the global URI block config plus per-host URI block summaries. Optional: limit/offset — MCP-side slice of the per-host summary list (upstream ignores paging; global config always complete). Manage global rules with npg_update_global_uri_block; per-host rules with npg_get/update_proxy_host_uri_block and npg_add_proxy_host_uri_block_rule. expand=true lifts the result cap.")
async def npg_list_uri_blocks(limit: int | None = None, offset: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, offset)
        data = await _api(c.get, "/api/v1/uri-blocks")
        return _sliced_result(data, limit, offset, unit="hosts", key="host_summaries")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_bulk_add_uri_block_rule", description="Bulk add a URI block rule to multiple or all proxy hosts. REQUIRED: pattern. Optional: match_type ('exact'/'prefix'/'regex', default 'exact'), description, host_ids (list of host UUIDs; empty = all enabled hosts).")
async def npg_bulk_add_uri_block_rule(pattern: str, match_type: str = "exact", description: str | None = None, host_ids: list[str] | None = None) -> dict:
    try:
        _validate_required("pattern", pattern)
        c = _get_client()
        # Non-standard: pre-seeded required fields + conditional — kept as-is (not _build_body).
        body: dict = {"pattern": pattern, "match_type": match_type}
        if description is not None:
            body["description"] = description
        if host_ids is not None:
            body["host_ids"] = host_ids
        data = await _api(c.post, "/api/v1/uri-blocks/bulk-add-rule", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Global URI Block ───────────────────────────────────────────────────

@mcp.tool(name="npg_get_global_uri_block", description="GET the global URI block configuration (enabled, rules, exception_ips, allow_private_ips). Update with npg_update_global_uri_block; list all (global+per-host) with npg_list_uri_blocks. expand=true lifts the result cap.")
async def npg_get_global_uri_block(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/global-uri-block")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_global_uri_block", description="UPDATE global URI block configuration (partial update — same omitted-field semantics as npg_update_global_bot_filter). Body: enabled, rules (list of {pattern, is_regex, action}), exception_ips, exception_hostnames (domain/DDNS names whose addresses count as exception_ips; omit=keep, []=clear — a domain name sent in exception_ips now 400s hostname_in_ip_field), allow_private_ips. Re-allow a needs_review domain with npg_confirm_global_uri_block_dns.")
async def npg_update_global_uri_block(enabled: bool | None = None, rules: list[dict] | None = None, exception_ips: list[str] | None = None, allow_private_ips: bool | None = None, exception_hostnames: list[str] | None = None) -> dict:
    c = _get_client()
    try:
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "rules": "rules",
                "exception_ips": "exception_ips",
                "allow_private_ips": "allow_private_ips",
                "exception_hostnames": "exception_hostnames",
            },
        )
        data = await _api(c.put, "/api/v1/global-uri-block", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_confirm_global_uri_block_dns", description="Re-allow a needs_review domain entry in the global URI block exceptions. REQUIRED: hostname, expected_addresses, expected_canonical_name — same shapes, re-lookup (<=3s) and 400/403/409 semantics as npg_confirm_trusted_dns.")
async def npg_confirm_global_uri_block_dns(hostname: str, expected_addresses: list[str], expected_canonical_name: str) -> dict:
    try:
        _validate_required("hostname", hostname)
        _validate_required("expected_canonical_name", expected_canonical_name)
        if not expected_addresses:
            raise ValueError("expected_addresses is required (list of observed addresses)")
        c = _get_client()
        body = {"hostname": hostname, "expected_addresses": expected_addresses, "expected_canonical_name": expected_canonical_name}
        data = await _api(c.post, "/api/v1/global-uri-block/dns-confirm", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_add_global_uri_block_rule", description="ADD a rule to the global URI block. REQUIRED: pattern. Optional: match_type (exact/prefix/regex, default prefix), description, enabled (default true).")
async def npg_add_global_uri_block_rule(pattern: str, match_type: str = "prefix", description: str = "", enabled: bool | None = None) -> dict:
    try:
        _validate_required("pattern", pattern)
        c = _get_client()
        # Non-standard: pre-seeded required fields + truthy-description conditional — kept as-is (not _build_body).
        body: dict = {"pattern": pattern, "match_type": match_type}
        if description: body["description"] = description
        if enabled is not None: body["enabled"] = enabled
        data = await _api(c.post, "/api/v1/global-uri-block/rules", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_global_uri_block_rule", description="Delete a rule from the global URI block by its ID. REQUIRED: rule_id.")
async def npg_delete_global_uri_block_rule(rule_id: str | int) -> dict:
    try:
        _validate_id("rule_id", rule_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/global-uri-block/rules/{_id_path(rule_id)}")
        return _mutate_result(data, f"Global URI block rule {_id_str(rule_id)} deleted")
    except Exception as e:
        return _error_result(e)


# ── Upstream Health ────────────────────────────────────────────────────

@mcp.tool(name="npg_get_upstream_health", description="LIVE health check of an upstream pool: since NPG 3.0.1 each call dials every pool server (TCP connect) and reports is_healthy/healthy_count/last_error/last_check_at measured now. is_down servers are not tried and count unhealthy; UDP-host and unix-socket servers count healthy with no last_check_at. A dead server can take ~9 s. REQUIRED: upstream_id (UUID). expand lifts the cap.")
async def npg_get_upstream_health(upstream_id: str, expand: bool = False) -> dict:
    try:
        _validate_id("upstream_id", upstream_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/upstreams/{_id_path(upstream_id)}/health")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Cloud Providers by Region ──────────────────────────────────────────

@mcp.tool(name="npg_list_cloud_providers_by_region", description="LIST enabled cloud providers grouped by region (us/eu/cn/kr; optional region= to keep one bucket). Compact summaries (ip_count, no ranges) — full objects via npg_list_cloud_providers. expand=true lifts the result cap.")
async def npg_list_cloud_providers_by_region(region: str | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = {"region": region} if region else None
        data = await _api(c.get, "/api/v1/cloud-providers/by-region", params=params)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Catalog ────────────────────────────────────────────────────────────

@mcp.tool(name="npg_get_catalog", description="Get the curated filter subscription catalog. Returns metadata (name, description, type, path, entry count) from the public npg-filters index — no entries or database rows. expand=true lifts the result cap.")
async def npg_get_catalog(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/filter-subscriptions/catalog")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Docker Containers ──────────────────────────────────────────────────

@mcp.tool(name="npg_get_docker_containers", description="Get status of all Docker containers managed by NPG. expand=true lifts the result cap.")
async def npg_get_docker_containers(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/docker/containers")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Update Check ───────────────────────────────────────────────────────

@mcp.tool(name="npg_check_update", description="CHECK for a newer NPG release (GET system-settings/update/check — the v0.3.19 reroute; older docs calling /update/check are stale). Result is cached upstream; force=true bypasses the cache (throttled — a tight loop still returns the cached answer). A failed lookup returns 200 with check_failed=true, not an error. expand=true lifts the result cap.")
async def npg_check_update(force: bool = False, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = {"force": "true"} if force else None
        data = await _api(c.get, "/api/v1/system-settings/update/check", params=params)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── ACME Test ──────────────────────────────────────────────────────────

@mcp.tool(name="npg_test_acme", description="VALIDATE the stored ACME configuration (POST system-settings/acme/test — this is the v0.3.19 reroute; older docs calling /acme/test are stale). Optional: dns_provider_id (test a specific DNS provider; omit = stored config). Local consistency check only — contacts no ACME server. Returns status ok|pending; 'disabled' was dropped upstream in 2.76.0 (the ACME enable switch no longer gates the test).")
async def npg_test_acme(dns_provider_id: str | int | None = None) -> dict:
    c = _get_client()
    try:
        body = {"dns_provider_id": _id_str(dns_provider_id)} if dns_provider_id is not None else {}
        data = await _api(c.post, "/api/v1/system-settings/acme/test", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Public UI Settings ─────────────────────────────────────────────────

@mcp.tool(name="npg_get_public_ui_settings", description="Get public UI settings (accessible without auth). expand=true lifts the result cap.")
async def npg_get_public_ui_settings(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/public/ui-settings")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Dashboard ──────────────────────────────────────────────────────────

@mcp.tool(name="npg_get_dashboard_containers", description="Get Docker container statistics for the dashboard. expand=true lifts the result cap.")
async def npg_get_dashboard_containers(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/dashboard/containers")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_dashboard_stats", description="GET hourly request statistics for the dashboard. Without proxy_host_id only global rollup rows come back; with an ID only that host's rows. Optional: start, end (RFC3339 strings passed verbatim — without them the API defaults the window), proxy_host_id (narrow stats to one host). expand=true lifts the result cap.")
async def npg_get_dashboard_stats(
    start: str | None = None,
    end: str | None = None,
    proxy_host_id: str | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if start is not None and str(start).strip():
            params["start"] = str(start)
        if end is not None and str(end).strip():
            params["end"] = str(end)
        if proxy_host_id is not None and str(proxy_host_id).strip():
            params["proxy_host_id"] = str(proxy_host_id)
        data = await _api(c.get, "/api/v1/dashboard/stats/hourly", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_dashboard_health_history", description="GET system health history for the dashboard. Optional: hours (lookback window, API default 1), limit (max samples, API default 100). expand=true lifts the result cap.")
async def npg_get_dashboard_health_history(hours: int | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if hours is not None:
            _validate_query_int("hours", hours)
            params["hours"] = hours
        if limit is not None:
            _validate_query_int("limit", limit)
            params["limit"] = limit
        data = await _api(c.get, "/api/v1/dashboard/health/history", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Traffic ────────────────────────────────────────────────────────────

@mcp.tool(name="npg_get_traffic_summary", description="GET per-host traffic totals for a window (response bytes + requests, each host's percentage of the total). Optional: start, end (RFC3339; default last 24h; window at most 90 days and inside the last 90 days). Traffic with no proxy host, not yet backfilled, or with deleted logs is reported as unclassified. CSV instead: npg_get_traffic_export. expand=true lifts the result cap.")
async def npg_get_traffic_summary(
    start: str | None = None,
    end: str | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if start is not None and str(start).strip():
            params["start"] = str(start)
        if end is not None and str(end).strip():
            params["end"] = str(end)
        data = await _api(c.get, "/api/v1/traffic/summary", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_traffic_timeseries", description="GET the bucketed traffic series (requests + response bytes per point) for a window; resolution is 5min, hour or day depending on the window length. Optional: start, end (RFC3339; default last 24h; window at most 90 days and inside the last 90 days), proxy_host_id (host UUID, the literal unclassified, or omit for all hosts). expand=true lifts the result cap.")
async def npg_get_traffic_timeseries(
    start: str | None = None,
    end: str | None = None,
    proxy_host_id: str | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if start is not None and str(start).strip():
            params["start"] = str(start)
        if end is not None and str(end).strip():
            params["end"] = str(end)
        if proxy_host_id is not None and str(proxy_host_id).strip():
            params["proxy_host_id"] = str(proxy_host_id)
        data = await _api(c.get, "/api/v1/traffic/timeseries", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_traffic_realtime", description="GET live traffic for the last 3 minutes in 10s buckets (bytes + requests per bucket) with 30s average rates. No time window — the API fixes it. Optional: proxy_host_id (host UUID, the literal unclassified, or omit for all hosts). Figures stay 0 until traffic is recorded. Windowed history: npg_get_traffic_timeseries. expand=true lifts the result cap.")
async def npg_get_traffic_realtime(
    proxy_host_id: str | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if proxy_host_id is not None and str(proxy_host_id).strip():
            params["proxy_host_id"] = str(proxy_host_id)
        data = await _api(c.get, "/api/v1/traffic/realtime", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_traffic_export", description="EXPORT per-host traffic for a window as CSV text (columns domain,proxy_host_id,response_bytes,requests,percentage) for spreadsheets. Optional: start, end (RFC3339; default last 24h; window at most 90 days and inside the last 90 days). Returns the raw CSV string in data, not JSON. Same figures as JSON: npg_get_traffic_summary. expand=true lifts the result cap.")
async def npg_get_traffic_export(
    start: str | None = None,
    end: str | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if start is not None and str(start).strip():
            params["start"] = str(start)
        if end is not None and str(end).strip():
            params["end"] = str(end)
        # Traffic export is text/csv; client.get() would call resp.json() and
        # raise on a non-JSON body, so this route uses get_text().
        data = await _api(c.get_text, "/api/v1/traffic/export", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Cloudflare Tunnel ──────────────────────────────────────────────────

@mcp.tool(name="npg_get_cloudflare_tunnel", description="Get Cloudflare Tunnel configuration. expand=true lifts the result cap.")
async def npg_get_cloudflare_tunnel(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/cloudflare-tunnel")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_cloudflare_tunnel", description="Update Cloudflare Tunnel configuration. Pass only fields to change in kwargs: enabled, token, mode (token/managed), api_token, catchall_enabled. strict kwargs validation: see npg_update_settings.")
async def npg_update_cloudflare_tunnel(kwargs: dict | None = None, strict: bool = True) -> dict:
    _validate_kwargs("npg_update_cloudflare_tunnel", kwargs, strict)
    c = _get_client()
    try:
        data = await _api(c.put, "/api/v1/settings/cloudflare-tunnel", kwargs or {})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_cloudflare_tunnel_status", description="GET Cloudflare Tunnel connector runtime status (disabled/connected/starting/error + connection count), cached ~15s upstream. Always succeeds — failures come back as a state. Config itself via npg_get_cloudflare_tunnel. expand=true lifts the result cap.")
async def npg_get_cloudflare_tunnel_status(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/cloudflare-tunnel/status")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Global Security Headers ────────────────────────────────────────────

@mcp.tool(name="npg_get_global_security_headers", description="GET the global security headers default that hosts inherit (HSTS, X-Frame-Options, CSP, etc.). Update with npg_update_global_security_headers; per-host override via npg_update_proxy_host_security_headers. expand=true lifts the result cap.")
async def npg_get_global_security_headers(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/global-security-headers")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_global_security_headers", description="UPDATE global security headers configuration (partial update). Optional: enabled, hsts_enabled, hsts_max_age, hsts_include_subdomains, hsts_preload, x_frame_options, x_content_type_options, x_xss_protection, referrer_policy, content_security_policy.")
async def npg_update_global_security_headers(enabled: bool | None = None, hsts_enabled: bool | None = None, hsts_max_age: int | None = None, hsts_include_subdomains: bool | None = None, hsts_preload: bool | None = None, x_frame_options: str | None = None, x_content_type_options: bool | None = None, x_xss_protection: bool | None = None, referrer_policy: str | None = None, content_security_policy: str | None = None) -> dict:
    c = _get_client()
    try:
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "hsts_enabled": "hsts_enabled",
                "hsts_max_age": "hsts_max_age",
                "hsts_include_subdomains": "hsts_include_subdomains",
                "hsts_preload": "hsts_preload",
                "x_frame_options": "x_frame_options",
                "x_content_type_options": "x_content_type_options",
                "x_xss_protection": "x_xss_protection",
                "referrer_policy": "referrer_policy",
                "content_security_policy": "content_security_policy",
            },
        )
        data = await _api(c.put, "/api/v1/settings/global-security-headers", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Global Bot Filter ──────────────────────────────────────────────────

@mcp.tool(name="npg_get_global_bot_filter", description="GET the global bot filter default that hosts inherit (enabled, block_bad_bots, block_ai_bots, etc.). Update with npg_update_global_bot_filter; per-host override via npg_update_proxy_host_bot_filter. expand=true lifts the result cap.")
async def npg_get_global_bot_filter(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/global-bot-filter")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_global_bot_filter", description="UPDATE global bot filter configuration (partial update — only provided fields are changed; omitted fields are left as-is). Body: enabled, block_bad_bots, block_ai_bots, allow_search_engines, block_suspicious_clients, challenge_suspicious, custom_blocked_agents, custom_allowed_agents.")
async def npg_update_global_bot_filter(enabled: bool | None = None, block_bad_bots: bool | None = None, block_ai_bots: bool | None = None, allow_search_engines: bool | None = None, block_suspicious_clients: bool | None = None, challenge_suspicious: bool | None = None, custom_blocked_agents: str | None = None, custom_allowed_agents: str | None = None) -> dict:
    c = _get_client()
    try:
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "block_bad_bots": "block_bad_bots",
                "block_ai_bots": "block_ai_bots",
                "allow_search_engines": "allow_search_engines",
                "block_suspicious_clients": "block_suspicious_clients",
                "challenge_suspicious": "challenge_suspicious",
                "custom_blocked_agents": "custom_blocked_agents",
                "custom_allowed_agents": "custom_allowed_agents",
            },
        )
        data = await _api(c.put, "/api/v1/settings/global-bot-filter", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Global Cloud Providers ─────────────────────────────────────────────

@mcp.tool(name="npg_get_global_cloud_providers", description="GET the global cloud provider blocking default (blocked_providers, challenge_mode, allow_search_bots). Update with npg_update_global_cloud_providers (full replace — send all 3 fields). expand=true lifts the result cap.")
async def npg_get_global_cloud_providers(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/global-cloud-providers")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_global_cloud_providers", description="UPDATE global cloud providers configuration (partial update — same omitted-field semantics as npg_update_global_bot_filter). Body: blocked_providers (list of slugs), challenge_mode (bool), allow_search_bots (bool).")
async def npg_update_global_cloud_providers(blocked_providers: list[str] | None = None, challenge_mode: bool | None = None, allow_search_bots: bool | None = None) -> dict:
    c = _get_client()
    try:
        body = _build_body(
            locals(),
            {
                "blocked_providers": "blocked_providers",
                "challenge_mode": "challenge_mode",
                "allow_search_bots": "allow_search_bots",
            },
        )
        data = await _api(c.put, "/api/v1/settings/global-cloud-providers", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Global Geo ─────────────────────────────────────────────────────────

@mcp.tool(name="npg_get_global_geo", description="GET the global GeoIP restriction default that hosts inherit (enabled, mode, countries, allowed_ips, allow_private_ips). Update with npg_update_global_geo; per-host override via npg_create/update_proxy_host_geo. expand=true lifts the result cap.")
async def npg_get_global_geo(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/global-geo")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_global_geo", description="UPDATE global GeoIP restriction (partial update; hosts without their own override inherit this global default). Optional: enabled, mode (whitelist|blacklist), countries (ISO codes), allowed_ips, allowed_hostnames (domain/DDNS names counted as allowed_ips - the priority allow list; omit=keep, []=clear; a domain in allowed_ips 400s hostname_in_ip_field), allow_private_ips, allow_search_bots, challenge_mode. Re-allow needs_review: npg_confirm_global_geo_dns.")
async def npg_update_global_geo(enabled: bool | None = None, mode: Literal["whitelist", "blacklist"] | None = None, countries: list[str] | None = None, allowed_ips: list[str] | None = None, allow_private_ips: bool | None = None, allow_search_bots: bool | None = None, challenge_mode: bool | None = None, allowed_hostnames: list[str] | None = None) -> dict:
    c = _get_client()
    try:
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "mode": "mode",
                "countries": "countries",
                "allowed_ips": "allowed_ips",
                "allow_private_ips": "allow_private_ips",
                "allow_search_bots": "allow_search_bots",
                "challenge_mode": "challenge_mode",
                "allowed_hostnames": "allowed_hostnames",
            },
        )
        data = await _api(c.put, "/api/v1/settings/global-geo", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_confirm_global_geo_dns", description="Re-allow a needs_review domain entry in the global priority allow list (global GeoIP allowed_hostnames). REQUIRED: hostname, expected_addresses, expected_canonical_name — same shapes, re-lookup (<=3s) and 400/403/409 semantics as npg_confirm_trusted_dns.")
async def npg_confirm_global_geo_dns(hostname: str, expected_addresses: list[str], expected_canonical_name: str) -> dict:
    try:
        _validate_required("hostname", hostname)
        _validate_required("expected_canonical_name", expected_canonical_name)
        if not expected_addresses:
            raise ValueError("expected_addresses is required (list of observed addresses)")
        c = _get_client()
        body = {"hostname": hostname, "expected_addresses": expected_addresses, "expected_canonical_name": expected_canonical_name}
        data = await _api(c.post, "/api/v1/settings/global-geo/dns-confirm", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Global Rate Limit ──────────────────────────────────────────────────

@mcp.tool(name="npg_get_global_rate_limit", description="GET the global rate limit default that hosts inherit (requests_per_second, burst_size, etc.). Update with npg_update_global_rate_limit; per-host override via npg_update_proxy_host_rate_limit. expand=true lifts the result cap.")
async def npg_get_global_rate_limit(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/global-rate-limit")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_global_rate_limit", description="UPDATE global rate limit config (partial update - omitted fields left as-is). Optional: enabled, requests_per_second, burst_size, zone_size, limit_by, limit_response, whitelist_ips (omit=keep, empty string=clear; IP/CIDR, invalid 400), whitelist_hostnames (domain/DDNS names counted as whitelist_ips; omit=keep, []=clear; a domain in whitelist_ips 400s hostname_in_ip_field). Re-allow needs_review via npg_confirm_global_rate_limit_dns.")
async def npg_update_global_rate_limit(enabled: bool | None = None, requests_per_second: int | None = None, burst_size: int | None = None, zone_size: str | None = None, limit_by: str | None = None, limit_response: int | None = None, whitelist_ips: str | None = None, whitelist_hostnames: list[str] | None = None) -> dict:
    c = _get_client()
    try:
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "requests_per_second": "requests_per_second",
                "burst_size": "burst_size",
                "zone_size": "zone_size",
                "limit_by": "limit_by",
                "limit_response": "limit_response",
                "whitelist_ips": "whitelist_ips",
                "whitelist_hostnames": "whitelist_hostnames",
            },
        )
        data = await _api(c.put, "/api/v1/settings/global-rate-limit", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_confirm_global_rate_limit_dns", description="Re-allow a needs_review domain entry in the global rate limit exceptions. REQUIRED: hostname, expected_addresses, expected_canonical_name — same shapes, re-lookup (<=3s) and 400/403/409 semantics as npg_confirm_trusted_dns.")
async def npg_confirm_global_rate_limit_dns(hostname: str, expected_addresses: list[str], expected_canonical_name: str) -> dict:
    try:
        _validate_required("hostname", hostname)
        _validate_required("expected_canonical_name", expected_canonical_name)
        if not expected_addresses:
            raise ValueError("expected_addresses is required (list of observed addresses)")
        c = _get_client()
        body = {"hostname": hostname, "expected_addresses": expected_addresses, "expected_canonical_name": expected_canonical_name}
        data = await _api(c.post, "/api/v1/settings/global-rate-limit/dns-confirm", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_global_fail2ban", description="GET the global fail2ban jail — bans IPs hitting direct-IP/unknown-hostname traffic; applies to ALL hosts, unlike per-host fail2ban. Never 404 — shipped defaults when unset: max_retries=5, find_time=600, ban_time=3600 (0=permanent), fail_codes=\"400,444\", action=log, ignore_private_ips=false, count_binary_requests=false (also count binary no-host lines, e.g. TLS on :80). no_proxy_confirmed gates an enabled jail with no trusted proxies. expand lifts cap.")
async def npg_get_global_fail2ban(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/global-fail2ban")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_global_fail2ban", description="UPDATE the global fail2ban jail (partial via kwargs). kwargs: enabled, max_retries, find_time (sec), ban_time (0=permanent), fail_codes, action: block|log|notify, ignore_private_ips, count_binary_requests (also count binary no-host lines, e.g. TLS on :80; no effect while access_log_strip_query is on), confirm_no_proxy. WARNING: enabling 400s without trusted proxies unless confirm_no_proxy=true; bans hit EVERY host. Strict check: see npg_update_settings.")
async def npg_update_global_fail2ban(kwargs: dict | None = None, strict: bool = True) -> dict:
    try:
        _validate_kwargs("npg_update_global_fail2ban", kwargs, strict)
        c = _get_client()
        data = await _api(c.put, "/api/v1/settings/global-fail2ban", kwargs or {})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Global WAF ─────────────────────────────────────────────────────────

@mcp.tool(name="npg_get_global_waf", description="GET the global WAF default (enabled, mode, paranoia_level, anomaly_threshold) that hosts inherit when waf_use_global=true. A new install starts with the WAF only logging (mode=detection) — blocking has to be turned on. Update with npg_update_global_waf. expand=true lifts the result cap.")
async def npg_get_global_waf(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/global-waf")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_global_waf", description="UPDATE global WAF configuration (partial update). Optional: enabled, mode (detection|blocking), paranoia_level (1-4), anomaly_threshold. Applies on save: inheriting hosts' modsec/host_*.conf is regenerated and nginx reloads. If nginx refuses, HTTP 422 code nginx_refused is the answer — the default is rolled back and nothing changes. Per-host WAF changes still need npg_sync_proxy_hosts.")
async def npg_update_global_waf(enabled: bool | None = None, mode: str | None = None, paranoia_level: int | None = None, anomaly_threshold: int | None = None) -> dict:
    c = _get_client()
    try:
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "mode": "mode",
                "paranoia_level": "paranoia_level",
                "anomaly_threshold": "anomaly_threshold",
            },
        )
        data = await _api(c.put, "/api/v1/settings/global-waf", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Backups ────────────────────────────────────────────────────────────

@mcp.tool(name="npg_download_backup", description="DOWNLOAD a backup file by its ID. REQUIRED: backup_id. Needs `backup:create` — the archive holds private keys and every stored credential; downloads are audit-logged. Returns base64-encoded gzip (encoding=base64) — decode before writing to disk; text/* responses return plain data. Use npg_list_backups for the ID. expand=true lifts the result cap.")
async def npg_download_backup(backup_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("backup_id", backup_id)
        c = _get_client()
        content, content_type = await _api(
            c.get_bytes, f"/api/v1/backups/{_id_path(backup_id)}/download"
        )
        if content_type.startswith("text/"):
            return {"success": True, "data": content.decode("utf-8", "replace")}
        import base64
        return {"success": True, "data": base64.b64encode(content).decode("ascii"), "encoding": "base64", "content_type": content_type}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_upload_restore_backup", description="UPLOAD and restore a backup (multipart). REQUIRED: file_content (.tar.gz backup). encoding: 'base64' (default) or 'raw'. Use npg_create_backup + npg_download_backup to get a backup file first. Panel nginx accepts up to 2 GB (the API sets no limit of its own); HTTP 206 = partial restore. DESTRUCTIVE: replaces current NPG configuration.")
async def npg_upload_restore_backup(file_content: str, encoding: str = "base64") -> dict:
    try:
        _validate_required("file_content", file_content)
        if encoding not in ("base64", "raw"):
            return _error_result(ValueError(f"Invalid encoding '{encoding}': must be 'base64' or 'raw'"))
        c = _get_client()
        import base64
        # Explicit encoding — no trial decode. base64.b64decode accepts most
        # byte sequences, so trial-decoding raw backups silently corrupts them.
        if encoding == "base64":
            try:
                raw = base64.b64decode(file_content, validate=True)
            except Exception as e:
                return _error_result(ValueError(f"file_content is not valid base64 (encoding='base64'): {e}"))
        else:
            raw = file_content.encode("utf-8")
        data = await _api(c.post_file, "/api/v1/backups/upload-restore", "backup", raw, "restore.tar.gz")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_backup_stats", description="GET backup statistics (counts, sizes, latest run). Related: npg_list_backups to enumerate, npg_create_backup to start one. expand=true lifts the result cap.")
async def npg_get_backup_stats(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/backups/stats")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


def _bearer_auth_middleware(app, expected_token: str):
    """Require a bearer Authorization header on every request except /health.

    MCP_API_TOKEN is mandatory for the HTTP transport: an empty token is a
    configuration error, not an "open mode". Raising here fails closed — the
    server cannot start with authentication disabled and an exposed admin
    tool surface. When set, unauthenticated/non-matching requests get a 401
    and are never forwarded to MCP. The unauthenticated /health route (added
    by _health_app before this middleware wraps the app) is the single
    exception — a container healthcheck cannot carry MCP_API_TOKEN.
    """
    if not expected_token:
        raise ValueError(
            "MCP_API_TOKEN is required for HTTP transport — refusing to run "
            "with authentication disabled (set a bearer token in the "
            "environment; see .env.example)"
        )

    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    expected_bearer = f"Bearer {expected_token}"

    class _AuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            if request.url.path == "/health":
                return await call_next(request)
            auth = request.headers.get("authorization", "")
            if not hmac.compare_digest(auth, expected_bearer):
                return JSONResponse(
                    {"error": "unauthorized: invalid or missing bearer token"},
                    status_code=401,
                )
            return await call_next(request)

    return _AuthMiddleware(app)

"""Additional MCP tools — to be inserted into main.py before def main()."""


# ── Auth Extras ────────────────────────────────────────────────────────

@mcp.tool(name="npg_get_auth_status", description="GET authentication status — returns whether the current session is authenticated and basic user info. expand=true lifts the result cap.")
async def npg_get_auth_status(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/auth/status")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_auth_me", description="GET the current authenticated identity — returns the token owner's info and effective_permissions (token scopes ∩ owner role). Use to check what the current API token can actually do. expand=true lifts the result cap.")
async def npg_get_auth_me(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/auth/me")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_auth_sso_providers", description="List SSO providers available for the login screen (public-facing). expand=true lifts the result cap.")
async def npg_get_auth_sso_providers(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/auth/sso/providers")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_auth_sso_start", description="Begin an SSO login flow. REQUIRED: slug (the SSO provider identifier). Returns the identity provider redirect URL (Location header from the NPG API's 302 response) as {\"redirect_url\": ...}. expand=true lifts the result cap.")
async def npg_auth_sso_start(slug: str, expand: bool = False) -> dict:
    try:
        _validate_id("slug", slug)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/auth/sso/{_id_path(slug)}/start", redirect_ok=True)
        if data is not None and "redirect_url" in data:
            return {"success": True, "redirect_url": data["redirect_url"]}
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Auth Providers (ForwardAuth) ───────────────────────────────────────

@mcp.tool(name="npg_list_auth_providers", description="LIST ForwardAuth (Authelia, Authentik, custom) providers. Optional: page, limit (per_page, no upper bound, default 20). Paginated responses include metadata (data/total/page/per_page/total_pages). Zero-arg returns the full list. config.request_headers[].value is write-only and reads as `********`. expand=true lifts the result cap.")
async def npg_list_auth_providers(page: int | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(limit=limit, page=page)
        data = await _api(c.get, "/api/v1/auth-providers", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_auth_provider", description="CREATE a ForwardAuth provider. REQUIRED: name, provider_type (authelia/authentik/custom). Optional: provider_url (http(s) URL; omit for Docker-backed — resolved from container_name/network/port/scheme, else required), config (dict), enabled, timeout_ms, container_name, container_network, container_port, container_scheme. config.request_headers[].value is write-only (reads `********`) — a literal `********` here stores the placeholder.")
async def npg_create_auth_provider(name: str, provider_type: str, provider_url: str | None = None, config: dict | None = None, enabled: bool | None = None, timeout_ms: int | None = None, container_name: str | None = None, container_network: str | None = None, container_port: int | None = None, container_scheme: str | None = None) -> dict:
    try:
        _validate_required("name", name)
        _validate_required("provider_type", provider_type)
        c = _get_client()
        # Non-standard: pre-seeded required fields + param->API rename (provider_type -> type) — kept as-is (not _build_body).
        body: dict = {"name": name, "type": provider_type}
        if provider_url is not None: body["provider_url"] = provider_url
        if config is not None: body["config"] = config
        if enabled is not None: body["enabled"] = enabled
        if timeout_ms is not None: body["timeout_ms"] = timeout_ms
        if container_name is not None: body["container_name"] = container_name
        if container_network is not None: body["container_network"] = container_network
        if container_port is not None: body["container_port"] = container_port
        if container_scheme is not None: body["container_scheme"] = container_scheme
        data = await _api(c.post, "/api/v1/auth-providers", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_auth_provider", description="Get a ForwardAuth provider by its ID. REQUIRED: provider_id. config.request_headers[].value is write-only: reads return `********`, and sending `********` back on update keeps the stored value. expand=true lifts the result cap.")
async def npg_get_auth_provider(provider_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("provider_id", provider_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/auth-providers/{_id_path(provider_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_auth_provider", description="UPDATE a ForwardAuth provider (partial update — omitted fields left as-is). REQUIRED: provider_id. Optional: name, provider_url, config (dict), enabled, timeout_ms, container_name, container_network, container_port, container_scheme. config.request_headers[].value is write-only — read back as `********`; send `********` to keep the stored value.")
async def npg_update_auth_provider(provider_id: str | int, name: str | None = None, provider_url: str | None = None, config: dict | None = None, enabled: bool | None = None, timeout_ms: int | None = None, container_name: str | None = None, container_network: str | None = None, container_port: int | None = None, container_scheme: str | None = None) -> dict:
    try:
        _validate_id("provider_id", provider_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "name": "name",
                "provider_url": "provider_url",
                "config": "config",
                "enabled": "enabled",
                "timeout_ms": "timeout_ms",
                "container_name": "container_name",
                "container_network": "container_network",
                "container_port": "container_port",
                "container_scheme": "container_scheme",
            },
        )
        data = await _api(c.put, f"/api/v1/auth-providers/{_id_path(provider_id)}", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_auth_provider", description="Delete a ForwardAuth provider by its ID. REQUIRED: provider_id.")
async def npg_delete_auth_provider(provider_id: str | int) -> dict:
    try:
        _validate_id("provider_id", provider_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/auth-providers/{_id_path(provider_id)}")
        return _mutate_result(data, f"Auth provider {_id_str(provider_id)} deleted")
    except Exception as e:
        return _error_result(e)


# ── DDNS Records ───────────────────────────────────────────────────────

@mcp.tool(name="npg_list_ddns_records", description="LIST DDNS records. Paging (page/limit, per_page 1-100 default 20, metadata) and zero-arg behaviour: same as npg_list_redirect_hosts. expand=true lifts the result cap.")
async def npg_list_ddns_records(page: int | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(limit=limit, page=page)
        data = await _api(c.get, "/api/v1/ddns-records", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_ddns_record", description="CREATE a DDNS record. REQUIRED: hostname (the DDNS domain to keep updated), dns_provider_id (UUID of a Cloudflare/DuckDNS/Dynu/Infomaniak DNS provider — those are the only providers with a DDNS updater; IONOS/OVH/route53/manual cannot be used). Optional: proxied (bool, Cloudflare only), ttl (int, Cloudflare: 1=auto), enabled (bool).")
async def npg_create_ddns_record(hostname: str, dns_provider_id: str | int, proxied: bool = False, ttl: int = 0, enabled: bool = True) -> dict:
    try:
        _validate_required("hostname", hostname)
        _validate_id("dns_provider_id", dns_provider_id)
        c = _get_client()
        body = {"hostname": hostname, "dns_provider_id": _id_str(dns_provider_id), "proxied": proxied, "ttl": ttl, "enabled": enabled}
        data = await _api(c.post, "/api/v1/ddns-records", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_ddns_record", description="Get a DDNS record by its ID. REQUIRED: record_id. expand=true lifts the result cap.")
async def npg_get_ddns_record(record_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("record_id", record_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/ddns-records/{_id_path(record_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_ddns_record", description="UPDATE a DDNS record (partial update — omitted fields left as-is). REQUIRED: record_id. Optional: hostname, dns_provider_id, proxied (bool), ttl (int), enabled (bool).")
async def npg_update_ddns_record(record_id: str | int, hostname: str | None = None, dns_provider_id: str | int | None = None, proxied: bool | None = None, ttl: int | None = None, enabled: bool | None = None) -> dict:
    try:
        _validate_id("record_id", record_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "hostname": "hostname",
                "dns_provider_id": "dns_provider_id",
                "proxied": "proxied",
                "ttl": "ttl",
                "enabled": "enabled",
            },
            id_fields={"dns_provider_id"},
        )
        data = await _api(c.put, f"/api/v1/ddns-records/{_id_path(record_id)}", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_ddns_record", description="DESTRUCTIVE: delete a DDNS record by ID. DEFAULT (remove_provider omitted or true) ALSO DELETES the live provider-side DNS record (Cloudflare/DuckDNS/Dynu) — irreversible. remove_provider=false keeps the provider record and removes only the NPG row. REQUIRED: record_id.")
async def npg_delete_ddns_record(record_id: str | int, remove_provider: bool | None = None) -> dict:
    try:
        _validate_id("record_id", record_id)
        c = _get_client()
        params = {"remove_provider": "false"} if remove_provider is False else None
        data = await _api(c.delete, f"/api/v1/ddns-records/{_id_path(record_id)}", params=params)
        return _mutate_result(data, f"DDNS record {_id_str(record_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_sync_ddns_records", description="Sync all enabled DDNS records now (force immediate DNS update for all records).")
async def npg_sync_ddns_records() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/ddns-records/sync")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_sync_ddns_record", description="Sync one DDNS record now (force DNS update for a specific record). REQUIRED: record_id.")
async def npg_sync_ddns_record(record_id: str | int) -> dict:
    try:
        _validate_id("record_id", record_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/ddns-records/{_id_path(record_id)}/sync")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_import_ddns_from_hosts", description="Import DDNS records from existing proxy hosts that have DDNS enabled. REQUIRED: proxy_host_ids (list of host UUIDs), dns_provider_id (UUID of the DNS provider to use).")
async def npg_import_ddns_from_hosts(proxy_host_ids: list[str], dns_provider_id: str) -> dict:
    try:
        _validate_required("proxy_host_ids", proxy_host_ids)
        _validate_id("dns_provider_id", dns_provider_id)
        c = _get_client()
        body = {"proxy_host_ids": proxy_host_ids, "dns_provider_id": _id_str(dns_provider_id)}
        data = await _api(c.post, "/api/v1/ddns-records/import-from-hosts", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Filter Subscriptions ───────────────────────────────────────────────

@mcp.tool(name="npg_list_filter_subscriptions", description="LIST filter subscriptions (remote IP/UA blocklists). Paging (page/limit, per_page 1-100 default 20, metadata) and zero-arg behaviour: same as npg_list_redirect_hosts. expand=true lifts the result cap.")
async def npg_list_filter_subscriptions(page: int | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(limit=limit, page=page)
        data = await _api(c.get, "/api/v1/filter-subscriptions", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_subscribe_filter_catalog", description="Subscribe to one or more catalog filter lists. REQUIRED: paths (list of catalog list paths, e.g. 'lists/ips/web-scanners.json').")
async def npg_subscribe_filter_catalog(paths: list[str]) -> dict:
    try:
        _validate_required("paths", paths)
        c = _get_client()
        data = await _api(c.post, "/api/v1/filter-subscriptions/catalog/subscribe", {"paths": paths})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_filter_subscription", description="Subscribe to a filter list URL. REQUIRED: url. Optional: name.")
async def npg_create_filter_subscription(url: str, name: str | None = None) -> dict:
    try:
        _validate_required("url", url)
        c = _get_client()
        body = {"url": url}
        if name is not None:
            body["name"] = name
        data = await _api(c.post, "/api/v1/filter-subscriptions", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_filter_subscription", description="Get a filter subscription with its entries and exclusions. REQUIRED: subscription_id. expand=true lifts the result cap.")
async def npg_get_filter_subscription(subscription_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("subscription_id", subscription_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/filter-subscriptions/{_id_path(subscription_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_filter_subscription", description="Update a filter subscription (partial update). Pass only fields to change. Optional: name, enabled, refresh_type ('interval'|'daily'|'cron'), refresh_value (interval: '6h'/'12h'/'24h'/'48h'; daily: 'HH:MM'; cron: 5 fields 'min hour day month weekday', Sunday 0, e.g. '0 4 * * *' — upstream 2.76.0 400s an invalid schedule), exclude_private_ips. NOTE: no url change — the list URL is create-only upstream. REQUIRED: subscription_id.")
async def npg_update_filter_subscription(
    subscription_id: str | int,
    name: str | None = None,
    enabled: bool | None = None,
    refresh_type: str | None = None,
    refresh_value: str | None = None,
    exclude_private_ips: bool | None = None,
) -> dict:
    try:
        _validate_id("subscription_id", subscription_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {
                "name": "name",
                "enabled": "enabled",
                "refresh_type": "refresh_type",
                "refresh_value": "refresh_value",
                "exclude_private_ips": "exclude_private_ips",
            },
        )
        data = await _api(c.put, f"/api/v1/filter-subscriptions/{_id_path(subscription_id)}", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_filter_subscription", description="Delete a filter subscription by its ID. REQUIRED: subscription_id.")
async def npg_delete_filter_subscription(subscription_id: str | int) -> dict:
    try:
        _validate_id("subscription_id", subscription_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/filter-subscriptions/{_id_path(subscription_id)}")
        return _mutate_result(data, f"Filter subscription {_id_str(subscription_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_refresh_filter_subscription", description="Re-fetch entries for a filter subscription now. REQUIRED: subscription_id.")
async def npg_refresh_filter_subscription(subscription_id: str | int) -> dict:
    try:
        _validate_id("subscription_id", subscription_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/filter-subscriptions/{_id_path(subscription_id)}/refresh")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_filter_subscription_exclusions", description="List host exclusions of a filter subscription (hosts that skip this subscription). REQUIRED: subscription_id. expand=true lifts the result cap.")
async def npg_get_filter_subscription_exclusions(subscription_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("subscription_id", subscription_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/filter-subscriptions/{_id_path(subscription_id)}/exclusions")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_add_filter_subscription_exclusion", description="Exclude a proxy host from a filter subscription. REQUIRED: subscription_id, host_id.")
async def npg_add_filter_subscription_exclusion(subscription_id: str | int, host_id: str | int) -> dict:
    try:
        _validate_id("subscription_id", subscription_id)
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/filter-subscriptions/{_id_path(subscription_id)}/exclusions/{_id_path(host_id)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_remove_filter_subscription_exclusion", description="Remove a host exclusion from a filter subscription. REQUIRED: subscription_id, host_id.")
async def npg_remove_filter_subscription_exclusion(subscription_id: str | int, host_id: str | int) -> dict:
    try:
        _validate_id("subscription_id", subscription_id)
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/filter-subscriptions/{_id_path(subscription_id)}/exclusions/{_id_path(host_id)}")
        return _mutate_result(data, f"Exclusion removed for host {_id_str(host_id)}")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_filter_subscription_entry_exclusions", description="List entry exclusions of a filter subscription (specific entries that are skipped). REQUIRED: subscription_id. expand=true lifts the result cap.")
async def npg_get_filter_subscription_entry_exclusions(subscription_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("subscription_id", subscription_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/filter-subscriptions/{_id_path(subscription_id)}/entry-exclusions")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_add_filter_subscription_entry_exclusion", description="Exclude a single entry value from a filter subscription. REQUIRED: subscription_id, entry_value (the entry value to exclude; sent as 'value' to the NPG API).")
async def npg_add_filter_subscription_entry_exclusion(subscription_id: str | int, entry_value: str) -> dict:
    try:
        _validate_id("subscription_id", subscription_id)
        _validate_required("entry_value", entry_value)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/filter-subscriptions/{_id_path(subscription_id)}/entry-exclusions", {"value": entry_value})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_remove_filter_subscription_entry_exclusion", description="Remove an entry exclusion from a filter subscription. REQUIRED: subscription_id, entry_value (the excluded entry value; sent as the 'value' query parameter to the NPG API).")
async def npg_remove_filter_subscription_entry_exclusion(subscription_id: str | int, entry_value: str) -> dict:
    try:
        _validate_id("subscription_id", subscription_id)
        _validate_required("entry_value", entry_value)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/filter-subscriptions/{_id_path(subscription_id)}/entry-exclusions", {"value": entry_value})
        return _mutate_result(data, f"Entry exclusion removed: {entry_value}")
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_match_filter_subscriptions", description="MATCH an IP and/or user-agent against ALL subscribed filter lists to find WHICH subscription blocked a client. Optional: ip, user_agent — pass at least one (client-side error when both empty). Returns ip_matches[] and user_agent_matches[]. Read-only; invalid IP → HTTP 400 (pass verbatim). expand=true lifts the result cap.")
async def npg_match_filter_subscriptions(ip: str | None = None, user_agent: str | None = None, expand: bool = False) -> dict:
    try:
        if not (ip or user_agent):
            raise ValueError("ip or user_agent is required (got: both empty)")
        params: dict = {}
        if ip:
            params["ip"] = ip
        if user_agent:
            params["user_agent"] = user_agent
        c = _get_client()
        data = await _api(c.get, "/api/v1/filter-subscriptions/match", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Exploit Rules Extras ───────────────────────────────────────────────

@mcp.tool(name="npg_get_exploit_rules_hosts", description="List proxy hosts that have exploit blocking enabled. expand=true lifts the result cap.")
async def npg_get_exploit_rules_hosts(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/exploit-rules/hosts")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_exploit_rules_for_host", description="List exploit rules with this host's exclusion status. REQUIRED: host_id. expand=true lifts the result cap.")
async def npg_get_exploit_rules_for_host(host_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/exploit-rules/hosts/{_id_path(host_id)}/rules")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_exclude_exploit_rule_from_host", description="Exclude an exploit rule on ONE proxy host (stop it blocking there). REQUIRED: host_id, rule_id. Optional uri_pattern scopes the exclusion to a URI regex (only for rules whose pattern_type is query_string/request_uri; blank = rule-wide) and reason stores a free-text note. Verify with npg_get_exploit_rules_for_host.")
async def npg_exclude_exploit_rule_from_host(
    host_id: str | int,
    rule_id: str | int,
    uri_pattern: str | None = None,
    reason: str | None = None,
) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_id("rule_id", rule_id)
        body: dict = {}
        pat = _normalize_uri_pattern(uri_pattern)
        if pat is not None:
            body["uri_pattern"] = pat
        if reason is not None and str(reason).strip():
            body["reason"] = reason
        c = _get_client()
        data = await _api(c.post, f"/api/v1/exploit-rules/hosts/{_id_path(host_id)}/rules/{_id_path(rule_id)}/exclude", body or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_remove_exploit_rule_exclusion_from_host", description="Remove a host exclusion for an exploit rule (re-enable the rule for that host). REQUIRED: host_id, rule_id. Optional uri_pattern removes ONLY that URI-scoped exclusion; omit it to remove the rule-wide one.")
async def npg_remove_exploit_rule_exclusion_from_host(
    host_id: str | int,
    rule_id: str | int,
    uri_pattern: str | None = None,
) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_id("rule_id", rule_id)
        pat = _normalize_uri_pattern(uri_pattern)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/exploit-rules/hosts/{_id_path(host_id)}/rules/{_id_path(rule_id)}/exclude", params={"uri_pattern": pat} if pat is not None else None)
        return _mutate_result(data, f"Rule {_id_str(rule_id)} re-enabled for host {_id_str(host_id)}")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_global_exclude_exploit_rule", description="Exclude an exploit rule on EVERY host (stop it blocking anywhere). REQUIRED: rule_id. Optional uri_pattern scopes the exclusion to a URI regex (only for rules whose pattern_type is query_string/request_uri; blank = rule-wide) and reason stores a free-text note. Verify with npg_list_exploit_rules.")
async def npg_global_exclude_exploit_rule(
    rule_id: str | int,
    uri_pattern: str | None = None,
    reason: str | None = None,
) -> dict:
    try:
        _validate_id("rule_id", rule_id)
        body: dict = {}
        pat = _normalize_uri_pattern(uri_pattern)
        if pat is not None:
            body["uri_pattern"] = pat
        if reason is not None and str(reason).strip():
            body["reason"] = reason
        c = _get_client()
        data = await _api(c.post, f"/api/v1/exploit-rules/{_id_path(rule_id)}/global-exclude", body or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_remove_exploit_rule_global_exclusion", description="Remove a global exclusion for an exploit rule (re-enable the rule everywhere). REQUIRED: rule_id. Optional uri_pattern removes ONLY that URI-scoped exclusion; omit it to remove the rule-wide one.")
async def npg_remove_exploit_rule_global_exclusion(
    rule_id: str | int,
    uri_pattern: str | None = None,
) -> dict:
    try:
        _validate_id("rule_id", rule_id)
        pat = _normalize_uri_pattern(uri_pattern)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/exploit-rules/{_id_path(rule_id)}/global-exclude", params={"uri_pattern": pat} if pat is not None else None)
        return _mutate_result(data, f"Rule {_id_str(rule_id)} re-enabled globally")
    except Exception as e:
        return _error_result(e)


# ── Certificate Extras ─────────────────────────────────────────────────

@mcp.tool(name="npg_delete_certificate_errors", description="DESTRUCTIVE: DELETE every certificate currently in error status in one call (no per-cert confirmation). Enumerate what will go first via npg_list_certificates(status='error').")
async def npg_delete_certificate_errors() -> dict:
    c = _get_client()
    try:
        data = await _api(c.delete, "/api/v1/certificates/errors")
        return _mutate_result(data, "All error certificates deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_clear_certificate_error", description="Clear a certificate's error state (mark as resolved). REQUIRED: cert_id. Route DELETE /certificates/{id}/error needs certificate:write (not certificate:delete) since NPG 3.0.0 — NPG_TOOL_SCOPE_FILTER hides the tool from a token without it.")
async def npg_clear_certificate_error(cert_id: str | int) -> dict:
    try:
        _validate_id("cert_id", cert_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/certificates/{_id_path(cert_id)}/error")
        return _mutate_result(data, f"Certificate {_id_str(cert_id)} error cleared")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_upload_certificate_pem", description="Replace the PEM material of a custom certificate. REQUIRED: cert_id, pem_content (full PEM certificate string), private_key_pem (full PEM private key string). Sends certificate_pem + private_key_pem to the NPG API. After upload, verify with npg_get_certificate.")
async def npg_upload_certificate_pem(cert_id: str | int, pem_content: str, private_key_pem: str) -> dict:
    try:
        _validate_id("cert_id", cert_id)
        _validate_required("pem_content", pem_content)
        _validate_required("private_key_pem", private_key_pem)
        c = _get_client()
        body = {"certificate_pem": pem_content, "private_key_pem": private_key_pem}
        data = await _api(c.put, f"/api/v1/certificates/{_id_path(cert_id)}/upload", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_certificate_logs", description="Get the issuance log stream for a certificate. REQUIRED: cert_id. expand=true lifts the result cap.")
async def npg_get_certificate_logs(cert_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("cert_id", cert_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/certificates/{_id_path(cert_id)}/logs")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_certificate_download", description="Download certificate material. REQUIRED: cert_id. Optional file_type=cert|key|chain|fullchain returns one PEM as plain text (chain needs an issuer cert); all (= default when omitted) returns a ZIP as base64 (encoding=base64). key and all need `certificate:write` (else upstream 403); cert/fullchain/chain need `certificate:read`. Invalid type → upstream 400. expand=true lifts the result cap.")
async def npg_get_certificate_download(cert_id: str | int, file_type: Literal["cert", "key", "chain", "fullchain", "all"] | None = None, expand: bool = False) -> dict:
    try:
        _validate_id("cert_id", cert_id)
        c = _get_client()
        params = {"type": file_type} if file_type is not None else None
        content, content_type = await _api(
            c.get_bytes, f"/api/v1/certificates/{_id_path(cert_id)}/download", params=params
        )
        if content_type.startswith("text/") or content_type.split(";", 1)[0].strip().lower() == "application/x-pem-file":
            return {"success": True, "data": content.decode("utf-8", "replace")}
        import base64
        return {"success": True, "data": base64.b64encode(content).decode("ascii"), "encoding": "base64", "content_type": content_type}
    except Exception as e:
        return _error_result(e)


# ── Challenge Config ───────────────────────────────────────────────────

@mcp.tool(name="npg_get_challenge_config", description="GET the global CAPTCHA challenge configuration. expand=true lifts the result cap.")
async def npg_get_challenge_config(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/challenge-config")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_challenge_config", description="UPDATE the global CAPTCHA challenge configuration (partial update). Fields: enabled, challenge_type (recaptcha_v2/recaptcha_v3/turnstile), site_key, secret_key (write-only, never returned). Pass only fields to change.")
async def npg_update_challenge_config(enabled: bool | None = None, secret_key: str | None = None, site_key: str | None = None, challenge_type: str | None = None) -> dict:
    c = _get_client()
    try:
        body = _build_body(
            locals(),
            {
                "enabled": "enabled",
                "secret_key": "secret_key",
                "site_key": "site_key",
                "challenge_type": "challenge_type",
            },
        )
        data = await _api(c.put, "/api/v1/challenge-config", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_challenge_stats", description="GET CAPTCHA challenge statistics aggregated over a FIXED 24-hour window upstream (not configurable). Config via npg_get_challenge_config. expand=true lifts the result cap.")
async def npg_get_challenge_stats(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/challenge-config/stats")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── DNS Providers Extras ───────────────────────────────────────────────

@mcp.tool(name="npg_get_dns_provider_default", description="Get the default DNS provider for certificate issuance. expand=true lifts the result cap.")
async def npg_get_dns_provider_default(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/dns-providers/default")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Logs Extras ────────────────────────────────────────────────────────

@mcp.tool(name="npg_post_log", description="INSERT a log entry manually (CreateLog model). log_type — access|error|modsec|stream (default access; stream = TCP/UDP rows); other fields optional, type-specific: error uses severity (debug..emerg) + error_message; modsec uses rule_id/rule_message/attack_type/action_taken/block_reason; access uses host, client_ip, status_code, server_port (nginx $server_port), etc. NO 'level'/'message'/'source'/'component' fields — use severity/error_message instead.")
async def npg_post_log(log_type: str = "access", timestamp: str | None = None, host: str | None = None, client_ip: str | None = None, geo_country: str | None = None, geo_country_code: str | None = None, geo_city: str | None = None, geo_asn: str | None = None, geo_org: str | None = None, request_method: str | None = None, request_uri: str | None = None, request_protocol: str | None = None, status_code: int | None = None, server_port: int | None = None, body_bytes_sent: int | None = None, request_time: float | None = None, upstream_response_time: float | None = None, upstream_addr: str | None = None, upstream_status: str | None = None, http_referer: str | None = None, http_user_agent: str | None = None, http_x_forwarded_for: str | None = None, severity: str | None = None, error_message: str | None = None, rule_id: int | None = None, rule_message: str | None = None, rule_severity: str | None = None, rule_data: str | None = None, attack_type: str | None = None, action_taken: str | None = None, block_reason: str | None = None, bot_category: str | None = None, exploit_rule: str | None = None, proxy_host_id: str | None = None, raw_log: str | None = None) -> dict:
    try:
        _validate_required("log_type", log_type)
        if log_type not in ("access", "error", "modsec", "stream"):
            raise ValueError("log_type must be one of: access, error, modsec, stream")
        c = _get_client()
        body = _build_body(locals(), {
            "log_type": "log_type",
            "timestamp": "timestamp",
            "host": "host",
            "client_ip": "client_ip",
            "geo_country": "geo_country",
            "geo_country_code": "geo_country_code",
            "geo_city": "geo_city",
            "geo_asn": "geo_asn",
            "geo_org": "geo_org",
            "request_method": "request_method",
            "request_uri": "request_uri",
            "request_protocol": "request_protocol",
            "status_code": "status_code",
            # v2.70.0: nginx $server_port for the row (1-65535)
            "server_port": "server_port",
            "body_bytes_sent": "body_bytes_sent",
            "request_time": "request_time",
            "upstream_response_time": "upstream_response_time",
            "upstream_addr": "upstream_addr",
            "upstream_status": "upstream_status",
            "http_referer": "http_referer",
            "http_user_agent": "http_user_agent",
            "http_x_forwarded_for": "http_x_forwarded_for",
            "severity": "severity",
            "error_message": "error_message",
            "rule_id": "rule_id",
            "rule_message": "rule_message",
            "rule_severity": "rule_severity",
            "rule_data": "rule_data",
            "attack_type": "attack_type",
            "action_taken": "action_taken",
            "block_reason": "block_reason",
            "bot_category": "bot_category",
            "exploit_rule": "exploit_rule",
            "proxy_host_id": "proxy_host_id",
            "raw_log": "raw_log",
        })
        data = await _api(c.post, "/api/v1/logs", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_cleanup_logs", description="Delete old logs NOW — exactly what the daily retention job would delete, via the same function: access, WAF and error logs (one table) older than Maintenance's access_log_retention_days (= cleanup_retention_days in npg_get_log_settings). Returns {deleted: partitions+chunks dropped (not rows), retention_days: the retention used, message}. A retention below 1 deletes nothing. Change it with npg_update_system_settings.")
async def npg_cleanup_logs() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/logs/cleanup")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_log_autocomplete_hosts", description="Get distinct hosts seen in nginx access logs (for autocomplete). Optional: q (substring filter), limit (max entries, int). Omitted params = unfiltered full list, same as before. expand=true lifts the result cap.")
async def npg_get_log_autocomplete_hosts(q: str | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if q is not None:
            params["q"] = q
        if limit is not None:
            params["limit"] = limit
        data = await _api(c.get, "/api/v1/logs/autocomplete/hosts", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_log_autocomplete_ips", description="Get distinct client IPs seen in nginx access logs (for autocomplete). Same q/limit filtering and zero-arg behaviour as npg_get_log_autocomplete_hosts. expand=true lifts the result cap.")
async def npg_get_log_autocomplete_ips(q: str | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if q is not None:
            params["q"] = q
        if limit is not None:
            params["limit"] = limit
        data = await _api(c.get, "/api/v1/logs/autocomplete/ips", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_log_autocomplete_user_agents", description="Get distinct User-Agents seen in nginx access logs (for autocomplete). Same q/limit filtering and zero-arg behaviour as npg_get_log_autocomplete_hosts. expand=true lifts the result cap.")
async def npg_get_log_autocomplete_user_agents(q: str | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if q is not None:
            params["q"] = q
        if limit is not None:
            params["limit"] = limit
        data = await _api(c.get, "/api/v1/logs/autocomplete/user-agents", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_log_autocomplete_uris", description="Get distinct request URIs seen in nginx access logs (for autocomplete). Same q/limit filtering and zero-arg behaviour as npg_get_log_autocomplete_hosts. expand=true lifts the result cap.")
async def npg_get_log_autocomplete_uris(q: str | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if q is not None:
            params["q"] = q
        if limit is not None:
            params["limit"] = limit
        data = await _api(c.get, "/api/v1/logs/autocomplete/uris", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_log_autocomplete_countries", description="Get distinct countries seen in nginx access logs with per-country hit counts (autocomplete). Optional: limit (max entries) — MCP-side window, same paging dict (total/returned/offset/unit) and unchanged envelope as npg_get_log_autocomplete_methods (that endpoint also accepts NO query params). expand=true lifts the result cap.")
async def npg_get_log_autocomplete_countries(limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, None)
        data = await _api(c.get, "/api/v1/logs/autocomplete/countries")
        if limit is None:
            return {"success": True, "data": data}
        # Upstream encodes an empty distinct-value set as JSON null; report the
        # window on an empty list instead of a bogus "unexpected shape" note.
        return _sliced_result(data if data is not None else [], limit, None, unit="countries")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_log_autocomplete_methods", description="Get distinct HTTP methods seen in nginx access logs (for autocomplete). Optional: limit (max entries, int) — applied MCP-side as a window on the full list because the upstream endpoint accepts NO query params. Omitted = full unfiltered list; with limit the envelope is unchanged and a paging dict (total/returned/offset/unit) is added so the agent can see how many values exist beyond the window. expand=true lifts the result cap.")
async def npg_get_log_autocomplete_methods(limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        _validate_paging_args(limit, None)
        data = await _api(c.get, "/api/v1/logs/autocomplete/methods")
        if limit is None:
            return {"success": True, "data": data}
        # Upstream encodes an empty distinct-value set as JSON null; report the
        # window on an empty list instead of a bogus "unexpected shape" note.
        return _sliced_result(data if data is not None else [], limit, None, unit="methods")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_log_filter_presets", description="LIST saved log filter presets (shared by all users). Create with npg_create_log_filter_preset; they are applied when querying npg_get_logs. expand=true lifts the result cap.")
async def npg_get_log_filter_presets(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/log-filter-presets")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_create_log_filter_preset", description="Save a log filter preset. REQUIRED: name, filter (dict).")
async def npg_create_log_filter_preset(name: str, filter: dict) -> dict:
    try:
        _validate_required("name", name)
        _validate_required("filter", filter)
        c = _get_client()
        body = {"name": name, "filter": filter}
        data = await _api(c.post, "/api/v1/log-filter-presets", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_log_filter_preset", description="Update a log filter preset (rename and/or replace filter). REQUIRED: preset_id. Optional: name, filter.")
async def npg_update_log_filter_preset(preset_id: str | int, name: str | None = None, filter: dict | None = None) -> dict:
    try:
        _validate_id("preset_id", preset_id)
        c = _get_client()
        body = _build_body(
            locals(),
            {"name": "name", "filter": "filter"},
        )
        data = await _api(c.put, f"/api/v1/log-filter-presets/{_id_path(preset_id)}", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_log_filter_preset", description="Delete a log filter preset by its ID. REQUIRED: preset_id.")
async def npg_delete_log_filter_preset(preset_id: str | int) -> dict:
    try:
        _validate_id("preset_id", preset_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/log-filter-presets/{_id_path(preset_id)}")
        return _mutate_result(data, f"Log filter preset {_id_str(preset_id)} deleted")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_cleanup_system_logs", description="Delete old system logs beyond the configured retention period.")
async def npg_cleanup_system_logs() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/system-logs/cleanup")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_system_log_sources", description="Get selectable system log sources (docker_api, docker_nginx, health_check, etc.). expand=true lifts the result cap.")
async def npg_get_system_log_sources(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/system-logs/sources")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_system_log_levels", description="Get selectable system log levels (debug, info, warn, error, fatal). expand=true lifts the result cap.")
async def npg_get_system_log_levels(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/system-logs/levels")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_system_log_stats", description="Get system log statistics (counts by source/level). expand=true lifts the result cap.")
async def npg_get_system_log_stats(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/system-logs/stats")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_system_settings_logs", description="GET the container log collector configuration (what the system-logs pipeline ingests). Update with npg_update_system_settings_logs; raw nginx log files via npg_list_log_files. expand=true lifts the result cap.")
async def npg_get_system_settings_logs(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/system-settings/logs")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_update_system_settings_logs", description="UPDATE the container log collector config. REQUIRED: at least one field. Optional: enabled (bool), levels (dict: container_name -> min level debug|info|warn|error), exclude_patterns (list of regex patterns), stdout_excluded (list of container names). Read-modify-write: the upstream PUT is FULL-REPLACE (absent keys are written as zero values and DISABLE the collector), so the live config is fetched and merged - never send a partial body yourself.")
async def npg_update_system_settings_logs(
    enabled: bool | None = None,
    levels: dict | None = None,
    exclude_patterns: list[str] | None = None,
    stdout_excluded: list[str] | None = None,
) -> dict:
    c = _get_client()
    try:
        if enabled is None and levels is None and exclude_patterns is None and stdout_excluded is None:
            raise ValueError(
                "npg_update_system_settings_logs: pass at least one field to change "
                "(enabled, levels, exclude_patterns, stdout_excluded)"
            )
        # Upstream binds a full-value SystemLogConfig struct here (NOT a
        # pointer-based partial request): any PUT body that omits keys writes
        # them as zero values — enabled=false, nil levels/exclusions — so a
        # naive partial "update" silently DISABLES the collector. Merge into
        # the live config instead.
        current = await _api(c.get, "/api/v1/system-settings/logs")
        if isinstance(current, dict) and isinstance(current.get("data"), dict):
            current = current["data"]
        body: dict = {k: v for k, v in current.items()} if isinstance(current, dict) else {}
        if enabled is not None:
            body["enabled"] = enabled
        if levels is not None:
            body["levels"] = levels
        if exclude_patterns is not None:
            body["exclude_patterns"] = exclude_patterns
        if stdout_excluded is not None:
            body["stdout_excluded"] = stdout_excluded
        if "enabled" not in body:
            raise ValueError(
                "no current config available and no explicit 'enabled' passed — "
                "upstream would write enabled=false (zero value) and silently "
                "disable the container log collector; pass enabled explicitly"
            )
        data = await _api(c.put, "/api/v1/system-settings/logs", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_audit_log_actions", description="List the action values present in the audit log (for filtering). expand=true lifts the result cap.")
async def npg_get_audit_log_actions(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/audit-logs/actions")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_audit_log_resource_types", description="List the resource types present in the audit log (for filtering). expand=true lifts the result cap.")
async def npg_get_audit_log_resource_types(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/audit-logs/resource-types")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_audit_log_api_tokens", description="LIST per-request API token usage across ALL tokens (joined with token name/prefix). Hard upstream caps: last 7 days, max 100 rows per token. Optional: limit — rows per page, upstream clamps into 1–100 (default 50); offset — rows to skip, clamped into 0–10000. Omit both for the default full first page. Single-token view via npg_get_api_token_usage. expand=true lifts the result cap.")
async def npg_get_audit_log_api_tokens(limit: int | None = None, offset: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = _list_params(limit=limit, offset=offset)
        data = await _api(c.get, "/api/v1/audit-logs/api-tokens", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Proxy Host Extras ──────────────────────────────────────────────────

@mcp.tool(name="npg_set_proxy_host_favorite", description="Toggle a proxy host as a favorite. REQUIRED: host_id, favorite (bool).")
async def npg_set_proxy_host_favorite(host_id: str | int, favorite: bool) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_required("favorite", favorite)
        c = _get_client()
        data = await _api(c.put, f"/api/v1/proxy-hosts/{_id_path(host_id)}/favorite", {"favorite": favorite})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_sync_redirect_hosts", description="Regenerate every redirect host config and reload nginx.")
async def npg_sync_redirect_hosts() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/redirect-hosts/sync")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── SSO Extras ─────────────────────────────────────────────────────────
@mcp.tool(name="npg_delete_proxy_host_rate_limit", description="Delete the rate limit config for a proxy host — host falls back to global default. REQUIRED: host_id.")
async def npg_delete_proxy_host_rate_limit(host_id: str | int) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/proxy-hosts/{_id_path(host_id)}/rate-limit")
        return _mutate_result(data, f"Rate limit deleted for host {_id_str(host_id)}")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_proxy_host_bot_filter", description="Delete the bot filter config for a proxy host — host falls back to global default. REQUIRED: host_id.")
async def npg_delete_proxy_host_bot_filter(host_id: str | int) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/proxy-hosts/{_id_path(host_id)}/bot-filter")
        return _mutate_result(data, f"Bot filter deleted for host {_id_str(host_id)}")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_proxy_host_security_headers", description="Delete the security headers config for a proxy host — host falls back to the global default. REQUIRED: host_id. Applies at once (an enabled host is regenerated+reloaded). 409 nginx_reload_rejected: change saved but nginx refused the regenerated config, details=its message.")
async def npg_delete_proxy_host_security_headers(host_id: str | int) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/proxy-hosts/{_id_path(host_id)}/security-headers")
        return _mutate_result(data, f"Security headers deleted for host {_id_str(host_id)}")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_proxy_host_upstream", description="Delete the upstream/load balancing config for a proxy host — host falls back to defaults. REQUIRED: host_id.")
async def npg_delete_proxy_host_upstream(host_id: str | int) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/proxy-hosts/{_id_path(host_id)}/upstream")
        return _mutate_result(data, f"Upstream config deleted for host {_id_str(host_id)}")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_proxy_host_uri_block", description="Delete the URI block config for a proxy host — host falls back to global default. REQUIRED: host_id.")
async def npg_delete_proxy_host_uri_block(host_id: str | int) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/proxy-hosts/{_id_path(host_id)}/uri-block")
        return _mutate_result(data, f"URI block deleted for host {_id_str(host_id)}")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_proxy_host_fail2ban", description="Delete the fail2ban config for a proxy host — host falls back to global default. REQUIRED: host_id.")
async def npg_delete_proxy_host_fail2ban(host_id: str | int) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/proxy-hosts/{_id_path(host_id)}/fail2ban")
        return _mutate_result(data, f"Fail2ban config deleted for host {_id_str(host_id)}")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_bulk_unban_ips", description="Unban multiple banned-IP records at once. REQUIRED: ids (list of record IDs).")
async def npg_bulk_unban_ips(ids: list[str | int]) -> dict:
    try:
        _validate_required("ids", ids)
        c = _get_client()
        data = await _api(c.post, "/api/v1/banned-ips/bulk-unban", {"ids": [_id_str(i) for i in ids]})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_ban_history", description="GET ban/unban event history. Optional filters: ip_address, event_type, source, proxy_host_id, start_date, end_date (date strings passed verbatim), page (default 1), limit (page size, mapped to API per_page, default 20). expand=true lifts the result cap.")
async def npg_get_ban_history(
    ip_address: str | None = None,
    event_type: str | None = None,
    source: str | None = None,
    proxy_host_id: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int | None = None,
    limit: int | None = None,
    expand: bool = False,
) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if ip_address is not None and str(ip_address).strip():
            params["ip_address"] = str(ip_address)
        if event_type is not None and str(event_type).strip():
            params["event_type"] = str(event_type)
        if source is not None and str(source).strip():
            params["source"] = str(source)
        if proxy_host_id is not None and str(proxy_host_id).strip():
            params["proxy_host_id"] = str(proxy_host_id)
        if start_date is not None and str(start_date).strip():
            params["start_date"] = str(start_date)
        if end_date is not None and str(end_date).strip():
            params["end_date"] = str(end_date)
        if page is not None:
            _validate_query_int("page", page)
            params["page"] = page
        if limit is not None:
            _validate_query_int("limit", limit)
            params["per_page"] = limit
        data = await _api(c.get, "/api/v1/banned-ips/history", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_ban_history_stats", description="GET ban/unban history statistics (counts by event type/source). Enumerate events with npg_get_ban_history, one IP with npg_get_ban_history_for_ip. expand=true lifts the result cap.")
async def npg_get_ban_history_stats(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/banned-ips/history/stats")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_ban_history_for_ip", description="GET ban history for a specific IP address. REQUIRED: ip. Optional: page (default 1), limit (page size, mapped to API per_page, default 20). expand=true lifts the result cap.")
async def npg_get_ban_history_for_ip(ip: str, page: int | None = None, limit: int | None = None, expand: bool = False) -> dict:
    try:
        _validate_required("ip", ip)
        c = _get_client()
        params: dict = {}
        if page is not None:
            _validate_query_int("page", page)
            params["page"] = page
        if limit is not None:
            _validate_query_int("limit", limit)
            params["per_page"] = limit
        data = await _api(c.get, f"/api/v1/banned-ips/history/ip/{_id_path(ip)}", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_ip_traffic_stats", description="Get traffic and ban summary for one IP address. Returns geolocation, request volume, top hosts/URIs, and ban counts. REQUIRED: ip. Optional: days (window for traffic figures — must be 1, 7, or 30; defaults to server default). expand=true lifts the result cap.")
async def npg_get_ip_traffic_stats(ip: str, days: int | None = None, expand: bool = False) -> dict:
    try:
        _validate_required("ip", ip)
        c = _get_client()
        params: dict = {}
        if days is not None:
            params["days"] = days
        data = await _api(c.get, f"/api/v1/banned-ips/stats/ip/{_id_path(ip)}", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_add_proxy_host_uri_block_rule", description="Add a single URI block rule to a proxy host (adds one rule; leaves the existing rules untouched). REQUIRED: host_id, pattern (str or regex). Optional: match_type ('exact'/'prefix'/'regex', default 'prefix'), description, enabled (default true; false adds the rule in the disabled state). Bulk-toggle via npg_update_proxy_host_uri_block.")
async def npg_add_proxy_host_uri_block_rule(host_id: str | int, pattern: str, match_type: str = "prefix", description: str | None = None, enabled: bool | None = None) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_required("pattern", pattern)
        c = _get_client()
        # Non-standard: pre-seeded required fields + conditional — kept as-is (not _build_body).
        body: dict = {"pattern": pattern, "match_type": match_type}
        if description is not None:
            body["description"] = description
        if enabled is not None:
            body["enabled"] = enabled
        data = await _api(c.post, f"/api/v1/proxy-hosts/{_id_path(host_id)}/uri-block/rules", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_delete_proxy_host_uri_block_rule", description="Remove a single URI block rule from a proxy host. REQUIRED: host_id, rule_id.")
async def npg_delete_proxy_host_uri_block_rule(host_id: str | int, rule_id: str | int) -> dict:
    try:
        _validate_id("host_id", host_id)
        _validate_id("rule_id", rule_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/proxy-hosts/{_id_path(host_id)}/uri-block/rules/{_id_path(rule_id)}")
        return _mutate_result(data, f"URI block rule {_id_str(rule_id)} deleted for host {_id_str(host_id)}")
    except Exception as e:
        return _error_result(e)


# ── Settings Extras ────────────────────────────────────────────────────

@mcp.tool(name="npg_add_trusted_address", description="LET one address in on EVERY host: it skips bans, blocklists, country/cloud/bot rules, rate limits, access lists and maintenance. REQUIRED: address (IP, CIDR or domain name). Single-entry write of global_trusted_ips / global_trusted_hostnames — keeps the rest of the list. Returns the settings object (200) or a message when it was already there (204); 400 address_invalid. Remove with npg_remove_trusted_address.")
async def npg_add_trusted_address(address: str) -> dict:
    try:
        _validate_required("address", address)
        entry = str(address).strip()
        c = _get_client()
        data = await _api(
            c.post,
            "/api/v1/system-settings/trusted-addresses",
            {"address": entry},
        )
        if data is None:
            return {"success": True, "message": f"Trusted address {entry} already present"}
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_remove_trusted_address", description="TAKE one address off the global trusted list (the list npg_add_trusted_address and npg_update_system_settings global_trusted_ips / global_trusted_hostnames hold). REQUIRED: address (IP, CIDR or domain name). Answers with a confirmation message; upstream 204 also when the address was not there; 400 address_invalid. Confirm the list with npg_get_system_settings.")
async def npg_remove_trusted_address(address: str) -> dict:
    try:
        _validate_required("address", address)
        entry = str(address).strip()
        c = _get_client()
        data = await _api(
            c.delete,
            "/api/v1/system-settings/trusted-addresses",
            body={"address": entry},
        )
        return _mutate_result(data, f"Trusted address {entry} removed")
    except Exception as e:
        return _error_result(e)


@mcp.tool(name="npg_reset_settings", description="Reset global nginx settings to defaults. DESTRUCTIVE — this clears all custom settings.")
async def npg_reset_settings() -> dict:
    c = _get_client()
    try:
        data = await _api(c.post, "/api/v1/settings/reset")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_settings_presets", description="List available global settings presets that can be applied. expand=true lifts the result cap.")
async def npg_get_settings_presets(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/settings/presets")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_apply_settings_preset", description="Apply a global settings preset. REQUIRED: preset (preset name/identifier).")
async def npg_apply_settings_preset(preset: str) -> dict:
    try:
        _validate_required("preset", preset)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/settings/preset/{_id_path(preset)}")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── System Extras ──────────────────────────────────────────────────────

@mcp.tool(name="npg_get_health", description="GET basic NPG liveness — the API origin-root /health (outside /api/v1): status, database, cache, uptime, version. No auth required upstream. Cheapest NPG reachability probe for monitoring; use npg_get_health_detailed for the full diagnostic snapshot. expand=true lifts the result cap.")
async def npg_get_health(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/health")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_health_detailed", description="GET a detailed health snapshot (detailed version of health check). expand=true lifts the result cap.")
async def npg_get_health_detailed(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/health/detailed")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_status", description="GET component status — health of all NPG subsystems (API, database, nginx). expand=true lifts the result cap.")
async def npg_get_status(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/status")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

def _tool_tier_report(expand: bool = False) -> dict:
    """Derive the effective tool-tier snapshot from the tier classifier.

    Every count comes from :func:`npg_mcp.toolsets.tier_allowed` over the
    decorator-discovered name set — the destructive-name regex and the read
    allowlist/denylist are NEVER re-implemented here, because a local copy is
    exactly how the tier contract has drifted before.

    Returns ``{"tool_tier", "tool_tier_source", "tools_by_tier",
    "tools_hidden_by_tier", "tools_hidden_names"}``. The name list is the only
    unbounded part, so it is returned only when *expand* is set (and there is
    something hidden); the counts are always present. If the source cannot be
    read, the counts degrade to ``None`` rather than reporting a false zero.
    """
    tier = toolsets.resolve_level()
    raw_env = os.environ.get(toolsets.LEVEL_ENV, "").strip()
    if not raw_env:
        # Unset or empty — the documented default level is in force.
        source = "default"
    elif raw_env.lower() in toolsets.VALID_LEVELS:
        source = "env"
    else:
        # Set but unrecognized: resolve_level() silently fell back to full, so
        # the running tier is NOT what .env asks for. Say so.
        source = "env_invalid"
    try:
        names = set(toolsets._discover_tool_names())
    except Exception:  # pragma: no cover - defensive: discovery never raises today
        names = set()
    if not names:  # pragma: no cover - defensive: unreadable main.py
        return {
            "tool_tier": tier,
            "tool_tier_source": source,
            "tools_by_tier": None,
            "tools_hidden_by_tier": None,
            "tools_hidden_names": None,
        }
    by_tier = {
        level: len(toolsets.tier_allowed(names, level))
        for level in toolsets.VALID_LEVELS
    }
    hidden = sorted(names - toolsets.tier_allowed(names, tier))
    want_names = expand or resultcap.expand_requested()
    return {
        "tool_tier": tier,
        "tool_tier_source": source,
        "tools_by_tier": by_tier,
        "tools_hidden_by_tier": len(hidden),
        "tools_hidden_names": hidden if (want_names and hidden) else None,
    }


@mcp.tool(name="npg_get_server_info", description="GET server self-info: the bridged NPG version, API base URL, MCP tool count, dry-run flag, NPG reachability, and the EFFECTIVE tool tier — tool_tier, tool_tier_source (env|default|env_invalid), tools_by_tier {read,standard,full}, tools_hidden_by_tier. Call FIRST when a tool looks 'missing': a hidden tool is neither listed nor callable. expand=true lists tools_hidden_names. Read-only.")
async def npg_get_server_info(expand: bool = False) -> dict:
    """Compose MCP-side and NPG-side server facts in one read-only result.

    Returns ``{"success": True, "data": {"npg_version", "api_base_url",
    "mcp_tool_count", "npg_dry_run", "npg_reachable", "tool_tier",
    "tool_tier_source", "tools_by_tier", "tools_hidden_by_tier",
    "tools_hidden_names"}}``. The NPG version comes
    from GET /api/v1/health/detailed (``version`` field); if that call fails the
    result still succeeds with ``npg_version: None`` and ``npg_reachable:
    False`` so agents can distinguish "old NPG" from "NPG unreachable".
    ``mcp_tool_count`` is derived from the registered ``@mcp.tool`` decorators
    (the same source of truth the tool-count checks use).

    ``tool_tier`` is the level actually applied at boot (``NPG_TOOL_LEVEL``
    after :func:`npg_mcp.toolsets.resolve_level` normalization) and
    ``tools_hidden_by_tier`` is how many tools that level unregistered — a
    hidden tool is neither listed nor callable, so this is the answer to "why
    does ``tool_search`` say not_found for a tool that ships in the image".
    ``tools_by_tier`` is the per-level size of the whole surface (independent of
    the running level); ``mcp_tool_count`` equals
    ``tools_by_tier[tool_tier]`` unless ``NPG_TOOL_SCOPE_FILTER`` also hid
    tools. Hidden names are listed only on request (``expand=true``) — the list
    is the one unbounded field here.
    """
    registered = 0
    try:
        registered = len(mcp._tool_manager.list_tools())
    except Exception:
        # Defensive: fall back to source-derived decorator count if the FastMCP
        # internal API ever changes shape across SDK versions.
        try:
            source = open(__file__, encoding="utf-8").read()
            registered = len(re.findall(r'@mcp\.tool\(name="', source))
        except Exception:
            registered = -1
    try:
        health = await _api(_get_client().get, "/api/v1/health/detailed")
        version = health.get("version") if isinstance(health, dict) else None
        reachable = True
    except Exception:
        version = None
        reachable = False
    data = {
        "npg_version": version,
        "api_base_url": client_mod.get_base_url(),
        "mcp_tool_count": registered,
        "npg_dry_run": client_mod.dry_run_enabled(),
        "npg_reachable": reachable,
    }
    data.update(_tool_tier_report(expand))
    return {"success": True, "data": data}

@mcp.tool(name="npg_get_stack_features", description="REPORT-ONLY probe of optional NPG feature families: Cloudflare tunnel, global fail2ban/WAF/challenge/GeoIP flags, counts of SSO/DNS/cloud providers + DDNS records + notification channels. Each family probes separately — a 403/absent endpoint returns readable=false + http_status as DATA, not an error. hidden_by_scope lists tools NPG_TOOL_SCOPE_FILTER hid at boot (null when off). Use npg_get_*/npg_list_* for detail. expand=true lifts the result cap.")
async def npg_get_stack_features(expand: bool = False) -> dict:
    """Probe ten optional feature families with one GET each — never raises.

    REPORT-ONLY: this tool exists to tell an agent what the deployed NPG
    release actually serves before it plans a workflow. It never mutates NPG
    state and it deliberately does NOT hide, filter, or gate any other tool —
    the tool surface is identical whether or not the probed families are
    configured.

    Per-family isolation is the core contract: every probe runs in its own
    try/except, so a permission-scoped API token (HTTP 403), a family absent
    from the bridged release (HTTP 404), or a transport failure is returned as
    ``readable: false`` report data with the sanitized ``error`` — it must
    never surface as a failed tool call, because one unreadable family says
    nothing about the others.

    Returns ``{"success": True, "data": {"features": {...}, "counts": {...},
    "families_probed", "families_readable", "unreadable_families",
    "hidden_by_scope", "report_only": True}}``. ``features`` entries carry the
    upstream flags (``enabled``/``state``/``mode``/…) and ``counts`` entries
    carry ``count``; both carry ``readable``. ``hidden_by_scope`` reports the
    boot snapshot taken by ``NPG_TOOL_SCOPE_FILTER`` (token prefix, granted
    scopes, the tool names it removed, and why it failed open if it did), or
    ``None`` when that filter is off. This tool is never itself hidden by the
    filter: it is the only way a scope-restricted server can report what the
    filter did.
    """
    c = _get_client()

    async def probe(path: str) -> dict:
        """GET one family endpoint; any failure becomes reportable data."""
        try:
            return {"readable": True, "data": await _api(c.get, path)}
        except Exception as e:
            # 403 permission scope / 404 absent endpoint / transport — all are
            # DATA for the report, never call errors.
            m = re.search(r"NPG API returned HTTP (\d{3})", str(e))
            return {
                "readable": False,
                "http_status": int(m.group(1)) if m else None,
                "error": str(e),
            }

    def flags(result: dict, fields: tuple[str, ...]) -> dict:
        """Flatten the requested flags out of one probe result."""
        entry = {"readable": result["readable"]}
        if not result["readable"]:
            entry["http_status"] = result["http_status"]
            entry["error"] = result["error"]
            return entry
        payload = result["data"] if isinstance(result["data"], dict) else {}
        for field in fields:
            entry[field] = payload.get(field)
        return entry

    def counted(result: dict) -> dict:
        """Count entries in one probe result, tolerating every list shape."""
        entry = {"readable": result["readable"]}
        if not result["readable"]:
            entry["http_status"] = result["http_status"]
            entry["error"] = result["error"]
            return entry
        payload = result["data"]
        count = None
        if payload is None:
            # 204 / empty body — the API answered with no rows to enumerate.
            count = 0
        elif isinstance(payload, list):
            count = len(payload)
        elif isinstance(payload, dict):
            for key in ("data", "providers", "records", "channels", "items"):
                if isinstance(payload.get(key), list):
                    count = len(payload[key])
                    break
            else:
                if isinstance(payload.get("total"), int):
                    count = payload["total"]
        entry["count"] = count
        return entry

    features = {
        "cloudflare_tunnel": flags(
            await probe("/api/v1/settings/cloudflare-tunnel/status"),
            ("state", "connections"),
        ),
        "global_fail2ban": flags(
            await probe("/api/v1/settings/global-fail2ban"),
            ("enabled", "action", "max_retries", "find_time", "ban_time"),
        ),
        "global_waf": flags(
            await probe("/api/v1/settings/global-waf"),
            ("enabled", "mode", "paranoia_level", "anomaly_threshold"),
        ),
        "challenge": flags(
            await probe("/api/v1/challenge-config"),
            ("enabled", "challenge_type", "apply_to", "has_secret_key"),
        ),
        "geoip": flags(
            await probe("/api/v1/system-settings/geoip/status"),
            ("enabled", "status", "country_db", "asn_db", "database_version"),
        ),
    }
    counts = {
        "sso_providers": counted(await probe("/api/v1/sso-providers")),
        "dns_providers": counted(await probe("/api/v1/dns-providers")),
        "cloud_providers": counted(await probe("/api/v1/cloud-providers")),
        "ddns_records": counted(await probe("/api/v1/ddns-records")),
        "notification_channels": counted(
            await probe("/api/v1/notification-channels")
        ),
    }
    entries = {**features, **counts}
    unreadable = sorted(
        name for name, entry in entries.items() if not entry["readable"]
    )
    return {
        "success": True,
        "data": {
            "features": features,
            "counts": counts,
            "families_probed": len(entries),
            "families_readable": len(entries) - len(unreadable),
            "unreadable_families": unreadable,
            "hidden_by_scope": scopefilter.hidden_by_scope(),
            "report_only": True,
        },
    }

@mcp.tool(name="npg_system_self_check", description="RUN a one-shot system self-check (GET /test/system/self-check): verifies database, runs `nginx -t` in the proxy container, checks the backup directory. Returns status=healthy or degraded (degraded only when nginx fails) with a per-component map. Best first diagnostic for 'what's wrong with NPG?'. expand=true lifts the result cap.")
async def npg_system_self_check(expand: bool = False) -> dict:
    """Run the upstream system self-check (DB + nginx -t + backup dir)."""
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/test/system/self-check") or {}
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_check_backup_restore", description="TEST the backup create/list/delete round-trip (GET /test/backup-restore): creates a throwaway backup row, lists it, deletes it. NO archive written, NOTHING restored — safe anytime. Returns status=passed/failed with details. For real backups use npg_create_backup / npg_list_backups.")
async def npg_check_backup_restore() -> dict:
    """Run the upstream backup create/list/delete round-trip self-test."""
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/test/backup-restore") or {}
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_metrics", description="GET Prometheus metrics (GET /metrics): raw Prometheus text exposition from the NPG API — Go runtime stats plus npg_* app metrics. Unauthenticated origin-root endpoint, safe read-only. For health status use npg_get_status or npg_get_health_detailed. expand=true lifts the result cap.")
async def npg_get_metrics(expand: bool = False) -> dict:
    """Fetch the upstream Prometheus metrics exposition text."""
    c = _get_client()
    try:
        data = await _api(c.get_text, "/metrics")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_check_dashboard_queries", description="TEST the dashboard aggregation queries (GET /test/dashboard/queries): runs each dashboard query, reports per-query status/timings — read-only, safe anytime. Use when the dashboard/charts load slowly or error. For component health use npg_get_status or npg_system_self_check. expand=true lifts the result cap.")
async def npg_check_dashboard_queries(expand: bool = False) -> dict:
    """Run the upstream dashboard aggregation-query self-test."""
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/test/dashboard/queries") or {}
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_permission_areas", description="Get the permission area/verb matrix — all available permission scopes. expand=true lifts the result cap.")
async def npg_get_permission_areas(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/permission-areas")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_waf_global_rules", description="List all OWASP CRS rules with their GLOBAL exclusion status. expand=true lifts the result cap.")
async def npg_get_waf_global_rules(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/waf/global/rules")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_waf_global_exclusions", description="LIST the CRS rules disabled for every host (global WAF exclusions). Toggle a rule globally with npg_disable_waf_global_rule / npg_enable_waf_global_rule. expand=true lifts the result cap.")
async def npg_get_waf_global_exclusions(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/waf/global/exclusions")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_waf_global_history", description="GET the global WAF policy change history. Optional: limit (max entries returned). expand=true lifts the result cap.")
async def npg_get_waf_global_history(limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params: dict = {}
        if limit is not None:
            _validate_query_int("limit", limit)
            params["limit"] = limit
        data = await _api(c.get, "/api/v1/waf/global/history", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_disable_waf_global_rule", description="Disable a CRS rule for EVERY host (globally). REQUIRED: rule_id.")
async def npg_disable_waf_global_rule(rule_id: str | int) -> dict:
    try:
        _validate_id("rule_id", rule_id)
        c = _get_client()
        data = await _api(c.post, f"/api/v1/waf/global/rules/{_id_path(rule_id)}/disable")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_enable_waf_global_rule", description="Re-enable a CRS rule globally (remove global disable). REQUIRED: rule_id.")
async def npg_enable_waf_global_rule(rule_id: str | int) -> dict:
    try:
        _validate_id("rule_id", rule_id)
        c = _get_client()
        data = await _api(c.delete, f"/api/v1/waf/global/rules/{_id_path(rule_id)}/disable")
        return _mutate_result(data, f"WAF rule {_id_str(rule_id)} re-enabled globally")
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_waf_host_history", description="GET the WAF policy change history for a proxy host. REQUIRED: host_id. Optional: limit (max entries returned). expand=true lifts the result cap.")
async def npg_get_waf_host_history(host_id: str | int, limit: int | None = None, expand: bool = False) -> dict:
    try:
        _validate_id("host_id", host_id)
        c = _get_client()
        params: dict = {}
        if limit is not None:
            _validate_query_int("limit", limit)
            params["limit"] = limit
        data = await _api(c.get, f"/api/v1/waf/hosts/{_id_path(host_id)}/history", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_waf_event_rules", description="GET every CRS rule behind one WAF event (a blocked request usually matched several; the log keeps only the first). REQUIRED: log_id (event's log UUID), at (event's created_at from npg_get_logs, RFC 3339 — bounds the chunk lookup). Returns proxy_host_id + rules[] (rule_id, message, severity, data, category, exclusions per rule); from NPG 2.69.2 a value whose variable names a credential is '[redacted]', the name kept. Read-only, waf:read. expand lifts cap.")
async def npg_get_waf_event_rules(log_id: str | int, at: str, expand: bool = False) -> dict:
    try:
        _validate_id("log_id", log_id)
        _validate_required("at", at)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/waf/events/{_id_path(log_id)}/rules", params={"at": at})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_disable_waf_rule_by_host", description="Disable a CRS rule on the host that owns a domain name. REQUIRED: domain_name (the host's domain), rule_id (CRS rule ID, e.g. 200000). Sends host + rule_id (int) to the API.")
async def npg_disable_waf_rule_by_host(domain_name: str, rule_id: str | int) -> dict:
    try:
        _validate_required("domain_name", domain_name)
        _validate_id("rule_id", rule_id)
        c = _get_client()
        data = await _api(c.post, "/api/v1/waf/rules/disable-by-host", {"host": domain_name, "rule_id": int(rule_id)})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── API Tokens Extras ──────────────────────────────────────────────────

@mcp.tool(name="npg_get_api_token_permissions", description="List the permission strings an API token may carry (reference list). expand=true lifts the result cap.")
async def npg_get_api_token_permissions(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/api-tokens/permissions")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_get_api_token_usage", description="Get recent usage for an API token. REQUIRED: token_id. expand=true lifts the result cap.")
async def npg_get_api_token_usage(token_id: str | int, expand: bool = False) -> dict:
    try:
        _validate_id("token_id", token_id)
        c = _get_client()
        data = await _api(c.get, f"/api/v1/api-tokens/{_id_path(token_id)}/usage")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── WAF Test ───────────────────────────────────────────────────────────

@mcp.tool(name="npg_get_waf_test_patterns", description="LIST the 12 built-in WAF attack patterns (hard-coded, no DB). Each entry's id is the attack_type value for npg_test_waf_pattern; fire all of them with npg_test_waf_all_patterns. expand=true lifts the result cap.")
async def npg_get_waf_test_patterns(expand: bool = False) -> dict:
    c = _get_client()
    try:
        data = await _api(c.get, "/api/v1/waf-test/patterns")
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_test_waf_pattern", description="Fire one attack payload at a URL or at NPG's own nginx. REQUIRED: attack_type (pattern id from npg_get_waf_test_patterns). Give target_url or host_header too — host_header alone asks NPG's own nginx, over HTTPS when it has a cert for that name. blocked is true only for 403/406/429; no answer gives status_code 0, blocked false, error + code (no_answer|refuses_anyway).")
async def npg_test_waf_pattern(attack_type: str, target_url: str | None = None, host_header: str | None = None) -> dict:
    try:
        _validate_required("attack_type", attack_type)
        if not ((target_url or "").strip() or (host_header or "").strip()):
            raise ValueError("target_url or host_header is required (upstream 400s when both are empty)")
        body: dict = {"attack_type": attack_type}
        if target_url is not None:
            body["target_url"] = target_url
        if host_header is not None:
            body["host_header"] = host_header
        c = _get_client()
        data = await _api(c.post, "/api/v1/waf-test/test", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_test_waf_all_patterns", description="Fire all 12 attack patterns at a URL or at NPG's own nginx. Give target_url or host_header — one is required (upstream 400s when both are empty). Results are sorted by attack_type; nobody answering the first request stops the sweep, the rest carry the same error. blocked is true only for 403/406/429; a transport failure returns status_code 0, blocked false, error + code (no_answer|refuses_anyway).")
async def npg_test_waf_all_patterns(target_url: str | None = None, host_header: str | None = None) -> dict:
    try:
        if not ((target_url or "").strip() or (host_header or "").strip()):
            raise ValueError("target_url or host_header is required (upstream 400s when both are empty)")
        body: dict = {}
        if target_url is not None:
            body["target_url"] = target_url
        if host_header is not None:
            body["host_header"] = host_header
        c = _get_client()
        data = await _api(c.post, "/api/v1/waf-test/test-all", body)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_check_block", description="ASK why an address is blocked at a host, judged from the config its nginx is rendered from plus blocks from the last 24h. Give host and/or ip (at least one — upstream 400s otherwise). Returns checks[] (banned_ip, filter_subscription, geo_block, cloud_provider_block/challenge, access_denied, login, maintenance, host_disabled) and recent[]. Needs logs:read for blocked requests (logs_hidden). expand=true lifts the result cap.")
async def npg_check_block(host: str | None = None, ip: str | None = None, expand: bool = False) -> dict:
    try:
        if not ((host or "").strip() or (ip or "").strip()):
            raise ValueError("host or ip is required (upstream 400s when both are empty)")
        params: dict = {}
        if host is not None:
            params["host"] = host
        if ip is not None:
            params["ip"] = ip
        c = _get_client()
        data = await _api(c.get, "/api/v1/block-check", params=params)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── GeoIP History ──────────────────────────────────────────────────────

@mcp.tool(name="npg_get_geoip_history", description="List GeoIP database update runs and their status. Optional: page (1-based page number), limit (rows per page — mapped to the API's per_page; upstream clamps values below 1 or above 100 to 20). Pagination is SERVER-side: the response carries data/total/page/per_page/total_pages. Omitted = upstream default (page 1, 20 rows). expand=true lifts the result cap.")
async def npg_get_geoip_history(page: int | None = None, limit: int | None = None, expand: bool = False) -> dict:
    c = _get_client()
    try:
        params = _list_params_per_page(limit=limit, page=page)
        data = await _api(c.get, "/api/v1/system-settings/geoip/history", params=params or None)
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)


# ── Users Extras ───────────────────────────────────────────────────────
@mcp.tool(name="npg_set_user_role", description="Assign a role to a user account. REQUIRED: user_id, role_id.")
async def npg_set_user_role(user_id: str | int, role_id: str | int) -> dict:
    try:
        _validate_id("user_id", user_id)
        _validate_id("role_id", role_id)
        c = _get_client()
        data = await _api(c.put, f"/api/v1/users/{_id_path(user_id)}/role", {"role_id": _id_path(role_id)})
        return {"success": True, "data": data}
    except Exception as e:
        return _error_result(e)

@mcp.tool(name="npg_set_user_email", description="Set the SSO linking email for a user account. This is the address an identity provider's verified email is matched against when linking a sign-in to an existing account. REQUIRED: user_id, email (must be a plain email address, no display name).")
async def npg_set_user_email(user_id: str | int, email: str) -> dict:
    try:
        _validate_id("user_id", user_id)
        _validate_required("email", email)
        c = _get_client()
        data = await _api(c.put, f"/api/v1/users/{_id_path(user_id)}/email", {"email": email})
        return _mutate_result(data, f"Email updated for user {_id_str(user_id)}")
    except Exception as e:
        return _error_result(e)

def main() -> None:
    _setup_logging()
    # Attach standard MCP ToolAnnotations (readOnlyHint / destructiveHint /
    # idempotentHint / openWorldHint + derived title) to every registered tool.
    # Classification is derived from each tool's HTTP verbs plus the
    # destructive-name registry in toolsets.py; annotations are client-facing
    # metadata only — execution, signatures, and descriptions are unchanged.
    # Runs before the tier filter below so every tool is annotated regardless
    # of which subset NPG_TOOL_LEVEL exposes.
    toolsets.annotate_tools(mcp)
    # Cap the serialized size of every read-only tool result (NPG_MAX_RESULT_CHARS,
    # default 64 KB) so one oversized list/get cannot flood an agent's context.
    # Applies to every tool that declares `expand: bool = False` (the per-call
    # escape hatch); results at or under the cap are returned untouched. Runs
    # before the tier filter below so every capped tool keeps its wrapper
    # regardless of which subset NPG_TOOL_LEVEL exposes.
    resultcap.instrument_tools(mcp)
    # Apply the layered toolset filter (NPG_TOOL_LEVEL) before the server
    # starts. Hidden tools are removed from the FastMCP tool manager, so they
    # are neither listed in tools/list nor callable via tools/call. Unknown
    # levels and unset env fall back to "full" (all tools). The returned
    # count is what the HTTP /health route reports as the exposed tool count.
    exposed_tools = toolsets.configure_toolset(mcp)
    # Opt-in scope-aware narrowing (NPG_TOOL_SCOPE_FILTER, default off). Runs
    # AFTER the tier filter so the result is `tier membership ∩ granted scopes`,
    # and before the transport starts so a hidden tool is never listed or
    # callable. Takes a one-off boot snapshot of the configured API token's
    # permissions (GET /api/v1/api-tokens); a restart is needed to pick up a
    # scope change. Fails CLOSED when enabled: if the token introspection
    # yields no usable grant the server refuses to start instead of silently
    # serving the unfiltered tier manifest (NPG_TOOL_SCOPE_FILTER_FAIL_OPEN=1
    # restores the old fail-open behaviour as an explicit opt-in).
    if scopefilter.apply(mcp).applied:
        exposed_tools = len(mcp._tool_manager.list_tools())
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if transport == "http":
        transport = "streamable-http"
    elif transport == "streamable-http":
        pass
    else:
        transport = "stdio"

    if transport == "stdio":
        # transport is normalized to "stdio" above; pass the literal so mypy
        # sees the exact Literal type the MCP SDK's run() expects.
        mcp.run(transport="stdio")
        return

    # HTTP transport: build the Starlette app and wrap it with bearer auth
    # plus request logging (outermost, so every request incl. 401s is logged).
    # MCP_API_TOKEN is mandatory for HTTP: an empty token refuses startup
    # (fail closed) rather than exposing the admin tool surface unauthenticated.
    # The /health route is added to the raw app FIRST (before auth/logging
    # wrap it) so it bypasses MCP_API_TOKEN — a healthcheck cannot carry the
    # token. stdio transport never builds this app.
    import uvicorn

    token = os.environ.get("MCP_API_TOKEN", "").strip()
    if not token:
        raise SystemExit(
            "MCP_API_TOKEN is required for HTTP transport — refusing to start "
            "with authentication disabled (see .env.example)."
        )

    app = mcp.streamable_http_app()
    # Mount the unauthenticated /health route on the raw app BEFORE auth and
    # logging wrap it, so a healthcheck (which cannot carry MCP_API_TOKEN) is
    # answered before the bearer middleware sees the request.
    app.routes.extend(_health_app(exposed_tools).routes)
    app = _bearer_auth_middleware(app, token)
    app = _access_log_middleware(app)

    host = os.environ.get("MCP_HOST", "0.0.0.0")
    port = int(os.environ.get("MCP_PORT", "8081"))
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            # Keep our own logging config (NPG_LOG_LEVEL + timestamped format)
            # instead of uvicorn's dictConfig, which would replace it.
            log_config=None,
            # One access line per request is already emitted by
            # _access_log_middleware with tool name + timing — disable uvicorn's
            # duplicate access log so container logs stay readable.
            access_log=False,
        )
    )
    server.run()


if __name__ == "__main__":
    main()
