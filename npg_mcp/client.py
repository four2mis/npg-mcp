"""NginxProxyGuard API client — thin HTTP wrapper with API token auth."""

from __future__ import annotations

import logging
import os
import time
from contextvars import ContextVar
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

logger = logging.getLogger("npg_mcp.client")

# Opt-in for cleartext http:// NPG_BASE_URL when a bearer token is configured.
# The default is to refuse: the NPG API token is long-lived and admin-capable,
# so sending it over plain HTTP is acceptable only on an explicitly trusted
# private network (e.g. the compose-internal npg-network) via this opt-in.
INSECURE_HTTP_ENV = "NPG_ALLOW_INSECURE_HTTP"

# Per-request token store — scoped to the current request context var so
# concurrent clients cannot overwrite each other's session token.
_request_token: ContextVar[str] = ContextVar("npg_request_token", default="")
# Per-request correlation ID — set once per inbound MCP request by the access
# log middleware in main.py and read by NPGClient per-call logging, so each
# inbound request and the outbound NPG API calls it makes share a `req=`
# prefix in container logs. Empty by default: code paths outside a request
# (startup, stdio mode, health probe) log without the prefix, byte-identical
# to the previous format.
_request_id: ContextVar[str] = ContextVar("npg_request_id", default="")
_current_base_url: str = ""

# Module-level singleton client for connection pooling. The env-var token
# path creates a single NPGClient with a persistent httpx.Client connection
# pool, reused across all tool calls instead of opening a new TCP
# connection per request.
_singleton_client: "NPGClient | None" = None

# HTTP status codes eligible for retry (transient server-side failures).
_RETRYABLE_STATUS = frozenset({502, 503, 504})
# Rate-limit responses are also retried, honoring the server's Retry-After
# hint when present. Retries apply only to idempotent methods (GET, PUT,
# DELETE) — see _request_with_retry().
_RATE_LIMIT_STATUS = 429
# Maximum retry attempts for idempotent requests (GET, PUT, DELETE).
# POST and POST-file are deliberately excluded: creates and uploads are not
# idempotent, so replaying them could create duplicate resources or double
# an upload. A retried PUT/DELETE is safe — replaying it converges on the
# same server state.
_MAX_RETRIES = 2
# Base delay in seconds for exponential backoff between retries.
_RETRY_BASE_DELAY = 0.5
# Upper bound on a server-provided Retry-After delay, so a long rate-limit
# window cannot stall the MCP worker for minutes.
_RETRY_AFTER_CAP = 10.0


# ── Dry-run mode ──────────────────────────────────────────────────────
# When NPG_DRY_RUN is set to a truthy value, every mutating call (POST/PUT/
# DELETE/file upload) is intercepted BEFORE it reaches the network: the exact
# request that WOULD have been sent (method, path, JSON body, query params,
# multipart file metadata) is returned as a structured payload and nothing is
# executed. This makes first deployment against a live instance safe by
# construction — run the server with NPG_DRY_RUN=1, exercise the tools, and
# inspect the payloads before switching it off.
#
# Read once at process start so the mode cannot change mid-run. Truthy values
# are the same set as Python's bool() on the stripped string (except literal
# "0"/"false"/"no" which read as False for shell ergonomics).
_DRY_RUN: bool = os.environ.get("NPG_DRY_RUN", "").strip().lower() not in (
    "", "0", "false", "no",
)

# Marker key carried in every dry-run payload so clients can detect the mode
# without pattern-matching on tool names.
DRY_RUN_KEY = "dry_run"


# ── HTTP timeout ────────────────────────────────────────────────────
# Outbound NPG API request timeout in seconds, configurable per deployment
# via NPG_HTTP_TIMEOUT. Several endpoints legitimately take longer than the
# 30s default — large access-log downloads, backup export/restore,
# certificate upload, and full proxy-host syncs — and a deployment may need
# to raise the limit without editing source. Read once at process start so
# the value cannot change mid-run. Invalid values fall back to 30 (with a
# warning); values outside [1, 600] are clamped into range.
_HTTP_TIMEOUT_DEFAULT = 30.0
_HTTP_TIMEOUT_MIN = 1.0
_HTTP_TIMEOUT_MAX = 600.0


def _load_http_timeout() -> float:
    raw = os.environ.get("NPG_HTTP_TIMEOUT", "").strip()
    if not raw:
        return _HTTP_TIMEOUT_DEFAULT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "NPG_HTTP_TIMEOUT=%r is not a number, falling back to %ss",
            raw, _HTTP_TIMEOUT_DEFAULT,
        )
        return _HTTP_TIMEOUT_DEFAULT
    if not _HTTP_TIMEOUT_MIN <= value <= _HTTP_TIMEOUT_MAX:
        logger.warning(
            "NPG_HTTP_TIMEOUT=%r is outside [%s, %s], clamping",
            raw, _HTTP_TIMEOUT_MIN, _HTTP_TIMEOUT_MAX,
        )
        return min(_HTTP_TIMEOUT_MAX, max(_HTTP_TIMEOUT_MIN, value))
    return value


_HTTP_TIMEOUT: float = _load_http_timeout()


def dry_run_enabled() -> bool:
    """Return True when NPG_DRY_RUN is enabled for this process."""
    return _DRY_RUN


def _dry_run_payload(method: str, path: str, body=None, params=None) -> dict:
    """Build the structured payload returned instead of a real mutation.

    Body and query params are passed through exactly as the tool built them
    (including ``None`` when the call had no body), so a caller can inspect
    the precise request that WOULD have been sent. PII-sensitive bodies
    (file uploads) are summarized rather than echoed: only the multipart
    field name, file name, and byte size are reported, never the bytes.
    """
    payload: dict = {DRY_RUN_KEY: True, "method": method, "path": path}
    if body is not None:
        payload["body"] = body
    if params:
        payload["params"] = params
    return payload


def _is_rate_limited(exc: Exception) -> bool:
    """Return True if the exception is an HTTP 429 rate-limit response."""
    return (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response.status_code == _RATE_LIMIT_STATUS
    )


def set_token(token: str) -> None:
    """Set the token for the *current* request context (not process-wide)."""
    _request_token.set(token)


def get_token() -> str:
    return _request_token.get()


def set_request_id(request_id: str) -> None:
    """Set the correlation ID for the *current* request context (not process-wide)."""
    _request_id.set(request_id)


def get_request_id() -> str:
    """Return the correlation ID for the current request context.

    Returns "" outside a request (startup, stdio mode, health probe).
    """
    return _request_id.get()


def _req_suffix() -> str:
    """Correlation-ID suffix for outbound NPG log lines.

    Returns `` req=r-1a2b3c4d`` when a request correlation ID is set for the
    current context, otherwise "" — keeping log lines outside a request
    (startup, stdio mode, health probe) byte-identical to the pre-feature
    format. Used by NPGClient per-call logging so each inbound MCP request
    and the NPG API calls it triggers share the same ``req=`` prefix.
    """
    rid = _request_id.get()
    return f" req={rid}" if rid else ""


def set_base_url(base_url: str) -> None:
    global _current_base_url
    _current_base_url = base_url


def _cleartext_http_allowed() -> bool:
    """True when the operator explicitly opted in to cleartext HTTP."""
    return os.environ.get(INSECURE_HTTP_ENV, "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def validate_base_url(base_url: str, token: str) -> None:
    """Refuse cleartext ``http://`` API traffic when a bearer token is set.

    The NPG bearer token is long-lived and admin-capable; over plain HTTP any
    observer on the network path can capture and reuse it. An ``https://`` base
    URL is always accepted. Cleartext is allowed only when the operator sets
    ``NPG_ALLOW_INSECURE_HTTP=1`` (with a warning logged), for deployments
    whose NPG API is reachable only on a private network such as the compose
    ``npg-network``.
    """
    scheme = urlsplit(base_url).scheme.lower()
    if token and scheme != "https":
        if _cleartext_http_allowed():
            logger.warning(
                "NPG_BASE_URL uses %s with a bearer token — allowed only by %s "
                "(private network). Use https:// otherwise.",
                scheme or "<missing>", INSECURE_HTTP_ENV,
            )
            return
        raise ValueError(
            "NPG_BASE_URL must use https:// when a bearer token is configured "
            f"(got scheme: {scheme or '<missing>'}); set {INSECURE_HTTP_ENV}=1 "
            "to explicitly allow cleartext HTTP on a private network"
        )


def get_base_url() -> str:
    return _current_base_url or os.environ.get("NPG_BASE_URL", "https://npg-api:8080")


def get_singleton(token: str) -> "NPGClient":
    """Return (or lazily create) the module-level singleton client.

    The singleton is keyed by the env-var token because that token is static
    for the process lifetime. Per-request ContextVar tokens still get their
    own throwaway client (see ``_get_client`` in main.py).
    """
    global _singleton_client
    if _singleton_client is None:
        _singleton_client = NPGClient(token=token)
    return _singleton_client


def close_singleton() -> None:
    """Close the singleton client (call on shutdown if needed)."""
    global _singleton_client
    if _singleton_client is not None:
        _singleton_client.close()
        _singleton_client = None


class NPGError(Exception):
    """Sanitized error — never contains internal URLs, hostnames, or tracebacks.

    Includes a short snippet of the NPG API error response body (if available)
    so MCP clients can distinguish 400-validation from 404-not-found without
    leaking secrets or internal paths.
    """
    def __init__(self, message: str, detail: str = ""):
        full = f"{message}: {detail}" if detail else message
        super().__init__(full)
        self.message = message
        self.detail = detail


class NPGClient:
    """Thin httpx wrapper over NPG API with bearer token auth.

    Every outbound request is logged (method, path, HTTP status, duration in ms)
    so container logs show what the server is doing and which NPG API calls
    succeed or fail. Tokens, headers, and request/response bodies are never
    logged — only the endpoint path, which maps 1:1 to an MCP tool.
    """

    def __init__(self, base_url: str | None = None, token: str | None = None):
        self.base_url = (base_url or get_base_url()).rstrip("/")
        self._token = token or get_token()
        validate_base_url(self.base_url, self._token)
        headers = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=_HTTP_TIMEOUT,
        )

    def _sanitize(self, exc: Exception) -> NPGError:
        """Convert a transport/HTTP exception into a sanitized NPGError.

        For HTTP errors, extracts a short snippet of the response body (the NPG
        API typically returns a JSON ``message`` or ``error`` field) so the MCP
        client gets actionable context like ``HTTP 400: domain_names is required``
        instead of just ``HTTP 400``. URLs, hostnames, and tracebacks are never
        included.
        """
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            detail = ""
            try:
                body = exc.response.json()
                # NPG error shapes: {"message": "..."} or {"error": "..."} or
                # {"errors": {...}}
                if isinstance(body, dict):
                    detail = str(body.get("message") or body.get("error") or "")
                    if not detail and isinstance(body.get("errors"), dict):
                        detail = str(body["errors"])[:200]
                    # Newer NPG error bodies also carry a machine-readable
                    # ``code`` and a human ``details`` string — e.g. a 409
                    # answers {"error": ..., "code": "nginx_reload_rejected",
                    # "details": <nginx's own message>}. Without them the
                    # caller sees a bare "HTTP 409" and cannot tell the
                    # failure class apart, so append both (bounded).
                    extra: list[str] = []
                    if body.get("code"):
                        extra.append(f"code={body['code']}")
                    if body.get("details"):
                        extra.append(str(body["details"]))
                    if extra:
                        joined = "; ".join(extra)[:200]
                        detail = f"{detail}: {joined}" if detail else joined
                elif isinstance(body, str):
                    detail = body[:200]
            except Exception:
                # Non-JSON response — use raw text if short enough
                try:
                    raw = exc.response.text[:200]
                    if raw and raw.strip():
                        detail = raw
                except Exception:
                    pass
            return NPGError(f"NPG API returned HTTP {status}", detail)
        return NPGError("NPG API request failed")

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def _log_ok(self, method: str, path: str, status: int, start: float) -> None:
        ms = (time.perf_counter() - start) * 1000
        logger.info(
            "NPG %s %s -> %s (%d ms)%s",
            method, path, status, ms, _req_suffix(),
        )

    def _log_err(
        self, method: str, path: str, exc: Exception, start: float
    ) -> NPGError:
        """Log an outbound NPG API failure, then return the sanitized error."""
        ms = (time.perf_counter() - start) * 1000
        if isinstance(exc, httpx.HTTPStatusError):
            logger.error(
                "NPG %s %s -> HTTP %s (%d ms)%s",
                method, path, exc.response.status_code, ms, _req_suffix(),
            )
        else:
            logger.warning(
                "NPG %s %s -> request failed: %s (%d ms)%s",
                method, path, type(exc).__name__, ms, _req_suffix(),
            )
        return self._sanitize(exc)

    def _should_retry(self, exc: Exception) -> bool:
        """Return True if a transient error is eligible for retry."""
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            return (
                status in _RETRYABLE_STATUS or status == _RATE_LIMIT_STATUS
            )
        # Transport-level errors (connect, read, timeout) are also retryable
        return isinstance(
            exc, (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout)
        )

    def _retry_delay(self, attempt: int, exc: Exception | None = None) -> float:
        """Delay before the next retry attempt.

        For 429 rate-limit responses with a numeric ``Retry-After`` header,
        use that value (clamped to _RETRY_AFTER_CAP). Otherwise fall back to
        exponential backoff: 0.5s, 1.0s, ...
        """
        if (
            exc is not None
            and isinstance(exc, httpx.HTTPStatusError)
            and exc.response.status_code == _RATE_LIMIT_STATUS
        ):
            raw = exc.response.headers.get("retry-after", "")
            try:
                return min(float(raw.strip()), _RETRY_AFTER_CAP)
            except (TypeError, ValueError):
                pass  # missing / non-numeric Retry-After — use backoff
        return _RETRY_BASE_DELAY * (2 ** attempt)

    def _request_with_retry(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
        files: dict | None = None,
        data: dict | None = None,
        retry: bool,
        parse: str = "json",
        redirect_ok: bool = False,
    ) -> Any:
        """Send one HTTP request, replaying idempotent methods on transient errors.

        ``retry=True`` replays the request up to ``_MAX_RETRIES`` extra times on
        502/503/504, 429 (honoring Retry-After, clamped to ``_RETRY_AFTER_CAP``)
        and transport errors. ``retry=False`` makes exactly one attempt —
        POST creates and file uploads are not idempotent and must not replay.

        ``parse`` selects the return transform: ``"json"`` (204/empty body ->
        ``None``), ``"text"`` (raw response text) or ``"bytes"``
        (``(content, content_type)``).

        A DELETE that already landed before its response was lost answers 404
        when replayed; that replay-time 404 means "already deleted", so it
        returns ``None`` rather than reporting a completed delete as failed.
        """
        # Defense in depth for identifier-driven URLs: a literal "." or ".."
        # path segment survives percent-encoding and would be collapsed away
        # by urljoin below (shifting the request to a sibling API path).
        # Tool-side _validate_id rejects such ids; refuse them here too.
        if any(seg in (".", "..") for seg in path.split("?", 1)[0].split("/")):
            raise NPGError(
                "invalid request path — dot-segment segments are not allowed"
            )
        url = urljoin(self.base_url + "/", path.lstrip("/"))
        attempts = _MAX_RETRIES + 1 if retry else 1
        for attempt in range(attempts):
            start = time.perf_counter()
            try:
                resp = self._client.request(
                    method,
                    url,
                    params=params,
                    json=body,
                    files=files,
                    data=data,
                    headers=self._headers(),
                )
                if redirect_ok and resp.status_code in (301, 302, 303, 307, 308):
                    self._log_ok(method, path, resp.status_code, start)
                    location = resp.headers.get("location")
                    return {"redirect_url": location} if location else None
                resp.raise_for_status()
                self._log_ok(method, path, resp.status_code, start)
                if parse == "text":
                    return resp.text
                if parse == "bytes":
                    return (resp.content, resp.headers.get("content-type", ""))
                if resp.status_code == 204 or not resp.content:
                    return None
                return resp.json()
            except NPGError:
                raise
            except Exception as e:
                if (
                    method == "DELETE"
                    and attempt > 0
                    and isinstance(e, httpx.HTTPStatusError)
                    and e.response.status_code == 404
                ):
                    logger.info(
                        "NPG DELETE %s -> already deleted on retry (404)%s",
                        path, _req_suffix(),
                    )
                    return None
                if attempt + 1 < attempts and self._should_retry(e):
                    delay = self._retry_delay(attempt, e)
                    reason = (
                        "rate-limited" if _is_rate_limited(e) else "transient error"
                    )
                    logger.warning(
                        "NPG %s %s -> %s (%s), retry %d/%d in %.1fs",
                        method, path, reason, type(e).__name__,
                        attempt + 1, _MAX_RETRIES, delay,
                    )
                    time.sleep(delay)
                    continue
                raise self._log_err(method, path, e, start) from e
        # Unreachable — loop exits via return or raise
        raise NPGError("NPG API request failed after retries")

    def get(
        self,
        path: str,
        params: dict | None = None,
        redirect_ok: bool = False,
    ) -> dict | None:
        """GET returning parsed JSON (or None on 204/empty body).

        ``redirect_ok=True`` treats 3xx responses as a normal outcome: the
        Location header is returned as ``{"redirect_url": ...}`` instead of
        raising (used by npg_auth_sso_start, whose endpoint answers with a
        302 to the identity provider). Redirects are never followed so the
        API token is never forwarded to an external IdP.
        """
        return self._request_with_retry(
            "GET",
            path,
            params=params,
            retry=True,
            parse="json",
            redirect_ok=redirect_ok,
        )

    def get_text(self, path: str, params: dict | None = None) -> str:
        """GET returning raw response text (for non-JSON endpoints like log
        downloads)."""
        return self._request_with_retry(
            "GET", path, params=params, retry=True, parse="text"
        )

    def get_bytes(self, path: str, params: dict | None = None) -> tuple[bytes, str]:
        """GET returning raw response bytes and the content-type header.

        For non-JSON endpoints that serve binary payloads (backup .tar.gz,
        certificate zip) — ``resp.text`` would lossily decode bytes as UTF-8.
        Returns ``(content, content_type)`` so callers can decide between
        text passthrough and base64 encoding.
        """
        return self._request_with_retry(
            "GET", path, params=params, retry=True, parse="bytes"
        )

    def post(
        self, path: str, body: dict | None = None, params: dict | None = None
    ) -> dict | None:
        """POST returning parsed JSON (or None on 204/empty body).

        Never retried — a create replay could duplicate the resource.
        """
        if _DRY_RUN:
            return _dry_run_payload("POST", path, body, params)
        return self._request_with_retry(
            "POST", path, params=params, body=body, retry=False
        )

    def put(
        self, path: str, body: dict | None = None, params: dict | None = None
    ) -> dict | None:
        """PUT returning parsed JSON (or None on 204/empty body).

        Idempotent by HTTP semantics, so transient failures are retried.
        """
        if _DRY_RUN:
            return _dry_run_payload("PUT", path, body, params)
        return self._request_with_retry(
            "PUT", path, params=params, body=body, retry=True
        )

    def delete(
        self, path: str, params: dict | None = None, body: dict | None = None
    ) -> dict | None:
        """DELETE returning parsed JSON (or None on 204/empty body).

        Idempotent by HTTP semantics, so transient failures are retried.

        ``body`` sends a JSON request body. NPG 3.0.0's single-entry list
        routes (``DELETE /proxy-hosts/{id}/priority-addresses``,
        ``DELETE /system-settings/trusted-addresses``) carry their entry as
        ``{"address": "..."}`` — the body form the swagger documents (the
        handler also binds the same value from the query string). Omitted
        body (``None``) keeps every other DELETE byte-identical to before.
        """
        if _DRY_RUN:
            return _dry_run_payload("DELETE", path, body, params)
        return self._request_with_retry(
            "DELETE", path, params=params, body=body, retry=True
        )

    def post_file(
        self,
        path: str,
        file_field: str,
        file_content: bytes,
        filename: str,
        extra_fields: dict | None = None,
    ) -> dict | None:
        """POST a multipart file upload (for backup restore, certificate
        upload, etc.).

        Never retried — an upload replay could restore or store the same
        payload twice.
        """
        if _DRY_RUN:
            payload = _dry_run_payload("POST", path, None, None)
            payload["multipart"] = {
                "field": file_field,
                "filename": filename,
                "size_bytes": len(file_content),
            }
            if extra_fields:
                payload["multipart"]["extra_fields"] = extra_fields
            return payload
        files = {file_field: (filename, file_content, "application/octet-stream")}
        return self._request_with_retry(
            "POST", path, files=files, data=extra_fields, retry=False
        )

    def close(self) -> None:
        self._client.close()
