"""Team shapes: who works on a task, in what order.

A shape is independent of the model lineup (teams.py: which models fill the roles). Every shape reuses one of
the core workflows (`base`) for planning, testing, review, repair and delivery, and changes one part:

  single        one agent, no tester or reviewer, no pull request
  solo          one developer, the tests as its self-check, repair rounds and a pull request
  reviewed      one developer, an independent tester and reviewer
  pair          a driver writes; a navigator (another model) checks every few steps
  testfirst     the tester writes failing acceptance tests first; developers make them pass
  swarm         a planner, parallel developers, tester and reviewer
  architect     an architect lays down the structure and stubs first; builders fill it in
  redteam       after the build, a breaker attacks it with tests; the team fixes what breaks
  tournament    3-5 developers (different models) solve it independently; tests and a judge pick one
  army          many cheap developers on 10-30 tiny tasks at once
  ralph         one agent in fresh passes from a plan file (see ralph.py)
  ralph-squad   several Ralph loops at once, each owning one part of the plan
  auto          picks reviewed or swarm by task size

Code still decides everywhere: tests are run by SwarmForge, and the gate, merges and publishing are
deterministic. Shapes only change which agents run and what they are asked to do.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import time
from dataclasses import dataclass

from . import prompts
from .agent.runtime import AgentResult
from .agent.tools import READ_TOOLS, WRITE_TOOLS, TerminalTool, ToolContext
from .state import TaskState
from .testing import run_tests
from .workspace import git


@dataclass(frozen=True)
class Shape:
    name: str
    label: str
    base: str
    summary: str
    cost: str
    for_projects: bool = True


SHAPES: dict[str, Shape] = {s.name: s for s in [
    Shape("single", "Single agent", "single", "One agent does everything; no tester, reviewer or pull request.", "$", False),
    Shape("solo", "Solo", "single", "One strong developer; SwarmForge's test runs are its self-check, with repair rounds and a pull request.", "$"),
    Shape("reviewed", "Reviewed", "reviewed", "One developer plus an independent tester and reviewer.", "$$"),
    Shape("pair", "Pair", "reviewed", "A driver writes the code; a navigator (another model) checks every few steps and can stop bad directions early.", "$$"),
    Shape("testfirst", "Test-first", "swarm", "The tester writes failing acceptance tests first; developers make them pass and may not change them.", "$$"),
    Shape("swarm", "Swarm", "swarm", "A planner, parallel developers, a tester and a reviewer.", "$$$"),
    Shape("architect", "Architect + builders", "swarm", "An architect writes the structure and stubs first; builders fill in the pieces in parallel.", "$$$"),
    Shape("redteam", "Red team", "swarm", "After the build, a breaker attacks it with edge cases and misuse; the team fixes what breaks.", "$$$"),
    Shape("tournament", "Tournament", "reviewed", "3-5 developers on different models solve it independently; tests and a judge pick the winner.", "$$$"),
    Shape("army", "Army", "swarm", "Many cheap developers on 10-30 tiny tasks at once, with merges and conflict resolution.", "$$$$"),
    Shape("ralph", "Ralph loop", "ralph", "One agent in short, fresh passes from a plan it keeps; tests decide which passes stay.", "$"),
    Shape("ralph-squad", "Ralph squad", "ralph", "Several Ralph loops at once, each owning one part of the plan.", "$$$"),
    Shape("auto", "Auto", "auto", "Picks Reviewed or Swarm by the size of the task.", "$-$$$", False),
]}
MODES = tuple(SHAPES)
PROJECT_SHAPES = tuple(n for n, s in SHAPES.items() if s.for_projects)

PAIR_ROUNDS = 6
TOURNAMENT_SIZE = 4
ARMY_SIZE = 12
ARMY_CONCURRENCY = 6
SQUAD_SIZE = 3


def base_mode(mode: str) -> str:
    if mode not in SHAPES:
        raise ValueError(f"unknown team shape: {mode}")
    return SHAPES[mode].base


def _json_terminal(name: str, description: str, schema: dict, check) -> TerminalTool:
    def v(args):
        try:
            return check(args)
        except (KeyError, TypeError, ValueError) as e:
            return None, f"invalid {name}: {e}"
    return TerminalTool(name, description, schema, v)


# ======================================================================== pair
NAVIGATOR_SYSTEM = prompts.SECURITY_PREAMBLE + """
You are the NAVIGATOR in pair programming. The driver (another developer) is working in the worktree
you can read. Look at what changed so far (git_changes) and the task. Your job is to catch wrong
directions early: misunderstood requirements, wrong files, missing tests, broken existing behaviour,
over-engineering, or a dead end. Be brief and concrete (file, function, what to do instead).
verdict: "continue" (on track; notes optional), "redirect" (stop and change course; notes required),
or, when the driver says it is finished, "approve" (done and right) or "redirect" (what is missing).
Never write code yourself."""


def _navigator_terminal() -> TerminalTool:
    def check(args):
        verdict, notes = args.get("verdict"), str(args.get("notes") or "").strip()
        if verdict not in ("continue", "redirect", "approve"):
            raise ValueError("verdict must be continue, redirect or approve")
        if verdict == "redirect" and not notes:
            raise ValueError("a redirect needs notes")
        return {"verdict": verdict, "notes": notes[:3000]}, None
    return _json_terminal("submit_navigation", "Tell the driver whether to continue, change course, or that it is done.",
                          {"type": "object", "properties": {"verdict": {"type": "string", "enum": ["continue", "redirect", "approve"]},
                                                            "notes": {"type": "string"}}, "required": ["verdict"]}, check)


async def _navigate(o, task, ctx: ToolContext, finished: bool, summary: str, rnd: int) -> dict:
    user = "\n\n".join([prompts.render_issue(o.issue.title, o.issue.body),
                        f"## The driver's task {task.id}: {task.title}\n{task.description}",
                        "Acceptance criteria:\n" + "\n".join(f"- {c}" for c in task.acceptance_criteria),
                        (f"The driver says it is FINISHED: {summary}" if finished else
                         f"Check-in {rnd}: the driver used its steps for this stretch and will continue after your notes."),
                        "Read the changes (git_changes) and relevant files, then call submit_navigation."])
    nav_ctx = ToolContext(workspace=ctx.workspace, base_sha=o.ws.base_sha)
    res = await o._agent("reviewer", task.id, NAVIGATOR_SYSTEM, user, o._review_tools(), _navigator_terminal(),
                         nav_ctx, transcript_suffix=f"nav{rnd}")
    if not res.ok:
        o.log("pair", f"navigator check-in {rnd} failed ({res.error}); the driver continues", task_key=task.id, level="warn")
        return {"verdict": "approve" if finished else "continue", "notes": ""}
    o.log("pair", f"navigator: {res.value['verdict']}" + (f" - {res.value['notes'][:300]}" if res.value["notes"] else ""),
          task_key=task.id, role="reviewer", data=res.value)
    return res.value


async def pair_develop(o, task, attempt: int, prev_error: str | None, ctx: ToolContext, tools, terminal) -> AgentResult:
    """The driver works in stretches of a few steps; after each stretch, and when it says it is done,
    the navigator reads the worktree and says continue, redirect, or approve."""
    rc = o.cfg.roles[task.role]
    stretch = max(8, rc.max_steps // 3)
    notes, used, res = "", 0, None
    for rnd in range(1, PAIR_ROUNDS + 1):
        user = o._dev_prompt(task, attempt, prev_error)
        if rnd > 1:
            user += ("\n\n## Pair programming\nYou are the driver. Your worktree already contains your work so far in "
                     "this task. Continue from it.")
        if notes:
            user += f"\n\n## Your navigator says\n{notes}\nDeal with this first."
        res = await o._agent(task.role, task.id, prompts.DEVELOPER_SYSTEM, user, tools, terminal, ctx,
                             transcript_suffix=f"a{attempt}-d{rnd}", max_steps=stretch)
        used += res.steps
        if not res.ok and res.status != "max_steps":
            return res
        nav = await _navigate(o, task, ctx, res.ok, (res.value or {}).get("summary", "") if res.ok else "", rnd)
        if res.ok and nav["verdict"] == "approve":
            return res
        if not res.ok and used >= 2 * rc.max_steps:
            return res
        notes = nav["notes"] or ("The navigator did not approve yet; check the acceptance criteria again." if res.ok else "")
    return res


# =================================================================== test-first
async def tests_first(o) -> None:
    """The tester writes the acceptance tests before any code exists. Developers get the list of test
    files and must make them pass; SwarmForge restores the files if anyone changes them."""
    before = git(o.ws.repo, "rev-parse", "HEAD").strip()
    o.log("test", "test-first: the tester writes the acceptance tests before any code")
    report = await o._run_tester(0, early=True)
    after = git(o.ws.repo, "rev-parse", "HEAD").strip()
    files = [f for f in git(o.ws.repo, "diff", "--name-only", before, after).splitlines() if f] if after != before else []
    fut = asyncio.get_running_loop().create_future()
    fut.set_result(report)
    o._early_tester = fut  # the testing phase uses this report instead of running the tester again
    o._locked_tests = (after, files)
    if files:
        o._shape_dev_note = ("## Test-first\nThese acceptance tests were written before any code and are already in your "
                             "worktree. They fail now; your job is to make them pass. Do NOT edit, skip, delete or weaken "
                             "them (SwarmForge restores them if they change):\n" + "\n".join(f"- {f}" for f in files))
        o.log("test", f"test-first: {len(files)} test file(s) locked: {', '.join(files[:10])}")
    else:
        o.log("test", "test-first: the tester added no test files; continuing as a normal swarm", level="warn")


def restore_locked_tests(o) -> list[str]:
    sha, files = getattr(o, "_locked_tests", (None, []))
    if not files:
        return []
    restored = []
    for f in files:
        if git(o.ws.repo, "diff", "--name-only", sha, "--", f, check=False).strip():
            git(o.ws.repo, "checkout", sha, "--", f)
            restored.append(f)
    if restored:
        git(o.ws.repo, "add", "-A", "--", *restored)
        git(o.ws.repo, "commit", "-q", "-m", "SwarmForge: restore the test-first acceptance tests")
        o.log("test", f"a developer changed the locked acceptance tests; restored {', '.join(restored)}", level="warn")
    return restored


# =================================================================== architect
ARCHITECT_SYSTEM = prompts.SECURITY_PREAMBLE + """
You are the ARCHITECT. Before a team of builders starts, you lay down the structure they will fill in.
Read the task and the repository, then write ONLY the skeleton:
- the new modules/files in the right places, following the repository's conventions;
- the public interfaces: classes, function signatures, data types, with short docstrings that say
  what each does, its inputs, outputs and errors; bodies are `raise NotImplementedError` (or the
  language's equivalent) unless a line or two is trivially obvious;
- ARCHITECTURE.md at the repository root (or extend it): the components, which file owns what, how
  data flows between them, and the decisions builders must follow.
Do not implement the features. Do not break existing code or tests. Keep it small and clear: builders
will work in parallel against your interfaces, so make the boundaries between files clean.
Finish with a summary listing every file and interface you created."""


async def architect(o, repo_summary: str) -> None:
    key = "architect"
    path, branch = await asyncio.to_thread(o.ws.create_worktree, key)
    await o._ensure_deps(path, key)
    o.store.upsert_task(o.run_id, key, title="Architecture and stubs", kind="implement", role=o.single_role,
                        state="RUNNING", started_at=time.time(), branch=branch, worktree=str(path), cycle=0)
    ctx = ToolContext(workspace=path, sandbox=o.sandbox, installer=o._tool_installer(),
                      command_timeout_s=o.cfg.sandbox.command_timeout_s, artifacts_dir=o.artifacts / key,
                      test_command=o.cfg.project.test_command, base_sha=o.ws.base_sha)
    user = "\n\n".join([prompts.render_issue(o.issue.title, o.issue.body), prompts.render_repo_summary(repo_summary),
                        o._test_hint()])
    res = await o._agent(o.single_role, key, ARCHITECT_SYSTEM, user, READ_TOOLS + WRITE_TOOLS + o._exec_tools(),
                         o._finish_terminal(), ctx)
    summary = (res.value or {}).get("summary", "") if res.ok else ""
    sha = await asyncio.to_thread(o.ws.commit_all, path, f"Architecture and stubs\n\n{summary}"[:4000]) if res.ok else None
    kept = False
    if sha:
        from .ralph import acceptable
        ev = await run_tests(o.sandbox, path, o.cfg.project.test_command, o.artifacts, key, o.cfg.sandbox.command_timeout_s)
        ok, why = acceptable(ev, getattr(o, "baseline", None))
        if ok:
            mr = await asyncio.to_thread(o.ws.merge_into_integration, branch, "Integrate the architecture")
            kept = mr.ok
        else:
            o.log("plan", f"the architecture broke existing tests ({why}); the builders start without it", level="warn")
    await asyncio.to_thread(o.ws.remove_worktree, path)
    o.store.upsert_task(o.run_id, key, state="INTEGRATED" if kept else "FAILED", ended_at=time.time(),
                        summary=summary[:2000] or None, error=None if kept else (res.error or "not kept"))
    if kept:
        o.issue.body = (o.issue.body.rstrip() + "\n\n## Architecture (already in the repository)\n" + summary[:4000] +
                        "\nSee ARCHITECTURE.md. Plan tasks that fill in these stubs, one area per task, and keep the "
                        "interfaces; change them only if they are clearly wrong, and say so.")
        o.log("plan", "architecture and stubs are in place; the planner splits the building work against them")


# ===================================================================== red team
BREAKER_SYSTEM = prompts.SECURITY_PREAMBLE + """
You are the RED TEAM. The team says this change works. Try to break it the way real users and real
data would: edge cases, empty and huge inputs, wrong types, unicode, missing files, bad config,
repeated or concurrent use, interrupted operations, error paths, and anything the task promises
that the happy-path tests don't actually exercise.
Write NEW test files only, under tests/redteam/ (or the repository's test folder with a redteam_ prefix).
Each test must check behaviour the task or the repository clearly promises; never invent new
requirements. Run your tests. Keep only tests that expose a genuine defect, plus a few that prove
important edge cases already work. Finish with a summary listing each defect you found."""


async def red_team(o, cycle: int) -> list[dict]:
    """A breaker writes tests that attack the integrated change. Its tests are merged (so a fix must
    make them pass); the ones that fail now become blocking problems for the repair cycle."""
    from .orchestrator import _revert_non_test_changes
    key = f"redteam-c{cycle}"
    path, branch = await asyncio.to_thread(o.ws.create_worktree, key)
    await o._ensure_deps(path, key)
    o.store.upsert_task(o.run_id, key, title=f"Red team round {cycle + 1}", kind="test", role="tester",
                        state="RUNNING", started_at=time.time(), branch=branch, worktree=str(path), cycle=cycle)
    ctx = ToolContext(workspace=path, sandbox=o.sandbox, installer=o._tool_installer(),
                      command_timeout_s=o.cfg.sandbox.command_timeout_s, artifacts_dir=o.artifacts / key,
                      test_command=o.cfg.project.test_command, base_sha=o.ws.base_sha)
    crit = "\n".join(f"- {c.id}: {c.text}" for c in getattr(o.plan, "acceptance_criteria", []))
    user = "\n\n".join([prompts.render_issue(o.issue.title, o.issue.body), "Acceptance criteria:\n" + (crit or "(none)"),
                        "Files the team changed:\n" + "\n".join(await asyncio.to_thread(o.ws.changed_files)),
                        o._test_hint()])
    res = await o._agent("tester", key, BREAKER_SYSTEM, user, READ_TOOLS + WRITE_TOOLS + o._exec_tools(),
                         o._finish_terminal(), ctx)
    reverted = await asyncio.to_thread(_revert_non_test_changes, path)
    if reverted:
        o.log("test", f"red team may only add tests; reverted {reverted}", task_key=key, level="warn")
    problems: list[dict] = []
    added = [f for f in git(path, "status", "--porcelain", "-uall").splitlines() if f]
    sha = await asyncio.to_thread(o.ws.commit_all, path, f"{key}: red-team tests") if res.ok and added else None
    if sha:
        ev = await run_tests(o.sandbox, path, o.cfg.project.test_command, o.artifacts, key, o.cfg.sandbox.command_timeout_s)
        last = getattr(o, "_last_evidence", None)
        before = {k for k, v in (last.cases if last else {}).items() if v in ("failed", "error")}
        for f in ev.failures[:10]:
            if f["id"] not in before:
                problems.append({"kind": "tests", "summary": f"Red team: {f['id']} fails: {(f.get('message') or f.get('text') or '')[:300]}"})
        mr = await asyncio.to_thread(o.ws.merge_into_integration, branch, f"Integrate {key}")
        if not mr.ok:
            problems = []
            o.log("test", f"red-team tests conflict with the integration branch ({mr.conflicts}); discarded", task_key=key, level="warn")
    await asyncio.to_thread(o.ws.remove_worktree, path)
    o.store.upsert_task(o.run_id, key, state="INTEGRATED" if sha else "FAILED" if not res.ok else "SUCCEEDED",
                        ended_at=time.time(), summary=(res.value or {}).get("summary", "")[:2000] if res.ok else None,
                        error=None if res.ok else res.error)
    o.log("test", f"red team round {cycle + 1}: {len(problems)} defect(s) found" if problems else
          f"red team round {cycle + 1}: nothing broke", task_key=key, level="warn" if problems else "info")
    return problems


# =================================================================== tournament
JUDGE_SYSTEM = prompts.SECURITY_PREAMBLE + """
You are the JUDGE of a tournament: several developers solved the same task independently. You get
each entry's test results and diff. Pick the entry that best does what the task asks, with the best
tests, the least risk and the clearest code. Prefer correctness over size. Answer with the entry number
and a short reason."""


def _contestants(o) -> list[str]:
    """Different models where possible: the developer roles, then other roles' models (not the reviewer,
    who judges), cloned as developers."""
    picked, models = [], set()
    for role in list(o.cfg.developer_roles) + ["planner", "tester", o.cfg.librarian_role]:
        rc = o.cfg.roles.get(role)
        if rc and rc.model not in models and rc.model != o.cfg.roles["reviewer"].model:
            name = role if role in o.cfg.developer_roles else f"contender-{role}"
            if name not in o.cfg.roles:
                o.cfg.roles[name] = dataclasses.replace(o.cfg.roles[o.cfg.developer_roles[0]], name=name, model=rc.model)
            picked.append(name)
            models.add(rc.model)
        if len(picked) >= TOURNAMENT_SIZE:
            break
    while len(picked) < 3:  # one model only: several independent tries at different temperatures
        name = f"contender-{len(picked) + 1}"
        base = o.cfg.roles[o.cfg.developer_roles[0]]
        o.cfg.roles[name] = dataclasses.replace(base, name=name, temperature=min(1.0, base.temperature + .3 * len(picked)))
        picked.append(name)
    return picked


async def tournament(o, task) -> object:
    roles = _contestants(o)
    o.log("tournament", f"{len(roles)} entries: " + ", ".join(f"{r} ({o.cfg.roles[r].model})" for r in roles))

    async def entry(i: int, role: str) -> dict:
        key = f"entry{i}"
        path, branch = await asyncio.to_thread(o.ws.create_worktree, key)
        await o._ensure_deps(path, key)
        o.store.upsert_task(o.run_id, key, title=f"Entry {i}: {o.cfg.roles[role].model}", kind="implement", role=role,
                            model=o.cfg.roles[role].model, state="RUNNING", started_at=time.time(), branch=branch,
                            worktree=str(path), cycle=0)
        ctx = ToolContext(workspace=path, sandbox=o.sandbox, installer=o._tool_installer(),
                          command_timeout_s=o.cfg.sandbox.command_timeout_s, artifacts_dir=o.artifacts / key,
                          test_command=o.cfg.project.test_command, base_sha=o.ws.base_sha)
        spent0 = o.budget.spent
        res = await o._agent(role, key, prompts.DEVELOPER_SYSTEM, o._dev_prompt(task, 1, None),
                             READ_TOOLS + WRITE_TOOLS + o._exec_tools(), o._finish_terminal(), ctx)
        out = {"entry": i, "role": role, "model": o.cfg.roles[role].model, "branch": branch, "path": str(path),
               "finished": res.ok, "summary": (res.value or {}).get("summary", "") if res.ok else (res.error or "")}
        sha = await asyncio.to_thread(o.ws.commit_all, path, f"Entry {i}\n\n{out['summary']}"[:4000]) if res.ok else None
        if sha:
            ev = await run_tests(o.sandbox, path, o.cfg.project.test_command, o.artifacts, key, o.cfg.sandbox.command_timeout_s)
            out.update(tests_ok=ev.ok, passed=ev.passed, failed=ev.failed + ev.errors, tests=ev.short(),
                       diff=git(path, "diff", o.ws.base_sha, "HEAD", "--stat").strip()[-1500:] + "\n" +
                       git(path, "diff", o.ws.base_sha, "HEAD").strip()[:9000])
        out["cost_usd"] = round(o.budget.spent - spent0, 4)
        o.store.upsert_task(o.run_id, key, state="SUCCEEDED" if sha else "FAILED", ended_at=time.time(),
                            summary=out["summary"][:2000], error=None if sha else out["summary"][:500])
        return out

    entries = [e for e in await asyncio.gather(*(entry(i + 1, r) for i, r in enumerate(roles)), return_exceptions=True)
               if isinstance(e, dict)]
    ready = [e for e in entries if e.get("diff")]
    winner, reason = None, ""
    if ready:
        best = max(ready, key=lambda e: (e["tests_ok"], e["passed"], -e["failed"]))
        top = [e for e in ready if (e["tests_ok"], e["passed"], -e["failed"]) == (best["tests_ok"], best["passed"], -best["failed"])]
        winner, reason = best, "the best test results"
        if len(top) > 1:
            winner, reason = await _judge(o, task, top) or (best, "tied on tests; the judge gave no usable answer")
    results = [{k: e.get(k) for k in ("entry", "role", "model", "finished", "tests", "cost_usd")} | {"winner": e is winner}
               for e in entries]
    o.store.kv_set("tournament:" + o.run_id, json.dumps({"entries": results, "reason": reason}))
    for e in entries:
        o.log("tournament", f"entry {e['entry']} ({e['model']}): {e.get('tests') or 'no result'}, ${e['cost_usd']:.2f}"
              + (" - WINNER" if e is winner else ""), data={k: e.get(k) for k in ("model", "tests", "cost_usd")})
    states = {task.id: TaskState.FAILED}
    if winner:
        mr = await asyncio.to_thread(o.ws.merge_into_integration, winner["branch"], f"Integrate tournament winner (entry {winner['entry']})")
        if mr.ok:
            states[task.id] = TaskState.SUCCEEDED
            o.store.upsert_task(o.run_id, task.id, state="INTEGRATED", summary=f"Tournament winner: entry {winner['entry']} "
                                f"({winner['model']}), chosen for {reason}. {winner['summary']}"[:2000], ended_at=time.time())
            o.log("tournament", f"winner: entry {winner['entry']} ({winner['model']}), {reason}")
    if states[task.id] != TaskState.SUCCEEDED:
        o.store.upsert_task(o.run_id, task.id, state="FAILED", error="no tournament entry produced a usable result", ended_at=time.time())
    for e in entries:
        await asyncio.to_thread(o.ws.remove_worktree, __import__("pathlib").Path(e["path"]))
    from .scheduler import ScheduleResult
    return ScheduleResult(states=states)


async def _judge(o, task, top: list[dict]):
    user = "\n\n".join([prompts.render_issue(o.issue.title, o.issue.body)] +
                       [f"## Entry {e['entry']}\nTests: {e['tests']}\nDeveloper's summary: {e['summary'][:1500]}\n```diff\n{e['diff']}\n```" for e in top] +
                       ['Answer with JSON only: {"winner": <entry number>, "reason": "..."}'])
    try:
        r = await o.llm.chat("reviewer", [{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": user}],
                             task_key="tournament-judge")
        m = re.search(r"\{.*\}", r.content or "", re.S)
        d = json.loads(m.group(0)) if m else {}
        pick = next((e for e in top if e["entry"] == int(d.get("winner"))), None)
        return (pick, "the judge: " + str(d.get("reason") or "")[:300]) if pick else None
    except Exception as e:  # noqa: BLE001 - fall back to the best test result
        o.log("tournament", f"the judge failed ({type(e).__name__}: {e}); using the best test result", level="warn")
        return None


# ========================================================================= army
ARMY_NOTE = """## Army mode
A large team of developers works at the same time. Split the work into MANY small tasks (aim for
10-30), each one short, touching as few files as possible, and owning its files: two tasks must not edit
the same file unless one depends on the other. Keep dependency chains short so most tasks can start at
once. Put shared foundations (types, interfaces, config) in a first task that the others depend on."""


def prepare_army(o) -> None:
    base = o.cfg.roles[o.cfg.developer_roles[0]]
    names = [f"army-{i + 1}" for i in range(ARMY_SIZE)]
    for n in names:
        o.cfg.roles[n] = dataclasses.replace(base, name=n)
    o.cfg.developer_roles = names
    o.cfg.limits.max_concurrent_agents = max(o.cfg.limits.max_concurrent_agents, ARMY_CONCURRENCY)
    o.cfg.limits.max_tasks = max(o.cfg.limits.max_tasks, 30)
    o.issue.body = o.issue.body.rstrip() + "\n\n" + ARMY_NOTE
    o.log("plan", f"army: {ARMY_SIZE} developers on {base.model}, up to {o.cfg.limits.max_concurrent_agents} at once "
                  "(busy-provider replies make agents wait and retry)")


# ================================================================= ralph squad
SQUAD_SYSTEM = prompts.SECURITY_PREAMBLE + """
You split a task between several developers who will each work ALONE in a loop, in parallel, on their
own part. Read the task and the repository, then divide the work into 2-4 parts that touch different
files as much as possible. For each part write a plan: a markdown checklist (`- [ ] ...`) of small
items, each finishable in one short pass, ending with an item that tests that part's acceptance criteria.
Name which files/folders each part owns. Submit with submit_parts."""


def _squad_terminal() -> TerminalTool:
    def check(args):
        parts = args.get("parts")
        if not isinstance(parts, list) or not 2 <= len(parts) <= 4:
            raise ValueError("parts must be a list of 2-4 parts")
        out = []
        for p in parts:
            name, plan = str(p.get("name") or "").strip(), str(p.get("plan") or "")
            if not name or "- [ ]" not in plan:
                raise ValueError("each part needs a name and a checklist plan with '- [ ]' items")
            out.append({"name": name[:60], "owns": [str(f)[:200] for f in (p.get("owns") or [])][:20], "plan": plan[:20000]})
        return out, None
    return _json_terminal("submit_parts", "Submit the parts and their plans.",
                          {"type": "object", "properties": {"parts": {"type": "array", "items": {
                              "type": "object", "properties": {"name": {"type": "string"}, "owns": {"type": "array", "items": {"type": "string"}},
                                                               "plan": {"type": "string"}}, "required": ["name", "plan"]}}},
                           "required": ["parts"]}, check)


async def ralph_squad(o, repo_summary: str) -> None:
    from .ralph import RalphLoop
    user = "\n\n".join([prompts.render_issue(o.issue.title, o.issue.body), prompts.render_repo_summary(repo_summary),
                        f"Split into at most {SQUAD_SIZE + 1} parts."])
    res = await o._agent("planner", "squad-plan", SQUAD_SYSTEM, user, o._plan_tools(), _squad_terminal(),
                         ToolContext(workspace=o.ws.repo, base_sha=o.ws.base_sha))
    if not res.ok:
        o.log("ralph", f"could not split the work ({res.error}); one Ralph loop does it all", level="warn")
        await RalphLoop(o).run(repo_summary)
        return
    parts = res.value
    loops = []
    for i, part in enumerate(parts, 1):
        loop = RalphLoop(o, member=f"m{i}")
        if not loop.plan().strip():
            others = "; ".join(f"{p['name']} ({', '.join(p['owns']) or '?'})" for p in parts if p is not part)
            (loop.state_dir / "PLAN.md").write_text(
                f"# Part {i}: {part['name']}\nYou own: {', '.join(part['owns']) or '(see items)'}\n"
                f"Other loops own (do not edit their files): {others}\n\n{part['plan']}\n", encoding="utf-8")
        loops.append(loop)
    o.log("ralph", f"Ralph squad: {len(loops)} loops in parallel: " + "; ".join(p["name"] for p in parts))
    await RalphLoop.run_squad(o, loops, repo_summary)
