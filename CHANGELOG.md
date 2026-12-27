# Changelog

All notable AgentSearch changes should be recorded here before cutting a
release. Use semantic version tags such as `v2.0.1`.

## Unreleased

- Added a `/web#crawl4ai` admin panel tab integrating Crawl4AI's built-in
  Playground and Monitor dashboards under same-origin session-authenticated
  routes with server-side `CRAWL4AI_API_TOKEN` injection and CSRF protection
  (no token required in the embedded UI, `X-Frame-Options` allowed same-origin; both HTTP streams and the Monitor `/monitor/ws` WebSocket live feed are bridged with `proxy=None` so internal WS bypasses proxy env vars).
- Added a graphical configuration form for whitelisted Crawl4AI `config.yml`
  settings (limits, rate limiting, Redis task TTL, LLM provider, crawler
  behavior/delays/timeouts/pool/browser flags, webhook retries, log level) that
  updates the shared config file in place and supports last-backup and initial
  restore. Security/auth/server keys are protected.
- Merged Crawl4AI proxy control into the unified egress proxy settings via a
  fourth `crawl` channel on port `8893`: Crawl4AI's default
  `CRAWL4AI_UPSTREAM_PROXY` points at `http://172.30.0.40:8893`, so the panel's
  master switch, upstream URL, and per-channel toggles govern both SearXNG and
  Crawl4AI on the next connection without restarts. Added `PyYAML` to explicit
  requirements.

- Bundled `crawl4ai` as a prebuilt service inside the main `docker-compose.yml`
  stack (single Compose project, seven containers). Uses `pull_policy:
  if_not_present`, joins the non-internal `agent-search` bridge (internal URL
  `http://crawl4ai:11235`, added to API `NO_PROXY`), binds loopback `11235` by
  default, mounts `./crawl4ai-data` and `./crawl4ai-outputs` with UID/GID
  `999:999`, requires `CRAWL4AI_API_TOKEN`, and has an independent optional
  `CRAWL4AI_UPSTREAM_PROXY` variable. Updated `.env.example` and sanitized
  `docs/deploy-example.md` accordingly.

- Improved default-search relevance in direct/no-proxy mode: CJK queries now use
  a language-aware default pool (`baidu-direct` leading with `bing` fallback,
  excluding noisy `yandex` on Chinese), while non-CJK queries keep enabled
  SearXNG general engines; custom-engine queries in the default pool are bounded
  by `CUSTOM_ENGINE_QUERY_TIMEOUT` (default 18s) so rate-limit queues fall back
  cleanly. Replaced whole-CJK-run exact token matching with CJK bigram + phrase
  tokens in result scoring and fixed position scoring to use per-engine rank
  instead of global concatenation index; added common Chinese official/news
  domain authority entries.

- Added a hard per-URL wall-clock timeout for extraction (`KILLCHAIN_PER_URL_TIMEOUT`,
  default 15s, applied across `read_url`, `read_batch`, and kill-chain batches) and
  an overall content-attachment budget for `fetch=true` (`FETCH_ATTACH_TIMEOUT`,
  default 20s) that returns partial extracted content instead of letting one
  slow/blocked URL (e.g. Cloudflare-challenged domains) stall a search for 50-180s.

- Fixed agent-facing search failures in direct/no-proxy mode: `/news` now falls
  back to the enabled general pool instead of returning 503 when all dedicated
  news engines are disabled; strategy `provider` packs and the browser-discovery
  source list now respect AgentSearch engine disables, and `general` mode merges
  enabled general SearXNG engines into its first pack (avoiding ~50s serial
  fallbacks through disabled/unreachable providers); bare `_query_searxng` calls
  (`deep_search`, `policy_search`) also apply the default general pool filter.
- Eliminated `/search?fetch=true` HTTP 500s caused by SQLite `database is locked`:
  content cache and query log connections use bounded busy timeouts (default 10s
  / 5s) and degrade cache/analytics writes to best-effort.
- Replaced redundant multi-UA plain-httpx retries in the kill chain's `ua-rotate`
  step with a single cookie-warmup `curl_cffi` Chrome-impersonated fetch.
- Hosted and stdio MCP `search`/`search_extract` tools now prioritize `engines`
  when both `engines` and `mode` are supplied (documented in the tool schemas)
  instead of surfacing a 400 error to agents.

- Added two optional AgentSearch-native engines for direct/no-proxy regions:
  `baidu-direct` (Baidu HTML via `curl_cffi` TLS impersonation, cookie warmup,
  strict minimum-interval throttling, and a circuit breaker with automatic
  cooldown on CAPTCHA pages) and `quark` (Quark search rendered through the
  browser worker's `/search` adapter, inheriting worker concurrency limits and
  failure cooldowns). Both appear in `/engines` and the admin engine tab with
  standard enable/disable toggles, but never join the unrequested default
  search pool. Call them explicitly via `engines=baidu-direct`,
  `engines=quark`, or mixed with SearXNG engines (e.g. `engines=bing,baidu-direct`).

- Added a password-protected admin panel at `/web`: admin sessions with CSRF
  protection, hashed multi-token management (create/enable/disable/rotate/
  revoke), API/MCP guide, search and read tests, and dynamic egress proxy
  controls that take effect without restarting SearXNG.
- Added the SearXNG native settings tab (`/web#searxng`): global parameters,
  per-engine native enable/weight/timeout editing, raw `settings.yml` editor
  with secret redaction, automatic backups, manual backup, rollback and an
  operation history. Edits are applied by the `searxng-ctl` sidecar: validate,
  backup, atomic write, restart only SearXNG, health-check, auto-rollback.
- Rebuilt the admin UI on a locally vendored Bootstrap 5.3 bundle (no CDN, no
  build step) with a mobile offcanvas sidebar, responsive tables, toast/modal
  feedback, hash routing, a global health banner and paginated engine lists.
- Added a remote MCP endpoint at `/mcp` (stateless Streamable HTTP, mounted in
  the API process, same Bearer-token store and rate limits as the HTTP API).
  It exposes the same 18 tools as the stdio `agent-search-mcp` package and
  forwards tool calls with the caller's own token, so remote MCP clients no
  longer need a local Python package. The panel's Guide tab now documents both
  remote HTTP and local stdio setups.
- Consolidated the direct-stack topology to six containers: the API publishes
  `3939` directly (removed the socat forwarder), and the validating fetch proxy
  is merged into the egress proxy container.
- Pinned SearXNG to 2026.9.5 (sha256:55e1fa15a63ff04e79e213e6aa2837549877b0c6d60757cdb633ae9111cb5fea), repaired bundled engine mappings, and added offline container checks for both configurations. Live engines can still be blocked or rate-limited.
- General search queries DuckDuckGo, Brave, and Bing together instead of stopping after enough Bing results. Web ranking now includes query-term coverage; scores remain heuristics, not accuracy estimates.
- News requests preserve the specified engine list rather than adding other engines through a broad category. Live egress checks require a successfully executed network-denial probe.
- Added production GitHub governance: CodeQL, Dependabot, release workflow, and branch protection readiness.
- Added runtime hardening: pinned container images, generated SearXNG runtime secrets, constant-time bearer auth comparison, and optional live Docker smoke tests.
- Added CI hardening for tests, package builds, Compose validation, and API/MCP/Tor Docker builds.

## 2.0.0

- Introduced the AgentSearch 2.0 API surface for search, extraction, source tracing, adaptation, SDK, and MCP usage.
