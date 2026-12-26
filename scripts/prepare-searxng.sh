#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

create_settings() {
  local example_path="$1"
  local target_path="$2"

  if [[ -f "$target_path" ]]; then
    echo "exists: ${target_path#$ROOT_DIR/}"
    return
  fi

  local secret
  secret="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"

  python3 - "$example_path" "$target_path" "$secret" <<'PY'
from pathlib import Path
import os
import sys

example = Path(sys.argv[1])
target = Path(sys.argv[2])
secret = sys.argv[3]

text = example.read_text(encoding="utf-8")
text = text.replace("AGENTSEARCH_GENERATE_LOCAL_SECRET", secret)
text = text.replace("CHANGE_ME_GENERATE_A_RANDOM_KEY", secret)

target.parent.mkdir(parents=True, exist_ok=True)
target.write_text(text, encoding="utf-8")
os.chmod(target, 0o600)
PY

  echo "created: ${target_path#$ROOT_DIR/}"
}

create_settings "$ROOT_DIR/searxng/settings.example.yml" "$ROOT_DIR/searxng/settings.yml"
create_settings "$ROOT_DIR/examples/settings.tor.yml" "$ROOT_DIR/searxng/settings.tor.yml"

# Backups written by the optional searxng-ctl sidecar (SearXNG tab in /web).
mkdir -p "$ROOT_DIR/searxng-backups"
chmod 2775 "$ROOT_DIR/searxng-backups"

SETTINGS_UID="$(stat -c '%u' "$ROOT_DIR/searxng/settings.yml")"
SETTINGS_GID="$(stat -c '%g' "$ROOT_DIR/searxng/settings.yml")"
BACKUP_GID="$(stat -c '%g' "$ROOT_DIR/searxng-backups")"
DOCKER_SOCK_GID=""
if [[ -S /var/run/docker.sock ]]; then
  DOCKER_SOCK_GID="$(stat -c '%g' /var/run/docker.sock)"
fi

cat <<EOF

SearXNG native settings tab (/web#searxng) uses the searxng-ctl sidecar.
Add these values to your .env (adjust if your host differs):

  SEARXNG_CONTROL_TOKEN=\$(openssl rand -hex 32)   # run the command to generate
  SEARXNG_CTL_UID=${SETTINGS_UID}
  SEARXNG_CTL_GID=${SETTINGS_GID}
  SEARXNG_BACKUP_GID=${BACKUP_GID}
  DOCKER_GROUP_GID=${DOCKER_SOCK_GID:-<gid of /var/run/docker.sock>}

Owner of searxng/settings.yml: ${SETTINGS_UID}:${SETTINGS_GID}
Backups directory: searxng-backups (mode 2775)
Without SEARXNG_CONTROL_TOKEN the SearXNG settings tab is disabled (503).
EOF
