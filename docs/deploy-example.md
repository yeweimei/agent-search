# Deployment Example: Admin Panel, Multi-Token Auth, and Egress Proxy

This example documents the shape of a complete AgentSearch deployment with the
admin panel enabled. All hosts, credentials, tokens, and proxy addresses below
are placeholders and must be replaced in your own environment.

## Topology

```text
Client / MCP / browser
        │
        ▼
Reverse proxy (optional, HTTPS) ──► AgentSearch front port :3939
                                        │
                                        ├── /web      admin panel (cookie login)
                                        └── /search   API (Bearer token)
                                              │
                    ┌─────────────────────────┼─────────────────────────┐
                    ▼                         ▼                         ▼
                 SearXNG                  egress-proxy             browser
                    │                    (validating fetch          │
                    │                     + egress switch)           │
                    └────────────────────────►│◄─────────────────────┘
                                         │
                              ┌──────────┴──────────┐
                              ▼                     ▼
                       upstream HTTP proxy       direct
                       (optional, admin-set)   (only when disabled)
```

`egress-proxy` combines the validating fetch proxy (8888 API, 8887 browser)
and the egress switch in one container; the validating listeners forward to
the egress channels over loopback. It exposes three independent channels:

- `search` — SearXNG search-engine traffic
- `api` — API content fetching and direct provider calls
- `browser` — browser rendering traffic, still validated by the fetch layer

The master switch and channel switches are controlled from the admin panel and
apply to the next connection without recreating SearXNG or the other services.
An enabled upstream failure does **not** fall back to direct egress.

## 1. Prepare secrets

Create a strong admin password and hash it with the application's helper:

```bash
read -rsp "Admin password: " ADMIN_INITIAL_PASSWORD; echo
export ADMIN_PASSWORD_HASH="$(python -c \
  'from app.admin.store import hash_password; import os; print(hash_password(os.environ["ADMIN_INITIAL_PASSWORD"]))')"
unset ADMIN_INITIAL_PASSWORD
```

Use a separate random value for token hashing and the initial API token:

```bash
TOKEN_PEPPER="$(openssl rand -hex 32)"
AGENT_SEARCH_TOKEN="$(openssl rand -hex 32)"
```

Do not commit the resulting `.env` to Git. Keep it readable only by the deploy
user (`chmod 600 .env`).

## 2. Configure `.env`

Use placeholders below; the Argon2 hash contains `$` characters and should be
single-quoted in `.env`:

```dotenv
DATA_DIR=/app/data
SQLITE_TIMEOUT=1.0

# Initial API token. It is migrated into the admin token store on first boot.
AGENT_SEARCH_TOKEN='<initial-api-token>'
TOKEN_PEPPER='<random-64-hex>'

# Admin panel login at /web
ADMIN_USERNAME=admin
ADMIN_PASSWORD_HASH='<argon2id-hash>'
ADMIN_SESSION_TTL_SECONDS=43200

# Optional first-boot egress configuration. Later changes are made in /web.
EGRESS_BOOTSTRAP_ENABLED=true
EGRESS_BOOTSTRAP_PROXY_URL=http://<proxy-host>:<proxy-port>
EGRESS_BOOTSTRAP_PROXY_USERNAME=
EGRESS_BOOTSTRAP_PROXY_PASSWORD=

# Shared secret between the API container and the searxng-ctl sidecar.
# Generate with: openssl rand -hex 32
SEARXNG_CONTROL_TOKEN='<random-64-hex>'

# Bundled Crawl4AI service (port 11235). Generate with: openssl rand -hex 32
CRAWL4AI_API_TOKEN='<random-64-hex-crawl4ai>'
# Point at unified egress crawl channel so panel proxy settings control Crawl4AI too.
DEFAULT_POOL_EXCLUDE=yandex
CRAWL4AI_UPSTREAM_PROXY=http://172.30.0.40:8893

# Optional ownership/docker-group defaults for the searxng-ctl sidecar:
# SEARXNG_CTL_UID, SEARXNG_CTL_GID (owner of searxng/settings.yml) and
# DOCKER_GROUP_GID (host group that owns /var/run/docker.sock).
```

For an HTTP/HTTPS upstream proxy, the bootstrap URL must use `http://` and the
proxy password is read-only in the admin API (the UI only reports whether a
password is set). Credentials can also be entered from the panel after first
boot.

## 3. Start the stack

With the repository's Compose definition, start the services and make sure the
front port is reachable on the host:

```bash
./scripts/prepare-searxng.sh
# creates searxng/settings.yml and ./searxng-backups (mode 2775), and prints
# the ownership values to put in .env:
#   stat -c '%u:%g' searxng/settings.yml   -> SEARXNG_CTL_UID / SEARXNG_CTL_GID
#   stat -c '%g' searxng-backups           -> SEARXNG_BACKUP_GID
#   stat -c '%g' /var/run/docker.sock      -> DOCKER_GROUP_GID
docker compose --project-name agentsearch up -d --build
docker compose --project-name agentsearch ps
```

Before starting (or after adding `crawl4ai` to an existing stack), prepare the
Crawl4AI bind directories and the seed `config.yml`:

```bash
mkdir -p crawl4ai-data crawl4ai-outputs crawl4ai-config
# Extract the image's default config.yml once (no build needed):
docker run --rm --entrypoint cat "${CRAWL4AI_IMAGE:-unclecode/crawl4ai:latest}" /app/config.yml > crawl4ai-config/config.yml
# Crawl4AI appuser (999:999) reads data; API container (uid 10001) writes config & backups.
sudo chown -R 999:999 crawl4ai-data crawl4ai-outputs
sudo chown -R 10001:10001 crawl4ai-config
sudo chmod 644 crawl4ai-config/config.yml
chmod 600 .env
```

The direct stack runs these seven services:

- `api` — FastAPI application and admin panel backend; publishes port `3939` directly (no TCP-forwarder sidecar)
- `searxng` — search backend
- `searxng-ctl` — owns SearXNG's native `settings.yml` from `/web#searxng`:
  validates edits, writes a backup, restarts only the SearXNG container via the
  Docker Engine API and waits for health; failure automatically restores the
  previous file and restarts again. It runs as the `settings.yml` owner with no
  added capabilities, listens on the internal `fetch-internal` network only,
  and requires `X-Control-Token` (`SEARXNG_CONTROL_TOKEN`). Mounts:
  `./searxng:/etc/searxng:rw`, `./searxng-backups:/app/backups:rw` (owned by
  the sidecar user, mode `2775` group-writable) and `/var/run/docker.sock` for container
  restarts. The API container never receives the Docker socket.
- `egress-proxy` — combined URL-validating fetch proxy (8888 API / 8887 browser) and dynamic egress switch (8889/8890/8891 + 8892 control)
- `browser` — browser extraction service
- `dns` — CoreDNS for the isolated service networks
- `crawl4ai` — bundled Crawl4AI web crawler (`unclecode/crawl4ai:latest`, prebuilt image,
  `pull_policy: if_not_present` — not built on the NAS). Runs on the `agent-search`
  bridge so API/workers can reach it internally at `http://crawl4ai:11235`. Its
  container port `11235` is bound to `127.0.0.1:11235` by default on the public
  template and can be published to LAN when needed (see below). Mounts
  `./crawl4ai-data` and `./crawl4ai-outputs`.

If you publish the front port to all interfaces, change the `api` service
`ports` entry; make sure the host firewall and reverse proxy are the intended
access-control layer:

```yaml
services:
  api:
    ports:
      - "0.0.0.0:3939:3939"
```

Binding only a private LAN address is also supported:

```yaml
ports:
  - "<nas-lan-ip>:3939:3939"
```

Similarly, to let other machines on your LAN call Crawl4AI directly on `11235`,
change `crawl4ai`'s `ports` entry (keep `CRAWL4AI_API_TOKEN` set and restrict host
firewall access to trusted LAN clients):

```yaml
services:
  crawl4ai:
    ports:
      - "0.0.0.0:11235:11235"
```

## 4. Reverse proxy and access

An optional HTTPS reverse proxy should forward to either of:

```text
http://127.0.0.1:3939
http://<nas-lan-ip>:3939
```

Paths:

- `/web` — admin username/password login and panel
- `/search`, `/read`, `/search/*` — API endpoints requiring a Bearer token
- `/mcp` — remote MCP server (Streamable HTTP, stateless); requires the same
  Bearer token as the API
- `/health`, `/live`, `/ready` — unauthenticated health probes

If the reverse proxy terminates HTTPS, preserve `X-Forwarded-Proto: https` so
the admin session cookie is marked `Secure`. Do not expose plain HTTP admin
access to untrusted networks.

## 5. First login and token management

Log in at:

```text
https://<your-domain>/web
```

The initial admin account is the one configured above. Change its password from
the user menu (top right) after login.

The legacy `AGENT_SEARCH_TOKEN` is seeded as a removable/enable-able token named
`legacy-env`. This keeps existing API and MCP clients working while you roll out
the panel. From the panel you can:

- create additional tokens with independent names
- disable or re-enable a token immediately
- rotate a token (old token is invalidated)
- revoke a token

Only a hash is stored; a newly created/rotated token is shown once.

## 6. MCP example

Point another MCP client at the new endpoint. Keep the token in an environment
variable instead of command-line arguments:

```json
{
  "mcpServers": {
    "agent-search": {
      "command": "/path/to/agent-search-mcp",
      "args": [
        "--base-url",
        "https://<your-domain>"
      ],
      "env": {
        "AGENT_SEARCH_TOKEN": "<api-token>"
      }
    }
  }
}
```

For plain HTTP lab endpoints, add `--allow-insecure-http`. Prefer HTTPS for
remote clients.

## 7. Engine management

There are two layers, both available from `/web`:

### 7.1 AgentSearch layer (`搜索引擎` tab)

The Search Engines tab lists the live SearXNG catalog and manages which engines
AgentSearch uses. It can disable an engine for AgentSearch, restore the default
set, or inspect engines that are disabled in SearXNG itself. It is stored in
`agent-search-data` and applies to the next search without restarting SearXNG.
It does not edit `settings.yml`; only natively enabled SearXNG engines can be
toggled at this layer.

### 7.2 SearXNG native layer (`SearXNG 配置` tab, `/web#searxng`)

This tab edits SearXNG's native `searxng/settings.yml` through the internal
`searxng-ctl` sidecar:

- **Global parameters**: instance name, safe search, autocomplete engine,
  default language, max page, `outgoing.request_timeout`,
  `outgoing.max_request_timeout`, `server.limiter`, `server.image_proxy`
- **Engine native settings**: paginated list of all live engines; native
  enable/disable switch, weight, timeout; batch save (one restart); clear an
  engine's override entry; filter by native enabled/disabled/overridden
- **Raw YAML editor**: full `settings.yml`; secret fields (`secret_key`,
  `api_key`, …) are shown as `__KEEP_EXISTING__` and preserved on save
- **Backups & history**: automatic backup before every change, manual backup,
  one-click rollback to any backup, and an operation log

Every save runs the same safe pipeline: validate the YAML (JSON output format
required, `server.secret_key` required, field types/ranges checked) → write a
backup in `./searxng-backups` → atomically replace `settings.yml` (mode and
owner preserved) → restart only `agent-search-searxng` through the Docker
Engine API → poll `http://searxng:8080/healthz` and `/config` for up to
`SEARXNG_HEALTH_TIMEOUT` seconds (default 45). If health never passes, the
previous file is written back, SearXNG is restarted again, and the API returns
`502` with a message saying whether the rollback recovered. A save whose
content is unchanged does not restart SearXNG.

Requirements:

- `SEARXNG_CONTROL_TOKEN` in `.env` (shared secret between `api` and
  `searxng-ctl`). Without it the SearXNG API returns `503`.
- `SEARXNG_CTL_UID` / `SEARXNG_CTL_GID` must match the owner of
  `searxng/settings.yml`; `DOCKER_GROUP_GID` must match the group of
  `/var/run/docker.sock`; `SEARXNG_BACKUP_GID` must be able to write
  `./searxng-backups`. `./scripts/prepare-searxng.sh` prints these values.
- The sidecar runs non-root, has no Linux capabilities, is attached only to
  the internal network, and only restarts the allow-listed SearXNG container.
  The `api` container never receives `docker.sock`.

Caveats:

- Each save restarts SearXNG (usually a few seconds of search interruption).
- Saved `settings.yml` is normalized YAML — comments are not preserved; the
  pre-save backup keeps the original file.
- Backups are retained (default 20) and can be restored from the same tab.

## 8. Egress proxy settings

Open `/web` → 代理设置:

- Master switch: enable the upstream proxy or use direct egress
- Channels: `search` (SearXNG), `api` (content fetch), `browser`, and `crawl` (Crawl4AI)
  can be toggled independently; SearXNG and Crawl4AI share the same master switch
  and upstream proxy URL
- Upstream proxy URL, optional username/password, and `NO_PROXY`
- Test button: tests the active configuration for a selected channel

The configuration is stored in the shared `agent-search-data` volume and read
by `egress-proxy` on each new connection. Changes do not require restarting the
stack. The control port is internal to the service network and is not published.

## 9. Remote MCP (Streamable HTTP)

The API also hosts a remote MCP server at `/mcp` (mounted in the API process,
so no additional container is needed). Remote clients only need the URL and an
AgentSearch Bearer token:

- URL: `https://<your-domain>/mcp` (both `/mcp` and `/mcp/` work, no redirect)
- Transport: `streamable-http`
- Header: `Authorization: Bearer <api-token>`

OpenClaw example:

```json5
{
  mcp: {
    servers: {
      "agent-search": {
        url: "https://<your-domain>/mcp",
        transport: "streamable-http",
        headers: { Authorization: "Bearer <api-token>" }
      }
    }
  }
}
```

or on the CLI:

```bash
openclaw mcp add agent-search \
  --url https://<your-domain>/mcp \
  --transport streamable-http \
  --header 'Authorization=Bearer <api-token>'
```

Behavior and limits:

- The same token store protects `/mcp`: disabling, rotating or revoking a token
  applies to MCP immediately. Tool calls are forwarded to the local API with
  the caller's own token, so existing token limits and API behavior apply.
- The endpoint is stateless (no MCP sessions are kept in the API process) and
  exposes the same 18 tools as the stdio package (`search`, `read_url`,
  `browser_fetch`, `news`, `engines`, …).
- Requests count toward the API rate limits (`RATE_LIMIT` per IP and
  `GLOBAL_RATE_LIMIT`); the forwarded loopback API call counts as well.
- A reverse proxy in front of `:3939` must forward `/mcp` and the
  `Authorization` header (and must not buffer the `text/event-stream`
  responses). No extra path rewrite is needed.
- The stdio package (`agent-search-mcp`) remains available for clients that do
  not support remote HTTP MCP.

## 10. Bundled Crawl4AI service

`crawl4ai` runs in the same Compose project (`agentsearch`) and container stack
as the search service, so one `docker compose` command manages all seven
containers:

```bash
docker compose --project-name agentsearch up -d
docker compose --project-name agentsearch ps
```

Key behavior and settings:

- **Prebuilt image only**: `image: ${CRAWL4AI_IMAGE:-unclecode/crawl4ai:latest}`
  with `pull_policy: if_not_present` (override `CRAWL4AI_IMAGE` with a pinned tag
  or digest for reproducible upgrades). It is never built from source on the NAS.
- **Networking**: joins the non-internal `agent-search` bridge (it needs external
  DNS and outbound HTTP to fetch pages). Containers on that network reach it at
  `http://crawl4ai:11235`. The API `NO_PROXY` includes `crawl4ai` so internal
  calls are not routed through `egress-proxy`.
- **Clean DNS**: uses `223.5.5.5` and `119.29.29.29` inside the container because
  Crawl4AI resolves and pins destination IPs for SSRF protection — poisoned
  resolver answers would break page fetches. Keep clean resolvers here.
- **Authentication**: Crawl4AI 0.9+ requires `Authorization: Bearer <token>` on
  endpoints like `/crawl`. Generate `CRAWL4AI_API_TOKEN` with `openssl rand -hex
  32` in `.env` (mode `600`); `/health` stays unauthenticated for healthchecks.
- **Merged proxy control**: by default `CRAWL4AI_UPSTREAM_PROXY` points at
  `http://172.30.0.40:8893` — the `egress-proxy` `crawl` channel. As a result the
  admin panel's **代理设置** master switch, upstream proxy address, and
  `Crawl4AI 爬虫` (`crawl`) channel toggle control both SearXNG and Crawl4AI from
  one place, applying on the next connection with **no container restarts**.
- **Panel Crawl4AI tab (`/web#crawl4ai`)**: includes quick proxy switches for the
  shared `crawl` channel, a **graphical configuration form** (rate limits,
  limits/queue, crawler delay/timeouts/pool/memory, headless/text mode, LLM
  provider, webhook retry, log level), and embedded official **Playground** and
  **Monitor Dashboard** views hosted under `/web`.
- **Live `config.yml` updates**: `./crawl4ai-config/config.yml` is bind-mounted
  onto Crawl4AI's `/app/config.yml` and the API's `/config-c4/config.yml`. The API
  edits whitelisted fields in place (preserving the mount inode and keeping
  `.bak` / `.initial` backups) — Crawl4AI's `load_config()` re-reads it per
  request, so changes take effect immediately. Auth/server/security keys are
  never editable from the form. Token authentication is injected server-side
  by the admin session proxy (`/web/api/crawl4ai/upstream/...` with CSRF), so the
  embedded UIs never receive the real Crawl4AI token.
- **Storage & resources**: data persists in `./crawl4ai-data` (container
  `/home/appuser/.crawl4ai`) and `./crawl4ai-outputs` (`/var/lib/crawl4ai/outputs`),
  owned by UID/GID `999:999`. Runs non-root (`appuser`), read-only rootfs, `cap_drop:
  ALL`, bounded to 2G RAM and 512 PIDs by default. Moving Crawl4AI into this stack
  from a standalone directory: keep the same host bind paths (or move the two
  directories and update `volumes`) so cached sessions and outputs are preserved.

Example calls (replace `<host>` and token with your values):

```bash
# Health (no token needed)
curl -sS http://<host>:11235/health

# Authenticated crawl
curl -sS -X POST http://<host>:11235/crawl \
  -H "Authorization: Bearer $CRAWL4AI_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"urls": ["https://example.com"]}'
```

## Security checklist

- Replace every placeholder and never commit `.env`, proxy credentials, or API
  tokens.
- Use HTTPS for the admin panel whenever it leaves a trusted LAN.
- Keep `egress-proxy` control and internal service ports private.
- Review which upstream proxy is selected; an enabled proxy fails closed.
- Back up the `agent-search-data` volume and the deployment `.env` before
  rotating tokens or rebuilding services.
- Keep `SEARXNG_CONTROL_TOKEN` secret; it authorizes configuration changes and
  SearXNG restarts on the internal `fetch-internal` network.
- Keep `searxng-backups/` private (mode `2775`, owned by the sidecar user) and
  back up `searxng/settings.yml` / `searxng-backups` before manual edits.
- Only the `searxng-ctl` sidecar should join the host `docker` group. If a
  different service needs `docker.sock`, give it a narrowly scoped helper
  instead of the API container.
