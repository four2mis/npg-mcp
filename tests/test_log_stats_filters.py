"""Full /logs filter parity for ``npg_get_log_stats``.

The repo tells agents to quote log counts ONLY from ``npg_get_log_stats``
(``npg_get_logs.total`` saturates), so the stats tool has to be able to express
the questions agents actually ask — "5xx per host", "this URI only", "my own IP
excluded". Upstream documents ``GET /logs/stats`` as accepting "exactly the same
filter parameters as ``GET /logs``, pagination and sorting excluded", and the
running API honours the whole set (probed on the test stack, NPG 2.74.2).

Both tools now build their filters in ``_log_filter_params``; these tests pin

* the exact query dict the stats tool builds for every filter (arrays stay
  lists, code arrays stay ints, ``status`` maps to ``status_code``, ``method``
  is upper-cased, blank scalars mean "not set");
* that ``npg_get_logs`` emits the identical dict — in the identical key order —
  after the refactor, so its request stays byte-identical;
* that the newly exposed stats params go through the same local enum guards
  (a typo must fail with the accepted values, never reach the API);
* that paging/sorting params stay absent from the stats signature (they are a
  silent no-op upstream, so exposing them would be a lie).

No network: ``_get_client`` is replaced with a recording fake.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest

import npg_mcp.main as main_mod
from npg_mcp.main import (
    _BLOCK_REASONS,
    _HTTP_METHODS,
    _STATS_IGNORED_FILTERS,
    _STATUS_CLASSES,
)

# Filters the stats endpoint IGNORES upstream (probed: it answers with the
# UNFILTERED count while the same filter narrows /logs). They must not be
# forwarded, and the four that never existed there must not be exposed at all.
STATS_UNSUPPORTED = {
    "proxy_host_id", "rule_id", "severity", "upstream_addr", "upstream_status",
}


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


def _stats(**kwargs: Any) -> dict:
    return asyncio.run(main_mod.npg_get_log_stats(**kwargs))


def _logs(**kwargs: Any) -> dict:
    return asyncio.run(main_mod.npg_get_logs(**kwargs))


def _call(recording) -> tuple[str, dict | None]:
    assert len(recording.calls) == 1, recording.calls
    return recording.calls[0]


# Every filter the stats tool must forward, as (kwargs, expected query dict).
# Keys are ordered exactly as the helper emits them.
_SHARED_FILTER_CASES = [
    ({"log_type": "access"}, {"log_type": "access"}),
    ({"host": "a.example.com"}, {"host": "a.example.com"}),
    ({"hosts": ["a.example.com", "b.example.com"]},
     {"hosts": ["a.example.com", "b.example.com"]}),
    ({"client_ip": "203.0.113.7"}, {"client_ip": "203.0.113.7"}),
    ({"client_ips": ["203.0.113.7", "198.51.100.4"]},
     {"client_ips": ["203.0.113.7", "198.51.100.4"]}),
    ({"uri": "/login"}, {"uri": "/login"}),
    ({"uris": ["/login", "/admin"]}, {"uris": ["/login", "/admin"]}),
    ({"user_agent": "curl/8"}, {"user_agent": "curl/8"}),
    ({"user_agents": ["Wget", "curl/8"]}, {"user_agents": ["Wget", "curl/8"]}),
    # status -> the API's status_code (int, not str)
    ({"status": 502}, {"status_code": 502}),
    # method is normalised: upstream compares exactly, so "get" would match nothing
    ({"method": " get "}, {"method": "GET"}),
    ({"status_classes": ["4xx", "5xx"]}, {"status_classes": ["4xx", "5xx"]}),
    ({"status_codes": [403, 502]}, {"status_codes": [403, 502]}),
    ({"exclude_status_codes": [404]}, {"exclude_status_codes": [404]}),
    ({"exclude_status_classes": ["3xx"]}, {"exclude_status_classes": ["3xx"]}),
    ({"severity": "error"}, {"severity": "error"}),
    ({"rule_id": "942100"}, {"rule_id": "942100"}),
    ({"proxy_host_id": "2b0f6f2e-0000-4000-8000-000000000001"},
     {"proxy_host_id": "2b0f6f2e-0000-4000-8000-000000000001"}),
    ({"geo_country_code": "KR"}, {"geo_country_code": "KR"}),
    ({"start_time": "2026-12-01T00:00:00Z"}, {"start_time": "2026-12-01T00:00:00Z"}),
    ({"end_time": "2026-12-02T00:00:00Z"}, {"end_time": "2026-12-02T00:00:00Z"}),
    ({"search": "502"}, {"search": "502"}),
    ({"min_size": 100}, {"min_size": 100}),
    ({"max_size": 2000}, {"max_size": 2000}),
    ({"min_request_time": 500}, {"min_request_time": 500}),
    ({"upstream_addr": "10.0.0.5:8080"}, {"upstream_addr": "10.0.0.5:8080"}),
    ({"upstream_status": "502"}, {"upstream_status": "502"}),
    ({"block_reason": "waf"}, {"block_reason": "waf"}),
    ({"bot_category": "ai"}, {"bot_category": "ai"}),
    ({"exploit_rule": "942100"}, {"exploit_rule": "942100"}),
    ({"exclude_ips": ["127.0.0.1"]}, {"exclude_ips": ["127.0.0.1"]}),
    ({"exclude_user_agents": ["Wget"]}, {"exclude_user_agents": ["Wget"]}),
    ({"exclude_uris": ["/health"]}, {"exclude_uris": ["/health"]}),
    ({"exclude_hosts": ["internal.example.com"]},
     {"exclude_hosts": ["internal.example.com"]}),
    ({"exclude_countries": ["--"]}, {"exclude_countries": ["--"]}),
]


_STATS_CASES = [
    case for case in _SHARED_FILTER_CASES if not (set(case[0]) & STATS_UNSUPPORTED)
]


class TestStatsFilterForwarding:
    @pytest.mark.parametrize("kwargs,expected", _STATS_CASES)
    def test_stats_forwards_each_filter(self, recording, kwargs, expected):
        result = _stats(**kwargs)
        assert result["success"] is True, result
        path, params = _call(recording)
        assert path == "/api/v1/logs/stats"
        assert params == expected

    def test_stats_zero_arg_sends_no_params(self, recording):
        result = _stats()
        assert result["success"] is True, result
        _, params = _call(recording)
        assert params is None

    def test_stats_blank_scalars_mean_not_set(self, recording):
        # "" / "  " keep meaning "not set": byte-identical zero-param request
        result = _stats(host="", uri="  ", client_ip="", search="", block_reason=" ")
        assert result["success"] is True, result
        _, params = _call(recording)
        assert params is None

    def test_stats_combines_filters_in_helper_order(self, recording):
        # "5xx on one host, my own IP excluded" — the motivating query
        result = _stats(
            log_type="access",
            hosts=["a.example.com"],
            exclude_ips=["127.0.0.1"],
            status_classes=["5xx"],
        )
        assert result["success"] is True, result
        _, params = _call(recording)
        assert params == {
            "log_type": "access",
            "hosts": ["a.example.com"],
            "status_classes": ["5xx"],
            "exclude_ips": ["127.0.0.1"],
        }


class TestLogsParity:
    """npg_get_logs must stay byte-identical after the shared-builder refactor."""

    def test_logs_filter_params_match_stats(self, recording):
        for kwargs, expected in _SHARED_FILTER_CASES:
            recording.calls.clear()
            # log_type is validated the same way on both tools
            result = _logs(**kwargs)
            assert result["success"] is True, (kwargs, result)
            path, params = _call(recording)
            assert path == "/api/v1/logs"
            assert params == expected, kwargs

    def test_logs_keeps_paging_and_sorting_extras(self, recording):
        result = _logs(
            limit=200, offset=500, sort_by="status_code", sort_order="desc",
            host="a.example.com",
        )
        assert result["success"] is True, result
        _, params = _call(recording)
        # key order is part of the contract: httpx serialises dicts in order,
        # so the query string stays byte-identical to the pre-refactor call
        assert list(params.items()) == [
            ("per_page", 200),
            ("page", 3),
            ("host", "a.example.com"),
            ("sort_by", "status_code"),
            ("sort_order", "desc"),
        ]

    def test_logs_cursor_precedes_filters(self, recording):
        result = _logs(cursor="abc", host="a.example.com")
        assert result["success"] is True, result
        _, params = _call(recording)
        assert list(params.items()) == [("cursor", "abc"), ("host", "a.example.com")]


class TestStatsSignature:
    def test_stats_exposes_every_honoured_shared_filter(self):
        stats_params = set(inspect.signature(main_mod.npg_get_log_stats).parameters)
        logs_params = set(inspect.signature(main_mod.npg_get_logs).parameters)
        shared = {
            "log_type", "host", "hosts", "client_ip", "client_ips", "uri", "uris",
            "user_agent", "user_agents", "status", "method", "status_classes",
            "status_codes", "exclude_status_codes", "exclude_status_classes",
            "geo_country_code", "start_time", "end_time", "search", "min_size",
            "max_size", "min_request_time", "block_reason", "bot_category",
            "exploit_rule", "exclude_ips", "exclude_user_agents", "exclude_uris",
            "exclude_hosts", "exclude_countries",
        }
        assert shared <= logs_params
        assert shared <= stats_params
        assert shared <= set(main_mod._log_filter_params.__code__.co_varnames)
        # The five filters /logs/stats ignores are declared only so a caller gets
        # the rejection envelope (FastMCP would otherwise DROP the argument and
        # answer with an unfiltered count).
        assert stats_params == shared | set(_STATS_IGNORED_FILTERS) | {"expand"}

    def test_ignored_filters_are_declared_but_rejected(self, recording):
        """Undeclared is worse than rejected: FastMCP drops unknown arguments."""
        stats_params = set(inspect.signature(main_mod.npg_get_log_stats).parameters)
        assert set(_STATS_IGNORED_FILTERS) <= stats_params
        assert STATS_UNSUPPORTED == set(_STATS_IGNORED_FILTERS)
        for name in _STATS_IGNORED_FILTERS:
            result = _stats(**{name: "x"})
            assert result["success"] is False, (name, result)
            assert name in result["error"], (name, result["error"])
        assert recording.calls == []

    def test_stats_has_no_paging_or_sorting_params(self):
        # /logs/stats ignores them upstream — exposing them would silently lie
        stats_params = set(inspect.signature(main_mod.npg_get_log_stats).parameters)
        assert stats_params.isdisjoint(
            {"page", "limit", "offset", "cursor", "as_of", "sort_by", "sort_order"}
        )

    def test_stats_param_annotations_match_logs(self):
        logs_sig = inspect.signature(main_mod.npg_get_logs).parameters
        stats_sig = inspect.signature(main_mod.npg_get_log_stats).parameters
        for name in stats_sig:
            if name == "expand":
                continue
            assert stats_sig[name].annotation == logs_sig[name].annotation, name


class TestStatsValidation:
    """The shared builder carries the enum guards, so stats rejects too."""

    @pytest.mark.parametrize(
        "kwargs,param,needle",
        [
            ({"block_reason": "BOGUS"}, "block_reason", "BOGUS"),
            ({"method": "BREW"}, "method", "BREW"),
            ({"status_classes": ["6xx"]}, "status_classes", "6xx"),
            ({"exclude_status_classes": ["9xx"]}, "exclude_status_classes", "9xx"),
            ({"status_codes": [99]}, "status_codes", "99"),
            ({"exclude_status_codes": [600]}, "exclude_status_codes", "600"),
            ({"status": 0}, "status", "0"),
        ],
    )
    def test_invalid_filter_rejected_locally(self, recording, kwargs, param, needle):
        result = _stats(**kwargs)
        assert result["success"] is False, result
        assert param in result["error"], result["error"]
        assert needle in result["error"], result["error"]
        assert "hint" in result
        assert recording.calls == [], "a rejected call must never reach the API"

    def test_proxy_host_id_is_rejected_not_silently_unfiltered(self, recording):
        # /logs/stats ignores proxy_host_id upstream: forwarding it would answer
        # with the UNFILTERED count, so the tool refuses and points at host(s).
        result = _stats(proxy_host_id="2b0f6f2e-0000-4000-8000-000000000001")
        assert result["success"] is False, result
        error = result["error"]
        assert "proxy_host_id" in error
        assert "host" in error and "npg_get_logs" in error
        assert "hint" in result
        assert recording.calls == []

    @pytest.mark.parametrize(
        "name,value", [("rule_id", "942100"), ("severity", "error"),
                       ("upstream_addr", "10.0.0.5:8080"), ("upstream_status", "502")],
    )
    def test_other_ignored_filters_rejected(self, recording, name, value):
        result = _stats(**{name: value})
        assert result["success"] is False, (name, result)
        assert name in result["error"], (name, result["error"])
        assert "UNFILTERED" in result["error"], result["error"]
        assert "hint" in result
        assert recording.calls == []

    def test_blank_proxy_host_id_stays_not_set(self, recording):
        result = _stats(proxy_host_id="  ", severity="", upstream_status=" ")
        assert result["success"] is True, result
        _, params = _call(recording)
        assert params is None

    def test_every_accepted_enum_value_round_trips(self, recording):
        for value in sorted(_BLOCK_REASONS):
            recording.calls.clear()
            assert _stats(block_reason=value)["success"] is True, value
        for value in sorted(_STATUS_CLASSES):
            recording.calls.clear()
            assert _stats(status_classes=[value])["success"] is True, value
        for value in sorted(_HTTP_METHODS):
            recording.calls.clear()
            assert _stats(method=value.lower())["success"] is True, value
        # severity stays a npg_get_logs-only filter: /logs/stats ignores it, so
        # this tool declares it only to reject it (see the ignored-filter test).
        stats_sig = inspect.signature(main_mod.npg_get_log_stats).parameters
        assert "severity" in stats_sig and "severity" in _STATS_IGNORED_FILTERS
        assert _stats(severity="error")["success"] is False
