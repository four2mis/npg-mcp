"""Unit tests for scoped WAF / exploit-rule exclusion parameters.

Verifies, without any network access (recording fake client), that the new
upstream scoping fields are wired exactly and only when requested:

WAF per-host disable (POST /waf/hosts/{id}/rules/{ruleId}/disable):
* ``scope_type`` + ``scope_value`` + ``reason``/``rule_category``/
  ``rule_description`` land in the JSON BODY (never query params),
* an omitted/blank scope sends NO body at all (byte-identical regression),
* a bad ``scope_type``, a ``scope_value`` without a ``scope_type``, a
  non-empty ``scope_value`` on the ``host`` scope, a missing ``scope_value``
  for ``uri``/``param``, and a ``uri`` value without a leading ``/`` are all
  rejected client-side with the standard ``{"success": False, "error"}``
  envelope and NO API call.

WAF per-host enable (DELETE .../disable):
* ``scope_type``/``scope_value`` are sent as QUERY PARAMS when given,
* omitting them sends no params (removes every exclusion — regression).

Exploit-rule exclusions (POST .../exclude, POST .../global-exclude and the two
DELETE counterparts):
* ``uri_pattern``/``reason`` go in the POST body; a blank/whitespace-only
  ``uri_pattern`` is dropped (upstream treats it as absent),
* the DELETE routes take ``uri_pattern`` as a query param, omitted = None.

Monkeypatches ``npg_mcp.main._get_client`` with a recording fake so the tools'
real code paths run end to end.
"""

from __future__ import annotations

import asyncio

import pytest

import npg_mcp.main as main_mod

HOST = "11111111-1111-1111-1111-111111111111"
RULE = "22222222-2222-2222-2222-222222222222"
CRS = "942100"
WAF_DISABLE = f"/waf/hosts/{HOST}/rules/{CRS}/disable"
EXCL_HOST = f"/exploit-rules/hosts/{HOST}/rules/{RULE}/exclude"
EXCL_GLOBAL = f"/exploit-rules/{RULE}/global-exclude"


class _RecordingClient:
    """Fake NPGClient recording every (method, path, body, params) call."""

    def __init__(self, post_response=None, get_response=None):
        self.calls = []
        if post_response is None:
            post_response = {"created": True}
        self._post_response = post_response
        self._get_response = get_response

    def get(self, path, params=None):
        self.calls.append(("GET", path, None, params))
        return self._get_response

    def post(self, path, body=None, params=None):
        self.calls.append(("POST", path, body, params))
        return self._post_response

    def put(self, path, body=None, params=None):
        self.calls.append(("PUT", path, body, params))
        return {"updated": True}

    def delete(self, path, params=None):
        self.calls.append(("DELETE", path, None, params))
        return None


@pytest.fixture
def recording(monkeypatch):
    client = _RecordingClient()
    monkeypatch.setattr(main_mod, "_get_client", lambda: client)
    return client


def _run(coro):
    return asyncio.run(coro)


def _call_of(recording, method, path_fragment):
    for m, path, body, params in recording.calls:
        if m == method and path_fragment in path:
            return body, params
    raise AssertionError(f"no {method} call matching {path_fragment}")


class TestDisableWafRule:
    def test_unscoped_sends_no_body_regression(self, recording):
        result = _run(main_mod.npg_disable_waf_rule(host_id=HOST, rule_id=CRS))
        assert result["success"] is True
        body, params = _call_of(recording, "POST", WAF_DISABLE)
        assert body is None
        assert params is None

    def test_blank_scope_strings_are_unset(self, recording):
        result = _run(main_mod.npg_disable_waf_rule(
            host_id=HOST, rule_id=CRS, scope_type="", scope_value="  ", reason=""))
        assert result["success"] is True
        body, _ = _call_of(recording, "POST", f"/rules/{CRS}/disable")
        assert body is None

    def test_uri_scope_and_reason_in_body(self, recording):
        result = _run(main_mod.npg_disable_waf_rule(
            host_id=HOST, rule_id=CRS,
            scope_type="uri", scope_value="/api", reason="api probe"))
        assert result["success"] is True
        body, params = _call_of(recording, "POST", f"/rules/{CRS}/disable")
        assert body == {
            "scope_type": "uri", "scope_value": "/api", "reason": "api probe",
        }
        assert params is None

    def test_param_scope(self, recording):
        result = _run(main_mod.npg_disable_waf_rule(
            host_id=HOST, rule_id=CRS, scope_type="param", scope_value="q"))
        assert result["success"] is True
        body, _ = _call_of(recording, "POST", f"/rules/{CRS}/disable")
        assert body == {"scope_type": "param", "scope_value": "q"}

    def test_host_scope_without_value_and_all_metadata(self, recording):
        result = _run(main_mod.npg_disable_waf_rule(
            host_id=HOST, rule_id=CRS, scope_type="host",
            reason="r", rule_category="c", rule_description="d"))
        assert result["success"] is True
        body, _ = _call_of(recording, "POST", f"/rules/{CRS}/disable")
        assert body == {
            "scope_type": "host", "reason": "r",
            "rule_category": "c", "rule_description": "d",
        }

    def test_invalid_scope_type_rejected_before_api(self, recording):
        result = _run(main_mod.npg_disable_waf_rule(
            host_id=HOST, rule_id=CRS, scope_type="bogus", scope_value="/api"))
        assert result["success"] is False
        assert "scope_type" in result["error"]
        assert "host, param, uri" in result["error"]
        assert "hint" in result
        assert recording.calls == []

    def test_scope_value_without_scope_type_rejected(self, recording):
        result = _run(main_mod.npg_disable_waf_rule(
            host_id=HOST, rule_id=CRS, scope_value="/api"))
        assert result["success"] is False
        assert "scope_type" in result["error"]
        assert recording.calls == []

    def test_host_scope_with_value_rejected(self, recording):
        result = _run(main_mod.npg_disable_waf_rule(
            host_id=HOST, rule_id=CRS, scope_type="host", scope_value="/api"))
        assert result["success"] is False
        assert "scope_value" in result["error"]
        assert recording.calls == []

    def test_uri_scope_without_value_rejected(self, recording):
        result = _run(main_mod.npg_disable_waf_rule(
            host_id=HOST, rule_id=CRS, scope_type="uri"))
        assert result["success"] is False
        assert "scope_value" in result["error"]
        assert recording.calls == []

    def test_uri_scope_value_must_start_with_slash(self, recording):
        result = _run(main_mod.npg_disable_waf_rule(
            host_id=HOST, rule_id=CRS, scope_type="uri", scope_value="api"))
        assert result["success"] is False
        assert "starting with '/'" in result["error"]
        assert recording.calls == []


class TestEnableWafRule:
    def test_unscoped_sends_no_params_regression(self, recording):
        result = _run(main_mod.npg_enable_waf_rule(host_id=HOST, rule_id=CRS))
        assert result["success"] is True
        _body, params = _call_of(recording, "DELETE", WAF_DISABLE)
        assert params is None

    def test_uri_scope_sent_as_query_params(self, recording):
        result = _run(main_mod.npg_enable_waf_rule(
            host_id=HOST, rule_id=CRS, scope_type="uri", scope_value="/api"))
        assert result["success"] is True
        _body, params = _call_of(recording, "DELETE", f"/rules/{CRS}/disable")
        assert params == {"scope_type": "uri", "scope_value": "/api"}

    def test_host_scope_sends_only_scope_type(self, recording):
        result = _run(main_mod.npg_enable_waf_rule(
            host_id=HOST, rule_id=CRS, scope_type="host"))
        assert result["success"] is True
        _body, params = _call_of(recording, "DELETE", f"/rules/{CRS}/disable")
        assert params == {"scope_type": "host"}

    def test_invalid_scope_type_rejected(self, recording):
        result = _run(main_mod.npg_enable_waf_rule(
            host_id=HOST, rule_id=CRS, scope_type="bogus"))
        assert result["success"] is False
        assert "scope_type" in result["error"]
        assert recording.calls == []


class TestExploitRuleExclusions:
    def test_host_exclude_scoped(self, recording):
        result = _run(main_mod.npg_exclude_exploit_rule_from_host(
            host_id=HOST, rule_id=RULE, uri_pattern="^/api/v1/", reason="test"))
        assert result["success"] is True
        body, params = _call_of(recording, "POST", EXCL_HOST)
        assert body == {"uri_pattern": "^/api/v1/", "reason": "test"}
        assert params is None

    def test_host_exclude_rule_wide_regression(self, recording):
        result = _run(main_mod.npg_exclude_exploit_rule_from_host(
            host_id=HOST, rule_id=RULE))
        assert result["success"] is True
        body, params = _call_of(recording, "POST", f"/rules/{RULE}/exclude")
        assert body is None
        assert params is None

    def test_host_exclude_blank_pattern_dropped(self, recording):
        result = _run(main_mod.npg_exclude_exploit_rule_from_host(
            host_id=HOST, rule_id=RULE, uri_pattern="   ", reason="why"))
        assert result["success"] is True
        body, _ = _call_of(recording, "POST", f"/rules/{RULE}/exclude")
        assert body == {"reason": "why"}

    def test_global_exclude_scoped(self, recording):
        result = _run(main_mod.npg_global_exclude_exploit_rule(
            rule_id=RULE, uri_pattern="^/health", reason="probe"))
        assert result["success"] is True
        body, params = _call_of(recording, "POST", EXCL_GLOBAL)
        assert body == {"uri_pattern": "^/health", "reason": "probe"}
        assert params is None

    def test_global_exclude_rule_wide_regression(self, recording):
        result = _run(main_mod.npg_global_exclude_exploit_rule(rule_id=RULE))
        assert result["success"] is True
        body, params = _call_of(recording, "POST", EXCL_GLOBAL)
        assert body is None
        assert params is None

    def test_host_remove_scoped_sends_uri_pattern_param(self, recording):
        result = _run(main_mod.npg_remove_exploit_rule_exclusion_from_host(
            host_id=HOST, rule_id=RULE, uri_pattern="^/api/v1/"))
        assert result["success"] is True
        _body, params = _call_of(recording, "DELETE", EXCL_HOST)
        assert params == {"uri_pattern": "^/api/v1/"}

    def test_host_remove_unscoped_sends_no_params(self, recording):
        result = _run(main_mod.npg_remove_exploit_rule_exclusion_from_host(
            host_id=HOST, rule_id=RULE))
        assert result["success"] is True
        _body, params = _call_of(recording, "DELETE", f"/rules/{RULE}/exclude")
        assert params is None

    def test_host_remove_blank_pattern_is_unscoped(self, recording):
        result = _run(main_mod.npg_remove_exploit_rule_exclusion_from_host(
            host_id=HOST, rule_id=RULE, uri_pattern="  "))
        assert result["success"] is True
        _body, params = _call_of(recording, "DELETE", f"/rules/{RULE}/exclude")
        assert params is None

    def test_global_remove_scoped_sends_uri_pattern_param(self, recording):
        result = _run(main_mod.npg_remove_exploit_rule_global_exclusion(
            rule_id=RULE, uri_pattern="^/health"))
        assert result["success"] is True
        _body, params = _call_of(recording, "DELETE", EXCL_GLOBAL)
        assert params == {"uri_pattern": "^/health"}

    def test_global_remove_unscoped_sends_no_params(self, recording):
        result = _run(main_mod.npg_remove_exploit_rule_global_exclusion(rule_id=RULE))
        assert result["success"] is True
        _body, params = _call_of(recording, "DELETE", EXCL_GLOBAL)
        assert params is None
