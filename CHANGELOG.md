# Changelog

## [1.28.2] - 2026-12-31

### What changed
- **Upstream NPG v3.0.2 sync (description-only, no signature change)** — upstream 3.0.2 adds, removes and retypes no operation and changes no request model, so `swagger.yaml` was refreshed for the `info.version` bump only; the surfaced tool set stays 348 and tier counts stay read 163 / standard 297 / full 348.
- **Three probe-tool descriptions now document the Host/TLS SNI behavior** — `npg_precheck_proxy_host`, `npg_probe_upstream` and `npg_bulk_probe_upstreams` state that the backend check / dial sends the first non-wildcard domain as the `Host` header and TLS SNI, so a wildcard-only or non-public name no longer reads as an unexplained backend failure. No parameter was added, removed or retyped.
- **Verified on the isolated test stack** — HEAD `15a74d3` was built to a local image (`local/npg-mcp:15a74d3`, in-image `main.py` sha256 byte-identical to HEAD) and exercised via live MCP JSON-RPC against test NPG 3.0.2 on 127.0.0.1:9081: `tools/list` serves all three rewritten descriptions at 348 tools, and a disposable `verify-302.test` host was created → `npg_precheck_proxy_host` (`backend.answers: true`) → `npg_probe_upstream` (`status: ok`) → `npg_bulk_probe_upstreams` (`hosts_failed: []`, `dead: []`) → deleted (re-GET 404, 0 hosts left). A 7-tool regression sample (`npg_list_proxy_hosts`, `npg_get_dashboard_attention`, `npg_check_block`, `npg_get_waf_observations`, `npg_get_system_settings`, `npg_get_instance`, `npg_get_health`) all returned `success: true`. Local gates: 348 tools, 0 duplicate names, tier counts 163 / 297 / 348 match, `regenerate_all_docs.py --check` exit 0 (longest description 460 chars), pytest 1048 passed.

### What's new
- (none) — this release is an upstream 3.0.2 metadata sync plus three description corrections; no tool, parameter or capability was added.

### Breaking changes
- (none) — no tool, parameter or default changed.

## [1.28.1] - 2026-12-30

### What changed
- **Upstream NPG v3.0.1 sync (description-only, no signature change)** — upstream 3.0.1 is a security/maintenance release with no new or removed operations (352 → 352), so no tool was added, removed or retyped; the surfaced tool set stays 348 and tier counts stay read 163 / standard 297 / full 348. `swagger.yaml` was refreshed from upstream tag v3.0.1.
- **`npg_get_upstream_health` description rewritten** — the previous text ("stored health only, upstream runs no prober, is_healthy/last_check_at are never updated") became false in NPG 3.0.1: each call now dials every server in the pool (TCP connect) and reports `is_healthy` / `healthy_count` / `last_error` / `last_check_at` measured at call time. Servers flagged `is_down` are not tried and count as unhealthy; UDP-host and unix-socket servers count healthy with no `last_check_at`; a dead server can take ~9 s (this fixes upstream #452, where the endpoint answered healthy for a fully dead pool).
- **`npg_update_proxy_host_upstream` description updated** — upstream 3.0.1 deprecates the `health_check_*` fields (still accepted, still inert), and a value containing whitespace, quotes or `;` now answers upstream 400.
- **`npg_get_logs` description updated** — since 3.0.1 a WAF-blocked row carries `waf` and `rule_id`, so a block reason of "waf" is no longer reported as reason-less; rows logged before the update keep the old shape.
- **Verified on the isolated test stack** — HEAD `d307aa2` was built to a local image (`local/npg-mcp:d307aa2`, in-image `main.py` sha256 byte-identical to HEAD) and exercised via live MCP JSON-RPC against the test NPG: `tools/list` serves all three rewritten descriptions at 348 tools, and a disposable proxy host was created → `npg_update_proxy_host_upstream` (two dead servers) → `npg_get_upstream_health` returned `is_healthy: false`, `healthy_count: 0`, `unhealthy_count: 2`, `last_error: "no connection"`, `last_check_at` at call time → `npg_get_logs` ok → host deleted, re-list `total: 0`. Local gates: 348 tools, 0 duplicate names, tier counts 163 / 297 / 348 match, `regenerate_all_docs.py --check` exit 0 (longest description 453 chars), pytest 1048 passed, ruff / mypy / static_preflight clean.

### What's new
- (none) — this release is an upstream 3.0.1 metadata sync plus three description corrections; no tool, parameter or capability was added.

### Breaking changes
- (none) — no tool, parameter or default changed; the only behavioral difference comes from upstream NPG 3.0.1 itself (`npg_get_upstream_health` now performs a live probe instead of reporting insert defaults).

## [1.28.0] - 2026-12-29

### What changed
- **Upstream NPG v3.0.0 sync** — `swagger.yaml` re-fetched to 3.0.0 (+10 operations / +7 paths, 0 removals: the protection-level API, single-entry priority-address and trusted-address routes, the exceptions reader, WAF observation routes and the bulk WAF host-exclusion route), `npg_mcp/permission_map.py` regenerated for the new routes, and `tool-schemas.yaml` + both READMEs regenerated in the same commit. Tool count 338 → 348, tier counts read 163 / standard 297 / full 348 (`.env.example`, both READMEs and the tests updated together, plus 32 new unit tests).
- **`npg_list_proxy_hosts` gained a `protection` filter** (`off|minimal|normal|strong|custom|log_only|blocking`) — narrows the list to hosts whose effective protection level matches as nginx runs it; `custom`/`log_only`/`blocking` hide default-inheriting hosts for a token without `waf:read`. All existing parameters behave as before and the description was rewritten in the same commit.
- **`NPGClient.delete()` accepts an optional JSON `body`** — NPG 3.0.0's single-entry list routes (`DELETE /proxy-hosts/{id}/priority-addresses`, `DELETE /system-settings/trusted-addresses`) carry their entry as `{"address": "..."}`; with no body passed every other DELETE is byte-identical to before.
- **11 tool descriptions updated for 3.0.0 behavior (no signature change)** — `npg_get_proxy_host` / `npg_get_proxy_host_full` / `npg_bulk_get_proxy_host_full` now document the read-only `protection` block returned beside the stored `waf_*` columns; `npg_get_dashboard_attention` documents the `recorded {count, proxy_host_id, domain}` log-only-WAF rollup; `npg_update_global_waf` documents the HTTP 422 `nginx_refused` rollback answer; `npg_get_global_waf` notes a new install starts with the WAF only logging (`mode=detection`); `npg_list_waf_rules` documents `control=true` marking steering rules; `npg_get_waf_host_config` points at `npg_get_protection_overview` / `npg_add_waf_host_exclusions`; `npg_clear_certificate_error` documents the `certificate:write` requirement; `npg_clone_proxy_host` documents that a load-balanced source's servers are no longer copied in 3.0.0.
- **Verified on the isolated test stack** — HEAD `98b6a50` was built to a local image (`local/npg-mcp:98b6a50`, in-image `main.py` sha256 byte-identical to HEAD) and exercised through live MCP JSON-RPC against NPG 3.0.1: all 10 new tools plus the `protection` filter, run on a disposable proxy host (protection dry-run → apply → revert to default, priority address add/remove, trusted address add/remove, bulk WAF host exclusions) and deleted afterwards, plus a 5-tool unrelated regression sample — all `success: true`, stack left clean. Local gates: 348 tools, 0 duplicate names, tier counts 163 / 297 / 348 match, `regenerate_all_docs.py --check` exit 0, pytest 1048 passed, ruff / mypy / static_preflight clean.

### What's new
- `npg_get_protection_overview` — one call for how every proxy host is protected as nginx runs it: the `default` level, `defaults {country, cloud, bots, rate_limit, headers}`, and per-host `protection {level, waf, sensitivity, score, block_exploits, source, since}`.
- `npg_update_proxy_host_protection` — change the protection of 1-1000 proxy hosts in ONE nginx reload (all or none) via `use_default`, `level` (`off|minimal|normal|strong`), explicit `values`, or `waf=log_only|blocking`; `dry_run=true` plans only, and a 422 `nginx_refused` leaves everything unchanged.
- `npg_add_proxy_host_priority_address` / `npg_remove_proxy_host_priority_address` — let one address (IP, CIDR or domain name) in on a single host, skipping country/cloud/bot rules (and, unless a name, the WAF); a single-entry write onto the host's geo `allowed_ips`/`allowed_hostnames`.
- `npg_add_trusted_address` / `npg_remove_trusted_address` — let one address in on EVERY host (skips bans, blocklists, country/cloud/bot rules, rate limits, access lists and maintenance); a single-entry write onto `global_trusted_ips` / `global_trusted_hostnames` that keeps the rest of the list.
- `npg_get_exceptions` — every allow/exception list in one reading (`kind=trusted|priority|country|access_list|rate_limit|paths|waf_rule|exploit_rule|exploit_paths|bot|sign_in|blocklist`) with `unused` explaining why a row does nothing.
- `npg_get_waf_observations` / `npg_get_waf_host_observation` — what each host's WAF met in the last 7 days (`would_block`, `matched`, `last_seen`) and the per-host detail with the offending request groups, `verdict` and an `offer {rule_ids, scope_type, scope_value}` you can hand straight to `npg_add_waf_host_exclusions`.
- `npg_add_waf_host_exclusions` — exclude several WAF rules of one host in one scope in a single nginx reload (bulk `npg_disable_waf_rule`), `scope_type=host|uri|param`.

### Breaking changes
- **The surfaced tool set grew 338 → 348** and the tier counts moved to read 163 / standard 297 / full 348; `npg_get_protection_overview`, `npg_get_exceptions`, `npg_get_waf_observations` and `npg_get_waf_host_observation` are in the `read` tier, the other six new tools in `standard`.
- **`npg_clear_certificate_error` now needs `certificate:write`** — upstream 3.0.0 moved `DELETE /certificates/{id}/error` off `certificate:delete`, so a token without it gets upstream 403 and `NPG_TOOL_SCOPE_FILTER` hides the tool.
- **`npg_clone_proxy_host` no longer copies a load-balanced source's servers** — 3.0.0 upstream behavior change; a cloned host starts with its own upstream configuration.

## [1.27.1] - 2026-12-27

### What changed
- **Upstream NPG v2.79.1 sync (security release)** — `swagger.yaml` re-fetched to 2.79.1 (342 operations, unchanged), `npg_mcp/permission_map.py` regenerated, and `tool-schemas.yaml` regenerated in the same commit. Tool count stays 338, tier counts stay read 159 / standard 289 / full 338.
- **Backup downloads are now permissioned `backup:create`** — upstream NPG 2.79.1 moved `GET /api/v1/backups/{id}/download` from `backup:read` to `backup:create` because the archive holds private keys and every stored credential (and downloads are audit-logged now). `permission_map.py` route + tool entry and the `npg_download_backup` description were updated to match.
- **8 tool descriptions brought in line with 2.79.1 behavior (no signature change)** — `npg_download_backup` (`backup:create` requirement, audit log); `npg_get_certificate_download` (`key` and `all` need `certificate:write`, else upstream 403; `cert`/`fullchain`/`chain` need `certificate:read`; `all` is the default when `file_type` is omitted); `npg_list_auth_providers` / `npg_create_auth_provider` / `npg_get_auth_provider` / `npg_update_auth_provider` (`config.request_headers[].value` is write-only, reads as `********`, and sending `********` back on update keeps the stored value — a literal `********` on create stores the placeholder); `npg_create_proxy_host_geo` / `npg_update_proxy_host_geo` (`allow_private_ips` exempts only the local networks 10/8, 172.16/12, 192.168/16, 100.64/10, 127/8, 169.254/16, fc00::/7, ::1, fe80::/10; unknown-country public IPs are blocked in whitelist mode).
- **Verified on the isolated test stack** — HEAD `d97085b` was built to a local image (`local/npg-mcp:d97085b`, in-container `main.py` + `permission_map.py` sha256 byte-identical to HEAD) and exercised via live MCP calls against NPG 2.79.1: `npg_get_server_info` reports 338 tools at tier `full`, all 8 updated descriptions are served, a backup create → download → delete round-trip exercised the re-permissioned `backup:create` route, a geo create → update → get → delete cycle on a disposable proxy host, and a 10-tool read-tier regression sample all returned `success: true`. Local gates: 338 tools, 0 duplicates, tier counts 159 / 289 / 338 match, `regenerate_all_docs.py --check` exit 0, pytest 1016 passed, ruff/mypy/static_preflight clean.

### What's new
- (none) — this is an upstream security-release metadata sync plus description corrections; no tool, parameter or capability was added.

### Breaking changes
- **Backup download now needs `backup:create`** — an API token scoped only `backup:read` (or the Operator role) receives upstream 403 on `npg_download_backup` and its route is filtered out by `NPG_TOOL_SCOPE_FILTER` for such tokens.
- **`npg_get_certificate_download` needs `certificate:write` for private key material** — `file_type=key` and `file_type=all` (the default when `file_type` is omitted) return upstream 403 on a `certificate:read`-only token; `cert` / `fullchain` / `chain` stay readable with `certificate:read`.

## [1.27.0] - 2026-12-26

### What changed
- **Upstream NPG v2.79.0 sync** — `swagger.yaml` re-fetched to 2.79.0 (342 operations), `npg_mcp/permission_map.py` regenerated for the 6 new routes, and `tool-schemas.yaml` + both READMEs regenerated in the same commit. Tool count 332 → 338, tier counts read 159 / standard 289 / full 338 (`.env.example`, both READMEs and the tests updated together).
- **`npg_create_proxy_host` and `npg_clone_proxy_host` gained `auto_https`** — the upstream "get HTTPS by itself" instruction (`AutoHTTPS`, not a stored field). Because upstream 400s when it is combined with an explicit certificate, the create tool drops its hardcoded `ssl_enabled=True` default from the body when `auto_https=true` and rejects `ssl_cert_id` client-side; the clone tool rejects `certificate_id` / `cert_provider` alongside it. HTTPS state is then polled from the host (`https.state` active|waiting|failed).
- **`npg_test_waf_pattern` / `npg_test_waf_all_patterns` are no longer target_url-only** — `target_url` is now optional and `host_header` was added; `host_header` alone fires the payload at NPG's own nginx (over HTTPS when it has a cert for that name), and a call with both empty is rejected locally (upstream 400). 2.79.0 also changed the result semantics: `blocked` is true only for 403/406/429, and a transport failure now reports `status_code: 0`, `blocked: false` with `error` + `code` (`no_answer` | `refuses_anyway`) instead of "blocked"; `test-all` results are sorted by `attack_type` and the sweep stops after the first no-answer.
- **`npg_test_dns_provider` now has TWO shapes** (upstream `oneOf`) — `provider_id` alone sends `{"id": ...}` and tests a STORED provider's saved credentials; the create-payload shape (name + provider_type + credentials) still tests unsaved credentials, and combining `provider_id` with those fields is rejected client-side.
- **Descriptions-only behavior notes for 2.79.0** — `npg_update_proxy_host_challenge` documents that `page_title` / `page_message` are now rendered on the CAPTCHA page; `npg_create_notification_channel` / `npg_update_notification_channel` list the new `host.down` / `host.recovered` events; `npg_create_redirect_host` documents the 409 when another proxy or redirect host already answers to one of the domains (case-insensitive); `npg_upload_restore_backup` documents the 2 GB panel limit and HTTP 206 = partial restore. No signature changed.
- **Verified on the isolated test stack** — HEAD `9d52444` was built to a local image (`local/npg-mcp:9d52444`, main.py sha256 byte-identical) and exercised via live MCP calls: all 6 new tools, the 3 signature-changed tools and a regression sample, including a disposable host create → update → sync → delete cycle. Local gates: 338 tools, 0 duplicates, tier counts 159 / 289 / 338 match, `regenerate_all_docs.py --check` exit 0 (longest description 460 chars), pytest 1016 passed, static_preflight clean.

### What's new
- `npg_precheck_proxy_host` — preview what creating a web host with these names and this backend would meet (changes nothing): `names[].taken_by`, `https.method` (existing|web|dns|self_signed|none), `backend.answers`.
- `npg_get_proxy_host_monitor` / `npg_update_proxy_host_monitor` — read and toggle per-host backend outage watching (`alerts` is required upstream; web hosts are watched by default, TCP/UDP hosts are not).
- `npg_get_dashboard_attention` — one call for what needs attention now: `down_hosts[]`, certificates expiring within 14 days or with a failed renewal, blocks, `backup_failed`, `monitoring`.
- `npg_check_block` — ask why an address is blocked at a host, judged from its rendered nginx config plus blocks from the last 24 h (`checks[]` + `recent[]`); needs `host` and/or `ip`.
- `npg_enable_proxy_host_https` — turn HTTPS on for an existing web host, or retry after a certificate failed (`auto_https` for an existing host); `dns_provider_id` switches to DNS-01.

### Breaking changes
- **`npg_test_waf_pattern` parameter order changed** — `attack_type` is now the first positional parameter and `target_url` is optional (callers passing positionals in the old `target_url, attack_type` order must switch to keyword arguments). `npg_test_waf_all_patterns` accepts `target_url` optionally instead of requiring it.
- **The surfaced tool set grew 332 → 338** and the tier counts moved to read 159 / standard 289 / full 338; all 6 new tools follow the existing naming conventions, so `npg_check_block` and `npg_get_dashboard_attention` / `npg_get_proxy_host_monitor` are in the `read` tier.

## [1.26.2] - 2026-12-25

### What changed
- **Vendored `swagger.yaml` re-synced through upstream NPG v2.75.3 → v2.76.0** — three single-line `info.version` updates (`2.75.2` → `2.75.3` → `2.75.4` → `2.76.0`). The upstream diffs touch no route, request model or schema and all 336 swagger operations are unchanged, so no MCP tool, parameter or `permission_map.py` entry needed updating.
- **Four tool descriptions corrected to match upstream NPG 2.76.0 behavior** (descriptions only — no signature change): `npg_update_proxy_host_upstream` now documents the upstream server fields `max_fails` / `fail_timeout` / `is_down` and states that `health_check_*` is stored-only (no nginx directive, no prober — inert since 2.76.0); `npg_get_upstream_health` says it reports the stored insert defaults, not a live check; `npg_test_acme` returns `ok|pending` (upstream dropped `disabled` in 2.76.0); `npg_update_filter_subscription` spells out the 5-field cron format (Sunday 0) that upstream 2.76.0 validates with a 400. `tool-schemas.yaml` was regenerated in the same commit; all descriptions stay within DESC_LEN.
- **`docker-compose.yml` and both README compose snippets re-pinned to the v1.26.1 release digest** (`ghcr.io/four2mis/npg-mcp:1.26.1@sha256:6b72ef9e…`) — the v1.26.1 pin commit landed after that release's tag commit, so the three pins now agree.
- **New `COMPOSE PIN` gate in the `publish.yml` validate job** — the workflow now fails when `README.md` / `README.ko.md`'s compose snippet pins a different tag+digest than `docker-compose.yml`, or when the snippet's release-digest comment names a different version, so the README copies can no longer silently lag behind the pinned compose file.
- **Verified on the isolated test stack** — HEAD was built to a local image and exercised via live MCP calls: the four updated descriptions are served with the 2.76.0 wording and their tools behave accordingly (`npg_update_proxy_host_upstream` accepts and renders `max_fails`/`fail_timeout`/`is_backup`/`is_down` while `health_check_*` emits no nginx directive; `npg_get_upstream_health` reports stored-only health; `npg_test_acme` returns `status: pending`; `npg_update_filter_subscription` is reachable), plus a 16-tool regression sample, all `success: true`. Local gates: 332 tools, 0 duplicates, tier counts read 156 / standard 283 / full 332, `regenerate_all_docs.py --check` exit 0, pytest 995 passed, ruff and mypy clean.

### What's new
- (none) — this release is an upstream spec-version sync plus description and release-metadata accuracy fixes; no tool, parameter or capability was added.

### Breaking changes
- (none) — the surfaced tool set (332 tools), parameter signatures, defaults and tier counts (read 156 / standard 283 / full 332) are unchanged.

## [1.26.1] - 2026-12-20

### What changed
- **Vendored `swagger.yaml` re-synced to upstream NPG v2.75.2** — single-line `info.version` bump (`2.75.1` → `2.75.2`); the upstream v2.75.1 → v2.75.2 diff touches no route, request model or schema, and all 336 swagger operations are unchanged, so no MCP tool, parameter or `permission_map.py` entry needed updating.
- **Verified on the isolated test stack** — HEAD `86a3e39` was built to a local image (`local/npg-mcp:86a3e39`) and exercised via live MCP calls: `npg_get_health`, `npg_get_server_info`, settings/status/dashboard/certificate/user/role/group reads, plus a full `npg_create_proxy_host` → `npg_get_proxy_host` → `npg_get_proxy_host_full` (11 sections) → `npg_get_proxy_host_diagnosis` → `npg_update_proxy_host` (`forward_port` 8090) → `npg_sync_proxy_hosts` → `npg_delete_proxy_host` → 404 cycle. Local gates: 332 tools, 0 duplicates, tier counts read 156 / standard 283 / full 332, `regenerate_all_docs.py --check` exit 0 (longest description 460 chars), pytest 995 passed, ruff and mypy clean.
- **`docker-compose.yml` image pin carried the v1.26.0 release digest** (`ghcr.io/four2mis/npg-mcp:1.26.0@sha256:3089002f…`) — release plumbing landed after the v1.26.0 tag commit; this release refreshes the pin to the v1.26.1 digest in its own follow-up commit.

### What's new
- (none) — this release is an upstream spec-version sync only; no tool, parameter or capability was added.

### Breaking changes
- (none) — the surfaced tool set (332 tools), parameter signatures, defaults and tier counts (read 156 / standard 283 / full 332) are unchanged.

## [1.26.0] - 2026-12-19

### What changed
- **HTTP transport now fails closed when `MCP_API_TOKEN` is empty.** The server refuses to start (`SystemExit`) with an empty token, `_bearer_auth_middleware` raises instead of returning the app unwrapped, and `docker-compose.yml` enforces the token through `${MCP_API_TOKEN:?…}`. Previously `.env.example` documented an "open mode" in which an empty token removed bearer auth entirely, leaving the 332 admin tools reachable on the published `0.0.0.0:8081` endpoint (security audit 2026-12-19, findings 1–2).
- **`/health` now answers anonymous callers with a minimal body** — `{"status":"ok"}` or 503 `{"status":"error"}`, with no tool count, NPG-reachability or error detail; the detailed payload is returned only when the request carries `MCP_API_TOKEN` as a bearer token. The NPG probe is offloaded off the event loop (`asyncio.to_thread`), single-flighted and cached for 5 s so repeated anonymous health checks cannot stall the loop or amplify probe traffic (findings 5, 8).
- **Access-log middleware caps its request-body tee at 64 KiB** — the full body is still forwarded to the app; only the logging buffer stops at the cap (was: every chunk appended unbounded) (finding 6).
- **Log-injection fix** — JSON-RPC method and tool names are sanitized (control characters collapsed to spaces, 120-char cap) before they are written to the access-log line (finding 11).
- **Dot-segment identifiers rejected** — `_validate_id` now rejects `.`/`..` (also as `../users`-style path segments) and `NPGClient._request_with_retry` refuses `.`/`..` path segments before `urljoin` can normalize them into a sibling API path (finding 12).
- **`NPG_BASE_URL` defaults to `https://`**; a plain-`http://` base URL while `NPG_API_TOKEN` is set is refused unless `NPG_ALLOW_INSECURE_HTTP=1` is set (a warning is logged). `.env.example` carries that explicit opt-in for the private compose `npg-network` (finding 7).
- **`NPG_TOOL_SCOPE_FILTER` now fails closed** — when the boot-time token introspection cannot establish the grant (both endpoints failing, no/ambiguous prefix match, empty/unusable permissions, unset token) the server raises `RuntimeError` and refuses to start instead of serving the unfiltered tier manifest; `NPG_TOOL_SCOPE_FILTER_FAIL_OPEN=1` keeps the previous fail-open behaviour as an explicit opt-in (finding 9).
- **Supply chain pinned** — `Dockerfile` uses a digest-pinned `python:3.11-slim` base and installs only the hash-verified `requirements.lock` (uv-compiled, `pip --require-hashes`, `--no-build-isolation`; no unpinned PyPI resolution at image build); `docker-compose.yml` deploys an immutable `<version>@sha256:<digest>` image instead of `:latest`; `publish.yml` pins all four third-party Actions to full commit SHAs and scopes `permissions` per job (validate: `contents: read` + `persist-credentials: false`; publish: `contents`/`packages`: write) (findings 3, 4, 10).
- **Docs, schemas and tests** — `.env.example` and both READMEs document the new env vars (`NPG_ALLOW_INSECURE_HTTP`, `NPG_TOOL_SCOPE_FILTER_FAIL_OPEN`) and the fail-closed behaviour; the compose snippet in both READMEs matches the new pinned compose file. Tests grew 960 → 995 (new health-cache/log-sanitize/tee-cap/id/client/fail-closed cases). ruff, mypy, `regenerate_all_docs.py --check` and the env-drift checks are clean; Docker build verified and smoke-tested (no-token startup refused, 401 without bearer, minimal `/health`).

### What's new
- (none) — no new MCP tool, parameter or upstream sync in this release; it is the security-audit remediation release for the 12 confirmed findings of the 2026-12-19 `hermes-security` scan.

### Breaking changes
- **HTTP transport requires `MCP_API_TOKEN`** — an empty token now refuses startup; there is no built-in open mode. Set a token in `.env` (e.g. `openssl rand -hex 32`) and send `Authorization: Bearer <token>` from every client.
- **Cleartext `http://` `NPG_BASE_URL` with a token is refused unless `NPG_ALLOW_INSECURE_HTTP=1`** — set the opt-in for the private compose `npg-network`, or serve the NPG API over `https://`; the default base URL is now `https://npg-api:8080`.
- **`/health` for anonymous callers is now minimal** (`{"status":"ok"}` / 503 `{"status":"error"}`) — scripts that read `tools`, `npg_reachable` or `error` from `/health` must send the bearer token.
- **`NPG_TOOL_SCOPE_FILTER` fails closed** — with the filter enabled and introspection unable to establish the token grant the server refuses to start instead of serving the unfiltered manifest; set `NPG_TOOL_SCOPE_FILTER_FAIL_OPEN=1` to restore the old behaviour.
- **Identifier parameters reject `.`/`..` dot-segment values** — these previously reached the API path and could shift the request to a sibling endpoint; they now fail local validation.

## [1.25.1] - 2026-12-18

### What changed
- **Synced the permission map with upstream NPG v2.75.1 (#434).** `DELETE /proxy-hosts/{id}/geo` and `DELETE /proxy-hosts/{id}/challenge` now require `proxy:write` only: upstream 2.75.0 mapped both routes to `proxy:write` in the permission middleware while `routes.go` still wrapped them in `proxy:delete`, so a `proxy:write`-only API token got 403 `{"required":"proxy:delete"}`. The v2.75.1 handler fix removes that contradiction, so the two `MANUAL_OVERRIDES` in `scripts/derive_tool_permissions.py` recording `("proxy:write", "proxy:delete")` were dropped and `npg_mcp/permission_map.py` was regenerated against the v2.75.1 registry — both entries now carry `proxy:write` alone.
- **`npg_delete_proxy_host_geo` and `npg_delete_proxy_host_challenge` descriptions updated in the same commit:** the stale "an API token still needs proxy:delete as well (upstream bug, filed)" wording is replaced with "Needs proxy:write only — NPG 2.75.1 fixed #434, so a proxy:write-only API token is enough (2.75.0 erroneously also demanded proxy:delete)". No signature changed; the publish workflow's signature⇒description gate stays green.
- **`swagger.yaml` re-synced to upstream NPG 2.75.1** (one-line `info.version` bump only — no path or schema change) and `tool-schemas.yaml` regenerated — `regenerate_all_docs.py --check` exits 0 (332 tools, DESC_LEN longest 460).
- **Verified on the test stack (NPG 2.75.1):** with `NPG_TOOL_SCOPE_FILTER=1` and a `proxy:write`-only token, both delete tools are exposed (40 tools) and succeed — `success: true`, geo re-GET reverts to `enabled:false, countries:[]`, challenge re-GET to `enabled:false`; the `proxy:delete` and `proxy:read` control tools are hidden. Full-token probe: 332 tools, both deletes succeed, 6-tool regression sample green; ruff/mypy clean, pytest 960 passed, tier counts unchanged at read 156 / standard 283 / full 332.

### What's new
- (none) — this release is an upstream permission-scope sync plus description and spec regeneration; no tool, parameter or capability was added.

### Breaking changes
- (none) — the surfaced tool set, parameter signatures, defaults and tier counts (read 156 / standard 283 / full 332) are unchanged. Callers using a `proxy:write`-only API token can now call `npg_delete_proxy_host_geo` and `npg_delete_proxy_host_challenge` without also holding `proxy:delete`; tokens carrying both still work.

## [1.25.0] - 2026-12-16

### What changed
- **Per-host WAF rule exclusions can now be scoped instead of host-wide.** `npg_disable_waf_rule` accepts `scope_type` (`host`|`uri`|`param`) + `scope_value` and stores `reason`/`rule_category`/`rule_description` on the exclusion — sent as the POST **body** (omitting the scope sends no body at all, byte-identical to the previous host-wide call). `npg_enable_waf_rule` takes the same `scope_type`/`scope_value` as **DELETE query params**, so it removes ONLY that one exclusion; omitting them still removes every exclusion of the rule. Several scopes coexist for one (host, rule) and `npg_get_waf_host_config` lists them under `exclusions[]` with `scope_type`/`scope_value`/`reason`; a duplicate `(host, rule, scope_type, scope_value)` answers upstream 409, which the tool forwards. Bad combinations (unknown `scope_type`, `scope_value` without a type, a value on the `host` scope, a missing value for `uri`/`param`, a `uri` value not starting with `/`) are rejected client-side in the standard `{"success": false, "error", "hint"}` envelope before any HTTP call.
- **Exploit-rule exclusions gained URI scoping.** `npg_exclude_exploit_rule_from_host` and `npg_global_exclude_exploit_rule` accept `uri_pattern` (a URI regex) + `reason` in the POST body, and `npg_remove_exploit_rule_exclusion_from_host` / `npg_remove_exploit_rule_global_exclusion` take `uri_pattern` as a DELETE query param to remove ONLY that scoped exclusion (omit ⇒ the rule-wide one). Blank/whitespace `uri_pattern` is normalized to absent (= rule-wide), and the regex is deliberately NOT pre-compiled: upstream validates it (≤512 chars, no `$`/`"`/control chars, must compile) and its 400 detail is forwarded verbatim. `uri_pattern` is valid only on `query_string`/`request_uri` rules — any other `pattern_type` answers upstream 400 (`uri_pattern is only supported for query_string and request_uri rules`), also forwarded. `npg_list_exploit_rules` shows the global rows per scope under `global_exclusions`, `npg_get_exploit_rules_for_host` a representative `exclusion`.
- **`npg_get_certificate_download` can return a single PEM instead of the ZIP.** New `file_type=cert|key|chain|fullchain|all` maps to `?type=` on `GET /certificates/{id}/download`: the four single-material values return one PEM decoded as plain text (`application/x-pem-file`, no `encoding` key); `all` or omitted returns the ZIP as base64 (`content_type: application/zip`). `chain` needs an issuer cert and the upstream 400 `Chain certificate not available` surfaces as the standard error envelope; invalid values fail pydantic validation with the accepted list.
- **`npg_check_update` gained `force`.** `force=true` sends `?force=true` (string enum) to bypass the cached update check; the tool never sends `force=false`. Upstream throttles forced re-checks, so a tight loop can still return the cached answer — the description says so.
- **Read tier admits three more pure-GET tools.** `_READ_TIER_ALLOWLIST` now carries five entries: the existing `npg_bulk_get_proxy_host_full` and `npg_bulk_export_proxy_hosts` plus `npg_export_proxy_host` (single-host export bundle), `npg_match_filter_subscriptions` (which subscription blocked a client) and `npg_system_self_check` (one-shot diagnostic — GET only, never reloads nginx). Read tier 153 → 156; standard 283 and full 332 are unchanged. Each entry is still proved `{"get"}`-only by an AST test, and `.env.example`, both READMEs, `tool-schemas.yaml`, the tier-count tests and the allowlist test were updated together.
- **All six retouched tools' `description=` were rewritten in the same commit as their signature change** (scoped `scope_type`/`scope_value`, `uri_pattern`/`reason`, `file_type`, `force`), so the publish workflow's signature⇒description gate stays green; `tool-schemas.yaml` was regenerated and `regenerate_all_docs.py --check` exits 0 (DESC_LEN longest 460).
- `.gitignore` now ignores the pipeline's `.kanban-svrforum-drafts/` directory.

### What's new
- **Scoped WAF rule exclusions** — `npg_disable_waf_rule(scope_type="host"|"uri"|"param", scope_value=…, reason=…, rule_category=…, rule_description=…)` and the scoped-removal form `npg_enable_waf_rule(scope_type=…, scope_value=…)`.
- **URI-scoped exploit-rule exclusions** — `npg_exclude_exploit_rule_from_host`, `npg_global_exclude_exploit_rule`, `npg_remove_exploit_rule_exclusion_from_host` and `npg_remove_exploit_rule_global_exclusion` all take `uri_pattern` (plus `reason` on the exclude side).
- **`npg_get_certificate_download(file_type=…)`** — `cert` / `key` / `chain` / `fullchain` as plain PEM text, `all` (or omitted) as a base64 ZIP.
- **`npg_check_update(force=true)`** — forced (throttled) re-check of the update status.
- **Read tier exposes three more tools:** `npg_export_proxy_host`, `npg_match_filter_subscriptions`, `npg_system_self_check` — served surface unchanged at 332 tools: read 156 / standard 283 / full 332 (was read 153).

### Breaking changes
- (none) — no tool or parameter was removed, renamed or re-typed, no default, auth path or configuration requirement changed, and every new parameter is optional with the omitted case producing the same request as before.

## [1.24.0] - 2026-12-13

### What changed
- **`npg_get_log_stats` no longer rejects `proxy_host_id`, `rule_id`, `severity`, `upstream_addr` and `upstream_status` — it forwards them.** NPG 2.75.0 applies all five on `GET /logs/stats` (#429); up to 2.74.2 the endpoint answered with the *unfiltered* total while the same filter narrowed `GET /logs`, which is why the tool declared them only to refuse them. Probed on 2.75.0 with seeded access rows: baseline 5 → `severity=crit` 2 (matching `npg_get_logs` 2), `rule_id` 2, `upstream_status` 2, `upstream_addr` 1, `proxy_host_id` 2. The `_STATS_IGNORED_FILTERS` frozenset and the rejection block are gone; both log tools still share `_log_filter_params()`, so filter parity stays structural.
- **`npg_get_log_stats`' description was rewritten** with both semantics changes: it now lists the full shared filter set (naming the five formerly-rejected ones and "honoured here since NPG 2.75.0") and states that `log_type=access` stats leave out the internal requests the list hides (`/health`, `/nginx_status`, `/.well-known/*`, empty/localhost host). The CI description gate reads `main.py` directly, so the rewrite rides in the same commit as the behaviour change.
- **`npg_mcp/permission_map.py` regenerated against NPG v2.75.0** — 5 lines of drift, exactly as expected: `DELETE /proxy-hosts/*/geo` and `*/challenge` moved `proxy:delete`→`proxy:write` upstream, and the new `GET /settings/global-defaults/usage` maps to `waf:read`. Because the re-scope is contradicted by the handler (`routes.go` still wraps both DELETE routes in `RequireAPIPermission(proxyDelete)`: a `proxy:write`-only token gets 403 `{"required":"proxy:delete"}`), `scripts/derive_tool_permissions.py` records `MANUAL_OVERRIDES["npg_delete_proxy_host_geo"] = ("proxy:write", "proxy:delete")` and the same for `_challenge`, each with a reason pointing at `.kanban-upstream-issues/upstream-issue-geo-challenge-delete-scope.md`. `--check` is green with the overrides in place.
- **Description-only corrections for NPG 2.75.0 behaviour that changed under unchanged signatures:** `npg_get_log_settings` (`retention_days` is stored-but-unused; the cut-off is `cleanup_retention_days` = Maintenance `access_log_retention_days`), `npg_update_log_settings` (same warning + pointer to `npg_update_system_settings(access_log_retention_days=…)`), `npg_cleanup_logs` (deletes access+WAF+error from one table through the daily job's own function, returns `{deleted, retention_days, message}`, `<1` deletes nothing), `npg_update_global_waf` (dropped the stale "takes effect after a proxy container restart" claim — inheriting hosts' `modsec/host_*.conf` is regenerated and nginx reloads on save), `npg_delete_proxy_host_geo` / `npg_delete_proxy_host_challenge` (both now note the `proxy:write` re-scope *and* the token still needing `proxy:delete`), and `npg_update_proxy_host_fail2ban` (`ban_time` negative → 400, omit → keep stored (3600 on first write), 0 → permanent).
- **`swagger.yaml` re-synced to upstream NPG 2.75.0** (2.74.0 → 2.75.0: 243 paths / 336 operations), picking up `GET /settings/global-defaults/usage` and the new `search` query params on the banned-IP and redirect-host lists — the vendored spec had been left a release behind the code. **Both READMEs' tier counts were also corrected to read 153 / standard 283 / full 332**; `regenerate_all_docs.py --check` does not validate the Toolset Levels table or the env-var row, so those numbers can be stale while docs check passes — only `npg-kanban-pipeline.py --check-env` catches that drift. Docs/spec only: no tool, parameter or behaviour change.

### What's new
- **`npg_get_global_defaults_usage`** — `GET /api/v1/settings/global-defaults/usage`: per-global-default host counts. Returns `total_hosts` plus `inherit`/`override`/`disable` for `waf`, `geo`, `bot_filter`, `rate_limit`, `cloud_providers` and `security_headers`; each feature's three numbers add up to `total_hosts`, every host counts whatever its type or enabled state, and fail2ban is excluded (a host without its own jail does not follow the global one). Read tier by name (`npg_get_*`), permission `waf:read`.
- **`npg_list_banned_ips(search=…)`** — server-side search over the address/CIDR: ≤45 chars, only `0-9 A-F a-f . : /`, case-insensitive substring, combines with the other filters, `total`/`total_pages` describe the searched list, anything else 400. Verified 3 → 2 → 1 → 0 with an invalid-char 400.
- **`npg_list_redirect_hosts(search=…)`** — ≤255 chars; matches source domains *and* the target as the list shows it (`scheme://domain/path`, `auto` shown as `https`); `%`, `_`, `\` are literal; control chars/oversize 400. Verified 2 → 1 → 0 on both a source and a target substring.
- **`npg_get_notification_deliveries(page=…, per_page=…)`** — one page, newest first, as `{data,total,page,per_page,total_pages}`. Defaults page 1 / per_page 50, `per_page` clamps to 100, `page>1000000` 400; without paging you still get the 50 most recent rows. Verified: `per_page=1` → page 1 of 2, `page=2` → the older row, `per_page=999` → 100, `page=2000000` → 400.
- **Served surface is now 332 tools: read 153 / standard 283 / full 332** (was 331 / 152 / 282). `.env.example`, both READMEs, `tool-schemas.yaml` and the count assertions in `tests/test_health.py`, `tests/test_result_cap.py`, `tests/test_toolsets.py` were updated together; `permission_map.py` carries the new tool's `waf:read` entry.

### Breaking changes
- **`npg_get_log_stats(proxy_host_id=…)` no longer returns an error — it returns a filtered count.** Callers that had worked around the 2.74.2 rejection by switching to `host`/`hosts` or counting `npg_get_logs` rows get a narrower, correct number now; the same applies to `rule_id`, `severity`, `upstream_addr` and `upstream_status`.
- No tool or parameter was removed or renamed; no default, auth path or configuration requirement changed.

## [1.23.1] - 2026-12-10

### What changed
- `npg_get_log_stats`: its `description=` now documents the `log_type` parameter and its full enum (`access|error|modsec|stream`), which the signature has always accepted but the description omitted — an agent could discover the filter on `npg_get_logs` but not on the count tool.
- Trimmed the now-redundant "Unknown enums rejected." clause so the description stays within the 460-char DESC_LEN cap (460 exactly); `tool-schemas.yaml` regenerated. No signature, tool-count (331) or tier-count (152/282/331) change.

### What's new
- (none)

### Breaking changes
- (none)

## [1.23.0] - 2026-12-08

### What changed
- **`npg_get_log_stats` now exposes (almost) the whole `GET /logs` filter set.** The count tool declared 9 parameters while `npg_get_logs` declared 30+, so the only trustworthy count in the suite — `npg_get_logs.total` saturates near ~200 and can under-report by orders of magnitude — could not answer most questions ("how many 5xx from this host in the last hour, excluding `/health`"). The tool now declares 36 parameters and both log tools build their query string from one shared module-level `_log_filter_params()` builder, so parity with `/logs` is structural instead of two hand-maintained lists that drift. Every `_validate_*` guard lives in that builder, so the stats tool inherited the previous release's local validation by construction, and `npg_get_logs`' query string stays byte-identical (key order preserved).
- **Five filters are declared only to be REJECTED, never forwarded.** An unscoped stats-vs-rows matrix over all 31 filters on NPG 2.74.2 showed `GET /logs/stats` ignores `proxy_host_id`, `rule_id`, `severity`, `upstream_addr` and `upstream_status` and answers with the *unfiltered* total (stats returned 12 of 12 rows where `/logs` returned 0/1/0/0). They stay in the signature because FastMCP silently drops an unknown tool argument — deleting them would make a caller's filter disappear and still return `success: true` with an unfiltered count — and instead raise the standard `{"success": false, "error", "hint"}` envelope pointing at `host`/`hosts` (a proxy host's domain names) and `npg_get_logs` row counting. Every other `/logs` filter is honoured by both endpoints.
- **Log-filter enumeration values are now validated client-side, before any HTTP call.** The NPG API *drops* an unrecognised `log_type`, `severity`, `block_reason`, `sort_by`, `sort_order` or HTTP method instead of rejecting it — its own swagger says the response is then "less filtered than requested" — so a typo was indistinguishable from a working filter (`log_type=<typo>` returned *more* rows than `log_type=access`). `npg_get_logs` and `npg_get_log_stats` now reject out-of-enum values with a message naming every accepted value; blank strings still mean "not set", so omitted parameters produce a byte-identical request. Status filters are range-checked 100–599 (upstream silently ignores `status_code <= 0`).
- **`npg_get_log_stats`' description was rewritten with the signature** (447 chars, under the 460 `DESC_LEN` cap), stating that `proxy_host_id`/`rule_id`/`severity`/`upstream_*` are rejected here rather than honoured. The CI description-vs-signature gate reads `main.py` directly, so the description change rides in the same commit as the signature change.
- **`/logs/stats` freshness is now documented as a harness rule**: the endpoint reads a materialised aggregate that lags raw `/logs` rows by roughly 10–60 s after inserts (measured: stats 24 vs `/logs` 30 immediately after seeding, converged ~10 s later). A "missing" row right after a request is that lag, not a filter defect — verification polls until `total_logs` equals the `/logs` row count before asserting.

### What's new
- **`npg_bulk_probe_upstreams`** — fleet-wide upstream reachability in one call: `POST /api/v1/test/proxy-host/{id}` fanned out over up to 50 hosts with a bounded 6-concurrent-dial cap (each dial is a 5 s-ceiling HEAD with TLS verification off). `status: ok|error` is returned as DATA, not as an envelope failure — an unreachable backend is a successful probe; only transport/404 failures land in `hosts_failed`, and `dead[]` collects the hosts that answered `status: error`. Ids are deduped on the URL-encoded form in first-seen order, one bad host never aborts the batch, and stream hosts (no `status_code`) pass through untouched. Single-host form remains `npg_probe_upstream`.
- **Served surface is now 331 tools: read 152 / standard 282 / full 331** (was 330 / 281 / 330). The new tool issues a POST probe, so it is exposed at `standard` and `full` only; the `read` tier is unchanged. `tool-schemas.yaml`, both READMEs and the `.env.example` tier-count block were regenerated in the same commits, and the new tool carries a `proxy:read` permission entry in `permission_map.py`.
- **`npg_get_log_stats` gained 27 parameters** (9 → 36 declared), covering `hosts`, `client_ips`, `uris`, `user_agents`, `status_classes`/`status_codes`, `exclude_*` families, `geo_country_code`, `block_reason`, `bot_category`, `exploit_rule`, size/`request_time` bounds and `search`.

### Breaking changes
- **`npg_get_log_stats(proxy_host_id=...)` now returns an error instead of a silently unfiltered count.** The parameter was always a lie — the API ignored it and returned the unfiltered total — so a caller that trusted that number was already being misled. Use `host`/`hosts` (the host's domain names) or count rows with `npg_get_logs`.
- No tool or parameter was removed or renamed, and no default, auth path or configuration requirement changed.

## [1.22.2] - 2026-12-08

### What changed
- **`initialize` → `serverInfo.version` now reports the npg-mcp build, not the MCP SDK's version.** FastMCP (mcp 1.29/1.30) accepts no `version=` parameter and never forwards one to the low-level MCP server, so the SDK fell back to `pkg_version("mcp")` — every client that completed the transport handshake saw `1.30.0` (the SDK) while talking to a `1.22.1` wrapper, and no MCP-layer field named the wrapper build at all (`npg_get_server_info` reports the *NPG* version). Found by the 2026-12-08 full 330-tool sweep and reproduced live: `initialize` → `{'name': 'npg-mcp', 'version': '1.30.0'}` against an image whose `pip show npg-mcp` said `1.22.1`.
- **`main.py` brands the low-level server from the installed distribution** — a new `_package_version()` helper reads `importlib.metadata.version("npg-mcp")` and is assigned to `mcp._mcp_server.version` right after the `FastMCP(...)` construction, so the version's single source of truth stays `pyproject.toml`. The helper degrades to `"unknown"` for a bare source checkout with no installed metadata instead of raising at import time, so an editable/uninstalled run still starts.
- **`npg_get_logs` description now names its two closed enumerations.** `log_type` was described only as `log_type` and `sort_order` was not mentioned at all, so an agent had to guess the legal values — the description now states `log_type=access|error|modsec|stream` and `sort_order=asc|desc`, which are the `Literal` values the signature already enforced. The rewrite also trims the `block_reason` list to `cloud_provider_*` and `limit<=200`, keeping the description at 455 chars (under the 460 `DESC_LEN` cap) instead of overrunning it.
- **`tests/test_server_info.py` pins the identity contract** (new `TestServerIdentity`, 3 cases): `serverInfo.server_version` equals the installed `npg-mcp` distribution version, is provably not the `mcp` SDK version (asserted only when the two differ), and `_package_version()` returns `"unknown"` when the distribution metadata is missing.
- **Verification was HEAD-pinned, never prod.** Live MCP checks ran against a local image built from the verified commit (`local/npg-mcp:d3e5963@sha256:40d0c08abef91f8a5283997fcd1ef34b939b80774564e21cbf38d7ec9ff4c035`) fronting the disposable test NPG stack: `initialize` over HTTP now returns `{"name": "npg-mcp", "version": "1.22.1"}`, which cannot be the SDK fallback because that image's `mcp` package is 1.30.0. The `npg_get_logs` behaviour was re-exercised with fresh data — all four `log_type` values returned only their own rows (`access` 418, `error` warn, `modsec` rule 941100, `stream`), `sort_order` flipped oldest/newest on the same pair, `as_of`+`offset` paging and `next_cursor` paging both returned the expected pages, and edge cases (bogus enum rejected before invocation, empty string treated as absent, 300-char search, 2020 window, quote/`&`/`=` in a host name) all behaved as documented — 17/17 checks, 0 failures, fixtures cleaned up.

### What's new
- Nothing new in the served surface: **330 tools, read 152 / standard 281 / full 330** — unchanged, so `.env.example` tier counts did not move. No tool was added, removed, renamed, retyped or moved between tiers; the release adds an implementation helper (`_package_version`) and one new test class.

### Breaking changes
- (none) — no tool, parameter, default, auth path or configuration requirement changed, and every response body is byte-identical to 1.22.1. The only observable difference is that `serverInfo.version` now carries the wrapper's own version instead of the MCP SDK's, which is a correction of wrong metadata rather than a contract change.

## [1.22.1] - 2026-12-07

### What changed
- **Descriptions synced to NPG v2.74.2 — descriptions and generated docs only, no signature and no tool-surface change.** The upstream release changed no routes and no request models (`swagger.yaml` differs only in `info.version`, 335 → 335 operations; `routes.go` identical), so nothing in the wrapper needed a code change, but two upstream behaviour changes made shipped descriptions wrong.
- **`npg_clone_proxy_host` now documents what a clone copies and when it is refused.** Upstream v2.74.2 copies the source host's protection (global-WAF inheritance, its own fail2ban jail, the geo / security-header / bot-filter opt-out flags and the ForwardAuth sign-in) and **refuses** a clone of an Authelia/Authentik host when no certificate is chosen. Proven live on the test stack: clone without a cert → `{"success": false, "error": "NPG API returned HTTP 409: conflict: the source host signs in through authelia, which needs SSL; choose a certificate for the clone"}`; the same call with `certificate_id` → `201`, with `auth_provider_id` and `waf_use_global` copied and the clone's fail2ban reading back the source's `enabled=true / ban_time=0 / use_global=false / fail_codes=401,403,429` instead of the global defaults. The description (rewritten to 458 chars, under the 460 `DESC_LEN` cap) states all of it, so an agent can pre-empt the 409 instead of reading the generic "resource may already exist" hint.
- **Maintenance-page fallback order documented.** Upstream now serves a host in maintenance `its own page → the shared page → the custom 503 error page → the built-in page` (verified in the rendered config on the test stack: `try_files /maintenance/<id>.html /maintenance/_shared.html /error_pages/503.html /maintenance/_builtin.html =503;`). `npg_get_maintenance_page`, `npg_set_maintenance_page`, `npg_reset_maintenance_page`, `npg_set_error_page` and `npg_get_error_pages` were corrected — previously they implied the shared page (or, after a reset, the built-in page) was the only fallback.
- `tool-schemas.yaml`, `README.md` and `README.ko.md` regenerated with `regenerate_all_docs.py --write`; `--check` exits 0 (prose rules and `DESC_LEN` pass, longest description 460 chars).
- Upstream changes deliberately **not** mirrored: the fail2ban / `waf_auto_ban_duration` before→after audit details (payload-only, no MCP tool enumerates those keys) and the maintenance 503 fallback implementation itself.

### What's new
- Nothing new in the served surface: **330 tools, read 152 / standard 281 / full 330** — unchanged, so `.env.example` tier counts did not move.

### Breaking changes
- None. Documentation-only release; every tool signature, body and response shape is byte-identical to 1.22.0.

## [1.22.0] - 2026-12-06

### What changed
- **`npg_clone_proxy_host` can now attach a certificate to the clone.** The tool previously sent exactly `{"domain_names": [...]}`, and upstream's clone request copies every setting except certificates — so cloning an HTTPS host silently produced an HTTP-only clone with no way to fix it from MCP. The upstream `CloneProxyHostRequest` already carried `certificate_id`, `cert_provider` and `dns_provider_id`; the wrapper was simply not exposing them. All three are now optional tool parameters.
- **The POST body is built additively, so a bare clone is byte-identical to the pre-release payload.** Omitted certificate params are never sent as `null` or `""` — the request stays `{"domain_names": [...]}` and nothing else, which keeps the default (SSL-disabled, by upstream design) exactly as it behaved in 1.21.0 for every existing caller.
- **`cert_provider` is gated client-side against upstream's silent misclassification.** Upstream treats *any* non-empty value other than `"selfsigned"` as Let's Encrypt, so a typo like `"letsencrypt-acme"` would quietly have minted an ACME certificate. The tool rejects anything outside `letsencrypt | selfsigned` locally with `success=false` and creates no host.
- **`certificate_id` and `dns_provider_id` go through the shared id validators** (`_validate_id` / `_id_str`) like every other id in the surface, so a malformed uuid fails as a local validation error instead of an opaque upstream 500.
- **The description was rewritten in the same commit as the signature change** (449 chars, under the 460 `DESC_LEN` cap), stating the three distinct outcomes: omit both cert params → SSL-disabled clone; `certificate_id` → SSL on plus `ssl_force_https` copied from the source; `cert_provider` → a *new* certificate minted for the clone's own domains.
- **`tests/test_clone_proxy_host_params.py` (new)** pins the contract: the exact body for a bare call, one-param-at-a-time bodies, all three together, and the enum rejection — so a future refactor cannot silently start sending nulls or flip the enum gate off.
- **Tool surface is unchanged at 330** (read 152 / standard 281 / full 330): one tool gained three optional parameters, and no tool was added, removed, renamed, retyped or moved between tiers. `tool-schemas.yaml` was regenerated for the new signature.
- Verified at commit `826bf28` against a **HEAD-pinned local image** (`local/npg-mcp:826bf28@sha256:de564a738b26db8183c663d1cac839354c76a39c95e74ac60dca992332b2d4ae`, whose in-container `main.py` sha256 equals the checkout blob `b01f8101…`) fronting the **test** NPG stack — never prod: 21/21 checks, 0 failures. Live MCP behaviour: bare clone → `ssl_enabled=false` with no certificate attached; `certificate_id` → `ssl_enabled=true`, `ssl_force_https=true` copied from the source and the id preserved; `cert_provider=selfsigned` → a **new** certificate minted (`872588d5`, `issued`, linked to the clone) and distinct from the reused one; `cert_provider=bogus` → local validation error with no host created. 12 unrelated tools were exercised with no regression, and the disposable stack was left pristine (0 hosts, 0 certificates).
- Release gates re-run on this release: `ruff` clean, `mypy` clean (8 source files), `pytest` **826 passed**, AST parse OK with **330** decorated tools and 0 duplicate names, `regenerate_all_docs.py --check` exit 0 (all prose rules and `DESC_LEN` pass, longest 460 chars), `.env.example` tier counts match `tier_allowed()` (read 152 / standard 281 / full 330).

### What's new
- `certificate_id` on `npg_clone_proxy_host` — reuse an existing certificate for the clone; the clone gets `ssl_enabled=true` and inherits `ssl_force_https` from the source host.
- `cert_provider` on `npg_clone_proxy_host` (`letsencrypt` | `selfsigned`) — mint a **new** certificate for the clone's domains, inheriting the source LE certificate's key type; validated client-side because upstream would treat any other non-empty value as Let's Encrypt.
- `dns_provider_id` on `npg_clone_proxy_host` — use DNS-01 through that provider when `cert_provider` mints a new certificate.
- Both new certificate paths are ignored on TCP/UDP stream hosts, and a certificate-issuance failure is logged upstream without failing the clone itself (the host is created, certificate-less).

### Breaking changes
- (none) — all three parameters are optional and default to `None`, and an omitted parameter is not sent at all, so a bare `npg_clone_proxy_host(host_id, domain_names)` call produces the exact same POST body and result as 1.21.0. No tool was renamed or removed, no parameter changed name, type or default, and no auth or configuration requirement changed. Note the unchanged upstream rule this release makes usable: cloning an HTTPS host still yields an SSL-disabled clone unless you pass `certificate_id` or `cert_provider`.

## [1.21.0] - 2026-12-05

### What changed
- **Synced the wrapper to the upstream NPG v2.74.0 API surface** (previously tracking v2.73.1) and refreshed the vendored `swagger.yaml` to that release. The diff is additive: two new maintenance-mode resources (a shared page plus a per-host switch) and one new field on the global fail2ban jail. Nothing was removed, renamed or retyped, and no route changed method.
- **The five new maintenance endpoints are wired as first-class tools** with their own permission-map entries and result caps, rather than as a raw pass-through: `GET/PUT/DELETE /api/v1/settings/maintenance-page` (`settings:read`/`settings:write`) and `GET/PUT /api/v1/proxy-hosts/{id}/maintenance` (`proxy:read`/`proxy:write`). The shared-page delete lands `_mutate_result` because a 204 with an empty body would otherwise be reported as a failure.
- **`npg_update_proxy_host_maintenance` sends only the fields you supply.** Both the switch and the per-host page are optional, so `_build_body` is used to omit absent keys — enabling maintenance without touching an existing custom page (or the reverse) is a real partial update, not a full replace that wipes the other field.
- **`count_binary_requests` added to the global fail2ban jail** (`npg_update_global_fail2ban` kwargs whitelist in `upstream_models.py`, plus the `npg_get_global_fail2ban` default readout). Upstream 2.74.0 lets the jail also count requests nginx could not parse as HTTP and logged with no host — a TLS handshake on `:80` — which the old field set could not express, so a caller tuning the jail against a port-scanning source saw no effect. It is a pointer bool, off by default, and documented as having no effect while `access_log_strip_query` is on. Both tool descriptions were updated in the same commit as the signature change.
- **`npg_update_proxy_host_security_headers` and `npg_update_proxy_host_upstream` now declare `proxy:read` alongside `proxy:write`** in the permission map. Both are read-modify-write tools (they GET the current config, merge the supplied fields, then PUT), so a scope-filtered deployment surfaced them to a write-only token that then failed on the internal GET. The map now matches what the tools actually do.
- **Tool surface is 330** (read 152 / standard 281 / full 330), up from 325: five tools added, two descriptions changed for the fail2ban field, and no tier membership moved for any existing tool. `.env.example`, both READMEs, `tool-schemas.yaml` and the count/tier assertions in `tests/` were regenerated in the same commits.
- Verified at commit `d24b438` against a **HEAD-pinned local image** (`local/npg-mcp:d24b438@sha256:7eec52081cab3be92348b5b4b34cff30c88bc1a2fb7a8f37df584e6ff538e861`, all five package modules sha256-identical to the running test container) fronting the **test** NPG stack at API 2.74.0 — never prod: 24/24 live MCP checks, 0 failures. The new tools were exercised for real (per-host enable/html/persistence/partial-update, shared page set/get/reset, and the local validation error path), the `count_binary_requests` round trip was run on the global jail and reverted, and every test resource was removed afterwards.
- Release gates re-run on this release: `ruff` clean, `mypy` clean, `pytest` **819 passed**, `regenerate_all_docs.py --check` exit 0 (all prose rules and `DESC_LEN` pass), `.env.example` tier counts match `tier_allowed()` (read 152 / standard 281 / full 330), no duplicate tool names, `npg_` prefix intact on 330/330.

### What's new
- `npg_get_maintenance_page`, `npg_set_maintenance_page`, `npg_reset_maintenance_page` — read, write and revert the **shared** maintenance page served by every host in maintenance that has no page of its own. nginx re-reads it per request, so setting or resetting it needs no reload; `npg_reset_maintenance_page` returns to NPG's built-in page.
- `npg_get_proxy_host_maintenance`, `npg_update_proxy_host_maintenance` — turn a single host's maintenance mode on or off and give it its own page. While enabled nginx answers every request with `503` + `Retry-After: 3600` and that page instead of the backend, while ACME HTTP-01 and the global trusted IPs/domains still pass. The update is applied immediately (config regen + reload); a TCP/UDP stream host answers `400`, and `409 nginx_reload_rejected` means the change was saved but nginx refused the regenerated config.
- `count_binary_requests` kwarg on `npg_update_global_fail2ban`, and the field is reported by `npg_get_global_fail2ban` — make the global jail count binary no-host lines (e.g. TLS on `:80`), a class of traffic it previously ignored.
- Vendored `swagger.yaml` refreshed to the upstream NPG v2.74.0 spec.

### Breaking changes
- **Under `NPG_TOOL_SCOPE_FILTER`, `npg_update_proxy_host_security_headers` and `npg_update_proxy_host_upstream` now require `proxy:read` in addition to `proxy:write`.** Both read current config before writing, so a token holding only `proxy:write` no longer sees them in the surfaced manifest. Tokens with `*` or `proxy:*` are unaffected, and the filter is off by default.
- No tool was renamed or removed and no parameter was removed or retyped; `count_binary_requests` is a new optional kwarg that defaults to off. No auth or configuration requirement changed outside the scope-filter case above.

## [1.20.0] - 2026-12-04

### What changed
- **Synced the wrapper to the upstream NPG v2.73.1 API surface** (previously tracking v2.72.11) and refreshed the vendored `swagger.yaml` to the release this wrapper now targets. The 2.73.x fail2ban jail gained a per-host inherit switch, the security-headers writes became apply-at-once, and API error bodies gained machine-readable fields — each is now represented in the tool contract instead of being invisible to a caller.
- **`npg_update_proxy_host_fail2ban` sends `use_global` (partial update via a `*bool` whose omission keeps the stored value).** Upstream 2.73.1 lets a per-host jail run the *global* `max_retries`/`find_time`/`ban_time` while the host's own stored values stay in the row and are silently ignored. The tool previously could not express that state at all, so a caller tuning a host that was set to inherit saw a successful write and no behavior change. `use_global=true` takes the global jail values whether or not the global jail is enabled, `omit` keeps the stored value, and `fail_codes`/`action` remain the host's own.
- **`npg_get_proxy_host_fail2ban` now documents `use_global` and the synthesized no-row payload.** A host with no stored fail2ban row is not a 404: it answers with shipped defaults (`fail_codes "403"`, `action block`, `use_global true`, `id ""`) that are **not persisted**, so reading the object back after a no-op edit is not evidence that anything was written. `fail_codes` for that default moved from `"401,403"` to `"403"` upstream — 401 is a normal auth step and counting it bans real clients.
- **The diagnosis gained `fail2ban_use_global_ignores_values`.** `npg_get_proxy_host_diagnosis` / `npg_get_proxy_hosts_diagnosis` now warn when `use_global=true` is hiding non-default stored `max_retries`/`find_time`/`ban_time`, listing exactly the fields that are being ignored — the silent-no-op class the tool exists to catch. It stays quiet when the stored values are the global defaults, when `use_global=false`, and when the field is absent entirely (pre-2.73.1 payloads), so absent input never escalates.
- **Security-header writes are documented as apply-at-once and can fail *after* saving.** `npg_update_proxy_host_security_headers`, `npg_apply_security_header_preset` and `npg_delete_proxy_host_security_headers` each regenerate and reload an enabled host before answering, so no `npg_sync_proxy_hosts` is needed — and a `409` means the change was **saved** while nginx refused the regenerated config. Descriptions state that, so a 409 cannot be retried as if nothing landed.
- **`client._sanitize` surfaces the error body's `code` and `details`.** A 409 used to reach the caller as a bare `NPG API returned HTTP 409`; it now carries `code=nginx_reload_rejected` plus nginx's own bounded (200-char) message. Legacy `400` bodies keep their previous shape, so nothing that already parsed the detail string breaks.
- **`npg_get_global_fail2ban` documents the read-only `no_proxy_confirmed` field**, and `npg_update_global_fail2ban` documents that `confirm_no_proxy=true` is now persisted as `no_proxy_confirmed` and withdrawn by a save made while trusted proxies are set — an enabled jail with no trusted proxies counts only while that flag is true.
- **Test-only fix (no product change):** `tests/verify_global_fail2ban_bodies.py` asserted the original 6-field global-fail2ban kwargs whitelist, which had drifted from `upstream_models.py` once `ignore_private_ips` and (2.72.9) `confirm_no_proxy` were added — every real pass-through assertion passed while the exact-set check failed. The whitelist assertion was updated to the current field set.
- **Tool surface is unchanged at 325** (read 150 / standard 277 / full 325): one parameter added, no tool added, removed, renamed or retyped, and no tier membership moved.
- Verified at commit `5f5e0c1` against a **HEAD-pinned local image** (`local/npg-mcp:5f5e0c1@sha256:9673313b6e18240d628ceadcebce8a7cceb5650096a65107be62b609fc51715c`; in-container `main.py` and `client.py` sha256 byte-identical to the checkout) fronting the **test** NPG stack at API 2.73.2 — never prod: 24/24 static+live checks and 46/46 live MCP checks, 0 failures. The served `tools/list` descriptions are byte-identical to source for all 325 tools, `use_global` is present in the served fail2ban inputSchema (8 params), and the behavioural round trip ran live: synthesized defaults → `use_global=false` persisted → a partial PUT that omits `use_global` keeps it → the diagnosis finding appears only while the flag is true → security-headers PUT/preset/DELETE at-once shape.
- Release gates re-run on this release: `ruff` clean, `mypy` clean (8 source files), `pytest` **819 passed**, `regenerate_all_docs.py --check` exit 0 (all prose rules and `DESC_LEN` pass, longest description 460 chars), `.env.example` tier counts match `tier_allowed()` (read 150 / standard 277 / full 325).

### What's new
- `use_global` parameter on `npg_update_proxy_host_fail2ban` — make a per-host jail follow the global `max_retries`/`find_time`/`ban_time` with one call, or turn inherit off and use the host's own values.
- `fail2ban_use_global_ignores_values` diagnosis finding in `npg_get_proxy_host_diagnosis` and `npg_get_proxy_hosts_diagnosis` — names the stored fail2ban values a `use_global=true` host is silently not using.
- `code` and `details` from NPG error bodies in every sanitized API error message, so `409 nginx_reload_rejected` is actionable (nginx's own reason) instead of a bare status.
- Vendored `swagger.yaml` refreshed to the upstream NPG v2.73.1 spec.

### Breaking changes
- **The synthesized per-host fail2ban default `fail_codes` is now `"403"` (was `"401,403"`)** for a host with no stored fail2ban row, matching upstream 2.73.x. A client that read that default and relied on 401s being counted sees different ban behaviour; set `fail_codes` explicitly to keep the old set.
- No tool was renamed or removed and no parameter was removed or retyped; `npg_update_proxy_host_fail2ban` only gained an optional `use_global` (omitting it preserves previous behaviour). No auth or configuration requirement changed.

## [1.19.0] - 2026-12-01

### What changed
- **Synced the wrapper to the upstream NPG v2.72.11 API surface** (previously tracking v2.72.10) and refreshed the vendored `swagger.yaml` so the checked-in copy matches the release this wrapper targets. The diff is additive only: 0 paths added or removed, no field removed or retyped, no method changed. The API-side changes are two new `ProxyHostTestResult` fields (`via_nginx`, `public_url_error`) and rewritten prose for the two test endpoints, which together resolve a reporting hazard: a test that could not reach the domain's public address was indistinguishable from a passing public-path test.
- **`npg_test_proxy_host` now documents the nginx-fallback path** (`390 → 454` chars). When the domain's public address cannot be reached from the server — a router without NAT loopback, a LAN-only name — upstream 2.72.11 sends the GET to NPG's nginx directly with the domain as `Host` and SNI, and the result carries `via_nginx: true` with `public_url_error` explaining what failed. The description states both keys, and states the rule that they are **never** set when an explicit `url` was supplied, so a fallback result cannot be misread as a real public-path pass.
- **`npg_probe_upstream` now documents the netns semantics that decide what its `status` means** (`375 → 392` chars). A loopback `forward_host` (`127.0.0.1`, `::1`, `localhost`) is the machine nginx runs on, so on 2.72.11 it is dialled from inside the nginx container only — the API container cannot answer for it. Before 2.72.11 this class of dial could self-test the API container and read green while the backend was down, so the description now tells a caller to read a loopback probe as nginx-side evidence rather than API-side.
- **No code change was needed.** Both tools are `{"success": True, "data": data}` passthroughs, so the new response keys surface verbatim from the upstream payload. Nothing was added, removed, renamed or retyped: no signature change, no route change, no tier movement, and the tool surface is **unchanged at 325** (read 150 / standard 277 / full 325).
- Verified at commit `9b11ba5` against a **HEAD-pinned local image** (`local/npg-mcp:9b11ba5@sha256:7feede859f50fea6e51f1b835d3791222cc6a856366d46627b1b7a9aa6c2fef8`; in-container `main.py` sha256 byte-identical to the checkout) fronting the **test** NPG stack at API 2.72.11 — never prod: 20/20 live checks, 0 failures. The served `tools/list` is set-identical to source (325, neither direction has extras), both changed descriptions are byte-identical to the source at 454 and 392 chars, and neither tool's schema changed.
- The two touched tools were exercised for real rather than assumed: `npg_probe_upstream` on a loopback `forward_host` returned `status=ok` when dialled from the nginx host netns while the same port was refused from inside the npg-api container — exactly the 2.72.11 semantics the new description describes; `npg_test_proxy_host` returned the DNS-failure data path (`data.error` = cannot resolve), honoured an explicit absolute `url` (real `status_code` from the test API), and still rejected a bare path in local validation.
- Release gates re-run on the release commit: AST parse OK with **325** decorated tools and 0 duplicate names; `ruff` clean; `mypy` clean (8 source files); `pytest` **815 passed**; `regenerate_all_docs.py --check` exit 0 (all prose rules and `DESC_LEN` pass, longest description 460 chars); `.env.example` tier counts match `tier_allowed()` (read 150 / standard 277 / full 325).
- **Test-stack note:** the deployed `npg-test-mcp` at `:8082` still runs an older published image, so it was not used as evidence for this change; verification ran against the HEAD-pinned image above. The disposable stack was left pristine (0 proxy hosts) and no production target was touched.

### What's new
- `via_nginx` and `public_url_error` in `npg_test_proxy_host` responses (upstream 2.72.11) — tells a caller that the test was answered by NPG's own nginx instead of the public path, and why the public address failed, instead of silently returning a green-looking result.
- Loopback-upstream netns rule documented on `npg_probe_upstream`: a `forward_host` of `127.0.0.1`/`::1`/`localhost` is probed from inside the nginx container, so its `status` is evidence about the nginx host, not about the API container.
- Vendored `swagger.yaml` refreshed to the upstream NPG v2.72.11 spec.

### Breaking changes
- (none) — this release is documentation and vendored-spec only. No tool was added, renamed, removed or retyped, no parameter changed name, type or default, and no auth or configuration requirement changed. Every tool returns the same payload shape as 1.18.0 plus the two new response fields that upstream 2.72.11 adds to `POST /proxy-hosts/{id}/test`, which clients must tolerate as additional keys.

## [1.18.0] - 2026-11-30

### What changed
- **Fleet-wide diagnosis replaces N single-host calls.** `npg_get_proxy_host_diagnosis` could only answer "what is wrong with this host", so auditing a fleet meant one call per host and then reading N raw section payloads by hand. `npg_get_proxy_hosts_diagnosis` runs the *same* 11 section GETs and the *same* pure `_diagnose_proxy_host_sections` checks per host and returns only the ranked findings, each annotated with `host_id` and `domain_names`, so problems are readable without joining findings against per-host summaries. Failure isolation is two-level and matches the other bulk tools: a nonexistent host lands in `data.hosts_failed[]` with a status-classified `error` + `hint` instead of masquerading as a pile of `section_unavailable` warnings, and a single unavailable section only degrades that one host. `sections` is validated once before the fan-out (one clear error instead of one per host), `host_ids` is deduped on the URL-encoded id (the key each section URL interpolates), and `severities` filters the findings **and** the counts together so the two can never disagree — an explicitly empty `severities` list is rejected rather than silently read as "no filter".
- **`npg_get_server_info` now answers "is this tool missing, or hidden by my tier?"** A tool removed at startup by `NPG_TOOL_LEVEL` is neither listed nor callable, which is indistinguishable from a tool that was never built; the old payload could not tell them apart. The response gained `tool_tier` (the level actually applied at boot), `tool_tier_source` (`env` | `default` | `env_invalid` — the last one means `NPG_TOOL_LEVEL` is set to an unrecognized value and silently fell back to `full`), `tools_by_tier {read,standard,full}`, `tools_hidden_by_tier`, and — with `expand=true` — `tools_hidden_names`. Every number is derived from `toolsets.tier_allowed()` over the decorator-discovered name set; the destructive-name regex and the read allowlist/denylist are deliberately **not** re-implemented in the tool, because a local copy is exactly how the tier contract drifted before. The name list is the only unbounded field, so it is emitted only when asked for and only when something is actually hidden.
- **`resultcap` exposes `expand_requested()` so a body can key optional detail on `expand`.** The cap wrapper pops `expand` before the tool body runs (it must never reach the NPG API), which previously left bodies unable to tell whether the caller had asked for extra detail. A `ContextVar` now carries that flag for the duration of the call and is restored in a `finally`, so nested and concurrent calls stay isolated and the flag does not leak into the next call. `npg_get_server_info`'s hidden-name list is the first consumer.
- **The `read` tier no longer punishes tools for their names.** `npg_bulk_get_proxy_host_full` and `npg_bulk_export_proxy_hosts` issue only GETs but their `bulk_` names fall outside the `get|list|view|download|check|detect` convention, so a monitoring agent had to make N per-host calls instead of one fleet call. `toolsets._READ_TIER_ALLOWLIST` admits exactly those two; it is consulted only by the read branch (standard and full are untouched), the denylist still wins if a name ever appears in both, and the list is enumerated rather than inferred so a body that gains or loses an HTTP call cannot silently change tier membership. A test re-proves each entry's AST-derived verbs are exactly `{"get"}`, so a write added to one of these bodies fails CI instead of quietly widening a tier that promises not to mutate NPG state.
- **Descriptions moved with the behaviour in the same commits.** `npg_get_server_info`'s description was rewritten in the commit that added the tier keys (the publish `validate` gate reads signatures, not regenerated schemas), and the new tool ships with a description stating its 50-host limit, its `sections`/`severities` contract and its failure-isolation rules. All three touched descriptions stay under `DESC_LEN` 460.
- **Tool surface is 325** (read 150 / standard 277 / full 325) — one tool added over 1.17.0's 324, and the read tier gained two more members (`148 → 150`) without any tool being removed or renamed.
- Verified at commit `404ba2f` against a **HEAD-pinned local image** (`local/npg-mcp:404ba2f@sha256:b5fb5383ffe82c7621b0da323bc0649218e1cee58d20d0d5b621f6e0f0a1ebaa`; in-container `main.py`/`resultcap.py`/`toolsets.py`/`client.py` sha256 byte-identical to the checkout, wheel `METADATA` version matching this `pyproject.toml`) fronting the **test** NPG stack: 815 unit tests, `ruff`, `mypy` (8 files) and `regenerate_all_docs.py --check` all green, plus live MCP streamable-HTTP servers run from that image at all three tiers. Served tool sets equalled `tier_allowed()` exactly (150/277/325), `tools_hidden_names` equalled the discovered−allowed set difference exactly (175/48/0), a hidden tool answered `Unknown tool`, `expand` did not leak into the following call, and a disposable proxy host exercised the capped `npg_get_proxy_host_full` path (11 sections, 4458 bytes, identical under `compact` and `expand`) before being deleted (`204` → `404`, fleet back to 0 hosts). A 15-tool regression sample passed at `standard` and 4/4 at `read` and `full`.
- **Test-stack note:** the deployed `npg-test-mcp` at `:8082` still runs an older image (`local/npg-mcp:3594b2b`, 324 tools, no tier keys), so it was used only for a health/regression sanity check — verification against this release used the HEAD-pinned image above, never the stale one and never prod.

### What's new
- `npg_get_proxy_hosts_diagnosis` — ranked `critical`/`warning`/`info` misconfiguration findings for up to 50 proxy hosts in one call, with `sections` narrowing, `severities` filtering (findings and counts together), per-host `hosts[]` summaries, `hosts_failed[]` isolation, and top-level `sections_checked`/`sections_failed`. Read-tier safe: every request is a GET.
- Tier self-reporting on `npg_get_server_info`: `tool_tier`, `tool_tier_source` (`env`|`default`|`env_invalid`), `tools_by_tier`, `tools_hidden_by_tier`, and `tools_hidden_names` under `expand=true` — one call instead of a shell probe to distinguish "not in the image" from "hidden by my tier".
- `toolsets._READ_TIER_ALLOWLIST` — an explicit, test-enforced admission path for pure-GET tools whose names fall outside the read-tier naming convention; `npg_bulk_get_proxy_host_full` and `npg_bulk_export_proxy_hosts` are the first members, so a read-only monitoring agent can make one fleet call.
- `resultcap.expand_requested()` — a safe way for a capped tool body to detect `expand=true` after the wrapper has consumed the parameter, isolated per call.

### Breaking changes
- (none) — this release is additive. No tool was renamed, removed or retyped, no parameter changed name, type or default, and no auth or configuration requirement changed. The one behaviour change that a tier operator will notice is additive: at `NPG_TOOL_LEVEL=read` two tools that were previously uncallable (`npg_bulk_get_proxy_host_full`, `npg_bulk_export_proxy_hosts`) are now exposed, and both issue only GETs. `npg_get_server_info` returns extra keys in `data`; clients that enumerate a fixed key set should tolerate them, and `compact`/`expand` output for every other tool is unchanged.

## [1.17.0] - 2026-11-29

### What changed
- **Synced the wrapper to the upstream NPG v2.72.10 API surface** (previously tracking v2.72.9) and refreshed the vendored `swagger.yaml` to the v2.72.10 spec so the checked-in copy matches the release this wrapper targets. The diff is additive at the enum level only: 0 paths added or removed, no field added/removed/retyped, no method changed. The single API surface change is that `block_reason` on `GET /logs` and `GET /logs/stats` gained a `blocked` value.
- **`npg_get_logs` and `npg_get_log_stats` now document the `blocked` sentinel**: it matches *every* blocked request whatever the reason — a row carrying a stored reason, **or** a 403 that never reached an upstream (a WAF block leaves its access row at `none`). Both tools already forwarded `block_reason` verbatim, so this is a description/behaviour-contract update, not a signature change; the sentinel was already reachable and is now discoverable.
- **Both descriptions now enumerate the 12 stored `block_reason` values** (`none`, `waf`, `bot_filter`, `rate_limit`, `geo_block`, `exploit_block`, `banned_ip`, `uri_block`, `cloud_provider_challenge`, `cloud_provider_block`, `access_denied`, `filter_subscription`) and state the upstream rule that an unrecognized value **silently drops the filter to UNFILTERED** rather than erroring — the failure mode that makes a typo'd filter look like an unfiltered result.
- **Rewrote `npg_get_logs` paging guidance while keeping every behaviour**: `limit` ≤ 200 with `offset`, cursor valid only for the default/`created_at` sort, and `sort_by=timestamp` paging pinned by `as_of` (page 1's `data.as_of`, cursor ignored). The prose was compressed so the new enum list fits under `DESC_LEN` — the served text is 459 chars.
- **Every changed decorator is description-only**, with no parameter added, removed, renamed or retyped, so no `description=` had to be re-derived from a signature and the publish `validate` gate sees an unchanged signature set. Tool surface is **unchanged at 324** (read 147 / standard 276 / full 324).
- Verified at commit `1f43853` with a **HEAD-pinned local image** (`local/npg-mcp:1f43853@sha256:22927a3258ea50a9ccd4d9c57fbdc02e8e76e243589989c674e3df35262329f5`; in-container `main.py` byte-identical to the checkout and dist-info version matching the workspace `pyproject.toml`) fronting the **test** NPG stack: 33 checks, 0 failures. `block_reason=blocked` was cross-checked against the raw test API — `npg_get_log_stats` returned 2 where the unfiltered total is 112 and the raw API also returned 2 — and `npg_get_logs` returned 2 rows spanning an access row (rule 1001) **and** a modsec row (rule 942100), independently confirming the "incl WAF" claim. The sentinel missed 0 rule-hit rows, a bogus value dropped to unfiltered (112 == 112 == 112), all 13 documented enum values mapped through, and an 18-tool read regression sample was clean.
- **Known test-data limitation, not a defect:** the test dataset stores every row with `block_reason=none`, so the 11 per-reason filters map through successfully (`success=true`, `total=0`) but cannot be proven to *discriminate* on this stack. The sentinel and the drop-to-unfiltered path are both proven; only per-reason selectivity rests on the upstream contract.
- Release gates re-run on the release commit: AST parse OK with **324** decorated tools and 0 duplicate names; `regenerate_all_docs.py --check` exit 0 (all prose rules and `DESC_LEN` pass, longest description 460 chars); `.env.example` tier counts match `tier_allowed()` (read 147 / standard 276 / full 324).

### What's new
- `block_reason="blocked"` sentinel on `npg_get_logs` and `npg_get_log_stats` — select every blocked request, WAF blocks included, without naming each reason individually.
- Full 12-value `block_reason` enum documented in both tool descriptions, together with the silent-drop-to-unfiltered rule for invalid values, so a filter typo is diagnosable instead of looking like an empty result set.
- Vendored `swagger.yaml` refreshed to the upstream NPG v2.72.10 spec.

### Breaking changes
- (none) — no tool was renamed or removed, no parameter changed name, type or default, and no configuration or auth requirement changed. Every `block_reason` value that worked in 1.16.0 behaves identically; the only change to the accepted input is one additional value (`blocked`), which is additive. The one behaviour that can surprise callers is upstream, not introduced here: an unrecognized `block_reason` still returns an **unfiltered** result rather than a 400, and is now documented.

## [1.16.0] - 2026-11-28

### What changed
- **Synced the wrapper to the upstream NPG v2.72.9 API surface** (previously tracking v2.71.1). Additive only: no path was removed or re-scoped, and the vendored `swagger.yaml` was refreshed to the v2.72.9 spec so the checked-in copy matches the release this wrapper targets.
- **`npg_list_banned_ips` gained a server-side `ban_type` filter**, forwarded as the API query parameter `type` (the parameter is renamed because `filter` was already taken by the `global`/`host` scope selector). The enum separates *how* a ban was made (`auto`, `manual`) from *what* triggered it (`waf`, `fail2ban`, `rate_limit`, `bot`); `all` is the unfiltered default and any other value is a 400 upstream. Filtering happens in the API rather than through the paging window, so a filtered listing no longer silently misses matches that fell outside the current page.
- **`log_type=stream` is now accepted by `npg_get_logs`, `npg_get_log_stats` and `npg_post_log`**, so TCP/UDP session rows written by stream proxy hosts are readable and insertable through the wrapper. `npg_get_log_stats` documents the upstream aggregation quirk: stream sessions contribute to `total_logs` only, because they carry no HTTP status/method to group by.
- **`confirm_no_proxy` was added to the strict kwargs whitelist of `npg_update_global_fail2ban`** (`npg_mcp/upstream_models.py`, tagged `# v2.72.9`). Without the entry the documented escape hatch for a directly-exposed server failed client-side with `unknown field(s)` while the same call with `strict=false` applied upstream — the setting was effectively uncallable at the default `strict=True`.
- **Fail2ban descriptions now explain the trusted-proxy gate.** `npg_get_global_fail2ban` documents the read-only `trusted_proxies_configured` flag and `npg_update_global_fail2ban` states the rule: switching the jail **on** is refused with 400 when Trusted Proxies resolves to no address unless `confirm_no_proxy=true`; edits to an already-enabled jail skip the check.
- **Access-log collection rules now cover stream hosts.** `npg_list_log_rules` no longer describes itself as http-only and both it and `npg_get_log_rules` document the new `proxy_type` (`http`|`stream`) response field, plus the upstream restriction that stream hosts match `skip_all`/`skip_statuses` only (there is no HTTP status or method to skip).
- **Raw log-file tooling documents the stream log.** `npg_list_log_files`, `npg_view_log_file`, `npg_download_log_file` and `npg_delete_log_file` now name `access_raw.log`, `error_raw.log` and `stream_raw.log` (or a rotated copy) as the accepted filenames, and the delete description points at the real on-disk names for the files it refuses to remove instead of the old `access.log`/`error.log` aliases.
- **`npg_get_proxy_host_by_domain` documents the v2.72.9 matching order**: an exact domain name wins; otherwise the lookup ignores case and a wildcard domain (`*.example.com`) covers its subdomains, with the longest wildcard winning.
- **Every changed signature landed in the same commit as its `description=` update** (publish `validate` gate) and all touched descriptions were trimmed to remain under `DESC_LEN` 460. The tool surface is **unchanged at 324** (read 147 / standard 276 / full 324) — this release adds parameters and response fields, not tools.
- Verified at commit `d6b8b1c` with a **HEAD-pinned local image** (`local/npg-mcp:d6b8b1c@sha256:718380e5ee2902ebe4474896e5df40962fa5734ba1e8de8331dbdd428f42f7df`; in-container `main.py`/`upstream_models.py`/`client.py` sha256 byte-identical to the checkout) fronting the **test** NPG stack: 52/52 independent JSON-RPC checks. `ban_type` proven against a live fixture pair (a `manual` ban included, the `waf` ban excluded), `log_type=stream` read back through `npg_get_logs`/`npg_get_log_stats` and a real stream row inserted with `npg_post_log`, `confirm_no_proxy` accepted by the strict whitelist while an unknown key is still rejected, `trusted_proxies_configured` and `proxy_type` present in the live payloads, all 7 description corrections present in the served surface, and a 13-tool read regression sample clean. Fixtures were removed afterwards (ban lifted, test host deleted → 404).
- Release gates: AST parse OK with **324** decorated tools, no duplicate names; `regenerate_all_docs.py --check` exit 0 (all prose rules and `DESC_LEN` pass); `.env.example` tier counts match `tier_allowed()` (read 147 / standard 276 / full 324).

### What's new
- `ban_type` on `npg_list_banned_ips` (`all`|`auto`|`manual`|`waf`|`fail2ban`|`rate_limit`|`bot`).
- `log_type="stream"` on `npg_get_logs`, `npg_get_log_stats` and `npg_post_log`.
- `confirm_no_proxy` on `npg_update_global_fail2ban` (strict kwargs) — enable the global jail on a directly-exposed server with no Trusted Proxies.
- `proxy_type` (`http`|`stream`) and stream-host coverage in `npg_list_log_rules` / `npg_get_log_rules`.
- Wildcard, case-insensitive fallback matching documented and served by `npg_get_proxy_host_by_domain`.

### Breaking changes
- (none) — this release is additive. No tool was renamed or removed, no parameter changed name, type or default, and every existing call behaves as in 1.15.0. The one API-level rename (`ban_type` → query `type`) is internal to the tool; callers pass `ban_type`. The only behaviour change is at the upstream level, documented here rather than introduced by the wrapper: `ban_type` rejects unknown values with 400, and enabling the global fail2ban jail without Trusted Proxies now needs `confirm_no_proxy=true`.

## [1.15.0] - 2026-11-27

### What changed
- **`npg_update_proxy_host_security_headers` is now a real partial update.** The endpoint is a hybrid upsert: the boolean columns are pointers (omitted = keep) but `content_security_policy`, `permissions_policy` and `custom_headers` are **always written** upstream, so the previous forward-only body silently wiped a stored CSP whenever any other header was changed. The tool now GETs the row, re-sends the stored values for those always-written columns and layers the caller's arguments on top, so one header update no longer destroys the rest.
- **`npg_update_proxy_host_upstream` protects omitted fields against a full-replace endpoint.** `PUT /proxy-hosts/{id}/upstream` overwrites every column (omitting `servers` empties the pool; omitting the scalars resets `round_robin` / 30 / 5 / `/` / 200 / 32), so the tool GETs the stored upstream and re-sends it before the PUT. Read-only server bookkeeping (`is_healthy`, `created_at`, …) is stripped so the pool round-trips unchanged instead of being rejected.
- **`npg_test_proxy_host` accepts `url`** — an absolute `http(s)` URL forwarded as an in-query parameter and requested verbatim instead of the default `{http|https}://{first domain}/`. A bare path is rejected client-side, because the API answers it with an unhelpful "unsupported protocol scheme".
- **`npg_ban_ip` gained `proxy_host_id`** for a host-scoped ban. The key is omitted entirely for a global ban — an empty string is *not* "global" upstream, it fails the UUID parse.
- **`npg_create_api_token` gained `allowed_ips` and `rate_limit`.** `rate_limit` is validated as a positive integer (bools and `0` refused) so a typo cannot silently disable throttling on a machine credential; `allowed_ips` omitted or `[]` means no IP restriction.
- **`npg_revoke_api_token` gained `reason`**, recorded in the audit log as `api_token_revoked`.
- **`npg_add_proxy_host_uri_block_rule` gained `enabled`**, so a rule can be added in the disabled state.
- **Redirect hosts reached parity with proxy hosts.** `npg_create_redirect_host` / `npg_update_redirect_host` now take `forward_path`, `ssl_enabled`, `ssl_cert_id`, `ssl_force_https`, `enabled` and `block_exploits`; `ssl_cert_id` is sent as the upstream `certificate_id` field. A new `_reject_empty_optional_id` helper refuses a blank `ssl_cert_id` locally with an actionable message (the API would answer HTTP 400 `Invalid identifier format`) while `None` still means "omit / leave unchanged". Legacy 2-argument creates keep `redirect_code=301` / `forward_scheme=auto`.
- **All 9 affected tool descriptions were rewritten in the same commits as their signatures** (publish `validate` gate requirement), and `tool-schemas.yaml` was regenerated. The tool surface is **unchanged at 324** (read 147 / standard 276 / full 324) — this release adds parameters, not tools.
- Verified at commit `3594b2b` with a **HEAD-pinned local image** (`local/npg-mcp:3594b2b@sha256:27717d7c0c36349e7f46d7cf745ff1f2278f007d256bb1886e6e99abdce3a9ac`; in-container `main.py` sha256 `e0d1da82…` byte-identical to the checkout) on the disposable test stack: 50/50 JSON-RPC checks. Both redirect tools expose and honour all 6 new params, `PUT /redirect-hosts/{id}` proven genuinely partial (a single-field update caused zero drift on 7 untouched fields), blank `ssl_cert_id` rejected client-side with the stored cert untouched, and a malformed `ssl_cert_id` proven to reach the API as `certificate_id` (HTTP 400). A 12-tool regression sample passed and the stack was left pristine (0 redirect/proxy hosts, `nginx -t` valid).
- Release gates: AST parse OK with **324** decorated tools, no duplicate names; `pytest` **769 passed**; `ruff check .` clean; `regenerate_all_docs.py --check` exit 0 (all prose rules and `DESC_LEN` pass, longest 460); `.env.example` tier counts match `tier_allowed()` (read 147 / standard 276 / full 324).

### What's new
- `forward_path`, `ssl_enabled`, `ssl_cert_id`, `ssl_force_https`, `enabled`, `block_exploits` on `npg_create_redirect_host` / `npg_update_redirect_host`.
- `permissions_policy` on `npg_update_proxy_host_security_headers` (stored CSP/`permissions_policy`/`custom_headers` now survive unrelated updates).
- `health_check_timeout`, `health_check_expected_status`, `keepalive` and `name` (nginx upstream block name, `^[A-Za-z0-9_]+$`) on `npg_update_proxy_host_upstream`.
- `url` on `npg_test_proxy_host`; `proxy_host_id` on `npg_ban_ip`; `reason` on `npg_revoke_api_token`.
- `allowed_ips` and `rate_limit` on `npg_create_api_token`.
- `enabled` on `npg_add_proxy_host_uri_block_rule`.

### Breaking changes
- (none) — additive parameters only. No tool was renamed or removed, no existing parameter changed name, type or default, and every existing call behaves as in 1.14.0. Two behaviour improvements are deliberate and documented: `npg_update_proxy_host_security_headers` and `npg_update_proxy_host_upstream` now preserve stored values for fields the caller omits (previously the upstream full/hybrid-write semantics could clear them), and a blank `ssl_cert_id` is now rejected locally instead of producing an opaque API 400.

## [1.14.0] - 2026-11-19

### What changed
- **NPG v2.71.x API surface sync (additive only: 327 → 330 operations, 238 → 240 paths, nothing removed).** The wrapper now covers the two endpoint families added between the previously tracked 2.70.0 spec and 2.71.1 — custom error pages under `/api/v1/settings/error-pages` and basic-auth accounts on access lists — so a caller can manage both without dropping to `curl`.
- **`npg_create_access_list` / `npg_update_access_list` gained `auth_users`** (list of `{username, password}` dicts) and send it through the documented body map. On update the array **replaces** the stored set, an omitted array leaves the accounts untouched, and `[]` clears them; an account supplied **without** a password keeps its existing stored hash instead of being rejected or wiped, so a caller can add or rename users without knowing their passwords.
- **Access-list descriptions rewritten for the redefined upstream semantics** — `pass_auth` no longer means "pass the password through" but "forward the client's `Authorization` header to the backend", `satisfy_any` defaults to `true`, and a **409** is returned when the list is attached to a ForwardAuth host. `npg_get_access_list` / `npg_list_access_lists` document `auth_users[]` as `{id, username}` only — the password hash is never returned. Description-only change for the readers (DESC_LEN ≤ 460).
- **Vendored `swagger.yaml` re-synced to upstream NPG v2.71.1** (`info.version` 2.71.1), replacing the byte-identical copy of v2.70.0 — the checked-in spec now matches the release this wrapper tracks.
- **`npg_mcp/permission_map.py` regenerated** from the 2.71.x route registry so the new error-page routes map to `settings:read` / `settings:write` and `derive_tool_permissions.py --check` stays in sync (no existing mapping changed).
- **Tool surface 321 → 324** (read 146 → 147, standard 274 → 276, full 321 → 324; destructive 47 → 48 because `npg_reset_error_page` matches the `reset_` prefix rule), synced in `.env.example`, both READMEs (env row, Toolset Levels table and tool-count prose), `tool-schemas.yaml` and the `tests/test_health.py` / `tests/test_toolsets.py` / `tests/test_result_cap.py` pins.
- Verified at commit `73d9e20` against the disposable test stack with a **HEAD-pinned local image** (`local/npg-mcp:73d9e20@sha256:4663ff9222c2506a6edfb4d7a833add6dee5c9d47870c26a0baa50a8a4bef6a9`; in-container `main.py`, `toolsets.py` and `client.py` sha256 byte-identical to the checkout, boot log `NPG_TOOL_LEVEL=full: exposing 324 of 324 tools`; test NPG API 2.72.0). Live MCP evidence: error-page `get → set → get → reset → get` round-trip with the stored HTML echoed back, an unsupported status rejected locally with `404`, and the access-list `auth_users` `create → get → replace → keep-hash → delete` cycle passing with no hash leakage in any response. 24/24 live MCP checks and a 10-tool regression sample across unrelated families passed, fixtures were removed afterwards (error pages back to built-in, access-list fixture deleted).
- Release gates: AST parse OK with **324** decorated tools, no duplicate names, all `npg_`-prefixed; `pytest` **731 passed**; `regenerate_all_docs.py --check` exit 0 (all prose rules and `DESC_LEN` pass); `.env.example` tier counts match `tier_allowed()` (read 147 / standard 276 / full 324). The previously running stale `local/npg-mcp:c99e574` image (v1.12.0, 320 tools) was repointed away and deliberately not used as evidence.

### What's new
- `npg_get_error_pages` — the replaceable error pages: `statuses[]` (which statuses may be replaced: 403 block page, 502/503/504 backend errors) and `pages[]` (`{status_code, html, updated_at}`); a status absent from `pages` serves NPG's built-in page. Read-tier (GET) with an `expand` cap — `expand=true` lifts it for up to 4 × 256 KB of HTML. Requires NPG 2.71.0+.
- `npg_set_error_page(status_code, html)` — replace the built-in page for one status (403/502/503/504 only, HTML non-blank, ≤ 256 KB, valid UTF-8, no NUL). Applies to **every** proxy host and the default server: configs are regenerated and nginx is reloaded on each, so it is a cluster-wide write. Pages are served sandboxed (scripts never execute).
- `npg_reset_error_page(status_code)` — delete one custom page and fall back to the built-in one, with the same regenerate + reload side effect; returns a confirmation message (`_mutate_result` shape) rather than the page list — re-read with `npg_get_error_pages`. Hidden at `NPG_TOOL_LEVEL=standard` by the `reset_` destructive-name rule.
- `auth_users` parameter on `npg_create_access_list` / `npg_update_access_list` (basic-auth accounts; replace-on-update, omitted = keep, `[]` = clear, password-less entry keeps the stored hash).

### Breaking changes
- (none) — three new tools plus an additive `auth_users` parameter and re-written description text. No tool was renamed or removed, no existing parameter changed name, type or default, and every existing call behaves as in 1.13.0. The only behavioural notes are upstream semantics now documented rather than changed by the wrapper: `pass_auth` means "forward the client `Authorization` header" (not password passthrough), `satisfy_any` defaults to `true`, and attaching an access list to a ForwardAuth host answers **409**.

## [1.13.0] - 2026-11-18

### What changed
- **New tool `npg_get_log_detail` wraps the row-scoped log endpoint added in NPG 2.70.0** (`GET /api/v1/logs/{id}?created_at=…`). The log list returns a trimmed column set; this endpoint returns only the columns the list leaves out — `request_protocol`, `http_referer`, `geo_city`, `geo_asn`, `rule_severity`, `attack_type`, `server_port`. `created_at` is forwarded **verbatim** because the handler parses it as RFC3339Nano and uses it to locate the row's chunk: a reformatted or rounded timestamp misses the row and answers `404 Log not found`. It is a plain GET, so it lands in the `read` tier automatically (`readOnlyHint: true`).
- **DEFECT FIXED — `npg_update_global_fail2ban` rejected `ignore_private_ips` locally.** Upstream `UpdateGlobalFail2ban` gained `ignore_private_ips` (bool, default false) in 2.70.0, but the field was missing from `TOOL_KWARGS_WHITELIST`, so at the default `strict=True` the documented toggle failed client-side with `unknown field(s) ['ignore_private_ips']` while the identical call with `strict=false` applied it upstream — the setting was uncallable through the wrapper. Added to the frozenset (with a `# v2.70.0` note) and to the description.
- **`npg_get_global_fail2ban` description now documents `ignore_private_ips`** (the GET response already carried it): `false` by default, `true` = never ban private/loopback peers.
- **`npg_post_log` gained `server_port`** (`int`, 1–65535, nginx `$server_port`). The tool builds its body from explicit typed params through a `_build_body` map, so the upstream `CreateLog` field was previously unreachable; signature, body map and description changed together (the publish `validate` gate requires it).
- **DNS-provider descriptions synced to the 2.70.0 provider set.** `npg_create_dns_provider` and `npg_test_dns_provider` now list `infomaniak` (credentials `{username, password}`, username must not contain a colon, username is the zone account e-mail and DDNS-only — it cannot issue certificates) and `ovh` (credentials `{application_key, application_secret, consumer_key, endpoint?}` with `endpoint` ∈ `ovh-eu|ovh-ca|ovh-us`, default `ovh-eu`, **inside** `credentials` — there is no top-level create field and the kwargs whitelist needed no change). The DDNS-updater set is now cloudflare/duckdns/dynu/infomaniak; OVH is DNS-01 only. `provider_type` stayed a plain `str` — description-only change, no signature change.
- **`npg_create_ddns_record` description** now lists Infomaniak as an accepted DNS provider and states which providers actually have a DDNS updater.
- **Vendored `swagger.yaml` re-synced to upstream NPG v2.70.0** — byte-identical to `v2.70.0:api/internal/handler/swagger.yaml` (sha256 `1480719eb054a47f603354cd3c9a57f83f6a57ee4bf118cd5bbb3559e3b3d3e5`; the previous copy was byte-identical to v2.69.3). The diff is the version line, the new `/logs/{id}` path + `LogDetail` schema, `CreateLog.server_port`, `CreateLog` description tightening, `UpdateGlobalFail2ban.ignore_private_ips` and the DNS-provider enum/OVH `endpoint` — no paths removed or re-scoped.
- **`npg_mcp/permission_map.py` regenerated** from the v2.70.0 route registry: adds `GET /api/v1/logs/* → logs:read` for the new tool (plus the upstream `settings/error-pages` routes, which no tool calls yet, so no exposure change).
- **Tool surface 320 → 321** (read 145 → 146, standard 273 → 274, full 320 → 321; destructive unchanged at 47), synced in `.env.example`, both READMEs (env row, Toolset Levels table and tool-count prose), `tool-schemas.yaml` and the `tests/test_health.py` / `tests/test_toolsets.py` / `tests/test_result_cap.py` pins (the cap-instrumentation count follows the read tier 150 → 151).
- Verified at commit `591027d` against the disposable test stack with a **local HEAD-pinned image** (`local/npg-mcp:591027d@sha256:b7603a07fdace181a5073a381f785868c090b11157443e32175dc7d8c7937f55`; in-container `main.py` / `upstream_models.py` / `permission_map.py` sha256 byte-identical to the checkout, boot log `NPG_TOOL_LEVEL=full: exposing 321 of 321 tools`). Live MCP evidence: `npg_post_log(log_type=access, host=verify-logdetail.test, …, server_port=8443, request_protocol=HTTP/2.0, http_referer=…, geo_city=VerifyCity, geo_asn=AS64500, rule_severity=critical, attack_type=verify-attack)` returns the stored row with `server_port: 8443`, and `npg_get_log_detail(id, created_at=<verbatim>)` returns exactly `id, request_protocol: HTTP/2.0, http_referer, geo_city: VerifyCity, geo_asn: AS64500, rule_severity: critical, attack_type: verify-attack, server_port: 8443`; a rounded timestamp and an unknown uuid both answer `success: false` / `404 Log not found` while a missing `created_at` is refused before the call. `npg_update_global_fail2ban(kwargs={"ignore_private_ips": true})` now applies at the default `strict=True` (GET confirms `true`), the field is restored to `false`, and a bogus key still fails locally with the full accepted list including `ignore_private_ips`. `npg_get_server_info` reports NPG `2.70.0` with `mcp_tool_count: 321`. The previously running `local/npg-mcp:c99e574` image was not used as evidence.
- Release gates: AST parse OK with **321** decorated tools, no duplicate names, all `npg_`-prefixed; `ruff check .` clean; `mypy npg_mcp/` clean; `pytest` **731 passed**; `regenerate_all_docs.py --check` exit 0 (all prose rules and `DESC_LEN` pass, longest 460); `static_preflight.py` 321/321 unique (only the 2 pre-existing low-severity `npg_get_logs` enum findings); `derive_tool_permissions.py --check` in sync; `.env.example` tier counts match `tier_allowed()` (read 146 / standard 274 / full 321).

### What's new
- `npg_get_log_detail` — the columns the log list leaves out for one row (`request_protocol`, `http_referer`, `geo_city`, `geo_asn`, `rule_severity`, `attack_type`, `server_port`); takes the row's `id` **and** its verbatim `created_at` from `npg_get_logs`. Requires NPG 2.70.0+.
- `server_port` parameter on `npg_post_log` (int 1–65535).
- `ignore_private_ips` on `npg_update_global_fail2ban` (via `kwargs`) and in the `npg_get_global_fail2ban` documented field list.
- `infomaniak` and `ovh` DNS providers documented on `npg_create_dns_provider` / `npg_test_dns_provider`, and Infomaniak in the `npg_create_ddns_record` provider list.

### Breaking changes
- (none) — one new tool and additive parameters/description text only. No tool was renamed or removed, no existing parameter changed name, type or default, and the `read` tier keeps its GET-only contract (the new reader joined it, 145 → 146). The only behavioural difference is that a previously-rejected `kwargs` key (`ignore_private_ips`) is now accepted instead of failing local validation.

## [1.12.2] - 2026-11-15

### What changed
- **`npg_get_dashboard` now documents the `top_ips` / `top_private_ips` split introduced in NPG 2.69.3.** The description states that top client IPs arrive in two lists — `top_ips` (public addresses only) and, from NPG 2.69.3, `top_private_ips` (loopback, Docker and private addresses that `top_ips` leaves out) — so a caller does not read an empty `top_ips` on a LAN-heavy install as "no traffic". Description rewritten (98 → 277 chars, inside the 460 `DESC_LEN` budget). The tool is a passthrough (`{"success": True, "data": data}`) and the server already carried the new field, so the request path, parameters, return shape and tier membership are all unchanged — this is contract visibility only, not a behaviour change. No mention was added about the `/__npg_canary*` exclusion in `top_ips`: ranking trivia that would only spend description budget.
- **Vendored `swagger.yaml` re-synced to upstream NPG v2.69.3** (byte-identical to `v2.69.3:api/internal/handler/swagger.yaml`, sha256 `e4138b7eaa2db8d2df535c537948b4bf03dbdfff52b1d16d552dc68d4cae7119`; the previous vendored copy was byte-identical to v2.69.2). The whole diff is the `info.version` line plus `components.schemas.Dashboard.top_private_ips` (`type: array`, `items: $ref IPStat`, "Loopback and private addresses, which top_ips leaves out") — 6 insertions, 1 deletion, +5 net lines. No paths were added, removed or re-scoped (326 → 326 operations), no renames, no new required fields.
- **`tool-schemas.yaml` regenerated** from `main.py` so the generated reference carries the new description; both READMEs are unchanged (they carry category counts only, and the surface is still 320 tools).
- Verified at this commit against the disposable test stack with a **local image built from the checkout** (`local/npg-mcp:v1.12.2-verify@sha256:223d50d749c4832e45dd1e1667a161ca741973c62847ea8443a6f6e4c53bc740`, in-container `main.py` sha256 `3f498c574f83332cadf609339d95a4818355205a25c8da6995370f4708b5c70b` byte-identical to the checkout, package version `1.12.2`): the recreated `npg-test-mcp` serves **320 tools / 320 unique** with `npg_get_dashboard` carrying the new 277-char description and an unchanged `inputSchema` (`expand` only), and real MCP `tool_call`s on that build return `npg_get_instance` → `version: "2.69.3"` (nginx 1.30.6), `npg_get_dashboard` → `success: true` with both `top_ips: []` and `top_private_ips: []`, and `npg_check_dashboard_queries` → `status: "passed"`. The previously published `npg-test-mcp` image was deliberately not used as evidence for the description change.
- Release gates: AST parse OK with **320** decorated tools, no duplicate names, all `npg_`-prefixed; `ruff check .` clean; `mypy npg_mcp/` clean; `pytest` **731 passed**; `regenerate_all_docs.py --check` exit 0 (all prose rules and `DESC_LEN` pass, longest 460); `static_preflight.py` 320/320 unique (only the 2 pre-existing low-severity `npg_get_logs` enum findings); `.env.example` tier counts match `tier_allowed()` (read 145 / standard 273 / full 320 — unchanged, this release adds no tool).

### What's new
- No new tools or parameters, and no tier movement (read 145 / standard 273 / full 320, surface stays at 320 tools). `npg_get_dashboard` now advertises the NPG 2.69.3 `top_ips` (public) vs `top_private_ips` (loopback/private) contract in its served description, and the vendored `swagger.yaml` tracks upstream v2.69.3.

### Breaking changes
- (none) — a description string and a vendored spec file only. Every tool keeps its name, parameters, defaults and tier membership, and every call behaves exactly as in 1.12.1; `top_private_ips` is an additive response field that already flowed through the passthrough.

## [1.12.1] - 2026-11-15

### What changed
- **`npg_get_waf_event_rules` now documents the upstream credential redaction introduced in NPG 2.69.2.** The description states that a matched rule value whose variable names a credential comes back as `'[redacted]'` with the variable name kept, so a caller reading the tool surface knows an empty-looking value is deliberate upstream masking rather than a missing field, and does not try to recover a token from `rules[].data`. Description rewritten (426 → 458 chars, inside the 460 `DESC_LEN` budget) with no change to the tool's parameters, return shape or request path — this was a contract-visibility fix, not a behaviour change in the wrapper.
- **Vendored `swagger.yaml` re-synced to upstream NPG v2.69.2** (byte-identical to `v2.69.2:api/internal/handler/swagger.yaml`, sha256 `f95dbebc…`; the diff against the previous vendored copy is the version line only), keeping the checked-in spec in step with the release this wrapper tracks. No paths were added, removed or re-scoped.
- **`tool-schemas.yaml` regenerated** from `main.py` so the generated reference carries the updated description; no other generated content changed.
- Verified at commit `2cd3da3` against the disposable test stack with a **HEAD-pinned local image** (`local/npg-mcp:2cd3da3@sha256:664834b5dcbf0fe46c275e4fe33418602445988860ea5aad593866621ac8bb39`, in-container `main.py` sha256 `38c2f581…` and `client.py` sha256 `2f491830…` byte-identical to the checkout — the stale published `npg-test-mcp` image was deliberately not used as evidence): the served surface over HTTP `:8082` reports 320 tools / 320 unique with `npg_get_waf_event_rules` carrying the new 458-char description, and a 20-tool regression sample across proxy/WAF/logs/dashboard/certs/users/DNS/access/catalog returned `success: true` with the result cap firing correctly on `npg_list_waf_rules` (72,395 → 64,313 chars).
- The redaction itself is **not observable on the disposable stack** (0 proxy hosts, 0 WAF events, so no stored `rules[].data` to inspect); what is verified is the part the wrapper owns — the served description. The masking happens upstream.
- Release gates: AST parse OK with **320** decorated tools, no duplicate names, all `npg_`-prefixed; `ruff check .` clean; `mypy npg_mcp/` clean; `pytest` **731 passed**; `regenerate_all_docs.py --check` exit 0 (all prose rules and `DESC_LEN` pass, longest 460); `static_preflight.py` 320/320 unique (only 2 pre-existing low-severity `npg_get_logs` enum findings); `.env.example` tier counts match `tier_allowed()` (read 145 / standard 273 / full 320 — unchanged, this release adds no tool).

### What's new
- No new tools or parameters. `npg_get_waf_event_rules` now advertises the NPG 2.69.2 redaction contract (`'[redacted]'` for credential-named variables, name preserved) in its served description, and the vendored `swagger.yaml` tracks upstream v2.69.2.

### Breaking changes
- (none) — description text and a vendored spec file only. The tool surface stays at 320 tools with identical names, parameters, defaults and tier membership, and every call behaves exactly as in 1.12.0.

## [1.12.0] - 2026-11-13

### What changed
- **`npg_get_logs` now forwards the upstream `as_of` pin, so `sort_by=timestamp` pages are stable.** Upstream NPG v2.69.1 (#373) sorts `sort_by=timestamp` by request time rather than creation time, and that sort is no longer cursor-paged upstream: `next_cursor` comes back empty and any supplied `cursor` is ignored, so pages advance by `page`/`offset`. The response carries a `data.as_of` snapshot instant (RFC3339); sending it back on later pages pins the time window so rows cannot shift underneath a caller that is paging through a live log stream. The tool forwards the value verbatim to `GET /api/v1/logs` (a blank string is omitted, matching the wrapper's blank-means-unset convention) and the upstream `400 invalid as_of: want an RFC 3339 time` surfaces unchanged, so a malformed value is rejected rather than silently ignored.
- **Vendored `swagger.yaml` re-synced to upstream NPG v2.69.1** (byte-identical to `v2.69.1:api/internal/handler/swagger.yaml`, sha256 `abfaee1e…`), keeping the checked-in spec in step with the release this wrapper tracks. No paths were added, removed or re-scoped.
- **Paging tests added** for the new sort semantics (`tests/test_list_pagination.py`), covering the `as_of` parameter being present/forwarded and the offset-page path for `sort_by=timestamp`.
- Verified at commit `11d15bc` against the disposable test stack with a **HEAD-pinned local image** (`local/npg-mcp:11d15bc@sha256:0e6c20fe4105f72e85b9845dcefd4c811cf3ae2c74723b9725884ec4f3012ac6`, in-container `main.py` sha256 identical to the checkout, not the stale published `npg-test-mcp` image): `npg_get_logs(sort_by=timestamp)` returns `data.as_of` with no `next_cursor`, a pinned `as_of` taken from page 1 is echoed verbatim on page 2, an invalid `as_of` returns the upstream `400` (proving the value is forwarded), and the default `npg_get_logs()` path returns no `as_of` key at all — unchanged.
- Release gates: `ruff check .` clean, `mypy npg_mcp/` clean, `pytest` **731 passed**, `regenerate_all_docs.py --check` exit 0 (320 tools, all prose rules and `DESC_LEN` pass, longest 460), and `.env.example` tier counts match `tier_allowed()` (read 145 / standard 273 / full 320 — unchanged, this release adds no tool).

### What's new
- `as_of` parameter on `npg_get_logs` (RFC3339, optional) — take the value from page 1's `data.as_of` and send it back on later pages to keep a `sort_by=timestamp` listing stable across `page`/`offset` requests. Omit it and the call behaves exactly as before (24h default window, cursor paging for the default/`created_at` sort).
- `LogListResponse.as_of` is now documented as part of the log-listing response, alongside the existing `logs`/`total`/`page`/`next_cursor` fields.

### Breaking changes
- (none) — the parameter is additive and defaults to unset; `npg_get_logs()` with no arguments is byte-identical to the previous release, and the existing cursor-paged default sort is untouched. Only callers that already ask for `sort_by=timestamp` see different (now stable) paging, matching upstream v2.69.1.

## [1.11.0] - 2026-11-12

### What changed
- **`NPGClient` now retries idempotent requests from one place.** The new `_request_with_retry()` owns the single retry loop and all six verbs route through it (`get`, `post`, `put`, `delete`, the text/bytes download paths and file upload), replacing three duplicated GET retry loops that had drifted apart. GET/PUT/DELETE replay on `502`/`503`/`504`, on `429` (honoring a numeric `Retry-After`, clamped to 10s so a long rate-limit window cannot stall the worker) and on the transport errors `ConnectError`/`ReadTimeout`/`WriteTimeout`, for up to `_MAX_RETRIES = 2` extra attempts with 0.5s/1.0s exponential backoff. POST **and** file upload are deliberately excluded — creates and uploads are not idempotent, so replaying them could create duplicate resources or double an upload, whereas a replayed PUT/DELETE converges on the same state. Before this release a transient 502 from the NPG API surfaced to the caller as a plain failure on every mutating tool, with no retry and nothing in the response telling the caller the request may have been safe to re-issue.
- **A retried DELETE that already landed is no longer reported as failed.** When the first DELETE succeeded server-side but its response was lost, the replay answers `404`; that replay-time 404 is now logged as "already deleted" and returned as `None`, so a delete that did complete is not reported as an error the caller might then chase. A first-attempt 404 still surfaces normally.
- **The response transform is now a parameter, not three copies.** `parse="json"|"text"|"bytes"` on the shared loop replaces the separate GET-with-text and GET-with-bytes code paths, which keeps the download tools (`npg_download_log_file`, `npg_download_backup`, `npg_get_certificate_download`) on the same retry and logging behaviour as every other call. `json` still maps `204`/empty bodies to `None`.
- **Bulk tools now carry a per-entry playbook hint.** A shared `_entry_error()` attaches `error` **plus** the static `hint` to every per-item failure in `npg_bulk_apply_certificate`, `npg_bulk_delete_proxy_hosts`, `npg_bulk_set_proxy_hosts_enabled`, `npg_bulk_update_proxy_hosts`, `npg_bulk_get_proxy_host_full` and `npg_bulk_import_proxy_hosts`, giving a partial batch the same status→playbook mapping (`_error_result`) a single-tool failure has always exposed — 401/403 token scope, 404 missing id, 409 conflict, 429 rate limit, 5xx upstream, transport and input-validation guidance is no longer lost exactly where per-entry guidance matters most. Hints are fixed strings keyed on the client's own sanitized `NPG API returned HTTP <status>` prefix and never derived from upstream response bodies, so adding them cannot leak API error text. `npg_bulk_get_proxy_host_full` reuses its section-level hint for host-level failures, and `npg_bulk_import_proxy_hosts` keeps the status-aware hint `npg_create_proxy_host` already produced instead of flattening it into a generic string.
- **Descriptions updated in the same commits as the signature-visible behaviour:** the four bulk tools that gained `hint` now advertise `error+hint` per entry, and the new diagnosis tool ships with a description that names the silent-no-op checks it detects (required by the publish `validate` gate, since a new tool is a signature change).
- **Tool surface 319 → 320** (read 144 → 145, standard 272 → 273, full 319 → 320; destructive unchanged), synced in `.env.example`, both READMEs, `tool-schemas.yaml` and the `tests/test_health.py` / `tests/test_toolsets.py` / `tests/test_result_cap.py` pins.
- **The diagnosis tool's permission entry is a hand-reviewed override, not a harvest result.** Its section paths are built at runtime by `_proxy_host_section_paths()`, so the AST harvester cannot see which permission areas the tool touches; the `("proxy:read", "waf:read")` entry lives in the generator's `MANUAL_OVERRIDES` table (next to the same treatment already given to `npg_bulk_export_proxy_hosts`) so a regeneration cannot silently widen it to permission-free. `scripts/derive_tool_permissions.py --check` reports 320 tools mapped, 0 unresolved.
- Verified at commit `86b66c8` against the disposable test stack with a **HEAD-pinned local image** (`local/npg-mcp:86b66c8@sha256:48e01f5320901ad555d5584e9d58fdf021de089a5c1ebb0c14b59cbd967b19f6`, all 8 `npg_mcp/*.py` sha256-identical to the checkout — the stale published `npg-test-mcp` image on port 8082 was deliberately not used as evidence): the diagnosis tool returns 0 findings on a clean host, a correctly attributed 1 critical / 3 warning / 1 info set on a deliberately broken host, honours `sections=[...]` subsetting, treats `expand=true` as cap-lift only, and degrades to 3 `section_unavailable` warnings (no criticals) on a missing host — with container logs showing GET-only traffic. A regression sample of 8 unrelated read tools passed. The throwaway host was deleted (stack back to 0 hosts).
- Release gates: AST parse OK with **320** decorated tools and no duplicate tool/function names, `ruff check .` clean, `mypy npg_mcp/` clean, `pytest` **729 passed**, `regenerate_all_docs.py --check` exit 0 (320 tools, all prose rules and `DESC_LEN` pass, longest 460), `derive_tool_permissions.py --check` in sync, and `.env.example` tier counts match `tier_allowed()` (read 145 / standard 273 / full 320).

### What's new
- `npg_get_proxy_host_diagnosis(host_id, sections=None, expand=False)` — `GET`-only **derived** diagnosis of one proxy host: runs the same 11 section GETs as `npg_get_proxy_host_full` and returns `data.findings[]` (`{severity, check, section, detail}`, ranked critical → warning → info), `data.counts`, `data.sections_checked` and `data.sections_failed`. It encodes the silent-no-op rules documented in the skills: disabled host; `ssl_enabled` with an *explicitly empty* `certificate_id` (an absent key means a default cert was auto-assigned and is never a fault); empty `forward_host` or `forward_port=0` on an `http` host; `waf_use_global=true` while per-host WAF values differ from the create defaults (the per-host columns are ignored at config-generation time); challenge enabled without `site_key`/`has_secret_key`; blank challenge type; geo whitelist with no countries (critical) or blacklist with none (warning); `uri_block` enabled with no rules; rate limit enabled with no `requests_per_second`; bot filter enabled with every mode false; fail2ban enabled with empty `fail_codes`; and stored `waf_enabled=true` while the effective `waf` section reports false (a stale config — run `npg_sync_proxy_hosts`). Absent inputs never escalate, and an unfetchable section becomes one `section_unavailable` warning so a partial diagnosis is visible rather than silent. Use it *before* hand-interpreting section payloads; keep `npg_get_proxy_host_full` for the raw view (`expand` here only lifts the result cap).
- Automatic retry for idempotent requests — every GET/PUT/DELETE (and the download paths) now survives a transient 5xx, a 429 with `Retry-After`, or a dropped connection without the caller re-issuing it. No new tool; applies to the existing surface.
- Per-entry `hint` playbook on bulk failures — a failed entry in any bulk tool now tells the caller what to check next (token scope, missing id, conflict, rate limit, upstream 5xx), matching the single-tool failure envelope.

### Breaking changes
- (none) — all three changes are additive: one new tool, a retry layer, and one extra `hint` key on already-failing entries. No tool was renamed, removed or retyped, no parameter was changed or re-defaulted, and the `read` tier keeps its GET-only contract (the diagnosis reader joined it, 144 → 145). Callers that key on `success`/`error`/`result` are unaffected.

## [1.10.0] - 2026-11-08

### What changed
- The wrapper now tracks upstream NPG **v2.69.0**: four tools were added for the release's new endpoints, `instance_name` was admitted into the `npg_update_system_settings` kwargs whitelist, and `swagger.yaml` was refreshed from upstream tag `v2.69.0` (+221/−1 lines) — the only new paths are `/instance`, `/log-rules` and `/log-rules/{proxyHostId}`, and nothing was removed or re-scoped. The tool surface moved **315 → 319** (read 141 → 144, standard 268 → 272, full 315 → 319, destructive unchanged at 47), synced in `.env.example`, both READMEs and the `tests/test_health.py` / `tests/test_toolsets.py` / `tests/test_result_cap.py` pins; annotations/tier gates were re-derived, not hand-edited.
- **Per-host access-log collection rules are now managed end to end through MCP** — previously an operator had to reach the API directly. `npg_list_log_rules` returns every non-stream proxy host with its rules in one call, `npg_get_log_rules` reads one host, and `npg_update_log_rules` replaces one host's rule set. The endpoint is a **full replace**: an omitted list skips nothing, so `npg_update_log_rules(host_id)` is how you clear rules, and the tool builds all four lists explicitly rather than trusting omitted-key semantics. Limits are enforced by upstream (≤50 entries per list, each `skip_paths` entry ≤256 bytes) and rules apply immediately — no `npg_sync_proxy_hosts` needed. Upstream still always stores lines that NPG itself blocked, and fail2ban keeps counting every line.
- `npg_get_instance` deliberately carries **no permission requirement** (`permission_map.py` maps `GET /api/v1/instance` to the permission-free set, matching upstream's self/public route): it is the one version/identity probe that still answers when a narrowly scoped token 403s everywhere else, which is what makes `npg_get_stack_features`-style diagnosis possible under `NPG_TOOL_SCOPE_FILTER`. `nginx_version` is reported as absent (not empty) when it cannot be read.
- `instance_name` (upstream v2.69.0: trimmed, ≤32 characters, no control characters, `""` clears it) was added to the `npg_update_system_settings` kwargs whitelist and to its description. Without the whitelist entry the strict kwargs validator rejected the field outright, so an operator could not name an instance through MCP at all; the value is read back through `npg_get_instance` or `npg_get_system_settings`.
- **Description accuracy pass (11 tools)** after the upstream sync, correcting claims that contradicted the real signatures/upstream models: `npg_get_proxy_host` now explains that `waf_effective {enabled, mode}` is what nginx actually runs once `waf_use_global` is resolved while the stored per-host `waf_*` columns are only the requested values; `npg_get_system_settings` states plainly that the object has **no** server name / timezone / locale (and points at `npg_get_instance` instead of leaving the caller guessing); `npg_update_proxy_host_uri_block` documents the real rule shape (`{id, pattern, match_type, description, enabled, exception_ips}`) and the difference between a rule's own `exception_ips` (≤100, that rule only) and the block-wide list; `npg_import_proxy_host` / `npg_bulk_import_proxy_hosts` document `skip_nginx` (default `true` — run `npg_sync_proxy_hosts` afterwards); `npg_create_dns_provider` marks `credentials` optional for route53 (AWS default credential chain); `npg_get_logs` names `sort_by` / `sort_order`; `npg_test_acme` names its optional `dns_provider_id`; `npg_detect_telegram_chats` says one of `bot_token` **or** `channel_id` instead of implying bot_token is always required; `npg_create_sso_provider` drops the false "client_secret required" claim; `npg_update_sso_provider` lists the `callback_base_url` / `enabled` / `allow_jit` parameters it has always accepted; `npg_upload_restore_backup` shows `encoding` as optional (default `base64`); `npg_create_auth_provider` documents that `provider_url` may be omitted for Docker-backed providers; `npg_post_log` marks `log_type` optional (default `access`).
- **Scope-filter regression fixed before release.** Regenerating `npg_mcp/permission_map.py` for the new tools dropped the hand-added `("proxy:read", "waf:read")` entry for `npg_bulk_export_proxy_hosts` and replaced it with an **empty tuple** — which the scope filter reads as "permission-free", so with `NPG_TOOL_SCOPE_FILTER=1` a logs-only token would have been served a full proxy-host config export. The tool's section paths are built at runtime by `_build_export_bundle()`, so the AST harvester cannot see them; the reviewed entry now lives in the generator's `MANUAL_OVERRIDES` table (next to the other runtime-path tools) so a regeneration cannot erase it, and `tests/test_scopefilter.py::test_manual_overrides_are_reflected_in_the_map` fails if the committed map ever drifts from that table. Proof at `27b0398`: `is_exposed` is `False` for `logs:read` and for `proxy:read` alone, `True` for `proxy:read + waf:read`, `waf:*` and `*`, and `select_exposed({"…export…", npg_get_logs, npg_list_log_rules}, ("logs:read",))` returns only the two log tools.
- Verified at commit `f136a85` against the disposable test stack with a **HEAD-pinned local image** (`local/npg-mcp:f136a85@sha256:349fe827580e65e4a5436cedca22225fe05e0af74da1e4756a27d4ae9a71547c`, in-image `main.py`/`upstream_models.py` sha256-identical to `git show HEAD:` — the stale published `npg-test-mcp` image on port 8082 was deliberately not used as evidence): **29/29 live MCP checks pass**, covering the four new tools, an `instance_name` set → `npg_get_instance` read-back → restore round trip, strict rejection of an unknown kwargs key, log-rules set/read/clear on a disposable host, the five description-changed tools, 12 unrelated regression reads and a disposable proxy host that was created and deleted with no leftovers. The permission-map fix at `27b0398` is covered by the unit gates below (its behaviour is `TOOL_PERMISSIONS` data plus `scopefilter` logic — no server round trip is involved).
- Release gates: `ruff check .` clean, `mypy npg_mcp/` clean, `pytest` **668 passed**, `regenerate_all_docs.py --check` exit 0 (319 tools, all prose rules and `DESC_LEN` pass, longest 460), `derive_tool_permissions.py --check` in sync (319 tools mapped, 0 unresolved), and `.env.example` tier counts match `tier_allowed()` (read 144 / standard 272 / full 319).

### What's new
- `npg_get_instance` — `GET /api/v1/instance`: what the NPG instance reports about itself (`version`, `nginx_version`, `instance_name`), permission-free so it answers even with a narrowly scoped token. Use it for version checks and instance identity.
- `npg_list_log_rules` — `GET /api/v1/log-rules`: every non-stream proxy host with its access-log collection rules (`proxy_host_id`, `domain_names`, `enabled`, `skip_all`, `skip_statuses`, `skip_methods`, `skip_paths`, `updated_at`), so a fleet-wide view no longer needs one call per host.
- `npg_get_log_rules(host_id)` — `GET /api/v1/log-rules/{proxyHostId}`: one host's rules; a 404 means no such host.
- `npg_update_log_rules(host_id, skip_all, skip_statuses, skip_methods, skip_paths)` — `PUT /api/v1/log-rules/{proxyHostId}`: replace a host's rules (full replace; ≤50 entries per list, `skip_paths` prefixes ≤256 bytes). Lines NPG blocks are always stored and fail2ban still counts every line. Applies immediately.
- `npg_update_system_settings(kwargs={"instance_name": "..."})` — name an instance (≤32 chars, `""` = none) and read it back with `npg_get_instance`.
- `swagger.yaml` now documents upstream NPG **v2.69.0**, including the `Instance` and log-rule schemas (`skip_all` / `skip_statuses` / `skip_methods` / `skip_paths`).

### Breaking changes
- (none) — every addition is additive: four new tools, one new kwargs key, one swagger refresh and description-only edits. No tool was renamed, removed or retyped, no parameter default changed, and the `read` tier keeps its GET-only contract (the three new log-rules/instance readers joined it, 141 → 144). Deployments pinning `NPG_TOOL_LEVEL=standard` or `full` see a larger surface (272 / 319); `NPG_TOOL_SCOPE_FILTER` behaviour is unchanged for every tool except `npg_bulk_export_proxy_hosts`, which is correctly gated again rather than newly restricted.

## [1.9.0] - 2026-11-06

### What changed
- `npg_create_certificate` now exposes the upstream **v2.67.0** certificate key-type selector: a new optional `key_type` (`rsa2048` | `ec256` | `ec384`) is added to the request body **only when the caller provides it**, so an omitted value still reaches the API as an absent field and the upstream default (`rsa2048`) applies. Before this release the parameter did not exist at all, so an ECDSA certificate could not be requested through MCP — the wrapper silently always produced RSA-2048 for Let's Encrypt. Upstream semantics, per the v2.67.0 spec: only `letsencrypt` honours `ec256`/`ec384` (ECDSA P-256 / P-384) and **keeps that key type on every renewal**; `selfsigned` and `custom` stay `rsa2048`; the value is case-insensitive and an unknown value is a `400` regardless of provider.
- `npg_create_certificate`'s `description=` was rewritten in the same commit as the signature change (required by the publish `validate` gate): it now lists the three providers with `letsencrypt` as the default, names `key_type` and its three values, states that only `letsencrypt` honours the ECDSA options and keeps them on renew, and tells the caller to omit the parameter for the upstream default. It also drops the old "Let's Encrypt only" framing so the tool reads as the general certificate-request entry point it actually is.
- The committed `swagger.yaml` was still the upstream **2.66.0** spec; it is now synced from upstream tag `v2.67.0` (+43/−10 lines, documentation artefact only — no runtime code path reads it). Besides the new `key_type` on both `Certificate` and `CreateCertificateRequest`, the refresh documents upstream behaviour the wrapper now sits in front of: proxy-host upstream creates answer **`409`** when another host's upstream already uses the requested block name, a cloned host's copied upstream gets a name derived from the clone's id (and the clone is rolled back if nginx refuses its config), and the filter-subscription cap moved from 25 000 entries **per list** to whatever the shared **100 000** total leaves, with the new `source_entry_count` reporting how many entries a truncated list had.
- No MCP-layer code changed beyond that one parameter: the tool surface stays at **315 tools** (read 141 / standard 268 / full 315, destructive 47), so no tier-count or `.env.example` update was needed.
- Verified at commit `3c66b85` against the disposable test stack with a **HEAD-pinned local image built from that exact commit** (`local/npg-mcp:3c66b85@sha256:d7356d0cdffb7ef6e0f55312dee2f6f9746641a4f564868a2f695e6075f06fa9`, `main.py`/`client.py` sha256-identical to the checkout — the stale published `npg-test-mcp` image on port 8082 was deliberately not used as evidence): **33/33 MCP-layer checks pass**. `key_type` is present and optional in the served schema (description 443 chars), `ec256` on a `selfsigned` request is accepted and stored as `rsa2048` upstream, a create **without** `key_type` still works, an invalid `key_type` surfaces upstream's own `400`, and 12 unrelated read tools plus a full create → update → get → delete proxy-host round trip (including the `_mutate_result` shape) show no regressions.
- Release gates on `3c66b85`: AST parse OK with 315 decorated tools and 0 duplicate tool/function names, `ruff check .` clean, `mypy npg_mcp/` clean, `pytest` **667 passed**, `regenerate_all_docs.py --check` exit 0 (315 tools in sync across `tool-schemas.yaml`/`README.md`/`README.ko.md`, all prose rules and `DESC_LEN` pass, longest 460), and `.env.example` tier counts match `tier_allowed()` (read 141 / standard 268 / full 315).

### What's new
- `npg_create_certificate(key_type=...)` — request an ECDSA certificate end to end: `rsa2048` (upstream default), `ec256` (ECDSA P-256) or `ec384` (ECDSA P-384). Pair it with `provider="letsencrypt"` to actually get an ECDSA key; `letsencrypt` keeps the chosen key type across renewals, and other providers stay on `rsa2048`. Omit it to inherit the upstream default. No new tool: the surface stays at 315.
- The bundled `swagger.yaml` now describes upstream NPG **v2.67.0**, including the upstream `409` on duplicate upstream-block names, clone-time upstream renaming plus rollback-on-invalid-config, and the 100 000-entry shared filter-subscription cap with `source_entry_count`.

### Breaking changes
- (none) — `key_type` is a purely additive optional parameter with no default value sent on the wire (omitted ⇒ upstream `rsa2048`, byte-identical request to the previous release). No tool was renamed, removed or moved between tiers, and no other parameter was retyped or defaulted differently.

## [1.8.0] - 2026-11-04

### What changed
- The tool-verb harvest behind `ToolAnnotations` and the shared result-cap target set now **follows delegated calls into private module-level helpers** (`toolsets._tool_verbs()`). `npg_bulk_export_proxy_hosts` builds each host bundle through the helper extracted from `npg_export_proxy_host`, so a verb-less harvest would have classified it as non-read-only and dropped it out of the `expand=` target set — exactly the regression `tests/test_result_cap.py` fails on. Only `_`-prefixed helpers are followed (never tool-to-tool calls, so no recursion) and helper cycles are guarded by a `seen` set, so a future refactor that moves a route into a helper cannot silently flip a read-only tool's hints.
- Delete-family response shape is now **structurally enforced instead of reviewed by hand**. `tests/test_delete_response_shape.py` (new, 231 lines, pure AST — no server, no network) derives the delete family from `_tool_verbs()` (every tool whose only client verb is `delete`), asserts each one returns `_mutate_result(data, "<message>")`, and fails loudly if a broken decorator/verb parser selects fewer than 30 tools (vacuity guard) or if the `npg_mcp.toolsets` parser and its own independent decorator parse disagree. The single legitimate exemption — `npg_bulk_delete_proxy_hosts`, which answers one row per requested host — lives in an asserted `_PER_HOST_DELETE_RESULTS` frozenset, so a stale entry fails instead of silently widening the hole. The `{"success": true, "data": null}` shape had shipped three times (`npg_delete_proxy_host_geo`, `npg_delete_proxy_host_challenge`, `npg_end_user_sessions`), and it is invisible to the API and to transport-level checks.
- `_mutate_result`'s docstring now records the contract those tools depend on (`NPGClient.delete()` returns `None` for a 204, so a raw `{"success": True, "data": data}` return surfaces `data: null`); documentation-only.
- Tier counts moved with the two new tools: standard **266 → 268**, full **313 → 315** (read unchanged at 141, destructive unchanged at 47), updated in `.env.example`, both READMEs and the `tests/test_toolsets.py` / `tests/test_result_cap.py` / `tests/test_health.py` pins. Annotations after the change: 147 read-only, 47 destructive, 192 idempotent, 304 open-world across 315 tools.
- Verified at commit `354155f` against the disposable test stack with a **HEAD-pinned local image** (`local/npg-mcp:354155f`, `main.py`/`permission_map.py`/`toolsets.py` sha256-identical to the checkout; the stale published `npg-test-mcp` image on port 8082 was deliberately not used as evidence): 19/19 live JSON-RPC checks for `npg_bulk_update_proxy_hosts` (schema, annotations, 2-host write, partial-update proof, unknown-key rejection before any write, dedupe, 50-id cap, bogus-UUID isolation, single-host map regression, `NPG_DRY_RUN=1` body preview, sync, cleanup) plus bulk-export and unrelated read-tool regression sweeps.
- Release gates on `354155f`: `ruff check .` clean, `mypy npg_mcp/` clean, `pytest` **667 passed** (629 before this release), `regenerate_all_docs.py --check` exit 0 (315 tools, all prose rules and `DESC_LEN` pass, longest 460), and `.env.example` tier counts match `tier_allowed()` (read 141 / standard 268 / full 315).

### What's new
- `npg_bulk_export_proxy_hosts` — exports up to **20** proxy hosts' full configs in one call (fleet disaster recovery / migration): `host_ids` (required, deduped on the URL-encoded id in first-seen order) plus an optional `sections` subset of `host`, `rate_limit`, `bot_filter`, `security_headers`, `upstream`, `geo`, `challenge`, `fail2ban`, `cloud_blocking`, `waf`, `uri_block` (omit = all). Returns `{success, data: {<host_id>: {success, bundle, sections_failed}}, hosts_failed}`; each bundle feeds `npg_import_proxy_host` unchanged. A host whose core `host` section fails counts as failed and lands in `hosts_failed` while unconfigured sub-sections stay in `sections_failed`, so one bad host never aborts the batch. Read-only, annotated `readOnlyHint=true` / `idempotentHint=true`, permission areas `proxy:read` + `waf:read`, and it carries `expand: bool = False` so the shared result cap applies and `expand=true` lifts it. Fan-out is bounded (≤16 host workers × ≤8 section GETs = ≤128 in-flight calls).
- `npg_bulk_update_proxy_hosts` — applies **one field set to many proxy hosts** (max 50 ids) in a single call: `fields` is keyed by `npg_update_proxy_host` **MCP parameter names** and translated through `_PROXY_HOST_UPDATE_FIELD_MAP`, which was hoisted out of the single-host tool so a field is added in exactly one place (`tests/test_bulk_update.py::test_field_map_matches_update_signature` pins it to that signature). Partial-update semantics come from the upstream endpoint, so omitted host fields stay untouched. Unknown keys, empty `fields`, an all-`None` body and >50 ids are rejected **before any PUT**, so a typo cannot half-apply a fleet change; duplicates are deduped and the envelope is `{success, data: [{host_id, success, result|error, hint}], hosts_failed}`. `skip_nginx` defaults to `true` (run `npg_sync_proxy_hosts` once afterwards), `NPG_DRY_RUN=1` previews each PUT, and the tool is annotated `idempotentHint=true` / `destructiveHint=false` (PUT-only route) in the standard tier. `ddns_remove_provider` is deliberately absent from the map — it is a PUT *query* parameter on the single-host tool and irreversible.
- Annotation/tier bookkeeping for both tools is derived, not hand-maintained: `npg_mcp/permission_map.py` gained `proxy:read`+`waf:read` (export) and `proxy:write` (update) entries.

### Breaking changes
- (none) — both tools are additive; no existing tool was renamed, removed or retyped and no parameter default changed. Deployments that pin `NPG_TOOL_LEVEL` see a larger surface (standard 268, full 315) because both new tools live outside the name-based `read` tier (unchanged at 141).

## [1.7.2] - 2026-11-04

### What changed
- `npg_list_audit_logs` **silently ignored its `page` parameter**: the tool forwarded `page=` straight to `GET /api/v1/audit-logs`, but that route reads only `limit` and `offset`, so every "page" came back as the first page's rows and paging through the audit log from MCP was impossible. The tool now converts `page` client-side to `offset = (page - 1) * limit` (page size falls back to 50 when `limit` is omitted or not positive) and sends only `limit`/`offset` upstream. Invalid input fails closed before any request: a `page` of 0 is rejected with `page must be >= 1 (page numbers start at 1)` (negative values are caught earlier by the shared `_validate_query_int` guard), and passing `page` together with `offset` is rejected with `pass either page or offset, not both` instead of silently ignoring one of them.
- `npg_end_user_sessions` returned `{"success": true, "data": null}` on success, because the API answers `204 No Content` with an empty body — callers could not distinguish a successful force-logout from a tool that lost the response. It now returns a `message` (`Ended all sessions for user <id>`) through the shared `_mutate_result` helper, matching the other delete-family tools; the helper also keeps `NPG_DRY_RUN=1` working by surfacing the dry-run payload as `data`.
- Both tools' `description=` values were updated in the same commit as the behaviour change: `npg_list_audit_logs` now states that the API reads only `limit` (default 50, max 100) and `offset`, that `page` is converted and is mutually exclusive with `offset`, and lists the remaining filters; `npg_end_user_sessions` states `REQUIRED: user_id`, that the API answers 204 with no payload so the tool returns a message, and the follow-up verification tool.
- Regression tests added/updated: `tests/test_end_user_sessions.py` (new — 204 body yields the message shape with no `data: null`, IDs containing a slash are path-encoded, a missing `user_id` is a clean error) and `tests/test_list_pagination.py` (extended — `page` → `offset` arithmetic including the default 50 page size and first page = offset 0, `page=0` clean error, `page` + `offset` conflict clean error, all asserting no HTTP call is made on rejection).
- Verified at this commit against the disposable test stack with a **HEAD-pinned local image** (`local/npg-mcp:01af82b`, `main.py`/`client.py`/`toolsets.py`/`resultcap.py` byte-identical to the checkout — the stale published `npg-test-mcp` image on port 8082 was deliberately not used as evidence): 60/60 checks pass, including exact page-window slicing (page N == `snapshot[(N-1)*limit : N*limit]` for limit 2/3/5), `page` == `offset` equivalence, disjoint consecutive windows, an empty past-the-end page, and the message-shaped `npg_end_user_sessions` result for two throwaway users. The stale 8082 image reproduced **both** defects on the same data (`page=1` == `page=2`, `data: null`), confirming the fixes were real and not a test-data artefact.
- Release gates on this commit: `ruff check .` clean, `mypy npg_mcp/` clean, `pytest` 629 passed, `regenerate_all_docs.py --check` exit 0 (313 tools, all prose rules and `DESC_LEN` pass), `.env.example` tier counts match `tier_allowed()` (read 141 / standard 266 / full 313).

### What's new
- (none) — no new tools, endpoints or parameters; the surface stays at 313 tools and both fixed tools keep their existing signatures. The only behavioural additions are the two `page` validation errors and the message-shaped result.

### Breaking changes
- (none) — no tool renamed, added or removed, no parameter retyped or defaulted differently, no tier-membership change. `npg_list_audit_logs(page=...)` now actually pages (it previously returned page 1 regardless), and a caller that passed `page` and `offset` together now gets a clean error instead of having its input partially ignored.

## [1.7.1] - 2026-11-04

### What changed
- The committed `swagger.yaml` was still the NPG **2.65.4** spec while the code and tool descriptions already targeted **2.66.0**, so any swagger-driven gap analysis against this repo under-reported the release's upstream changes (the four `/traffic/*` endpoints and the new settings/credential fields were invisible in the committed spec). It is now synced from upstream tag `v2.66.0`: +232/-5 lines covering the `GET /traffic/{summary,timeseries,realtime,export}` paths with their `Traffic*` schemas, `GlobalSettings.worker_shutdown_timeout`, `Route53Credentials.use_default_credentials` plus the masked response field, the SSO `group_claim` `maxLength: 64`, and the challenge/dashboard documentation clarifications. Documentation artefact only — no runtime code path reads it.
- Three DNS-provider tool descriptions now document the **route53 `use_default_credentials`** credential shape (`{use_default_credentials: true}` = AWS SDK default credential chain, no static keys; sending keys alongside it is a 400), which upstream added in v2.66.0 and which the tools accepted but never advertised: `npg_create_dns_provider`, `npg_update_dns_provider`, `npg_test_dns_provider`. `npg_create_dns_provider`'s description was additionally rewritten in the standard imperative / `REQUIRED:` style used by the rest of the surface, with the per-provider credential shapes (cloudflare `{api_token}`, ionos `{api_key_prefix, api_key}`, route53 key pair or default chain) spelled out. Descriptions stay under the 460-char `DESC_LEN` cap (438 / 288 / 447 served chars).
- Tool **signatures** are untouched by the description work, so no parameter, type, default or tier moved: the surface remains 313 tools (read 141 / standard 266 / full 313, destructive 47) and the CI description-sync gate sees no signature change.
- Verified at this commit against the disposable test stack with a **HEAD-pinned local image** (`local/npg-mcp:8437722`, container `main.py`/`toolsets.py` sha256 identical to the checkout — the stale published `npg-test-mcp` image was deliberately not used as evidence): 42/42 live MCP checks pass, including route53 create with `use_default_credentials` → 201 + persisted `true`, the contradictory-keys 400 (`route53 takes no access key with use_default_credentials`), update/get/delete round-trip, credential masking, and 10 unrelated tools showing no regressions.
- Release gates on this commit: `ruff check .` clean, `mypy npg_mcp/` clean, `pytest` 621 passed, `regenerate_all_docs.py --check` exit 0 (tool-schemas/README/README.ko in sync at 313 tools, all prose rules and `DESC_LEN` pass), and `.env.example` tier counts match `tier_allowed()`.

### What's new
- (none) — no new tools, endpoints or parameters; the exposed surface is unchanged at 313 tools. The `swagger.yaml` bundled in the repo now describes the same upstream NPG v2.66.0 API the tools are written against.

### Breaking changes
- (none) — documentation- and description-only release: no tool renamed, added or removed, no parameter retyped, no default changed, no tier-membership change.

## [1.7.0] - 2026-11-03

### What changed
- `npg_update_settings` **could not set `worker_shutdown_timeout`**, the nginx setting NPG v2.66.0 adds (seconds an old worker waits for its in-flight connections before exiting; `0` = wait for every connection, max `86400`, omitted = `240`). The field is part of upstream `UpdateGlobalSettingsRequest`, but it was missing from `TOOL_KWARGS_WHITELIST` in `npg_mcp/upstream_models.py`, so the client-side strict check rejected the call with `ValueError: npg_update_settings: unknown field(s) ['worker_shutdown_timeout']` before any HTTP request — the only workaround was `strict=false`, i.e. exactly the silent-noop risk the whitelist exists to prevent. The key is now whitelisted (with a `# v2.66.0` note) and `npg_update_settings`'s `description=` names the field, its range and the `0` semantics in the same commit.
- A regression test (`tests/test_kwargs_whitelist.py::test_global_settings_v2_66_worker_shutdown_timeout_accepted`) mirrors the existing v2.51 whitelist case and pins both `240` and the meaningful `0` value, including a mixed dict with `keepalive_timeout`.
- Four new upstream `GET /api/v1/traffic/*` endpoints (NPG v2.66.0's per-host traffic analytics) had **zero MCP coverage**. Bridged as read-only tools in a new `# ── Traffic ──` section right after `# ── Dashboard ──`, all requiring `dashboard:read`: `npg_get_traffic_summary` (response bytes + requests per proxy host with each host's percentage, `start`/`end`, optional `proxy_host_id` via the timeseries/export siblings), `npg_get_traffic_timeseries` (`start`/`end`/`proxy_host_id` — host UUID, the literal `unclassified`, or omit — bucketed at 5min/hour/day), `npg_get_traffic_realtime` (fixed last 3 minutes in 10s buckets plus 30s average rates; deliberately no `start`/`end`), and `npg_get_traffic_export` (CSV).
- `npg_get_traffic_export` calls `c.get_text(...)`, not `c.get(...)`: the route serves `text/csv` and `client.get()` unconditionally calls `resp.json()`, which would raise on a non-JSON body. It returns `{"success": True, "data": "<csv text>"}` following the `npg_download_log_file` / `npg_get_metrics` precedent, and its description says the payload is CSV, not JSON.
- All four tools declare `expand: bool = False` (so the shared result cap applies and `expand=true` lifts it — enforced by `tests/test_result_cap.py`'s read-only drift guard) and end their descriptions with the standard cap hint; every description stays under the 460-char `DESC_LEN` cap.
- Description drifts left by v2.66.0 behaviour were corrected: `npg_verify_challenge` now documents **404 = proxy_host_id not found** (the endpoint used to answer 500 for an unknown host), `npg_create_sso_provider` / `npg_update_sso_provider` document `group_claim` as **max 64 chars** (longer is now a 400 instead of a 500), and `npg_get_dashboard_stats` now states that without `proxy_host_id` only global rollup rows come back while an ID returns only that host's rows.
- Generated artefacts were refreshed in the same commit: `npg_mcp/permission_map.py` regenerated from NPG's route registry (the four `/traffic/*` routes map to `dashboard:read`; 313 tools), `tool-schemas.yaml` + `README.md` + `README.ko.md` regenerated by `regenerate_all_docs.py`, and the new `Traffic` section registered with that generator's category map so the READMEs gain a `Traffic | 4 tools` row (29 categories).
- Tier counts moved with the four read-only tools: read **137 → 141**, standard **262 → 266**, full **309 → 313** (destructive unchanged at 47), updated in `.env.example`, both READMEs and the `tests/test_toolsets.py` / `tests/test_result_cap.py` / `tests/test_health.py` pins.
- Verified end to end against the local test stack (NPG v2.66.0 API) with a **HEAD-pinned local image** — `local/npg-mcp:69933f957b9fd09379c42ab8b87214c30f8355be`, not the stale published test image: 313 tools served, all four traffic tools returning live data (summary 288 bytes / 8 requests, timeseries hour point, realtime 10s buckets, CSV export containing the probe host) after driving requests through `npg-test-proxy`, `worker_shutdown_timeout=120` accepted and reflected by `npg_get_settings` then restored to `0` (out-of-range `99999` rejected upstream with the documented 400), `npg_verify_challenge` surfacing the new 404 for an unknown host, and an SSO create/delete round-trip with a 64-char `group_claim` plus the 65-char 400 path. 23/23 live checks passed.
- Release gates on this commit: 313 tools with no name changes, tier counts match `tier_allowed()` (read=141 / standard=266 / full=313, destructive 47), `ruff check .` clean, `mypy npg_mcp/` clean, `pytest` 621 passed, docs `--check` exit 0 (460-char cap, longest 460), permission map in sync at 313 tools.

### What's new
- `npg_get_traffic_summary` — per-proxy-host traffic totals (response bytes, requests, percentage of the window total) for the last 24 h by default or an explicit RFC3339 window.
- `npg_get_traffic_timeseries` — the bucketed traffic series (bytes + requests per point, `resolution` 5min/hour/day) for all hosts, one host UUID, or the literal `unclassified` bucket.
- `npg_get_traffic_realtime` — live last-3-minutes traffic in 10s buckets with 30s average rates.
- `npg_get_traffic_export` — the same per-host figures as CSV text for spreadsheets.
- `worker_shutdown_timeout` is now settable through `npg_update_settings` (0 = wait for every connection, max 86400).

### Breaking changes
- (none) — all four tools are additive read-only GETs; no tool was renamed, retyped or removed, no parameter changed type, and no default changed. `npg_update_settings` accepts one previously-rejected kwargs key, so calls that used to fail client-side now reach the API. Deployments that pin `NPG_TOOL_LEVEL` see a larger surface (read 141, standard 266, full 313) because the new tools are read-tier.

## [1.6.0] - 2026-11-02

### What changed
- A deployment could only narrow its tool surface by tier (`NPG_TOOL_LEVEL`), which knows nothing about the API token it actually holds — a monitoring token scoped to reads still received every write tool it would only ever get `403`s from, wasting context and inviting dead-end tool calls. A new `npg_mcp/scopefilter.py` adds **opt-in scope-aware filtering** (`NPG_TOOL_SCOPE_FILTER`, default off): when enabled, the server exposes only the tools the configured `NPG_API_TOKEN` can actually call, i.e. the tier manifest **intersected** with the token's grant. It is applied in `main()` immediately after `toolsets.configure_toolset`, so the exposed count reported by `/health` is the narrowed one and a hidden tool is never listed or callable.
- The grant is resolved **once at boot**, from two endpoints in order: `GET /api/v1/api-tokens` (needs the literal `apitoken:read`) matching the row whose `token_prefix` the configured token starts with, with a fallback to `GET /api/v1/auth/me`, whose `effective_permissions` is what NPG enforces per request. The fallback is not cosmetic — a UI-created token can only carry `*` or one of the 15 legacy scopes, and NPG checks token scopes by exact string, so a scoped token always `403`s on the token list; without the fallback the filter could only ever fail open.
- Scope matching mirrors upstream `APIToken.HasPermission` exactly: a tool is exposed only when **every** permission its routes need is covered by `*`, the identical string, or an `area:*` family wildcard. Legacy scopes are **not** widened into other areas and `write` does not imply `read` — that expansion applies to *roles*, not tokens (verified live: a `read_only` token reaches proxy/certificate/waf/logs/settings/backup reads and `403`s on redirect/access/authprovider/dnsprovider/ddns/audit/dashboard/user/role).
- **It fails open on every uncertainty**, because hiding a tool that would have worked is worse than showing one that returns `403` — a hidden `npg_create_*` removes the only path that makes a feature exist. Both introspection endpoints failing (403/timeout/transport error), no row matching the token prefix, more than one matching row (ambiguity), an unset `NPG_API_TOKEN`, or an empty/unparseable permissions array all leave the full tier manifest intact, log at `WARNING`, and record the reason in `hidden_by_scope.reason`. Tools carrying no permission annotation are never hidden, so a newly bridged upstream endpoint cannot disappear silently.
- Because the snapshot is taken at boot, changing the token's scopes in the NPG UI requires an MCP restart to change the surface — documented rather than papered over with a per-request re-check, which would have put an API round-trip in front of every `tools/list`.
- The tool → permission map is **generated, not hand-maintained**: `npg_mcp/permission_map.py` (309 tools) is derived by `scripts/derive_tool_permissions.py` from NPG's own route-authorisation registry (`api/internal/middleware/permissions.go`), chosen because only 26 of the 318 swagger operations carry permission annotations. The five runtime-composed tools whose routes the registry cannot see are reviewed in `MANUAL_OVERRIDES` with a reason each, and the generator reports stale override entries.
- `npg_get_stack_features` now reports what the filter did: `hidden_by_scope` carries `enabled`/`applied`/`reason`/`snapshot`/`source`/`token_prefix`/`stored_permissions`/`granted_scope_count`/`hidden_count`/`hidden_tools`/`exposed_count`/`manifest_before`/`unmapped_tool_count`, and is `null` when the filter is off. The tool is mapped to zero permissions so the filter can never hide the one tool that reports on the filter, and its `description=` was updated in the same commit to name the new field.
- `tests/test_scopefilter.py` (29 tests) pins the behaviour: scope-matching semantics including the exact-string and `area:*` cases, every fail-open path, the tier ∩ grant intersection, the `hidden_by_scope` payload, the zero-permission exemption for the reporting tool, and two invariants — every registered tool must have a permission-map entry (so the map cannot fall behind the tool surface) and every mapped permission must be one NPG actually defines.
- Documented in the same commit: `NPG_TOOL_SCOPE_FILTER` added to the env tables in `README.md`/`README.ko.md` and to `.env.example` (with the boot-snapshot and fail-open rules), a new "Scope Filtering" README section explaining the two introspection paths, the exact-match semantics and the boot-restart requirement, plus the two new modules in the project-structure listing.
- Verified on the isolated test stack against a HEAD-pinned local image (`local/npg-mcp:307e8a7@sha256:cd895e0d…`, image and checkout file hashes proven identical; the published `npg-test-mcp` image was explicitly not used as evidence), 37/37 checks: filter off = 309 tools with all annotations, filter on with a `*` token = 309 identical, `read_only` token = 114, `proxy:read` token = 28, `read` tier ∩ grant = 106, unset and invalid token fail open to 309, a scope-hidden tool answering `Unknown tool` with zero side effects, `hidden_by_scope` listing exactly the 195 hidden tools, plus a full create→get→update→delete round-trip and 24 regression reads. Test stack left pristine; prod never touched.
- Release gates on this commit: 309 tools with 0 duplicates and 0 tool-name changes, tier counts unchanged (read=137 / standard=262 / full=309), `ruff check .` clean, `mypy npg_mcp/` clean, `pytest` 620 passed, docs `--check` exit 0 (460-char description cap), and the permission-map drift check in sync at 309 tools.

### What's new
- `NPG_TOOL_SCOPE_FILTER` — new env var (default `0`, off; truthy `1`/`true`/`yes`/`on`) that narrows the exposed tool surface to what the configured API token can actually call, on top of `NPG_TOOL_LEVEL`. Off by default, in which case the manifest, tool count and tiers are exactly as before.
- `npg_mcp/permission_map.py` — generated tool → NPG permission map covering all 309 tools, and `scripts/derive_tool_permissions.py` — its generator, which reads NPG's route registry, applies the reviewed `MANUAL_OVERRIDES`, and fails on stale overrides or unmapped tools.
- `hidden_by_scope` on `npg_get_stack_features` — the boot snapshot as data (token prefix, granted scopes, the exact hidden tool names, and why the filter failed open if it did), so a restricted server can always report what it hid.
- No new tools: the surface stays at 309 tools with the same names, and the tiers are unchanged at read=137 / standard=262 / full=309.

### Breaking changes
- (none) — the filter is off by default and changes nothing when off: no tool or parameter was renamed, retyped or removed, no default or auth/config requirement changed, and the tier counts are unchanged. `npg_get_stack_features` gains an additive `hidden_by_scope` key (always `null` while the filter is off). Deployments that enable `NPG_TOOL_SCOPE_FILTER` do accept a narrower surface by design, and must restart the MCP container after changing the token's scopes in the NPG UI.

## [1.5.0] - 2026-11-02

### What changed
- Read-only tool results were unbounded. A single call could return hundreds of kilobytes of compact JSON — the bundled cloud-provider catalogue alone ships ~700 KB of IP ranges — which blows through a client's context window and, worse, is what an agent actually ends up reasoning over. A new `npg_mcp/resultcap.py` caps every read-only result at `NPG_MAX_RESULT_CHARS` (default `65536` compact-JSON characters), applied post-registration in `main()` right after `toolsets.annotate_tools` so validation still runs against each tool's real signature.
- The reduction is **boundary-only**: trailing array items are dropped (binary-searched against the array's own serialized size, so one measure per round), oversized string values are clamped with an `... [clamped N chars]` marker across a falling budget ladder, and JSON text is truncated only as a last resort. Nothing is ever cut mid-structure or mid-string, so what a client receives is always complete, parseable JSON. Under-cap results are returned byte-for-byte identical with no `truncated` key.
- Over-cap results gain a sibling `truncated` object — `total_chars`, `returned_chars`, `omitted_items`, `clamped_strings`, and a `hint` derived from the tool's own signature (it names the exact narrower parameters that tool really has: `limit`/`offset`/`sections`/`lines`, or says it has no paging parameters, and always offers `expand=true`). The two base64 payload tools (`npg_download_backup`, `npg_get_certificate_download`) additionally warn that a shortened payload cannot be decoded.
- `npg_list_cloud_providers` defaulted to the full upstream payload with every CIDR inline. It now projects each provider to `id`/`slug`/`name`/`region`/`enabled` plus a derived `ip_range_count`, and clips `description` to 160 chars — a 2000-CIDR provider drops 38 KB → 338 B. `compact=false` returns the untouched upstream objects byte-for-byte (verified by live equality against a raw `GET` of the same endpoint), so nothing is renamed, re-ordered or lost on that path. Compaction runs before slicing, so `paging` metadata still reports the true total.
- Warning/validation blocks were repeated verbatim across sibling tools, so the same 300–400 character paragraph existed in four to eight descriptions at once — inflating every `tools/list` response and creating drift risk when one copy was edited. Seven shared blocks (confirm-DNS re-lookup and 400/403/409 handling, paginated-list paging metadata/zero-arg, MCP-side limit/offset slicing, log-autocomplete q/limit filtering, bulk per-item failure isolation, strict `kwargs` validation, global partial-update omitted-field semantics) now live only in a canonical tool, with the 29 registered siblings carrying a short pointer ("... same as `npg_update_settings`").
- A new `tests/test_description_cross_refs.py` guard pins the dedup: for each `SHARED_BLOCKS` entry the canonical tool must still carry the block, every listed sibling must cross-reference instead of repeating, no unlisted tool may start repeating the block again, and no description may reference a tool name that does not exist (0 dangling `npg_*` refs).
- `tests/test_result_cap.py` (400 lines) pins the cap end-to-end: env parsing and clamping, every reduction path, the derived hint, `expand` lifting the cap, the exempt-tool path, idempotent double instrumentation, and two coverage gates — every `readOnlyHint` tool must declare `expand: bool = False`, and no mutating tool may grow one.
- Verified on the isolated test stack against a HEAD-pinned local image (`local/npg-mcp:a42d22c@sha256:07b633e7…`, image and checkout file hashes identical), not the stale published image: 309 tools served with all 309 descriptions byte-identical to the checkout, all 7 shared blocks present only in their canonical tools with all 29 siblings pointing at them, exactly 5 short repeated sentences (the intended pointers), 0 dangling refs, every `REQUIRED:` param still named, 39 live read calls across families green, and the three documented validation paths behaving as described.
- Release gates on the release commit: 309 tools with 0 duplicates and 0 tool-name changes, `ruff check .` clean, `mypy npg_mcp/` clean, `pytest` 591 passed, docs `--check` exit 0 (460-char description cap, longest 460), tier counts match `tier_allowed()` (read=137 / standard=262 / full=309).

### What's new
- `npg_get_stack_features` — a new zero-argument, report-only, read-tier tool that tells an agent what the deployed NPG release actually serves before it plans a workflow. Ten optional feature families are probed with one GET each: Cloudflare-tunnel state/connections, global fail2ban, global WAF, challenge, GeoIP (flags), plus counts of SSO providers, DNS providers, cloud providers, DDNS records and notification channels.
- Per-family isolation is the tool's core contract: each probe runs in its own `try/except`, so a permission-scoped API token (403), a family absent from the bridged release (404) or a transport failure comes back as `readable: false` + `http_status` as **report data**, never as a failed tool call. It returns `families_probed`/`families_readable`/`unreadable_families` and `report_only: true`, and it deliberately does not hide, filter or gate any other tool — the surface is identical whether or not the probed families are configured.
- `NPG_MAX_RESULT_CHARS` (new env var, default `65536`, clamped to `[1024, 8000000]`, invalid values fall back with a warning) with a per-call `expand: bool = False` escape hatch on all 141 capped read-only tools — one call returns the complete payload. `npg_download_log_file` keeps its own 256 KB cap instead of the generic one.
- `compact: bool = True` on `npg_list_cloud_providers` — the built-in catalogue is now cheap by default (derived `ip_range_count` instead of the CIDR sets), with `compact=false` for full fidelity. Same route, same tool, same tier: one switch rather than a second tool.
- Tool surface: 309 tools (was 308) with the new stack-features probe; tiers move to read=137 / standard=262 / full=309 (each +1).

### Breaking changes
- Read-only tool results larger than `NPG_MAX_RESULT_CHARS` (default 65536 compact-JSON characters) are now truncated by default. Callers that relied on receiving a complete payload in one call must pass `expand=true` (or page with the parameters named in the `truncated.hint`). Under-cap results are unchanged.
- The default response of `npg_list_cloud_providers` no longer contains the full `ip_ranges` CIDR sets, `created_at`/`updated_at` and the untruncated `description` — each row now carries `id`/`slug`/`name`/`region`/`enabled` + `ip_range_count` and a 160-char `description`. Pass `compact=false` for the previous byte-for-byte payload, or `npg_get_cloud_provider` for one provider in full.
- No tool was removed or renamed and no parameter was renamed or retyped; the only signature change is the additive `expand` parameter on read-only tools and the additive `compact` parameter on `npg_list_cloud_providers`. No auth or config requirement changed — `NPG_MAX_RESULT_CHARS` is optional and defaults preserve prior behaviour for small payloads.

## [1.4.5] - 2026-11-02

### What changed
- `NPG_TOOL_LEVEL=read` selected tools by name prefix alone (`^npg_(get|list|view|download|check|detect)`), and that prefix is a naming convention rather than proof of behaviour. Three probing tools matched it while issuing a POST or writing to the instance, so an agent deployed with the "must not mutate NPG state" tier could still mutate state (or ship a credential to a third party). `npg_mcp/toolsets.py` now carries a documented `_READ_TIER_DENYLIST` that `tier_allowed()` consults, so the read tier exposes 136 tools instead of 139.
- `npg_check_log_archive` is now excluded from the read tier: its body is `POST /system-settings/log-files/archive/check`, which runs a write test (mount type, size, marker, probe) against the archive directory.
- `npg_detect_telegram_chats` is now excluded from the read tier: its body is `POST /notification-channels/detect-telegram-chats`, an outbound call to the Telegram Bot API carrying the caller's bot token.
- `npg_check_backup_restore` is now excluded from the read tier: it is GET-routed but creates a throwaway backup row, lists it, then deletes it — a transient DB write the verb check cannot see. This closes the gap where `_READONLY_DENYLIST` covered the annotation but `tier_allowed()` never consulted it.
- Excluding was chosen over renaming: a rename is a breaking change for every MCP client and for the hundreds of tool descriptions that cross-reference tool names by exact string.
- The two denylists are now explicitly distinct and documented as such — `_READ_TIER_DENYLIST` governs tier exposure, `_READONLY_DENYLIST` governs the `readOnlyHint` annotation.
- Tier counts propagated in the same commit: `.env.example`'s `NPG_TOOL_LEVEL` comment block and the env-var row plus Toolset Levels table in both `README.md` and `README.ko.md` now read 136 (was 139); `standard` (261) and `full` (308) are unchanged.
- 4 new regression tests in `tests/test_toolsets.py`: every denylist entry must match the read-name regex and exist in `main.py`, each entry must be absent at `read` but present at `standard`/`full`, and `test_read_tier_has_no_mutating_verbs` now fails any future `check_*`/`detect_*` tool whose body issues a mutating verb — the class of bug this release fixes cannot silently return.
- Verified on the isolated test stack against a HEAD-pinned local image (`local/npg-mcp:e2f7ff8e@sha256:96d5f316…`, container `main.py`/`toolsets.py` sha256 identical to the checkout), not the stale published image, using fresh `verify-*` fixtures: `read` = 136 with all three tools absent from `tools/list` and answering `Unknown tool` on call, `standard` = 261 and `full` = 308 with all three present and callable (archive check `status=ready`, backup-restore `status=passed`, telegram detect → structured upstream 400), `readOnlyHint=false` for all three, and 5 unrelated read tools unaffected. Edge cases covered: upper-cased and invalid `NPG_TOOL_LEVEL` fall back to 136/308 as documented.
- Release gates on the release commit: 308 tools with 0 duplicates, `ruff check .` clean, `mypy npg_mcp/` clean, `pytest` 508 passed, docs `--check` exit 0 (460-char description cap, longest `npg_bulk_import_proxy_hosts` at 460), tier counts match `tier_allowed()` (read=136 / standard=261 / full=308).

### What's new
- The `read` toolset tier now actually honours its documented contract: it contains no tool that writes to NPG or performs an outbound credentialed call, and a regression test enforces that for any `check_*`/`detect_*` tool added in future.
- `_READ_TIER_DENYLIST` is a new, self-documenting extension point in `npg_mcp/toolsets.py` — each entry carries the reason it is excluded, so the next `check_*`/`detect_*` probe with a mutating body only needs one documented line.
- No new tools: the surface stays at 308 tools with the same names.

### Breaking changes
- At `NPG_TOOL_LEVEL=read`, three tools are no longer exposed or callable: `npg_check_log_archive`, `npg_detect_telegram_chats`, `npg_check_backup_restore`. Read-only deployments that relied on them must raise `NPG_TOOL_LEVEL` to `standard` or `full`. Nothing else changes — no tool or parameter was renamed or removed, no default, auth or config requirement changed, and `standard` (261) and `full` (308) are unchanged.

## [1.4.4] - 2026-11-01

### What changed
- `swagger.yaml` (the bundled upstream API reference tracked in this repo) was synced from NPG **2.65.3** to **2.65.4**. The file is now byte-identical to the upstream v2.65.4 tag (`sha256 f2c72ff6…`), so the spec shipped with the server no longer lags the API the tools are written against.
- The `POST /challenge/verify` operation — the endpoint behind `npg_verify_challenge` — was corrected in the spec to the contract the tool has implemented since v1.4.3: request body `required: [token]` (the phantom `solution` property is gone), with `proxy_host_id` (uuid, "selects the config") and `challenge_reason` documented. The 200 response now documents that a **rejected** CAPTCHA comes back as `success: false` with `error`/`score`, and that a success carries the bypass `token` plus `expires_at`/`expires_in`; `400` (malformed body / bad `proxy_host_id`) and `503` (challenge not enabled or no CAPTCHA configured) are now described. Previously the spec advertised the wrong request shape, so anyone reading it instead of `tool-schemas.yaml` was steered into the exact bug fixed in v1.4.3.
- Exploit-rule exclusion operations had their error contracts tightened in the spec: `400` now reads "Host or rule ID missing **or not a valid ID**" (matching the upstream UUID validation), and the per-host exclusion paths gained the `404 Proxy host not found` response they already returned. The rule-not-found `404` wording was simplified to "Proxy host or rule not found".
- File hygiene: the spec now ends with a trailing newline instead of `\ No newline at end of file`.
- No server code changed in this release. Re-confirmed on the release commit: 308 tools with 0 duplicates, `ruff check .` clean, docs `--check` exit 0 (including the 460-char description cap, longest `npg_bulk_import_proxy_hosts` at 460), and tier counts read=139 / standard=261 / full=308 matching `tier_allowed()`.

### What's new
- No new tools, parameters or capabilities — this is a reference-spec sync only. The tool surface stays at 308 tools, same names, same tiers (read=139 / standard=261 / full=308), and every tool behaves exactly as in 1.4.3.
- The bundled `swagger.yaml` now documents the per-host CAPTCHA verification contract (`proxy_host_id`, `challenge_reason`, rejected-token `success: false`) that `npg_verify_challenge` actually implements, so spec readers and tool callers agree.

### Breaking changes
- (none) No tool, parameter, default, auth or config requirement changed.

## [1.4.3] - 2026-11-01

### What changed
- `npg_verify_challenge` sent a phantom `solution` field that does not exist in upstream `model.VerifyCaptchaRequest` (`{token, proxy_host_id, challenge_reason}`), and never sent `proxy_host_id`. The request therefore always resolved the **global** CAPTCHA config: every host that had its own CAPTCHA keys got HTTP 503 `Challenge is not enabled` even though its per-host challenge config was live. The body now mirrors the upstream model exactly — `token` (required), `proxy_host_id`, `challenge_reason` — and `proxy_host_id` is sent as a raw string (no percent-encoding) so the service's `if req.ProxyHostID != ""` branch selects the per-host config.
- The same tool reported a **rejected** CAPTCHA as a successful call. Upstream answers a failed verification with HTTP 200 `{"success": false, "error": "CAPTCHA verification failed", ...}`, and the tool used to wrap that in `{"success": true, "data": {...}}`. It now returns an envelope `success: false` with the upstream message, keeping the full upstream payload under `data`.
- `npg_update_proxy_host_challenge` was missing three fields of upstream `ChallengeConfigRequest`: `secret_key`, `page_message` and `theme`. Without `secret_key` no CAPTCHA could be configured through MCP at all (`has_secret_key` stayed false, so every verification returned 503 `Challenge is not configured`). All three are optional and `None`-defaulted, so the tool remains a partial update — omitted fields are never written.
- Both `description=` strings were rewritten in the same commit as the signature changes, as the publish workflow's description-sync gate requires (`npg_verify_challenge` 407 chars, `npg_update_proxy_host_challenge` 431 chars, under the 460-char cap).
- 12 new regression tests in `tests/test_challenge_verify_config.py` pin the verify request body (including "`solution` is never sent"), the client-side empty-token rejection, the upstream-`success:false` envelope mapping, the three new challenge-config fields, partial-update behaviour and the route. Full suite: 503 passed.
- `tool-schemas.yaml` regenerated for the new parameters. This was needed because the docs drift gate compares tool *names* only, so a parameter-only change is invisible to `--check` and would otherwise have shipped stale parameter documentation.
- Verified on the isolated test stack (NPG 2.65.4) against a HEAD-pinned local image `local/npg-mcp:452f340@sha256:7a2a26fb…` — not the stale published image. 21/21 checks passed on a throwaway host with its own Turnstile challenge config: schema checks (3 verify params, no `solution`), `secret_key` persisted (`has_secret_key: true`), `page_message`/`theme` round-tripped, a `theme`-only call left `challenge_type`/`has_secret_key`/`page_message` untouched, verify **without** `proxy_host_id` → 503 `Challenge is not enabled` (global config, as expected), verify **with** `proxy_host_id` → HTTP 200 plus a 64-char bypass token (`expires_in: 86400`), a rejected CAPTCHA → envelope `success: false` with `data.error`, and an empty token → client-side rejection with no API call. The throwaway host was deleted and confirmed gone afterwards.

### What's new
- `npg_verify_challenge` can now verify a CAPTCHA against a **per-host** challenge config via `proxy_host_id` (previously impossible from MCP), and can tag the verification with `challenge_reason` (`bot_filter` / `geo_restriction`), which upstream records on the issued bypass token and in the challenge log.
- `npg_update_proxy_host_challenge` can now fully configure a CAPTCHA: `secret_key` (the missing piece that made verification impossible), plus the challenge-page `page_message` and `theme` options.
- No new tools: the surface stays at 308 tools, same names, same tiers (read=139 / standard=261 / full=308).

### Breaking changes
- `npg_verify_challenge` no longer accepts `solution` — drop it from any call and pass the CAPTCHA provider response as `token`. The parameter never reached the API (upstream has no such field), so removals only fix validation errors; verification behaviour improves. Callers that relied on `{"success": true}` for a rejected CAPTCHA must now check `success: false` (and may read `data.error`).

## [1.4.2] - 2026-10-31

### What changed
- `npg_update_proxy_host`'s `description=` advertised SSL toggling and stream configuration, but its signature could not accept them: `ssl_enabled`, `proxy_type` and the eight `stream_*` params (`stream_listen_host`, `stream_listen_port`, `stream_protocol`, `stream_ssl_preread`, `stream_accept_proxy_protocol`, `stream_send_proxy_protocol`, `stream_proxy_connect_timeout`, `stream_proxy_timeout`) were unreachable. Any agent following the published description hit a Pydantic validation error (`npg_update_proxy_host() got an unexpected keyword argument`), and there was no other way to switch an existing host to stream proxy mode or toggle its SSL through the MCP surface. All 10 are now real parameters wired into the existing param→API field map (50 params served, up from 40).
- The same `ssl_enabled` gap was closed on `npg_update_proxy_host_simple` (9 params served), so the simple/advanced pair stays consistent.
- The `description=` of all three changed tools was rewritten in the same commit as the signatures, as the publish workflow's description-sync gate requires: `npg_update_proxy_host` now names the stream surface explicitly, `npg_update_proxy_host_simple` lists `ssl_enabled`, and `npg_update_cloud_provider` states the upstream update contract (`region` and `slug` are create-only; `enabled` is a real update field) instead of implying every creation field is updatable.
- `npg_mcp/upstream_models.py` now records why the `npg_update_cloud_provider` kwargs whitelist is correct: `PUT /cloud-providers/{slug}` binds upstream `model.UpdateCloudProviderRequest`, not `CreateCloudProvider` — the swagger `$ref` is stale. The static preflight scan had twice reported `enabled` there as a phantom field; the comment stops that false positive from recurring.
- 11 new regression tests in `tests/test_proxy_host_update_ssl_stream.py` pin the reachable parameter sets, the param→body mapping (including `ssl_forced`→`ssl_force_https`), the partial-update no-op behaviour, and description↔signature agreement. Full suite: 491 passed.
- `tool-schemas.yaml` regenerated. It was stale for all three tools — the docs drift gate compares tool *names* only, so a parameter-only change is invisible to `--check` and would otherwise have shipped parameter documentation missing 10 params.
- Verified on the isolated test stack (NPG on 192.168.0.140) against a HEAD-pinned local image `local/npg-mcp:a7b0fd7@sha256:7c5266ef…`, not the stale published image — target identity proven by comparing the container's installed `main.py` sha256 with the workspace file at HEAD. 21/21 fix-claim checks passed on fresh `verify-` fixtures: `ssl_enabled` toggled false→true→false with each step confirmed by an independent GET, all nine `proxy_type`/`stream_*` values round-tripped exactly (`mismatch={}`), a `host_id`-only body remained a strict no-op (unrelated fields survived), wrong-typed arguments were rejected at the schema layer, and `npg_update_cloud_provider` flipped `enabled` false→true while `region` stayed unchanged after client-side rejection of `region`/`slug`. Gates: 308 tools, 0 duplicates, ruff + mypy clean, pytest 491 passed, docs `--check` exit 0 including the 460-char description cap, tier counts read=139 / standard=261 / full=308, 5 unrelated read-only tools called without regression. All fixtures and the throwaway container were deleted afterwards.
- Verification also surfaced three upstream-semantics observations that are *not* MCP-layer bugs and are not fixed here: switching `proxy_type` back from `stream` to `http` additionally requires `forward_scheme="http"` in the same call (upstream rewrites the stored scheme to `tcp` for stream hosts), `stream_listen_port` range validation is lazy (an `http` host stores an out-of-range port silently; only a stream host rejects it), and `npg_list_cloud_providers` reports `paging: "unexpected upstream shape"` when upstream returns JSON `null` for an empty collection (cosmetic, pre-existing).

### What's new
- `npg_update_proxy_host` can now switch an existing host between HTTP and stream proxy modes (`proxy_type`) and configure stream listeners (`stream_listen_host`, `stream_listen_port`, `stream_protocol`, `stream_ssl_preread`, `stream_accept_proxy_protocol`, `stream_send_proxy_protocol`, `stream_proxy_connect_timeout`, `stream_proxy_timeout`) — configuration that previously required hand-crafted API requests.
- `npg_update_proxy_host` and `npg_update_proxy_host_simple` can now toggle `ssl_enabled` on an existing host, matching what both descriptions had already promised.
- No new tools: the surface stays at 308 tools, same names, same tiers (read=139 / standard=261 / full=308).

### Breaking changes
- (none) No tool, parameter, or default was renamed or removed. Every added parameter is optional and `None`-defaulted, so omitted fields are still left unchanged — existing calls behave identically.

## [1.4.1] - 2026-10-31

### What changed
- `npg_create_sso_provider`'s signature now accepts the five parameters its own `description=` had advertised: `allowed_email_domains`, `allowed_emails`, `group_claim`, `required_group`, `default_role_id`. All five are optional and are written to the `POST /api/v1/sso-providers` body only when provided (conditional body building, so omitted fields stay omitted). Any agent following the published description previously hit a Pydantic validation error — `npg_create_sso_provider() got an unexpected keyword argument`.
- Measured impact of the pre-fix behaviour while verifying: the previously published image served a 7-property schema (0 of 5 advertised params) and, on a call passing all five, returned `success: true` while silently dropping 4 of 4 security fields (`allowed_email_domains`, `allowed_emails`, `required_group`, `default_role_id` came back as `[]` / `""` / `null`). This was silent data loss on an access-control surface, not just a cosmetically stale description. The fixed build serves all 5 (12 properties) and a live create persists every value exactly, confirmed by an independent `npg_list_sso_providers` read-back.
- The tool's `description=` was rewritten in the same commit as the signature change (431 chars) and now states the auth gate explicitly: `(email OR domain) AND required_group`; no allowlist means nobody can sign in. It also notes `client_secret` is required for most IdPs and that `default_role_id` must be an existing role UUID.
- 8 new regression tests in `tests/test_sso_provider_create.py` pin the parameter set, the conditional body mapping, and description↔signature agreement. Full suite: 480 passed.
- `tool-schemas.yaml` regenerated in a follow-up commit (f84c2c0) for the new parameters. This was needed because the docs drift gate compares tool-schemas.yaml by tool *name set* only, so a parameter-only change is invisible to `--check` and would otherwise ship stale parameter documentation silently.
- Committed `swagger.yaml` synced to upstream NPG v2.65.3 (3-line diff; no route or request-struct change, so no MCP surface change beyond the fix above).
- Verified on the isolated test stack against a HEAD-pinned local image (`local/npg-mcp:f84c2c0`), not the stale published image: target identity proven by comparing the container's installed `main.py` sha256 with the workspace file at HEAD; 12/12 checks pass, edge cases clean (empty arguments, empty lists, 64-char `name` cap rejection, unicode / special characters / IDN values, wrong-type arguments, missing optional params). Gates: 308 tools, 0 duplicate names, docs `--check` exit 0 including the 460-char description cap, tier counts read=139 / standard=261 / full=308, 5 unrelated tools called without regression.
- Verification also surfaced an upstream constraint that is *not* an MCP-layer bug and is not fixed here: `group_claim` longer than 64 characters makes both `POST` and `PUT /api/v1/sso-providers` return HTTP 500 `{"error":"Operation failed"}` although swagger declares no `maxLength` (64 chars works, `required_group` accepts 250). Reproduced with raw HTTP and the MCP layer bypassed, so the tools pass the value through faithfully; failure is atomic (no partial row). Filed as an upstream suspicion for the pipeline to verify and report.

### What's new
- `npg_create_sso_provider` can now create SSO providers that actually restrict access by email domain (`allowed_email_domains`), by explicit email allowlist (`allowed_emails`), by a named OIDC group claim (`group_claim`, default `groups`), by a required IdP group (`required_group`), and can grant a specific existing role to auto-provisioned users (`default_role_id`) — all previously only reachable by hand-crafting the API request.
- No new tools: the surface stays at 308 tools, same names, same tiers.

### Breaking changes
- (none) No tool, parameter, or default was renamed or removed; the five added parameters are optional, so existing calls behave identically.

## [1.4.0] - 2026-10-28

### What changed
- `npg_mcp/toolsets.py` gained a derived MCP `ToolAnnotations` layer: `annotate_tools(mcp)`, called once from `main()` before the tier filter, attaches `readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint` plus a derived `title` to every registered tool. Classification is AST-derived from the HTTP verbs each tool body calls in `main.py` (`get`/`get_text`/`get_bytes` = read; `post`/`post_file`/`put`/`delete` = mutating) combined with the existing `DESTRUCTIVE_TOOLS` naming registry — there is no hand-maintained 308-name table. Two documented exception sets: `_READONLY_DENYLIST` (GET routes with side effects — `npg_check_backup_restore` writes and deletes a throwaway backup row) and `_CLOSED_WORLD_TOOLS` (11 closed-catalog reads).
- Annotations are attached by mutating the FastMCP `Tool` objects instead of editing decorator lines, so all 308 `@mcp.tool(name=..., description=...)` decorators stay byte-identical and the AST-driven doc tooling (`regenerate_all_docs.py`, `check_tool_descriptions.py`, the CI description-sync and DESC_LEN gates) keeps parsing them unchanged. Zero signature changes, zero description changes, zero tools added/removed/renamed — tier counts stay read=139 / standard=261 / full=308.
- `ToolAnnotations.model_validate({...camelCase...})` is used rather than kwargs construction: mcp 1.x declares the fields camelCase while mcp 2.x renames them snake_case with camelCase aliases, so alias validation is the only construction valid across the supported `mcp>=1.29,<2` range.
- `tests/test_toolsets.py` gained 15 tests pinning the derivation itself: every tool annotated, every tool body yields route data, destructive ⇒ `destructiveHint`, GET-only ⇒ `readOnlyHint`, mutating routes never read-only, idempotent rules, denylist/closed-world liveness, title derivation, hints reaching the served `tools/list`, plus idempotent and defensive `annotate_tools` behavior.
- README.md / README.ko.md gained a "Tool Annotations" subsection; the `toolsets.py` Project Structure line now mentions annotations.
- Verified on the isolated test stack against a HEAD-pinned local image (`local/npg-mcp:576211b`, label revision = `576211b`): 21/21 live checks (308 tools served, all annotated, hint sets 141/47/185/11, spot semantics, derived titles) plus real tool calls — `npg_get_settings`, fixture `npg_create_proxy_host` → `npg_delete_proxy_host` → 404 confirm — and 7/7 read-tier checks on a second container at `NPG_TOOL_LEVEL=read` (139 tools, all annotated, destructive tools still unlisted and uncallable). Gates: pytest 472 passed, ruff + mypy clean, docs drift `--check` exit 0 (incl. DESC_LEN), `--check-env` tier counts match.

### What's new
- Every tool now carries standard MCP `ToolAnnotations` in `tools/list`: 141 read-only (`readOnlyHint=true`), 47 destructive (`destructiveHint=true`), 185 idempotent reads/`PUT` partial updates, and `openWorldHint=false` for the 11 closed-catalog reads. MCP clients (Hermes, Claude, Cursor) can now filter read-only tools, warn before destructive calls, and batch idempotent ones — with no change to tool execution.

### Breaking changes
- (none) Tool names, descriptions, parameter signatures, and toolset tiers are unchanged; annotations are additive client-facing metadata.

## [1.3.0] - 2026-10-27

### What changed
- `.github/workflows/publish.yml` now publishes multi-arch images (linux/amd64 + linux/arm64) via `docker/setup-qemu-action` + `docker/setup-buildx-action` in a single `docker buildx build --platform linux/amd64,linux/arm64 --push` with the same 3 tags (ver / major.minor / latest). Verified end-to-end against a local OCI registry: manifest index lists both platforms, the arm64 image runs under QEMU (aarch64, 308 tools registered), and the amd64 image wired to the test NPG stack (192.168.0.140) passes a real MCP initialize + tools/list (308 tools) + live read-only tool calls. Dockerfile is already arch-safe (python:3.11-slim, pure-python wheels).
- README.md / README.ko.md updated to document multi-arch image availability.
- Zero MCP-layer changes: tool signatures, descriptions, tiers, and docs tool counts untouched (308 tools in sync, docs drift --check exit 0, pytest 445 passed, ruff + mypy clean at commit a4e1a9ce).

### What's new
- GHCR images are now published for linux/arm64 in addition to linux/amd64 — arm64 hosts can pull `ghcr.io/four2mis/npg-mcp` directly (`docker pull ghcr.io/four2mis/npg-mcp:latest` selects the matching platform automatically).

### Breaking changes
- (none)

## [1.2.0] - 2026-10-24

### What changed
- Upstream NPG v2.65.0 sync. The swagger delta (v2.64.0 → v2.65.0) was the IONOS DNS-provider addition: new `ionos` enum value in the DNS-provider credentials doc (`api_key_prefix` + `api_key`). No route, struct, or signature changes upstream (ops count unchanged 317 → 317), so the MCP tool surface stays at 308 tools with zero signature changes.
- `npg_create_dns_provider` and `npg_test_dns_provider` descriptions now list `ionos` as a valid `provider_type` and document the exact credential shape (`{'api_key_prefix': '...public prefix', 'api_key': '...secret'}`); IONOS is cert-DNS01-capable but explicitly excluded from DDNS updater use (commit dac7438).
- `tool-schemas.yaml` regenerated from source in the same commit (dac7438); committed `swagger.yaml` synced from upstream v2.65.0 (commit f6dfd37).
- Verified (task t_e0237f84) against the isolated test stack: SYNTAX_OK, 308 unique tools, no duplicates, no non-npg names, IONOS present in both descriptions, tool-schemas.yaml in sync, zero signature changes vs 075db2e; a HEAD-pinned local image (local/npg-mcp:f6dfd37) served 308 tools with both IONOS descriptions and live calls (`npg_get_health`, `npg_list_dns_providers`, `npg_list_proxy_hosts`) all succeeded against test NPG 2.65.0.

### What's new
- IONOS is now a supported `provider_type` for DNS-01 certificate issuance, surfaced through the `npg_create_dns_provider` / `npg_test_dns_provider` descriptions (new capability added upstream in NPG v2.65.0; MCP tools already pass `provider_type`/`credentials` through — no param changes needed).

### Breaking changes
- (none)

## [1.1.2] - 2026-10-23

### What changed
- Removed the 4 deprecated alias tools that were marked as exact route+behavior duplicates in v1.1.0 (commit 87288a4). Tool count drops 312 → 308; per-tier counts drop to read=139 / standard=261 / full=308 and the tier-count block in `.env.example` was updated in the same commit.
- Regenerated `tool-schemas.yaml`, `README.md`, and `README.ko.md` from source in the same commit; toolset/dry-run/health tests were updated for the removal (pytest 445/445 passing).
- Verified on the isolated test stack against a local HEAD build (local/npg-mcp:87288a4): server serves 308 tools with all 4 aliases absent, 6/6 sampled MCP tool calls succeed, prose-drift `--check` exits 0 with all 5 rules passing.

### What's new
- (none)

### Breaking changes
- Removed `npg_sync_nginx` and `npg_reload_nginx` — use `npg_sync_proxy_hosts` (single sync+test+reload call).
- Removed `npg_test_nginx` — use `npg_validate_nginx_config`.
- Removed `npg_enable_waf_rule_by_host` — use `npg_enable_waf_rule` (the removed alias called a non-existent `POST /enable` upstream path; the canonical tool enables via `DELETE` on the `/disable` path).

## [1.1.1] - 2026-10-23

### What changed
- Publish workflow doc-drift gate now accepts the Korean category-count unit (N개) in README.ko.md, so the compact bilingual README format no longer trips the CI validate step (commit 773c20a).
- Wrapped 5 over-length assert lines in tests/test_list_pagination.py to satisfy ruff E501; test logic unchanged (commit 7bc8dd1).

### What's new
- (none)

### Breaking changes
- (none)

## [1.1.0] - 2026-10-21

### What changed
- Exposed five previously hidden upstream NPG query capabilities as optional MCP tool parameters, after upstream route/struct review confirmed the API already supports them. All new params are optional with `None` defaults — omitted params hit the API byte-identically to before (no behavior change for existing callers); every signature change carries a description update in the same commit (publish.yml validate gate).
- Tool-surface audit follow-up: marked 5 exact route+behavior duplicate tools as deprecated aliases in their descriptions (commit 7d4ef6f). Canonical picks — `npg_sync_proxy_hosts` over `npg_sync_nginx`/`npg_reload_nginx`, `npg_validate_nginx_config` over `npg_test_nginx`, `npg_enable_waf_rule` over `npg_enable_waf_rule_by_host`. No signatures, routes, tiers, or tool count changed (312 tools throughout); aliases are slated for removal in a later minor release.
- README accuracy pass (commit 56af7e8, both languages): tool naming fixed to `mcp__npg_mcp__*`, dependency pin corrected to `mcp>=1.29.0,<2.0.0`, MCP_TRANSPORT defaults documented (bare process = stdio, Docker image = http), Quick Start now shows explicit env export (`source .env` is NOT auto-loaded — no dotenv dep), added version-pinned image pull and a Development & Testing section.

### What's new
- New capability: `npg_list_proxy_hosts` gained `sort_by` (name|created|updated) and `sort_order` (asc|desc) — server-side proxy host sorting (commit b3cd521).
- New capability: `npg_get_audit_log_api_tokens` gained `limit`/`offset` paging via the `_list_params` helper, so large audit tables can be paged instead of pulled whole (commit d52863d).
- New capability: the 4 log autocomplete tools (`npg_get_log_autocomplete_hosts/ips/uris/user_agents`) gained `q` (substring filter) and `limit` params (commit d296893).
- New capability: `npg_get_certificate_history` gained `certificate_id` (scopes history to one certificate) and `limit` (maps to upstream `per_page`) (commit e6a20a2).

### Breaking changes
- (none — all new parameters are optional; omitted params behave exactly as before)

## [1.0.0] - 2026-10-20

### What changed
- Version-scheme migration: the 0.5.x numbering is retired at 0.5.47. The minor version had been frozen since 0.5.0 while the patch counter grew to 47 (86 releases total since 2026-08-02), so the "0.5.x" label no longer carried any meaning about change size. From this release on, the project follows the user-approved 1.0.x scheme: bug-fix/doc/internal releases bump the patch digit (1.0.0 → 1.0.1), releases that add tools or capabilities — including upstream NPG feature syncs — bump the minor digit and reset the patch (1.0.5 → 1.1.0), and the major digit moves only on deliberate, user-directed exceptions. This release changes version metadata and release automation only; the shipped code is identical to v0.5.47 (commit ef073cd).
- Release-task automation (repo-external, npg-kanban-pipeline.py): the release task template now spells out the patch/minor bump rules and adds a post-push verification leg — poll the `publish.yml` run, confirm tag + release notes exist, and verify the GHCR bare-tag digest match via `verify_ghcr_release.sh` — so a failed/missing publish surfaces in the same run instead of days later.

### What's new
- (none — scheme-migration release; the MCP tool surface is byte-identical to v0.5.47: 312 tools, read=139 / standard=265 / full=312)

### Breaking changes
- (none — no tool, parameter, or configuration changes; existing `0.5.x` image references keep working and `latest` now tracks v1.0.0)

## [0.5.47] - 2026-10-19

### What changed
- Fixed 7 MCP-layer phantom-field / field-mapping bugs found by the static preflight (task t_b191add1), each verified against upstream NPG v2.64.0 Go request structs (svrforum/NginxProxyGuard @ 71fdb608). Class of bug: Go silently drops unknown JSON keys, so callers saw success while nothing was applied (or, worse, unrelated settings were wiped).
- `npg_create_api_token`: body param `expires_at` renamed to `expires_in` (upstream `CreateAPITokenRequest` has no `expires_at`); format `'<n>'+unit` (e.g. `30d`, `1y`, `12h`) or `never`; omitted = never expires.
- `npg_create_user`: removed the `is_active` param — upstream `CreateUserRequest` is `{username, password, role_id, email}` and created users are active immediately. Body no longer sends `is_active`.
- `npg_update_system_settings_logs`: the 3 phantom params (`max_age`/`max_size`/`max_files`) are replaced with the real config fields (`enabled`, `levels`, `exclude_patterns`, `stdout_excluded`). The tool now does READ-MODIFY-WRITE: upstream binds a full-value `SystemLogConfig` struct on PUT, so any partial body writes absent keys as zero values and DISABLES the container log collector. Zero-field calls are rejected; disabling requires explicit `enabled=false`.
- `npg_create_proxy_host` / `npg_update_proxy_host`: removed 4 phantom params (`block_normal`, `block_http`, `cache_template`, `enable_proxy_headers`) — zero occurrences anywhere in upstream v2.64.0 (all .go + swagger.yaml); those body keys were silently dropped by Go.
- `npg_bulk_import_proxy_hosts`: dropped the `block_normal` CSV column (fed the phantom create param); the tool description now lists the exact accepted columns.
- `npg_update_filter_subscription`: removed the `url` param (URL is create-only upstream — every `url` update silently no-oped) and added the 3 real optional params `refresh_type` (`interval`/`daily`/`cron`), `refresh_value` (interval: `6h`/`12h`/`24h`/`48h`; daily: `HH:MM`; cron: cron expression) and `exclude_private_ips`.
- All 7 signature changes carry description updates in the same commit (publish.yml validate gate); `tool-schemas.yaml`, `README.md` and `README.ko.md` regenerated (`--check` in sync); `tests/test_bulk_import.py` updated to assert the phantom body field is absent.

### What's new
- `npg_update_filter_subscription` gained `refresh_type` / `refresh_value` / `exclude_private_ips` — refresh schedules and private-IP exclusion were previously unmanageable through MCP.
- `npg_update_system_settings_logs` gained the only reachable log-collector params (`enabled`, per-container `levels`, `exclude_patterns`, `stdout_excluded`); updates now round out the live config instead of risking disabling the collector.

### Breaking changes
- `npg_create_api_token`: parameter `expires_at` is gone — send `expires_in` (duration string like `30d`/`1y`/`never`) instead.
- `npg_create_user`: parameter `is_active` is gone (upstream always activates new users).
- `npg_create_proxy_host` / `npg_update_proxy_host`: parameters `block_normal`, `block_http`, `cache_template`, `enable_proxy_headers` are gone — they never had any upstream effect.
- `npg_update_filter_subscription`: parameter `url` is gone — the list URL can only be set at create time.
- Bulk-import CSV: the `block_normal` column is no longer routed to the create call (it was always a no-op); CSVs carrying it still import fine with the column ignored.

## [0.5.46] - 2026-10-19

### What changed
- Synced the MCP wrapper with upstream NPG v2.64.0 (commit 68b12f4): the geo / rate-limit / URI-block / trusted IP exception lists now accept **hostname (DDNS domain-name) entries** in addition to IP/CIDR entries, and 5 new DNS-confirm tools were added. `swagger.yaml` re-synced to the v2.64.0 spec (+628 lines).
- Hostname support is exposed on the existing mutating tools as new partial-update params: `allowed_hostnames` on `npg_create_proxy_host_geo` / `npg_update_proxy_host_geo` / `npg_update_global_geo`, `whitelist_hostnames` on `npg_update_proxy_host_rate_limit` / `npg_update_global_rate_limit`, `exception_hostnames` on `npg_update_proxy_host_uri_block` / `npg_update_global_uri_block`, and `global_trusted_hostnames` via the `npg_update_system_settings` kwargs whitelist. Each follows the established partial-update contract — omit = keep the stored list, `[]` = clear.
- `npg_update_system_settings` now whitelists the new `global_trusted_hostnames` kwargs key in `npg_mcp/upstream_models.py`.
- Regenerated `tool-schemas.yaml` + `README.md` + `README.ko.md` after the sync (commit 348a59f): tool-schemas.yaml and both READMEs now cover all 312 tools (Proxy Hosts 45→46, Geo 10→11, Security & WAF 30→31, Settings 11→12, URI Block 6→7); doc drift check exits 0.
- Updated hardcoded unit-test guardrails (`tests/test_health.py`, `tests/test_toolsets.py`) to the new surface: 312 tools, read=139, standard=265, full=312; full pytest suite green (440 passed).
- Verified at commit 68b12f4 against the isolated test stack with a local image pinned to that exact SHA (`local/npg-mcp:68b12f4@sha256:5d7013df…`, task t_a23806a7): a 30-check live sweep passed 30/30 — all 5 new `npg_confirm_*_dns` tools callable, all 7 new hostname params verified as stored on GET, 312 tools / 0 duplicate names, AST syntax OK, tier counts match (`--check-env` ✅), 11-tool regression sample clean, and cleanup confirmed (disposable host 404, globals restored).

### What's new
- New tool `npg_confirm_proxy_host_dns` — re-allow a domain entry that waits for review (`needs_review`) in a proxy host's exception lists (URI-block exceptions, priority allow, rate-limit exceptions); re-resolves the name (≤3s) and publishes only if it still matches.
- New tool `npg_confirm_trusted_dns` — same re-allow flow for the global trusted list (`system-settings` `global_trusted_hostnames`).
- New tool `npg_confirm_global_uri_block_dns` — re-allow a `needs_review` domain in the global URI-block exceptions.
- New tool `npg_confirm_global_geo_dns` — re-allow a `needs_review` domain in the global priority allow list (global GeoIP `allowed_hostnames`).
- New tool `npg_confirm_global_rate_limit_dns` — re-allow a `needs_review` domain in the global rate-limit exceptions.
- New capability: domain (DDNS) name entries in allow / exception / whitelist / trusted lists — a domain name whose resolved addresses count as the corresponding IP entry, managed via the new `*_hostnames` params and confirmed via the 5 `npg_confirm_*_dns` tools.

### Breaking changes
- Domain names are no longer accepted in the IP/CIDR list fields: sending a hostname in `whitelist_ips`, `allowed_ips`, `exception_ips`, or `global_trusted_ips` now returns HTTP 400 `hostname_in_ip_field`. Use the corresponding new `*_hostnames` parameter instead.

## [0.5.45] - 2026-10-17

### What changed
- Synced the MCP wrapper with upstream NPG v2.63.0 (commit 4e60684): 3 new API endpoints gained MCP tools, and `npg_update_system_settings` now whitelists the new `dns_entry_settings` kwargs block (DNS entry limits accept values 1–256; verified live: 64→90 set, out-of-range 999 rejected with the documented API 400).
- `npg_update_system_settings` now whitelists `dns_entry_settings` (DNS entry limit + status; partial object — an omitted or null key keeps its stored value). Descriptions of `npg_update_settings`-style kwargs tools unchanged otherwise; unknown fields were already rejected client-side unless `strict=false` (behavior from an earlier release, verified live this cycle).
- Regenerated tool-schemas.yaml + README.md + README.ko.md after the sync (commit 3faf6b7): tool-schemas.yaml now covers all 307 tools, README Access Lists category 5→6, new "Other" category (2 tools). Drift check exits 0.
- Updated hardcoded unit-test guardrails to the new surface (test_health/test_toolsets): 307 tools, read=139, standard=260, full=307; full pytest suite green (440 passed) — these were missed by the sync task and failed the first CI validate run.
- Verified at commit 4e60684 against the isolated test stack with a local image pinned to that exact SHA (npg-test-mcp @ 127.0.0.1:8082, NPG @ 192.168.0.140): all 3 new tools + `dns_entry_settings` kwargs + access-list hostname flows pass live, error paths match documented codes, regression sample clean, 307/307 tools registered in FastMCP (0 dupes, 0 non-NPG), tier counts pass the pipeline check (read=139, standard=260, full=307), doc drift check exit 0.

### What's new
- New tool `npg_get_dns_entries` — DNS entry overview per settings/env switches, apply state, and entries.
- New tool `npg_apply_dns_entries` — applies pending DNS entries (returns `outcome=accepted`).
- New tool `npg_confirm_access_list_dns` — confirms access-list DNS after review (404 missing list / 400 not a domain / 400 not awaiting review all match documented behavior).
- New capability: DNS entry settings management (entry limit + status) via `npg_update_system_settings` `dns_entry_settings`.
- New capability: access-list rules now support `kind=hostname` DDNS name entries in `npg_create_access_list` / `npg_update_access_list`, and `npg_get_access_list` shows DNS entry status.

### Breaking changes
- (none)

## [0.5.44] - 2026-10-14

### What changed
- `npg_download_log_file` now enforces a 256 KB size cap on raw log downloads (commit 41a44a0): oversized files return the first 262144 bytes plus `truncated`/`total_bytes`/`returned_bytes` metadata and a hint pointing at `npg_view_log_file`, instead of streaming a multi-megabyte body through the MCP wire. Untruncated small downloads behave as before.
- MCP-side `limit`/`offset` pagination was extended to the 10 remaining unpaginated list tools — `npg_list_waf_rules`, `npg_list_exploit_rules`, `npg_list_users`, `npg_list_roles`, `npg_list_sso_providers`, `npg_list_api_tokens`, `npg_list_notification_channels`, `npg_list_cloud_providers`, `npg_list_uri_blocks`, `npg_list_proxy_host_groups` (commit 363d63f). These tools now return explicit paging metadata (`applied`, `unit`, `offset`, `total`, `returned`) so agents can page deterministically instead of pasting entire tables into context.
- Trimmed 12 oversized tool descriptions to ≤398 chars (commit 3ab206c): the 8 planned tools plus 4 further offenders found post-0.5.43. Descriptions were rewritten, not shortened for its own sake — required params, side effects, and next-step hints were preserved within the length budget.
- Verified at commit 3ab206c against the isolated test stack with a local image pinned to that exact SHA: 304 tools / 0 duplicates, all 12 trimmed descriptions served live at ≤398 chars over the MCP wire, doc drift check exit 0, description-param check clean across all 304 tools, 12/12 body-construction checks pass, 440 pytest tests pass, and a live regression sweep (list/download/pagination/dashboard/logs/users) all PASS — including the new 256 KB download cap (truncated:true, 641104 total, 262144 returned).

### What's new
- New capability: 256 KB download cap with truncation metadata on `npg_download_log_file` — protects MCP clients from oversized raw access-log payloads.
- New capability: explicit MCP-side paging on 10 additional list tools (limit/offset + paging metadata).

### Breaking changes
- (none)

## [0.5.43] - 2026-10-12

### What changed
- Synced `swagger.yaml` to upstream NPG v2.61.1 (commit dbb6a9a): 145 insertions / 16 deletions covering validation annotations and docs only — no route, method, or schema changes, so no tool surface impact. The one v2.61.1 behavioral change (POST /api/v1/logs validation 500→400 on invalid values, upstream #325) was already reflected in the `npg_post_log` description shipped in v0.5.42.
- Verified at commit dbb6a9a against the isolated test stack (recreated npg-test-mcp from local image pinned to that SHA): 304 tools / no duplicates, live MCP wire surface check passed, `npg_post_log` 400-contract confirmed live (invalid log_type → local validation error; valid → created; test-stack audit log shows upstream 400), 5-tool regression sample all success, pytest 417 passed, doc-drift and tier checks green.

### What's new
- Nothing — docs-only swagger sync.

### Breaking changes
- (none)

## [0.5.42] - 2026-10-11

### What changed
- `npg_post_log` description updated for upstream NPG v2.61.1 (issue #325): invalid log values (bad log_type enum, status_code outside 100-599, client_ip not a single address, host >500 chars, geo_country_code >2 chars, exploit_rule >50 chars, NUL in any string) now return upstream HTTP 400 naming the field, instead of 500. Description-only change — no signature change, no tool count change.

### What's new
- Nothing — cosmetic description sync with upstream v2.61.1.

### Breaking changes
- None.

## [0.5.41] - 2026-10-11

### What changed
- Synced the MCP wrapper with upstream NPG v2.61.0 (commit 9b85230): added 6 log-lifecycle tools, added `location`/`limit`/`offset` params to the 4 log-file tools, and exposed the `raw_log_archive` settings group through `npg_update_system_settings`'s kwargs whitelist (new field in `upstream_models.py`).
- Extended the 4 raw log-file tools (commits in 9b85230): `npg_list_log_files` gained optional `location` ('local' default or 'archive') / `limit` (1-1000) / `offset` params; `npg_view_log_file`, `npg_download_log_file`, and `npg_delete_log_file` gained optional `location`; descriptions updated with upstream behavior (409 when archive not mounted, raw-name-only 400, 504 on >60s reads, rotation skip reasons).
- Synced `swagger.yaml` to upstream v2.61.0 (commit 9b85230, ~900-line delta) and to intermediate v2.60.1 (commit e2b6103) — docs-only, no tool-surface impact from the swagger changes themselves.
- Tier counts updated for the 6 new tools in the same commit (read=138, standard=257, full=304); `--check-env` tier verification passes.

### What's new
- New tool `npg_check_log_archive`: CHECK the raw log archive directory (mounted, filesystem type, marker-file state).
- New tool `npg_init_log_archive`: INITIALISE the archive directory for this install (write test + marker file).
- New tool `npg_run_log_archive`: MOVE settled rotated raw logs to the archive now (async, answers at once).
- New tool `npg_get_raw_log_reclaim`: GET the status of the raw log reclaim job (DB-side raw-log copy removal).
- New tool `npg_start_raw_log_reclaim`: START (or resume) the reclaim job — DESTRUCTIVE and irreversible for the DB copy.
- New tool `npg_stop_raw_log_reclaim`: PAUSE the reclaim job (cancels in-flight statement, records 'paused').

### Breaking changes
- (none) — all 6 tools are new, the log-file tool params are optional (`None` sends nothing), and settings kwargs were extended additively.

## [0.5.40] - 2026-10-09

### What changed
- Added `npg_probe_upstream` (commit f18b108): a fast, upstream-only connectivity probe wrapping `POST /api/v1/test/proxy-host/{id}` that checks whether the origin server is reachable without running the full end-to-end test chain. It returns a structured error-as-data result (not an exception) when the upstream is dead, so agents can distinguish "backend down" from "tool broken". Signature and description shipped together in the same commit (CI description-sync gate honored).
- Clarified `npg_test_proxy_host` semantics (commit f18b108): its description now explicitly frames the full e2e test vs the fast upstream-only probe, so callers pick the right diagnostic tool.
- Enriched 50 thin tool descriptions (commit c381740): the <60-char no-arg GETs now carry return-shape, workflow pointers, and DESTRUCTIVE/safety warnings — description-only change, no signature changes, verified in sync by the CI drift gate.
- Exposed swagger-supported pagination on 2 list tools (commit 4320591): `npg_list_dns_providers` and `npg_get_certificate_history` gained a `page` param (`int | None = None`, None sends nothing so behavior is byte-identical before/after), matching upstream NPG v2.60.0 swagger for pagination parity.

### What's new
- New tool `npg_probe_upstream(host_id)`: fast upstream-only connectivity probe (upstream NPG's lightweight `POST /test/proxy-host/{id}` path vs the full e2e `npg_test_proxy_host`). Tier counts updated in the same commit (read=136, standard=251, full=298); `--check-env` verification passes.

### Breaking changes
- (none)

## [0.5.39] - 2026-10-09

### What changed
- Fixed `npg_post_log`: the tool sent phantom request fields (`level`, `message`, `source`, `component`) that upstream NPG's `CreateLog` model silently discards, so logged data was silently lost. It now sends the real upstream `CreateLog` fields (`message`, `severity`, `error_message`, plus the `rule_*` / `access` match fields), and `log_type` (`debug`|`info`|`warning`|`error`|`critical`) is enum-validated locally before any API call — empty or out-of-enum values are rejected by the wrapper instead of producing an opaque upstream error. Signature and description changed together in commit `d1a70b6` (CI description-sync gate honored); full verification against the test stack with fresh `verify-*` data across all 3 `log_type` paths confirmed the fields now persist on read-back, and a 5-tool regression sweep passed (verify task `t_6b53aad9`).
- Synced `swagger.yaml` to upstream NPG v2.60.0 (commit `f1ff5b4`): docs-only delta (0 path/schema/method changes; upstream fixes are API-internal), so tool signatures are unchanged.

### What's new
- (none) — no new tools; the tool surface stays at 297 tools with tier counts unchanged (136 read / 250 standard / 297 full).

### Breaking changes
- `npg_post_log` parameter surface changed: the phantom `level` / `source` / `component` params are gone from the schema. Callers should pass `message` + `severity` (+ optional `error_message` and `rule_*` / `access` fields); `log_type` now only accepts the upstream enum.

## [0.5.38] - 2026-10-02

### What changed
- Trimmed 6 oversized tool descriptions to fit the 460-char CI description band (289-388 chars each): `npg_match_filter_subscriptions`, `npg_import_proxy_host`, `npg_get_logs`, `npg_update_proxy_host`, `npg_bulk_get_proxy_host_full`, `npg_update_global_fail2ban` (commit 27a53bb). Required-parameter mentions, enum lists and DESTRUCTIVE/semantic notes were preserved; only the prose padding was cut.
- `npg_update_global_fail2ban` description was stale in a sixth place: it still claimed a `ban_history` mode that the tool's signature does not carry — removed along with the trim.

### What's new
- New tool `npg_match_filter_subscriptions(ip, user_agent)` wrapping `GET /api/v1/filter-subscriptions/match` (upstream NPG v2.59.0, PR #230) (commit e30a9f3). Checks one IP and/or one user-agent against every enabled filter subscription. Both params default to `''`; passing both empty is rejected locally before any API call; an invalid IP passes through (upstream 400 with its own descriptive message). The response separates `ip_matches` / `user_agent_matches`, with `matched_value` and `reason` surfaced per match. Tier: read-level (tier counts 136/250/297).

### Breaking changes
- (none)

## [0.5.37] - 2026-10-02

### What changed
- Corrected stale `NPG_TOOL_LEVEL` tier counts in `.env.example` (135/248/295 → 136/249/296) to match `tier_allowed()` after the v0.5.36 tool addition (commit d3c1277). Until this landed, the `--check-env` tier verification reported a mismatch even though the tests and generated docs were already consistent.

### What's new
- (none)

### Breaking changes
- (none)

## [0.5.36] - 2026-09-27

### What changed
- Synced the wrapper with upstream NPG v2.59.0 (commit cf6450c): refreshed `swagger.yaml` to the upstream v2.59.0 tag (delta from v2.58.0 is exactly +1 operation) and raised the tool-surface guardrails in `tests/test_health.py` / `tests/test_toolsets.py` to 296 tools with the derived `NPG_TOOL_LEVEL` tier counts (read 136 / standard 249 / full 296).
- Regenerated the three generated doc artifacts — `tool-schemas.yaml`, `README.md`, `README.ko.md` — so the new tool is documented, and corrected the stale `NPG_TOOL_LEVEL` tier counts in the README prose (commit 1a85a06). Until this landed, the publish workflow's "Check documentation drift" validate job failed (`tool-schemas.yaml missing 1 tools: ['npg_get_waf_event_rules']`, README.md and README.ko.md totals 295 vs 296), which would have made the release push produce no tag, no GitHub release and no GHCR image.
- Release verified at `1a85a06` against the test stack only (npg-test-mcp @ 127.0.0.1:8082), using a local image built from the workspace HEAD commit and confirmed byte-identical to it (`main.py` sha256 `4db5bdae…`, `client.py` sha256 `048ae0c4…`, container image ID `sha256:2eabfef3…`): 401 pytest passed, AST parse clean, 296 tools registered with 0 duplicate names, `regenerate_all_docs.py --check` exit 0, the new tool reachable over the real MCP wire path, and 3 unrelated read tools (`npg_get_health`, `npg_list_proxy_hosts`, `npg_get_waf_global_rules`) unaffected on NPG 2.59.0. Upstream NPG was not touched.

### What's new
- New tool `npg_get_waf_event_rules` (GET /api/v1/waf/events/{logId}/rules, upstream #306): returns the WAF rule(s) that contributed to one specific security event. REQUIRED: `log_id` (the event id) and `at` (the event timestamp) — `at` selects the TimescaleDB chunk the event lives in, so an out-of-chunk timestamp returns upstream 404 "WAF event not found"; empty `log_id`/`at` are rejected locally before any API call. Verified live against a genuine SQL-injection event injected on the disposable test stack: the call returned the owning `proxy_host_id` plus `rules[]` (rule_id 942100, message, severity, category, `excluded`).

### Breaking changes
- (none)

## [0.5.35] - 2026-09-25

### What changed
- `npg_update_proxy_host` description trimmed from 624 to 451 chars to fit the 460-char CI description band, preserving the `host_id` REQUIRED mention, tags tri-state semantics, the `waf_mode` only-applies-when-`waf_use_global=false` gate, and nullable-id `''`-clears behavior (commit 32ef397).
- README prose tier counts updated from 134/247/294 to 135/248/295 to reflect the two new tools added in this release (commit a5fc983).
- Ruff W292 trailing-newline lint fix in tests; no behavior change (commit e8fd45e).
- Release verified against the test stack (npg-test-mcp @ 127.0.0.1:8082, local image built from workspace HEAD): 17/17 live checks passed — served description confirmed at 451 chars with all safety semantics, `npg_get_health` healthy, bulk enable/disable round-trips on a throwaway host, tags replace/clear verified via GET, 4 unrelated read tools unaffected; static checks: 401 pytest passed, ruff clean, docs drift check in sync, 295 tools registered with 0 duplicates, container package sha256s identical to workspace HEAD.

### What's new
- New tool `npg_get_health` (GET /api/v1/health): origin-root liveness probe returning overall health status plus per-dependency (db, cache) detail — commit 629db40.
- New tool `npg_bulk_set_proxy_hosts_enabled` (POST /api/v1/proxy-hosts/bulk-enabled): batch enable/disable up to 50 hosts per call with dedupe, per-entry error isolation, and an optional `skip_nginx` query param mirroring `npg_update_proxy_host` — commit 5f82041.

### Breaking changes
- (none)

## [0.5.34] - 2026-09-23

### What changed
- Exposed upstream time-window and filter parameters on 12 read/diagnostic tools (commit 72cdf64), all None-defaulted so zero-arg calls send no params and behave byte-identically to before: `npg_get_dashboard_geoip_stats` (hours), `npg_get_dashboard_health_history` (hours, limit), `npg_get_dashboard_stats` (start, end, proxy_host_id), `npg_get_expiring_certificates` (days), `npg_get_log_stats` (log_type, host, client_ip, start_time, end_time, proxy_host_id, block_reason, search — note the API defaults the stats window to the last 24h without an explicit start/end), `npg_get_ban_history` (ip_address, event_type, source, proxy_host_id, start_date, end_date, page, limit), `npg_get_ban_history_for_ip` (page, limit), `npg_get_waf_global_history` (limit), `npg_get_waf_host_history` (limit), `npg_list_audit_logs` (offset, search, user_id, start_time, end_time), and `npg_list_system_logs` (container, component, search, start_time, end_time, offset). Blank-string filters are dropped rather than sent. All tool descriptions rewritten in the same commit per the signature⇒description rule.
- Added 331 lines of body-construction tests (`tests/test_list_pagination.py`): zero-arg sends no params, verbatim time-window forwarding, filter mapping, blank-string suppression, and negative-number clean-error coverage for the 12 changed tools. Ruff lint fixes for the mutation-query-param tests (commit e9f303c, no behavior change).
- Verified against the test stack (npg-test-mcp @ 127.0.0.1:8082, image local/npg-mcp:72cdf64 built from the workspace checkout and confirmed equal to container image ID): 385/385 pytest passed, 293 tools registered / 0 duplicates, ruff clean, docs drift check exit 0, all 12 changed tools param-exercised live plus 43 regression tools; test stack pinned back to the published image afterwards (pristine, prod untouched).

### What's new
- (none)

### Breaking changes
- (none)

## [0.5.33] - 2026-09-23

### What changed
- Exposed upstream mutation side-effect controls (commit ab604de): `skip_reload` on the 5 sub-config mutators (`npg_update_proxy_host_bot_filter`, `npg_update_proxy_host_uri_block`, `npg_update_proxy_host_cloud_blocking`, `npg_create_proxy_host_geo`, `npg_delete_proxy_host_geo`), `ddns_remove_provider` on `npg_update_proxy_host`, and a `remove_provider` opt-out on `npg_delete_ddns_record`. All default to current behavior, so existing callers are unaffected. Verified against the test stack (npg-test-mcp @ 127.0.0.1:8082, image local/npg-mcp:ab604de matching workspace commit): 352/352 pytest green (19 new mutation-param tests), 293 tools / 0 duplicates, live round-trips for all 5 skip_reload mutators plus both DDNS delete modes, throwaway host cleaned up.
- `npg_get_logs` now exposes the upstream `/logs` keyset cursor plus 32 upstream filters (commit 73f06dd): `log_type`, time range, severity, `block_reason`, `bot_category`, `rule_id`, and more — full parity with the upstream logs API instead of just page/limit.
- Added `page`/`per_page` plus upstream filters to the 9 zero-arg list tools (commit 39cb315): `npg_list_certificates`, `npg_list_banned_ips`, and friends now support server-side pagination, search, status/provider filters, and sorting instead of always returning the full unpaginated set.
- Description trim pass (commit e8b1d2f): 8 oversized tool descriptions (670/669/650/618/584/550/456/451 chars) cut under the 400–460 band, preserving REQUIRED params and enum hints. No signature changes.
- swagger.yaml synced to upstream v2.58.0 (commit d621d6a, local-only reference file). Tier-count docs corrected to match `tier_allowed()` — 134/246/293 (commit b4df8bf).

### What's new
- (none)

### Breaking changes
- (none)

## [0.5.32] - 2026-09-20

### What changed
- Upstream v2.57.0 sync (commit 5c94e0e): `npg_list_proxy_hosts` now supports filtering by `tags`, `domain`, `upstream`, and `enabled` — `domain` matches the parent-domain bucket (a full subdomain value returns nothing by design), and tag filters combine with AND semantics. `npg_create_proxy_host` and `npg_update_proxy_host` accept a `tags` list (create replaces with sent tags; update fully replaces the stored set).
- Documentation pass on the new filters (commit a988761): clarified `domain`/`upstream` filter semantics directly in the `npg_list_proxy_hosts` description so agents don't misinterpret subdomain filtering.
- Test hygiene (commit 101decf): ruff W292 trailing-newline fix in the tag tests; no behavior change.
- swagger.yaml updated to upstream v2.57.0 (commit 7f49510, local-only reference file). Verified against the test stack on a locally built image matching workspace HEAD (local/npg-mcp:7f49510): 293/293 pytest passed, 293 tools registered with no duplicates, docs drift check clean, live create/update/tag-filter/groups round-trips with disposable hosts all passed.

### What's new
- New tool `npg_list_proxy_host_groups` (GET /api/v1/proxy-hosts/groups): returns host counts grouped by tag, domain, and upstream, and mirrors the enabled/disabled status split — cross-checkable against the new list filters.

### Breaking changes
- (none)

## [0.5.31] - 2026-09-19

### What changed
- Removed phantom `host_header` and `extra_domains` parameters from `npg_create_proxy_host` and `npg_update_proxy_host` (commit f7801da): the fields were accepted by the tools and mapped to a body key `pass_host_header`, but the upstream `CreateProxyHostRequest`/`UpdateProxyHostRequest` models do not define them, so Go silently ignored them — callers got `success: true` with nothing applied. Also dropped the phantom `extra_domains` optional CSV column from `npg_bulk_import_proxy_hosts` (it fed the removed create param). Verified against a locally-built image (local/npg-mcp:f7801da) on the test stack: phantom fields absent from signatures, tool-schemas.yaml, and the served MCP surface (292/292 tools, 0 dupes); create/get/update/bulk-import round-trips clean; extra_domains CSV column now ignored; 0 param mismatches across all 292 tools; 283 tests pass; all verify- fixtures cleaned up.
- `scripts/regenerate_all_docs.py` now parses multi-line `def` signatures (commit f7801da): tool-schemas.yaml had drifted because signature lines spanning multiple lines were only partially parsed, inflating the diff. Docs verified in sync (drift check exit 0).

### What's new
- (none)

### Breaking changes
- `npg_create_proxy_host` and `npg_update_proxy_host` no longer accept `host_header` or `extra_domains` parameters, and `npg_bulk_import_proxy_hosts` no longer accepts an `extra_domains` CSV column. The parameters were phantom (silently ignored by the NPG API), so no behavior is lost — callers passing them will now get a Pydantic validation error instead of a silent no-op.

## [0.5.30] - 2026-09-19

### What changed
- `npg_bulk_get_proxy_host_full` now dedupes incoming `host_ids` on the URL-encoded `_id_path` form (commit 13302f3): since the percent-encoding change in 0.5.29 (commit c40c1b5), the dedupe key had regressed to the raw `_id_str` form while section URLs are interpolated with `_id_path` — a no-op for UUIDs (quote-invariant) but an encoding-contract deviation that could double-fetch for ids needing encoding. The fix matches the single-host tool `npg_get_proxy_host_full`, and response keys still echo the caller's raw spelling via `_id_str`. Verified with 2 new regression tests (283 passed) and live MCP calls against the test stack (dedupe, sections filter, nonexistent-id isolation into `hosts_failed`).
- `npg_get_certificate_history` description rewritten from a 24-char stub to a workflow-aware GET description (commit 13302f3): explains it returns cert history events after issuance, suggests `npg_get_expiring_certificates` for expiry tracking, and notes an empty result is normal. No signature change.

### What's new
- Regression-test coverage for the bulk full-fetch encoding contract (dedupe key + response-key pinning) in `tests/test_bulk_concurrency.py` (281 → 283 tests).

### Breaking changes
- (none)

## [0.5.29] - 2026-09-17

### What changed
- Percent-encode path-interpolated identifiers (commit c40c1b5): `_id_path()` now returns `quote(str(id), safe="")`, so URL-unsafe characters in ids/slugs (spaces, slashes, `%`, etc.) can never alter the URL path structure of API calls. Added `_id_str` for identifiers embedded in raw request/response body values. Verified against the test stack with a local image build of the release commit: 281 unit tests pass (incl. 25 new encoding tests), ruff + mypy clean, doc drift check exit 0, and 9 read-only tools regressed successfully over the live MCP protocol.
- Capped concurrent NPG API calls in bulk fan-out (commit 3be533a): added the `_gather_bounded(limit, coros)` order-preserving helper and rewired bulk tools (e.g. `npg_bulk_apply_certificate`, cap 8) to use it, preventing request floods against the NPG API that triggered upstream rate limiting and connection failures during bulk operations.
- Enforced repo-wide lint in CI (commit 825eda5): fixed all 74 ruff findings in `tests/` (62 E501 line-length rewraps with zero test-logic changes plus 12 auto-fixable I001/W292/F401) and added a lint gate to the publish.yml validate job so future lint regressions block publishing.
- Synced swagger.yaml to upstream NPG v2.56.0 (commit b067212) to keep the local API reference current.

### What's new
- `_id_str` helper for stringifying identifiers in raw body values, complementing the URL-path percent-encoding of `_id_path` (commit c40c1b5).
- `_gather_bounded` bounded-concurrency helper used by all bulk fan-out tools (commit 3be533a).

### Breaking changes
- (none)

## [0.5.28] - 2026-09-12

### What changed
- `npg_update_proxy_host` now accepts `waf_mode` (`detection`|`blocking`). The parameter was missing from the tool signature and body map entirely, so per-host WAF mode changes silently no-op'd — the tool returned `success: true` while the API never received the field. Note the upstream contract: per-host `waf_mode` is only consulted when `waf_use_global=false`; while a host inherits the global WAF, the API ignores a per-host mode by design. Description updated to document this in the same commit (CI description-sync gate).

### What's new
- (none)

### Breaking changes
- (none)

## [0.5.27] - 2026-09-10

### What changed
- `npg_create_proxy_host` and `npg_update_proxy_host` now coerce integer `ssl_cert_id` values to strings before sending them to the NPG API (commit 514e3a7). Previously an int cert id was serialized as a raw JSON int, so the API received `certificate_id: 12345` and rejected the request with a Postgres UUID parse error (`invalid input syntax for type uuid: "12345"`) instead of accepting the numeric certificate id. The fix adds `ssl_cert_id` to the `_build_body` `id_fields` set, so id-typed fields are stringified the same way `_id_path()` handles URL ids. Verified live on the isolated test stack with verify- prefixed data: int cert ids now reach the API as strings, string UUID round-trips are preserved, and a max-int (2^63) coerces without crashing.
- Corrected stale tool-tier counts in `.env.example` comments (commit 267b9f4): documented counts 132/241/288 no longer matched the tool surface after recent additions — comments updated to 133/245/292 to reflect the actual distribution.
- Fixed a ruff I001 import-sort violation in `npg_mcp/main.py` (commit da4436c) so lint stays clean in CI.

### What's new
- (none)

### Breaking changes
- (none)

## [0.5.26] - 2026-09-08