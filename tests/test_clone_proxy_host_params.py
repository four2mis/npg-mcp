"""Unit tests for npg_clone_proxy_host's certificate/clone request params.

Covers, without any network access (recording fake client):
* a bare clone still emits only ``{"domain_names": [...]}`` — the pre-feature
  payload, byte-identical (no ``null`` / ``""`` certificate keys);
* ``certificate_id`` maps to the API field of the same name with the RAW value
  (``_id_str``, never percent-encoded ``_id_path``);
* ``cert_provider`` / ``dns_provider_id`` are sent only when supplied;
* ``cert_provider`` is validated client-side against the upstream enum —
  upstream treats any other non-empty value as letsencrypt, so a typo must not
  reach the API and mint an ACME certificate.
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
        self.calls.append(("GET", path, params))
        return {"data": []}

    def post(self, path, body=None, params=None):
        self.calls.append(("POST", path, body, params))
        return {"id": "new-host"}

    def put(self, path, body=None, params=None):
        self.calls.append(("PUT", path, body, params))
        return {"success": True}

    def delete(self, path, body=None, params=None):
        self.calls.append(("DELETE", path, body, params))
        return None


@pytest.fixture
def recording(monkeypatch):
    client = _RecordingClient()
    monkeypatch.setattr(main_mod, "_get_client", lambda: client)
    return client


def _run(coro):
    return asyncio.run(coro)


def _last(recording, method):
    m, path, body, *_ = recording.calls[-1]
    assert m == method
    return path, body


class TestCloneProxyHostCertParams:
    def test_bare_clone_body_is_unchanged(self, recording):
        _run(
            main_mod.npg_clone_proxy_host(host_id=UUID, domain_names=["c.example.com"])
        )
        path, body = _last(recording, "POST")
        assert path == f"/api/v1/proxy-hosts/{UUID}/clone"
        # Byte-identical to the pre-feature body: exactly one key.
        assert body == {"domain_names": ["c.example.com"]}

    def test_existing_certificate_id_is_sent_raw(self, recording):
        _run(
            main_mod.npg_clone_proxy_host(
                host_id=UUID,
                domain_names=["c.example.com"],
                certificate_id=UUID,
            )
        )
        _, body = _last(recording, "POST")
        assert body == {"domain_names": ["c.example.com"], "certificate_id": UUID}
        assert "%" not in body["certificate_id"]
        assert "ssl_cert_id" not in body

    def test_selfsigned_provider_alone(self, recording):
        _run(
            main_mod.npg_clone_proxy_host(
                host_id=UUID,
                domain_names=["c.example.com"],
                cert_provider="selfsigned",
            )
        )
        _, body = _last(recording, "POST")
        assert body == {
            "domain_names": ["c.example.com"],
            "cert_provider": "selfsigned",
        }
        assert "certificate_id" not in body
        assert "dns_provider_id" not in body

    def test_letsencrypt_with_dns_provider(self, recording):
        _run(
            main_mod.npg_clone_proxy_host(
                host_id=UUID,
                domain_names=["c.example.com"],
                cert_provider="letsencrypt",
                dns_provider_id=DNS_UUID,
            )
        )
        _, body = _last(recording, "POST")
        assert body == {
            "domain_names": ["c.example.com"],
            "cert_provider": "letsencrypt",
            "dns_provider_id": DNS_UUID,
        }

    def test_invalid_cert_provider_rejected_client_side(self, recording):
        res = _run(
            main_mod.npg_clone_proxy_host(
                host_id=UUID,
                domain_names=["c.example.com"],
                cert_provider="acme",
            )
        )
        assert res["success"] is False
        assert "cert_provider must be one of" in res["error"]
        assert recording.calls == []

    def test_empty_certificate_id_rejected_client_side(self, recording):
        res = _run(
            main_mod.npg_clone_proxy_host(
                host_id=UUID,
                domain_names=["c.example.com"],
                certificate_id="",
            )
        )
        assert res["success"] is False
        assert "empty string" in res["error"]
        assert recording.calls == []

    def test_empty_domain_names_still_rejected(self, recording):
        res = _run(main_mod.npg_clone_proxy_host(host_id=UUID, domain_names=[]))
        assert res["success"] is False
        assert recording.calls == []

    def test_auto_https_sent_alone(self, recording):
        _run(
            main_mod.npg_clone_proxy_host(
                host_id=UUID, domain_names=["c.example.com"], auto_https=True
            )
        )
        _, body = _last(recording, "POST")
        assert body == {"domain_names": ["c.example.com"], "auto_https": True}

    def test_auto_https_rejected_with_cert_params_client_side(self, recording):
        for kwargs in ({"certificate_id": UUID}, {"cert_provider": "selfsigned"}):
            res = _run(
                main_mod.npg_clone_proxy_host(
                    host_id=UUID,
                    domain_names=["c.example.com"],
                    auto_https=True,
                    **kwargs,
                )
            )
            assert res["success"] is False
            assert "auto_https cannot be combined" in res["error"]
        assert recording.calls == []
