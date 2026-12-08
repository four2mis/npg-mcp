"""Tests for npg_bulk_probe_upstreams — fleet-wide upstream reachability probe.

The tool fans out ``POST /api/v1/test/proxy-host/{id}`` over a bounded
semaphore (``_BULK_PROBE_CONCURRENCY``). The upstream contract under test:

* the probe answers **200** with ``status: ok|error`` as DATA — an unreachable
  backend is NOT an envelope failure, so ``success`` stays true and the host
  never reaches ``hosts_failed``; ``dead`` reports it instead;
* transport/404 failures are per-entry (``success: false`` + ``error`` +
  ``hint``) and never abort the batch;
* host ids are deduped on the URL-encoded form (``_id_path``) in first-seen
  order, and the raw spelling is echoed back;
* more than ``_BULK_HOST_LIMIT`` ids is rejected before any request is issued.

All tests run against fake clients with no network access.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

import npg_mcp.main as main_mod
from npg_mcp import toolsets
from npg_mcp.main import (
    _BULK_HOST_LIMIT,
    _BULK_PROBE_CONCURRENCY,
    npg_bulk_probe_upstreams,
)
from npg_mcp.permission_map import TOOL_PERMISSIONS

_DELAY = 0.05


class _ProbeFakeClient:
    """Synchronous fake NPGClient matching the real client's shape.

    Mirrors the upstream probe: every host answers HTTP 200, and the payload
    says ``status: ok`` unless the id contains ``dead`` (unreachable backend
    reported as data) or ``boom`` (a transport/404 failure raised as NPGError).
    Tracks call count, in-flight/peak concurrency, and the paths requested.
    """

    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.calls = 0
        self.paths: list[str] = []
        self.in_flight = 0
        self.peak = 0
        self._lock = threading.Lock()

    def post(self, path, body=None, params=None):
        with self._lock:
            self.calls += 1
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
            self.paths.append(path)
        if self.delay:
            time.sleep(self.delay)
        with self._lock:
            self.in_flight -= 1
        if "boom" in path:
            from npg_mcp.client import NPGError

            raise NPGError("NPG API returned HTTP 404", "not found")
        if "dead" in path:
            return {"host": path.rsplit("/", 1)[-1], "status": "error",
                    "error": "connection refused"}
        return {
            "host": path.rsplit("/", 1)[-1],
            "status": "ok",
            "status_code": 200,
            "response_time_ms": 3,
        }

    def get(self, path, params=None):  # pragma: no cover - not used here
        raise AssertionError(f"unexpected GET {path}")

    def put(self, path, body=None, params=None):  # pragma: no cover
        raise AssertionError(f"unexpected PUT {path}")

    def delete(self, path, params=None):  # pragma: no cover
        raise AssertionError(f"unexpected DELETE {path}")


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def fake(monkeypatch):
    client = _ProbeFakeClient()
    monkeypatch.setattr(main_mod, "_get_client", lambda: client)
    return client


class TestProbeRows:
    def test_one_row_per_host_with_status_as_data(self, fake):
        result = _run(npg_bulk_probe_upstreams(["live-1", "dead-1"]))
        assert result["success"] is True
        rows = result["data"]
        assert [r["host_id"] for r in rows] == ["live-1", "dead-1"]
        # Both probes answered: the unreachable backend is DATA, not an error.
        assert all(r["success"] is True for r in rows)
        assert [r["status"] for r in rows] == ["ok", "error"]
        assert rows[1]["data"]["error"] == "connection refused"
        # status=error never leaks into hosts_failed; dead[] carries it.
        assert result["hosts_failed"] == []
        assert result["dead"] == ["dead-1"]

    def test_transport_failure_is_isolated(self, fake):
        result = _run(npg_bulk_probe_upstreams(["live-1", "boom-2", "dead-3"]))
        assert result["success"] is True
        rows = {r["host_id"]: r for r in result["data"]}
        assert rows["boom-2"]["success"] is False
        assert "404" in rows["boom-2"]["error"]
        assert rows["boom-2"]["hint"]
        assert "data" not in rows["boom-2"] and "status" not in rows["boom-2"]
        # The failure did not abort the batch: the other two still probed.
        assert rows["live-1"]["status"] == "ok"
        assert rows["dead-3"]["status"] == "error"
        assert result["hosts_failed"] == ["boom-2"]
        assert result["dead"] == ["dead-3"]

    def test_stream_payload_passes_through_unmodified(self, monkeypatch):
        class _Stream:
            def post(self, path, body=None, params=None):
                return {"upstream": "10.0.0.5:5432", "response_time_ms": 7,
                        "status": "ok"}

        monkeypatch.setattr(main_mod, "_get_client", _Stream)
        result = _run(npg_bulk_probe_upstreams(["stream-1"]))
        row = result["data"][0]
        assert row["data"] == {"upstream": "10.0.0.5:5432",
                               "response_time_ms": 7, "status": "ok"}
        # No synthetic status_code is invented for stream hosts.
        assert "status_code" not in row["data"]


class TestValidationAndDedupe:
    def test_duplicate_ids_probed_once(self, fake):
        result = _run(npg_bulk_probe_upstreams(["dup-1", "dup-1", "dup-1", "other-2"]))
        assert fake.calls == 2
        assert [r["host_id"] for r in result["data"]] == ["dup-1", "other-2"]

    def test_ids_are_encoded_into_the_probe_path(self, fake):
        _run(npg_bulk_probe_upstreams(["bad/id"]))
        assert fake.paths == ["/api/v1/test/proxy-host/bad%2Fid"]

    def test_over_limit_rejected_before_any_request(self, fake):
        host_ids: list[str | int] = [f"h-{i}" for i in range(_BULK_HOST_LIMIT + 1)]
        result = _run(npg_bulk_probe_upstreams(host_ids))
        assert result["success"] is False
        assert str(_BULK_HOST_LIMIT) in result["error"]
        assert fake.calls == 0
        assert not fake.paths

    def test_empty_list_rejected_before_any_request(self, fake):
        result = _run(npg_bulk_probe_upstreams([]))
        assert result["success"] is False
        assert "host_ids" in result["error"]
        assert fake.calls == 0

    def test_int_ids_are_accepted(self, fake):
        result = _run(npg_bulk_probe_upstreams([42]))
        assert result["data"][0]["host_id"] == "42"
        assert fake.paths == ["/api/v1/test/proxy-host/42"]


class TestConcurrency:
    def test_peak_concurrency_is_capped(self, monkeypatch):
        client = _ProbeFakeClient(delay=_DELAY)
        monkeypatch.setattr(main_mod, "_get_client", lambda: client)
        host_ids: list[str | int] = [
            f"h-{i}" for i in range(_BULK_PROBE_CONCURRENCY * 2)
        ]

        started = time.monotonic()
        result = _run(npg_bulk_probe_upstreams(host_ids))
        elapsed = time.monotonic() - started

        assert result["success"] is True
        assert client.calls == len(host_ids)
        assert client.peak == _BULK_PROBE_CONCURRENCY  # never above the cap
        # Two waves, not twelve serial dials.
        assert elapsed < len(host_ids) * _DELAY


class TestTierAndPermissions:
    def test_tier_membership(self):
        names = toolsets._discover_tool_names()
        assert "npg_bulk_probe_upstreams" in names
        assert "npg_bulk_probe_upstreams" not in toolsets.tier_allowed(names, "read")
        assert "npg_bulk_probe_upstreams" in toolsets.tier_allowed(names, "standard")
        assert "npg_bulk_probe_upstreams" in toolsets.tier_allowed(names, "full")

    def test_permission_map_entry(self):
        # POST /api/v1/test/proxy-host/* is a proxy:read route upstream.
        assert TOOL_PERMISSIONS["npg_bulk_probe_upstreams"] == ("proxy:read",)
