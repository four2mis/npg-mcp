"""Unit tests for the NPG v3.0.0 sync tools and parameter additions.

No network access — a recording fake client replaces the NPG API.

* npg_get_protection_overview: GET /proxy-hosts/protection.
* npg_update_proxy_host_protection: route + body for the four ways
  (use_default / level / values / waf alone) and the client-side rejections
  that mirror upstream ChangeProtectionRequest.Validate (two ways at once, no
  way at all, block_exploits without use_default, values mixed with host_ids,
  an incomplete stored-protection object).
* npg_add_proxy_host_priority_address / npg_remove_proxy_host_priority_address:
  POST body {"address"}, DELETE with a JSON body {"address"}.
* npg_add_trusted_address / npg_remove_trusted_address: POST/DELETE
  /system-settings/trusted-addresses, 200 settings vs 204 empty handling.
* npg_get_exceptions, npg_get_waf_observations, npg_get_waf_host_observation.
* npg_add_waf_host_exclusions: body + scope validation.
* npg_list_proxy_hosts: the new `protection` query filter.
"""

from __future__ import annotations

import asyncio

import pytest

import npg_mcp.main as main_mod

UUID = "615aabe5-c513-4db5-9196-c24b604716b2"
UUID2 = "1f0de3c0-2b6c-4f3e-9d33-6f0c2d4b8a11"

STORED = {
    "block_exploits": True,
    "waf_use_global": False,
    "waf_enabled": True,
    "waf_mode": "detection",
    "waf_paranoia_level": 1,
    "waf_anomaly_threshold": 5,
}


class _RecordingClient:
    def __init__(self, post_response=None, delete_response=None):
        self.calls = []
        self._post_response = post_response
        self._delete_response = delete_response

    def get(self, path, params=None):
        self.calls.append(("GET", path, params, None))
        return {"ok": True}

    def post(self, path, body=None, params=None):
        self.calls.append(("POST", path, params, body))
        return self._post_response

    def put(self, path, body=None, params=None):
        self.calls.append(("PUT", path, params, body))
        return {"ok": True}

    def delete(self, path, params=None, body=None):
        self.calls.append(("DELETE", path, params, body))
        return self._delete_response


@pytest.fixture
def recording(monkeypatch):
    client = _RecordingClient()
    monkeypatch.setattr(main_mod, "_get_client", lambda: client)
    return client


def _run(coro):
    return asyncio.run(coro)


def _last(recording):
    return recording.calls[-1]


class TestProtectionTools:
    def test_overview_get(self, recording):
        _run(main_mod.npg_get_protection_overview())
        m, path, _p, _b = _last(recording)
        assert (m, path) == ("GET", "/api/v1/proxy-hosts/protection")

    def test_change_level(self, recording):
        _run(
            main_mod.npg_update_proxy_host_protection(
                host_ids=[UUID], level="normal"
            )
        )
        m, path, _p, body = _last(recording)
        assert (m, path) == ("PUT", "/api/v1/proxy-hosts/protection")
        assert body == {"host_ids": [UUID], "level": "normal"}

    def test_change_use_default_with_block_exploits(self, recording):
        _run(
            main_mod.npg_update_proxy_host_protection(
                host_ids=[UUID, UUID2], use_default=True, block_exploits=True
            )
        )
        _m, _path, _p, body = _last(recording)
        assert body == {
            "host_ids": [UUID, UUID2],
            "use_default": True,
            "block_exploits": True,
        }

    def test_change_waf_alone_keeps_rest(self, recording):
        _run(
            main_mod.npg_update_proxy_host_protection(
                host_ids=[UUID], waf="blocking", dry_run=True
            )
        )
        _m, _path, _p, body = _last(recording)
        assert body == {"host_ids": [UUID], "waf": "blocking", "dry_run": True}

    def test_change_values_undo_names_its_hosts(self, recording):
        _run(
            main_mod.npg_update_proxy_host_protection(
                values={UUID: STORED}, expected={UUID: STORED}
            )
        )
        _m, _path, _p, body = _last(recording)
        assert body == {"values": {UUID: STORED}, "expected": {UUID: STORED}}
        assert "host_ids" not in body

    def test_two_ways_rejected(self, recording):
        res = _run(
            main_mod.npg_update_proxy_host_protection(
                host_ids=[UUID], level="normal", use_default=True
            )
        )
        assert res["success"] is False
        assert "exactly one" in res["error"]
        assert recording.calls == []

    def test_no_way_rejected(self, recording):
        res = _run(main_mod.npg_update_proxy_host_protection(host_ids=[UUID]))
        assert res["success"] is False
        assert recording.calls == []

    def test_block_exploits_without_use_default_rejected(self, recording):
        res = _run(
            main_mod.npg_update_proxy_host_protection(
                host_ids=[UUID], level="normal", block_exploits=True
            )
        )
        assert res["success"] is False
        assert "block_exploits only goes with use_default" in res["error"]
        assert recording.calls == []

    def test_values_with_host_ids_rejected(self, recording):
        res = _run(
            main_mod.npg_update_proxy_host_protection(
                host_ids=[UUID], values={UUID: STORED}
            )
        )
        assert res["success"] is False
        assert "values name their hosts themselves" in res["error"]
        assert recording.calls == []

    def test_missing_stored_key_rejected(self, recording):
        bad = dict(STORED)
        del bad["waf_mode"]
        res = _run(main_mod.npg_update_proxy_host_protection(values={UUID: bad}))
        assert res["success"] is False
        assert "waf_mode" in res["error"]
        assert recording.calls == []

    def test_out_of_range_stored_value_rejected(self, recording):
        bad = dict(STORED, waf_paranoia_level=9)
        res = _run(main_mod.npg_update_proxy_host_protection(values={UUID: bad}))
        assert res["success"] is False
        assert "waf_paranoia_level" in res["error"]
        assert recording.calls == []

    def test_expected_without_values_rejected(self, recording):
        res = _run(
            main_mod.npg_update_proxy_host_protection(
                host_ids=[UUID], level="normal", expected={UUID: STORED}
            )
        )
        assert res["success"] is False
        assert "expected goes with values" in res["error"]
        assert recording.calls == []

    def test_host_ids_required_without_values(self, recording):
        res = _run(main_mod.npg_update_proxy_host_protection(level="normal"))
        assert res["success"] is False
        assert "host_ids is required" in res["error"]
        assert recording.calls == []

    def test_invalid_level_rejected(self, recording):
        res = _run(
            main_mod.npg_update_proxy_host_protection(host_ids=[UUID], level="custom")
        )
        assert res["success"] is False
        assert "invalid level" in res["error"]
        assert recording.calls == []


class TestPriorityAddressTools:
    def test_add_posts_address(self, recording):
        _run(
            main_mod.npg_add_proxy_host_priority_address(
                host_id=UUID, address="192.0.2.24"
            )
        )
        m, path, _p, body = _last(recording)
        assert (m, path) == ("POST", f"/api/v1/proxy-hosts/{UUID}/priority-addresses")
        assert body == {"address": "192.0.2.24"}

    def test_remove_deletes_with_body(self, recording):
        res = _run(
            main_mod.npg_remove_proxy_host_priority_address(
                host_id=UUID, address="home.example.com"
            )
        )
        m, path, _p, body = _last(recording)
        assert (m, path) == ("DELETE", f"/api/v1/proxy-hosts/{UUID}/priority-addresses")
        assert body == {"address": "home.example.com"}
        # 204 -> a message, never data: null
        assert res["success"] is True and "message" in res

    def test_blank_address_rejected(self, recording):
        res = _run(
            main_mod.npg_add_proxy_host_priority_address(host_id=UUID, address="  ")
        )
        assert res["success"] is False
        assert recording.calls == []


class TestTrustedAddressTools:
    def test_add_returns_settings_object_on_200(self, monkeypatch):
        client = _RecordingClient(post_response={"global_trusted_ips": "192.0.2.24"})
        monkeypatch.setattr(main_mod, "_get_client", lambda: client)
        res = _run(main_mod.npg_add_trusted_address("192.0.2.24"))
        m, path, _p, body = client.calls[-1]
        assert (m, path) == ("POST", "/api/v1/system-settings/trusted-addresses")
        assert body == {"address": "192.0.2.24"}
        assert res["success"] is True
        assert res["data"] == {"global_trusted_ips": "192.0.2.24"}

    def test_add_already_present_204_returns_message(self, recording):
        res = _run(main_mod.npg_add_trusted_address("192.0.2.24"))
        assert res["success"] is True
        assert "message" in res and "data" not in res

    def test_remove_deletes_with_body_and_message(self, recording):
        res = _run(main_mod.npg_remove_trusted_address("192.0.2.24"))
        m, path, _p, body = _last(recording)
        assert (m, path) == ("DELETE", "/api/v1/system-settings/trusted-addresses")
        assert body == {"address": "192.0.2.24"}
        assert res["success"] is True and "message" in res

    def test_blank_address_rejected(self, recording):
        res = _run(main_mod.npg_remove_trusted_address(""))
        assert res["success"] is False
        assert recording.calls == []


class TestExceptionsAndObservations:
    def test_exceptions_get(self, recording):
        _run(main_mod.npg_get_exceptions())
        m, path, _p, _b = _last(recording)
        assert (m, path) == ("GET", "/api/v1/exceptions")

    def test_observations_get(self, recording):
        _run(main_mod.npg_get_waf_observations())
        m, path, _p, _b = _last(recording)
        assert (m, path) == ("GET", "/api/v1/waf/observations")

    def test_host_observation_get(self, recording):
        _run(main_mod.npg_get_waf_host_observation(host_id=UUID))
        m, path, _p, _b = _last(recording)
        assert (m, path) == ("GET", f"/api/v1/waf/hosts/{UUID}/observation")


class TestAddWafHostExclusions:
    def test_body_with_scope(self, recording):
        _run(
            main_mod.npg_add_waf_host_exclusions(
                host_id=UUID,
                rule_ids=[941100, 941160],
                scope_type="uri",
                scope_value="/api/upload",
                reason="ordinary use",
            )
        )
        m, path, _p, body = _last(recording)
        assert (m, path) == ("POST", f"/api/v1/waf/hosts/{UUID}/exclusions")
        assert body == {
            "rule_ids": [941100, 941160],
            "scope_type": "uri",
            "scope_value": "/api/upload",
            "reason": "ordinary use",
        }

    def test_host_wide_default_omits_scope(self, recording):
        _run(main_mod.npg_add_waf_host_exclusions(host_id=UUID, rule_ids=[941100]))
        _m, _path, _p, body = _last(recording)
        assert body == {"rule_ids": [941100]}

    def test_empty_rule_ids_rejected(self, recording):
        res = _run(main_mod.npg_add_waf_host_exclusions(host_id=UUID, rule_ids=[]))
        assert res["success"] is False
        assert recording.calls == []

    def test_more_than_50_rules_rejected(self, recording):
        res = _run(
            main_mod.npg_add_waf_host_exclusions(
                host_id=UUID, rule_ids=list(range(1, 52))
            )
        )
        assert res["success"] is False
        assert "1 to 50" in res["error"]
        assert recording.calls == []

    def test_bad_scope_rejected(self, recording):
        res = _run(
            main_mod.npg_add_waf_host_exclusions(
                host_id=UUID, rule_ids=[941100], scope_type="uri", scope_value="api"
            )
        )
        assert res["success"] is False
        assert recording.calls == []


class TestListProxyHostsProtectionFilter:
    def test_protection_param_sent(self, recording):
        _run(main_mod.npg_list_proxy_hosts(protection="log_only"))
        _m, path, params, _b = _last(recording)
        assert path == "/api/v1/proxy-hosts"
        assert params["protection"] == "log_only"

    def test_invalid_protection_rejected(self, recording):
        res = _run(main_mod.npg_list_proxy_hosts(protection="strict"))
        assert res["success"] is False
        assert "invalid protection" in res["error"]
        assert recording.calls == []

    def test_no_protection_param_is_omitted(self, recording):
        _run(main_mod.npg_list_proxy_hosts())
        _m, _path, params, _b = _last(recording)
        assert params is None or "protection" not in params
