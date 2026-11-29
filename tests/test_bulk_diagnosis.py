"""Unit tests for npg_get_proxy_hosts_diagnosis (fleet-wide diagnosis).

Two layers, both without network access:

* the **per-host fan-out** — a fake client serves one fixture set per host so
  the tests can prove that (a) each host is diagnosed independently, (b) a bad
  host or a failed section never leaks findings into another host, (c) one bad
  host never aborts the batch (it lands in ``hosts_failed`` with an error and a
  status-classified hint), and (d) a host's findings are exactly
  ``_diagnose_proxy_host_sections`` over that host's payloads, annotated with
  the host identity;
* the **tool contract** — only GETs (the read-tier promise), the documented
  envelope, max-50 cap, dedupe, section and severity validation, the
  ``severities`` filter agreeing with ``counts``, and the shared ``expand``
  result-cap parameter.

The fixture payloads mirror the shapes produced by
``tests/test_proxy_host_diagnosis.py`` (real NPG responses), so a renamed
upstream field fails here instead of silently making the fleet look healthy.
"""

from __future__ import annotations

import asyncio

import npg_mcp.main as main_mod
from npg_mcp import toolsets

HOST_A = "11111111-1111-4111-8111-111111111111"
HOST_B = "22222222-2222-4222-8222-222222222222"
HOST_C = "33333333-3333-4333-8333-333333333333"
HOST_BOGUS = "99999999-9999-4999-8999-999999999999"


# ── Payload builders (real NPG shapes) ─────────────────────────────────────
def _host(host_id: str, domain: str, **overrides) -> dict:
    payload = {
        "id": host_id,
        "proxy_type": "http",
        "domain_names": [domain],
        "forward_scheme": "http",
        "forward_host": "127.0.0.1",
        "forward_port": 8080,
        "ssl_enabled": True,
        "ssl_force_https": True,
        "waf_enabled": False,
        "waf_mode": "blocking",
        "waf_paranoia_level": 1,
        "waf_anomaly_threshold": 5,
        "waf_use_global": True,
        "enabled": True,
        "cache_enabled": False,
        "block_exploits": True,
        "config_status": "ok",
    }
    payload.update(overrides)
    return payload


def _clean_sections(host_id: str, domain: str) -> dict[str, dict]:
    """Every section of a freshly created host: zero findings."""
    return {
        "host": _host(host_id, domain),
        "rate_limit": {
            "enabled": False,
            "requests_per_second": 10,
            "burst_size": 20,
            "disable_global": False,
        },
        "bot_filter": {
            "enabled": False,
            "block_bad_bots": True,
            "block_ai_bots": False,
            "allow_search_engines": True,
            "block_suspicious_clients": False,
            "challenge_suspicious": False,
            "disable_global": False,
        },
        "security_headers": {"enabled": False, "hsts_enabled": True},
        "upstream": {"servers": [], "load_balance": "round_robin"},
        "geo": {
            "enabled": False,
            "mode": "blacklist",
            "countries": [],
            "allowed_ips": [],
        },
        "challenge": {
            "enabled": False,
            "challenge_type": "turnstile",
            "site_key": "",
            "has_secret_key": False,
            "token_validity": 86400,
            "min_score": 0.5,
            "apply_to": "both",
        },
        "fail2ban": {
            "enabled": False,
            "max_retries": 5,
            "find_time": 600,
            "ban_time": 3600,
            "fail_codes": "401,403",
            "action": "block",
        },
        "cloud_blocking": {"blocked_providers": [], "challenge_mode": False},
        "waf": {"proxy_host_id": host_id, "waf_enabled": False, "exclusion_count": 0},
        "uri_block": {"enabled": False, "rules": [], "exception_ips": []},
    }


def _disabled_sections(host_id: str, domain: str) -> dict[str, dict]:
    sections = _clean_sections(host_id, domain)
    sections["host"] = _host(host_id, domain, enabled=False)
    return sections


def _geo_whitelist_sections(host_id: str, domain: str) -> dict[str, dict]:
    sections = _clean_sections(host_id, domain)
    sections["geo"] = {
        "enabled": True,
        "mode": "whitelist",
        "countries": [],
        "allowed_ips": [],
    }
    return sections


def _checks(findings: list[dict], host_id: str | None = None) -> set[str]:
    return {
        f["check"] for f in findings if host_id is None or f["host_id"] == host_id
    }


class _FakeClient:
    """Fake NPGClient: serves per-host section fixtures, records every call."""

    def __init__(
        self,
        payloads: dict[str, dict[str, dict]],
        fail_sections: dict[str, tuple[str, ...]] | None = None,
    ):
        self.calls: list[tuple[str, str]] = []
        self.payloads = payloads
        self.fail_sections = {
            host_id: set(sections)
            for host_id, sections in (fail_sections or {}).items()
        }

    def get(self, path, params=None):
        self.calls.append(("GET", path))
        for host_id, sections in self.payloads.items():
            section_paths = main_mod._proxy_host_section_paths(host_id)
            for section, section_path in section_paths.items():
                if path != section_path:
                    continue
                if section in self.fail_sections.get(host_id, set()):
                    raise RuntimeError("NPG API returned HTTP 500")
                return sections[section]
        # Unknown host id (every one of its 11 section paths) -> 404.
        raise RuntimeError("NPG API returned HTTP 404")

    def post(self, path, body=None):  # pragma: no cover - must never be called
        raise AssertionError(f"bulk diagnosis issued a POST: {path}")

    def put(self, path, body=None, params=None):  # pragma: no cover
        raise AssertionError(f"bulk diagnosis issued a PUT: {path}")

    def delete(self, path):  # pragma: no cover
        raise AssertionError(f"bulk diagnosis issued a DELETE: {path}")


def _run(coro):
    return asyncio.run(coro)


def _call(monkeypatch, payloads, host_ids, fail_sections=None, **kwargs):
    client = _FakeClient(payloads, fail_sections=fail_sections)
    monkeypatch.setattr(main_mod, "_get_client", lambda: client)
    return client, _run(main_mod.npg_get_proxy_hosts_diagnosis(host_ids, **kwargs))


def _fleet() -> dict[str, dict[str, dict]]:
    return {
        HOST_A: _disabled_sections(HOST_A, "a.example.test"),
        HOST_B: _geo_whitelist_sections(HOST_B, "b.example.test"),
        HOST_C: _clean_sections(HOST_C, "c.example.test"),
    }


# ── Per-host isolation ─────────────────────────────────────────────────────
class TestFanOut:
    def test_every_host_is_diagnosed_independently(self, monkeypatch):
        _, result = _call(monkeypatch, _fleet(), [HOST_A, HOST_B, HOST_C])
        assert result["success"] is True
        data = result["data"]
        assert data["hosts_checked"] == 3
        assert data["hosts_failed"] == []
        assert data["counts"] == {"critical": 1, "warning": 1, "info": 0}
        assert _checks(data["findings"], HOST_A) == {"host_disabled"}
        assert _checks(data["findings"], HOST_B) == {"geo_whitelist_empty"}
        assert _checks(data["findings"], HOST_C) == set()

    def test_findings_never_leak_between_hosts(self, monkeypatch):
        _, result = _call(monkeypatch, _fleet(), [HOST_A, HOST_B, HOST_C])
        by_host: dict[str, set[str]] = {}
        for finding in result["data"]["findings"]:
            by_host.setdefault(finding["host_id"], set()).add(finding["check"])
        assert by_host == {
            HOST_A: {"host_disabled"},
            HOST_B: {"geo_whitelist_empty"},
        }

    def test_findings_carry_host_identity_and_domains(self, monkeypatch):
        _, result = _call(monkeypatch, _fleet(), [HOST_A, HOST_B])
        for finding in result["data"]["findings"]:
            assert set(finding) == {
                "host_id",
                "domain_names",
                "severity",
                "check",
                "section",
                "detail",
            }
            is_host_a = finding["host_id"] == HOST_A
            expected = "a.example.test" if is_host_a else "b.example.test"
            assert finding["domain_names"] == [expected]

    def test_host_findings_equal_the_pure_function(self, monkeypatch):
        fleet = _fleet()
        _, result = _call(monkeypatch, fleet, [HOST_A, HOST_B], sections=None)
        for host_id in (HOST_A, HOST_B):
            pure = main_mod._diagnose_proxy_host_sections(fleet[host_id], [])
            domain = fleet[host_id]["host"]["domain_names"]
            expected = [
                {"host_id": host_id, "domain_names": domain, **finding}
                for finding in pure
            ]
            actual = [
                f for f in result["data"]["findings"] if f["host_id"] == host_id
            ]
            assert actual == expected

    def test_per_host_summaries_cover_clean_hosts_too(self, monkeypatch):
        _, result = _call(monkeypatch, _fleet(), [HOST_A, HOST_B, HOST_C])
        summaries = {h["host_id"]: h for h in result["data"]["hosts"]}
        assert sorted(summaries) == sorted([HOST_A, HOST_B, HOST_C])
        clean = summaries[HOST_C]
        assert clean["counts"] == {"critical": 0, "warning": 0, "info": 0}
        assert clean["sections_failed"] == []
        assert clean["sections_checked"] == list(main_mod._PROXY_HOST_SECTION_NAMES)
        assert summaries[HOST_A]["counts"] == {"critical": 0, "warning": 1, "info": 0}

    def test_all_requests_are_gets(self, monkeypatch):
        client, _ = _call(monkeypatch, _fleet(), [HOST_A, HOST_B, HOST_C])
        assert {method for method, _ in client.calls} == {"GET"}
        assert len(client.calls) == 33  # 3 hosts x 11 sections

    def test_duplicate_host_ids_are_fetched_once(self, monkeypatch):
        client, result = _call(monkeypatch, _fleet(), [HOST_A, HOST_A, HOST_B])
        assert result["data"]["hosts_checked"] == 2
        assert len(client.calls) == 22
        host_a_findings = [
            f for f in result["data"]["findings"] if f["host_id"] == HOST_A
        ]
        assert len(host_a_findings) == 1


# ── Failure isolation ──────────────────────────────────────────────────────
class TestFailureIsolation:
    def test_bogus_host_lands_in_hosts_failed_without_aborting(self, monkeypatch):
        _, result = _call(monkeypatch, _fleet(), [HOST_A, HOST_BOGUS, HOST_C])
        assert result["success"] is True
        data = result["data"]
        assert data["hosts_checked"] == 2
        assert [h["host_id"] for h in data["hosts_failed"]] == [HOST_BOGUS]
        failed = data["hosts_failed"][0]
        assert "404" in failed["error"]
        assert failed["hint"]
        # The healthy hosts are still fully diagnosed.
        assert _checks(data["findings"], HOST_A) == {"host_disabled"}
        assert _checks(data["findings"]) == {"host_disabled"}

    def test_failed_section_stays_per_host(self, monkeypatch):
        _, result = _call(
            monkeypatch,
            _fleet(),
            [HOST_A, HOST_C],
            fail_sections={HOST_A: ("geo",)},
        )
        data = result["data"]
        assert data["hosts_checked"] == 2
        assert data["hosts_failed"] == []
        assert data["sections_failed"] == ["geo"]
        assert "geo" not in data["sections_checked"]
        summaries = {h["host_id"]: h for h in data["hosts"]}
        assert summaries[HOST_A]["sections_failed"] == ["geo"]
        assert summaries[HOST_C]["sections_failed"] == []
        assert "section_unavailable" in _checks(data["findings"], HOST_A)
        assert "section_unavailable" not in _checks(data["findings"], HOST_C)

    def test_failed_host_section_marks_the_host_failed_quietly(self, monkeypatch):
        _, result = _call(
            monkeypatch,
            _fleet(),
            [HOST_A, HOST_C],
            fail_sections={HOST_A: ("host",)},
        )
        data = result["data"]
        assert [h["host_id"] for h in data["hosts_failed"]] == [HOST_A]
        # No diagnosis for a host with no config: no section_unavailable noise.
        assert _checks(data["findings"]) == set()
        assert [h["host_id"] for h in data["hosts"]] == [HOST_C]

    def test_failed_host_error_keeps_the_status_classified_hint(self, monkeypatch):
        _, result = _call(
            monkeypatch, _fleet(), [HOST_A], fail_sections={HOST_A: ("host",)}
        )
        failed = result["data"]["hosts_failed"][0]
        assert failed["error"] == "NPG API returned HTTP 500"
        assert "server error" in failed["hint"].lower()

    def test_every_section_failing_still_reports_the_host(self, monkeypatch):
        fail = {HOST_A: tuple(main_mod._PROXY_HOST_SECTION_NAMES[1:])}
        _, result = _call(monkeypatch, _fleet(), [HOST_A], fail_sections=fail)
        data = result["data"]
        assert data["hosts_failed"] == []
        summaries = {h["host_id"]: h for h in data["hosts"]}
        assert summaries[HOST_A]["sections_failed"] == list(
            main_mod._PROXY_HOST_SECTION_NAMES[1:]
        )


# ── Ordering ───────────────────────────────────────────────────────────────
class TestOrdering:
    def test_findings_are_sorted_by_severity_then_host(self, monkeypatch):
        fleet = _fleet()
        # HOST_C also gets a critical so both severities are interleaved by host.
        fleet[HOST_C] = _geo_whitelist_sections(HOST_C, "c.example.test")
        _, result = _call(monkeypatch, fleet, [HOST_C, HOST_A, HOST_B])
        findings = result["data"]["findings"]
        rank = {name: i for i, name in enumerate(main_mod._DIAG_SEVERITIES)}
        keys = [
            (rank[f["severity"]], f["host_id"], f["section"], f["check"])
            for f in findings
        ]
        assert keys == sorted(keys)
        assert findings[0]["severity"] == "critical"

    def test_output_is_deterministic(self, monkeypatch):
        client, first = _call(monkeypatch, _fleet(), [HOST_A, HOST_B, HOST_C])
        again = _run(
            main_mod.npg_get_proxy_hosts_diagnosis([HOST_A, HOST_B, HOST_C])
        )
        assert again == first
        assert client.calls  # sanity: the same fake served both runs


# ── Input validation ───────────────────────────────────────────────────────
class TestValidation:
    def test_empty_host_ids_is_rejected_before_any_request(self, monkeypatch):
        client, result = _call(monkeypatch, _fleet(), [])
        assert result["success"] is False
        assert "host_ids" in result["error"]
        assert client.calls == []

    def test_more_than_50_hosts_is_rejected(self, monkeypatch):
        ids = [f"{index:08d}-0000-4000-8000-000000000000" for index in range(51)]
        client, result = _call(monkeypatch, {}, ids)
        assert result["success"] is False
        assert "50" in result["error"]
        assert client.calls == []

    def test_exactly_50_hosts_is_accepted(self, monkeypatch):
        fleet = {
            f"{index:08d}-0000-4000-8000-000000000000": _clean_sections(
                f"{index:08d}-0000-4000-8000-000000000000", f"h{index}.example.test"
            )
            for index in range(50)
        }
        _, result = _call(monkeypatch, fleet, list(fleet))
        assert result["success"] is True
        assert result["data"]["hosts_checked"] == 50

    def test_invalid_section_is_rejected_once_before_fan_out(self, monkeypatch):
        client, result = _call(
            monkeypatch, _fleet(), [HOST_A, HOST_B], sections=["bogus"]
        )
        assert result["success"] is False
        assert "bogus" in result["error"]
        assert client.calls == []

    def test_valid_section_subset_limits_the_fetches(self, monkeypatch):
        client, result = _call(
            monkeypatch, _fleet(), [HOST_A, HOST_B], sections=["host", "geo"]
        )
        assert len(client.calls) == 4  # 2 hosts x 2 sections
        assert result["data"]["sections_checked"] == ["host", "geo"]
        assert result["data"]["sections_failed"] == []
        summaries = {h["host_id"]: h for h in result["data"]["hosts"]}
        assert summaries[HOST_A]["sections_checked"] == ["host", "geo"]

    def test_invalid_severity_is_rejected_before_any_request(self, monkeypatch):
        client, result = _call(monkeypatch, _fleet(), [HOST_A], severities=["fatal"])
        assert result["success"] is False
        assert "fatal" in result["error"]
        assert client.calls == []

    def test_empty_severity_list_is_rejected(self, monkeypatch):
        client, result = _call(monkeypatch, _fleet(), [HOST_A], severities=[])
        assert result["success"] is False
        assert "severities" in result["error"]
        assert client.calls == []

    def test_severity_filter_agrees_with_counts(self, monkeypatch):
        _, result = _call(
            monkeypatch, _fleet(), [HOST_A, HOST_B], severities=["critical"]
        )
        data = result["data"]
        assert {f["severity"] for f in data["findings"]} == {"critical"}
        assert data["counts"] == {"critical": 1, "warning": 0, "info": 0}
        summaries = {h["host_id"]: h for h in data["hosts"]}
        assert summaries[HOST_A]["counts"] == {"critical": 0, "warning": 0, "info": 0}
        assert summaries[HOST_B]["counts"] == {"critical": 1, "warning": 0, "info": 0}

    def test_duplicate_severities_are_deduped(self, monkeypatch):
        _, result = _call(
            monkeypatch,
            _fleet(),
            [HOST_A, HOST_B],
            severities=["critical", "critical", "warning"],
        )
        assert result["data"]["counts"] == {"critical": 1, "warning": 1, "info": 0}

    def test_int_ids_are_interpolated_as_plain_path_segments(self, monkeypatch):
        client, result = _call(monkeypatch, {}, [42], sections=["host"])
        assert client.calls == [("GET", "/api/v1/proxy-hosts/42")]
        assert [h["host_id"] for h in result["data"]["hosts_failed"]] == ["42"]


# ── Tool contract ──────────────────────────────────────────────────────────
class TestToolContract:
    def test_envelope_shape(self, monkeypatch):
        _, result = _call(monkeypatch, _fleet(), [HOST_A])
        assert result["success"] is True
        assert set(result["data"]) == {
            "hosts_checked",
            "hosts_failed",
            "counts",
            "findings",
            "sections_checked",
            "sections_failed",
            "hosts",
        }

    def test_expand_only_declares_the_cap_contract(self, monkeypatch):
        _, compact = _call(monkeypatch, _fleet(), [HOST_A, HOST_B])
        _, expanded = _call(monkeypatch, _fleet(), [HOST_A, HOST_B], expand=True)
        assert expanded == compact

    def test_tool_is_registered_and_read_only(self):
        names = toolsets._discover_tool_names()
        assert "npg_get_proxy_hosts_diagnosis" in names
        assert "npg_get_proxy_hosts_diagnosis" in toolsets.tier_allowed(names, "read")
        assert "npg_get_proxy_hosts_diagnosis" in toolsets.tier_allowed(
            names, "standard"
        )
        annotations = toolsets.annotations_for("npg_get_proxy_hosts_diagnosis")
        assert annotations is not None
        assert annotations.readOnlyHint is True
        assert annotations.destructiveHint is False

    def test_description_names_every_parameter_and_stays_under_the_cap(self):
        tool = next(
            t
            for t in main_mod.mcp._tool_manager.list_tools()
            if t.name == "npg_get_proxy_hosts_diagnosis"
        )
        description = tool.description or ""
        assert len(description) <= 460
        for param in ("host_ids", "sections", "severities", "expand"):
            assert param in description
        assert "50" in description
