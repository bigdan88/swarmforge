# Swarm topologies

A topology decides how the coding agents in a run talk to each other while they work. It does not
change who plans, tests or reviews, and it never lets a model commit, merge or publish: the
orchestrator still does all of that, as described in [ARCHITECTURE.md](ARCHITECTURE.md).

## Team shapes and topologies

A team shape (`--mode`, see the README) decides who works on a task: solo, pair, swarm, army and
so on. A topology decides how the coding agents of a shape talk while they work. They combine:
the planner chooses a topology for the shapes that have a planner (swarm, test-first, architect,
red team and army). Shapes without a planner (single, solo, reviewed, pair and tournament) run
orchestrated, so tournament entries stay independent. Ralph loops do not use topologies.

## Who chooses

By default the planner chooses. With `shape: auto` (the default) the planner is asked to pick
one of the four shapes for each run and give a one-sentence reason, as part of `submit_plan`.
The choice is fixed for the whole run, repair cycles included, and the run's events record it,
for example `team topology: peers (chosen by the planner: both tasks share the export format)`.
If the planner gives no choice, or the run has no planner (`--single` and `reviewed` runs), the
run is orchestrated.

Any other value is a manual override, and the planner is then not asked:

```yaml
topology:
  shape: auto                # auto (default: the planner chooses) | orchestrated | peers | hierarchy | network
```

or for one run: `swarmforge run ISSUE --topology peers`.

| Shape | Who an agent can message | Sub-agents | Good for |
|---|---|---|---|
| `orchestrated` | nobody; the orchestrator relays plans and merged code | no | the behaviour before topologies existed; cheapest and most predictable |
| `peers` | every other coding agent in the same cycle | no | a few tasks that share interfaces and need to agree on them |
| `hierarchy` | its parent and its own sub-agents | yes | one large task that splits naturally into parts |
| `network` | only the teammates it is linked to | no | larger plans where most tasks are independent but some pairs are tightly coupled |

## Peers

Every planned task in the cycle is linked to every other one. Agents get three tools:
`list_teammates` (ids, tasks, status and, once done, each teammate's hand-off), `send_message`
(to an id, a list of ids, or `all`) and `read_messages`. When a message arrives, the agent's next
tool result ends with a one-line notice, so nobody has to poll. A message to a teammate that has
not started yet waits in its inbox; a message to one that has finished returns that teammate's
hand-off instead.

## Sub-agent hierarchies

Planned tasks report to the orchestrator, which is the root of the tree. Each coding agent can
also call `delegate` with a title, a precise brief and the files involved. SwarmForge then:

1. commits the parent's work so far on its own branch,
2. creates a new worktree for the sub-agent from that commit, and
3. runs the sub-agent in the background while the parent keeps working.

`wait_for_subagents` waits for some or all sub-agents, merges each finished one into the parent's
worktree and returns their hand-offs. If a sub-agent's changes conflict with the parent's, the
merge is aborted, nothing is lost from the parent, and the parent is told which files clashed so
it can redo that part. Sub-agents that are still unmerged when the parent calls `finish` are
waited for and merged automatically before the parent's work is committed and integrated.

Messages in a hierarchy only travel between a parent and its children, so a sub-agent can ask its
parent about the brief and the parent can redirect it.

```yaml
topology:
  shape: hierarchy
  max_depth: 2              # levels of sub-agents below a planned task (1-4)
  max_children: 3           # sub-agents one agent may start
  max_subagents: 8          # sub-agents per repair cycle, across all planned tasks
  subagent_max_steps: null  # default: the role's own max_steps
```

Sub-agents use the parent's developer role and model, share the run's budget and time limits, and
appear as tasks of kind `subagent` (with events and transcripts) in the run's history. They run
in addition to `limits.max_concurrent_agents`, which still limits planned tasks; the three limits
above bound how many extra agents can exist.

## Networks

An arbitrary graph. Links between planned tasks come from the plan itself, so you never have to
name task ids in advance:

```yaml
topology:
  shape: network
  link_by: [dependencies, files]   # any of: dependencies, files, folders, roles
  role_links:                      # used with link_by: roles
    - [developer_backend, developer_frontend]
```

* `dependencies`: a task is linked to the tasks it depends on.
* `files`: tasks whose expected files overlap are linked.
* `folders`: tasks with expected files in the same folder are linked.
* `roles`: every task of one role is linked to every task of the other role in each pair.

The default is `[dependencies, files]`. A message to a teammate outside the agent's links is
refused with the list of teammates it can reach. The run's event log records the links at the
start of each cycle (`topology` events) and every message (`message` events).

## Limits that apply to every shape

```yaml
topology:
  max_messages_per_agent: 20
  max_message_chars: 2000
```

Messages are text between agents of the same run. They are untrusted data like any other agent
output and cannot change an agent's rules, tools or permissions.

## Pi developers

Developers on the Pi runtime reach the same tools through `sf`: `sf team`, `sf msg TO TEXT`,
`sf inbox`, `sf delegate TITLE --files F... -- DESCRIPTION` and `sf wait`. A wait returns after
at most 14 minutes so it stays under `sf`'s request timeout; call it again if sub-agents are still
working.

## Current limits

* A manual override is set in the configuration or per run with `--topology`; the dashboard's New
  task form and queue items do not offer one yet.
* Corrective plans in repair cycles keep the run's topology; the planner cannot switch it mid-run.
* Sub-agents are not drawn in the dashboard's Delegation tab yet; they show in Agents & timeline,
  Transcripts and Events.
* Conflict-resolution agents, the tester and the reviewer are not part of the team.
