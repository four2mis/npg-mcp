"""Unit tests for the NPG v2.79.0 sync tools and parameter additions.

No network access — a recording fake client replaces the NPG API.

* npg_create_proxy_host: ``auto_https`` drops the hardcoded ``ssl_enabled``
  default from the body (upstream 400s on the combination) and rejects an
  explicit ``ssl_cert_id``; without ``auto_https`` the body is unchanged.
* npg_test_waf_pattern / npg_test_waf_all_patterns: ``host_header`` without
  ``target_url`` is a valid body; both empty is rejected client-side; only the
  supplied keys are sent.
* npg_test_dns_provider: ``provider_id`` alone sends ``{"id": <uuid>}`` and
  refuses to mix with the create payload.
* npg_check_block: needs host and/or ip, sends them as query params.
* npg_update_proxy_host_monitor / npg_get_proxy_host_monitor /
  npg_enable_proxy_host_https / npg_precheck_proxy_host / npg_get_dashboard_attention:
  route + body/param shape.
"""

from __future__ import annotations

import asyncio

import pytest

import npg_mcp.main as main_mod

UUID = "615aabe5-c513-4db5-9196-c24b604716b2"
DNS_UUID = "8b1f9d1e-2c3a-4b5d-9e7f-0a1b2c3d4e5f"


class _RecordingClient:
    def __init__(self):
        self.calls = []

    def get(self, path, params=None):
        self.calls.append(("GET", path, params, None))
        return {"ok": True}

    def post(self, path, body=None):
        self.calls.append(("POST", path, None, body))
        return {"ok": True}

    def put(self, path, body=None):
        self.calls.append(("PUT", path, None, body))
        return {"ok": True}

    def delete(self, path, body=None):
        self.calls.append(("DELETE", path, None, body))
        return None


@pytest.fixture
def recording(monkeypatch):
    client = _RecordingClient()
    monkeypatch.setattr(main_mod, "_get_client", lambda: client)
    return client


def _run(coro):
    return asyncio.run(coro)


def _last(recording):
    return recording.calls[-1]


class TestCreateProxyHostAutoHttps:
    def test_auto_https_drops_ssl_enabled_default(self, recording):
        _run(
            main_mod.npg_create_proxy_host(
                domain_names=["a.example.com"],
                forward_host="10.0.0.5",
                forward_port=8080,
                auto_https=True,
            )
        )
        _m, path, _p, body = _last(recording)
        assert path == "/api/v1/proxy-hosts"
        assert body["auto_https"] is True
        assert "ssl_enabled" not in body

    def test_auto_https_rejects_certificate_id(self, recording):
        res = _run(
            main_mod.npg_create_proxy_host(
                domain_names=["a.example.com"],
                forward_host="10.0.0.5",
                forward_port=8080,
                auto_https=True,
                ssl_cert_id=UUID,
            )
        )
        assert res["success"] is False
        assert "auto_https cannot be combined" in res["error"]
        assert recording.calls == []

    def test_without_auto_https_ssl_enabled_stays(self, recording):
        _run(
            main_mod.npg_create_proxy_host(
                domain_names=["a.example.com"],
                forward_host="10.0.0.5",
                forward_port=8080,
            )
        )
        _m, _path, _p, body = _last(recording)
        assert body["ssl_enabled"] is True
        assert "auto_https" not in body


class TestWafTestTargetOrHostHeader:
    def test_host_header_only_body(self, recording):
        _run(
            main_mod.npg_test_waf_pattern(
                attack_type="sql_injection", host_header="a.example.com"
            )
        )
        _m, _path, _p, body = _last(recording)
        assert body == {"attack_type": "sql_injection", "host_header": "a.example.com"}
        assert "target_url" not in body

    def test_neither_target_nor_header_rejected(self, recording):
        res = _run(main_mod.npg_test_waf_pattern(attack_type="sql_injection"))
        assert res["success"] is False
        assert "target_url or host_header is required" in res["error"]
        assert recording.calls == []

    def test_all_patterns_host_header_only(self, recording):
        _run(main_mod.npg_test_waf_all_patterns(host_header="a.example.com"))
        _m, path, _p, body = _last(recording)
        assert path == "/api/v1/waf-test/test-all"
        assert body == {"host_header": "a.example.com"}

    def test_all_patterns_neither_rejected(self, recording):
        res = _run(main_mod.npg_test_waf_all_patterns())
        assert res["success"] is False
        assert recording.calls == []


class TestDnsProviderTestModes:
    def test_stored_provider_id_only(self, recording):
        _run(main_mod.npg_test_dns_provider(provider_id=DNS_UUID))
        _m, path, _p, body = _last(recording)
        assert path == "/api/v1/dns-providers/test"
        assert body == {"id": DNS_UUID}

    def test_provider_id_mixed_with_create_payload_rejected(self, recording):
        res = _run(
            main_mod.npg_test_dns_provider(
                provider_id=DNS_UUID, name="cf", provider_type="cloudflare",
                credentials={"api_token": "x"},
            )
        )
        assert res["success"] is False
        assert "cannot be combined" in res["error"]
        assert recording.calls == []

    def test_create_payload_still_works(self, recording):
        _run(
            main_mod.npg_test_dns_provider(
                name="cf", provider_type="cloudflare", credentials={"api_token": "x"}
            )
        )
        _m, _path, _p, body = _last(recording)
        assert body == {
            "name": "cf",
            "provider_type": "cloudflare",
            "credentials": {"api_token": "x"},
        }


class TestNewV2790Tools:
    def test_check_block_query_params(self, recording):
        _run(main_mod.npg_check_block(host="a.example.com", ip="192.0.2.10"))
        _m, path, params, _b = _last(recording)
        assert path == "/api/v1/block-check"
        assert params == {"host": "a.example.com", "ip": "192.0.2.10"}

    def test_check_block_needs_host_or_ip(self, recording):
        res = _run(main_mod.npg_check_block())
        assert res["success"] is False
        assert "host or ip is required" in res["error"]
        assert recording.calls == []

    def test_monitor_get(self, recording):
        _run(main_mod.npg_get_proxy_host_monitor(host_id=UUID))
        m, path, _p, _b = _last(recording)
        assert (m, path) == ("GET", f"/api/v1/proxy-hosts/{UUID}/monitor")

    def test_monitor_put_always_sends_alerts(self, recording):
        _run(main_mod.npg_update_proxy_host_monitor(host_id=UUID, alerts=False))
        m, path, _p, body = _last(recording)
        assert (m, path) == ("PUT", f"/api/v1/proxy-hosts/{UUID}/monitor")
        assert body == {"alerts": False}

    def test_monitor_put_rejects_non_bool(self, recording):
        res = _run(main_mod.npg_update_proxy_host_monitor(host_id=UUID, alerts="yes"))
        assert res["success"] is False
        assert recording.calls == []

    def test_enable_https_empty_body_without_dns_provider(self, recording):
        _run(main_mod.npg_enable_proxy_host_https(host_id=UUID))
        m, path, _p, body = _last(recording)
        assert (m, path) == ("POST", f"/api/v1/proxy-hosts/{UUID}/https")
        assert body == {}

    def test_enable_https_with_dns_provider(self, recording):
        _run(
            main_mod.npg_enable_proxy_host_https(
                host_id=UUID, dns_provider_id=DNS_UUID
            )
        )
        _m, _path, _p, body = _last(recording)
        assert body == {"dns_provider_id": DNS_UUID}

    def test_precheck_body(self, recording):
        _run(
            main_mod.npg_precheck_proxy_host(
                domain_names=["a.example.com"], backend="10.0.0.5:8080"
            )
        )
        m, path, _p, body = _last(recording)
        assert (m, path) == ("POST", "/api/v1/proxy-hosts/precheck")
        assert body == {"domain_names": ["a.example.com"], "backend": "10.0.0.5:8080"}

    def test_dashboard_attention_get(self, recording):
        _run(main_mod.npg_get_dashboard_attention())
        m, path, _p, _b = _last(recording)
        assert (m, path) == ("GET", "/api/v1/dashboard/attention")
