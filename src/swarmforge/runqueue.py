"""Run queues: line up tasks and let SwarmForge work through them.

* There can be several queues ("piles"), e.g. one per project. Each queue runs its items strictly in
  order, one at a time; different queues run side by side (up to `limits.max_parallel_queues`), all
  in one background worker process (`swarmforge queue work`, started from the dashboard).
* Chaining (default on): an item starts from the RESULT of the previous item on the same
  repository, so a series of improvements builds up without you merging in between:
    - local repository: the previous run delivered branch `swarmforge/task-…` into your repo;
      the next run clones your repo at that branch and delivers its own new branch on top;
    - GitHub repository: the previous run's branch was pushed (draft PR); the next run starts
      from it and its draft PR targets that branch (stacked PRs).
  Nothing is ever merged into your main branch; you review and merge the final branch (which
  contains every step) or each step separately.
* On failure that queue pauses (default) so later items don't build on a broken result; the other
  queues keep going. Choose "continue" to run independent items anyway.
"""
from __future__ import annotations

import asyncio
import copy
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .db import Store
from .launcher import pid_alive

WORKER_KEY = "queue_worker_pid"
PREVIOUS_WORKER_KEY = "queue_worker_previous_pid"  # a worker that handed over and is finishing its runs
PAUSED_KEY = "queue_paused"
POLICY_KEY = "queue_on_failure"  # "stop" | "continue"
LANE_PAUSED = "queue_paused:{}"   # per queue ("pile")
RESTART_KEY = "queue_worker_restart"   # set by the dashboard's "Update & restart"
DEFAULT_QUEUE = "main"


# ------------------------------------------------------------------ backlog files
@dataclass
class BacklogItem:
    title: str
    body: str



RESTART_WAIT_PREFIX = "Updated SwarmForge code is ready. "


def note_restart_wait(store, running_items):
    """Say why idle projects are quiet while the worker drains for a code reload.

    While a restart is pending no project lead runs (it must load the new code),
    so a project with no task of its own would otherwise look stuck."""
    waiting = ", ".join(f"#{i['id']} {str(i.get('title') or '')[:60]}" for i in running_items[:3])
    busy = {i.get("project_id") for i in running_items}
    for row in store._all("SELECT id FROM projects WHERE status='running'"):
        key = "project_activity:" + row["id"]
        current = store.kv_get(key) or ""
        if waiting and row["id"] not in busy:
            text = (RESTART_WAIT_PREFIX + f"The project lead resumes after the running work finishes: {waiting}"
                    + (" and others" if len(running_items) > 3 else "") + ".")
            if current != text:
                store.kv_set(key, text)
        elif current.startswith(RESTART_WAIT_PREFIX):
            store.kv_set(key, None)

def _can_hand_over(store, running_items) -> bool:
    """Safe only while every running item's allowance is visibly owned by this process,
    so a new worker classifies it as externally running instead of crashed."""
    for item in running_items:
        item = store.queue_item(item["id"]) or item  # the dispatch-time copy predates its run id
        run = store.get_run(item["run_id"]) if item.get("run_id") else None
        owner = store._one("SELECT active_run,owner_pid FROM execution_allowances WHERE id=?",
                           (run["execution_id"],)) if run and run.get("execution_id") else None
        if not owner or owner["active_run"] != run["id"] or owner["owner_pid"] != os.getpid():
            return False
    return True


def parse_backlog(text: str) -> list[BacklogItem]:
    """Parse a Markdown backlog: sections that contain `**Title:** …` and `**Description:**`
    followed by the description (up to a `---` line or the next `## ` heading)."""
    items = []
    sections = re.split(r"(?m)^## ", text)
    for sec in sections:
        m = re.search(r"\*\*Title:\*\*\s*(.+)", sec)
        d = re.search(r"\*\*Description:\*\*\s*\n(.*)", sec, re.S)
        if not m or not d:
            continue
        body = re.split(r"(?m)^---\s*$", d.group(1))[0].strip()
        if body:
            items.append(BacklogItem(m.group(1).strip(), body))
    return items


# ------------------------------------------------------------------ worker
def worker_pid(store: Store) -> int | None:
    from .launcher import pid_alive
    v = store.kv_get(WORKER_KEY)
    if v and pid_alive(int(v)):
        return int(v)
    return None


def _same_repo(a: str, b: str) -> bool:
    return a.strip().rstrip("/\\").lower() == b.strip().rstrip("/\\").lower()


def resolve_base(store: Store, item: dict) -> tuple[str | None, str | None]:
    """(base_branch, note) for an item: the previous same-repo item's result when chaining."""
    if not item["chain"]:
        return None, None
    prev = [i for i in store.queue_items()
            if i["position"] < item["position"] and _same_repo(i["repo"], item["repo"])
            and i["status"] in ("done", "failed", "cancelled", "skipped")]
    if not prev:
        return None, None
    last = prev[-1]
    if last["status"] == "done" and last["result_branch"]:
        return last["result_branch"], f"continues from #{last['id']} ({last['result_branch']})"
    if last["status"] == "done":
        return None, (f"previous item #{last['id']} finished but its result is not reachable (no branch was "
                      "delivered or pushed), so this item starts from the default branch")
    return None, f"previous item #{last['id']} {last['status']}; this item starts from the default branch"


RESTARTED = "restarted as task #"


def requeue(store: Store, item: dict, **kw) -> tuple[int, bool]:
    """Queue a finished/failed item again at the front of the waiting line. Returns (item id, created).
    If a copy is already waiting or running, that copy is returned instead of adding another one.
    The duplicate check and the insert are one transaction, so two retries cannot both add a copy."""
    with store.transaction():
        return _requeue(store, item, **kw)


def _requeue(store: Store, item: dict, **kw) -> tuple[int, bool]:
    for q in store.queue_items(include_finished=False):
        if q["id"] != item["id"] and q["status"] in ("queued", "running") and \
                q["title"] == item["title"] and q["body"] == item["body"] and q["repo"] == item["repo"]:
            return q["id"], False
    extra = {k: item.get(k) for k in ("issue_url", "queue") if item.get(k) and k not in kw}
    previous = store.get_run(item["run_id"]) if item.get("run_id") else None
    lineage = item.get("execution_id") or (previous or {}).get("execution_id")
    if lineage and "execution_id" not in kw:
        extra["execution_id"] = lineage
    if previous and "retry_of" not in kw:
        extra["retry_of"] = previous["id"]
    new_id = store.queue_add(item["title"], item["body"], item["repo"], **extra, **kw)
    mine = lane(store.queue_item(new_id))
    waiting = [q for q in store.queue_items() if q["status"] == "queued" and q["id"] != new_id and lane(q) == mine]
    if waiting:
        store.queue_update(new_id, position=waiting[0]["position"] - 0.5)
    set_lane_paused(store, mine, False)
    note = (item.get("note") or "").split(" · " + RESTARTED)[0]
    store.queue_update(item["id"], note=f"{note} · {RESTARTED}{new_id}".lstrip(" ·"))
    store.kv_set(PAUSED_KEY, "0")
    return new_id, True


def result_branch_of(run: dict) -> str | None:
    """A branch later items can start from: delivered to the local repo, or pushed with a PR."""
    if run["state"] != "COMPLETED" or not run["integration_branch"]:
        return None
    reason = run["state_reason"] or ""
    if run["pr_url"] or "delivered to branch" in reason:
        return run["integration_branch"]
    return None



PROJECT_WORKFLOW_KEY = "project_workflow:"


def project_workflow(store, project_id: str) -> str:
    """How a project's build tasks run: "team" (the approved developers/validation) or a team shape."""
    from .shapes import PROJECT_SHAPES
    value = store.kv_get(PROJECT_WORKFLOW_KEY + project_id)
    return value if value in PROJECT_SHAPES else "team"

async def run_item(cfg: Config, store: Store, item: dict, *, echo=None, llm_transport=None,
                   sandbox=None) -> dict:
    from .approvals import dashboard_approver
    from .orchestrator import Orchestrator, new_run_id
    cfg = fresh_config(cfg, echo)        # settings edited since the worker started apply to this task
    c = copy.deepcopy(cfg)
    item = dict(item)
    if not item.get("execution_id") and item.get("project_id") and item.get("project_key"):
        prior = store._one("SELECT r.execution_id FROM queue_items q JOIN runs r ON r.id=q.run_id "
                           "WHERE q.project_id=? AND q.project_key=? AND q.milestone=? AND r.execution_id IS NOT NULL ORDER BY q.id LIMIT 1",
                           (item["project_id"], item["project_key"], item.get("milestone")))
        item["execution_id"] = (prior or {}).get("execution_id")
    team = item.get("team")
    if item.get("project_id") and not team:
        from .projects.store import Projects
        team = (Projects(store).get(item["project_id"]) or {}).get("team")
    if team:
        from .config import ConfigError
        from .teams import apply_team
        try:
            c = apply_team(c, team)
        except ConfigError as e:     # unknown/incomplete team: fail this task, don't run other models
            store.queue_update(item["id"], status="failed", finished_at=time.time(),
                               note=f"model team problem: {e}"[:500])
            return store.queue_item(item["id"])
    if item.get("project_id"):
        from .projects.store import Projects
        ps = Projects(store)
        p = ps.get(item["project_id"])
        if p["status"] != "running":
            return store.queue_item(item["id"])
        from .projects.spec import execution_policy
        policy = execution_policy(p["definition"])
        if not str(item.get("project_key") or "").startswith("spike:"):
            # Resolve from the approved definition, never from a lead's task prose.
            developers = 1 if item.get("project_action") == "request_review" else policy["developers"]
            c.developer_roles = c.developer_roles[:developers]
            c.limits.max_concurrent_agents = min(c.limits.max_concurrent_agents, developers)
            c.review.independent_agents = policy["validation"] == "independent" or item.get("project_action") == "request_review"
            item["mode"] = "reviewed" if developers == 1 else "swarm"
            # The owner can switch a project to Ralph mode (one agent, fresh passes) at any time;
            # it applies to build tasks from their next start. A requested review keeps its reviewer.
            shape = project_workflow(store, p["id"])
            if shape != "team" and item.get("project_action") != "request_review":
                from .shapes import SHAPES
                item["mode"] = shape
                c.review.independent_agents = True if SHAPES[shape].base in ("reviewed", "swarm") else c.review.independent_agents
                if SHAPES[shape].base in ("single", "reviewed", "ralph") and shape != "ralph-squad":
                    c.developer_roles = c.developer_roles[:1]
                    c.limits.max_concurrent_agents = 1
            store.queue_update(item["id"], mode=item["mode"])
        # One approved project owns publication; detached auto-fixes would escape its budget/lane.
        c.auto_merge.auto_fix = False
        c.auto_merge.enabled = True
        c.auto_merge.repos = [p["repo"]]
        c.self_heal.enabled = False
        c.github.create_pr = not str(item.get("project_key") or "").startswith("spike:")
        from .projects.autonomy import milestone_limit
        ms = ps.milestones(p["id"])[p["current_milestone"]]
        remaining = min(p["budget_usd"] - ps.spent(p["id"]),
                        milestone_limit(cfg, p, ms) - ps.spent(p["id"], p["current_milestone"]))
        requested = min(float(item["budget"] or c.limits.budget_usd), c.limits.budget_usd)
        if item.get("execution_id"):
            allowance = store._one("SELECT budget_usd-spent_usd AS remaining FROM execution_allowances WHERE id=?", (item["execution_id"],))
            if allowance:
                requested = min(requested, max(0, allowance["remaining"]))
        if remaining <= 0 or requested > remaining:
            from .projects.service import stop
            stop(ps, p, "The next run needs a budget review before it starts.", {"requested": requested, "remaining": remaining})
            return store.queue_item(item["id"])
        c.limits.budget_usd = min(c.limits.budget_usd, remaining)
    if item["budget"]:
        c.limits.budget_usd = min(c.limits.budget_usd, float(item["budget"])) if item.get("project_id") else float(item["budget"])
    if item["max_cycles"] is not None:
        c.limits.max_repair_cycles = int(item["max_cycles"])
    if item.get("max_runtime_s"):
        c.limits.max_runtime_s = int(item["max_runtime_s"])
    base, note = resolve_base(store, item)
    run_id = new_run_id()
    issues = c.workdir / "issues"
    issues.mkdir(parents=True, exist_ok=True)
    issue_file = issues / f"{run_id}.md"
    issue_file.write_text(f"# {item['title']}\n\n{item['body']}\n", encoding="utf-8")
    with store.transaction():  # the project check and the claim of this item are one decision
        if item.get("project_id"):
            from .projects.decisions import lead_active
            claim = lead_active(store.conn, item["project_id"])
            state = store.conn.execute("SELECT status FROM projects WHERE id=?", (item["project_id"],)).fetchone()
            if claim or not state or state["status"] != "running":
                return {**store.queue_item(item["id"]), "_deferred": True}
        claimed = store.conn.execute("UPDATE queue_items SET status='running',run_id=?,started_at=?,base_branch=?,note=? WHERE id=? AND status='queued'",
                                     (run_id, time.time(), base, note, item["id"]))
        if not claimed.rowcount:
            return {**(store.queue_item(item["id"]) or item), "_deferred": True}
    issue_url = item.get("issue_url")
    src = {"issue_url": issue_url} if issue_url else {"issue_file": str(issue_file), "repo": item["repo"]}
    if issue_url:
        _hook("on_run_start", cfg, item, echo=echo)
    def make(cc, seed, ctx=None, heal_of=None, attempt=None):
        execution_id = item.get("execution_id")
        orch = Orchestrator(cc, store, mode=item["mode"], echo=echo, llm_transport=llm_transport,
                            sandbox=sandbox, seed_run_id=seed, heal_of=heal_of, heal_attempt=attempt,
                            heal_context=ctx, execution_id=execution_id, retry_of=item.get("retry_of"))
        if item["approval"] == "yes":
            orch.approve = lambda q: True
        else:
            orch.approve = dashboard_approver(store, lambda: orch.run_id, cc.approval.timeout_s)
        return orch
    seed = item.get("seed_run_id")
    if seed:
        previous = store.get_run(seed)
        # Older workers seeded every environment failure, even a preflight stop
        # before a checkout existed. Keep its allowance, but start from the repo.
        if environment_blocked(store, previous) and not continuation_available(previous):
            seed = None
    await make(c, seed).execute(**src, base_branch=base, run_id=run_id)
    store.queue_update(item["id"], execution_id=store.get_run(run_id).get("execution_id"))

    async def launch(cc, seed, ctx, heal_of, attempt):
        rid = new_run_id()
        store.queue_update(item["id"], run_id=rid, note=(note + "; " if note else "")
                           + f"self-healing attempt {attempt} after {heal_of}")
        return await make(cc, seed, ctx, heal_of, attempt).execute(**src, base_branch=base, run_id=rid)
    from .postmortem import heal
    run_id = await heal(c, store, run_id, launch, attempts=item.get("heal_attempts"), echo=echo)
    run = store.get_run(run_id)
    if environment_blocked(store, run):
        # Docker down, image missing, no API key...: every other task would hit the same wall, so keep
        # this one in line and pause its queue until the problem is fixed (Resume starts it again).
        name = lane(item)
        with store.transaction():  # the item goes back in line exactly when its lane pauses
            set_lane_paused(store, name, True, reason="environment")
            store.queue_update(item["id"], status="queued", run_id=None, started_at=None,
                               seed_run_id=run_id if continuation_available(run) else seed,
                               note=f"{ENV_PAUSE_NOTE}: {(run['state_reason'] or '')[:300]}")
        if echo:
            echo(f"queue '{name}' paused: environment problem ({(run['state_reason'] or '')[:200]}). "
                 "Fix it, then resume the queue.")
        return store.queue_item(item["id"])
    status = {"COMPLETED": "done", "CANCELLED": "cancelled"}.get(run["state"], "failed")
    rb = result_branch_of(run)
    store.queue_update(item["id"], status=status, finished_at=time.time(), result_branch=rb,
                       note=(note + "; " if note else "")
                       + (f"after self-healing attempt {run['heal_attempt']}; " if run.get("heal_attempt") else "")
                       + f"{run['state']}: {(run['state_reason'] or '')[:300]}")
    if issue_url:
        _hook("on_run_end", cfg, store, item, run_id, echo=echo)
    follow_up_after_decline(store, cfg, item, run_id, echo=echo)
    return store.queue_item(item["id"])


DECLINE_FOLLOW_UP_KEY = "decline_followup:"


def follow_up_after_decline(store: Store, cfg: Config, item: dict, run_id: str, echo=None) -> int | None:
    """The owner declined publishing this run and asked for a fix: queue a follow-up that continues
    this run's code with their reason added. The decision was the owner's, so the task's allowance is
    renewed like an approved retry."""
    reason = store.kv_get(DECLINE_FOLLOW_UP_KEY + run_id)
    if reason is None:
        return None
    store.kv_set(DECLINE_FOLLOW_UP_KEY + run_id, None)
    run = store.get_run(run_id)
    try:
        from .execution import approve_retry, snapshot
        snap = snapshot(store, run_id) or {}
        runtime = float(run.get("max_runtime_s") or cfg.limits.max_runtime_s)
        if snap:
            approve_retry(store, cfg, run_id, budget=float(snap.get("spent_usd") or 0) + float(item.get("budget") or run.get("budget_usd") or cfg.limits.budget_usd),
                          runtime_s=max(1.0, time.time() - float(snap["created_at"])) + runtime)
        body = (item["body"].rstrip() + "\n\n## The owner declined the previous attempt\n"
                + (reason.strip() or "No reason given.") + "\nContinue from that attempt's code and fix this.")
        qid, _ = requeue(store, {**item, "body": body}, seed_run_id=run_id if continuation_available(run) else None,
                         approval="dashboard", chain=0,
                         **{k: item[k] for k in ("budget", "mode", "max_cycles", "max_runtime_s", "team") if item.get(k) is not None})
        store.event(run_id, "queue", f"queued follow-up task #{qid} with the owner's reason for declining")
        if echo:
            echo(f"queued follow-up task #{qid}: continues {run_id} with your reason for declining")
        return qid
    except Exception as e:  # noqa: BLE001 - never let this change the finished run
        store.event(run_id, "queue", f"could not queue the follow-up after decline: {type(e).__name__}: {e}", level="warn")
        return None


def _hook(name: str, *args, echo=None) -> None:
    """Update the GitHub issue a watched task came from; never let that break the queue."""
    from . import watch
    try:
        getattr(watch, name)(*args)
    except Exception as e:  # noqa: BLE001
        if echo:
            echo(f"watch: could not update the GitHub issue ({name}): {type(e).__name__}: {e}")


ENV_PAUSE_NOTE = "paused, not failed: environment problem"


def continuation_available(run: dict | None) -> bool:
    """A preflight failure has no code to continue; allowance identity is separate."""
    return bool(run and run.get("integration_branch") and run.get("run_dir")
                and (Path(run["run_dir"]) / "repo").is_dir())


def environment_blocked(store: Store, run: dict | None) -> bool:
    """A run stopped by the environment check (not by anything about its task)."""
    if not run or run.get("state") != "BLOCKED":
        return False
    return any(e["kind"] == "environment" and e["level"] == "error"
               for e in store._all("SELECT kind, level FROM events WHERE run_id = ? AND kind = 'environment'",
                                   (run["id"],)))


ENV_RECHECK_S = 60.0


def environment_paused_lanes(store: Store) -> list[str]:
    """Lanes that paused themselves for an environment problem (not by you, not for a failed task)."""
    lanes = []
    for item in store.queue_items(include_finished=False):
        name = lane(item)
        if item["status"] == "queued" and (item.get("note") or "").startswith(ENV_PAUSE_NOTE) \
                and lane_paused(store, name) and name not in lanes:
            lanes.append(name)
    return lanes


async def resume_environment_paused(store: Store, cfg: Config, echo=None, check=None) -> list[str]:
    """When Docker/keys are fine again, resume the lanes the environment paused. They paused
    themselves, so they resume themselves; a lane you paused stays paused."""
    lanes = environment_paused_lanes(store)
    if not lanes:
        return []
    from .preflight import environment_problems
    problems = await asyncio.to_thread(check or environment_problems, cfg)
    if problems:
        return []
    with store.transaction():
        for name in lanes:
            set_lane_paused(store, name, False)
            for item in store.queue_items(include_finished=False):
                if lane(item) == name and (item.get("note") or "").startswith(ENV_PAUSE_NOTE):
                    store.queue_update(item["id"], note="environment fixed; resumed automatically")
    if echo:
        for name in lanes:
            echo(f"queue[{name}] resumed: the environment problem is fixed")
    return lanes


def retry_blocked(store: Store, queue: str | None = None) -> list[int]:
    """Put failed items whose run was BLOCKED back in line, in their original order (same rows)."""
    out = []
    for i in store.queue_items(include_finished=True):
        if i["status"] != "failed" or (queue and lane(i) != queue):
            continue
        if "BLOCKED:" not in (i.get("note") or "") or RESTARTED in (i.get("note") or ""):
            continue
        store.queue_update(i["id"], status="queued", run_id=None, started_at=None, finished_at=None,
                           note="retried after BLOCKED: " + (i.get("note") or "")[:200])
        out.append(i["id"])
    return out


def fresh_config(cfg: Config, echo=None) -> Config:
    """Re-read swarmforge.yaml so a long-running worker uses the current settings (models, steps,
    repair cycles...) for each new task and its self-healing retries. Keeps the old config if the
    file is missing or invalid right now."""
    path = getattr(cfg, "source_path", None)
    if not path or not Path(path).exists():
        return cfg
    try:
        from .config import load_config
        return load_config(str(path))
    except Exception as e:  # noqa: BLE001 - a half-edited file must not stop the queue
        if echo:
            echo(f"swarmforge.yaml could not be re-read ({type(e).__name__}: {e}); using the settings from start-up")
        return cfg


def lane(item: dict) -> str:
    return (item.get("queue") or DEFAULT_QUEUE).strip() or DEFAULT_QUEUE


def lane_paused(store: Store, name: str) -> bool:
    return store.kv_get(LANE_PAUSED.format(name)) == "1"


def set_lane_paused(store: Store, name: str, paused: bool, *, reason: str | None = None) -> None:
    store.kv_set(LANE_PAUSED.format(name), "1" if paused else None)
    store.kv_set("queue_pause_reason:" + name, reason if paused else None)


def resume_all(store: Store) -> None:
    store.kv_set(PAUSED_KEY, "0")
    for name in store.queue_names():
        set_lane_paused(store, name, False)


async def _run_safe(cfg, store, item, *, echo, llm_transport, sandbox) -> dict:
    try:
        return await run_item(cfg, store, item, echo=echo, llm_transport=llm_transport, sandbox=sandbox)
    except Exception as e:  # never let one item kill the worker silently
        store.queue_update(item["id"], status="failed", finished_at=time.time(),
                           note=f"worker error: {type(e).__name__}: {e}")
        return store.queue_item(item["id"])


async def _reconcile_on_start(store: Store, cfg: Config, echo) -> None:
    """Settle pushes/PRs/merges a crashed worker left open, so their tasks can be retried."""
    from .reconcile import open_checkpoints, open_requests, reconcile_all
    if not open_checkpoints(store) and not open_requests(store):
        return
    try:
        lines = await asyncio.to_thread(reconcile_all, store, cfg)
    except Exception as exc:  # noqa: BLE001 - GitHub unreachable: records stay open, nothing is repeated
        if echo:
            echo(f"reconcile: could not check interrupted external actions ({type(exc).__name__}: {exc})")
        return
    for line in lines:
        if echo:
            echo(f"reconcile: {line['operation']}: {line['outcome']} — {line['note']}")


async def work(cfg: Config, store: Store, *, echo=print, llm_transport=None, sandbox=None,
               max_items: int | None = None, poll_s: float = 2.0) -> int:
    """Work through every queue ("pile"). Each queue runs its items strictly in order, one at a time;
    different queues run side by side (at most `limits.max_parallel_queues`). Returns items processed.
    The global pause stops new starts everywhere; a failed item (policy "stop") pauses only its queue."""
    # Two dashboard launches can race before either child records its PID. Claim the worker
    # inside a write transaction so a project cannot dispatch duplicate runs in that window.
    with store.transaction():
        other = worker_pid(store)
        if other and other != os.getpid():
            if echo:
                echo(f"another queue worker is already running (pid {other})")
            return 0
        store.conn.execute("INSERT INTO kv(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (WORKER_KEY, str(os.getpid())))
    await _reconcile_on_start(store, cfg, echo)
    done = started = 0
    running: dict[str, tuple[dict, asyncio.Task]] = {}
    external_running: set[int] = set()
    project_poll = 0.0
    project_task = None
    handed_over = False
    try:
        # recover items left 'running' by a crashed worker
        previous = store.kv_get(PREVIOUS_WORKER_KEY)
        previous_alive = bool(previous and previous != str(os.getpid()) and pid_alive(int(previous)))
        for i in store.queue_items(include_finished=False):
            if i["status"] == "running" and previous_alive:
                external_running.add(i["id"])  # the worker that handed over to us is still finishing it
                continue
            if i["status"] == "running":
                prior = store.get_run(i["run_id"]) if i.get("run_id") else None
                if prior and prior.get("execution_id"):
                    owner = store._one("SELECT active_run,owner_pid FROM execution_allowances WHERE id=?", (prior["execution_id"],))
                    if owner and owner["active_run"] == prior["id"] and pid_alive(owner["owner_pid"]):
                        external_running.add(i["id"])
                        continue
                if prior and prior["state"] in ("COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "BUDGET_EXCEEDED"):
                    if prior.get("execution_id"):
                        from .execution import recover
                        recover(store, prior["id"])
                    store.queue_update(i["id"], status={"COMPLETED": "done", "CANCELLED": "cancelled"}.get(prior["state"], "failed"),
                                       execution_id=prior.get("execution_id"), finished_at=time.time(), note="Recovered completed run after worker restart; external actions were not repeated")
                    continue
                if prior:
                    from .execution import ensure_allowance, recover
                    from .postmortem import resumable
                    if prior.get("pid") and pid_alive(prior["pid"]):
                        continue  # a live owner must finish or be explicitly cancelled
                    eid = ensure_allowance(store, prior["id"], cfg, prior.get("heal_of") or prior.get("seed_run_id"))
                    retry = recover(store, prior["id"])
                    store.queue_update(i["id"], status="queued" if retry else "failed", execution_id=eid,
                                       seed_run_id=prior["id"] if resumable(store, prior["id"]) else None,
                                       retry_of=prior["id"], run_id=None if retry else prior["id"],
                                       started_at=None if retry else i.get("started_at"),
                                       note="Lost worker: recovering retained work within the shared allowance" if retry else "Lost worker: recovery stopped; review retained evidence and external actions")
                    continue
                # put it back in line once (the worker was restarted, e.g. for new code); a second
                # interruption marks it failed so a task that crashes the worker can't loop forever
                again = "worker stopped while this item was running" in (i.get("note") or "")
                if again:
                    store.queue_update(i["id"], status="failed", finished_at=time.time(),
                                       note="worker stopped while this item was running (twice); not retried")
                else:
                    store.queue_update(i["id"], status="queued", run_id=None, started_at=None,
                                       note="worker stopped while this item was running; queued again")
                run = store.get_run(i["run_id"]) if i.get("run_id") else None
                if run and run["state"] not in ("COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "BUDGET_EXCEEDED"):
                    store.update_run(run["id"], state="FAILED", finished_at=time.time(),
                                     state_reason="the queue worker stopped while this run was going")
        limit = max(1, int(getattr(cfg.limits, "max_parallel_queues", 3) or 1))
        env_check_at = 0.0
        while True:
            if time.monotonic() >= env_check_at:
                env_check_at = time.monotonic() + ENV_RECHECK_S
                await resume_environment_paused(store, cfg, echo)
            for name, (item, task) in list(running.items()):
                if not task.done():
                    continue
                del running[name]
                result = task.result()
                if result.get("_deferred"):
                    started -= 1
                    continue
                done += 1
                if echo:
                    echo(f"queue[{name}]: #{item['id']} -> {result['status']}")
                if result["status"] != "done" and (store.kv_get(POLICY_KEY) or "stop") == "stop":
                    pause_reason = "environment" if result["status"] == "queued" and str(result.get("note") or "").startswith(ENV_PAUSE_NOTE) else "failure"
                    set_lane_paused(store, name, True, reason=pause_reason)
                    if echo:
                        echo(f"queue[{name}] paused because #{item['id']} did not complete (policy: stop on failure)")
            paused = store.kv_get(PAUSED_KEY) == "1"
            restart = handed_over or store.kv_get(RESTART_KEY) == "1"      # new code was installed: finish, then restart
            if restart and running and not handed_over and (project_task is None or project_task.done()) \
                    and _can_hand_over(store, [item for item, _ in running.values()]):
                # Hand over instead of draining: a fresh worker with the new code starts now and
                # leaves these runs alone (their allowances are owned by this live process); this
                # process only finishes them. Projects and other lanes no longer wait for them.
                store.kv_set(RESTART_KEY, None)
                store.kv_set(PREVIOUS_WORKER_KEY, str(os.getpid()))
                store.kv_set(WORKER_KEY, None)
                handed_over = True
                note_restart_wait(store, [])
                if echo:
                    echo(f"queue worker handing over to a new worker; finishing {len(running)} running item(s) here")
                start_worker(cfg, store, keep_pause=True)
            elif restart and running and not handed_over:
                note_restart_wait(store, [item for item, _ in running.values()])
            if handed_over and not running:
                break
            if restart and not running and (project_task is None or project_task.done()):
                note_restart_wait(store, [])
                store.kv_set(RESTART_KEY, None)
                store.kv_set(WORKER_KEY, None)
                if echo:
                    echo("queue worker restarting with the updated code")
                if any(i["status"] == "queued" for i in store.queue_items(include_finished=False)) or store._one("SELECT id FROM projects WHERE status='running' LIMIT 1"):
                    start_worker(cfg, store, keep_pause=True)
                break
            can_start = not paused and not restart and (max_items is None or started < max_items)
            from .projects import service as projects
            from .projects.store import Projects
            if project_task is not None and project_task.done():
                project_task.result()
                project_task = None
                # Give queued tasks a dispatch opportunity after a slow lead turn;
                # starting another refresh immediately would reclaim its project fence.
                project_poll = max(project_poll, time.monotonic() + poll_s)
            if can_start and project_task is None and time.monotonic() >= project_poll:
                project_task = asyncio.create_task(projects.tick(fresh_config(cfg, echo), store, transport=llm_transport))
                project_poll = time.monotonic() + 10
            startable = []
            if can_start:
                seen = set(running) | {lane(q) for q in store.queue_items(include_finished=False)
                                       if q["id"] in external_running and q["status"] == "running"}
                for item in store.queue_items(include_finished=False):
                    name = lane(item)
                    if item["status"] != "queued" or name in seen or lane_paused(store, name) or not projects.can_start(store, item):
                        continue
                    seen.add(name)
                    startable.append(item)
                for item in startable:
                    if len(running) >= limit or (max_items is not None and started >= max_items):
                        break
                    name = lane(item)
                    if echo:
                        echo(f"queue[{name}]: starting #{item['id']} {item['title']}")
                    running[name] = (item, asyncio.ensure_future(_run_safe(
                        cfg, store, item, echo=echo, llm_transport=llm_transport, sandbox=sandbox)))
                    started += 1
            if not running:
                if restart:
                    if project_task is not None:
                        await asyncio.sleep(poll_s)
                    continue
                if not paused and (max_items is None or started < max_items) and project_task is not None and not project_task.done():
                    await asyncio.sleep(poll_s)  # let automatic recovery reopen a waiting project before deciding the worker is idle
                    continue
                if paused and echo:
                    echo("queue paused")
                if not paused and not restart and (max_items is None or started < max_items) and any(p["status"] == "running" for p in Projects(store).list()):
                    await asyncio.sleep(poll_s)
                    continue
                if not paused and not restart and max_items is None:
                    from .projects.autonomy import supervision_pending
                    if supervision_pending(fresh_config(cfg, echo), store):
                        # A stopped unattended project will be reopened after its back-off:
                        # an idle exit here is what left projects dead overnight.
                        await asyncio.sleep(max(poll_s, 15))
                        continue
                if paused or not startable or (max_items is not None and started >= max_items):
                    break
                continue
            await asyncio.wait([t for _, t in running.values()], timeout=poll_s,
                               return_when=asyncio.FIRST_COMPLETED)
    finally:
        if project_task is not None:
            project_task.cancel()
            await asyncio.gather(project_task, return_exceptions=True)
        for _, task in running.values():          # worker cancelled (Ctrl+C): stop the runs it owns
            task.cancel()
        await asyncio.gather(*(task for _, task in running.values()), return_exceptions=True)
        if store.kv_get(WORKER_KEY) == str(os.getpid()):
            store.kv_set(WORKER_KEY, None)
    return done


def start_worker(cfg: Config, store: Store, keep_pause: bool = False) -> int | None:
    """Start the background worker process (no-op if one is running). Returns its pid."""
    import subprocess
    import sys
    if not keep_pause:
        store.kv_set(PAUSED_KEY, "0")
    pid = worker_pid(store)
    if pid:
        return pid
    logs = cfg.workdir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = open(logs / "queue-worker.log", "a", encoding="utf-8")
    kwargs: dict = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL,
                    "cwd": str(cfg.source_path.parent),
                    "env": {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}}
    if cfg.github.account_id:  # this account's worker: its own workspace and GitHub token only
        kwargs["env"]["SWARMFORGE_ACCOUNT_ID"] = cfg.github.account_id
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    p = subprocess.Popen([sys.executable, "-m", "swarmforge.cli", "-c", str(cfg.source_path), "queue", "work"],
                         **kwargs)
    log.close()
    return p.pid
