"""Unit tests for npg_get_server_info + the error-hint envelope.

Verifies, without any network access:
* ``_error_hint`` maps sanitized exceptions to the expected static hint
  (status classes 400/401/403/404/409/429/5xx, retries, transport, token,
  validation, default) — pure-function behavior,
* ``_error_result`` produces ``{"success": False, "error": ..., "hint": ...}``
  and never leaks upstream detail into the hint,
* ``npg_get_server_info`` composes NPG reachability/version/tool-count and
  degrades gracefully (success + ``npg_reachable: False``) when the NPG API
  is down,
* a sample of tools returns the hint key on failure (shape is additive).

Monkeypatches ``npg_mcp.main._get_client`` with a fake so no HTTP happens.
"""

from __future__ import annotations

import asyncio

import npg_mcp.client as client_mod
import npg_mcp.main as main_mod
import npg_mcp.toolsets as toolsets


def _run(coro):
    return asyncio.run(coro)


class _DownClient:
    """Fake client whose GET always fails (NPG unreachable)."""

    def get(self, path, params=None):
        raise client_mod.NPGError("NPG API request failed")


class _HealthyClient:
    """Fake client returning a /health/detailed payload."""

    def get(self, path, params=None):
        return {"version": "2.55.0", "uptime_seconds": 1, "database": {}}


class TestErrorHintMapping:
    def test_http_400(self):
        e = client_mod.NPGError("NPG API returned HTTP 400", "domain_names is required")
        assert main_mod._error_hint(e) == main_mod._ERROR_HINT_400

    def test_http_401_403(self):
        for status in (401, 403):
            e = client_mod.NPGError(f"NPG API returned HTTP {status}", "")
            assert main_mod._error_hint(e) == main_mod._ERROR_HINT_401_403

    def test_http_404(self):
        e = client_mod.NPGError("NPG API returned HTTP 404", "")
        assert main_mod._error_hint(e) == main_mod._ERROR_HINT_404

    def test_http_409(self):
        e = client_mod.NPGError("NPG API returned HTTP 409", "")
        assert main_mod._error_hint(e) == main_mod._ERROR_HINT_409

    def test_http_429(self):
        e = client_mod.NPGError("NPG API returned HTTP 429", "")
        assert main_mod._error_hint(e) == main_mod._ERROR_HINT_429

    def test_http_5xx(self):
        for status in (500, 502, 503):
            e = client_mod.NPGError(f"NPG API returned HTTP {status}", "")
            assert main_mod._error_hint(e) == main_mod._ERROR_HINT_5XX

    def test_retries_exhausted(self):
        e = client_mod.NPGError("NPG API request failed after retries")
        assert main_mod._error_hint(e) == main_mod._ERROR_HINT_RETRIES

    def test_transport_failure(self):
        e = client_mod.NPGError("NPG API request failed")
        assert main_mod._error_hint(e) == main_mod._ERROR_HINT_TRANSPORT

    def test_missing_token(self):
        e = RuntimeError("NPG_API_TOKEN environment variable not set.")
        assert main_mod._error_hint(e) == main_mod._ERROR_HINT_TOKEN

    def test_validation_error(self):
        for e in (
            ValueError("host_id is required (got: empty string)"),
            TypeError("bad"),
        ):
            assert main_mod._error_hint(e) == main_mod._ERROR_HINT_INPUT

    def test_default_fallback(self):
        e = RuntimeError("something entirely unexpected")
        assert main_mod._error_hint(e) == main_mod._ERROR_HINT_DEFAULT

    def test_hints_never_contain_upstream_detail(self):
        # The sanitized detail ("upstream secret text") must NOT appear in any
        # hint — hints are static strings keyed by status class only.
        e = client_mod.NPGError("NPG API returned HTTP 400", "upstream secret text")
        result = main_mod._error_result(e)
        assert "upstream secret text" in result["error"]  # detail lives in error only
        assert "upstream secret text" not in result["hint"]


class TestErrorResultShape:
    def test_shape_is_additive(self):
        result = main_mod._error_result(
            client_mod.NPGError("NPG API returned HTTP 404")
        )
        assert result["success"] is False
        assert result["error"] == "NPG API returned HTTP 404"
        assert isinstance(result["hint"], str) and result["hint"]
        assert set(result) == {"success", "error", "hint"}

    def test_sample_tools_emit_hint_on_failure(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_get_client", lambda: _DownClient())
        host_result = _run(main_mod.npg_get_proxy_host("not-a-real-host-id"))
        assert host_result["success"] is False
        assert host_result["hint"]
        list_result = _run(main_mod.npg_list_proxy_hosts())
        assert list_result["success"] is False
        assert list_result["hint"]
        status_result = _run(main_mod.npg_get_status())
        assert status_result["success"] is False
        assert status_result["hint"]


class TestServerInfo:
    def test_success_with_healthy_npg(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_get_client", lambda: _HealthyClient())
        result = _run(main_mod.npg_get_server_info())
        assert result["success"] is True
        data = result["data"]
        assert data["npg_version"] == "2.55.0"
        assert data["npg_reachable"] is True
        assert data["mcp_tool_count"] == len(main_mod.mcp._tool_manager.list_tools())
        assert data["mcp_tool_count"] > 0
        assert isinstance(data["npg_dry_run"], bool)
        assert "api_base_url" in data and data["api_base_url"]

    def test_degrades_gracefully_when_npg_down(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_get_client", lambda: _DownClient())
        result = _run(main_mod.npg_get_server_info())
        assert result["success"] is True
        data = result["data"]
        assert data["npg_version"] is None
        assert data["npg_reachable"] is False
        assert data["mcp_tool_count"] > 0

    def test_no_required_params(self):
        import inspect
        sig = inspect.signature(main_mod.npg_get_server_info)
        # Every parameter is optional: None-defaulted query params plus the
        # result-cap escape hatch (`expand: bool = False`).
        assert all(
            p.default is not inspect.Parameter.empty
            or p.kind == inspect.Parameter.VAR_KEYWORD
            for p in sig.parameters.values()
        )


# ── Tool-tier visibility ─────────────────────────────────────────────────
# Every expected count is DERIVED from toolsets.tier_allowed() over the
# discovered name set — never pinned to a literal. Pinning is how this project
# has previously shipped tier drift (the read tier grew an allowlist and a
# hardcoded 148 in a test disagreed with the server).


class TestServerInfoTierReport:
    def test_default_level_when_env_unset(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_get_client", lambda: _HealthyClient())
        monkeypatch.delenv(toolsets.LEVEL_ENV, raising=False)
        data = _run(main_mod.npg_get_server_info())["data"]
        assert data["tool_tier"] == toolsets.DEFAULT_LEVEL
        assert data["tool_tier_source"] == "default"
        names = toolsets._discover_tool_names()
        assert data["tools_by_tier"] == {
            level: len(toolsets.tier_allowed(names, level))
            for level in toolsets.VALID_LEVELS
        }
        # full is the default level: nothing is hidden, so no name list ever.
        assert set(data["tools_hidden_names"] or []) == set()
        assert data["tools_hidden_by_tier"] == 0

    def test_counts_and_hidden_set_are_derived_per_level(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_get_client", lambda: _HealthyClient())
        names = toolsets._discover_tool_names()
        for level in toolsets.VALID_LEVELS:
            monkeypatch.setenv(toolsets.LEVEL_ENV, level)
            result = _run(main_mod.npg_get_server_info())
            assert result["success"] is True
            data = result["data"]
            allowed = toolsets.tier_allowed(names, level)
            assert data["tool_tier"] == level
            assert data["tool_tier_source"] == "env"
            assert data["tools_by_tier"][level] == len(allowed)
            assert data["tools_hidden_by_tier"] == len(names) - len(allowed)
            # Counts are always present; the (unbounded) name list is opt-in.
            assert data["tools_hidden_names"] is None

    def test_expand_lists_exactly_the_hidden_names(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_get_client", lambda: _HealthyClient())
        for level in ("read", "standard"):
            monkeypatch.setenv(toolsets.LEVEL_ENV, level)
            names = toolsets._discover_tool_names()
            hidden = sorted(names - toolsets.tier_allowed(names, level))
            data = _run(main_mod.npg_get_server_info(expand=True))["data"]
            assert data["tools_hidden_names"] == hidden
            assert len(data["tools_hidden_names"]) == data["tools_hidden_by_tier"]
            # Every reported name is genuinely absent from the tier.
            assert set(data["tools_hidden_names"]).isdisjoint(
                toolsets.tier_allowed(names, level)
            )
            # Sanity: the read tier really is the narrower one.
            if level == "read":
                assert data["tools_hidden_by_tier"] > len(
                    names - toolsets.tier_allowed(names, "standard")
                )

    def test_expand_returns_no_list_when_nothing_is_hidden(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_get_client", lambda: _HealthyClient())
        monkeypatch.setenv(toolsets.LEVEL_ENV, "full")
        data = _run(main_mod.npg_get_server_info(expand=True))["data"]
        assert data["tools_hidden_by_tier"] == 0
        # Empty list → None keeps the expanded response byte-identical to the
        # compact one when there is nothing to report.
        assert data["tools_hidden_names"] is None

    def test_unknown_env_value_reports_env_invalid(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_get_client", lambda: _HealthyClient())
        monkeypatch.setenv(toolsets.LEVEL_ENV, "verbose")
        data = _run(main_mod.npg_get_server_info())["data"]
        # resolve_level() falls back to full; the source key says why, so an
        # agent can tell "deliberately full" from "typo in .env".
        assert data["tool_tier"] == toolsets.DEFAULT_LEVEL
        assert data["tool_tier_source"] == "env_invalid"

    def test_blank_and_padded_env_values(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_get_client", lambda: _HealthyClient())
        monkeypatch.setenv(toolsets.LEVEL_ENV, "   ")
        data = _run(main_mod.npg_get_server_info())["data"]
        assert data["tool_tier"] == toolsets.DEFAULT_LEVEL
        assert data["tool_tier_source"] == "default"

        monkeypatch.setenv(toolsets.LEVEL_ENV, "  Read ")
        data = _run(main_mod.npg_get_server_info())["data"]
        assert data["tool_tier"] == "read"
        assert data["tool_tier_source"] == "env"

    def test_discovery_failure_degrades_to_none_not_zero(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_get_client", lambda: _HealthyClient())
        monkeypatch.setattr(toolsets, "_discover_tool_names", lambda: set())
        result = _run(main_mod.npg_get_server_info())
        # The diagnostic tool must never error out on broken state.
        assert result["success"] is True
        data = result["data"]
        assert data["tools_by_tier"] is None
        assert data["tools_hidden_by_tier"] is None
        assert data["tools_hidden_names"] is None

    def test_zero_arg_response_stays_small(self, monkeypatch):
        import json

        monkeypatch.setattr(main_mod, "_get_client", lambda: _HealthyClient())
        monkeypatch.setenv(toolsets.LEVEL_ENV, "read")
        result = _run(main_mod.npg_get_server_info())
        size = len(json.dumps(result, ensure_ascii=False, default=str))
        # Compact shape: counts only. The hidden-name list is ~5 KB at the read
        # tier, so this guards the "don't bloat every call" decision.
        assert size < 1000, f"compact response grew to {size} chars"

    def test_counts_stay_consistent_with_the_classifier(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_get_client", lambda: _HealthyClient())
        monkeypatch.delenv(toolsets.LEVEL_ENV, raising=False)
        # No NPG_TOOL_SCOPE_FILTER in the test process, so the registered count
        # must equal the classifier's count for the running level. A mismatch
        # here would mean the tier snapshot and the served surface disagree.
        result = _run(main_mod.npg_get_server_info())
        data = result["data"]
        assert data["mcp_tool_count"] == data["tools_by_tier"][data["tool_tier"]]


class TestExpandReachesTheBody:
    """The served path must honour ``expand`` even though the cap wrapper pops it."""

    def test_expand_through_served_tool_surface(self, monkeypatch):
        from npg_mcp import resultcap

        monkeypatch.setattr(main_mod, "_get_client", lambda: _HealthyClient())
        monkeypatch.setenv(toolsets.LEVEL_ENV, "read")
        resultcap.instrument_tools(main_mod.mcp)
        tool = next(
            t
            for t in asyncio.run(main_mod.mcp.list_tools())
            if t.name == "npg_get_server_info"
        )
        names = toolsets._discover_tool_names()
        hidden = sorted(names - toolsets.tier_allowed(names, "read"))

        compact = asyncio.run(
            main_mod.mcp._tool_manager.call_tool("npg_get_server_info", {})
        )
        assert compact["data"]["tools_hidden_names"] is None
        assert compact["data"]["tools_hidden_by_tier"] == len(hidden)

        expanded = asyncio.run(
            main_mod.mcp._tool_manager.call_tool(
                "npg_get_server_info", {"expand": True}
            )
        )
        assert expanded["data"]["tools_hidden_names"] == hidden
        # expand is a flag for the server, never an upstream query parameter.
        assert "expand" not in compact["data"]
        # Schema still advertises the parameter (clients must be able to ask).
        assert "expand" in tool.inputSchema.get("properties", {})


class TestServerIdentity:
    """``initialize``→``serverInfo`` must identify npg-mcp, not the MCP SDK.

    FastMCP has no ``version=`` parameter and does not forward one to the
    low-level server, so the SDK used to fall back to ``pkg_version("mcp")``
    and every client saw the *SDK's* version instead of this build's.
    """

    def test_lowlevel_server_version_is_our_package_version(self):
        from importlib.metadata import version as dist_version

        options = main_mod.mcp._mcp_server.create_initialization_options()
        assert options.server_name == "npg-mcp"
        assert options.server_version == dist_version("npg-mcp")

    def test_version_is_not_the_mcp_sdk_version(self):
        from importlib.metadata import version as dist_version

        sdk = dist_version("mcp")
        ours = dist_version("npg-mcp")
        options = main_mod.mcp._mcp_server.create_initialization_options()
        if sdk != ours:
            assert options.server_version != sdk

    def test_package_version_degrades_to_unknown(self, monkeypatch):
        import importlib.metadata

        def _boom(name):
            raise importlib.metadata.PackageNotFoundError(name)

        monkeypatch.setattr(importlib.metadata, "version", _boom)
        assert main_mod._package_version() == "unknown"

