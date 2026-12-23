"""Team tools: messages between coding agents and sub-agent delegation (see swarmforge/topology.py).

They are only offered when the run's topology turns them on, and each one checks the topology
again, so a model can never message an agent it is not linked to or start a sub-agent outside a
hierarchy."""
from __future__ import annotations

import json
from typing import Any

from ..topology import TopologyError

MESSAGE_TOOLS = ["list_teammates", "send_message", "read_messages"]
DELEGATE_TOOLS = ["delegate", "wait_for_subagents"]
TEAM_TOOLS = MESSAGE_TOOLS + DELEGATE_TOOLS
MAX_WAIT_S = 840   # under the `sf` command's 900 s request timeout


def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required}}}


def _team(ctx: Any):
    team = getattr(ctx, "team", None)
    key = getattr(ctx, "team_key", None)
    if team is None or not key or not team.messaging:
        from .tools import ToolError
        raise ToolError("team tools are off in this run (orchestrated topology)")
    return team, key


def _wrap(fn):
    from .tools import ToolError

    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except TopologyError as e:
            raise ToolError(str(e)) from e
    return inner


@_wrap
def list_teammates(ctx: Any) -> str:
    team, key = _team(ctx)
    mates = team.teammates(key)
    if not mates:
        return ("Nobody is linked to you yet." + (" You can start sub-agents with delegate." if team.delegation
                                                  and team.members[key].depth < team.max_depth else ""))
    return json.dumps(mates, indent=1)


@_wrap
def send_message(ctx: Any, to: Any, text: str) -> str:
    team, key = _team(ctx)
    if isinstance(to, str) and "," in to:
        to = [t.strip() for t in to.split(",")]
    return team.send(key, to, text)


@_wrap
def read_messages(ctx: Any) -> str:
    team, key = _team(ctx)
    return team.read_messages(key)


async def delegate(ctx: Any, title: str, description: str, expected_files: list | None = None) -> str:
    from .tools import ToolError
    team, key = _team(ctx)
    if not team.delegation or team.spawn is None:
        raise ToolError(f"the {team.shape} topology has no sub-agents; do this part yourself")
    if not str(title or "").strip() or not str(description or "").strip():
        raise ToolError("title and description must not be empty")
    files = [str(f) for f in (expected_files or []) if str(f).strip()]
    try:
        child = await team.spawn(key, str(title).strip(), str(description).strip(), files)
    except TopologyError as e:
        raise ToolError(str(e)) from e
    return (f"Started sub-agent {child} on: {title}. It works on a copy of your code as it is now. "
            "Keep working on other parts (not its files); call wait_for_subagents when you need its result.")


async def wait_for_subagents(ctx: Any, ids: list | None = None, timeout_s: int = 600) -> str:
    from .tools import ToolError
    team, key = _team(ctx)
    if not team.delegation or team.collect is None:
        raise ToolError(f"the {team.shape} topology has no sub-agents")
    pending = team.outstanding(key)
    want = [str(i) for i in ids] if ids else pending
    unknown = [i for i in want if i not in team.members[key].children]
    if unknown:
        raise ToolError(f"not your sub-agent(s): {', '.join(unknown)}")
    want = [i for i in want if i in pending]
    if not want:
        return "No sub-agents are waiting to be merged."
    try:
        t = max(1, min(int(timeout_s), MAX_WAIT_S))
    except (TypeError, ValueError):
        t = 600
    return await team.collect(key, want, float(t))


S = {"type": "string"}
TEAM_SCHEMAS = {
    "list_teammates": _fn("list_teammates", "List the agents you can message in this run's topology: their id, "
                          "task, role, status and (once done) their hand-off.", {}, []),
    "send_message": _fn("send_message", "Send a short message to linked teammates (an id, a list of ids, or "
                        "'all'). Use it to agree interfaces or warn about changes they depend on.",
                        {"to": {"anyOf": [S, {"type": "array", "items": S}]}, "text": S}, ["to", "text"]),
    "read_messages": _fn("read_messages", "Read messages teammates sent you since you last checked.", {}, []),
    "delegate": _fn("delegate", "Hierarchy topology only: start a sub-agent on a clearly separable part of your "
                    "task. It works on a copy of your current code and its work is merged into yours.",
                    {"title": S, "description": {"type": "string", "description": "Precise brief: what to build, "
                                                 "interfaces, files, tests."},
                     "expected_files": {"type": "array", "items": S}}, ["title", "description"]),
    "wait_for_subagents": _fn("wait_for_subagents", "Hierarchy topology only: wait for your sub-agents (all, or "
                              "the given ids), merge their work into your copy and return their hand-offs.",
                              {"ids": {"type": "array", "items": S}, "timeout_s": {"type": "integer"}}, []),
}
TEAM_SYNC = {"list_teammates": list_teammates, "send_message": send_message, "read_messages": read_messages}
TEAM_ASYNC = {"delegate": delegate, "wait_for_subagents": wait_for_subagents}
