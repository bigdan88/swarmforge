"""Accounts for the shared web app: GitHub sign-in, per-account workspaces and per-account GitHub tokens."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from swarmforge import accounts
from swarmforge.accounts import AccountError, Keyring, new_secret_key
from swarmforge.config import ConfigError, parse_config

from .conftest import base_raw

PUBLIC = "https://sf.example.test"
USERS = {
    "tok-alice": {"id": 101, "login": "alice", "name": "Alice", "avatar_url": "https://avatars.githubusercontent.com/u/101"},
    "tok-bob": {"id": 202, "login": "bob", "name": "Bob", "avatar_url": None},
    "tok-mallory": {"id": 303, "login": "mallory", "name": "M", "avatar_url": None},
}


class FakeGitHub:
    """GitHub's OAuth and user endpoints, recording what SwarmForge sent."""

    def __init__(self):
        self.codes = {"code-alice": "tok-alice", "code-bob": "tok-bob", "code-mallory": "tok-mallory"}
        self.exchanges, self.refreshes = [], []
        self.expires_in = 28800
        self.refresh_fails = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            form = parse_qs(request.content.decode())
            assert form["client_id"] == ["Iv-test"] and form["client_secret"] == ["shh"]
            if form.get("grant_type") == ["refresh_token"]:
                self.refreshes.append(form["refresh_token"][0])
                if self.refresh_fails:
                    return httpx.Response(200, json={"error": "bad_refresh_token"})
                return httpx.Response(200, json={"access_token": "tok-alice", "expires_in": self.expires_in,
                                                 "refresh_token": "refresh-2", "refresh_token_expires_in": 15897600})
            self.exchanges.append(form)
            token = self.codes.get(form["code"][0])
            if token is None or not form.get("code_verifier"):
                return httpx.Response(200, json={"error": "bad_verification_code"})
            return httpx.Response(200, json={"access_token": token, "expires_in": self.expires_in,
                                             "refresh_token": "refresh-" + token, "refresh_token_expires_in": 15897600})
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if request.url.path == "/user" and token in USERS:
            return httpx.Response(200, json=USERS[token])
        if request.url.path == "/user/installations" and token in USERS:
            return httpx.Response(200, json={"installations": [{"account": {"login": USERS[token]["login"]}}]})
        return httpx.Response(401, json={"message": "Bad credentials"})


@pytest.fixture
def key(monkeypatch):
    value = new_secret_key()
    monkeypatch.setenv("SWARMFORGE_SECRET_KEY", value)
    monkeypatch.setenv("SWARMFORGE_GITHUB_CLIENT_SECRET", "shh")
    monkeypatch.setenv("FAKE_KEY", "test-key")
    monkeypatch.delenv("SWARMFORGE_ACCOUNT_ID", raising=False)
    yield value
    accounts.deactivate()


def auth_raw(workdir: Path, **auth) -> dict:
    raw = base_raw(workdir)
    raw["auth"] = {"enabled": True, "public_url": PUBLIC, "github_client_id": "Iv-test", "github_app_slug": "swarmforge-test",
                   "owner": "alice", "allowed_logins": ["bob"], "allow_local_sandbox": True, **auth}
    return raw


@pytest.fixture
def auth_cfg(tmp_path, key):
    return parse_config(auth_raw(tmp_path / "work"))


@pytest.fixture
def github():
    return FakeGitHub()


@pytest.fixture
def app(auth_cfg, github):
    from swarmforge.webapp.accounts_app import AccountsApp
    application = AccountsApp(auth_cfg, transport=httpx.MockTransport(github.handler))
    yield application
    application.close()


def sign_in(client: TestClient, code: str) -> httpx.Response:
    start = client.get("/auth/login", follow_redirects=False)
    assert start.status_code == 302
    query = parse_qs(urlsplit(start.headers["location"]).query)
    return client.get("/auth/github/callback", params={"code": code, "state": query["state"][0]}, follow_redirects=False)


def act(client: TestClient, operation: str, target: str = "", args: dict | None = None) -> dict:
    session = client.get("/api/v1/session").json()
    r = client.post("/api/v1/actions", json={"operation": operation, "target": target, "args": args or {}},
                    headers={"Origin": PUBLIC, "X-CSRF-Token": session["csrf_token"], "Idempotency-Key": uuid.uuid4().hex,
                             "X-SwarmForge-Workspace": session["workspace_id"]})
    assert r.status_code == 200, r.text
    return r.json()


# --------------------------------------------------------------------------- encryption

def test_keyring_round_trip_binds_context_and_rotates():
    old, new = new_secret_key(), new_secret_key()
    sealed = Keyring(old).encrypt("ghu_secret", "github:a1:access")
    assert "ghu_secret" not in sealed
    assert Keyring(old).decrypt(sealed, "github:a1:access") == "ghu_secret"
    with pytest.raises(AccountError):  # copied to another account's row: refused
        Keyring(old).decrypt(sealed, "github:b2:access")
    with pytest.raises(AccountError):
        Keyring(new).decrypt(sealed, "github:a1:access")
    rotated = Keyring(new + "," + old)
    assert rotated.decrypt(sealed, "github:a1:access") == "ghu_secret"
    assert Keyring(new).decrypt(rotated.encrypt("x", "c"), "c") == "x"
    with pytest.raises(AccountError):
        Keyring("too-short")


# --------------------------------------------------------------------------- configuration

def test_auth_requires_invite_list_client_id_and_docker(tmp_path, key):
    with pytest.raises(ConfigError, match="allowed_logins"):
        parse_config(auth_raw(tmp_path, allowed_logins=[]))
    with pytest.raises(ConfigError, match="client_id"):
        parse_config(auth_raw(tmp_path, github_client_id=""))
    with pytest.raises(ConfigError, match="docker"):
        parse_config(auth_raw(tmp_path, allow_local_sandbox=False))
    with pytest.raises(ConfigError, match="https"):
        parse_config(auth_raw(tmp_path, public_url="http://sf.example.test"))
    raw = base_raw(tmp_path)
    raw["github"] = {"account_id": "x"}
    with pytest.raises(ConfigError, match="sign-in"):
        parse_config(raw)
    assert parse_config(base_raw(tmp_path)).auth.enabled is False


def test_scoped_workspaces_are_separate_and_owner_keeps_existing_one(auth_cfg):
    owner = {"id": "aaaa", "legacy_workspace": 1}
    guest = {"id": "bbbb", "legacy_workspace": 0}
    mine, theirs = accounts.scope_config(auth_cfg, owner), accounts.scope_config(auth_cfg, guest)
    assert mine.workdir == auth_cfg.workdir and mine.db_path == auth_cfg.db_path
    assert theirs.workdir == auth_cfg.workdir / "accounts" / "bbbb"
    assert theirs.db_path != mine.db_path and theirs.knowledge.resolved_vault == theirs.workdir / "knowledge"
    assert (mine.github.account_id, theirs.github.account_id) == ("aaaa", "bbbb")
    assert auth_cfg.github.account_id is None and auth_cfg.workdir == mine.workdir  # base config untouched
    shell = parse_config({**auth_raw(auth_cfg.workdir.parent / "w2"), "chatbot": {"enable_shell": True}})
    assert accounts.scope_config(shell, guest).chatbot.enable_shell is False
    assert accounts.scope_config(shell, owner).chatbot.enable_shell is True


# --------------------------------------------------------------------------- sign-in and isolation

def test_signed_out_requests_get_sign_in_page_or_401(app):
    with TestClient(app, base_url=PUBLIC) as client:
        page = client.get("/")
        assert page.status_code == 200 and "Sign in with GitHub" in page.text
        assert "default-src 'none'" in page.headers["content-security-policy"]
        for path in ("/api/v1/conversations", "/api/v1/session", "/api/v1/projects", "/api/v1/work", "/assets/x.js"):
            assert client.get(path).status_code == 401
        assert client.get("/", headers={"Host": "evil.example"}).status_code == 400


def test_login_uses_state_and_pkce_and_rejects_foreign_state(app, github):
    with TestClient(app, base_url=PUBLIC) as client:
        start = client.get("/auth/login", follow_redirects=False)
        url = urlsplit(start.headers["location"])
        query = parse_qs(url.query)
        assert f"{url.scheme}://{url.netloc}{url.path}" == "https://github.com/login/oauth/authorize"
        assert query["client_id"] == ["Iv-test"] and query["code_challenge_method"] == ["S256"]
        assert query["redirect_uri"] == [PUBLIC + "/auth/github/callback"]
        assert "scope" not in query  # a GitHub App takes its permissions from the app, not scopes
        bad = client.get("/auth/github/callback", params={"code": "code-alice", "state": "forged"}, follow_redirects=False)
        assert bad.status_code == 400 and not github.exchanges
        # a state that this browser did not start is refused even if the server knows it
        state, _ = app.store.begin_sign_in()
        other = TestClient(app, base_url=PUBLIC)
        assert other.get("/auth/github/callback", params={"code": "code-alice", "state": state}).status_code == 400
        ok = client.get("/auth/github/callback", params={"code": "code-alice", "state": query["state"][0]}, follow_redirects=False)
        assert ok.status_code == 303 and github.exchanges[-1]["code_verifier"]
        replay = client.get("/auth/github/callback", params={"code": "code-alice", "state": query["state"][0]}, follow_redirects=False)
        assert replay.status_code == 400  # each sign-in state works once


def test_invite_only_and_nothing_stored_for_strangers(app, github):
    with TestClient(app, base_url=PUBLIC) as client:
        r = sign_in(client, "code-mallory")
        assert r.status_code == 403 and "invite-only" in r.text
        assert app.store.by_login("mallory") is None
        assert client.get("/api/v1/session").status_code == 401


def test_each_account_sees_only_its_own_conversations_and_projects(app, auth_cfg):
    alice, bob = TestClient(app, base_url=PUBLIC), TestClient(app, base_url=PUBLIC)
    with alice, bob:
        assert sign_in(alice, "code-alice").status_code == 303
        assert sign_in(bob, "code-bob").status_code == 303
        a_session, b_session = alice.get("/api/v1/session").json(), bob.get("/api/v1/session").json()
        assert a_session["account"]["login"] == "alice" and a_session["account"]["owner"] is True
        assert b_session["account"]["login"] == "bob" and b_session["account"]["owner"] is False
        assert a_session["workspace_id"] != b_session["workspace_id"]
        mine = act(alice, "create_conversation", args={"title": "Alice plans"})["conversation_id"]
        theirs = act(bob, "create_conversation", args={"title": "Bob plans"})["conversation_id"]
        assert [c["title"] for c in alice.get("/api/v1/conversations").json()["items"]] == ["Alice plans"]
        assert [c["title"] for c in bob.get("/api/v1/conversations").json()["items"]] == ["Bob plans"]
        assert bob.get(f"/api/v1/conversations/{mine}").status_code == 404
        assert alice.get(f"/api/v1/conversations/{theirs}").status_code == 404
        # renaming someone else's conversation by id changes nothing of theirs
        result = act(bob, "rename_conversation", target=mine, args={"title": "hijacked"})
        assert result["ok"] is False
        assert alice.get(f"/api/v1/conversations/{mine}").json()["conversation"]["title"] == "Alice plans"
        # the owner keeps the existing workspace; others get their own folder and database
        bob_account = app.store.by_login("bob")
        assert (auth_cfg.workdir / "swarmforge.db").is_file()
        assert (auth_cfg.workdir / "accounts" / bob_account["id"] / "swarmforge.db").is_file()
        assert bob.get("/api/v1/projects").json()["total"] == 0


def test_only_owner_can_change_settings(app):
    with TestClient(app, base_url=PUBLIC) as bob:
        sign_in(bob, "code-bob")
        result = act(bob, "save_settings", args={"config_sha": "x", "roles": {}})
        assert result["ok"] is False and "owner" in result["message"]
        assert bob.get("/api/v1/settings/details").json()["editable"] is False


def test_tokens_are_encrypted_and_sign_out_ends_the_session(app, auth_cfg):
    with TestClient(app, base_url=PUBLIC) as client:
        sign_in(client, "code-bob")
        raw = (auth_cfg.workdir / "accounts.db").read_bytes()
        assert b"tok-bob" not in raw and b"refresh-tok-bob" not in raw
        page = client.get("/account")
        assert page.status_code == 200 and "GitHub is connected" in page.text and "bob" in page.text
        assert "https://github.com/apps/swarmforge-test/installations/new" in page.text
        assert client.post("/auth/logout", headers={"Origin": "https://evil.example"}).status_code == 403
        out = client.post("/auth/logout", headers={"Origin": PUBLIC}, follow_redirects=False)
        assert out.status_code == 303
        assert client.get("/api/v1/session").status_code == 401


def test_disconnect_and_disable(app):
    with TestClient(app, base_url=PUBLIC) as client:
        sign_in(client, "code-bob")
        bob = app.store.by_login("bob")
        client.post("/auth/github/disconnect", headers={"Origin": PUBLIC})
        assert app.store.github_status(bob["id"]) == {"connected": False}
        assert "Connect GitHub" in client.get("/account").text
        assert app.store.set_disabled("bob", True)
        assert client.get("/api/v1/session").status_code == 401
        assert sign_in(client, "code-bob").status_code == 403


# --------------------------------------------------------------------------- whose GitHub token

def test_accounts_never_fall_back_to_shared_token(app, monkeypatch):
    from swarmforge.config import GitHubConfig
    from swarmforge.github import get_token
    monkeypatch.setenv("GITHUB_TOKEN", "shared-host-token")
    with TestClient(app, base_url=PUBLIC) as client:
        sign_in(client, "code-bob")
        bob = app.store.by_login("bob")
        assert get_token(GitHubConfig()) is None  # no account in context: nothing, not the host's token
        with accounts.acting_as(bob["id"]):
            assert get_token(GitHubConfig()) == "tok-bob"
        scoped = accounts.scope_config(app.config, bob)
        assert get_token(scoped.github) == "tok-bob"
        app.store.forget_github_token(bob["id"])
        assert get_token(scoped.github) is None


def test_expiring_token_is_refreshed_once_and_dead_one_is_dropped(app, github):
    with TestClient(app, base_url=PUBLIC) as client:
        sign_in(client, "code-alice")
        alice = app.store.by_login("alice")
        with sqlite3.connect(app.store.path) as conn:
            conn.execute("UPDATE github_tokens SET expires_at=? WHERE account_id=?", (time.time() + 60, alice["id"]))
        assert app.store.github_token(alice["id"]) == "tok-alice"
        assert github.refreshes == ["refresh-tok-alice"]
        assert app.store.github_token(alice["id"]) == "tok-alice" and len(github.refreshes) == 1
        with sqlite3.connect(app.store.path) as conn:
            conn.execute("UPDATE github_tokens SET expires_at=? WHERE account_id=?", (time.time() + 60, alice["id"]))
        github.refresh_fails = True
        assert app.store.github_token(alice["id"]) == "tok-alice"  # still valid for a minute: keep it
        with sqlite3.connect(app.store.path) as conn:
            conn.execute("UPDATE github_tokens SET expires_at=? WHERE account_id=?", (time.time() - 1, alice["id"]))
        assert app.store.github_token(alice["id"]) is None
        assert app.store.github_status(alice["id"]) == {"connected": False}


def test_guests_use_github_repositories_only(app, tmp_path):
    from swarmforge.repos import RepoError, normalize_repo
    folder = tmp_path / "local-repo"
    folder.mkdir()
    with TestClient(app, base_url=PUBLIC) as client:
        sign_in(client, "code-alice")
        sign_in(TestClient(app, base_url=PUBLIC), "code-bob")
        alice, bob = app.store.by_login("alice"), app.store.by_login("bob")
        with accounts.acting_as(bob["id"]):
            assert normalize_repo("octo/hello").source == "https://github.com/octo/hello.git"
            for source in (str(folder), "file:///etc", "https://gitlab.com/a/b.git"):
                with pytest.raises(RepoError, match="GitHub repositories only"):
                    normalize_repo(source)
        with accounts.acting_as(alice["id"]):
            assert normalize_repo(str(folder)).local is True


def test_account_worker_gets_its_account_and_loads_its_workspace(app, monkeypatch, tmp_path):
    import yaml

    from swarmforge import runqueue
    from swarmforge.config import load_config
    from swarmforge.db import Store
    with TestClient(app, base_url=PUBLIC) as client:
        sign_in(client, "code-bob")
    bob = app.store.by_login("bob")
    scoped = accounts.scope_config(app.config, bob)
    scoped.source_path = tmp_path / "swarmforge.yaml"
    launched = {}

    class FakePopen:
        def __init__(self, argv, **kwargs):
            launched.update(kwargs)
            self.pid = 4242
    monkeypatch.setattr("subprocess.Popen", FakePopen)
    store = Store(scoped.db_path)
    try:
        assert runqueue.start_worker(scoped, store) == 4242
    finally:
        store.close()
    assert launched["env"]["SWARMFORGE_ACCOUNT_ID"] == bob["id"]
    # the worker process loads the same configuration file and lands in bob's workspace
    accounts.deactivate()
    path = tmp_path / "swarmforge.yaml"
    path.write_text(yaml.safe_dump(auth_raw(app.config.workdir)), encoding="utf-8")
    monkeypatch.setenv("SWARMFORGE_ACCOUNT_ID", bob["id"])
    loaded = load_config(str(path))
    assert loaded.workdir == scoped.workdir and loaded.github.account_id == bob["id"]
    assert accounts.github_token_for(bob["id"]) == "tok-bob"
    monkeypatch.setenv("SWARMFORGE_ACCOUNT_ID", "nobody")
    with pytest.raises(ConfigError, match="does not exist"):
        load_config(str(path))


def test_cli_creates_keys_and_lists_accounts(app, capsys, tmp_path, monkeypatch):
    import yaml

    from swarmforge.cli import main
    assert main(["accounts", "key"]) == 0
    printed = capsys.readouterr().out.strip()
    Keyring(printed)  # a valid key
    with TestClient(app, base_url=PUBLIC) as client:
        sign_in(client, "code-alice")
    path = tmp_path / "swarmforge.yaml"
    path.write_text(yaml.safe_dump(auth_raw(app.config.workdir)), encoding="utf-8")
    assert main(["-c", str(path), "accounts", "list"]) == 0
    out = capsys.readouterr().out
    assert "alice" in out and "owner" in out and "GitHub connected" in out
    assert main(["-c", str(path), "accounts", "disable", "alice"]) == 0
    assert app.store.by_login("alice")["disabled"] == 1
    assert main(["-c", str(path), "accounts", "disable", "nobody"]) == 2


def test_feature_history_mentions_accounts():
    from swarmforge.history import entries
    entry = next(e for e in entries() if e["id"] == "accounts-github-sign-in")
    assert entry.get("preview") is True and json.dumps(entry)
