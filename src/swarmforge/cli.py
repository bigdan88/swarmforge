"""Command-line interface: `swarmforge <command>`."""
from __future__ import annotations

from .shapes import MODES as TEAM_MODES
import argparse
import asyncio
import json
import re
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from .config import ConfigError, load_config
from .db import Store
from .services.runs import request_cancel

DEV_IMAGE = "swarmforge-dev-sandbox:latest"
TERMINAL = {"COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "BUDGET_EXCEEDED"}


def _store(cfg) -> Store:
    return Store(cfg.db_path)


def _ask(question: str) -> bool:
    if not sys.stdin.isatty():
        print(f"{question} -> no interactive terminal; declining. Re-run with --yes to pre-approve.")
        return False
    ans = input(f"\n>>> {question} [y/N] ").strip().lower()
    return ans in ("y", "yes")


# -------------------------------------------------------------------- run
def cmd_run(args, cfg) -> int:
    from .approvals import dashboard_approver, prompt_approver
    from .orchestrator import Orchestrator
    store = _store(cfg)
    if args.max_cycles is not None:
        cfg.limits.max_repair_cycles = args.max_cycles
    if args.budget is not None:
        cfg.limits.budget_usd = args.budget
    if args.max_runtime_hours is not None:
        cfg.limits.max_runtime_s = int(args.max_runtime_hours * 3600)
    if getattr(args, "topology", None):
        cfg.topology.shape = args.topology
    mode = "yes" if args.yes else args.approval
    holder = {}

    def make(c, seed=None, heal_context=None, heal_of=None, attempt=None):
        o = Orchestrator(c, store, mode="single" if args.single else getattr(args, "mode", "swarm"), single_role=args.role,
                         test_command=args.test_command, sandbox_image=args.sandbox_image,
                         seed_run_id=seed, heal_of=heal_of, heal_attempt=attempt, heal_context=heal_context,
                         retry_of=getattr(args, "retry_of", None))
        holder["orch"] = o
        if mode == "yes":
            o.approve = lambda q: True  # noqa: E731
        elif mode == "dashboard":
            o.approve = dashboard_approver(store, lambda: holder["orch"].run_id, c.approval.timeout_s)
        else:
            o.approve = prompt_approver
        return o
    if args.yes:
        print("note: --yes pre-approves pushing the branch and opening a draft PR (recorded as an intervention)")
    issue_url = args.issue if args.issue and args.issue.startswith("http") else None
    issue_file = args.issue_file or (args.issue if args.issue and not args.issue.startswith("http") else None)

    async def go():
        from .postmortem import heal
        rid = await make(cfg, seed=args.continue_from).execute(
            issue_url=issue_url, issue_file=issue_file, repo=args.repo, base_branch=args.base, run_id=args.run_id)

        async def launch(c, seed, ctx, heal_of, attempt):
            return await make(c, seed, ctx, heal_of, attempt).execute(
                issue_url=issue_url, issue_file=issue_file, repo=args.repo, base_branch=args.base)
        return await heal(cfg, store, rid, launch, attempts=args.heal_attempts, echo=print)
    try:
        run_id = asyncio.run(go())
    except KeyboardInterrupt:
        print("interrupted")
        return 130
    run = store.get_run(run_id)
    print(f"\nRun {run_id}: {run['state']} - {run['state_reason'] or ''}")
    print(f"Report: {Path(run['run_dir']) / 'report.md'}")
    if run["pr_url"]:
        print(f"Draft PR: {run['pr_url']}")
    return 0 if run["state"] == "COMPLETED" else 1


# ------------------------------------------------------------- inspection
def _fmt_age(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "-"


def cmd_runs(args, cfg) -> int:
    store = _store(cfg)
    rows = store.list_runs(args.limit)
    if args.json:
        result = []
        for r in rows:
            c = store.cost_summary(r["id"])
            result.append({
                "id": r["id"],
                "mode": r["mode"],
                "state": r["state"],
                "state_reason": r.get("state_reason"),
                "issue_title": r.get("issue_title"),
                "issue_url": r.get("issue_url"),
                "repo": r.get("repo"),
                "created_at": r["created_at"],
                "finished_at": r.get("finished_at"),
                "cost_usd": c["total"],
                "total_tokens": c["total_tokens"],
            })
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    if not rows:
        print("no runs yet")
        return 0
    print(f"{'RUN ID':24} {'MODE':6} {'STATE':22} {'COST':>9}  {'STARTED':16}  ISSUE")
    for r in rows:
        c = store.cost_summary(r["id"])
        print(f"{r['id']:24} {r['mode']:6} {r['state']:22} ${c['total']:8.4f}  {_fmt_age(r['created_at']):16}  "
              f"{(r['issue_title'] or r['issue_url'] or '')[:60]}")
    return 0


def cmd_failures(args, cfg) -> int:
    from .postmortem import CATEGORIES
    store = _store(cfg)
    rows = store.failures(args.limit)
    if args.json:
        json.dump(rows, sys.stdout, indent=2, default=str)
        sys.stdout.write("\n")
        return 0
    if not rows:
        print("no failures recorded")
        return 0
    for f in rows:
        print(f"{_fmt_age(f['created_at'])}  {f['run_id']}  {CATEGORIES.get(f['category'], f['category'])}")
        print(f"  task:    {(f['title'] or '')[:90]}")
        print(f"  why:     {(f['root_cause'] or '')[:300]}")
        print(f"  fix:     {(f['fix'] or '')[:300]}")
        if f["outcome"]:
            print(f"  outcome: {f['outcome']}")
        print()
    return 0


def cmd_diagnose(args, cfg) -> int:
    from .postmortem import CATEGORIES, diagnose
    store = _store(cfg)
    run = store.get_run(args.run_id)
    if not run:
        print(f"no run {args.run_id}")
        return 1
    d = asyncio.run(diagnose(cfg, store, run["id"]))
    if not d:
        print("nothing to diagnose (the run completed, was cancelled, or is still running)")
        return 0
    print(f"{CATEGORIES.get(d.category, d.category)} (by {d.diagnosed_by})\n\nWhy: {d.root_cause}\n\nFix: {d.fix}")
    return 0


def cmd_ask(args, cfg) -> int:
    from .chatbot import ChatError, ask

    store = _store(cfg)
    try:
        result = ask(cfg, store, args.question, max_runs=args.max_runs, conversation=args.conversation)
    except (ChatError, ConfigError) as e:
        print(f"chatbot: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({
            "question": args.question,
            "answer": result["answer"],
            "role": result["role"],
            "model": result["model"],
        }))
    else:
        print(result["answer"])
        acts = result.get("actions") or {}
        for t in acts.get("tasks") or []:
            print(f"\n💡 suggested task: {t['title']} (size {t['size']})\n   {t['why']}")
        for f in acts.get("fixes") or []:
            print(f"\n🩺 {f['run_id']}: {f['summary']}")
            for o in f["options"]:
                print(f"   - {o['label']}: {o['instructions'][:160]}")
        if acts.get("tasks") or acts.get("fixes"):
            print("\nOpen the dashboard's Chat page to launch these with one click.")
    return 0


def cmd_status(args, cfg) -> int:
    store = _store(cfg)
    run = store.get_run(args.run_id)
    if not run:
        if args.json:
            print(json.dumps({"error": f"run not found: {args.run_id}"}))
            return 2
        print(f"run not found: {args.run_id}")
        return 2
    c = store.cost_summary(run["id"])
    from .execution import snapshot, progress_text
    if args.json:
        tasks = store.tasks(run["id"])
        for t in tasks:
            t["depends_on"] = t.get("depends_on") or []
        out = {
            "id": run["id"],
            "mode": run["mode"],
            "state": run["state"],
            "state_reason": run["state_reason"],
            "execution": snapshot(store, run["id"]),
            "issue_title": run["issue_title"],
            "issue_url": run["issue_url"],
            "repo": run["repo"],
            "created_at": run["created_at"],
            "finished_at": run["finished_at"],
            "cost_usd": c["total"],
            "total_tokens": c["total_tokens"],
            "integration_branch": run["integration_branch"],
            "pr_url": run["pr_url"],
            "repair_cycle": run["repair_cycle"],
            "interventions": len(store.interventions(run["id"])),
            "tasks": [
                {
                    "task_key": t["task_key"],
                    "kind": t["kind"],
                    "cycle": t["cycle"],
                    "title": t["title"],
                    "role": t["role"],
                    "model": t["model"],
                    "state": t["state"],
                    "depends_on": t["depends_on"],
                }
                for t in tasks
            ],
        }
        print(json.dumps(out))
        return 0
    elapsed = (run["finished_at"] or time.time()) - run["created_at"]
    print(f"Run        {run['id']}  ({run['mode']})")
    print(f"Issue      {run['issue_title'] or '-'}  [{run['issue_url'] or '-'}]")
    print(f"State      {run['state']}" + (f" - {run['state_reason']}" if run["state_reason"] else ""))
    print(f"Elapsed    {int(elapsed // 60)}m{int(elapsed % 60):02d}s   repair cycle {run['repair_cycle']}")
    print(f"Cost       ${c['total']:.4f} (provider-reported ${c['measured']:.4f}, estimated ${c['estimated']:.4f}) "
          f"of ${run['budget_usd']:.2f};  tokens {c['total_tokens']:,}")
    print(f"Branch     {run['integration_branch'] or '-'}")
    print(f"PR         {run['pr_url'] or '-'}")
    print(f"Interventions {len(store.interventions(run['id']))}")
    progress = progress_text(store, run["id"])
    if progress:
        print(progress)
    print("\nTasks:")
    for t in store.tasks(run["id"]):
        print(f"  {t['task_key']:14} {t['state']:11} {t['role'] or '':20} {(t['model'] or '')[:36]:36} {(t['title'] or '')[:50]}")
    tr = store.test_runs(run["id"])
    if tr:
        t = tr[-1]
        print(f"\nLast tests [{t['label']}]: exit {t['exit_code']}, {t['passed']} passed, {t['failed']} failed, {t['errors']} errors")
    return 0


def _print_event(e):
    who = f"[{e['task_key']}/{e['role']}] " if e["role"] else (f"[{e['task_key']}] " if e["task_key"] else "")
    print(f"{datetime.fromtimestamp(e['ts']):%H:%M:%S} {e['level'].upper():5} {e['kind']:9} {who}{e['message']}")


def cmd_logs(args, cfg) -> int:
    store = _store(cfg)
    run = store.get_run(args.run_id)
    if not run:
        print(f"run not found: {args.run_id}")
        return 2
    evs = store.events(run["id"])
    if args.tail:
        evs = evs[-args.tail:]
    last = 0
    for e in evs:
        _print_event(e)
        last = e["id"]
    if args.follow:
        try:
            while True:
                time.sleep(1.5)
                for e in store.events(run["id"], after_id=last):
                    _print_event(e)
                    last = e["id"]
                if store.get_run(run["id"])["state"] in TERMINAL and not store.events(run["id"], after_id=last):
                    break
        except KeyboardInterrupt:
            pass
    return 0


def cmd_cancel(args, cfg) -> int:
    store = _store(cfg)
    run = store.get_run(args.run_id)
    if not run:
        print(f"run not found: {args.run_id}")
        return 2
    if run["state"] in TERMINAL:
        print(f"run already finished ({run['state']})")
        return 0
    request_cancel(store, run["id"])
    store.event(run["id"], "cancel", "cancel requested from CLI", level="warn")
    print(f"cancel requested for {run['id']}; the watchdog stops its task lineage and underlying work")
    return 0


def cmd_report(args, cfg) -> int:
    from .report import build_report
    store = _store(cfg)
    run = store.get_run(args.run_id)
    if not run:
        print(f"run not found: {args.run_id}")
        return 2
    text = build_report(store, run["id"])
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"wrote {args.output}")
    else:
        print(text)
    return 0


def cmd_dashboard(args, cfg) -> int:
    app = Path(__file__).with_name("dashboard.py")
    if not shutil.which("streamlit") and not _has_module("streamlit"):
        print("streamlit is not installed: pip install 'swarmforge[dashboard]'")
        return 2
    theme = getattr(args, "theme", "auto")
    env = dict(os.environ, SWARMFORGE_DB=str(cfg.db_path), SWARMFORGE_CONFIG=str(cfg.source_path),
               SWARMFORGE_DASH_THEME=theme,
               SWARMFORGE_DASH_ARGS=json.dumps({"port": args.port, "lan": bool(args.lan), "theme": theme}))
    url = f"http://localhost:{args.port}"
    address = "127.0.0.1"
    if args.lan:
        if not os.environ.get("SWARMFORGE_DASH_PASSWORD"):
            print("--lan makes the dashboard reachable from other devices, so it needs a password first.\n"
                  "Add a line like  SWARMFORGE_DASH_PASSWORD=pick-a-long-passphrase  to your .env, then retry.")
            return 2
        address = "0.0.0.0"
    print(f"SwarmForge dashboard: {url}  (Ctrl+C to stop; runs started from it keep running)")
    if args.lan:
        for ip in _lan_ips():
            print(f"  from your iPad / other devices: http://{ip}:{args.port}")
        print("  (allow Python through the Windows firewall for private networks if the page doesn't load)")
    if not args.no_browser:
        import threading
        import webbrowser
        threading.Timer(2.5, lambda: webbrowser.open(url)).start()
    cmd = [sys.executable, "-m", "streamlit", "run", str(app), "--server.port", str(args.port),
           "--server.address", address, "--server.headless", "true", "--browser.gatherUsageStats", "false",
           # "viewer" keeps the ⋮ menu (its System/Light/Dark theme switch) without developer options;
           # "minimal" would remove the menu and with it the only working theme switch
           "--client.toolbarMode", "viewer",
           # code changes arrive through Update & restart; Streamlit's file watcher would otherwise unload
           # SwarmForge modules while a page is running whenever a file changes (e.g. during `git pull`)
           "--server.fileWatcherType", "none"]
    # No --theme.base: forcing a base theme removes Streamlit's light/dark switch. --theme is only the
    # starting theme for a browser that hasn't chosen one (the dashboard applies it via that switch).
    p = subprocess.Popen(cmd, env=env)
    try:
        return p.wait()
    except KeyboardInterrupt:          # Ctrl+C: stop Streamlit quietly and for sure (it can hang at "Stopping...")
        print("\nstopping the dashboard…")
        try:
            p.wait(timeout=5)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
            else:
                p.kill()
        return 0


def _lan_ips() -> list[str]:
    import socket
    ips = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("10.255.255.255", 1))  # no packet is sent; picks the outgoing interface
            ips.add(sk.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127.")) or ["<this-computer's-IP>"]


def _has_module(m: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(m) is not None


# ------------------------------------------------------------------ check
def cmd_verify(args, cfg) -> int:
    """Run a repository's declared application checks without starting agents or model calls."""
    from dataclasses import asdict
    from .deps import ensure_deps
    from .sandbox import make_sandbox
    from .verification import (CONTRACT_FILE, install_application, parse_checks, prepare_workspace,
                               run_checks)
    from .workspace import GitWorkspace
    repo = Path(args.repo).resolve()
    if args.timeout <= 0:
        raise ValueError("Verification timeout must be positive")
    contract = Path(args.contract).resolve() if args.contract else repo / CONTRACT_FILE
    raw = json.loads(contract.read_text(encoding="utf-8"))
    checks = parse_checks(raw["checks"] if isinstance(raw, dict) else raw)
    if not checks:
        raise ValueError("The verification contract contains no application checks")
    artifacts = Path(args.artifacts).resolve()
    import uuid
    target = artifacts / ("workspace-" + uuid.uuid4().hex[:8])
    if artifacts == repo or repo in artifacts.parents and ".swarmforge" not in artifacts.relative_to(repo).parts:
        raise ValueError("Use an artifacts directory outside the repository or under .swarmforge")
    artifacts.mkdir(parents=True, exist_ok=True)
    prepare_workspace(repo, target)
    sandbox = make_sandbox(cfg.sandbox)
    async def execute():
        if cfg.sandbox.dependency_install:
            status, _, _ = await ensure_deps(sandbox, target, network=cfg.sandbox.install_network,
                                             timeout_s=cfg.sandbox.install_timeout_s, cache_dir=cfg.workdir / "pipcache")
            if status == "failed":
                print("blocked: application dependencies could not be installed")
                return 2
        problem = await install_application(sandbox, target, artifacts, args.timeout)
        if problem:
            print("blocked: " + problem)
            return 2
        results = await run_checks(sandbox, target, checks, artifacts, commit_sha=GitWorkspace.head(repo), timeout_s=args.timeout)
        print(json.dumps([asdict(row) for row in results], indent=2))
        return 0 if all(row.status == "passed" for row in results) else 2
    return asyncio.run(execute())


def cmd_check(args, cfg) -> int:
    from .checks import run_checks
    return asyncio.run(run_checks(cfg, live=args.live, roles=args.roles))


def cmd_sandbox(args, cfg) -> int:
    from .sandbox import DockerSandbox
    sb = DockerSandbox(cfg.sandbox)
    if args.action == "build":
        if args.dev:
            if not sb.image_exists():
                print(f"building base image {cfg.sandbox.image} first ...", flush=True)
                if sb.build_image().returncode != 0:
                    print("base image build failed")
                    return 1
            print(f"building {DEV_IMAGE} (adds git, httpx, PyYAML, pytest-asyncio, streamlit, pandas "
                  "so SwarmForge can test itself) ...", flush=True)
            p = sb.build_image(dockerfile="Dockerfile.dev-sandbox", tag=DEV_IMAGE,
                               build_args={"BASE": cfg.sandbox.image})
            print("dev sandbox image built" if p.returncode == 0 else f"build failed (exit {p.returncode})")
            return p.returncode
        print(f"building {cfg.sandbox.image} from {cfg.sandbox.base_image} "
              "(first build downloads the base image; usually 1-3 minutes) ...", flush=True)
        p = sb.build_image()
        print("sandbox image built" if p.returncode == 0 else
              f"build failed (exit {p.returncode}); see docs/TROUBLESHOOTING.md")
        return p.returncode
    return 0


def cmd_visual(args, cfg) -> int:
    from . import visual
    tabs = [t.strip() for t in (getattr(args, "tabs", "") and args.tabs.split(",") or []) if t.strip()] or None
    try:
        if args.visual_cmd == "check-layout":
            try:
                widths = [int(w.strip()) for w in args.widths.split(",") if w.strip()]
            except ValueError:
                print(f"visual check-layout: invalid --widths {args.widths!r} "
                      "(expected comma-separated integers)", file=sys.stderr)
                return 2
            if not widths or any(not 240 <= w <= 3000 for w in widths):
                print("visual check-layout: widths must be integers between 240 and 3000",
                      file=sys.stderr)
                return 2
            try:
                report = visual.render_breakpoints(tab=args.tab, widths=widths, repo=args.repo,
                                                    url=args.url, out_dir=args.out,
                                                    port=args.port)
            except (visual.RegressError, OSError) as e:
                print(f"visual check-layout: {e}", file=sys.stderr)
                return 2
            print(json.dumps(report, indent=2))
            return 0 if report["ok"] else 1
        if args.visual_cmd == "regress":
            result = visual.regress(args.branch, args.base, repo=args.repo,
                                    threshold=args.threshold, tabs=tabs, port=args.port)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(f"{'tab':<16} {'theme':<8} {'diff':>8}  status")
                for row in result["tabs"]:
                    print(f"{row['tab']:<16} {row['theme']:<8} {row['score'] * 100:>7.2f}%  {row['status']}")
                for f in result["findings"]:
                    print(f"[major] {f['title']}")
            return 0 if result["ok"] else 1
        written = visual.update_golden(repo=args.repo, branch=args.branch, tabs=tabs, port=args.port)
        for p in written:
            print(f"golden image written: {p}")
        print(f"{len(written)} golden image(s) refreshed")
        return 0
    except visual.RegressError as e:
        print(f"visual regression failed: {e}", file=sys.stderr)
        return 2


def cmd_publish(args, cfg) -> int:
    from .publish import publish_run
    store = _store(cfg)
    approve = (lambda q: True) if args.yes else _ask
    return asyncio.run(publish_run(cfg, store, args.run_id, approve))


def cmd_reconcile(args, cfg) -> int:
    """Ask GitHub what really happened to interrupted pushes, PRs and merges; settle the records."""
    from .reconcile import open_checkpoints, open_requests, reconcile_all, uncertain_model_calls
    store = _store(cfg)
    if args.list:
        rows = [("task", r["run_id"], r["name"].removeprefix("external:"), r["status"]) for r in open_checkpoints(store)]
        rows += [("web action", r["key"][:12], f"{r['operation']} {r['target']}".strip(), r["status"]) for r in open_requests(store)]
        for source, ref, op, status in rows:
            print(f"{source:10}  {ref:28}  {status:9}  {op}")
        if not rows:
            print("Nothing to reconcile.")
    else:
        lines = reconcile_all(store, cfg)
        for line in lines:
            print(f"{line['outcome']:9}  {line['source']:10}  {line['operation']}  — {line['note']}")
        if not lines:
            print("Nothing to reconcile.")
        stuck = [x for x in lines if x["outcome"] in ("conflict", "unknown")]
        if stuck:
            print(f"\n{len(stuck)} need you: inspect them on GitHub (evidence is kept in the reconciliations table).")
    calls = uncertain_model_calls(store)
    if calls:
        print(f"\n{calls} model call(s) ended with an unknown outcome and stay charged (providers cannot be asked).")
    return 0


def cmd_bench(args, cfg) -> int:
    from .benchmark import run_benchmark
    store = _store(cfg)
    if args.max_cycles is not None:
        cfg.limits.max_repair_cycles = args.max_cycles
    return asyncio.run(run_benchmark(cfg, store, issue=args.issue, repo=args.repo,
                                     acceptance=args.acceptance, modes=args.modes,
                                     single_role=args.role, label=args.label,
                                     include_runs=args.include_run))


# ------------------------------------------------------------------ queue
def _hours(h):
    return int(h * 3600) if h else None


def cmd_queue(args, cfg) -> int:
    from . import runqueue as rq
    from .repos import RepoError, normalize_repo
    store = _store(cfg)

    def norm(repo: str) -> str:
        try:
            return normalize_repo(repo).source
        except RepoError as e:
            raise SystemExit(f"error: {e}")

    a = args.qcmd
    if a == "retry-blocked":
        ids = rq.retry_blocked(store, getattr(args, "queue", None))
        print(f"put {len(ids)} blocked task(s) back in line: " + ", ".join(f"#{i}" for i in ids) if ids else
              "no blocked tasks to retry")
        if ids and not getattr(args, "no_start", False):
            rq.resume_all(store) if not getattr(args, "queue", None) else rq.set_lane_paused(store, args.queue, False)
            store.kv_set(rq.PAUSED_KEY, "0")
            pid = rq.start_worker(cfg, store)
            print(f"queue worker {'started (pid %d)' % pid if pid else 'already running'}")
        return 0
    if a == "list":
        items = store.queue_items()
        if not items:
            print("queue is empty")
        for i in items:
            print(f"#{i['id']:<4} {rq.lane(i)[:14]:14} {i['status']:9} {(i['title'] or '')[:50]:50} "
                  f"{i['repo'][:36]:36} {i['run_id'] or ''}")
        pid = rq.worker_pid(store)
        lanes = [n for n in store.queue_names() if rq.lane_paused(store, n)]
        print(f"\nworker: {'running (pid %d)' % pid if pid else 'stopped'}; "
              f"paused={store.kv_get(rq.PAUSED_KEY) == '1'}; paused queues: {', '.join(lanes) or 'none'}; "
              f"on failure: {store.kv_get(rq.POLICY_KEY) or 'stop'}")
        return 0
    if a == "add":
        body = Path(args.file).read_text(encoding="utf-8") if args.file else (args.body or "")
        if not body.strip():
            print("error: give --file or --body")
            return 2
        iid = store.queue_add(args.title, body, norm(args.repo), mode=args.mode, budget=args.budget,
                              max_cycles=args.max_cycles, chain=0 if args.no_chain else 1,
                              approval=args.approval, max_runtime_s=_hours(args.max_runtime_hours),
                              queue=args.queue)
        print(f"queued #{iid} in queue '{args.queue}'")
        return 0
    if a == "import":
        items = rq.parse_backlog(Path(args.file).read_text(encoding="utf-8"))
        for it in items:
            iid = store.queue_add(it.title, it.body, norm(args.repo), mode=args.mode, budget=args.budget,
                                  max_cycles=args.max_cycles, chain=0 if args.no_chain else 1,
                                  approval=args.approval, max_runtime_s=_hours(args.max_runtime_hours),
                                  queue=args.queue)
            print(f"queued #{iid} {it.title}")
        print(f"{len(items)} item(s) imported")
        return 0
    if a == "remove":
        store.queue_remove(args.id)
        return 0
    if a == "clear":
        print(f"removed {store.queue_clear_finished()} finished item(s)")
        return 0
    if a == "pause":
        if getattr(args, "queue", None):
            rq.set_lane_paused(store, args.queue, True)
            print(f"queue '{args.queue}' will start nothing new (its current run finishes)")
        else:
            store.kv_set(rq.PAUSED_KEY, "1")
            print("all queues will pause after their current runs")
        return 0
    if a == "resume":
        if getattr(args, "queue", None):
            rq.set_lane_paused(store, args.queue, False)
            store.kv_set(rq.PAUSED_KEY, "0")
        else:
            rq.resume_all(store)
        pid = rq.start_worker(cfg, store)
        print(f"queue worker running (pid {pid})")
        return 0
    if a == "policy":
        store.kv_set(rq.POLICY_KEY, args.policy)
        return 0
    if a == "work":
        rq.resume_all(store)
        n = asyncio.run(rq.work(cfg, store))
        print(f"queue worker finished: {n} item(s) processed")
        return 0
    return 2


# ------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="swarmforge", description="Autonomous multi-agent software development")
    p.add_argument("--config", "-c", help="path to swarmforge.yaml")
    p.add_argument("--team", help="model team to use for this command (see `swarmforge teams`)")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run the swarm on a GitHub issue URL or a local issue file")
    r.add_argument("issue", nargs="?", help="GitHub issue URL (or path to an issue .md file)")
    r.add_argument("--issue-file", help="local markdown issue (first '# ' line is the title)")
    r.add_argument("--repo", help="repository to work on (URL or local path); defaults to the issue's repo")
    r.add_argument("--base", help="base branch (default: repository default branch)")
    r.add_argument("--yes", action="store_true", help="pre-approve pushing the branch / opening the draft PR")
    r.add_argument("--approval", choices=["prompt", "dashboard", "yes"], default="prompt",
                   help="how to ask before pushing: terminal prompt (default), dashboard button, or pre-approved")
    r.add_argument("--run-id", help=argparse.SUPPRESS)
    r.add_argument("--test-command", help="override the test command for this run")
    r.add_argument("--max-runtime-hours", type=float, help="override limits.max_runtime_s for this run")
    r.add_argument("--heal-attempts", type=int, metavar="N",
                   help="if the run fails, diagnose it and retry up to N times with more effort "
                        "(default self_heal.max_attempts; 0 disables)")
    r.add_argument("--continue-from", metavar="RUN",
                   help="start from a stopped run's result and its unresolved problems")
    r.add_argument("--retry-of", metavar="RUN",
                   help="retry with the original task allowance, including when starting code from scratch")
    r.add_argument("--sandbox-image", help="override the sandbox image for this run (must already be built)")
    r.add_argument("--mode", choices=list(TEAM_MODES), default="swarm")
    r.add_argument("--single", action="store_true", help="single-agent baseline mode")
    r.add_argument("--role", help="developer role for --single (default: first developer role)")
    r.add_argument("--max-cycles", type=int, help="override limits.max_repair_cycles")
    r.add_argument("--budget", type=float, help="override limits.budget_usd")
    r.add_argument("--topology", choices=["auto", "orchestrated", "peers", "hierarchy", "network"],
                   help="override topology.shape: how coding agents talk to each other; auto lets the "
                        "planner choose (docs/TOPOLOGIES.md)")
    r.set_defaults(fn=cmd_run)

    s = sub.add_parser("runs", help="list recent runs")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--json", action="store_true", help="output JSON array of run objects")
    s.set_defaults(fn=cmd_runs)

    s = sub.add_parser("failures", help="list failed runs with their diagnosis")
    s.add_argument("--limit", type=int, default=30)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_failures)

    s = sub.add_parser("diagnose", help="(re)write the post-mortem of a failed run")
    s.add_argument("run_id")
    s.set_defaults(fn=cmd_diagnose)

    s = sub.add_parser("ask", help="ask the chatbot about runs and swarm statuses")
    s.add_argument("question")
    s.add_argument("--json", action="store_true", help="output machine-readable JSON")
    s.add_argument("--max-runs", type=int, default=12)
    s.add_argument("--conversation", default="cli",
                   help="conversation thread id for context and cost attribution (default: cli)")
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("status", help="show run status")
    s.add_argument("run_id", nargs="?", default="latest")
    s.add_argument("--json", action="store_true", help="output machine-readable JSON")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("logs", help="show run event log")
    s.add_argument("run_id", nargs="?", default="latest")
    s.add_argument("--follow", "-f", action="store_true")
    s.add_argument("--tail", type=int)
    s.set_defaults(fn=cmd_logs)

    s = sub.add_parser("cancel", help="request cancellation of a running run")
    s.add_argument("run_id")
    s.set_defaults(fn=cmd_cancel)

    s = sub.add_parser("report", help="print or save the execution report (aka summary)", aliases=["summary"])
    s.add_argument("run_id", nargs="?", default="latest")
    s.add_argument("--output", "-o")
    s.set_defaults(fn=cmd_report)

    s = sub.add_parser("dashboard", help="launch the Streamlit dashboard")
    s.add_argument("--port", type=int, default=8501)
    s.add_argument("--no-browser", action="store_true")
    s.add_argument("--lan", action="store_true",
                   help="also serve to other devices (iPad, phone; works over Tailscale too); "
                        "requires SWARMFORGE_DASH_PASSWORD in .env")
    s.add_argument("--theme", choices=["auto", "light", "dark"], default="auto",
                   help="starting theme for browsers that haven't picked one; switch any time in the sidebar or the ⋮ menu")
    s.set_defaults(fn=cmd_dashboard)
    s = sub.add_parser("metrics", help="where the time went: per-phase timings for one run, or medians "
                                       "over recent runs grouped by settings")
    s.add_argument("run_id", nargs="?")
    s.add_argument("--last", type=int, default=50, help="how many recent finished runs (default 50)")
    s.add_argument("--csv", help="write runs (and a -agents.csv with one row per agent session) to this file")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_metrics)
    s = sub.add_parser("update", help="pull the latest SwarmForge code (merged PRs) and restart the queue worker")
    s.set_defaults(fn=cmd_update)
    s = sub.add_parser("seed-demo", help=argparse.SUPPRESS)          # demo data for UI screenshots
    s.add_argument("db")
    s.set_defaults(fn=cmd_seed_demo, no_config=True)
    s = sub.add_parser("restart-dashboard", help=argparse.SUPPRESS)
    s.add_argument("--pid", type=int, required=True)
    s.add_argument("--args", default="{}")
    s.set_defaults(fn=cmd_restart_dashboard)

    s = sub.add_parser("config", help="export operational settings without credentials")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_config)
    s = sub.add_parser("bench-suite", help="repeat pinned suite cases within a total API budget")
    s.add_argument("suite", nargs="?", default="bench/suite.yaml")
    s.add_argument("--runs", type=int, default=3)
    s.add_argument("--modes", nargs="+", choices=["single", "reviewed", "swarm"], default=["single", "swarm"])
    s.add_argument("--budget", type=float, required=True, help="total API budget in USD")
    s.add_argument("--label", default="comparison")
    s.add_argument("--knowledge", action="store_true", help="use a frozen copy of the knowledge vault")
    s.add_argument("--same-repo", choices=["serial", "coordinate", "parallel"], default="coordinate")
    s.add_argument("--limit", type=int)
    s.add_argument("--teams", nargs="+", metavar="TEAM",
                   help="compare model teams (see `swarmforge teams`); --budget then applies to EACH team")
    s.set_defaults(fn=cmd_bench_suite)

    s = sub.add_parser("teams", help="list the model teams you can choose from")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_teams)

    s = sub.add_parser("verify", help="run real application checks without model calls")
    s.add_argument("--repo", default=".")
    s.add_argument("--contract", help="verification JSON (default: REPO/swarmforge.verify.json)")
    s.add_argument("--artifacts", default=".swarmforge/verification")
    s.add_argument("--timeout", type=int, default=300, help="total check allowance in seconds")
    s.set_defaults(fn=cmd_verify)

    s = sub.add_parser("accounts", help="accounts for the shared web app: key | list | disable LOGIN | enable LOGIN")
    s.add_argument("action", choices=["key", "list", "disable", "enable"])
    s.add_argument("login", nargs="?", help="GitHub login for disable/enable")
    s.set_defaults(fn=cmd_accounts, no_config=True)

    s = sub.add_parser("check", help="validate config, tools and provider connectivity")
    s.add_argument("--live", action="store_true", help="also send a tiny tool-calling request to each role's model")
    s.add_argument("--roles", nargs="*", help="limit --live to these roles")
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser("sandbox", help="manage the Docker sandbox image")
    s.add_argument("action", choices=["build"])
    s.add_argument("--dev", action="store_true",
                   help="build swarmforge-dev-sandbox, used when SwarmForge works on its own code")
    s.set_defaults(fn=cmd_sandbox)

    from . import visual as _visual
    v = sub.add_parser("visual", help="visual-regression gate for dashboard tabs")
    vsub = v.add_subparsers(dest="visual_cmd", required=True)
    vr = vsub.add_parser("regress", help="screenshot every dashboard tab on both branches and diff")
    vr.add_argument("--branch", "-b", required=True, help="the PR branch to check")
    vr.add_argument("--base", default="main", help="base branch to compare against (default: main)")
    vr.add_argument("--repo", default=".", help="repository path (default: current directory)")
    vr.add_argument("--threshold", type=float, default=_visual.DIFF_THRESHOLD,
                    help="per-tab pixel-diff threshold as a fraction (default: 0.02 = 2%%)")
    vr.add_argument("--tabs", help="comma-separated tab list (default: all dashboard tabs)")
    vr.add_argument("--port", type=int, default=None, help="port for the dashboard server")
    vr.add_argument("--json", action="store_true", help="output the full result as JSON")
    vc = vsub.add_parser("check-layout",
                         help="screenshot a dashboard tab at responsive breakpoints and check for overflow/clipping")
    vc.add_argument("--tab", required=True, help="dashboard tab to screenshot (e.g. chat)")
    vc.add_argument("--widths", default="375,768,1280",
                    help="comma-separated viewport widths in px (default: 375,768,1280)")
    vc.add_argument("--repo", default=".", help="repository path (default: current directory)")
    vc.add_argument("--url", default=None,
                    help="check an already-served page instead of launching the local dashboard")
    vc.add_argument("--out", default=None, help="directory for screenshots (default: temporary)")
    vc.add_argument("--port", type=int, default=None, help="port for the dashboard server")
    vu = vsub.add_parser("update-golden", help="refresh the golden PNGs under tests/golden")
    vu.add_argument("--branch", default=None, help="branch to capture from (default: current checkout)")
    vu.add_argument("--repo", default=".", help="repository path (default: current directory)")
    vu.add_argument("--tabs", help="comma-separated tab list (default: all dashboard tabs)")
    vu.add_argument("--port", type=int, default=None, help="port for the dashboard server")
    v.set_defaults(fn=cmd_visual)

    s = sub.add_parser("reconcile", help="check on GitHub whether interrupted pushes, PRs and merges happened")
    s.add_argument("--list", action="store_true", help="only list open records; do not contact GitHub")
    s.set_defaults(fn=cmd_reconcile)

    s = sub.add_parser("publish", help="push an approved run's branch and open the draft PR")
    s.add_argument("run_id")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_publish)

    s = sub.add_parser("bench", help="benchmark single agent vs swarm on the same issue")
    s.add_argument("issue", help="GitHub issue URL or local issue .md file")
    s.add_argument("--repo", required=True, help="repository (URL or local path) - same start state for all modes")
    s.add_argument("--acceptance", help="directory of hidden acceptance tests copied in only for evaluation")
    s.add_argument("--modes", nargs="*", default=["single", "swarm"], choices=["single", "reviewed", "swarm"])
    s.add_argument("--include-run", action="append", default=[],
                   help="add an already finished run of the same issue to the comparison")
    s.add_argument("--role", help="developer role for the single-agent mode")
    s.add_argument("--label", default="")
    s.add_argument("--max-cycles", type=int)
    s.set_defaults(fn=cmd_bench)
    q = sub.add_parser("queue", help="queue tasks; each queue runs in order, different queues side by side")
    qs = q.add_subparsers(dest="qcmd", required=True)
    qs.add_parser("list", help="show the queue")
    for name, hlp in (("add", "add one task"), ("import", "add every task from a backlog Markdown file")):
        x = qs.add_parser(name, help=hlp)
        if name == "add":
            x.add_argument("title")
            x.add_argument("--file", help="Markdown file with the description")
            x.add_argument("--body", help="description text")
        else:
            x.add_argument("file", help="e.g. docs/SELF_IMPROVEMENT_BACKLOG.md")
        x.add_argument("--repo", required=True, help="local folder, owner/repo or GitHub URL")
        x.add_argument("--mode", choices=list(TEAM_MODES), default="swarm")
        x.add_argument("--budget", type=float, default=None)
        x.add_argument("--max-cycles", type=int, default=None)
        x.add_argument("--max-runtime-hours", type=float, default=None)
        x.add_argument("--no-chain", action="store_true", help="start from the default branch, not the previous result")
        x.add_argument("--approval", choices=["yes", "dashboard"], default="yes",
                       help="GitHub repos: open draft PRs without asking (yes) or ask in the dashboard")
        x.add_argument("--queue", default="main", help="which queue (pile) to add to, e.g. one per project")
    x = qs.add_parser("remove")
    x.add_argument("id", type=int)
    qs.add_parser("clear", help="remove finished items")
    x = qs.add_parser("pause", help="start nothing new (running tasks finish); --queue for one queue only")
    x.add_argument("--queue")
    x = qs.add_parser("resume", help="un-pause and start the background worker; --queue for one queue only")
    x.add_argument("--queue")
    x = qs.add_parser("retry-blocked", help="put tasks that failed as BLOCKED back in line (same order) and "
                                            "resume; --queue for one queue only")
    x.add_argument("--queue")
    x.add_argument("--no-start", action="store_true", help="don't start the worker")
    x = qs.add_parser("policy", help="what to do when an item fails")
    x.add_argument("policy", choices=["stop", "continue"])
    qs.add_parser("work", help="run the queue in this terminal (the dashboard starts it in the background)")
    q.set_defaults(fn=cmd_queue)

    w = sub.add_parser("watch", help="queue GitHub issues that get the watch label (see watch: in the config)")
    w.add_argument("--once", action="store_true", help="poll once and exit")
    w.add_argument("--interval", type=int, help="seconds between polls (default watch.interval_s)")
    w.add_argument("--no-worker", action="store_true", help="only queue; don't start the queue worker")
    w.set_defaults(fn=cmd_watch)

    sb = sub.add_parser("swebench", help="SWE-bench Lite: fetch tasks, run the swarm, evaluate with the official harness")
    sbs = sb.add_subparsers(dest="sb_cmd", required=True)
    x = sbs.add_parser("fetch", help="download task instances (problem statements only)")
    x.add_argument("--limit", type=int, default=10)
    x.add_argument("--offset", type=int, default=0)
    x = sbs.add_parser("run", help="run SwarmForge on the fetched instances and write predictions.jsonl")
    x.add_argument("--label", required=True, help="name of this attempt (folder under <workdir>/swebench)")
    x.add_argument("--ids", nargs="*", help="only these instance ids")
    x.add_argument("--limit", type=int, help="at most this many instances")
    x.add_argument("--single", action="store_true", help="single-agent baseline instead of the swarm")
    x.add_argument("--budget", type=float, help="budget per instance (USD)")
    x.add_argument("--test-command", help="test command inside the sandbox (default: none; the harness tests)")
    x = sbs.add_parser("eval", help="score predictions with the official harness and record the result")
    x.add_argument("--label", required=True)
    x.add_argument("--workers", type=int, default=2)
    x.add_argument("--variant", help="record the score on this variant (default: the variant the runs used)")
    sb.set_defaults(fn=cmd_swebench)

    va = sub.add_parser("variants", help="archive of agent variants; evolve them on a benchmark suite")
    vas = va.add_subparsers(dest="v_cmd", required=True)
    x = vas.add_parser("list", help="show the variant tree with scores")
    x.add_argument("--suite", help="show scores for this suite name only")
    x = vas.add_parser("show", help="show one variant's overlay, rationale and scores")
    x.add_argument("id")
    x = vas.add_parser("add", help="add a hand-written variant from a YAML/JSON overlay file")
    x.add_argument("file")
    x.add_argument("--parent", default="v0")
    x.add_argument("--why", default="hand-written")
    x = vas.add_parser("eval", help="score a variant on a suite")
    x.add_argument("id")
    x.add_argument("--suite", default="bench/suite.yaml")
    x.add_argument("--runs", type=int, default=1, help="runs per case (more = less noise, more cost)")
    x = vas.add_parser("evolve", help="propose, score and archive new variants (Darwin Gödel Machine style)")
    x.add_argument("--suite", default="bench/suite.yaml")
    x.add_argument("--generations", type=int, default=1)
    x.add_argument("--runs", type=int, default=1)
    x.add_argument("--seed", type=int)
    x = vas.add_parser("use", help="make a variant the default for every run (writes active_variant)")
    x.add_argument("id", help="variant id, or 'none' for the base config")
    va.set_defaults(fn=cmd_variants)
    prj = sub.add_parser("project", help="build apps through approved milestones")
    ps = prj.add_subparsers(dest="project_cmd", required=True)
    x = ps.add_parser("new", help="start a kickoff chat or load a JSON project definition")
    x.add_argument("--name", default="New project")
    x.add_argument("--definition", help="JSON file with goal, constraints and milestones")
    for action in ("status", "approve", "pause", "resume", "cancel", "chat"):
        x = ps.add_parser(action)
        x.add_argument("id")
        if action in ("resume", "chat"):
            x.add_argument("--reply", default="continue" if action == "resume" else None, required=action == "chat")
        if action == "resume":
            x.add_argument("--confirm-manual", action="store_true", help="confirm all checks marked needs you")
    prj.set_defaults(fn=cmd_project)
    return p


def cmd_watch(args, cfg) -> int:
    from .watch import watch
    try:
        return watch(cfg, _store(cfg), once=args.once, interval_s=args.interval, start_worker=not args.no_worker)
    except KeyboardInterrupt:
        return 0


def cmd_swebench(args, cfg) -> int:
    from . import swebench as sb
    store = _store(cfg)
    if args.sb_cmd == "fetch":
        path = sb.fetch(cfg, limit=args.limit, offset=args.offset)
        print(f"saved {sum(1 for _ in path.open(encoding='utf-8'))} instance(s) to {path}")
        return 0
    if args.sb_cmd == "run":
        asyncio.run(sb.run_instances(cfg, store, label=args.label, ids=args.ids, limit=args.limit,
                                     mode="single" if args.single else "swarm", budget=args.budget,
                                     test_command=args.test_command))
        return 0
    return sb.evaluate(cfg, store, label=args.label, workers=args.workers, variant=args.variant)


def cmd_variants(args, cfg) -> int:
    import yaml as _yaml
    from . import variants as V
    store = _store(cfg)
    V.ensure_root(store)
    if args.v_cmd == "list":
        print(V.render_archive(store.variants(), args.suite))
        if cfg.active_variant:
            print(f"\nactive variant: {cfg.active_variant}")
        return 0
    if args.v_cmd == "show":
        v = store.variant(args.id)
        if not v:
            print(f"no variant {args.id}")
            return 2
        print(f"{v['id']} (parent {v['parent'] or '-'}, {v['status']})\n{v['rationale'] or ''}\n")
        print(_yaml.safe_dump(v["overlay"] or {"(empty)": "base configuration"}, sort_keys=False))
        for s in v["scores"]:
            print(f"- {s['suite']}: score {s['score']:.2f}, ${s.get('cost_usd', 0):.2f}, runs {len(s.get('runs', []))}")
        return 0
    if args.v_cmd == "add":
        overlay = _yaml.safe_load(Path(args.file).read_text(encoding="utf-8")) or {}
        errs = V.validate_overlay(overlay, cfg)
        if errs:
            print("invalid overlay:\n- " + "\n- ".join(errs))
            return 2
        vid = V.next_id(store)
        store.variant_add(vid, overlay, args.parent, args.why)
        print(f"added {vid}")
        return 0
    if args.v_cmd == "eval":
        asyncio.run(V.evaluate(cfg, store, args.id, args.suite, runs_per_case=args.runs))
        return 0
    if args.v_cmd == "evolve":
        asyncio.run(V.evolve(cfg, store, args.suite, generations=args.generations, runs_per_case=args.runs,
                             seed=args.seed))
        return 0
    if args.v_cmd == "use":
        vid = None if args.id.lower() in ("none", "base") else args.id
        if vid and not store.variant(vid):
            print(f"no variant {vid}")
            return 2
        if cfg.source_path is None:
            print(f"set `active_variant: {vid}` in your swarmforge.yaml")
            return 0
        V.set_active(cfg.source_path, vid)
        print(f"{cfg.source_path}: active_variant = {vid or '(none: base configuration)'}. "
              "Restart the dashboard and queue worker to apply it.")
        return 0
    return 2


def cmd_metrics(args, cfg) -> int:
    """Where the time went: one run in detail, or medians over recent runs grouped by settings."""
    from . import metrics as mx
    store = _store(cfg)
    if args.run_id:
        m = mx.run_metrics(store, args.run_id)
        if not m:
            print(f"no run {args.run_id}")
            return 1
        print(json.dumps(m, indent=2, default=str) if args.json else mx.format_run(m))
        return 0
    rows = mx.collect(store, args.last)
    if args.csv:
        Path(args.csv).write_text(mx.to_csv(rows), encoding="utf-8")
        agents = Path(args.csv).with_name(Path(args.csv).stem + "-agents.csv")
        agents.write_text(mx.to_csv(mx.agent_rows(store, args.last)), encoding="utf-8")
        print(f"wrote {len(rows)} run(s) to {args.csv} and agent sessions to {agents}")
        return 0
    summ = mx.summarize(rows)
    if args.json:
        from .services.healing import healing_summary
        print(json.dumps({"runs": rows, "summary": summ, "healing": healing_summary(store)}, indent=2, default=str))
        return 0
    if not rows:
        print("no finished runs yet")
        return 0
    def line(name, s):
        ph = "  ".join(f"{p} {s[p + '_min']:.0f}" for p in mx.PHASES if s.get(p + "_min"))
        return f"{name}\n  {s['runs']} run(s), median {s['total_min']:.0f} min (work {s['work_min']:.0f}): {ph}"
    print(line(f"last {len(rows)} finished runs", summ["all"]))
    if len(summ["by_settings"]) > 1:
        print("\nby settings (medians, minutes):")
        for k, s in summ["by_settings"].items():
            print(line(k, s))
    return 0


def cmd_seed_demo(args, cfg) -> int:
    from .demo import seed
    print(f"demo data written to {seed(args.db)}")
    return 0


def cmd_update(args, cfg) -> int:
    from . import selfupdate as su
    try:
        res = su.update()
    except su.UpdateError as e:
        print(f"not updated: {e}")
        return 1
    print(res["message"])
    for c in res["commits"][:30]:
        print(f"  {c}")
    if res.get("deps"):
        print(f"dependencies: {res['deps']}")
    if res["images_stale"]:
        print("the sandbox images changed: run `swarmforge sandbox build` and `swarmforge sandbox build --dev`")
    if res["behind"]:
        print(su.request_worker_restart(_store(cfg)))
        print("Restart the dashboard to use the new code (or use the dashboard's Update & restart button).")
        try:
            from . import visual
            refresh = visual.maybe_refresh_golden_after_update(su.ROOT)
            if refresh is None:
                pass
            elif refresh.get("refreshed"):
                print(f"golden screenshots refreshed ({len(refresh['files'])} file(s))")
            else:
                print(f"golden screenshots not refreshed: {refresh.get('reason')}")
        except Exception as e:                      # a refresh failure must never break the update  # noqa: BLE001
            print(f"golden screenshots not refreshed: {e}")
    return 0


def cmd_restart_dashboard(args, cfg) -> int:
    from . import selfupdate as su
    return 0 if su.run_restart(str(cfg.source_path) if cfg.source_path else None, args.pid,
                               json.loads(args.args or "{}")) else 1


def cmd_config(args, cfg) -> int:
    from .effective_config import effective_config, policy_summary, resolve_variant
    cfg, _ = resolve_variant(cfg, _store(cfg))
    print(json.dumps(effective_config(cfg), indent=2) if args.json else policy_summary(cfg))
    return 0


def cmd_bench_suite(args, cfg) -> int:
    from .evaluation import run_suite
    result = asyncio.run(run_suite(cfg, _store(cfg), args.suite, runs=args.runs, modes=args.modes,
                                  budget=args.budget, label=args.label, knowledge=args.knowledge,
                                  same_repo=args.same_repo, limit=args.limit, teams=args.teams))
    print(json.dumps(result["summary"], indent=2))
    return 0


def cmd_teams(args, cfg) -> int:
    from .teams import list_teams
    teams = list_teams(cfg)
    if args.json:
        print(json.dumps({"current": cfg.team, "teams": teams}, indent=2))
        return 0
    print(f"current: {cfg.team or '(the roles written in swarmforge.yaml)'}\n")
    for name, t in teams.items():
        print(f"{name}{'  (current)' if name == cfg.team else ''}: {t['description']}")
        for role, model in t["models"].items():
            print(f"    {role:<20} {model}")
    print("\nUse one: `team: NAME` in swarmforge.yaml, or `swarmforge --team NAME run ...`; "
          "`swarmforge --team NAME check --live` tests every model first.")
    return 0


def cmd_project(args, cfg) -> int:
    from .projects import lead, service
    from .projects.store import Projects
    store = _store(cfg)
    ps = Projects(store)
    try:
        action = args.project_cmd
        if action == "new":
            p = ps.create(args.name)
            if cfg.team:          # `swarmforge --team NAME project new ...`: the project's runs use that team
                store._exec("UPDATE projects SET team = ? WHERE id = ?", (cfg.team, p["id"]))
            if args.definition:
                ps.draft(p["id"], json.loads(Path(args.definition).read_text(encoding="utf-8")))
            print(json.dumps(ps.get(p["id"]), indent=2))
        elif action == "status":
            from .projects.metrics import project_metrics
            print(json.dumps({"project": ps.get(args.id), "milestones": ps.milestones(args.id), "tasks": ps.items(args.id), "spent_usd": ps.spent(args.id), "lead_decisions": ps.decisions(args.id), "metrics": project_metrics(store, args.id)}, indent=2))
        elif action == "chat":
            print(asyncio.run(lead.interview(cfg, store, args.id, args.reply)))
        else:
            if action == "resume":
                service.resume(store, args.id, args.reply, confirm_manual=args.confirm_manual)
            else:
                getattr(service, action)(store, args.id)
            if action in ("approve", "resume"):
                from .runqueue import start_worker
                start_worker(cfg, store)
            print(f"Project {args.id}: {ps.get(args.id)['status']}")
        return 0
    except (ValueError, OSError) as e:
        print(f"project: {e}", file=sys.stderr)
        return 2
    finally:
        store.close()


def cmd_accounts(args, _cfg) -> int:
    """Accounts for the shared web app (auth.enabled); `key` needs no configuration."""
    from .accounts import AccountError, new_secret_key
    if args.action == "key":
        print(new_secret_key())
        print("Put this in .env as SWARMFORGE_SECRET_KEY=... and keep a copy somewhere safe: "
              "stored GitHub tokens cannot be read without it.", file=sys.stderr)
        return 0
    try:
        cfg = load_config(args.config)
        from .webapp.accounts_app import account_summary
        from .accounts import store_for_config
        if args.action == "list":
            rows = account_summary(cfg)
            if not rows:
                print("No accounts yet. People appear here after they sign in.")
            for r in rows:
                flags = ", ".join(f for f, on in (("owner", r["owner"]), ("disabled", r["disabled"]),
                                                   ("GitHub connected", r["github"])) if on)
                print(f"{r['login']:<24} {flags:<36} last sign-in {r['last_login'] or '-'}  {r['workspace']}")
            return 0
        if not args.login:
            print(f"accounts {args.action}: name the GitHub login", file=sys.stderr)
            return 2
        if not store_for_config(cfg).set_disabled(args.login, args.action == "disable"):
            print(f"No account for {args.login}", file=sys.stderr)
            return 2
        print(f"{args.login}: {'disabled and signed out' if args.action == 'disable' else 'enabled'}")
        return 0
    except (ConfigError, AccountError) as e:
        print(f"accounts: {e}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "no_config", False):           # works without a swarmforge.yaml (e.g. in the sandbox)
        return args.fn(args, None) or 0
    try:
        cfg = load_config(args.config)
        if getattr(args, "team", None):
            from .teams import apply_team
            cfg = apply_team(cfg, args.team)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    cfg.workdir.mkdir(parents=True, exist_ok=True)
    return args.fn(args, cfg) or 0


if __name__ == "__main__":
    sys.exit(main())
