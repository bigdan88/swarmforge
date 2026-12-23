"""YAML configuration loading and validation.

All settings live in one YAML file (see swarmforge.example.yaml). Secrets are never
stored in the YAML: providers reference an environment variable *name* instead.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

AGENT_ROLES = ("planner", "reviewer", "tester")  # plus any developer roles


class ConfigError(ValueError):
    pass


@dataclass
class ProviderConfig:
    name: str
    base_url: str
    api_key_env: str
    pricing_url: str | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)

    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env)


@dataclass
class RoleConfig:
    name: str
    provider: str
    model: str
    temperature: float = 0.2
    max_steps: int = 40
    timeout_s: int = 900
    max_output_tokens: int = 8192
    # thinking level for reasoning models: none | low | medium | high (unset = the config-wide default)
    reasoning_effort: str | None = None
    # agent harness for roles that edit code (developers, conflict resolution): builtin | pi
    runtime: str = "builtin"
    # Optional manual price override (USD per 1M tokens) used for estimates.
    price_in_per_mtok: float | None = None
    price_out_per_mtok: float | None = None
    extra_body: dict[str, Any] = field(default_factory=dict)
    # tried in order when the main model is busy/unavailable for longer than limits.busy_wait_s
    fallback_models: list[str] = field(default_factory=list)
    # stronger model used instead of `model` when a coding task is retried or runs in a repair cycle
    # (start cheap, pay for strength only when the cheap attempt was not enough); unset = never escalate
    escalation_model: str | None = None


@dataclass
class Limits:
    budget_usd: float = 20.0
    max_runtime_s: int = 21600     # 6 hours
    no_progress_s: int = 1800      # wall-clock window without new retained evidence
    repeat_action_limit: int = 6   # identical actions/results before bounded recovery
    max_recoveries: int = 1        # shared across retries, stalls and lost workers
    busy_wait_s: int = 900         # keep retrying a busy/rate-limited model this long before falling back
    max_concurrent_agents: int = 2
    one_run_per_repo: bool = True     # false = runs on the same repository never wait for each other
    # several runs on one repository: "coordinate" (a manager checks the tasks are different enough,
    # each run works on its own branch and is updated with the latest base before its PR),
    # "serial" (one run per repository at a time) or "parallel" (no checks)
    same_repo: str = "coordinate"
    max_parallel_queues: int = 3      # queues ("piles") the worker runs side by side
    max_repair_cycles: int = 3
    tester_every_cycle: bool = False   # repair cycles re-run the tests but skip the tester agent
    max_tasks: int = 8
    max_conflict_resolutions: int = 3
    task_retries: int = 1          # extra attempts for a coding task whose agent failed
    max_planning_attempts: int = 2
    # --- speed options (all off by default; measure with `swarmforge bench-suite` before relying on them)
    direct_repairs: bool = False      # a small repair cycle goes straight to a developer: no planner call
    direct_repair_max_problems: int = 3
    parallel_review: bool = False     # the reviewer reads the diff while the final test suite runs
    tester_with_developers: bool = False   # experimental: acceptance tests are written while developers code


TOPOLOGY_SHAPES = ("auto", "orchestrated", "peers", "hierarchy", "network")
NETWORK_LINKS = ("dependencies", "files", "folders", "roles")


@dataclass
class TopologyConfig:
    """How coding agents talk to each other while they work (see docs/TOPOLOGIES.md).

    auto (default): the planner picks one of the four shapes below for each run, with a reason; if it
    gives none (or the run has no planner) the run is orchestrated. Any other value overrides the planner.
    orchestrated: the behaviour before topologies; agents never message each other, the orchestrator relays plans
    and merged code. peers: every coding agent of a cycle can message every other one. hierarchy:
    an agent can hand parts of its task to sub-agents, which can do the same, and messages only go
    between a parent and its children. network: agents can only message the teammates they are
    linked to (by dependencies, shared files or folders, or role pairs)."""
    shape: str = "auto"
    max_messages_per_agent: int = 20   # messages one agent may send
    max_message_chars: int = 2000
    # hierarchy
    max_depth: int = 2                 # levels of sub-agents below a planned task
    max_children: int = 3              # sub-agents one agent may start
    max_subagents: int = 8             # sub-agents in one repair cycle, across every planned task
    subagent_max_steps: int | None = None   # default: the role's own max_steps
    # network
    link_by: list = field(default_factory=lambda: ["dependencies", "files"])
    role_links: list = field(default_factory=list)   # [[role_a, role_b], ...] with link_by: roles


@dataclass
class SandboxConfig:
    mode: str = "docker"  # docker | local
    image: str = "swarmforge-sandbox:latest"
    base_image: str = "python:3.12-slim"
    network: str = "none"
    memory: str = "2g"
    cpus: str = "2"
    pids_limit: int = 256
    command_timeout_s: int = 300
    docker_binary: str = "docker"
    dependency_install: bool = True   # install the project's declared packages (network only for that step)
    install_network: str = "bridge"
    research: bool = True             # agents get web_search/fetch_url (run on the host, public sites only)
    install_timeout_s: int = 900
    reuse_container: bool = True      # agents' run_command execs into one long-lived container per agent
    dev_tools: bool = True            # processes, headless browser and check_code for developers/tester


@dataclass
class PiConfig:
    """Pi (pi.dev) as the harness for roles with `runtime: pi`."""
    command: str = "pi"                 # inside the sandbox image; on the host in local mode
    network: str = "bridge"             # the Pi container must reach SwarmForge's model relay on the host
    relay_host: str | None = None       # relay bind address (default: 127.0.0.1; 0.0.0.0 on Linux+Docker)
    extra_args: list = field(default_factory=list)


@dataclass
class WatchConfig:
    """`swarmforge watch`: turn labelled GitHub issues into queued runs."""
    repos: list = field(default_factory=list)   # e.g. ["bigdan88/swarmforge"]
    label: str = "swarmforge"                   # add this label to an issue to hand it to the swarm
    interval_s: int = 120
    approval: str = "dashboard"                 # dashboard (ask before pushing) | yes (push the draft PR)
    budget_usd: float | None = None
    max_cycles: int | None = None
    comment: bool = True                        # comment on the issue when queued / finished
    queue: str = "github"                       # which queue ("pile") labelled issues go to


@dataclass
class ProjectsConfig:
    horizon: int = 3
    max_task_failures: int = 2
    escalate_budget_factor: float = 2.0
    escalate_failures: int = 3
    max_lead_actions: int = 3          # persisted cap per progress/reply epoch, including rejected calls
    lead_timeout_s: int = 300         # each short decision call; inspection is separately bounded
    lead_budget_usd: float = 0.5      # all decision calls in one epoch, also capped by project/milestone
    investigation_timeout_s: int = 900
    default_repo_owner: str = ""
    default_budget_usd: float = 30.0  # proposed at kickoff; spending still needs launch approval
    min_build_budget_usd: float = 0.0  # optional floor for newly planned build tasks; project caps still apply
    autonomous: bool = False  # owner-selected unattended operation within the approved project cap
    auto_recovery_rounds: int = 2  # persisted recovery cap per problem between real progress/owner replies
    auto_retry_delay_s: float = 15.0
    supervisor_rounds_per_day: int = 8  # unattended re-plans after any non-owner stop, with growing back-off; 0 = off

    def __post_init__(self):
        import re
        if not isinstance(self.default_repo_owner, str) or (self.default_repo_owner and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", self.default_repo_owner)):
            raise ConfigError("projects.default_repo_owner must be a GitHub account or organization name")
        if type(self.default_budget_usd) not in (int, float) or not .5 <= self.default_budget_usd <= 10000:
            raise ConfigError("projects.default_budget_usd must be between 0.50 and 10000")
        if not 1 <= self.horizon <= 3 or self.max_task_failures < 1 or self.escalate_failures < 2 or self.escalate_budget_factor < 1:
            raise ConfigError("projects: invalid horizon, failure thresholds or budget factor")
        import math
        if type(self.autonomous) is not bool or type(self.auto_recovery_rounds) is not int or not 0 <= self.auto_recovery_rounds <= 3:
            raise ConfigError("projects.autonomous must be boolean and auto_recovery_rounds between 0 and 3")
        if type(self.auto_retry_delay_s) not in (int, float) or not math.isfinite(self.auto_retry_delay_s) or not 0 <= self.auto_retry_delay_s <= 300:
            raise ConfigError("projects.auto_retry_delay_s must be between 0 and 300")
        if type(self.supervisor_rounds_per_day) is not int or not 0 <= self.supervisor_rounds_per_day <= 24:
            raise ConfigError("projects.supervisor_rounds_per_day must be between 0 and 24")
        if type(self.min_build_budget_usd) not in (int, float) or not math.isfinite(self.min_build_budget_usd) or not 0 <= self.min_build_budget_usd <= 500:
            raise ConfigError("projects.min_build_budget_usd must be between 0 and 500")
        if type(self.max_lead_actions) is not int or not 1 <= self.max_lead_actions <= 6:
            raise ConfigError("projects.max_lead_actions must be between 1 and 6")
        if not all(math.isfinite(v) and v > 0 for v in (self.lead_timeout_s, self.lead_budget_usd, self.investigation_timeout_s)):
            raise ConfigError("Project lead and investigation allowances must be finite and positive")


@dataclass
class ProjectConfig:
    test_command: str = "python -m pytest -q"
    agent_test_command: str | None = None  # quicker suite agents run while working (optional)
    # extra environment for the AGENTS' sandbox only (not the orchestrator's evidence runs), e.g.
    # PYTEST_ADDOPTS: "-m 'not slow'" so every pytest an agent starts skips the slow tests
    agent_env: dict = field(default_factory=dict)
    reuse_baseline: bool = True   # skip the baseline test run when the same commit passed it before
    setup_command: str | None = None


@dataclass
class GitHubConfig:
    token_env: str = "GITHUB_TOKEN"
    branch_prefix: str = "swarmforge/"
    require_push_approval: bool = True
    create_pr: bool = True
    api_url: str = "https://api.github.com"
    # Set at runtime (never from YAML) when this configuration belongs to one signed-in account:
    # GitHub calls then use that account's own token and never the shared GITHUB_TOKEN.
    account_id: str | None = field(default=None, repr=False)


@dataclass
class AuthConfig:
    """Accounts for the web app: people sign in with GitHub and each gets a separate workspace.

    Off by default (one local user, as before). See docs/ACCOUNTS.md for the GitHub App settings."""
    enabled: bool = False
    public_url: str = ""                       # https://swarmforge.example.com, as people open it
    github_client_id: str = ""                 # the GitHub App's (or OAuth App's) client ID
    github_client_secret_env: str = "SWARMFORGE_GITHUB_CLIENT_SECRET"
    github_app_slug: str = ""                  # optional: links "install on your repositories"
    github_scopes: str = ""                    # GitHub App: leave empty. OAuth App: "repo read:user"
    github_url: str = "https://github.com"
    owner: str = ""                            # GitHub login that keeps today's workspace and edits settings
    allowed_logins: list[str] = field(default_factory=list)
    allow_any_github_user: bool = False        # anyone with a GitHub account may sign up (not recommended)
    secret_key_env: str = "SWARMFORGE_SECRET_KEY"   # encrypts stored GitHub tokens
    session_days: int = 14
    allow_local_sandbox: bool = False          # local sandboxes run agents on the host itself

    def __post_init__(self):
        if not isinstance(self.allowed_logins, list) or not all(isinstance(x, str) for x in self.allowed_logins):
            raise ConfigError("auth.allowed_logins must be a list of GitHub logins")
        for name in ("enabled", "allow_any_github_user", "allow_local_sandbox"):
            if not isinstance(getattr(self, name), bool):
                raise ConfigError(f"auth.{name} must be true or false")
        if not isinstance(self.session_days, int) or not 1 <= self.session_days <= 90:
            raise ConfigError("auth.session_days must be between 1 and 90")


@dataclass
class AutoMergeConfig:
    """Merge the swarm's pull requests without waiting for you (off by default).

    Small, clean changes merge straight away. Larger ones, ones with unresolved [major] findings and
    ones touching the repository's protected_paths go to a judge model (protected files need a LOW risk
    verdict). A conflict is resolved by merging the latest base in and re-testing. A PR that is still
    held gets one automatic fix-up task that continues its code and replaces it; only then does it
    wait for you. Nothing restarts: you still pick when to Update & restart."""
    enabled: bool = False
    repos: list[str] = field(default_factory=list)   # owner/name; empty = every repository
    max_lines: int = 400          # added + deleted lines that merge without asking the judge
    judge_role: str = "reviewer"  # model that decides on larger changes
    judge_max_lines: int = 3000   # bigger than this always waits for you
    method: str = "squash"        # squash | merge | rebase
    protected: str = "judge"      # PRs touching protected_paths: "judge" (needs a LOW-risk verdict) | "hold"
    major_findings: str = "judge" # PRs with unresolved [major] findings: "judge" (judge sees them) | "hold"
    auto_fix: bool = True         # a held PR gets one automatic fix-up task that replaces it
    fix_attempts: int = 1         # fix-up rounds before a PR really waits for you


@dataclass
class ReviewConfig:
    independent_agents: bool = True
    blocking_severities: list[str] = field(default_factory=lambda: ["critical", "major"])
    allow_same_model_review: bool = False
    require_junit: bool = False  # compatibility opt-out for non-JUnit projects
    require_verified_criteria: bool = False


@dataclass
class KnowledgeConfig:
    enabled: bool = True
    vault: str = "knowledge"           # folder of Markdown notes; relative to the config file
    librarian_role: str = "librarian"  # role that distills notes after a run (falls back to planner)
    max_notes_in_prompt: int = 6
    max_notes_per_run: int = 6

    resolved_vault: Path | None = None


@dataclass
class SelfHealConfig:
    enabled: bool = True
    max_attempts: int = 4              # automatic retries after a failure (0 = never retry); the shared
                                       # task allowance still bounds money and time across all of them
    time_factor: float = 1.5           # legacy role-session effort; cannot expand task allowance
    budget_factor: float = 1.5         # legacy config compatibility; cannot expand task allowance
    extra_repair_cycles: int = 1       # ... and repair cycles ...
    steps_factor: float = 1.5          # ... and agent steps per session
    max_total_budget_usd: float = 0.0  # optional LOWER cap across retries; 0 = original task budget
    max_total_runtime_s: int = 0     # cap on wall-clock for a run plus all its retries; 0 = 3x the first run's limits.max_runtime_s
    diagnose: bool = True              # ask a model why a run failed (cheap, ~1 call)
    diagnosis_role: str = "planner"
    diagnosis_budget_usd: float = 0.5


@dataclass
class ApprovalConfig:
    timeout_s: int = 3600              # how long a dashboard approval request waits before declining


@dataclass
class ChatConfig:
    """Chatbot per-conversation context window."""
    context_max_messages: int = 12
    context_max_tokens: int = 4000
    tools_enabled: bool = True
    max_tool_rounds: int = 5


@dataclass
class ChatbotConfig:
    """Optional tool allowlist plus a separate opt-in for local shell/file tools."""
    enable_shell: bool = False
    tools: list[str] | None = None

    def __post_init__(self):
        if not isinstance(self.enable_shell, bool):
            raise ConfigError("chatbot.enable_shell must be a boolean")
        if self.tools is not None and (not isinstance(self.tools, list) or
                                       not all(isinstance(name, str) for name in self.tools)):
            raise ConfigError("chatbot.tools must be a list of names or null")


@dataclass
class Config:
    providers: dict[str, ProviderConfig]
    roles: dict[str, RoleConfig]
    developer_roles: list[str]
    limits: Limits = field(default_factory=Limits)
    chat: ChatConfig = field(default_factory=ChatConfig)
    chatbot: ChatbotConfig = field(default_factory=ChatbotConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    project: ProjectConfig = field(default_factory=ProjectConfig)
    projects: ProjectsConfig = field(default_factory=ProjectsConfig)
    github: GitHubConfig = field(default_factory=GitHubConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)
    knowledge: KnowledgeConfig = field(default_factory=KnowledgeConfig)
    approval: ApprovalConfig = field(default_factory=ApprovalConfig)
    self_heal: SelfHealConfig = field(default_factory=SelfHealConfig)
    watch: WatchConfig = field(default_factory=WatchConfig)
    auto_merge: AutoMergeConfig = field(default_factory=AutoMergeConfig)
    pi: PiConfig = field(default_factory=PiConfig)
    topology: TopologyConfig = field(default_factory=TopologyConfig)
    auth: AuthConfig = field(default_factory=AuthConfig)
    reasoning_effort: str | None = None          # default thinking level for every role (none|low|medium|high)
    vision_models: list[str] = field(default_factory=list)  # models that accept image blocks (exact or substring match)
    visual_role: str = "designer"                # role that reviews screenshots of UI changes (skipped if absent)
    team: str | None = None                      # named model team applied on top of roles (see teams.py)
    active_variant: str | None = None            # variant id from `swarmforge variants` applied to every run
    prompt_addenda: dict = field(default_factory=dict)   # filled from the active variant (role group -> text)
    variant_applied: bool = False                # runtime flag: the variant overlay is already applied
    workdir: Path = field(default_factory=lambda: Path("~/.swarmforge").expanduser())
    source_path: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.workdir / "swarmforge.db"

    @property
    def librarian_role(self) -> str:
        r = self.knowledge.librarian_role
        return r if r in self.roles else "planner"

    @property
    def vault_path(self) -> Path:
        return self.knowledge.resolved_vault or (Path.cwd() / self.knowledge.vault)

    def role(self, name: str) -> RoleConfig:
        if name not in self.roles:
            raise ConfigError(f"role '{name}' is not configured")
        return self.roles[name]

    def provider_for(self, role: str) -> ProviderConfig:
        return self.providers[self.role(role).provider]


def _build(dc, data: dict | None, ctx: str):
    data = dict(data or {})
    known = {f for f in dc.__dataclass_fields__}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"{ctx}: unknown keys {sorted(unknown)}")
    try:
        return dc(**data)
    except TypeError as e:  # pragma: no cover - defensive
        raise ConfigError(f"{ctx}: {e}") from e


def parse_config(raw: dict, source_path: Path | None = None) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")
    if raw.get("team_profile"):
        from .team_profile import apply_team_profile
        raw = apply_team_profile(raw, source_path)
    providers = {}
    for name, p in (raw.get("providers") or {}).items():
        providers[name] = _build(ProviderConfig, {"name": name, **(p or {})}, f"providers.{name}")
    if not providers:
        raise ConfigError("at least one provider is required")
    if "account_id" in (raw.get("github") or {}):
        raise ConfigError("github.account_id is set by sign-in, not in configuration")

    roles = {}
    for name, r in (raw.get("roles") or {}).items():
        roles[name] = _build(RoleConfig, {"name": name, **(r or {})}, f"roles.{name}")
        if roles[name].provider not in providers:
            raise ConfigError(f"roles.{name}: unknown provider '{roles[name].provider}'")

    dev_roles = list(raw.get("developer_roles") or [])
    if not dev_roles:
        raise ConfigError("developer_roles must list at least one role")
    for r in ["planner", "reviewer", "tester", *dev_roles]:
        if r not in roles:
            raise ConfigError(f"role '{r}' must be configured under roles:")

    workdir = Path(os.path.expandvars(str(raw.get("workdir", "~/.swarmforge")))).expanduser()
    if not workdir.is_absolute() and source_path is not None:
        workdir = (source_path.parent / workdir).resolve()

    cfg = Config(
        providers=providers,
        roles=roles,
        developer_roles=dev_roles,
        limits=_build(Limits, raw.get("limits"), "limits"),
        chat=_build(ChatConfig, raw.get("chat"), "chat"),
        chatbot=_build(ChatbotConfig, raw.get("chatbot"), "chatbot"),
        sandbox=_build(SandboxConfig, raw.get("sandbox"), "sandbox"),
        project=_build(ProjectConfig, raw.get("project"), "project"),
        projects=_build(ProjectsConfig, raw.get("projects"), "projects"),
        github=_build(GitHubConfig, raw.get("github"), "github"),
        review=_build(ReviewConfig, raw.get("review"), "review"),
        knowledge=_build(KnowledgeConfig, raw.get("knowledge"), "knowledge"),
        approval=_build(ApprovalConfig, raw.get("approval"), "approval"),
        self_heal=_build(SelfHealConfig, raw.get("self_heal"), "self_heal"),
        watch=_build(WatchConfig, raw.get("watch"), "watch"),
        auto_merge=_build(AutoMergeConfig, raw.get("auto_merge"), "auto_merge"),
        pi=_build(PiConfig, raw.get("pi"), "pi"),
        topology=_build(TopologyConfig, raw.get("topology"), "topology"),
        auth=_build(AuthConfig, raw.get("auth"), "auth"),
        active_variant=(str(raw["active_variant"]) if raw.get("active_variant") else None),
        reasoning_effort=(str(raw["reasoning_effort"]) if raw.get("reasoning_effort") else None),
        vision_models=[str(m) for m in (raw.get("vision_models") or [])],
        visual_role=str(raw.get("visual_role") or "designer"),
        workdir=workdir,
        source_path=source_path,
    )
    vault = Path(os.path.expandvars(cfg.knowledge.vault)).expanduser()
    if not vault.is_absolute():
        vault = ((source_path.parent if source_path else Path.cwd()) / vault).resolve()
    cfg.knowledge.resolved_vault = vault
    validate_config(cfg)
    if raw.get("team"):
        from .teams import apply_team
        cfg = apply_team(cfg, str(raw["team"]))
    return cfg


EFFORTS = ("none", "low", "medium", "high")


def validate_auth(cfg: Config) -> None:
    a = cfg.auth
    if not a.enabled:
        return
    if not a.public_url.startswith(("https://", "http://localhost", "http://127.0.0.1")):
        raise ConfigError("auth.public_url must be the https:// address people open (http only for localhost)")
    from .webapp.hosts import public_origin
    try:
        public_origin(a.public_url)
    except ValueError as e:
        raise ConfigError(f"auth.public_url: {e}") from None
    if not a.github_client_id:
        raise ConfigError("auth.github_client_id is required when auth is enabled (see docs/ACCOUNTS.md)")
    if not a.allowed_logins and not a.allow_any_github_user:
        raise ConfigError("auth.allowed_logins must list who may sign in (or set auth.allow_any_github_user)")
    if cfg.sandbox.mode != "docker" and not a.allow_local_sandbox:
        raise ConfigError("Accounts need sandbox.mode: docker, so one person's agents cannot touch the host "
                          "(set auth.allow_local_sandbox: true only for a single trusted tester)")


def validate_config(cfg: Config) -> None:
    for name in ("require_junit", "require_verified_criteria", "independent_agents"):
        if not isinstance(getattr(cfg.review, name), bool):
            raise ConfigError(f"review.{name} must be true or false")
    for where, eff in [("reasoning_effort", cfg.reasoning_effort),
                       *[(f"roles.{n}.reasoning_effort", r.reasoning_effort) for n, r in cfg.roles.items()]]:
        if eff is not None and eff not in EFFORTS:
            raise ConfigError(f"{where} must be one of {', '.join(EFFORTS)}")
    for n, r in cfg.roles.items():
        if r.runtime not in ("builtin", "pi"):
            raise ConfigError(f"roles.{n}.runtime must be 'builtin' or 'pi'")
    if cfg.limits.same_repo not in ("coordinate", "serial", "parallel"):
        raise ConfigError("limits.same_repo must be coordinate, serial or parallel")
    validate_topology(cfg)
    validate_auth(cfg)
    if cfg.pi.network not in ("bridge", "none"):
        raise ConfigError("pi.network must be 'bridge' (needed to reach the model relay) or 'none'")
    lim = cfg.limits
    if lim.budget_usd <= 0:
        raise ConfigError("limits.budget_usd must be > 0")
    import math
    if not all(math.isfinite(x) and x > 0 for x in (lim.budget_usd, lim.max_runtime_s, lim.no_progress_s)):
        raise ConfigError("task budget, runtime and no_progress_s must be finite and > 0")
    if lim.repeat_action_limit < 2 or not 0 <= lim.max_recoveries <= 5:
        raise ConfigError("repeat_action_limit must be >= 2 and max_recoveries between 0 and 5")
    if lim.max_concurrent_agents < 1:
        raise ConfigError("limits.max_concurrent_agents must be >= 1")
    if not 0 <= lim.max_repair_cycles <= 10:
        raise ConfigError("limits.max_repair_cycles must be between 0 and 10")
    if not 1 <= cfg.chat.context_max_messages <= 200:
        raise ConfigError("chat.context_max_messages must be between 1 and 200")
    if not 256 <= cfg.chat.context_max_tokens <= 200000:
        raise ConfigError("chat.context_max_tokens must be between 256 and 200000")
    if cfg.chat.max_tool_rounds < 1:
        raise ConfigError("chat.max_tool_rounds must be at least 1")
    sh = cfg.self_heal
    if not 0 <= sh.max_attempts <= 5:
        raise ConfigError("self_heal.max_attempts must be between 0 and 5")
    if sh.time_factor < 1 or sh.budget_factor < 1 or sh.steps_factor < 1:
        raise ConfigError("self_heal factors must be >= 1")
    if sh.max_total_runtime_s < 0:
        raise ConfigError("self_heal.max_total_runtime_s must be >= 0")
    if sh.diagnosis_role not in cfg.roles:
        sh.diagnosis_role = "planner"
    if cfg.sandbox.mode not in ("docker", "local"):
        raise ConfigError("sandbox.mode must be 'docker' or 'local'")
    if cfg.sandbox.install_network not in ("none", "bridge"):
        raise ConfigError("sandbox.install_network must be 'none' or 'bridge'")
    if cfg.sandbox.network not in ("none", "bridge"):
        raise ConfigError("sandbox.network must be 'none' or 'bridge'")
    if not cfg.github.branch_prefix or cfg.github.branch_prefix in ("main", "master"):
        raise ConfigError("github.branch_prefix must be a non-protected prefix like 'swarmforge/'")
    sev = {"critical", "major", "minor", "info"}
    if not set(cfg.review.blocking_severities) <= sev:
        raise ConfigError(f"review.blocking_severities must be a subset of {sorted(sev)}")
    if not cfg.review.allow_same_model_review:
        rev = cfg.roles["reviewer"]
        rev_models = {rev.model, *rev.fallback_models}
        for d in cfg.developer_roles:
            dr = cfg.roles[d]
            overlap = rev_models & {dr.model, *dr.fallback_models}
            if dr.provider == rev.provider and overlap:
                raise ConfigError(
                    f"reviewer and developer role '{d}' share model(s) {sorted(overlap)} (including fallbacks); "
                    "an implementation model must not approve its own work.")
            if (dr.provider, dr.model) == (rev.provider, rev.model):
                raise ConfigError(
                    f"reviewer uses the same model as developer role '{d}' ({rev.model}). "
                    "An implementation model must not approve its own work; pick a different "
                    "reviewer model or set review.allow_same_model_review: true explicitly."
                )


def validate_topology(cfg: Config) -> None:
    t = cfg.topology
    if t.shape not in TOPOLOGY_SHAPES:
        raise ConfigError(f"topology.shape must be one of {', '.join(TOPOLOGY_SHAPES)}")
    for name in ("max_messages_per_agent", "max_message_chars", "max_children", "max_subagents"):
        v = getattr(t, name)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ConfigError(f"topology.{name} must be a whole number >= 0")
    if not isinstance(t.max_depth, int) or not 1 <= t.max_depth <= 4:
        raise ConfigError("topology.max_depth must be between 1 and 4")
    if t.subagent_max_steps is not None and (not isinstance(t.subagent_max_steps, int) or t.subagent_max_steps < 1):
        raise ConfigError("topology.subagent_max_steps must be a whole number >= 1 or null")
    if not isinstance(t.link_by, list) or not set(t.link_by) <= set(NETWORK_LINKS):
        raise ConfigError(f"topology.link_by must be a list drawn from {', '.join(NETWORK_LINKS)}")
    if not isinstance(t.role_links, list):
        raise ConfigError("topology.role_links must be a list of [role_a, role_b] pairs")
    for pair in t.role_links:
        if not (isinstance(pair, (list, tuple)) and len(pair) == 2 and all(isinstance(r, str) for r in pair)):
            raise ConfigError("topology.role_links must be a list of [role_a, role_b] pairs")
        unknown = [r for r in pair if r not in cfg.developer_roles]
        if unknown:
            raise ConfigError(f"topology.role_links names {unknown}, which are not developer_roles")
    if "roles" in t.link_by and not t.role_links:
        raise ConfigError("topology.link_by includes 'roles' but topology.role_links is empty")


def load_dotenv(path: Path) -> None:
    """Minimal .env loader (KEY=VALUE lines). Existing env vars win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def find_config(explicit: str | None) -> Path:
    candidates = [Path(explicit)] if explicit else [
        Path("swarmforge.yaml"),
        Path("swarmforge.yml"),
        Path("~/.swarmforge/swarmforge.yaml").expanduser(),
    ]
    for c in candidates:
        if c.is_file():
            return c.resolve()
    raise ConfigError(
        "no config file found; copy swarmforge.example.yaml to swarmforge.yaml "
        "or pass --config PATH"
    )


def load_config(explicit: str | None = None) -> Config:
    path = find_config(explicit)
    load_dotenv(path.parent / ".env")
    load_dotenv(Path.cwd() / ".env")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    cfg = parse_config(raw, source_path=path)
    account = os.environ.get("SWARMFORGE_ACCOUNT_ID")
    if account:
        # A queue worker started for one signed-in account: its database, runs, git copies and
        # GitHub token are that account's alone.
        from .accounts import AccountError, scope_config_for_id
        try:
            cfg = scope_config_for_id(cfg, account)
        except AccountError as e:
            raise ConfigError(str(e)) from None
    return cfg
