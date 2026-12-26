"""Admin-only persistence: admin users, sessions, API tokens, egress settings."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.egress_config import (
    DEFAULT_CONFIG,
    bootstrap_config_from_env,
    config_path as resolve_egress_path,
    load_egress_config,
    normalize_egress_config,
    write_egress_config,
)

logger = logging.getLogger("agentsearch.admin")

SESSION_TTL_SECONDS = int(os.getenv("ADMIN_SESSION_TTL_SECONDS", "43200"))
_TOKEN_PREFIX_LEN = 10
_hasher = PasswordHasher()


def _hash_api_token(token: str) -> str:
    pepper = os.getenv("TOKEN_PEPPER", "")
    return hmac.new(pepper.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def _hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


class AdminStore:
    def __init__(self, db_path: Path, egress_path: Path):
        self.db_path = Path(db_path)
        self.egress_path = Path(egress_path)
        self._ready = False
        self._ready_lock = threading.Lock()

    # ------------------------------------------------------------------ DB
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path), timeout=float(os.getenv("SQLITE_TIMEOUT", "1.0"))
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(float(os.getenv('SQLITE_TIMEOUT', '1.0')) * 1000)}")
        return conn

    def _ensure_ready(self) -> None:
        if self._ready:
            return
        with self._ready_lock:
            if self._ready:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(self._connect()) as conn:
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.OperationalError:
                    pass
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS admin_users (
                        username TEXT PRIMARY KEY,
                        password_hash TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS admin_sessions (
                        id_hash TEXT PRIMARY KEY,
                        username TEXT NOT NULL,
                        csrf_token TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        expires_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_admin_sessions_expires
                        ON admin_sessions(expires_at);
                    CREATE TABLE IF NOT EXISTS api_tokens (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        token_prefix TEXT NOT NULL,
                        token_hash TEXT NOT NULL UNIQUE,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        created_at REAL NOT NULL,
                        last_used_at REAL,
                        usage_count INTEGER NOT NULL DEFAULT 0,
                        revoked_at REAL,
                        token_origin TEXT NOT NULL DEFAULT 'manual'
                    );
                    CREATE INDEX IF NOT EXISTS idx_api_tokens_hash
                        ON api_tokens(token_hash);
                    CREATE TABLE IF NOT EXISTS admin_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS engine_preferences (
                        engine_key TEXT PRIMARY KEY,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        updated_at REAL NOT NULL
                    );
                    """
                )
                conn.commit()
            self._ready = True

    def _meta_get(self, key: str) -> str | None:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute("SELECT value FROM admin_meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def _meta_set(self, key: str, value: str) -> None:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO admin_meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def _token_row(self, row: sqlite3.Row | None) -> dict | None:
        return dict(row) if row is not None else None

    # ---------------------------------------------------------------- admin
    def admin_count(self) -> int:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM admin_users").fetchone()[0])

    def bootstrap_admin(self) -> None:
        self._ensure_ready()
        if self.admin_count() > 0:
            return
        username = (os.getenv("ADMIN_USERNAME", "admin").strip() or "admin")
        password_hash = os.getenv("ADMIN_PASSWORD_HASH", "").strip()
        if not password_hash:
            password = os.getenv("ADMIN_PASSWORD", "")
            if password:
                password_hash = hash_password(password)
        if not password_hash:
            logger.warning(
                "Admin UI has no administrator account; set ADMIN_PASSWORD_HASH (or ADMIN_PASSWORD) to enable login"
            )
            return
        now = time.time()
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO admin_users(username, password_hash, created_at, updated_at) VALUES(?,?,?,?)",
                (username, password_hash, now, now),
            )
        logger.info("Bootstrapped admin user %s", username)

    def verify_admin(self, username: str, password: str) -> bool:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT username, password_hash FROM admin_users WHERE username = ?",
                (username,),
            ).fetchone()
        if row is None:
            return False
        try:
            return bool(_hasher.verify(row["password_hash"], password))
        except (VerifyMismatchError, VerificationError, InvalidHashError, ValueError):
            return False

    def change_admin_password(self, username: str, current_password: str, new_password: str) -> bool:
        if not self.verify_admin(username, current_password):
            return False
        new_hash = hash_password(new_password)
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE admin_users SET password_hash = ?, updated_at = ? WHERE username = ?",
                (new_hash, time.time(), username),
            )
        return True

    # -------------------------------------------------------------- sessions
    def create_session(self, username: str, ttl_seconds: int = SESSION_TTL_SECONDS) -> dict:
        self._ensure_ready()
        now = time.time()
        raw = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        expires = now + max(60, ttl_seconds)
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT INTO admin_sessions(id_hash, username, csrf_token, created_at, expires_at) VALUES(?,?,?,?,?)",
                (_hash_session_token(raw), username, csrf, now, expires),
            )
        return {"session_token": raw, "csrf_token": csrf, "expires_at": expires, "username": username}

    def get_session(self, raw_token: str | None) -> dict | None:
        if not raw_token:
            return None
        self._ensure_ready()
        token_hash = _hash_session_token(raw_token)
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT username, csrf_token, created_at, expires_at FROM admin_sessions WHERE id_hash = ?",
                (token_hash,),
            ).fetchone()
        if row is None:
            return None
        if row["expires_at"] <= time.time():
            self.delete_session(raw_token)
            return None
        result = dict(row)
        result["session_token"] = raw_token
        return result

    def delete_session(self, raw_token: str | None) -> None:
        if not raw_token:
            return
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM admin_sessions WHERE id_hash = ?", (_hash_session_token(raw_token),))

    def delete_other_sessions(self, username: str, keep_token: str | None) -> None:
        self._ensure_ready()
        keep_hash = _hash_session_token(keep_token) if keep_token else ""
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                "DELETE FROM admin_sessions WHERE username = ? AND id_hash <> ?",
                (username, keep_hash),
            )

    # ----------------------------------------------------------------- tokens
    def origin_exists(self, origin: str) -> bool:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM api_tokens WHERE token_origin = ? LIMIT 1", (origin,)
            ).fetchone()
        return row is not None

    def find_token_by_hash(self, token_hash: str) -> dict | None:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM api_tokens WHERE token_hash = ?", (token_hash,)
            ).fetchone()
        return self._token_row(row)

    def find_token_by_value(self, token: str) -> dict | None:
        if not token:
            return None
        return self.find_token_by_hash(_hash_api_token(token))

    def auth_required(self) -> bool:
        self._ensure_ready()
        if self._meta_get("api_auth_required") == "1":
            return True
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute("SELECT 1 FROM api_tokens LIMIT 1").fetchone()
        return row is not None

    def _insert_token(self, name: str, origin: str, token: str) -> dict:
        now = time.time()
        prefix = token[:_TOKEN_PREFIX_LEN]
        token_hash = _hash_api_token(token)
        with contextlib.closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "INSERT INTO api_tokens(name, token_prefix, token_hash, enabled, created_at, token_origin) "
                "VALUES(?,?,?,?,?,?)",
                (name, prefix, token_hash, 1, now, origin),
            )
            token_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO admin_meta(key, value) VALUES('api_auth_required','1') "
                "ON CONFLICT(key) DO UPDATE SET value='1'"
            )
        return {
            "id": token_id,
            "name": name,
            "token_prefix": prefix,
            "enabled": True,
            "created_at": now,
            "last_used_at": None,
            "usage_count": 0,
            "revoked_at": None,
            "token_origin": origin,
        }

    def create_token(self, name: str, origin: str = "manual") -> dict:
        name = name.strip()[:80] or "API token"
        token = "as_" + secrets.token_urlsafe(32)
        record = self._insert_token(name, origin, token)
        record["token"] = token
        return record

    def ensure_legacy_token(self, token: str) -> dict | None:
        if not token:
            return None
        self._ensure_ready()
        token_hash = _hash_api_token(token)
        existing = self.find_token_by_hash(token_hash)
        if existing:
            if self._meta_get("api_auth_required") != "1":
                self._meta_set("api_auth_required", "1")
            return existing
        record = self._insert_token("legacy-env", "legacy_env", token)
        record["token"] = token
        return record

    def verify_token(self, token: str) -> dict | None:
        if not token:
            return None
        self._ensure_ready()
        token_hash = _hash_api_token(token)
        now = time.time()
        with contextlib.closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM api_tokens WHERE token_hash = ? AND enabled = 1 AND revoked_at IS NULL",
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE api_tokens SET last_used_at = ?, usage_count = usage_count + 1 WHERE id = ?",
                (now, row["id"]),
            )
            result = dict(row)
            result["last_used_at"] = now
            result["usage_count"] = int(result["usage_count"]) + 1
            return result

    def list_tokens(self, include_revoked: bool = False) -> list[dict]:
        self._ensure_ready()
        sql = "SELECT * FROM api_tokens"
        if not include_revoked:
            sql += " WHERE revoked_at IS NULL"
        sql += " ORDER BY created_at DESC, id DESC"
        with contextlib.closing(self._connect()) as conn:
            return [dict(row) for row in conn.execute(sql).fetchall()]

    def token_stats(self) -> dict:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT enabled, revoked_at FROM api_tokens"
            ).fetchall()
        active = [row for row in rows if row["revoked_at"] is None]
        return {
            "total": len(active),
            "enabled": sum(1 for row in active if row["enabled"]),
            "disabled": sum(1 for row in active if not row["enabled"]),
            "revoked": sum(1 for row in rows if row["revoked_at"] is not None),
        }

    def get_token(self, token_id: int) -> dict | None:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM api_tokens WHERE id = ?", (token_id,)).fetchone()
        return self._token_row(row)

    def rename_token(self, token_id: int, name: str) -> dict | None:
        self._ensure_ready()
        name = name.strip()[:80]
        if not name:
            raise ValueError("Token 名称不能为空")
        with contextlib.closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE api_tokens SET name = ? WHERE id = ? AND revoked_at IS NULL",
                (name, token_id),
            )
        if cur.rowcount == 0:
            return None
        return self.get_token(token_id)

    def set_token_enabled(self, token_id: int, enabled: bool) -> dict | None:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE api_tokens SET enabled = ? WHERE id = ? AND revoked_at IS NULL",
                (1 if enabled else 0, token_id),
            )
        if cur.rowcount == 0:
            return None
        return self.get_token(token_id)

    def revoke_token(self, token_id: int) -> dict | None:
        self._ensure_ready()
        now = time.time()
        with contextlib.closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE api_tokens SET enabled = 0, revoked_at = ? "
                "WHERE id = ? AND revoked_at IS NULL",
                (now, token_id),
            )
        if cur.rowcount == 0:
            return None
        return self.get_token(token_id)

    def rotate_token(self, token_id: int) -> dict:
        old = self.get_token(token_id)
        if old is None or old.get("revoked_at") is not None:
            raise LookupError("Token not found or already revoked")
        created = self.create_token(old["name"])
        self.revoke_token(token_id)
        created["replaced_token_id"] = token_id
        return created

    # ---------------------------------------------------------------- egress
    def ensure_egress_config(self) -> dict:
        self.egress_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.egress_path.exists():
            cfg = bootstrap_config_from_env()
            write_egress_config(cfg, self.egress_path)
        return load_egress_config(self.egress_path)

    def read_egress_config(self) -> dict:
        if not self.egress_path.exists():
            return self.ensure_egress_config()
        return load_egress_config(self.egress_path)

    def update_egress_config(self, payload: dict) -> dict:
        try:
            existing = load_egress_config(self.egress_path)
        except Exception:
            existing = DEFAULT_CONFIG
        normalized = normalize_egress_config(payload, existing)
        write_egress_config(normalized, self.egress_path)
        return normalized

    # --------------------------------------------------------------- engines
    @staticmethod
    def _engine_key(value: str) -> str:
        return " ".join(str(value).strip().lower().split())

    def engine_preferences(self) -> dict[str, bool]:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT engine_key, enabled FROM engine_preferences"
            ).fetchall()
        return {row["engine_key"]: bool(row["enabled"]) for row in rows}

    def disabled_engine_keys(self) -> set[str]:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT engine_key FROM engine_preferences WHERE enabled = 0"
            ).fetchall()
        return {str(row["engine_key"]) for row in rows}

    def set_engine_preferences(self, updates: dict[str, bool]) -> None:
        if not updates:
            return
        self._ensure_ready()
        now = time.time()
        normalized = {
            self._engine_key(name): bool(enabled)
            for name, enabled in updates.items()
            if self._engine_key(name)
        }
        if not normalized:
            return
        with contextlib.closing(self._connect()) as conn, conn:
            for key, enabled in normalized.items():
                conn.execute(
                    "INSERT INTO engine_preferences(engine_key, enabled, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(engine_key) DO UPDATE SET "
                    "enabled = excluded.enabled, updated_at = excluded.updated_at",
                    (key, 1 if enabled else 0, now),
                )

    def clear_engine_preferences(self) -> None:
        self._ensure_ready()
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM engine_preferences")

    # ------------------------------------------------------------- bootstrap
    def bootstrap(self, static_token: str | None = None) -> None:
        self._ensure_ready()
        self.bootstrap_admin()
        if static_token:
            self.ensure_legacy_token(static_token)
        try:
            self.ensure_egress_config()
        except Exception as exc:
            logger.error("Failed to bootstrap egress config: %s", exc)


_store_cache: dict[str, AdminStore] = {}
_store_lock = threading.Lock()


def get_store() -> AdminStore:
    data_dir = Path(os.getenv("DATA_DIR", "data"))
    db_path = Path(os.getenv("ADMIN_DB_PATH", str(data_dir / "admin.db"))).resolve()
    egress_path = resolve_egress_path().resolve()
    key = f"{db_path}|{egress_path}"
    with _store_lock:
        store = _store_cache.get(key)
        if store is None:
            store = AdminStore(db_path, egress_path)
            _store_cache[key] = store
        return store
