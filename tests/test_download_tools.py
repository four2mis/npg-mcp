"""Binary-safe download tools: get_bytes() + base64 round-trip tests.

Covers:
* NPGClient.get_bytes() returns exact bytes + content-type header (gzip and
  zip payloads survive byte-identical, unlike get_text()'s lossy resp.text).
* Tool-level base64 round-trip: npg_download_backup / npg_get_certificate_
  download return encoding=base64 payloads that decode back to the original
  archive bytes.
* text/* responses still return plain data (no base64 marker).
* npg_download_log_file remains on get_text() (plain-text passthrough), with a
  256 KB size cap (_LOG_DOWNLOAD_MAX_BYTES): oversized logs return the first
  cap bytes + truncation metadata; at-or-below-cap content is byte-identical
  to the pre-cap behavior.

Every HTTP call is mocked with respx — there is NO real network access.
"""

from __future__ import annotations

import base64
import gzip
import io
import zipfile

import httpx
import pytest
import respx

from npg_mcp import main as main_mod
from npg_mcp.client import NPGClient

BASE = "https://npg.test"


def _make_gzip(payload: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as f:
        f.write(payload)
    return buf.getvalue()


def _make_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


@pytest.fixture
def client():
    return NPGClient(base_url=BASE, token="ng_test_token")


class TestGetBytes:
    def test_gzip_bytes_identical(self, client):
        payload = _make_gzip(b"hello backup world" * 100)
        with respx.mock:
            respx.get(f"{BASE}/api/v1/backups/abc/download").mock(
                return_value=httpx.Response(
                    200,
                    content=payload,
                    headers={"content-type": "application/gzip"},
                )
            )
            content, ctype = client.get_bytes("/api/v1/backups/abc/download")
        assert content == payload  # byte-identical
        assert gzip.decompress(content) == b"hello backup world" * 100
        assert ctype == "application/gzip"

    def test_zip_bytes_identical(self, client):
        payload = _make_zip({"cert.pem": "-----BEGIN CERTIFICATE-----\nabc\n"})
        with respx.mock:
            respx.get(f"{BASE}/api/v1/certificates/x/download").mock(
                return_value=httpx.Response(
                    200,
                    content=payload,
                    headers={"content-type": "application/zip"},
                )
            )
            content, ctype = client.get_bytes("/api/v1/certificates/x/download")
        assert content == payload
        assert zipfile.ZipFile(io.BytesIO(content)).namelist() == ["cert.pem"]
        assert ctype == "application/zip"

    def test_content_type_default_empty(self, client):
        with respx.mock:
            respx.get(f"{BASE}/api/v1/x").mock(
                return_value=httpx.Response(200, content=b"\x00\x01\x02")
            )
            content, ctype = client.get_bytes("/api/v1/x")
        assert content == b"\x00\x01\x02"
        assert ctype == ""

    def test_http_error_sanitized(self, client):
        with respx.mock:
            respx.get(f"{BASE}/api/v1/x").mock(
                return_value=httpx.Response(404, json={"message": "not found"})
            )
            from npg_mcp.client import NPGError
            with pytest.raises(NPGError):
                client.get_bytes("/api/v1/x")


class TestDownloadToolsBase64RoundTrip:
    """Tool-level: binary payload -> base64 -> decode == original bytes."""

    @pytest.mark.parametrize(
        "tool_name", ["npg_download_backup", "npg_get_certificate_download"]
    )
    def test_binary_payload_base64_round_trip(self, tool_name, monkeypatch):
        if tool_name == "npg_download_backup":
            raw = _make_gzip(b"backup-payload-" * 50)
            path = "/api/v1/backups/bid-123/download"
            ctype = "application/gzip"
            arg = ("backup_id", "bid-123")
        else:
            raw = _make_zip({"fullchain.pem": "cert", "privkey.pem": "key"})
            path = "/api/v1/certificates/cid-9/download"
            ctype = "application/zip"
            arg = ("cert_id", "cid-9")

        fake = NPGClient(base_url=BASE, token="ng_t")

        def _fake_get_bytes(p, params=None):
            assert p == path
            return raw, ctype

        fake.get_bytes = _fake_get_bytes
        monkeypatch.setattr(main_mod, "_get_client", lambda: fake)

        result = getattr(main_mod, tool_name)(arg[1])
        # Tools are async functions — run the coroutine.
        import asyncio
        if asyncio.iscoroutine(result):
            result = asyncio.run(result)

        assert result["success"] is True
        assert result["encoding"] == "base64"
        assert result["content_type"] == ctype
        decoded = base64.b64decode(result["data"])
        assert decoded == raw

    @pytest.mark.parametrize("tool_name,arg", [
        ("npg_download_backup", ("backup_id", "bid-123")),
        ("npg_get_certificate_download", ("cert_id", "cid-9")),
    ])
    def test_text_payload_plain_passthrough(self, tool_name, arg, monkeypatch):
        raw = b"plain textual content"

        def _fake_get_bytes(self, p, params=None):
            return raw, "text/plain; charset=utf-8"

        monkeypatch.setenv("NPG_API_TOKEN", "ng_test")
        monkeypatch.setattr(NPGClient, "get_bytes", _fake_get_bytes)

        import asyncio
        result = asyncio.run(getattr(main_mod, tool_name)(arg[1]))

        assert result["success"] is True
        assert result["data"] == raw.decode()
        assert "encoding" not in result


class TestCertificateDownloadFileType:
    """npg_get_certificate_download maps file_type -> ?type=<value>.

    Omitted/None keeps the pre-change request byte-identical (no query string,
    upstream default type=all -> ZIP base64). Explicit values send exactly one
    query key. application/x-pem-file bodies decode as plain text.
    """

    PATH = "/api/v1/certificates/cid-9/download"

    def _run(self, monkeypatch, file_type, raw, ctype):
        seen = {}

        def _fake_get_bytes(self, path, params=None):
            seen["path"] = path
            seen["params"] = params
            return raw, ctype

        monkeypatch.setenv("NPG_API_TOKEN", "ng_test")
        monkeypatch.setattr(NPGClient, "get_bytes", _fake_get_bytes)
        import asyncio
        kwargs = {} if file_type is None else {"file_type": file_type}
        coro = main_mod.npg_get_certificate_download("cid-9", **kwargs)
        return asyncio.run(coro), seen

    PEM = b"-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----\n"

    @pytest.mark.parametrize("file_type", ["cert", "key", "chain", "fullchain"])
    def test_single_pem_type_sends_query_and_decodes_text(self, file_type, monkeypatch):
        result, seen = self._run(
            monkeypatch, file_type, self.PEM, "application/x-pem-file")
        assert seen["path"] == self.PATH
        assert seen["params"] == {"type": file_type}
        assert result == {"success": True, "data": self.PEM.decode()}

    def test_all_explicit_sends_query_and_returns_base64_zip(self, monkeypatch):
        raw = _make_zip({"fullchain.pem": "cert", "privkey.pem": "key"})
        result, seen = self._run(monkeypatch, "all", raw, "application/zip")
        assert seen["params"] == {"type": "all"}
        assert result["encoding"] == "base64"
        assert result["content_type"] == "application/zip"
        assert base64.b64decode(result["data"]) == raw

    def test_omitted_sends_no_params_regression(self, monkeypatch):
        raw = _make_zip({"fullchain.pem": "cert"})
        result, seen = self._run(monkeypatch, None, raw, "application/zip")
        assert seen["params"] is None
        assert result["encoding"] == "base64"
        assert base64.b64decode(result["data"]) == raw

    def test_pem_content_type_with_charset_still_text(self, monkeypatch):
        result, _ = self._run(
            monkeypatch, "key", b"PRIVATE KEY", "application/x-pem-file; charset=utf-8")
        assert result == {"success": True, "data": "PRIVATE KEY"}


class TestDownloadLogFileTruncation:
    """npg_download_log_file caps raw text at _LOG_DOWNLOAD_MAX_BYTES."""

    def _run(self, monkeypatch, text):
        fake = NPGClient(base_url=BASE, token="ng_t")

        def _fake_get_text(path, params=None):
            assert path == "/api/v1/system-settings/log-files/access.log/download"
            assert params == {"location": "local"}
            return text

        fake.get_text = _fake_get_text
        monkeypatch.setattr(main_mod, "_get_client", lambda: fake)
        import asyncio
        return asyncio.run(main_mod.npg_download_log_file("access.log"))

    def test_oversized_log_truncated_with_metadata(self, monkeypatch):
        cap = main_mod._LOG_DOWNLOAD_MAX_BYTES
        big = "x" * (cap + 1000)
        result = self._run(monkeypatch, big)

        assert result["success"] is True
        assert result["truncated"] is True
        assert result["total_bytes"] == len(big)
        assert result["returned_bytes"] == cap
        assert result["data"] == "x" * cap  # first cap chars only
        assert "npg_view_log_file" in result["hint"]

    def test_small_log_passthrough_unchanged(self, monkeypatch):
        small = "GET / 200\n" * 10
        result = self._run(monkeypatch, small)

        # Byte-compat with the pre-cap shape: no truncation keys at all.
        assert result == {"success": True, "data": small}

    def test_at_cap_boundary_not_truncated(self, monkeypatch):
        exact = "y" * main_mod._LOG_DOWNLOAD_MAX_BYTES
        result = self._run(monkeypatch, exact)
        assert result == {"success": True, "data": exact}
