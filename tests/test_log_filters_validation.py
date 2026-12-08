"""Client-side enum validation for the log query tools.

The NPG API silently DROPS an unrecognised log filter -- swagger ``GET /logs``
documents that ``log_type``/``severity``/``block_reason`` outside their enum and
unparseable numbers are "silently ignored", the response then being *less*
filtered than requested, and ``sort_by`` falling back to ``created_at DESC``.
``log_type=<typo>`` even returns MORE rows than ``log_type=access`` (every log
type). Only the status-code filters answer 400 upstream.

These tests pin the MCP-layer pre-flight checks that turn that silent widening
into the standard ``{"success": False, "error": ..., "hint": ...}`` envelope
naming the accepted values, and that keep an omitted/blank filter
byte-identical to the pre-validation request.

No network: ``_get_client`` is replaced with a recording fake, so each test
exercises the real tool body (validation -> param build) and asserts a rejected
call never reaches the API.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import npg_mcp.main as main_mod
from npg_mcp.main import (
    _BLOCK_REASONS,
    _HTTP_METHODS,
    _LOG_TYPES,
    _SEVERITIES,
    _SORT_BY,
    _SORT_ORDERS,
    _STATUS_CLASSES,
)


class _RecordingClient:
    """Fake NPGClient that records every GET and never touches the network."""

    def __init__(self):
        self.calls = []

    def get(self, path, params=None):
        self.calls.append((path, params))
        return {"data": [], "total": 0}


@pytest.fixture
def recording(monkeypatch):
    client = _RecordingClient()
    monkeypatch.setattr(main_mod, "_get_client", lambda: client)
    return client


def _logs(**kwargs: Any) -> dict:
    """Call npg_get_logs with UNTYPED kwargs.

    These tests deliberately pass values a pydantic-typed MCP client would
    reject at the transport layer: the in-body guards are the second line of
    defence (in-process callers, tests, future transports), so they are what is
    being pinned here.
    """
    return asyncio.run(main_mod.npg_get_logs(**kwargs))


def _stats(**kwargs: Any) -> dict:
    """Call npg_get_log_stats with UNTYPED kwargs (see :func:`_logs`)."""
    return asyncio.run(main_mod.npg_get_log_stats(**kwargs))


def _params(recording) -> dict | None:
    assert len(recording.calls) == 1, recording.calls
    return recording.calls[0][1]


def _assert_rejected(result, recording, name: str, needle: str) -> None:
    """A bad filter fails locally: envelope error, hint, no API call."""
    assert result["success"] is False, result
    assert name in result["error"], result["error"]
    assert needle in result["error"], result["error"]
    assert "hint" in result
    assert recording.calls == [], "a rejected call must never reach the API"


class TestGetLogsEnums:
    def test_block_reason_accepts_every_upstream_value(self, recording):
        for value in sorted(_BLOCK_REASONS):
            recording.calls.clear()
            result = _logs(block_reason=value)
            assert result["success"] is True, (value, result)
            assert _params(recording) == {"block_reason": value}

    def test_block_reason_unknown_is_rejected_and_lists_accepted(self, recording):
        result = _logs(block_reason="BOGUS")
        _assert_rejected(result, recording, "block_reason", "BOGUS")
        # every accepted value must be named so one retry can fix the call
        for value in _BLOCK_REASONS:
            assert value in result["error"], value
        assert "UNFILTERED" in result["error"]

    def test_severity_accepts_every_upstream_value(self, recording):
        for value in sorted(_SEVERITIES):
            recording.calls.clear()
            result = _logs(severity=value)
            assert result["success"] is True, (value, result)
            assert _params(recording) == {"severity": value}

    def test_severity_unknown_is_rejected(self, recording):
        result = _logs(severity="warning")
        _assert_rejected(result, recording, "severity", "warning")
        for value in _SEVERITIES:
            assert value in result["error"], value

    def test_sort_by_accepts_every_upstream_value(self, recording):
        for value in sorted(_SORT_BY):
            recording.calls.clear()
            result = _logs(sort_by=value)
            assert result["success"] is True, (value, result)
            assert _params(recording) == {"sort_by": value}

    def test_sort_by_unknown_is_rejected(self, recording):
        # upstream would silently fall back to created_at DESC
        result = _logs(sort_by="BOGUS")
        _assert_rejected(result, recording, "sort_by", "BOGUS")
        for value in _SORT_BY:
            assert value in result["error"], value

    def test_sort_order_accepts_both_directions(self, recording):
        for value in sorted(_SORT_ORDERS):
            recording.calls.clear()
            result = _logs(sort_order=value)
            assert result["success"] is True, (value, result)
            assert _params(recording) == {"sort_order": value}

    def test_sort_order_unknown_is_rejected(self, recording):
        # upstream treats anything but asc/ASC as descending
        result = _logs(sort_order="sideways")
        _assert_rejected(result, recording, "sort_order", "sideways")

    def test_log_type_unknown_is_rejected(self, recording):
        # upstream would return every log type (MORE rows than requested)
        result = _logs(log_type="BOGUS")
        _assert_rejected(result, recording, "log_type", "BOGUS")
        for value in _LOG_TYPES:
            assert value in result["error"], value

    def test_blank_enum_values_stay_not_set(self, recording):
        # "" / "  " keep meaning "not set": byte-identical zero-param request
        result = _logs(block_reason="", severity="  ", sort_by="", method="   ")
        assert result["success"] is True, result
        assert _params(recording) is None

    def test_method_is_normalised_to_upper_case(self, recording):
        result = _logs(method=" get ")
        assert result["success"] is True, result
        # upstream compares method exactly, so a lower-case verb matches nothing
        assert _params(recording) == {"method": "GET"}

    def test_method_non_verb_is_rejected(self, recording):
        result = _logs(method="BREW")
        _assert_rejected(result, recording, "method", "BREW")
        for verb in _HTTP_METHODS:
            assert verb in result["error"], verb

    # ── status filters ────────────────────────────────────────────────────

    def test_status_in_range_forwarded(self, recording):
        result = _logs(status=404)
        assert result["success"] is True, result
        assert _params(recording) == {"status_code": 404}

    @pytest.mark.parametrize("code", [0, 99, 600, -1])
    def test_status_out_of_range_rejected(self, recording, code):
        result = _logs(status=code)
        assert result["success"] is False, result
        assert "status" in result["error"]
        assert recording.calls == []
        # -1 keeps the pre-existing non-negative rule, the rest name the range
        assert (
            "non-negative integer" in result["error"] or "100-599" in result["error"]
        ), result["error"]

    def test_status_classes_accept_every_class(self, recording):
        for value in sorted(_STATUS_CLASSES):
            recording.calls.clear()
            result = _logs(status_classes=[value])
            assert result["success"] is True, (value, result)
            assert _params(recording) == {"status_classes": [value]}

    def test_status_classes_unknown_rejected(self, recording):
        result = _logs(status_classes=["6xx"])
        _assert_rejected(result, recording, "status_classes", "6xx")
        assert "1xx" in result["error"]

    def test_status_classes_blank_entry_rejected(self, recording):
        # inside a list a blank token is junk, unlike a blank scalar param
        result = _logs(status_classes=[""])
        assert result["success"] is False, result
        assert "status_classes" in result["error"]
        assert recording.calls == []

    def test_exclude_status_classes_unknown_rejected(self, recording):
        result = _logs(exclude_status_classes=["9xx"])
        _assert_rejected(result, recording, "exclude_status_classes", "9xx")

    def test_status_codes_out_of_range_rejected(self, recording):
        result = _logs(status_codes=[200, 99])
        _assert_rejected(result, recording, "status_codes", "99")

    def test_exclude_status_codes_out_of_range_rejected(self, recording):
        result = _logs(exclude_status_codes=[600])
        _assert_rejected(result, recording, "exclude_status_codes", "600")

    def test_status_codes_in_range_forwarded(self, recording):
        result = _logs(status_codes=[403, 502])
        assert result["success"] is True, result
        assert _params(recording) == {"status_codes": [403, 502]}


class TestGetLogStatsEnums:
    def test_block_reason_accepts_every_upstream_value(self, recording):
        for value in sorted(_BLOCK_REASONS):
            recording.calls.clear()
            result = _stats(block_reason=value)
            assert result["success"] is True, (value, result)
            assert _params(recording) == {"block_reason": value}

    def test_block_reason_unknown_is_rejected(self, recording):
        result = _stats(block_reason="BOGUS")
        _assert_rejected(result, recording, "block_reason", "BOGUS")
        for value in _BLOCK_REASONS:
            assert value in result["error"], value

    def test_log_type_unknown_is_rejected(self, recording):
        result = _stats(log_type="BOGUS")
        _assert_rejected(result, recording, "log_type", "BOGUS")

    def test_blank_block_reason_stays_not_set(self, recording):
        result = _stats(block_reason="  ")
        assert result["success"] is True, result
        assert _params(recording) is None
