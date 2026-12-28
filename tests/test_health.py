"""Unit tests for the HTTP /health endpoint (npg_mcp.main).

Covers:
* /health is anonymous by default: minimal {"status": "ok"} (200) or
  {"status": "error"} (503) with no operational detail.
* A request carrying the configured MCP_API_TOKEN as a bearer token still
  gets the detailed body (tools count, npg_reachable, error reason).
* The NPG probe is cached/throttled and offloaded off the event loop.
* _bearer_auth_middleware lets /health through WITHOUT MCP_API_TOKEN while
  still 401-ing every other path — and refuses to build with an empty token
  (fail closed, no open mode).
* The /health route is NOT an MCP tool (no @mcp.tool registration).

The NPG probe is monkeypatched — no real network access. The probe never
raises and never leaks secrets; the response body never contains a token.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest

# starlette TestClient drives the ASGI app in-process (httpx-based).
from starlette.testclient import TestClient

import npg_mcp.client as client_mod
import npg_mcp.main as main_mod


@pytest.fixture
def token_env(monkeypatch):
    """Set NPG_API_TOKEN + MCP_API_TOKEN in the environment for a test."""
    monkeypatch.setenv("NPG_API_TOKEN", "ng_test_token")
    monkeypatch.setenv("MCP_API_TOKEN", "mcp_secret")
    return "ng_test_token"


@pytest.fixture
def probe_ok(monkeypatch):
    monkeypatch.setattr(main_mod, "_probe_npg", lambda timeout=3.0: True)


@pytest.fixture
def probe_down(monkeypatch):
    monkeypatch.setattr(main_mod, "_probe_npg", lambda timeout=3.0: False)


class TestHealthApp:
    """The /health route behavior in isolation."""

    def _client(self, exposed_tools=278):
        return TestClient(main_mod._health_app(exposed_tools))

    @staticmethod
    def _auth() -> dict:
        return {"Authorization": "Bearer mcp_secret"}

    def test_anonymous_healthy_returns_minimal_200(self, token_env, probe_ok):
        with self._client(278) as client:
            resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    def test_authenticated_healthy_returns_detailed_200(self, token_env, probe_ok):
        with self._client(278) as client:
            resp = client.get("/health", headers=self._auth())
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["tools"] == 278
        assert body["npg_reachable"] is True

    def test_tools_count_reflects_exposed_toolset(self, token_env, probe_ok):
        with self._client(123) as client:
            body = client.get("/health", headers=self._auth()).json()
        assert body["tools"] == 123

    def test_wrong_bearer_token_gets_minimal_body(self, token_env, probe_ok):
        with self._client(278) as client:
            resp = client.get("/health", headers={"Authorization": "Bearer nope"})
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    def test_unreachable_npg_returns_503_minimal_or_detailed(
        self, token_env, probe_down
    ):
        with self._client(278) as client:
            anon = client.get("/health")
            detail = client.get("/health", headers=self._auth())
        assert anon.status_code == 503
        assert anon.json() == {"status": "error"}
        assert detail.status_code == 503
        body = detail.json()
        assert body["status"] == "error"
        assert body["tools"] == 278
        assert body["npg_reachable"] is False
        assert body["error"] == "NPG API unreachable"

    def test_missing_token_returns_503_minimal_or_detailed(
        self, monkeypatch, probe_down
    ):
        # NPG_API_TOKEN unset; MCP_API_TOKEN may be anything.
        monkeypatch.delenv("NPG_API_TOKEN", raising=False)
        monkeypatch.setenv("MCP_API_TOKEN", "mcp_secret")
        with self._client(278) as client:
            anon = client.get("/health")
            detail = client.get("/health", headers=self._auth())
        assert anon.status_code == 503
        assert anon.json() == {"status": "error"}
        assert detail.status_code == 503
        assert detail.json()["error"] == "NPG_API_TOKEN not configured"

    def test_healthy_body_never_contains_token(self, token_env, probe_ok):
        with self._client(278) as client:
            for headers in ({}, self._auth()):
                body = client.get("/health", headers=headers).json()
                assert "ng_test_token" not in str(body)
                assert "mcp_secret" not in str(body)

    def test_only_get_method(self, token_env, probe_ok):
        with self._client(278) as client:
            resp = client.post("/health")
        assert resp.status_code == 405

    def test_probe_is_cached_between_health_requests(self, monkeypatch):
        calls: list[int] = []

        def probe(timeout=3.0):
            calls.append(1)
            return True

        monkeypatch.setattr(main_mod, "_probe_npg", probe)
        monkeypatch.setenv("NPG_API_TOKEN", "ng_test_token")
        with self._client(278) as client:
            for _ in range(5):
                assert client.get("/health").status_code == 200
        assert len(calls) == 1, "repeated /health calls must reuse the cached probe"

    def test_probe_refreshes_after_ttl(self, monkeypatch):
        calls: list[int] = []

        def probe(timeout=3.0):
            calls.append(1)
            return True

        monkeypatch.setattr(main_mod, "_probe_npg", probe)
        monkeypatch.setenv("NPG_API_TOKEN", "ng_test_token")
        monkeypatch.setattr(main_mod, "_HEALTH_PROBE_TTL_SECONDS", 0.0)
        with self._client(278) as client:
            client.get("/health")
            client.get("/health")
        assert len(calls) == 2

    def test_probe_does_not_block_the_event_loop(self, monkeypatch):
        import asyncio
        import time as time_mod

        import httpx

        def slow_probe(timeout=3.0):
            time_mod.sleep(0.3)
            return True

        monkeypatch.setattr(main_mod, "_probe_npg", slow_probe)
        monkeypatch.setenv("NPG_API_TOKEN", "ng_test_token")

        async def scenario():
            app = main_mod._health_app(7)
            transport = httpx.ASGITransport(app=app)
            ticks = 0

            async def ticker():
                nonlocal ticks
                for _ in range(25):
                    await asyncio.sleep(0.01)
                    ticks += 1

            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                tick_task = asyncio.create_task(ticker())
                resp = await c.get("/health")
                await tick_task
            return resp, ticks

        resp, ticks = asyncio.run(scenario())
        assert resp.status_code == 200
        assert ticks >= 10, "event loop must keep running while the probe is in flight"


class TestHealthBypassesBearerAuth:
    """/health must work without MCP_API_TOKEN; all other paths must not."""

    def test_health_allowed_without_token(self, token_env, probe_ok):
        app = main_mod._bearer_auth_middleware(main_mod._health_app(278), "mcp_secret")
        with TestClient(app) as client:
            resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    def test_other_paths_still_require_token(self, token_env, probe_ok):
        app = main_mod._bearer_auth_middleware(main_mod._health_app(278), "mcp_secret")
        with TestClient(app) as client:
            missing = client.get("/mcp")
            with_token = client.get(
                "/mcp", headers={"Authorization": "Bearer mcp_secret"}
            )
        assert missing.status_code == 401
        # /mcp exists in the health app? It does not — 404 proves the request
        # PASSED auth (it reached the app), while 401 proves it was rejected.
        assert with_token.status_code == 404

    def test_empty_token_refuses_to_build_middleware(self):
        # Fail closed: an empty MCP_API_TOKEN is a configuration error, never
        # an "open mode".
        with pytest.raises(ValueError, match="MCP_API_TOKEN is required"):
            main_mod._bearer_auth_middleware(main_mod._health_app(278), "")

    def test_health_still_works_when_token_env_missing(self, monkeypatch, probe_ok):
        # The healthcheck container cannot carry MCP_API_TOKEN at all.
        monkeypatch.delenv("NPG_API_TOKEN", raising=False)
        monkeypatch.delenv("MCP_API_TOKEN", raising=False)
        app = main_mod._bearer_auth_middleware(main_mod._health_app(278), "mcp_secret")
        with TestClient(app) as client:
            # probe is faked healthy, but NPG_API_TOKEN is missing → 503 with
            # a minimal error body — still answered, still no 401.
            resp = client.get("/health")
        assert resp.status_code == 503
        assert resp.json() == {"status": "error"}


class TestHealthIsNotAnMCPTool:
    """The /health route must not appear in the MCP tool surface."""

    def test_health_not_registered_as_mcp_tool(self):
        names = {t.name for t in main_mod.mcp._tool_manager.list_tools()}
        assert "health" not in names
        assert not any("health" == n for n in names)

    def test_tool_count_unchanged(self):
        # 312 → 308: the 4 deprecated alias tools (npg_sync_nginx,
        # npg_reload_nginx, npg_test_nginx, npg_enable_waf_rule_by_host)
        # were removed; canonical replacements cover the same routes.
        # 308 → 309: npg_get_stack_features (report-only stack probe) added.
        # 309 → 313: the 4 read-only /traffic/* tools added (NPG v2.66.0).
        # 313 → 314: npg_bulk_export_proxy_hosts (bounded multi-host export).
        # 314 → 315: npg_bulk_update_proxy_hosts (one field set, many hosts).
        # 315 → 319: NPG v2.69.0 sync — npg_get_instance, npg_list_log_rules,
        # npg_get_log_rules, npg_update_log_rules (per-host access-log rules).
        # 319 → 320: npg_get_proxy_host_diagnosis (derived config diagnosis).
        # 320 → 321: npg_get_log_detail (NPG v2.70.0 log-row extra columns).
        names = main_mod.mcp._tool_manager.list_tools()
        # 321 → 324: NPG v2.71.0/2.71.1 sync — npg_get_error_pages,
        # npg_set_error_page, npg_reset_error_page (custom error pages).
        # 324 → 325: npg_get_proxy_hosts_diagnosis (fleet-wide diagnosis).
        # 325 → 330: NPG v2.74.0 sync — the two per-host maintenance tools and
        # the three shared maintenance-page tools.
        # 330 → 331: npg_bulk_probe_upstreams (fleet-wide reachability probe).
        # 331 → 332: npg_get_global_defaults_usage (NPG v2.75.0 sync).
        # 332 → 338: NPG v2.79.0 sync — npg_precheck_proxy_host,
        # npg_get_dashboard_attention, npg_get_proxy_host_monitor,
        # npg_update_proxy_host_monitor, npg_check_block,
        # npg_enable_proxy_host_https.
        # 338 → 348: NPG v3.0.0 sync — npg_get_protection_overview,
        # npg_update_proxy_host_protection, npg_add_proxy_host_priority_address,
        # npg_remove_proxy_host_priority_address, npg_add_trusted_address,
        # npg_remove_trusted_address, npg_get_exceptions,
        # npg_get_waf_observations, npg_get_waf_host_observation,
        # npg_add_waf_host_exclusions.
        assert len(names) == 348


class TestAccessLogRequestId:
    """_access_log_middleware emits a unique req=<id> per inbound request.

    The ID must appear in BOTH the inbound MCP request log line and — via the
    propagated ContextVar — the outbound NPG API log line, so container logs
    correlate them under concurrent clients. Outside a request (startup,
    stdio, health probe) the ContextVar stays empty and log lines carry no
    req= prefix.
    """

    @staticmethod
    def _make_app(do_api_call: bool):
        """Fake JSON-RPC app: performs one NPGClient.get inside the request
        context when do_api_call (mirroring how tool functions call
        _get_client), then returns 200 with a minimal body."""
        from respx import MockRouter

        async def _app(scope, receive, send):
            body = b""
            while True:
                msg = await receive()
                if msg["type"] == "http.request":
                    body += msg.get("body") or b""
                    if not msg.get("more_body"):
                        break
            payload = json.loads(body) if body else {}
            if do_api_call and payload.get("method") == "tools/call":
                with MockRouter() as router:
                    router.get("https://npg.test/api/v1/hosts").mock(
                        return_value=httpx.Response(200, json={"data": []})
                    )
                    client_mod.NPGClient(base_url="https://npg.test", token="t").get(
                        "/api/v1/hosts"
                    )
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": b"{}"})

        return _app

    @staticmethod
    def _make_receive(body: bytes):
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        return receive

    @staticmethod
    def _make_send():
        messages: list[dict] = []

        async def send(message: dict):
            messages.append(message)

        return send, messages

    @staticmethod
    def _request_body(n: int = 1) -> bytes:
        return json.dumps(
            {
                "jsonrpc": "2.0",
                "id": n,
                "method": "tools/call",
                "params": {"name": "npg_get_proxy_host", "arguments": {}},
            }
        ).encode()

    def test_request_id_in_both_log_lines(self, caplog):
        """A tools/call request logs one MCP line and one NPG line sharing the
        same unique req= prefix."""
        middleware = main_mod._access_log_middleware(self._make_app(do_api_call=True))
        import re

        import anyio

        with caplog.at_level(logging.INFO):
            send, _ = self._make_send()
            anyio.run(
                lambda: middleware(
                    {
                        "type": "http",
                        "method": "POST",
                        "path": "/mcp",
                        "client": ("10.0.0.1", 1234),
                    },
                    self._make_receive(self._request_body()),
                    send,
                )
            )

        records = [r for r in caplog.records if r.name.startswith("npg_mcp")]
        mcp_lines = [r.getMessage() for r in records if "MCP request" in r.getMessage()]
        npg_lines = [
            r.getMessage() for r in records if r.getMessage().startswith("NPG ")
        ]
        assert mcp_lines, "expected an MCP request log line"
        assert npg_lines, "expected an outbound NPG log line"
        mcp_req = re.search(r"req=(r-[0-9a-f]{8})", mcp_lines[0])
        npg_req = re.search(r"req=(r-[0-9a-f]{8})", npg_lines[0])
        assert mcp_req, f"MCP line missing req=: {mcp_lines[0]}"
        assert npg_req, f"NPG line missing req=: {npg_lines[0]}"
        assert mcp_req.group(1) == npg_req.group(1)
        # MCP line keeps tool name + client + status + duration fields.
        assert "tool=npg_get_proxy_host" in mcp_lines[0]
        assert "client=10.0.0.1" in mcp_lines[0]
        assert "-> 200 (" in mcp_lines[0]

    def test_ids_unique_across_requests(self, caplog):
        """Two sequential requests get different req= IDs."""
        middleware = main_mod._access_log_middleware(self._make_app(do_api_call=True))
        import re

        import anyio

        with caplog.at_level(logging.INFO):
            for n in (1, 2):
                send, _ = self._make_send()
                anyio.run(
                    lambda: middleware(
                        {
                            "type": "http",
                            "method": "POST",
                            "path": "/mcp",
                            "client": ("10.0.0.2", 5678),
                        },
                        self._make_receive(self._request_body(n)),
                        send,
                    )
                )

        mcp_ids = [
            re.search(r"req=(r-[0-9a-f]{8})", r.getMessage()).group(1)
            for r in caplog.records
            if r.name.startswith("npg_mcp") and "MCP request" in r.getMessage()
        ]
        assert len(mcp_ids) == 2
        assert mcp_ids[0] != mcp_ids[1]

    def test_contextvar_reset_after_request(self):
        """After a request completes, the ContextVar is back to empty."""
        middleware = main_mod._access_log_middleware(self._make_app(do_api_call=False))
        import anyio

        send, _ = self._make_send()
        anyio.run(
            lambda: middleware(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/mcp",
                    "client": ("10.0.0.3", 9999),
                },
                self._make_receive(b"{}"),
                send,
            )
        )
        # Both ContextVars (main + client) reset after the request.
        assert main_mod._request_id.get() == ""
        assert client_mod.get_request_id() == ""

    def test_new_request_id_format(self):
        rid = main_mod._new_request_id()
        import re

        assert re.fullmatch(r"r-[0-9a-f]{8}", rid)
        # Random per request — not derived from anything request-specific.
        assert main_mod._new_request_id() != rid


class TestAccessLogBufferCap:
    """The access-log tee buffers at most _LOG_BODY_CAP (64 KiB) per request."""

    @staticmethod
    async def _drive(body_parts: list[bytes]):
        received = bytearray()

        async def app(scope, receive, send):
            while True:
                msg = await receive()
                if msg["type"] == "http.request":
                    received.extend(msg.get("body") or b"")
                    if not msg.get("more_body"):
                        break
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        middleware = main_mod._access_log_middleware(app)
        messages = iter([
            {"type": "http.request", "body": part, "more_body": i < len(body_parts) - 1}
            for i, part in enumerate(body_parts)
        ])

        async def receive():
            return next(messages, {"type": "http.disconnect"})

        async def send(message):
            pass

        captured = {}
        orig = main_mod._request_note

        def fake_note(body):
            captured["len"] = len(body)
            return orig(body)

        main_mod._request_note = fake_note
        try:
            await middleware(
                {"type": "http", "method": "POST", "path": "/mcp",
                 "client": ("10.0.0.9", 1)},
                receive,
                send,
            )
        finally:
            main_mod._request_note = orig
        return bytes(received), captured["len"]

    def test_body_larger_than_cap_is_forwarded_but_not_buffered(self):
        import anyio

        received, buffered = anyio.run(
            self._drive, [b"x" * 100_000, b"y" * 60_000]
        )
        assert len(received) == 160_000, "app must still receive the full body"
        assert buffered == main_mod._LOG_BODY_CAP, "log tee must keep at most 64 KiB"


class TestRequestNoteSanitization:
    """Caller-controlled method/tool names cannot inject log lines."""

    def test_control_characters_are_stripped(self):
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "npg_get_proxy_host\nFAKE line\r\x00"},
        }).encode()
        note = main_mod._request_note(body)
        assert "\n" not in note and "\r" not in note and "\x00" not in note
        assert "tool=npg_get_proxy_host FAKE line" in note

    def test_rpc_method_is_sanitized(self):
        body = json.dumps({"method": "tools/list\r\nforged"}).encode()
        note = main_mod._request_note(body)
        assert "\n" not in note and "\r" not in note
        assert "rpc=tools/list forged" in note

    def test_long_name_is_capped(self):
        body = json.dumps(
            {"method": "tools/call", "params": {"name": "x" * 500}}
        ).encode()
        note = main_mod._request_note(body)
        assert len(note) <= len(" tool=") + main_mod._LOG_FIELD_MAX
