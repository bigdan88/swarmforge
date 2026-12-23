"""Launch with python -m swarmforge.webapp --db PATH [--port 8600] [--host ADDR] [--public-url URL]."""
from __future__ import annotations

import argparse
import importlib
import os
from pathlib import Path
import sys

from .hosts import PUBLIC_URL_ENV, is_loopback_bind, public_origins


def _interface_dependencies(parser):
    modules = {}
    for name in ("fastapi", "pydantic", "uvicorn"):
        try:
            modules[name] = importlib.import_module(name)
        except ImportError as exc:
            parser.error(
                f"Cannot load interface dependency '{name}' ({exc}).\n"
                f"Python environment: {sys.executable}\n"
                'In this same activated environment, run: python -m pip install -e ".[interface]"'
            )
    if not hasattr(modules["pydantic"].BaseModel, "model_validate"):
        parser.error('The interface requires Pydantic 2. Run: python -m pip install -e ".[interface]"')
    return modules["uvicorn"]


def _warn_exposure(host, public_urls, *, actions):
    what = "browse your work and use its controls (start workers, launch projects, approve pushes)" if actions else "browse your work"
    if not is_loopback_bind(host):
        print(f"WARNING: listening on {host}. The dashboard has no login; anyone who can reach this address can {what}. "
              "Keep it on a private network or behind private access such as Cloudflare Access.", file=sys.stderr)
    for url in public_urls:
        print(f"Trusting browser address {url}. Anyone who can open it can {what}; "
              "make sure it sits behind private access such as Cloudflare Access.", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="SwarmForge React dashboard (localhost only unless --host/--public-url; browsing by default)")
    parser.add_argument("--db", type=Path, help="Existing database; defaults to the configured database")
    parser.add_argument("--port", type=int, default=8600)
    parser.add_argument("--host", default="127.0.0.1",
                        help="Address to listen on (default 127.0.0.1). The dashboard has no login: anything other than "
                             "loopback lets every machine that can reach this address use it, so only do this on a "
                             "private network or behind private access such as Cloudflare Access")
    parser.add_argument("--public-url", action="append", default=[], metavar="URL",
                        help="Browser address to trust in addition to localhost, e.g. https://demo.example.com "
                             f"(repeatable; also read comma-separated from {PUBLIC_URL_ENV}). Put that address "
                             "behind private access such as Cloudflare Access; anyone who can open it can use the dashboard")
    parser.add_argument("--runs-root", type=Path, help="Retained runs directory; defaults to the database directory's runs folder")
    parser.add_argument("--config", type=Path, help="Configuration for model/team views and controls")
    parser.add_argument("--allow-actions", action="store_true", help="Enable authenticated human controls and a durable request journal")
    parser.add_argument("--demo", action="store_true", help="Interactive disposable sample data with simulated models and worker; no API calls")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")
    if not args.host.strip():
        parser.error("--host needs an address, for example 127.0.0.1")
    try:
        public_urls = public_origins([*args.public_url, os.environ.get(PUBLIC_URL_ENV, "")])
    except ValueError as exc:
        parser.error(str(exc))
    uvicorn = _interface_dependencies(parser)
    from .frontend_build import ensure_current
    ensure_current()  # pulled new code? rebuild the page before serving it, or say why not
    # Dependency checks are separate so an internal application import failure
    # remains visible instead of being mislabeled as a missing optional extra.
    from .app import create_app
    if args.demo:
        if args.db is not None or args.config is not None or args.runs_root is not None or args.allow_actions:
            parser.error("Demo uses its own temporary workspace; combine it only with --port, --host and --public-url")
        from tempfile import TemporaryDirectory
        from .demo import create_demo
        with TemporaryDirectory(prefix="swarmforge-react-demo-") as directory:
            config, store, actions = create_demo(Path(directory))
            try:
                _warn_exposure(args.host, public_urls, actions=False)  # simulated controls, no spending
                uvicorn.run(create_app(config.db_path, config=config, actions=actions, demo=True, public_urls=public_urls),
                            host=args.host, port=args.port)
            finally:
                store.close()
        return
    config = None
    if args.db is None or args.config is not None:
        from swarmforge.config import load_config
        config = load_config(str(args.config) if args.config else None)
    if config is not None and config.auth.enabled:
        # Shared app with GitHub sign-in: one workspace (database, runs, worker) per account.
        if args.db is not None or args.runs_root is not None:
            parser.error("With auth.enabled every account has its own database; drop --db and --runs-root")
        from .accounts_app import AccountsApp
        if not is_loopback_bind(args.host):
            print(f"Listening on {args.host}; everyone must sign in with GitHub (auth.allowed_logins).", file=sys.stderr)
        uvicorn.run(AccountsApp(config), host=args.host, port=args.port)
        return
    if args.db is None:
        args.db = config.db_path
    if not args.db.is_file():
        parser.error("Database does not exist; this preview never creates one")
    if args.runs_root is not None and not args.runs_root.is_dir():
        parser.error("Runs directory does not exist; this preview never creates one")
    if args.allow_actions and config is not None and args.db.resolve() != config.db_path.resolve():
        parser.error("Controls require the database selected by this configuration")
    store = None
    try:
        actions = None
        if args.allow_actions:
            from swarmforge.db import Store
            from swarmforge.services.dashboard import DashboardActions
            store = Store(args.db)
            actions = DashboardActions(store, config)
        _warn_exposure(args.host, public_urls, actions=actions is not None)
        uvicorn.run(create_app(args.db, runs_root=args.runs_root, config=config, actions=actions, public_urls=public_urls),
                    host=args.host, port=args.port)
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    main()
