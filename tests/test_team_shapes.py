"""Team shapes end to end with a scripted team: every shape finishes a small task, and each one shows
its own mechanism (navigator check-ins, locked test-first tests, the architect's stubs, the red team,
the tournament's winner, the army's roles, the Ralph squad's parallel loops)."""
import json
import re
import subprocess
from pathlib import Path

import pytest

from swarmforge import shapes as teams
from swarmforge.db import Store
from swarmforge.orchestrator import Orchestrator

from .conftest import FakeProvider, tool_call

pytestmark = pytest.mark.slow

HELPER = '''from inventory.models import Item


def describe(item: Item) -> str:
    return f"{item.sku}: {item.name} x{item.quantity}"
'''
HELPER_TEST = '''from inventory.helpers import describe
from inventory.models import Item


def test_describe():
    assert describe(Item("AB-1", "Bolt", 3, 0.5)) == "AB-1: Bolt x3"
'''
ACCEPT = '''from inventory.helpers import describe
from inventory.models import Item


def test_ac1_describe():
    assert describe(Item("CD-2", "Nut", 7, 0.1)) == "CD-2: Nut x7"
'''
WEAKENED = "def test_ac1_describe():\n    assert True\n"
REDTEAM = '''from inventory.helpers import describe
from inventory.models import Item


def test_zero_quantity():
    assert describe(Item("EF-3", "Washer", 0, 0.0)) == "EF-3: Washer x0"
'''


def _n(body):
    return sum(1 for m in body["messages"] if m["role"] == "assistant")


def _tools(body):
    return {t["function"]["name"] for t in body.get("tools") or []}


def _step(script, n, prefix):
    name, args = script[min(n, len(script) - 1)]
    return {"content": "", "tool_calls": [tool_call(name, args, f"{prefix}{n}")]}


class Team:
    """One scripted model for every role; it answers by the job the prompt describes."""

    def __init__(self):
        self.seen: list[str] = []

    def __call__(self, body):
        system, user = body["messages"][0]["content"], next(m["content"] for m in body["messages"] if m["role"] == "user")
        tools, n = _tools(body), _n(body)
        if "submit_parts" in tools:
            self.seen.append("squad-planner")
            plan = lambda i: f"- [ ] Write part{i}.py with a test\n"
            return _step([("submit_parts", {"parts": [{"name": "Part one", "owns": ["inventory/part1.py"], "plan": plan(1)},
                                                      {"name": "Part two", "owns": ["inventory/part2.py"], "plan": plan(2)}]})], n, "s")
        if "submit_navigation" in tools:
            self.seen.append("navigator")
            verdict = "approve" if "FINISHED" in user else "continue"
            return _step([("submit_navigation", {"verdict": verdict, "notes": "keep going"})], n, "v")
        if "JUDGE" in system:
            self.seen.append("judge")
            entries = re.findall(r"## Entry (\d+)", user)
            return {"content": json.dumps({"winner": int(entries[-1]), "reason": "clearest"})}
        if "submit_plan" in tools:
            self.seen.append("planner")
            roles = re.search(r"Available developer roles: \[([^\]]*)\]", user).group(1).replace("'", "").split(", ")
            plan = {"summary": "Add describe().", "acceptance_criteria": [{"id": "AC1", "text": "describe() formats an item"}],
                    "tasks": [{"id": "T1", "title": "describe helper", "description": "inventory/helpers.py", "role": roles[0],
                               "depends_on": [], "acceptance_criteria": ["AC1"],
                               "expected_files": ["inventory/helpers.py", "tests/test_helpers.py"]}]}
            if "CORRECTIVE" in system:
                plan = {"summary": "fix", "acceptance_criteria": [], "tasks": [dict(plan["tasks"][0], id="F1")]}
            return _step([("submit_plan", plan)], n, "p")
        if "submit_test_report" in tools:
            self.seen.append("tester")
            return _step([("write_file", {"path": "tests/test_acceptance_describe.py", "content": ACCEPT}),
                          ("submit_test_report", {"summary": "ok", "defects": [], "criteria_tests": [
                              {"criterion_id": "AC1", "tests": ["tests/test_acceptance_describe.py::test_ac1_describe"]}]})], n, "t")
        if "submit_review" in tools:
            self.seen.append("reviewer")
            return _step([("submit_review", {"verdict": "approve", "summary": "fine", "findings": []})], n, "r")
        if "RED TEAM" in system:
            self.seen.append("breaker")
            return _step([("write_file", {"path": "tests/redteam/test_edges.py", "content": REDTEAM}),
                          ("finish", {"summary": "zero quantity works"})], n, "b")
        if "ARCHITECT" in system:
            self.seen.append("architect")
            return _step([("write_file", {"path": "ARCHITECTURE.md", "content": "# Architecture\n\nhelpers.py formats items.\n"}),
                          ("write_file", {"path": "inventory/helpers.py",
                                          "content": "def describe(item):\n    raise NotImplementedError\n"}),
                          ("finish", {"summary": "inventory/helpers.py: describe(item) -> str"})], n, "a")
        if "working ALONE, in a loop" in system:
            self.seen.append("ralph")
            if n == 0:
                return _step([("read_file", {"path": ".swarmforge/ralph/PLAN.md"})], 0, "q")
            plan = next(m["content"] for m in body["messages"] if m["role"] == "tool")
            part = re.search(r"# Part (\d)", plan).group(1)
            return _step([None, ("write_file", {"path": f"inventory/part{part}.py", "content": f"PART = {part}\n"}),
                          ("write_file", {"path": f"tests/test_part{part}.py",
                                          "content": f"from inventory.part{part} import PART\n\n\ndef test_part():\n    assert PART == {part}\n"}),
                          ("write_file", {"path": ".swarmforge/ralph/PLAN.md", "content": plan.replace("- [ ]", "- [x]")}),
                          ("finish", {"summary": f"part {part} done"})], n, "q")
        self.seen.append("developer")
        script = [("write_file", {"path": "inventory/helpers.py", "content": HELPER}),
                  ("write_file", {"path": "tests/test_helpers.py", "content": HELPER_TEST})]
        if "## Test-first" in user:  # a developer tries to water down the locked acceptance test
            script.append(("write_file", {"path": "tests/test_acceptance_describe.py", "content": WEAKENED}))
        return _step(script + [("finish", {"summary": "describe() added", "tests_run": "pytest"})], n, "d")


@pytest.fixture
def issue(tmp_path):
    p = tmp_path / "issue.md"
    p.write_text("# Describe items\n\nAdd `describe(item)` in inventory/helpers.py returning 'SKU: name xQTY', with tests.\n")
    return p


async def _run(cfg, repo, issue, shape):
    cfg.knowledge.enabled = False
    store = Store(cfg.db_path)
    team = Team()
    models = {r.model for r in cfg.roles.values()}
    fake = FakeProvider({m: team for m in models})
    orch = Orchestrator(cfg, store, mode=shape, echo=None, llm_transport=fake.transport)
    run_id = await orch.execute(issue_file=str(issue), repo=str(repo))
    run = store.get_run(run_id)
    files = subprocess.run(["git", "ls-tree", "-r", "--name-only", orch.ws.integration_branch], cwd=orch.ws.repo,
                           capture_output=True, text=True).stdout.split()
    return store, run, orch, team, files, fake


@pytest.mark.parametrize("shape", ["solo", "pair", "testfirst", "architect", "redteam", "tournament", "army", "ralph-squad"])
async def test_every_team_shape_finishes_a_task(cfg, sample_repo, issue, browser_slot, shape):
    with browser_slot():
        store, run, orch, team, files, fake = await _run(cfg, sample_repo, issue, shape)
    assert run["state"] == "COMPLETED", run["state_reason"]
    assert run["mode"] == shape
    events = " | ".join(e["message"] for e in store.events(run["id"]))
    tasks = {t["task_key"]: t for t in store.tasks(run["id"])}
    if shape == "solo":
        assert set(team.seen) == {"developer"} and "inventory/helpers.py" in files
        assert "no PR is created" not in (run["state_reason"] or "")
    if shape == "pair":
        assert team.seen.count("navigator") >= 1 and "navigator: approve" in events
    if shape == "testfirst":
        assert team.seen.index("tester") < team.seen.index("developer")
        assert "restored tests/test_acceptance_describe.py" in events
        body = subprocess.run(["git", "show", f"{orch.ws.integration_branch}:tests/test_acceptance_describe.py"],
                              cwd=orch.ws.repo, capture_output=True, text=True).stdout
        assert "CD-2: Nut x7" in body  # the weakened version never landed
    if shape == "architect":
        assert tasks["architect"]["state"] == "INTEGRATED" and "ARCHITECTURE.md" in files
        assert team.seen.index("architect") < team.seen.index("planner")
    if shape == "redteam":
        assert "breaker" in team.seen and "tests/redteam/test_edges.py" in files and "nothing broke" in events
    if shape == "tournament":
        result = json.loads(store.kv_get("tournament:" + run["id"]))
        assert len(result["entries"]) >= 3 and sum(e["winner"] for e in result["entries"]) == 1
        assert len({e["model"] for e in result["entries"]}) == len(result["entries"])  # different models
        assert "glm-fake" not in {e["model"] for e in result["entries"]}  # the judge's model never competes
    if shape == "army":
        assert tasks["T1"]["role"].startswith("army-") and "army: 12 developers" in events
    if shape == "ralph-squad":
        assert {"inventory/part1.py", "inventory/part2.py"} <= set(files)
        summary = json.loads(store.kv_get("ralph_summary:" + run["id"]))
        assert summary["kept"] == 2 and len(summary["loops"]) == 2
        assert not any(f.startswith(".swarmforge/") for f in files)


def test_red_team_defects_become_blocking_problems(cfg, sample_repo):
    """A breaker test that fails on the integrated code is reported as a problem to repair."""
    import asyncio

    from swarmforge.testing import TestEvidence

    class O:  # just enough orchestrator for red_team()
        pass
    from swarmforge.workspace import GitWorkspace
    ws = GitWorkspace(cfg.workdir / "rt", "rt", "swarmforge/")
    ws.prepare(str(sample_repo), None)
    o = O()
    o.ws, o.run_id, o.artifacts = ws, "rt", cfg.workdir / "rt" / "artifacts"
    o.cfg, o.sandbox = cfg, __import__("swarmforge.sandbox", fromlist=["make_sandbox"]).make_sandbox(cfg.sandbox, run_label="rt")
    o.store = Store(cfg.db_path)
    o.store.create_run("rt", mode="redteam", issue_url="x", run_dir="", budget_usd=1, max_runtime_s=60)
    o.plan = type("P", (), {"acceptance_criteria": []})()
    o.issue = type("I", (), {"title": "t", "body": "b"})()
    o._last_evidence = TestEvidence(label="c0", command="pytest", exit_code=0, timed_out=False, duration_s=1, passed=1, junit_found=True)
    o.log = lambda *a, **k: None
    o._tool_installer = lambda: None
    o._exec_tools = lambda: []
    o._test_hint = lambda: ""
    o._finish_terminal = lambda: None

    async def ensure(*a):
        return None
    o._ensure_deps = ensure

    async def agent(role, key, system, user, tools, terminal, ctx, **kw):
        (ctx.workspace / "tests" / "redteam").mkdir(parents=True, exist_ok=True)
        (ctx.workspace / "tests" / "redteam" / "test_break.py").write_text(
            "from inventory.models import Item, ValidationError\nimport pytest\n\n\n"
            "def test_negative_price_message():\n    with pytest.raises(ValidationError, match='price must be positive'):\n"
            "        Item('AB-1', 'Bolt', 1, -1)\n")
        from swarmforge.agent.runtime import AgentResult
        return AgentResult(status="completed", value={"summary": "negative prices give a confusing message"})
    o._agent = agent
    problems = asyncio.run(teams.red_team(o, 0))
    assert len(problems) == 1 and "test_negative_price_message" in problems[0]["summary"]
    assert "tests/redteam/test_break.py" in subprocess.run(["git", "ls-tree", "-r", "--name-only", ws.integration_branch],
                                                           cwd=ws.repo, capture_output=True, text=True).stdout


def test_the_interface_lists_the_same_shapes_as_the_backend():
    ts = (Path(__file__).resolve().parents[1] / "frontend" / "src" / "shapes.ts").read_text(encoding="utf-8")
    ids = re.findall(r"\{id:'([^']+)',label:'([^']+)'", ts)
    assert [i for i, _ in ids] == list(teams.SHAPES)
    assert {i: label for i, label in ids} == {k: s.label for k, s in teams.SHAPES.items()}
    projects = re.findall(r"\{id:'([^']+)'[^}]*projects:(true|false)", ts)
    assert [i for i, p in projects if p == "true"] == list(teams.PROJECT_SHAPES)


def test_every_shape_builds_on_a_core_workflow():
    assert {s.base for s in teams.SHAPES.values()} <= {"single", "reviewed", "swarm", "ralph", "auto"}
    with pytest.raises(ValueError):
        teams.base_mode("committee")
