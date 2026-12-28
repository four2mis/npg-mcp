"""Unit tests for npg_mcp.toolsets.

Covers:
* tier_allowed at read/standard/full levels.
* read-level returns only get/list/view/download/check/detect prefixed tools.
* standard-level excludes all 48 DESTRUCTIVE_TOOLS.
* full-level returns everything.
* resolve_level normalizes unknown values to full.
* MCP ToolAnnotations: every tool annotated, destructive/read-only/idempotent/
  open-world hints derived from each tool's HTTP verbs, hints reaching the
  served tools/list surface.

Pure-function tests — no MCP server, no network.
"""

from __future__ import annotations

from npg_mcp.toolsets import (
    DESTRUCTIVE_TOOLS,
    VALID_LEVELS,
    annotate_tools,
    annotations_for,
    resolve_level,
    tier_allowed,
)


def _sample_tools() -> set[str]:
    """A representative tool name set mirroring the real naming contract."""
    return {
        # read-only prefixes (kept at read level)
        "npg_get_settings",
        "npg_list_proxy_hosts",
        "npg_view_log_file",
        "npg_download_backup",
        "npg_check_update",
        # read prefix but denylisted from the read tier (POST body)
        "npg_detect_telegram_chats",
        # mutations (only at standard/full)
        "npg_create_proxy_host",
        "npg_update_proxy_host",
        "npg_ban_ip",
        "npg_unban_ip",
        "npg_delete_proxy_host",
        "npg_restore_backup",
        "npg_set_user_password",
        "npg_reset_settings",
        "npg_revoke_api_token",
        "npg_cleanup_logs",
    }


class TestResolveLevel:
    def test_none_defaults_to_full(self):
        assert resolve_level(None) == "full"

    def test_valid_levels_roundtrip(self):
        for level in VALID_LEVELS:
            assert resolve_level(level) == level

    def test_case_and_whitespace_insensitive(self):
        assert resolve_level("  READ ") == "read"
        assert resolve_level("Standard") == "standard"

    def test_unknown_value_falls_back_to_full(self):
        assert resolve_level("junk") == "full"
        assert resolve_level("read-write") == "full"

    def test_empty_string_falls_back_to_full(self):
        assert resolve_level("") == "full"


class TestTierAllowed:
    def test_full_returns_everything(self):
        tools = _sample_tools()
        assert tier_allowed(tools, "full") == tools
        assert len(tier_allowed(tools, "full")) == len(tools)

    def test_read_returns_only_readonly_prefixes(self):
        tools = _sample_tools()
        allowed = tier_allowed(tools, "read")
        assert allowed == {
            "npg_get_settings",
            "npg_list_proxy_hosts",
            "npg_view_log_file",
            "npg_download_backup",
            "npg_check_update",
        }
        # every allowed name must match one of the read prefixes
        for name in allowed:
            assert name.startswith(
                ("npg_get_", "npg_list_", "npg_view_",
                 "npg_download_", "npg_check_", "npg_detect_")
            )

    def test_read_prefix_without_denylist_entry_is_kept(self):
        # Guard against over-broad exclusions: a plain check/detect tool that
        # is NOT denylisted still lands in the read tier.
        assert tier_allowed({"npg_check_update"}, "read") == {"npg_check_update"}
        assert tier_allowed({"npg_detect_telegram_chats"}, "read") == set()

    def test_read_tier_denylist_entries(self):
        from npg_mcp.toolsets import _READ_TIER_DENYLIST

        assert _READ_TIER_DENYLIST == frozenset(
            {
                "npg_check_log_archive",
                "npg_detect_telegram_chats",
                "npg_check_backup_restore",
            }
        )
        for name in _READ_TIER_DENYLIST:
            # denylisted tools are hidden at read but still available above it
            assert tier_allowed({name}, "read") == set()
            assert tier_allowed({name}, "standard") == {name}
            assert tier_allowed({name}, "full") == {name}

    def test_read_tier_denylist_entries_match_read_regex(self):
        # A denylist entry that the read regex never matches would be dead
        # weight and would silently stop protecting anything.
        from npg_mcp.toolsets import _READ_NAME_RE, _READ_TIER_DENYLIST

        for name in _READ_TIER_DENYLIST:
            assert _READ_NAME_RE.match(name), name

    def test_read_tier_denylist_entries_exist_in_main(self):
        from npg_mcp.toolsets import _READ_TIER_DENYLIST, _discover_tool_names

        all_tools = _discover_tool_names()
        for name in _READ_TIER_DENYLIST:
            assert name in all_tools, name

    def test_read_tier_allowlist_entries(self):
        """Pure-GET tools whose names fall outside the read prefix convention."""
        from npg_mcp.toolsets import _READ_TIER_ALLOWLIST

        assert _READ_TIER_ALLOWLIST == frozenset(
            {
                "npg_bulk_get_proxy_host_full",
                "npg_bulk_export_proxy_hosts",
                "npg_export_proxy_host",
                "npg_match_filter_subscriptions",
                "npg_system_self_check",
            }
        )
        for name in _READ_TIER_ALLOWLIST:
            # admitted at read, and unchanged at the higher tiers
            assert tier_allowed({name}, "read") == {name}
            assert tier_allowed({name}, "standard") == {name}
            assert tier_allowed({name}, "full") == {name}

    def test_read_tier_allowlist_entries_exist_in_main(self):
        # A dead allowlist entry would silently stop admitting anything.
        from npg_mcp.toolsets import _READ_TIER_ALLOWLIST, _discover_tool_names

        all_tools = _discover_tool_names()
        for name in _READ_TIER_ALLOWLIST:
            assert name in all_tools, name

    def test_read_tier_allowlist_entries_do_not_match_read_regex(self):
        # An allowlist entry the read regex already matches is redundant: the
        # regex would admit it anyway, so it belongs in the denylist logic
        # instead. Guards against the allowlist quietly growing prefix-named
        # entries that change nothing.
        from npg_mcp.toolsets import _READ_NAME_RE, _READ_TIER_ALLOWLIST

        for name in _READ_TIER_ALLOWLIST:
            assert not _READ_NAME_RE.match(name), name

    def test_read_tier_allowlist_disjoint_from_denylist(self):
        # A name in both lists is excluded (denylist wins), which would make
        # the allowlist entry a contradiction. Fail loudly instead.
        from npg_mcp.toolsets import _READ_TIER_ALLOWLIST, _READ_TIER_DENYLIST

        assert _READ_TIER_ALLOWLIST & _READ_TIER_DENYLIST == frozenset()

    def test_read_tier_allowlist_verbs_are_get_only(self):
        """The read tier's no-mutation contract, re-proved per allowlist entry.

        ``_tool_verbs()`` AST-harvests the HTTP verbs each tool body calls
        (following private module-level helpers). Every admitted tool is pure
        GET today; if a future edit adds a POST/PUT/DELETE to one of the
        bodies, this fails and the allowlist entry must be revisited — that is
        what keeps ``read`` safe rather than merely conventionally named.
        """
        from npg_mcp.toolsets import _READ_TIER_ALLOWLIST, _tool_verbs

        verbs = _tool_verbs()
        for name in sorted(_READ_TIER_ALLOWLIST):
            assert verbs.get(name) == frozenset({"get"}), (name, verbs.get(name))

    def test_read_tier_allowlist_admits_exactly_the_allowlisted_reads(self):
        """No accidental widening: read == (regex matches - denylist) | allowlist.

        Recomputed from the live ``npg_mcp/main.py`` tool names, so any bulk
        write tool (``npg_bulk_update_*``, ``npg_bulk_add_*``, …) staying out
        of ``read`` is asserted, not assumed.
        """
        from npg_mcp.toolsets import (
            _READ_NAME_RE,
            _READ_TIER_ALLOWLIST,
            _READ_TIER_DENYLIST,
            _discover_tool_names,
        )

        all_tools = _discover_tool_names()
        expected = {
            n
            for n in all_tools
            if (_READ_NAME_RE.match(n) or n in _READ_TIER_ALLOWLIST)
            and n not in _READ_TIER_DENYLIST
        }
        assert tier_allowed(all_tools, "read") == expected
        # explicit negative proofs for the whole bulk_* family
        read = tier_allowed(all_tools, "read")
        assert {
            "npg_bulk_get_proxy_host_full",
            "npg_bulk_export_proxy_hosts",
            "npg_export_proxy_host",
            "npg_match_filter_subscriptions",
            "npg_system_self_check",
        } <= read
        for name in (
            "npg_bulk_update_proxy_hosts",
            "npg_bulk_delete_proxy_hosts",
            "npg_bulk_add_uri_block_rule",
            "npg_bulk_import_proxy_hosts",
            "npg_bulk_renew_certificates",
            "npg_bulk_set_proxy_hosts_enabled",
            "npg_bulk_apply_certificate",
            "npg_bulk_unban_ips",
        ):
            assert name in all_tools, name
            assert name not in read, name

    def test_read_tier_admits_every_pure_get_tool(self):
        """Completeness guard: a pure-GET tool must be callable at ``read``.

        Every tool whose AST-derived verbs are a subset of ``_READ_VERBS``
        should be exposed at ``read`` — otherwise a monitoring agent cannot
        call a read-only diagnostic just because its name falls outside the
        ``npg_(get|list|view|download|check|detect)`` convention. Exactly two
        deliberate exclusions remain, both documented:
        * ``npg_auth_sso_start`` — GET that starts an interactive SSO redirect
          flow (returns an IdP URL); an auth-flow helper, not monitoring data.
        * ``npg_check_backup_restore`` — GET that creates + deletes a throwaway
          backup row; already in ``_READ_TIER_DENYLIST``.
        A new pure-GET tool outside the naming convention fails here and forces
        an explicit allowlist (or documented-exclusion) decision.
        """
        from npg_mcp.toolsets import (
            _READ_VERBS,
            _discover_tool_names,
            _tool_verbs,
        )

        verbs = _tool_verbs()
        all_tools = _discover_tool_names()
        read = tier_allowed(all_tools, "read")
        pure_get_but_hidden = {
            n
            for n in all_tools
            if verbs.get(n) and set(verbs[n]) <= _READ_VERBS and n not in read
        }
        assert pure_get_but_hidden == {
            "npg_auth_sso_start",
            "npg_check_backup_restore",
        }

    def test_read_excludes_all_mutations(self):
        allowed = tier_allowed(_sample_tools(), "read")
        for mut in (
            "npg_create_proxy_host",
            "npg_ban_ip",
            "npg_delete_proxy_host",
        ):
            assert mut not in allowed

    def test_standard_excludes_all_51_destructive_tools(self):
        tools = _sample_tools()
        allowed = tier_allowed(tools, "standard")
        assert len(DESTRUCTIVE_TOOLS) == 51
        # every destructive tool in the sample set is hidden
        for name in tools:
            if name in DESTRUCTIVE_TOOLS:
                assert name not in allowed

    def test_standard_keeps_non_destructive_mutations(self):
        allowed = tier_allowed(_sample_tools(), "standard")
        assert "npg_create_proxy_host" in allowed
        assert "npg_update_proxy_host" in allowed
        assert "npg_unban_ip" in allowed
        assert "npg_ban_ip" not in allowed
        assert "npg_delete_proxy_host" not in allowed

    def test_read_is_subset_of_standard_is_subset_of_full(self):
        tools = _sample_tools()
        read = tier_allowed(tools, "read")
        standard = tier_allowed(tools, "standard")
        full = tier_allowed(tools, "full")
        assert read <= standard <= full

    def test_empty_set(self):
        assert tier_allowed(set(), "read") == set()
        assert tier_allowed(set(), "standard") == set()
        assert tier_allowed(set(), "full") == set()

    def test_unknown_level_raises_nothing_and_behaves_like_read_default(self):
        # tier_allowed is only ever called with a resolved level by
        # configure_toolset; unknown strings fall through to the read branch.
        assert tier_allowed({"npg_get_x"}, "bogus") == {"npg_get_x"}


class TestDestructiveListIntegrity:
    def test_all_destructive_names_follow_delete_remove_or_verb_pattern(self):
        # The 46 names must be a stable, self-consistent set (no dupes).
        assert len(DESTRUCTIVE_TOOLS) == len(set(DESTRUCTIVE_TOOLS))
        # every entry is a valid npg_ tool name
        for name in DESTRUCTIVE_TOOLS:
            assert name.startswith("npg_")
            assert " " not in name

    def test_no_readonly_prefix_collides_with_destructive(self):
        for name in DESTRUCTIVE_TOOLS:
            assert not name.startswith(
                ("npg_get_", "npg_list_", "npg_view_", "npg_download_",
                 "npg_check_", "npg_detect_")
            ), name


class TestDerivedDestructiveTools:
    """Guardrails for the import-time regex derivation.

    DESTRUCTIVE_TOOLS is auto-derived from tool name prefixes (see the
    module docstring naming convention). These tests pin that derivation
    against the real tool surface in npg_mcp/main.py so the manual-list
    replacement cannot silently change the exposed set at any level.
    """

    def test_derived_set_matches_regex_semantics(self):
        from npg_mcp.toolsets import (
            _DESTRUCTIVE_ALLOWLIST,
            _DESTRUCTIVE_DENYLIST,
            _DESTRUCTIVE_NAME_RE,
            _discover_tool_names,
        )

        all_tools = _discover_tool_names()
        regex_matches = {n for n in all_tools if _DESTRUCTIVE_NAME_RE.match(n)}
        # every regex match is destructive (minus allowlist, plus denylist)
        expected = (regex_matches | _DESTRUCTIVE_DENYLIST) - _DESTRUCTIVE_ALLOWLIST
        assert DESTRUCTIVE_TOOLS == expected
        assert DESTRUCTIVE_TOOLS <= all_tools
        # allowlist is empty; denylist holds exactly the bulk-delete tool
        assert not _DESTRUCTIVE_ALLOWLIST
        assert _DESTRUCTIVE_DENYLIST == frozenset({"npg_bulk_delete_proxy_hosts"})

    def test_standard_level_matches_total_minus_destructive(self):
        from npg_mcp.toolsets import _discover_tool_names

        all_tools = _discover_tool_names()
        # Invariant: standard hides exactly the destructive set.
        assert (
            len(tier_allowed(all_tools, "standard"))
            == len(all_tools) - len(DESTRUCTIVE_TOOLS)
            == 297
        )
        # Live surface guardrail (current HEAD): 348 tools, 51 destructive.
        assert len(all_tools) == 348
        assert len(DESTRUCTIVE_TOOLS) == 51

    def test_destructive_count_51_exact(self):
        # The task's hard guardrail: exactly 51 destructive tools (was 49 before
        # the NPG 3.0.0 sync added npg_remove_proxy_host_priority_address and
        # npg_remove_trusted_address).
        assert len(DESTRUCTIVE_TOOLS) == 51

    def test_standard_and_read_counts_are_stable(self):
        from npg_mcp.toolsets import _discover_tool_names

        all_tools = _discover_tool_names()
        assert len(tier_allowed(all_tools, "standard")) == 297
        # 148 → 152: the two pure-GET bulk reads admitted via
        # _READ_TIER_ALLOWLIST (npg_bulk_get_proxy_host_full,
        # npg_bulk_export_proxy_hosts) plus the two 2.74.0 maintenance GETs.
        # 152 → 153: npg_get_global_defaults_usage (NPG 2.75.0).
        # 153 → 156: three pure-GET tools admitted via _READ_TIER_ALLOWLIST
        # (npg_export_proxy_host, npg_match_filter_subscriptions,
        # npg_system_self_check).
        # 156 → 159: NPG 2.79.0 sync (npg_get_dashboard_attention,
        # npg_get_proxy_host_monitor, npg_check_block).
        # 159 → 163: NPG 3.0.0 sync (npg_get_protection_overview,
        # npg_get_exceptions, npg_get_waf_observations,
        # npg_get_waf_host_observation).
        assert len(tier_allowed(all_tools, "read")) == 163
        assert len(tier_allowed(all_tools, "full")) == 348

    def test_read_tier_has_no_mutating_verbs(self):
        """The read tier's contract: every exposed tool only issues GETs.

        Regression guard for the preflight finding that two POST-routed probes
        (``npg_check_log_archive``, ``npg_detect_telegram_chats``) were
        exposed at ``NPG_TOOL_LEVEL=read``. A new ``check_*``/``detect_*`` tool
        with a mutating body now fails here instead of silently shipping.
        """
        from npg_mcp.toolsets import (
            _READ_VERBS,
            _discover_tool_names,
            _tool_verbs,
        )

        verbs = _tool_verbs()
        offenders = []
        for name in sorted(tier_allowed(_discover_tool_names(), "read")):
            tool_verbs = verbs.get(name)
            if not tool_verbs or not tool_verbs <= _READ_VERBS:
                offenders.append((name, sorted(tool_verbs or [])))
        assert offenders == []

    def test_docstring_documents_naming_convention(self):
        import inspect

        from npg_mcp import toolsets

        doc = inspect.getdoc(toolsets) or ""
        assert "naming convention" in doc.lower()
        assert "delete_" in doc
        assert "DESTRUCTIVE_ALLOWLIST" in doc
        assert "DESTRUCTIVE_DENYLIST" in doc

    def test_bulk_delete_denylisted_bulk_apply_not(self):
        """The bulk-delete tool is destructive (denylist); the bulk cert-apply
        tool is a normal mutation and must NOT be hidden at standard level."""
        from npg_mcp.toolsets import _discover_tool_names

        all_tools = _discover_tool_names()
        assert "npg_bulk_apply_certificate" in all_tools
        assert "npg_bulk_delete_proxy_hosts" in all_tools
        assert "npg_bulk_delete_proxy_hosts" in DESTRUCTIVE_TOOLS
        assert "npg_bulk_apply_certificate" not in DESTRUCTIVE_TOOLS
        allowed = tier_allowed(all_tools, "standard")
        assert "npg_bulk_delete_proxy_hosts" not in allowed
        assert "npg_bulk_apply_certificate" in allowed


def _hints(annotations) -> dict:
    """Return ToolAnnotations as protocol wire names (mcp 1.x and 2.x safe).

    mcp 1.x declares the fields camelCase (``readOnlyHint``); mcp 2.x renames
    them snake_case with camelCase aliases. ``model_dump(by_alias=True)`` yields
    the camelCase wire names on both, so the tests never depend on the installed
    SDK's Python attribute names.
    """
    return annotations.model_dump(by_alias=True)


class TestToolAnnotations:
    """MCP ToolAnnotations are derived per tool and reach the served surface.

    Classification is derived from the HTTP verbs each tool body calls
    (AST-harvested from ``npg_mcp/main.py``) plus the destructive-name registry
    — never from a hand-maintained name table — so these tests pin the
    derivation itself rather than a snapshot of its output.
    """

    @staticmethod
    def _served() -> dict:
        """``tools/list`` exactly as an MCP client receives it."""
        import asyncio

        import npg_mcp.main as main_mod

        annotate_tools(main_mod.mcp)
        return {tool.name: tool for tool in asyncio.run(main_mod.mcp.list_tools())}

    def test_every_registered_tool_is_annotated(self):
        from npg_mcp.toolsets import _discover_tool_names

        all_tools = _discover_tool_names()
        assert len(all_tools) == 348
        missing = sorted(n for n in all_tools if annotations_for(n) is None)
        assert missing == []

    def test_every_tool_body_yields_route_data(self):
        """A tool whose HTTP call convention is unrecognized fails here."""
        from npg_mcp.toolsets import _discover_tool_names, _tool_verbs

        verbs = _tool_verbs()
        assert set(verbs) == _discover_tool_names()
        assert sorted(n for n, v in verbs.items() if not v) == []

    def test_destructive_tools_carry_destructive_hint(self):
        assert DESTRUCTIVE_TOOLS
        for name in DESTRUCTIVE_TOOLS:
            hints = _hints(annotations_for(name))
            assert hints["destructiveHint"] is True, name
            assert hints["readOnlyHint"] is False, name
            assert hints["idempotentHint"] is False, name

    def test_get_only_tools_are_read_only(self):
        from npg_mcp.toolsets import _READ_VERBS, _READONLY_DENYLIST, _tool_verbs

        get_only = [
            name
            for name, verbs in _tool_verbs().items()
            if verbs and verbs <= _READ_VERBS and name not in _READONLY_DENYLIST
        ]
        assert len(get_only) > 100
        for name in get_only:
            assert _hints(annotations_for(name))["readOnlyHint"] is True, name

    def test_mutating_routes_are_never_read_only(self):
        from npg_mcp.toolsets import _MUTATING_VERBS, _tool_verbs

        mutating = [
            name
            for name, verbs in _tool_verbs().items()
            if verbs & _MUTATING_VERBS
        ]
        assert len(mutating) > 100
        for name in mutating:
            assert _hints(annotations_for(name))["readOnlyHint"] is False, name

    def test_idempotent_hint_rules(self):
        from npg_mcp.toolsets import _READ_VERBS, _tool_verbs

        for name, verbs in _tool_verbs().items():
            expected = (
                bool(verbs)
                and name not in DESTRUCTIVE_TOOLS
                and verbs <= (_READ_VERBS | {"put"})
            )
            hints = _hints(annotations_for(name))
            assert hints["idempotentHint"] is expected, name

    def test_readonly_denylist_entries_are_live_get_only_tools(self):
        """A stale denylist entry (or a newly side-effecting GET) fails here."""
        from npg_mcp.toolsets import _READ_VERBS, _READONLY_DENYLIST, _tool_verbs

        verbs = _tool_verbs()
        assert "npg_check_backup_restore" in _READONLY_DENYLIST
        for name in _READONLY_DENYLIST:
            assert name in verbs, f"stale denylist entry {name}"
            assert verbs[name] <= _READ_VERBS, f"{name} is not GET-only"
            assert _hints(annotations_for(name))["readOnlyHint"] is False

    def test_closed_world_tools_are_registered_read_only_catalogs(self):
        from npg_mcp.toolsets import _CLOSED_WORLD_TOOLS, _READ_VERBS, _tool_verbs

        verbs = _tool_verbs()
        assert _CLOSED_WORLD_TOOLS
        for name in _CLOSED_WORLD_TOOLS:
            assert name in verbs, f"unknown closed-world tool {name}"
            assert verbs[name] <= _READ_VERBS, name
            hints = _hints(annotations_for(name))
            assert hints["readOnlyHint"] is True, name
            assert hints["openWorldHint"] is False, name
        # Every other tool keeps the spec default (interacts with an open world).
        others = [n for n in verbs if n not in _CLOSED_WORLD_TOOLS]
        assert len(others) > 250
        for name in others:
            assert _hints(annotations_for(name))["openWorldHint"] is True, name

    def test_title_derivation(self):
        from npg_mcp.toolsets import _tool_title

        assert _tool_title("npg_update_proxy_host_waf") == "NPG Update Proxy Host WAF"
        assert _tool_title("npg_list_dns_providers") == "NPG List DNS Providers"
        assert _tool_title("npg_ban_ip") == "NPG Ban IP"
        assert _tool_title("npg_get_auth_sso_providers") == (
            "NPG Get Auth SSO Providers"
        )

    def test_every_annotation_carries_title_and_all_hints(self):
        from npg_mcp.toolsets import _discover_tool_names

        keys = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
        for name in _discover_tool_names():
            hints = _hints(annotations_for(name))
            assert hints["title"].startswith("NPG "), name
            for key in keys:
                assert isinstance(hints[key], bool), (name, key)

    def test_annotations_reach_served_tools_list(self):
        served = self._served()
        assert len(served) == 348
        assert [n for n, t in served.items() if t.annotations is None] == []
        for name, tool in served.items():
            expected = _hints(annotations_for(name))
            served_hints = _hints(tool.annotations)
            for key in (
                "title",
                "readOnlyHint",
                "destructiveHint",
                "idempotentHint",
                "openWorldHint",
            ):
                assert served_hints[key] == expected[key], (name, key)
            # the display title is also exposed on the tool itself
            assert tool.title == expected["title"], name

    def test_unknown_tool_has_no_annotations(self):
        assert annotations_for("npg_not_a_tool") is None

    def test_annotate_tools_is_idempotent(self):
        import npg_mcp.main as main_mod

        assert annotate_tools(main_mod.mcp) == 348
        assert annotate_tools(main_mod.mcp) == 348

    def test_annotate_tools_never_raises_on_broken_tool_manager(self):
        class Broken:
            @property
            def _tool_manager(self):
                raise RuntimeError("boom")

        assert annotate_tools(Broken()) == 0
