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
docker compose --project-name agentsearch up -d --build
docker compose --project-name agentsearch ps
```

The direct stack runs these services:

- `api` — FastAPI application and admin panel backend; publishes port `3939` directly (no TCP-forwarder sidecar)
- `searxng` — search backend
- `searxng-ctl` — owns SearXNG's native `settings.yml` from `/web#searxng`:
  validates edits, writes a backup, restarts only the SearXNG container via the
  Docker Engine API and waits for health; failure automatically restores the
  previous file and restarts again. It runs as the `settings.yml` owner with no
  added capabilities, listens on the internal `fetch-internal` network only,
  and requires `X-Control-Token` (`SEARXNG_CONTROL_TOKEN`). Mounts:
  `./searxng:/etc/searxng:rw`, `./searxng-backups:/app/backups:rw` (owned by
  the same UID/GID, mode `700`) and `/var/run/docker.sock` for container
  restarts. The API container never receives the Docker socket.
- `egress-proxy` — combined URL-validating fetch proxy (8888 API / 8887 browser) and dynamic egress switch (8889/8890/8891 + 8892 control)
- `browser` — browser extraction service
- `dns` — CoreDNS for the isolated service networks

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

## 4. Reverse proxy and access

An optional HTTPS reverse proxy should forward to either of:

```text
http://127.0.0.1:3939
http://<nas-lan-ip>:3939
```

Paths:

- `/web` — admin username/password login and panel
- `/search`, `/read`, `/search/*` — API endpoints requiring a Bearer token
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

The `/web` Search Engines tab lists the live SearXNG catalog and manages which
engines AgentSearch uses. It can disable an engine for AgentSearch, restore the
default set, or inspect engines that are disabled in SearXNG itself.

This first-layer management is stored in `agent-search-data` and applies to
the next search without restarting SearXNG. It does not edit SearXNG's native
`settings.yml` engine definitions, shortcuts, API keys, or custom engine
blocks; those require the native SearXNG configuration and a SearXNG restart.

## 8. Egress proxy settings

Open `/web` → 代理设置:

- Master switch: enable the upstream proxy or use direct egress
- Channels: `search`, `api`, `browser` can be toggled independently
- Upstream proxy URL, optional username/password, and `NO_PROXY`
- Test button: tests the active configuration for a selected channel

The configuration is stored in the shared `agent-search-data` volume and read
by `egress-proxy` on each new connection. Changes do not require restarting the
stack. The control port is internal to the service network and is not published.

## Security checklist

- Replace every placeholder and never commit `.env`, proxy credentials, or API
  tokens.
- Use HTTPS for the admin panel whenever it leaves a trusted LAN.
- Keep `egress-proxy` control and internal service ports private.
- Review which upstream proxy is selected; an enabled proxy fails closed.
- Back up the `agent-search-data` volume and the deployment `.env` before
  rotating tokens or rebuilding services.
