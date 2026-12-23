"""Swarm topologies: peers, sub-agent hierarchies and networks (docs/TOPOLOGIES.md).

Unit tests cover the graph and mailbox rules; the offline runs drive the real orchestrator, git and
test runner with scripted models (no network, no paid calls)."""
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from swarmforge.agent.teamtools import TEAM_TOOLS
from swarmforge.agent.tools import ASYNC_IMPLS, SYNC_IMPLS, TOOL_SCHEMAS, ToolContext, ToolError
from swarmforge.config import ConfigError, parse_config
from swarmforge.db import Store
from swarmforge.orchestrator import Orchestrator
from swarmforge.topology import Team, TopologyError, build_edges, team_brief

from .conftest import ISSUE, FakeProvider, base_raw, tool_call


def T(id, role="developer_backend", deps=(), files=(), title=None):
    return NS(id=id, title=title or f"task {id}", role=role, depends_on=list(deps), expected_files=list(files))


TASKS = [T("T1", files=["app/models.py", "tests/test_models.py"]),
         T("T2", deps=["T1"], files=["app/api.py"]),
         T("T3", role="developer_frontend", files=["web/page.tsx"]),
         T("T4", role="developer_frontend", files=["app/models.py"])]


# ------------------------------------------------------------------ graphs
def test_orchestrated_and_hierarchy_start_without_links():
    assert build_edges("orchestrated", TASKS) == set()
    assert build_edges("hierarchy", TASKS) == set()


def test_peers_link_every_pair():
    edges = build_edges("peers", TASKS)
    assert len(edges) == 6 and frozenset(("T1", "T4")) in edges


def test_network_links_dependencies_and_shared_files():
    edges = build_edges("network", TASKS)
    assert edges == {frozenset(("T1", "T2")), frozenset(("T1", "T4"))}


def test_network_links_folders_and_role_pairs():
    folders = build_edges("network", TASKS, link_by=["folders"])
    assert frozenset(("T1", "T2")) in folders and frozenset(("T2", "T4")) in folders
    assert not any("T3" in e for e in folders)
    roles = build_edges("network", TASKS, link_by=["roles"], role_links=[["developer_backend", "developer_frontend"]])
    assert frozenset(("T1", "T3")) in roles and frozenset(("T1", "T2")) not in roles


# ------------------------------------------------------------------ mailboxes
def test_network_refuses_unlinked_messages_and_delivers_linked_ones():
    team = Team("network", TASKS)
    with pytest.raises(TopologyError, match="not linked to T3"):
        team.send("T1", "T3", "hello")
    assert "delivered" in team.send("T1", ["T2", "T4"], "models.Item gains a `tags` list")
    assert "T1" in team.unread_note("T2")
    assert team.unread_note("T2") == ""          # told once, not after every tool call
    assert "tags" in team.read_messages("T2") and team.read_messages("T2") == "No new messages."


def test_all_means_every_linked_teammate_and_limits_apply():
    team = Team("peers", TASKS[:3], max_messages=3, max_chars=20)
    out = team.send("T1", "all", "ping")
    assert out.count("delivered") == 2
    with pytest.raises(TopologyError, match="under 20"):
        team.send("T1", "T2", "x" * 21)
    with pytest.raises(TopologyError, match="message limit"):
        team.send("T1", "all", "again")


def test_orchestrated_has_no_messaging():
    team = Team("orchestrated", TASKS)
    with pytest.raises(TopologyError, match="messaging is off"):
        team.send("T1", "T2", "hi")


def test_messages_to_finished_teammates_return_their_hand_off():
    team = Team("peers", TASKS[:2])
    team.finished("T2", True, "added api.get_items")
    assert "already finished" in team.send("T1", "T2", "what did you add?")
    assert team.teammates("T1")[0]["summary"] == "added api.get_items"


def test_hierarchy_links_parent_and_child_only_and_enforces_limits():
    team = Team("hierarchy", TASKS[:2], max_depth=1, max_children=1, max_subagents=2)
    team.add_child("T1", "T1-s1", "parser", "developer_backend")
    assert team.linked("T1", "T1-s1") and not team.linked("T1", "T2")
    with pytest.raises(TopologyError, match="already started"):
        team.add_child("T1", "T1-s2", "more", "developer_backend")
    with pytest.raises(TopologyError, match="1 level"):
        team.add_child("T1-s1", "T1-s1-s1", "deeper", "developer_backend")
    team.add_child("T2", "T2-s1", "x", "developer_backend")
    with pytest.raises(TopologyError):
        team.add_child("T2", "T2-s2", "x", "developer_backend")
    assert team.teammates("T1-s1")[0]["relation"] == "your parent"


def test_team_tools_check_the_topology():
    ctx = ToolContext(workspace=Path("."))
    with pytest.raises(ToolError, match="team tools are off"):
        SYNC_IMPLS["send_message"](ctx, to="T2", text="hi")
    ctx.team, ctx.team_key = Team("peers", TASKS[:2]), "T1"
    assert "delivered" in SYNC_IMPLS["send_message"](ctx, to="T2", text="hi")
    assert set(TEAM_TOOLS) <= set(TOOL_SCHEMAS)


async def test_delegate_is_refused_outside_hierarchies():
    ctx = ToolContext(workspace=Path("."), team=Team("peers", TASKS[:2]), team_key="T1")
    with pytest.raises(ToolError, match="no sub-agents"):
        await ASYNC_IMPLS["delegate"](ctx, title="x", description="y")


def test_team_brief_names_the_right_commands():
    assert team_brief(Team("orchestrated", TASKS), "T1") == ""
    assert team_brief(None, "T1") == ""
    built_in = team_brief(Team("network", TASKS), "T1")
    assert "`send_message`" in built_in and "T2 (task T2)" in built_in and "T3" not in built_in
    pi = team_brief(Team("hierarchy", TASKS), "T1", pi=True)
    assert "`sf delegate" in pi and "`sf wait`" in pi


def test_sf_parses_team_commands():
    from importlib import resources
    ns: dict = {}
    exec(resources.files("swarmforge").joinpath("resources/sf.py").read_text(encoding="utf-8"), ns)
    parse = ns["parse"]
    assert parse(["msg", "T2,T3", "use", "ISO", "dates"]) == ("send_message", {"to": ["T2", "T3"], "text": "use ISO dates"})
    assert parse(["team"]) == ("list_teammates", {})
    assert parse(["delegate", "CSV writer", "--files", "a.py", "--", "write", "it"]) == (
        "delegate", {"title": "CSV writer", "description": "write it", "expected_files": ["a.py"]})
    assert parse(["wait", "T1-s1", "--timeout", "60"]) == ("wait_for_subagents", {"timeout_s": 60, "ids": ["T1-s1"]})


# ------------------------------------------------------------------ config
def test_config_defaults_to_planner_choice_and_validates(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k")
    raw = base_raw(tmp_path / "w")
    assert parse_config(raw).topology.shape == "auto"
    with pytest.raises(ConfigError, match="topology.shape"):
        parse_config({**raw, "topology": {"shape": "mesh"}})
    with pytest.raises(ConfigError, match="not developer_roles"):
        parse_config({**raw, "topology": {"shape": "network", "link_by": ["roles"], "role_links": [["planner", "x"]]}})
    cfg = parse_config({**raw, "topology": {"shape": "hierarchy", "max_children": 2}})
    from swarmforge.effective_config import effective_config, policy_summary
    assert effective_config(cfg)["topology"]["max_children"] == 2 and "topology=hierarchy" in policy_summary(cfg)


# ------------------------------------------------------------------ offline runs
def _n(body):
    return sum(1 for m in body["messages"] if m["role"] == "assistant")


def _tool_names(body):
    return {t["function"]["name"] for t in body.get("tools") or []}


def planner_for(tasks, topology=None, prompts=None):
    def planner(body):
        if "Librarian" in body["messages"][0]["content"] or "post-mortem" in body["messages"][0]["content"]:
            return {"content": "", "tool_calls": [tool_call("submit_notes", {"notes": []})]}
        if prompts is not None:
            prompts.append(body["messages"][1]["content"])
        plan = {"summary": "Add notes files.", "acceptance_criteria": [{"id": "AC1", "text": "notes exist"}],
                "tasks": tasks}
        if topology:
            plan["topology"] = topology
        return {"content": "", "tool_calls": [tool_call("submit_plan", plan)]}
    return planner


def fake_tester(body):
    return {"content": "", "tool_calls": [tool_call("submit_test_report", {"summary": "ok", "defects": [],
                                                                           "criteria_tests": []})]}


def reviewer(body):
    return {"content": "", "tool_calls": [tool_call("submit_review", {"verdict": "approve", "summary": "ok",
                                                                      "findings": []})]}


def plan_task(id, files, deps=()):
    return {"id": id, "title": f"Notes {id}", "description": f"write {files[0]}", "role": "developer_backend",
            "depends_on": list(deps), "acceptance_criteria": ["file exists"], "expected_files": files}


class Developer:
    """Scripted developer: `scripts[task_key]` is a list of (tool, args) steps ending in finish."""

    def __init__(self, scripts):
        self.scripts, self.tools_seen, self.outputs = scripts, {}, {}

    def __call__(self, body):
        m = re.search(r"## Your task (\S+?):", body["messages"][1]["content"])
        key = m.group(1) if m else "MERGE"
        self.tools_seen.setdefault(key, _tool_names(body))
        for msg in body["messages"]:
            if msg["role"] == "tool":
                self.outputs.setdefault(key, []).append(msg["content"])
        steps = self.scripts.get(key, []) + [("finish", {"summary": f"{key} done"})]
        n = len([x for x in body["messages"] if x["role"] == "assistant"])
        name, args = steps[min(n, len(steps) - 1)]
        return {"content": "", "tool_calls": [tool_call(name, args, f"{key}-{n}")]}


async def _run(cfg, sample_repo, tasks, dev, planner=None):
    store = Store(cfg.db_path)
    fake = FakeProvider({"qwen-fake": planner or planner_for(tasks), "deepseek-fake": dev, "kimi-fake": dev,
                         "minimax-fake": fake_tester, "glm-fake": reviewer})
    orch = Orchestrator(cfg, store, echo=None, llm_transport=fake.transport)
    run_id = await orch.execute(issue_file=str(ISSUE), repo=str(sample_repo))
    return store, run_id


def _files_on_branch(cfg, run):
    out = subprocess.run(["git", "ls-tree", "-r", "--name-only", run["integration_branch"]],
                         cwd=cfg.workdir / "runs" / run["id"] / "repo", capture_output=True, text=True, check=True)
    return set(out.stdout.split())


async def test_without_a_planner_choice_runs_are_orchestrated(cfg, sample_repo):
    dev = Developer({"T1": [("write_file", {"path": "notes/a.md", "content": "a\n"})]})
    asked = []
    tasks = [plan_task("T1", ["notes/a.md"])]
    store, run_id = await _run(cfg, sample_repo, tasks, dev, planner=planner_for(tasks, prompts=asked))
    assert store.get_run(run_id)["state"] == "COMPLETED"
    assert "Team topology (your choice)" in asked[0]           # auto: the planner is asked to choose
    assert not set(TEAM_TOOLS) & dev.tools_seen["T1"]
    topo = [e["message"] for e in store.events(run_id) if e["kind"] == "topology"]
    assert topo == ["team topology: orchestrated (the planner did not choose one)"]


async def test_the_planner_chooses_the_topology(cfg, sample_repo):
    dev = Developer({"T1": [("list_teammates", {}), ("write_file", {"path": "notes/a.md", "content": "a\n"})],
                     "T2": [("write_file", {"path": "notes/b.md", "content": "b\n"})]})
    tasks = [plan_task("T1", ["notes/a.md"]), plan_task("T2", ["notes/b.md"])]
    choice = {"shape": "peers", "reason": "both notes must use the same heading style"}
    store, run_id = await _run(cfg, sample_repo, tasks, dev, planner=planner_for(tasks, topology=choice))
    run = store.get_run(run_id)
    assert run["state"] == "COMPLETED", run["state_reason"]
    assert "send_message" in dev.tools_seen["T1"]
    assert any(e["message"] == "team topology: peers (chosen by the planner: both notes must use the same "
               "heading style)" for e in store.events(run_id))
    assert json.loads(run["plan_json"])["topology"] == "peers"


async def test_a_configured_shape_overrides_the_planner(cfg, sample_repo):
    cfg.topology.shape = "orchestrated"
    dev = Developer({"T1": [("write_file", {"path": "notes/a.md", "content": "a\n"})]})
    tasks = [plan_task("T1", ["notes/a.md"])]
    asked = []
    store, run_id = await _run(cfg, sample_repo, tasks, dev,
                               planner=planner_for(tasks, topology={"shape": "hierarchy"}, prompts=asked))
    assert store.get_run(run_id)["state"] == "COMPLETED"
    assert "Team topology (your choice)" not in asked[0]
    assert not set(TEAM_TOOLS) & dev.tools_seen["T1"]
    assert any("orchestrated (set in the configuration)" in e["message"] for e in store.events(run_id))


def test_plan_validation_accepts_only_known_topologies():
    from swarmforge.plan import PlanValidationError, validate_plan
    base = {"summary": "s", "acceptance_criteria": ["c"], "tasks": [plan_task("T1", ["a.py"])]}
    assert validate_plan({**base, "topology": {"shape": "network", "reason": "r"}}, ["developer_backend"], 8).topology == "network"
    assert validate_plan(base, ["developer_backend"], 8).topology is None
    with pytest.raises(PlanValidationError, match="topology.shape"):
        validate_plan({**base, "topology": {"shape": "mesh"}}, ["developer_backend"], 8)


async def test_peers_message_each_other(cfg, sample_repo):
    cfg.topology.shape = "peers"
    dev = Developer({
        "T1": [("send_message", {"to": "T2", "text": "I own notes/a.md"}),
               ("write_file", {"path": "notes/a.md", "content": "a\n"})],
        "T2": [("list_teammates", {}), ("write_file", {"path": "notes/b.md", "content": "b\n"})],
    })
    store, run_id = await _run(cfg, sample_repo, [plan_task("T1", ["notes/a.md"]), plan_task("T2", ["notes/b.md"])], dev)
    run = store.get_run(run_id)
    assert run["state"] == "COMPLETED", run["state_reason"]
    assert {"send_message", "read_messages", "list_teammates"} <= dev.tools_seen["T1"]
    assert "delegate" not in dev.tools_seen["T1"]
    msgs = [e for e in store.events(run_id) if e["kind"] == "message"]
    assert len(msgs) == 1 and json.loads(msgs[0]["data"])["to"] == "T2"
    assert any("delivered" in o for o in dev.outputs["T1"])


async def test_network_only_reaches_linked_teammates(cfg, sample_repo):
    cfg.topology.shape = "network"
    dev = Developer({
        "T1": [("send_message", {"to": "T3", "text": "hi"}), ("send_message", {"to": "T2", "text": "hi"}),
               ("write_file", {"path": "notes/a.md", "content": "a\n"})],
        "T2": [("write_file", {"path": "notes/b.md", "content": "b\n"})],
        "T3": [("write_file", {"path": "other/c.md", "content": "c\n"})],
    })
    tasks = [plan_task("T1", ["notes/a.md"]), plan_task("T2", ["notes/b.md"], deps=["T1"]), plan_task("T3", ["other/c.md"])]
    store, run_id = await _run(cfg, sample_repo, tasks, dev)
    assert store.get_run(run_id)["state"] == "COMPLETED"
    t1 = "\n".join(dev.outputs["T1"])
    assert "ERROR: you are not linked to T3" in t1 and "T2: delivered" in t1
    topo = next(e for e in store.events(run_id) if e["kind"] == "topology" and "links" in e["message"])
    assert "T1 <-> T2" in topo["message"]


async def test_hierarchy_subagent_work_is_merged_into_the_parent(cfg, sample_repo):
    cfg.topology.shape = "hierarchy"
    cfg.topology.max_depth = 1
    dev = Developer({
        "T1": [("write_file", {"path": "notes/a.md", "content": "parent\n"}),
               ("delegate", {"title": "Write b", "description": "create notes/b.md", "expected_files": ["notes/b.md"]}),
               ("wait_for_subagents", {"timeout_s": 120})],
        "T1-s1": [("send_message", {"to": "T1", "text": "starting b"}),
                  ("write_file", {"path": "notes/b.md", "content": "child\n"})],
    })
    store, run_id = await _run(cfg, sample_repo, [plan_task("T1", ["notes/a.md", "notes/b.md"])], dev)
    run = store.get_run(run_id)
    assert run["state"] == "COMPLETED", run["state_reason"]
    assert {"notes/a.md", "notes/b.md"} <= _files_on_branch(cfg, run)
    assert "delegate" not in dev.tools_seen["T1-s1"]          # max_depth 1: no grandchildren
    assert any("T1-s1: merged into your copy" in o for o in dev.outputs["T1"])
    child = {t["task_key"]: t for t in store.tasks(run_id)}["T1-s1"]
    assert child["kind"] == "subagent" and child["state"] == "INTEGRATED"


async def test_hierarchy_waits_for_unmerged_subagents_when_the_parent_finishes(cfg, sample_repo):
    cfg.topology.shape = "hierarchy"
    dev = Developer({
        "T1": [("delegate", {"title": "Write b", "description": "create notes/b.md"})],   # finishes at once
        "T1-s1": [("write_file", {"path": "notes/b.md", "content": "child\n"})],
    })
    store, run_id = await _run(cfg, sample_repo, [plan_task("T1", ["notes/b.md"])], dev)
    run = store.get_run(run_id)
    assert run["state"] == "COMPLETED", run["state_reason"]
    assert "notes/b.md" in _files_on_branch(cfg, run)
    assert any("waiting for 1 sub-agent" in e["message"] for e in store.events(run_id))


async def test_hierarchy_conflicting_subagent_work_is_reported_not_merged(cfg, sample_repo):
    cfg.topology.shape = "hierarchy"
    dev = Developer({
        "T1": [("write_file", {"path": "notes/a.md", "content": "parent\n"}),
               ("delegate", {"title": "Rewrite a", "description": "rewrite notes/a.md"}),
               ("write_file", {"path": "notes/a.md", "content": "parent again\n"}),
               ("wait_for_subagents", {})],
        "T1-s1": [("write_file", {"path": "notes/a.md", "content": "child\n"})],
    })
    store, run_id = await _run(cfg, sample_repo, [plan_task("T1", ["notes/a.md"])], dev)
    run = store.get_run(run_id)
    assert run["state"] == "COMPLETED", run["state_reason"]
    assert any("was NOT merged" in o for o in dev.outputs["T1"])
    repo = cfg.workdir / "runs" / run_id / "repo"
    shown = subprocess.run(["git", "show", f"{run['integration_branch']}:notes/a.md"], cwd=repo,
                           capture_output=True, text=True, check=True).stdout
    assert shown == "parent again\n"


def test_pi_agents_reach_team_tools_through_sf():
    from swarmforge.agent.pi_runtime import SF_TOOLS
    assert set(TEAM_TOOLS) <= set(SF_TOOLS)


def test_cli_run_accepts_a_topology(cfg, monkeypatch):
    from swarmforge import cli, orchestrator
    args = cli.build_parser().parse_args(["run", "--issue-file", "x.md", "--topology", "peers", "--yes"])
    seen = {}

    class Stop(Exception):
        pass

    class FakeOrchestrator:
        def __init__(self, c, *a, **kw):
            seen["shape"] = c.topology.shape
            raise Stop
    monkeypatch.setattr(orchestrator, "Orchestrator", FakeOrchestrator)
    with pytest.raises(Stop):
        cli.cmd_run(args, cfg)
    assert seen["shape"] == "peers"


async def test_cancel_children_stops_the_whole_subtree():
    import asyncio
    team = Team("hierarchy", TASKS[:1], max_depth=2)
    team.add_child("T1", "T1-s1", "a", "developer_backend")
    team.add_child("T1-s1", "T1-s1-s1", "b", "developer_backend")
    a = asyncio.create_task(asyncio.sleep(60))
    b = asyncio.create_task(asyncio.sleep(60))
    team.members["T1"].child_runs["T1-s1"] = a
    team.members["T1-s1"].child_runs["T1-s1-s1"] = b
    await team.cancel_children("T1")
    assert a.cancelled() and b.cancelled()
