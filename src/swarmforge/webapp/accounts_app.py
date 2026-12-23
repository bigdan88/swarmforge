"""Shared web app with GitHub sign-in: authenticates each request, then hands it to that person's workspace.

Every signed-in account gets its own, unchanged workspace app (webapp/app.py) built from its own
database and configuration, so a conversation, project, run or file of one account is never in the
database another account's requests read. This layer only adds:

* /auth/login, /auth/github/callback, /auth/logout, /auth/github/disconnect and /account;
* a sign-in page at / for people who are not signed in, and 401 for every other path;
* the account's id on the request context, so its GitHub calls use its own token.
"""
from __future__ import annotations

import hmac
import html
import threading
import time
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .. import accounts
from ..accounts import AccountError
from .hosts import allowed_hosts, public_origin

PAGE_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' https://avatars.githubusercontent.com; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    document = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} · SwarmForge</title><style>
body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f6f7f9;color:#17202a}}
main{{background:#fff;border:1px solid #dde1e6;border-radius:12px;padding:32px;max-width:440px;width:calc(100% - 64px);box-shadow:0 2px 12px rgba(0,0,0,.05)}}
h1{{font-size:22px;margin:0 0 12px}}p{{line-height:1.55;margin:10px 0}}.muted{{color:#5c6773;font-size:14px}}
a.button,button{{display:inline-block;font:inherit;font-weight:600;border-radius:8px;padding:10px 16px;border:1px solid #c9ced4;background:#fff;color:#17202a;text-decoration:none;cursor:pointer;margin:6px 6px 0 0}}
a.primary,button.primary{{background:#1f2328;border-color:#1f2328;color:#fff}}img.avatar{{width:40px;height:40px;border-radius:50%;vertical-align:middle;margin-right:10px}}
form{{display:inline}}ul{{padding-left:18px}}
@media(prefers-color-scheme:dark){{body{{background:#0d1117;color:#e6edf3}}main{{background:#161b22;border-color:#30363d}}.muted{{color:#8b949e}}a.button,button{{background:#21262d;border-color:#30363d;color:#e6edf3}}a.primary,button.primary{{background:#e6edf3;color:#0d1117}}}}
</style></head><body><main>{body}</main></body></html>"""
    return HTMLResponse(document, status_code=status, headers={"Content-Security-Policy": PAGE_CSP, "Cache-Control": "no-store",
                                                               "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"})


class AccountsApp:
    """ASGI app for a SwarmForge shared by several people. Construct with a base (unscoped) configuration."""

    def __init__(self, config, *, transport: httpx.BaseTransport | None = None, workspace_factory=None):
        if not config.auth.enabled:
            raise AccountError("auth.enabled is off; start the web app without accounts")
        self.config = config
        self.store = accounts.store_for_config(config, transport=transport)
        if self.store.keyring is None:
            raise AccountError(f"Set {config.auth.secret_key_env} (create one with: swarmforge accounts key)")
        if self.store.oauth is None or not self.store.oauth.client_secret:
            raise AccountError(f"Set {config.auth.github_client_secret_env} to the GitHub App's client secret")
        accounts.activate(self.store)
        self.origin = public_origin(config.auth.public_url)
        self.secure = urlsplit(self.origin).scheme == "https"
        self.hosts = allowed_hosts([self.origin])  # same Host guard as the workspace apps (DNS rebinding)
        self.session_cookie = "__Host-swarmforge_account" if self.secure else "swarmforge_account"
        self.state_cookie = "__Host-swarmforge_signin" if self.secure else "swarmforge_signin"
        self._workspaces: dict[str, Any] = {}
        self._stores: list = []
        self._lock = threading.Lock()
        self._factory = workspace_factory or self._build_workspace
        self.auth = self._auth_routes()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _cookies(scope) -> dict[str, str]:
        jar = SimpleCookie()
        for name, value in scope.get("headers", []):
            if name == b"cookie":
                try:
                    jar.load(value.decode("latin-1"))
                except Exception:  # noqa: BLE001 - a malformed cookie header is just no session
                    return {}
        return {k: m.value for k, m in jar.items()}

    @staticmethod
    def _header(scope, wanted: bytes) -> str:
        for name, value in scope.get("headers", []):
            if name == wanted:
                return value.decode("latin-1")
        return ""

    def _host_allowed(self, scope) -> bool:
        host = self._header(scope, b"host")
        if host.startswith("["):
            name = host.split("]")[0] + "]"
        else:
            name = host.rsplit(":", 1)[0] if ":" in host else host
        return name.lower() in self.hosts

    def account_for(self, scope) -> dict | None:
        return self.store.session_account(self._cookies(scope).get(self.session_cookie))

    def public_account(self, account: dict) -> dict:
        return {"login": account["login"], "name": account.get("name"), "avatar_url": account.get("avatar_url"),
                "owner": bool(account.get("legacy_workspace")), "account_url": "/account"}

    def _build_workspace(self, account: dict):
        from ..db import Store
        from ..services.dashboard import DashboardActions
        from .app import create_app
        scoped = accounts.scope_config(self.config, account)
        with accounts.acting_as(account["id"]):  # background threads started now keep this account
            store = Store(scoped.db_path)
            self._stores.append(store)
            actions = DashboardActions(store, scoped, settings_editable=bool(account.get("legacy_workspace")))
            return create_app(scoped.db_path, config=scoped, actions=actions, account=self.public_account(account),
                              public_urls=[self.origin])

    def workspace(self, account: dict):
        with self._lock:
            app = self._workspaces.get(account["id"])
            if app is None:
                app = self._workspaces[account["id"]] = self._factory(account)
            return app

    def close(self) -> None:
        for store in self._stores:
            store.close()
        accounts.deactivate()

    # ------------------------------------------------------------------ ASGI
    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    self.close()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        if not self._host_allowed(scope):
            await JSONResponse({"detail": "Invalid host header"}, status_code=400)(scope, receive, send)
            return
        path = scope["path"]
        if path.startswith("/auth/") or path == "/account":
            await self.auth(scope, receive, send)
            return
        account = self.account_for(scope)
        if account is None:
            if path == "/" and scope["method"] in ("GET", "HEAD"):
                response: Response = self._sign_in_page()
            else:
                response = JSONResponse({"detail": "Sign in to SwarmForge first. Reload the page to sign in.",
                                         "code": "signed_out"}, status_code=401)
            await response(scope, receive, send)
            return
        app = self.workspace(account)
        with accounts.acting_as(account["id"]):
            await app(scope, receive, send)

    # ------------------------------------------------------------------ pages
    def _sign_in_page(self, note: str = "", status: int = 200) -> HTMLResponse:
        extra = f'<p class="muted">{html.escape(note)}</p>' if note else ""
        return _page("Sign in", f"""<h1>SwarmForge</h1><p>Sign in with your GitHub account. Your conversations, projects
and runs are yours alone, and SwarmForge works on your repositories with your own GitHub access.</p>{extra}
<a class="button primary" href="/auth/login">Sign in with GitHub</a>""", status)

    def _same_origin(self, request: Request) -> bool:
        origin = request.headers.get("origin")
        if origin is not None:
            return hmac.compare_digest(origin, self.origin)
        return request.headers.get("sec-fetch-site") == "same-origin"

    def _allowed(self, login: str) -> bool:
        a = self.config.auth
        names = {x.lower() for x in a.allowed_logins} | ({a.owner.lower()} if a.owner else set())
        return a.allow_any_github_user or login.lower() in names

    def _install_url(self) -> str | None:
        slug = self.config.auth.github_app_slug
        return f"{self.config.auth.github_url.rstrip('/')}/apps/{slug}/installations/new" if slug else None

    def _auth_routes(self) -> FastAPI:
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        store, oauth = self.store, self.store.oauth
        assert oauth is not None
        days = self.config.auth.session_days

        def set_cookie(response: Response, name: str, value: str, max_age: int) -> None:
            response.set_cookie(name, value, max_age=max_age, path="/", httponly=True, secure=self.secure, samesite="lax")

        @app.get("/auth/login")
        def login():
            state, verifier = store.begin_sign_in()
            response = RedirectResponse(oauth.authorize_url(state, verifier), status_code=302)
            set_cookie(response, self.state_cookie, state, accounts.STATE_LIFETIME_S)
            return response

        @app.get("/auth/github/callback")
        def callback(request: Request, code: str = "", state: str = "", error: str = ""):
            expected = request.cookies.get(self.state_cookie, "")
            if error:
                return self._sign_in_page("GitHub sign-in was cancelled.", 400)
            if not code or not state or not expected or not hmac.compare_digest(state, expected):
                return self._sign_in_page("That sign-in link expired or came from another browser. Try again.", 400)
            verifier = store.take_sign_in(state)
            if verifier is None:
                return self._sign_in_page("That sign-in link expired. Try again.", 400)
            try:
                grant = oauth.exchange(code, verifier)
                user = oauth.user(grant["access_token"])
            except (AccountError, httpx.HTTPError):
                return self._sign_in_page("GitHub could not complete the sign-in. Try again in a moment.", 502)
            login_name = str(user.get("login") or "")
            if not login_name or not isinstance(user.get("id"), int):
                return self._sign_in_page("GitHub returned an incomplete profile. Try again.", 502)
            if not self._allowed(login_name):
                return _page("Invite only", f"""<h1>Invite only</h1><p>This SwarmForge is invite-only, and
<strong>{html.escape(login_name)}</strong> is not on its list. Ask its owner to add your GitHub login.</p>
<p class="muted">Nothing from your GitHub account was stored.</p>""", 403)
            account = store.upsert_github_user(user, owner_login=self.config.auth.owner)
            if account["disabled"]:
                return _page("Account disabled", "<h1>Account disabled</h1><p>Ask the owner of this SwarmForge to turn it back on.</p>", 403)
            store.save_github_token(account["id"], grant)
            response = RedirectResponse("/", status_code=303)
            set_cookie(response, self.session_cookie, store.create_session(account["id"], days), days * 86400)
            response.delete_cookie(self.state_cookie, path="/", secure=self.secure, httponly=True, samesite="lax")
            return response

        @app.post("/auth/logout")
        def logout(request: Request):
            if not self._same_origin(request):
                return JSONResponse({"detail": "Cross-origin request refused"}, status_code=403)
            store.end_session(request.cookies.get(self.session_cookie))
            response = RedirectResponse("/", status_code=303)
            response.delete_cookie(self.session_cookie, path="/", secure=self.secure, httponly=True, samesite="lax")
            return response

        @app.post("/auth/github/disconnect")
        def disconnect(request: Request):
            account = store.session_account(request.cookies.get(self.session_cookie))
            if account is None:
                return RedirectResponse("/", status_code=303)
            if not self._same_origin(request):
                return JSONResponse({"detail": "Cross-origin request refused"}, status_code=403)
            store.forget_github_token(account["id"])
            return RedirectResponse("/account", status_code=303)

        @app.get("/account")
        def account_page(request: Request):
            account = store.session_account(request.cookies.get(self.session_cookie))
            if account is None:
                return RedirectResponse("/", status_code=303)
            status = store.github_status(account["id"])
            installs_html = ""
            install = self._install_url()
            if status["connected"]:
                try:
                    token = store.github_token(account["id"])
                    found = oauth.installations(token) if token else []
                    names = [str((i.get("account") or {}).get("login", "")) for i in found][:20]
                    installs_html = ("<p>SwarmForge can work in repositories you installed the app on for: "
                                     + ", ".join(f"<strong>{html.escape(n)}</strong>" for n in names if n) + ".</p>") if names else (
                        "<p>The app is not installed on any of your repositories yet, so runs can only read public ones.</p>")
                except (AccountError, httpx.HTTPError):
                    installs_html = '<p class="muted">GitHub did not say which repositories the app can use right now.</p>'
                github_html = "<p>GitHub is connected.</p>" + installs_html
                if install:
                    github_html += f'<a class="button" href="{html.escape(install)}">Choose repositories on GitHub</a>'
                github_html += '<form method="post" action="/auth/github/disconnect"><button>Remove GitHub access</button></form>'
            else:
                github_html = ('<p>GitHub is not connected, so runs cannot open pull requests or read private repositories.</p>'
                               '<a class="button primary" href="/auth/login">Connect GitHub</a>')
            avatar = account.get("avatar_url") or ""
            avatar_html = f'<img class="avatar" alt="" src="{html.escape(avatar)}">' if avatar.startswith("https://avatars.githubusercontent.com/") else ""
            role = "Owner: you can change settings." if account["legacy_workspace"] else "Your workspace is separate from everyone else's."
            return _page("Account", f"""<h1>{avatar_html}{html.escape(account['login'])}</h1><p class="muted">{role}</p>
<h2 style="font-size:16px;margin-top:22px">GitHub</h2>{github_html}
<p style="margin-top:22px"><a class="button" href="/">Back to SwarmForge</a>
<form method="post" action="/auth/logout"><button>Sign out</button></form></p>""")

        return app


def create_accounts_app(config, **kwargs) -> AccountsApp:
    return AccountsApp(config, **kwargs)


def account_summary(config) -> list[dict]:
    """Accounts with their workspace folders, for `swarmforge accounts list`."""
    store = accounts.store_for_config(config)
    rows = []
    for row in store.list():
        rows.append({"login": row["login"], "owner": bool(row["legacy_workspace"]), "disabled": bool(row["disabled"]),
                     "github": bool(row["github_connected"]), "workspace": str(accounts.workspace_dir(Path(config.workdir), row)),
                     "last_login": time.strftime("%Y-%m-%d %H:%M", time.localtime(row["last_login_at"])) if row["last_login_at"] else ""})
    return rows
