"""Accounts for the shared web app: GitHub sign-in, one workspace per person, per-person GitHub tokens.

Off unless `auth.enabled` is set; a single local user keeps working exactly as before.

How it fits together (docs/ACCOUNTS.md has the setup steps):

* People sign in with a GitHub App (or OAuth App). The same sign-in gives SwarmForge that person's
  own GitHub token, limited to the repositories they installed the app on.
* Every account gets its own workspace: a separate workdir with its own database, conversations,
  projects, runs, git copies, uploads, knowledge notes and queue worker. Nothing is shared between
  accounts except the configuration (models, limits) and the model provider key.
* The account named in `auth.owner` keeps today's workdir, so existing single-user history stays in
  place and moves to nobody else. Only the owner can change settings.
* GitHub tokens are stored encrypted (AES-GCM, key from `SWARMFORGE_SECRET_KEY`, bound to the
  account id) in `<workdir>/accounts.db`, refreshed before they expire, and handed only to that
  account's web requests and queue worker. With accounts on, the shared `GITHUB_TOKEN` and the
  host's `gh auth token` are never used.
"""
from __future__ import annotations

import base64
import contextvars
import copy
import hashlib
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

ACCOUNTS_DB = "accounts.db"
TOKEN_REFRESH_MARGIN_S = 30 * 60      # refresh a GitHub user token this long before it expires
STATE_LIFETIME_S = 10 * 60            # a sign-in has this long to come back from GitHub

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, github_id INTEGER UNIQUE NOT NULL, login TEXT NOT NULL, name TEXT, avatar_url TEXT,
    legacy_workspace INTEGER NOT NULL DEFAULT 0, disabled INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, last_login_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS accounts_one_legacy ON accounts(legacy_workspace) WHERE legacy_workspace=1;
CREATE TABLE IF NOT EXISTS account_sessions (
    token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    created_at REAL NOT NULL, expires_at REAL NOT NULL, last_seen_at REAL
);
CREATE TABLE IF NOT EXISTS oauth_states (
    state_hash TEXT PRIMARY KEY, verifier TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS github_tokens (
    account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    access_token TEXT NOT NULL, refresh_token TEXT, expires_at REAL, refresh_expires_at REAL,
    scopes TEXT, updated_at REAL NOT NULL
);
"""


class AccountError(RuntimeError):
    """A sign-in or account problem with a message that can be shown to the person."""


# --------------------------------------------------------------------------- encryption at rest

def new_secret_key() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")


def _decode_key(text: str) -> bytes:
    text = text.strip()
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raw = b""
    if len(raw) != 32:
        raise AccountError("SWARMFORGE_SECRET_KEY must be 32 random bytes in base64; "
                           "create one with: swarmforge accounts key")
    return raw


class Keyring:
    """AES-GCM with associated data, so a stored token only decrypts for the row it was written to.

    The key text may hold several comma-separated keys: the first encrypts, all of them decrypt
    (rotate by putting a new key first, then remove the old one once everyone has signed in again)."""

    def __init__(self, key_text: str):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        keys = [_decode_key(k) for k in (key_text or "").split(",") if k.strip()]
        if not keys:
            raise AccountError("Set SWARMFORGE_SECRET_KEY (create one with: swarmforge accounts key)")
        self._keys = [(hashlib.sha256(k).hexdigest()[:8], AESGCM(k)) for k in keys]

    def encrypt(self, plaintext: str, context: str) -> str:
        kid, aead = self._keys[0]
        nonce = secrets.token_bytes(12)
        sealed = aead.encrypt(nonce, plaintext.encode(), context.encode())
        return f"v1.{kid}." + base64.urlsafe_b64encode(nonce + sealed).decode()

    def decrypt(self, sealed: str, context: str) -> str:
        from cryptography.exceptions import InvalidTag
        try:
            version, kid, body = sealed.split(".", 2)
            blob = base64.urlsafe_b64decode(body)
        except (ValueError, TypeError):
            raise AccountError("Stored secret is damaged") from None
        if version != "v1":
            raise AccountError("Stored secret uses an unknown format")
        for key_id, aead in self._keys:
            if key_id == kid:
                try:
                    return aead.decrypt(blob[:12], blob[12:], context.encode()).decode()
                except InvalidTag:
                    break
        raise AccountError("Stored secret cannot be decrypted with the configured SWARMFORGE_SECRET_KEY")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# --------------------------------------------------------------------------- GitHub sign-in

@dataclass
class GitHubOAuth:
    client_id: str
    client_secret: str
    redirect_uri: str
    scopes: str = ""
    web_url: str = "https://github.com"
    api_url: str = "https://api.github.com"
    transport: httpx.BaseTransport | None = None

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=20, transport=self.transport,
                            headers={"Accept": "application/json", "User-Agent": "swarmforge"})

    def authorize_url(self, state: str, verifier: str) -> str:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        params = {"client_id": self.client_id, "redirect_uri": self.redirect_uri, "state": state,
                  "code_challenge": challenge, "code_challenge_method": "S256"}
        if self.scopes:
            params["scope"] = self.scopes
        return f"{self.web_url}/login/oauth/authorize?{urlencode(params)}"

    def _token_request(self, data: dict) -> dict:
        with self._client() as client:
            r = client.post(f"{self.web_url}/login/oauth/access_token",
                            data={"client_id": self.client_id, "client_secret": self.client_secret, **data})
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code != 200 or "access_token" not in body:
            raise AccountError(f"GitHub did not issue a token ({body.get('error') or r.status_code})")
        return body

    def exchange(self, code: str, verifier: str) -> dict:
        return self._token_request({"code": code, "redirect_uri": self.redirect_uri, "code_verifier": verifier})

    def refresh(self, refresh_token: str) -> dict:
        return self._token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})

    def _api(self, token: str, path: str) -> Any:
        with self._client() as client:
            r = client.get(f"{self.api_url}{path}", headers={"Authorization": f"Bearer {token}",
                                                             "Accept": "application/vnd.github+json"})
        if r.status_code != 200:
            raise AccountError(f"GitHub refused {path} ({r.status_code})")
        return r.json()

    def user(self, token: str) -> dict:
        return self._api(token, "/user")

    def installations(self, token: str) -> list[dict]:
        found = self._api(token, "/user/installations?per_page=100")
        return [i for i in found.get("installations", []) if isinstance(i, dict)]


# --------------------------------------------------------------------------- account storage

class AccountStore:
    def __init__(self, path: Path, keyring: Keyring | None, oauth: GitHubOAuth | None = None):
        self.path, self.keyring, self.oauth = path, keyring, oauth
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists()
        with self._connect() as conn:
            conn.executescript(SCHEMA)
        if fresh:
            try:
                os.chmod(path, 0o600)
            except OSError:  # pragma: no cover - e.g. Windows
                pass

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
        finally:
            conn.close()

    # accounts ------------------------------------------------------------
    def get(self, account_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        return dict(row) if row else None

    def by_login(self, login: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE lower(login)=lower(?)", (login,)).fetchone()
        return dict(row) if row else None

    def list(self) -> list[dict]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT a.*, t.account_id IS NOT NULL AS github_connected FROM accounts a "
                                                  "LEFT JOIN github_tokens t ON t.account_id=a.id ORDER BY a.created_at")]

    def set_disabled(self, login: str, disabled: bool) -> bool:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            n = conn.execute("UPDATE accounts SET disabled=? WHERE lower(login)=lower(?)", (int(disabled), login)).rowcount
            if disabled:
                conn.execute("DELETE FROM account_sessions WHERE account_id IN (SELECT id FROM accounts WHERE lower(login)=lower(?))", (login,))
            conn.execute("COMMIT")
        return bool(n)

    def upsert_github_user(self, user: dict, *, owner_login: str = "") -> dict:
        """Create or update the account for a GitHub user. The owner gets the legacy workspace once."""
        github_id, login = int(user["id"]), str(user["login"])
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM accounts WHERE github_id=?", (github_id,)).fetchone()
            if row is None:
                account_id = secrets.token_hex(8)
                legacy = bool(owner_login) and login.lower() == owner_login.lower() and not conn.execute(
                    "SELECT 1 FROM accounts WHERE legacy_workspace=1").fetchone()
                conn.execute("INSERT INTO accounts(id,github_id,login,name,avatar_url,legacy_workspace,created_at,last_login_at) "
                             "VALUES (?,?,?,?,?,?,?,?)",
                             (account_id, github_id, login, user.get("name"), user.get("avatar_url"), int(legacy), now, now))
            else:
                account_id = row["id"]
                conn.execute("UPDATE accounts SET login=?,name=?,avatar_url=?,last_login_at=? WHERE id=?",
                             (login, user.get("name"), user.get("avatar_url"), now, account_id))
            conn.execute("COMMIT")
        return self.get(account_id)  # type: ignore[return-value]

    # sessions ------------------------------------------------------------
    def create_session(self, account_id: str, days: int) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._connect() as conn:
            conn.execute("DELETE FROM account_sessions WHERE expires_at<?", (now,))
            conn.execute("INSERT INTO account_sessions(token_hash,account_id,created_at,expires_at,last_seen_at) VALUES (?,?,?,?,?)",
                         (_hash(token), account_id, now, now + days * 86400, now))
        return token

    def session_account(self, token: str | None) -> dict | None:
        if not token or len(token) > 200:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT a.* FROM account_sessions s JOIN accounts a ON a.id=s.account_id "
                               "WHERE s.token_hash=? AND s.expires_at>? AND a.disabled=0", (_hash(token), time.time())).fetchone()
        return dict(row) if row else None

    def end_session(self, token: str | None) -> None:
        if token:
            with self._connect() as conn:
                conn.execute("DELETE FROM account_sessions WHERE token_hash=?", (_hash(token),))

    # sign-in state -------------------------------------------------------
    def begin_sign_in(self) -> tuple[str, str]:
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        now = time.time()
        with self._connect() as conn:
            conn.execute("DELETE FROM oauth_states WHERE created_at<?", (now - STATE_LIFETIME_S,))
            conn.execute("INSERT INTO oauth_states(state_hash,verifier,created_at) VALUES (?,?,?)", (_hash(state), verifier, now))
        return state, verifier

    def take_sign_in(self, state: str | None) -> str | None:
        """The PKCE verifier for a sign-in this server started, used once."""
        if not state or len(state) > 200:
            return None
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT verifier,created_at FROM oauth_states WHERE state_hash=?", (_hash(state),)).fetchone()
            conn.execute("DELETE FROM oauth_states WHERE state_hash=?", (_hash(state),))
            conn.execute("COMMIT")
        if row is None or time.time() - row["created_at"] > STATE_LIFETIME_S:
            return None
        return row["verifier"]

    # GitHub tokens -------------------------------------------------------
    def _require_keyring(self) -> Keyring:
        if self.keyring is None:
            raise AccountError("Set SWARMFORGE_SECRET_KEY so GitHub tokens can be stored encrypted")
        return self.keyring

    def save_github_token(self, account_id: str, grant: dict, conn: sqlite3.Connection | None = None) -> None:
        keyring = self._require_keyring()
        now = time.time()
        ctx = f"github:{account_id}"
        values = (account_id, keyring.encrypt(grant["access_token"], ctx + ":access"),
                  keyring.encrypt(grant["refresh_token"], ctx + ":refresh") if grant.get("refresh_token") else None,
                  now + int(grant["expires_in"]) if grant.get("expires_in") else None,
                  now + int(grant["refresh_token_expires_in"]) if grant.get("refresh_token_expires_in") else None,
                  str(grant.get("scope") or ""), now)
        sql = ("INSERT INTO github_tokens(account_id,access_token,refresh_token,expires_at,refresh_expires_at,scopes,updated_at) "
               "VALUES (?,?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET access_token=excluded.access_token,"
               "refresh_token=excluded.refresh_token,expires_at=excluded.expires_at,"
               "refresh_expires_at=excluded.refresh_expires_at,scopes=excluded.scopes,updated_at=excluded.updated_at")
        if conn is not None:
            conn.execute(sql, values)
        else:
            with self._connect() as own:
                own.execute(sql, values)

    def forget_github_token(self, account_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM github_tokens WHERE account_id=?", (account_id,))

    def github_status(self, account_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute("SELECT expires_at,refresh_expires_at,updated_at FROM github_tokens WHERE account_id=?",
                               (account_id,)).fetchone()
        if row is None:
            return {"connected": False}
        expired = row["refresh_expires_at"] is not None and row["refresh_expires_at"] < time.time()
        return {"connected": not expired, "updated_at": row["updated_at"]}

    def github_token(self, account_id: str) -> str | None:
        """The account's GitHub token, refreshed first when it is close to expiring.

        GitHub refresh tokens work once, so the check and the refresh happen under one write lock:
        a web process and a worker refreshing at the same moment cannot both spend the same one."""
        keyring = self._require_keyring()
        ctx = f"github:{account_id}"

        def fresh(row) -> bool:
            return row["expires_at"] is None or row["expires_at"] - time.time() > TOKEN_REFRESH_MARGIN_S

        with self._connect() as conn:
            row = conn.execute("SELECT * FROM github_tokens WHERE account_id=?", (account_id,)).fetchone()
            if row is None:
                return None
            if fresh(row):
                return keyring.decrypt(row["access_token"], ctx + ":access")
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM github_tokens WHERE account_id=?", (account_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return None
                if fresh(row):  # another process refreshed it while we waited for the lock
                    conn.execute("ROLLBACK")
                    return keyring.decrypt(row["access_token"], ctx + ":access")
                usable = row["expires_at"] > time.time()
                current = keyring.decrypt(row["access_token"], ctx + ":access") if usable else None
                if not row["refresh_token"] or self.oauth is None:
                    conn.execute("ROLLBACK")
                    return current
                try:
                    grant = self.oauth.refresh(keyring.decrypt(row["refresh_token"], ctx + ":refresh"))
                except (AccountError, httpx.HTTPError):
                    if usable:  # GitHub unreachable for a moment: keep using the token until it expires
                        conn.execute("ROLLBACK")
                        return current
                    conn.execute("DELETE FROM github_tokens WHERE account_id=?", (account_id,))
                    conn.execute("COMMIT")
                    return None
                self.save_github_token(account_id, grant, conn)
                conn.execute("COMMIT")
                return grant["access_token"]
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise


# --------------------------------------------------------------------------- workspaces

def accounts_db_path(base_workdir: Path) -> Path:
    return Path(base_workdir) / ACCOUNTS_DB


def workspace_dir(base_workdir: Path, account: dict) -> Path:
    return Path(base_workdir) if account.get("legacy_workspace") else Path(base_workdir) / "accounts" / account["id"]


def scope_config(cfg, account: dict):
    """A copy of the configuration that reads and writes only this account's workspace."""
    scoped = copy.deepcopy(cfg)
    base = Path(cfg.workdir)
    scoped.workdir = workspace_dir(base, account)
    scoped.workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not account.get("legacy_workspace"):
        scoped.knowledge.resolved_vault = scoped.workdir / "knowledge"
        # The chat shell reads files under the server's folder (configuration, .env): owner only.
        scoped.chatbot.enable_shell = False
    scoped.github.account_id = account["id"]
    return scoped


def store_for_config(cfg, *, transport: httpx.BaseTransport | None = None) -> AccountStore:
    """The account store for a base (unscoped) configuration, with its keyring and GitHub app."""
    key_text = os.environ.get(cfg.auth.secret_key_env, "")
    keyring = Keyring(key_text) if key_text else None
    oauth = None
    if cfg.auth.github_client_id:
        oauth = GitHubOAuth(
            client_id=cfg.auth.github_client_id,
            client_secret=os.environ.get(cfg.auth.github_client_secret_env, ""),
            redirect_uri=cfg.auth.public_url.rstrip("/") + "/auth/github/callback",
            scopes=cfg.auth.github_scopes, web_url=cfg.auth.github_url.rstrip("/"),
            api_url=cfg.github.api_url.rstrip("/"), transport=transport)
    return AccountStore(accounts_db_path(cfg.workdir), keyring, oauth)


def scope_config_for_id(cfg, account_id: str):
    """Scope a freshly loaded configuration to one account (used by that account's queue worker)."""
    store = store_for_config(cfg)
    account = store.get(account_id)
    if account is None or account["disabled"]:
        raise AccountError(f"Account {account_id} does not exist or is disabled")
    activate(store)
    return scope_config(cfg, account)


# --------------------------------------------------------------------------- runtime: whose token?

_STATE: dict[str, Any] = {"store": None}
_LOCK = threading.Lock()
_CURRENT: contextvars.ContextVar[str | None] = contextvars.ContextVar("swarmforge_account", default=None)


def activate(store: AccountStore) -> None:
    """Turn on accounts for this process: GitHub calls use account tokens only, never shared ones."""
    with _LOCK:
        _STATE["store"] = store


def deactivate() -> None:
    with _LOCK:
        _STATE["store"] = None


def active() -> bool:
    return _STATE["store"] is not None or bool(os.environ.get("SWARMFORGE_ACCOUNT_ID"))


@contextmanager
def acting_as(account_id: str | None):
    """Run code (and threads started with contextvars.copy_context) on behalf of one account."""
    token = _CURRENT.set(account_id)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def current_account_id() -> str | None:
    return _CURRENT.get() or os.environ.get("SWARMFORGE_ACCOUNT_ID") or None


def current_account() -> dict | None:
    account_id, store = current_account_id(), _STATE["store"]
    return store.get(account_id) if account_id and store is not None else None


def github_token_for(account_id: str | None) -> str | None:
    """Token for an account; None when accounts are on but the account has not connected GitHub."""
    store = _STATE["store"]
    if not account_id or store is None:
        return None
    try:
        return store.github_token(account_id)
    except AccountError:
        return None


def github_only() -> bool:
    """True when the current account may only use GitHub repositories (not folders on the server)."""
    if not active():
        return False
    account = current_account()
    return not (account and account.get("legacy_workspace"))
