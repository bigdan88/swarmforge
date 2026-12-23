"""Swarm topologies: who a coding agent may talk to while it works (see docs/TOPOLOGIES.md).

The orchestrator still owns every state transition, commit and merge. A topology only decides
which messages one agent can send another and, for hierarchies, which agents may hand part of
their task to a sub-agent. Everything here is deterministic code; models never change the graph.

Shapes:
* ``orchestrated``: no edges (the default and the behaviour before topologies existed).
* ``peers``: a complete graph over the cycle's planned tasks.
* ``hierarchy``: a tree. Planned tasks report to the orchestrator (the root) and may start
  sub-agents; messages only travel between a parent and its children.
* ``network``: an arbitrary graph whose edges come from the plan (dependencies, shared files or
  folders) and from configured role pairs.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Awaitable, Callable, Iterable

SHAPES = ("orchestrated", "peers", "hierarchy", "network")
ROOT = "orchestrator"


class TopologyError(Exception):
    """A request the topology refuses (unknown teammate, no link, limit reached)."""


# ------------------------------------------------------------------ graphs
def _norm(path: str) -> str:
    return str(path).replace("\\", "/").strip().lstrip("./")


def _folder(path: str) -> str:
    parent = PurePosixPath(_norm(path)).parent.as_posix()
    return "" if parent in (".", "") else parent


def build_edges(shape: str, tasks: Iterable[Any], *, link_by: Iterable[str] = ("dependencies", "files"),
                role_links: Iterable[Iterable[str]] = ()) -> set[frozenset[str]]:
    """Undirected message links between planned tasks for one cycle.

    ``tasks`` are plan Tasks (anything with id, role, depends_on and expected_files). Hierarchies
    start with no links between planned tasks: those report to the orchestrator, and parent/child
    links are added as sub-agents start."""
    tasks = list(tasks)
    ids = [t.id for t in tasks]
    edges: set[frozenset[str]] = set()
    if shape == "peers":
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                edges.add(frozenset((a, b)))
        return edges
    if shape != "network":
        return edges
    link_by = set(link_by)
    known = set(ids)
    if "dependencies" in link_by:
        for t in tasks:
            for d in t.depends_on or []:
                if d in known and d != t.id:
                    edges.add(frozenset((t.id, d)))
    for kind, key in (("files", _norm), ("folders", _folder)):
        if kind not in link_by:
            continue
        owners: dict[str, set[str]] = {}
        for t in tasks:
            for f in t.expected_files or []:
                k = key(f)
                if k or kind == "files":
                    owners.setdefault(k, set()).add(t.id)
        for group in owners.values():
            group = sorted(group)
            for i, a in enumerate(group):
                for b in group[i + 1:]:
                    edges.add(frozenset((a, b)))
    if "roles" in link_by:
        pairs = {frozenset(p) for p in role_links}
        for i, a in enumerate(tasks):
            for b in tasks[i + 1:]:
                if frozenset((a.role, b.role)) in pairs:
                    edges.add(frozenset((a.id, b.id)))
    return edges


# ------------------------------------------------------------------- team state
@dataclass
class Message:
    sender: str
    to: str
    text: str
    ts: float = field(default_factory=time.time)


@dataclass
class Member:
    key: str
    title: str
    role: str
    parent: str | None = None          # hierarchy: who started this agent (ROOT for planned tasks)
    depth: int = 0                     # 0 = planned task
    status: str = "waiting"           # waiting | working | finished | failed
    summary: str = ""
    inbox: list[Message] = field(default_factory=list)
    read: int = 0                      # messages already shown to the agent
    notified: int = 0                  # messages the agent has been told about
    sent: int = 0
    children: list[str] = field(default_factory=list)
    child_runs: dict[str, asyncio.Task] = field(default_factory=dict)
    merged: set[str] = field(default_factory=set)   # children whose work is in this agent's worktree


# spawn(parent_key, title, description, expected_files) -> child key; started in the background
SpawnFn = Callable[[str, str, str, list], Awaitable[str]]
# collect(parent_key, child_keys, timeout_s) -> report text for the parent
CollectFn = Callable[[str, list, float], Awaitable[str]]


class Team:
    """One cycle's coding agents, their links and their mailboxes."""

    def __init__(self, shape: str, tasks: Iterable[Any], *, link_by=("dependencies", "files"), role_links=(),
                 max_messages: int = 20, max_chars: int = 2000, max_depth: int = 2, max_children: int = 3,
                 max_subagents: int = 8, on_event: Callable[[str, str, dict], None] | None = None):
        if shape not in SHAPES:
            raise ValueError(f"unknown topology {shape!r}")
        tasks = list(tasks)
        self.shape = shape
        self.members: dict[str, Member] = {t.id: Member(t.id, t.title, t.role, parent=ROOT if shape == "hierarchy" else None)
                                           for t in tasks}
        self.edges = build_edges(shape, tasks, link_by=link_by, role_links=role_links)
        self.max_messages, self.max_chars = max_messages, max_chars
        self.max_depth, self.max_children, self.max_subagents = max_depth, max_children, max_subagents
        self.subagents = 0
        self.on_event = on_event
        self.spawn: SpawnFn | None = None
        self.collect: CollectFn | None = None

    # ---------------------------------------------------------------- shape facts
    @property
    def messaging(self) -> bool:
        return self.shape != "orchestrated"

    @property
    def delegation(self) -> bool:
        return self.shape == "hierarchy"

    def linked(self, a: str, b: str) -> bool:
        return frozenset((a, b)) in self.edges

    def neighbours(self, key: str) -> list[str]:
        return sorted(other for e in self.edges if key in e for other in e if other != key)

    def summary(self) -> dict:
        return {"shape": self.shape, "agents": sorted(self.members),
                "links": sorted(sorted(e) for e in self.edges)}

    def _emit(self, kind: str, msg: str, data: dict) -> None:
        if self.on_event:
            self.on_event(kind, msg, data)

    def member(self, key: str) -> Member:
        if key not in self.members:
            raise TopologyError(f"unknown teammate '{key}'")
        return self.members[key]

    # ---------------------------------------------------------------- lifecycle
    def started(self, key: str) -> None:
        self.member(key).status = "working"

    def finished(self, key: str, ok: bool, summary: str = "") -> None:
        m = self.member(key)
        m.status = "finished" if ok else "failed"
        m.summary = (summary or "").strip()

    def add_child(self, parent: str, key: str, title: str, role: str) -> Member:
        p = self.member(parent)
        if not self.delegation:
            raise TopologyError(f"the {self.shape} topology has no sub-agents")
        if p.depth + 1 > self.max_depth:
            raise TopologyError(f"sub-agents can only go {self.max_depth} level(s) deep; do this part yourself")
        if len(p.children) >= self.max_children:
            raise TopologyError(f"you already started {len(p.children)} sub-agent(s), the limit; do the rest yourself")
        if self.subagents >= self.max_subagents:
            raise TopologyError(f"the team already has {self.subagents} sub-agent(s), the limit; do this part yourself")
        child = Member(key, title, role, parent=parent, depth=p.depth + 1)
        self.members[key] = child
        p.children.append(key)
        self.edges.add(frozenset((parent, key)))
        self.subagents += 1
        self._emit("topology", f"{parent} started sub-agent {key}: {title}", {"parent": parent, "child": key})
        return child

    def outstanding(self, parent: str) -> list[str]:
        """Children whose work has not been merged into the parent yet."""
        p = self.member(parent)
        return [c for c in p.children if c not in p.merged]

    async def cancel_children(self, key: str) -> None:
        """Stop an agent's sub-agents (and theirs) when the agent itself failed."""
        runs = []
        todo = [key]
        while todo:
            m = self.members.get(todo.pop())
            if not m:
                continue
            todo.extend(m.children)
            runs += [t for t in m.child_runs.values() if not t.done()]
        for t in runs:
            t.cancel()
        if runs:
            await asyncio.gather(*runs, return_exceptions=True)

    async def close(self) -> None:
        """Cancel sub-agents still running when their cycle ends."""
        runs = [t for m in self.members.values() for t in m.child_runs.values() if not t.done()]
        for t in runs:
            t.cancel()
        if runs:
            await asyncio.gather(*runs, return_exceptions=True)

    # ---------------------------------------------------------------- messages
    def teammates(self, key: str) -> list[dict]:
        me = self.member(key)
        out = []
        for other in self.neighbours(key):
            m = self.members[other]
            relation = ("your parent" if other == me.parent else "your sub-agent" if m.parent == key
                        else "teammate")
            out.append({"id": other, "title": m.title, "role": m.role, "status": m.status, "relation": relation,
                        **({"summary": m.summary} if m.status in ("finished", "failed") and m.summary else {})})
        return out

    def send(self, sender: str, to: list[str] | str, text: str) -> str:
        if not self.messaging:
            raise TopologyError("messaging is off: this run uses the orchestrated topology")
        me = self.member(sender)
        text = (text or "").strip()
        if not text:
            raise TopologyError("text must not be empty")
        if len(text) > self.max_chars:
            raise TopologyError(f"message is {len(text)} characters; keep it under {self.max_chars}")
        targets = to if isinstance(to, list) else [to]
        targets = [str(t).strip() for t in targets if str(t).strip()]
        if targets in (["all"], ["*"]):
            targets = self.neighbours(sender)
        if not targets:
            raise TopologyError("no recipients; call list_teammates to see who you can reach")
        if me.sent + len(targets) > self.max_messages:
            raise TopologyError(f"message limit reached ({self.max_messages} per agent); finish your work instead")
        lines = []
        for t in dict.fromkeys(targets):
            if t == sender:
                raise TopologyError("you cannot message yourself")
            if t not in self.members:
                raise TopologyError(f"unknown teammate '{t}'; call list_teammates")
            if not self.linked(sender, t):
                raise TopologyError(f"you are not linked to {t} in the {self.shape} topology; "
                                    f"you can reach: {', '.join(self.neighbours(sender)) or 'nobody'}")
            other = self.members[t]
            other.inbox.append(Message(sender, t, text))
            me.sent += 1
            self._emit("message", f"{sender} -> {t}: {text[:200]}", {"from": sender, "to": t, "text": text})
            if other.status in ("finished", "failed"):
                lines.append(f"{t}: delivered, but {t} has already {other.status} and will not read it"
                             + (f". Its hand-off: {other.summary}" if other.summary else ""))
            elif other.status == "waiting":
                lines.append(f"{t}: delivered; {t} has not started yet and will see it when it does")
            else:
                lines.append(f"{t}: delivered")
        return "\n".join(lines)

    def read_messages(self, key: str) -> str:
        me = self.member(key)
        new = me.inbox[me.read:]
        me.read = len(me.inbox)
        if not new:
            return "No new messages."
        return "\n\n".join(f"From {m.sender}" + (f" ({self.members[m.sender].title})" if m.sender in self.members else "")
                           + f":\n{m.text}" for m in new)

    def unread_note(self, key: str) -> str:
        m = self.members.get(key)
        if not m or len(m.inbox) <= max(m.read, m.notified):
            return ""
        m.notified = len(m.inbox)
        n = len(m.inbox) - m.read
        senders = ", ".join(sorted({x.sender for x in m.inbox[m.read:]}))
        return f"\n\n[SwarmForge: {n} new message(s) from {senders}. Call read_messages to read them.]"


# ------------------------------------------------------------------- prompts
def team_brief(team: Team | None, key: str, *, pi: bool = False) -> str:
    """The section of a coding agent's prompt that explains its place in the topology."""
    if team is None or not team.messaging or key not in team.members:
        return ""
    me = team.members[key]
    call = (lambda tool, cli: f"`sf {cli}`") if pi else (lambda tool, cli: f"`{tool}`")
    lines = [f"## Your team ({team.shape} topology)"]
    reach = team.neighbours(key)
    if team.shape == "peers":
        lines.append("Every coding agent on this cycle can message every other one. Use it to agree on shared "
                     "interfaces, warn a teammate before you touch something they depend on, or answer their "
                     "questions. Keep messages short and specific; do not wait for replies you do not need.")
    elif team.shape == "network":
        lines.append("You can only message the teammates you are linked to (they share files or dependencies "
                     "with your task). Agree interfaces with them early; anyone else is reached through the "
                     "orchestrator's plan, not by message.")
    elif team.shape == "hierarchy":
        lines.append("You can hand clearly separable parts of your task to sub-agents. Each sub-agent works in its "
                     "own copy of your current code; when it finishes, its work is merged into your copy. "
                     f"Messages only travel between you and your parent or your sub-agents. Sub-agents can go "
                     f"{team.max_depth} level(s) deep, and you may start up to {team.max_children}.")
        if me.depth < team.max_depth:
            lines.append(f"- {call('delegate', 'delegate TITLE --files F... -- DESCRIPTION')}: start a sub-agent "
                         "with a precise brief (what to build, which files, which interface). It runs while you "
                         "keep working; do not edit the files you gave it.")
            lines.append(f"- {call('wait_for_subagents', 'wait')}: wait for your sub-agents, merge their work into "
                         "your copy and read their hand-offs. Unmerged sub-agents are waited for automatically "
                         "when you finish.")
        else:
            lines.append("You are at the deepest level, so you cannot start sub-agents yourself.")
        if me.parent and me.parent != ROOT:
            lines.append(f"Your parent is {me.parent}; message it if the brief is unclear or you find a problem "
                         "outside your part.")
    lines.append(f"- {call('list_teammates', 'team')}: who you can reach, what they work on and their status.")
    lines.append(f"- {call('send_message', 'msg TO TEXT')}: message one or more of them (TO = an id, or all).")
    lines.append(f"- {call('read_messages', 'inbox')}: read new messages. You are told when one arrives.")
    if reach:
        lines.append("You can reach: " + ", ".join(f"{r} ({team.members[r].title})" for r in reach) + ".")
    elif team.shape != "hierarchy":
        lines.append("Nobody is linked to your task this cycle, so you work alone.")
    waiting = len(me.inbox) - me.read
    if waiting:
        lines.append(f"You already have {waiting} message(s) waiting: read them first.")
    return "\n".join(lines)
