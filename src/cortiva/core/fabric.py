"""
Cortiva Fabric — the organisational nervous system.

The Fabric is the runtime that manages all agents. It holds references
to the pluggable adapters (memory, consciousness, routine, channel),
manages agent lifecycles, runs the heartbeat, and orchestrates the
plan-execute-replan cycle.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from cortiva.adapters.protocols import (
    ChannelAdapter,
    ConsciousnessAdapter,
    MemoryAdapter,
    Priority,
    RoutineAdapter,
    TerminalAgentAdapter,
)
from cortiva.core import factory as _factory
from cortiva.core import model_meter as _mm
from cortiva.core.agent import (
    PLAN_VIEW_AT_WORK,
    Agent,
    AgentState,
    Task,
    TaskQueue,
    _parse_plan,
    _task_key,
)
from cortiva.core.approval import ApprovalQueue
from cortiva.core.balancer import ClusterMetrics, CommunicationTracker
from cortiva.core.budget import ConsciousnessBudgetManager
from cortiva.core.capacity import CapacityTracker
from cortiva.core.cluster import Cluster, ClusterNode, move_agent
from cortiva.core.context import ContextBuilder, _identity_to_context, makeup
from cortiva.core.credentials import load_agent_credentials
from cortiva.core.delegation import DelegationManager
from cortiva.core.discovery import NodeCapabilities
from cortiva.core.emotions import (
    DRAG_MAX,
    EMOTIONS_FILENAME,
    EmotionDimensions,
    FeedbackSignal,
    blend_emotions,
    classify_feedback,
    derive_emotions,
    emotions_from_feedback,
    parse_persona_modifiers,
    reality_drag_dimensions,
    signals_from_task,
)
from cortiva.core.events import EventBus
from cortiva.core.familiarity import FamiliarityEngine
from cortiva.core.hooks import HookRouter
from cortiva.core.ipc import FabricServer
from cortiva.core.isolation import NoIsolation
from cortiva.core.living_summary import (
    LivingSummaryRegenerator,
    split_identity_and_day_report,
)
from cortiva.core.models import ClusterModels
from cortiva.core.org import OrgModel
from cortiva.core.planner import (
    DAILY_PROMPT,
    MONTHLY_PROMPT,
    WEEKLY_PROMPT,
    Planner,
    build_daily_context,
    build_monthly_context,
    build_weekly_context,
)
from cortiva.core.plugins import PluginManager
from cortiva.core.policy import PolicyManager
from cortiva.core.reactive import ReactiveEngine
from cortiva.core.reflection import ReflectionSuffix, parse_reflection_suffix
from cortiva.core.resource_guard import ResourceGuard
from cortiva.core.scheduler import Scheduler
from cortiva.core.session import SessionManager
from cortiva.core.timesheet import TimesheetManager

logger = logging.getLogger("cortiva.fabric")

# How many exceptions before a replan is triggered
EXCEPTION_THRESHOLD = 3

# Maximum number of replans per wake cycle
MAX_REPLANS = 3

# How to reach a colleague — the office communication protocol. Synchronous
# by default (you're in a shared office), email as the durable fallback.
_REACH_PROTOCOL = (
    "\n**Reaching a colleague.** Check if they're around. If they're awake and "
    "free, talk to them directly — a quick message — and wrap up when you're "
    "done. If they're mid-conversation, give them a moment to finish unless "
    "what you carry genuinely matters more than what they're on. If they're "
    "offline, or you've waited too long, **email them instead** — email always "
    "lands and stays on record. Route anything you'd escalate through your "
    "manager first."
)


def _human_remaining(hours: float) -> str:
    """A short human read of time-to-deadline: '3h left', '2d left',
    'overdue by 5h'. ``inf`` (no deadline) → 'no deadline'."""
    if hours == float("inf"):
        return "no deadline"
    overdue = hours < 0
    h = abs(hours)
    span = f"{h / 24:.0f}d" if h >= 24 else (f"{h:.0f}h" if h >= 1 else f"{h * 60:.0f}m")
    return f"overdue by {span}" if overdue else f"{span} left"


def _human_age(hours: float) -> str:
    """A short human read of how long ago something happened: '3h', '2d'."""
    h = abs(hours)
    if h >= 24:
        return f"{h / 24:.0f}d"
    if h >= 1:
        return f"{h:.0f}h"
    return f"{h * 60:.0f}m"


def _is_github_email(from_field: str) -> bool:
    """True when an email is a GitHub notification (sender on github.com).

    Covers ``notifications@github.com`` and ``noreply@github.com`` — the
    addresses GitHub sends PR/issue/review/CI notifications from.
    """

    m = re.search(r"[\w.+-]+@([\w.-]+)", from_field or "")
    domain = (m.group(1) if m else (from_field or "")).strip().lower()
    return domain == "github.com" or domain.endswith(".github.com")


# Phrases GitHub puts in a notification body when a PR/issue reaches a terminal
# state — the disconfirming signal that closes a feedback loop. Seeing one for a
# ref resolves that ref's open feedback (the work landed; stop nagging).
_GITHUB_DONE_MARKERS = (
    "merged this pull request",
    "merged commit",
    "was merged",
    "merged #",
    "closed this",
    "closed #",
    "marked this conversation as resolved",
)


def _github_ref(subject: str) -> str:
    """Stable key for the PR/issue a GitHub notification is about.

    GitHub subjects look like ``[Innovology/repo] Title (PR #104)`` or
    ``Re: [Innovology/repo] Title (Issue #80)``. We key feedback by
    ``repo#number`` so every notification on the same thread folds into one
    durable item. CI/run mails without a number fall back to the subject — still
    durable, still TTL-pruned, just not thread-folded.
    """
    s = subject or ""
    repo = ""
    rm = re.search(r"\[([\w.\-]+/[\w.\-]+)\]", s)
    if rm:
        repo = rm.group(1)
    nm = re.search(r"#(\d+)", s)
    if nm:
        return f"{repo}#{nm.group(1)}" if repo else f"#{nm.group(1)}"
    # No number — collapse the "Re: " / "[repo] " noise so retries of the same
    # subject still fold together.
    return re.sub(r"^(re:\s*)+", "", s.strip(), flags=re.I).lower()[:120]


def _resolve_msg_email(
    recipient: str,
    cards_by_key: dict,
    domain: str,
) -> str | None:
    """Best-effort email address for a peer-message recipient.

    Used when a message can't be delivered in-process (recipient on another
    machine, or unknown to the bus) so it falls back to durable email. Order:
    an address as given → a known colleague's email → ``<handle>@<domain>``.
    Returns None when there's no plausible route.
    """
    r = (recipient or "").strip()
    if not r:
        return None
    if "@" in r:
        return r
    card = cards_by_key.get(r.lower())
    if card and card.get("email"):
        return str(card["email"])
    if domain and all(ch.isalnum() or ch in "-._" for ch in r):
        return f"{r.lower()}@{domain}"
    return None


# NOTE: ``_parse_plan`` lives in ``cortiva.core.agent`` (imported above) and is
# re-exported here for backwards compatibility. There was previously a SECOND,
# divergent copy defined in this module that shadowed the import — it silently
# missed the subtask/done-gating logic (#267). Keep exactly one implementation.


class Fabric:
    """
    The organisational fabric. Manages agents and connects them
    to the cognitive layers via pluggable adapters.
    """

    def __init__(
        self,
        agents_dir: Path,
        memory: MemoryAdapter,
        consciousness: ConsciousnessAdapter,
        routine: RoutineAdapter | None = None,
        channel: ChannelAdapter | None = None,
        terminal: TerminalAgentAdapter | None = None,
        heartbeat_interval: float = 30.0,
        cycle_concurrency: int = 0,
        daily_consciousness_limit: int = 1000,
        budget_manager: ConsciousnessBudgetManager | None = None,
        isolation: NoIsolation | None = None,
        steer_with_frontier: bool = False,
    ):
        self.agents_dir = Path(agents_dir)
        # A lead's steer is asked of the frontier model where the operator has
        # said so and there is one, and of her own mind otherwise.
        self.steer_with_frontier = bool(steer_with_frontier)
        self.agents_dir.mkdir(parents=True, exist_ok=True)

        # Isolation enforcer
        self.isolation = isolation or NoIsolation(agents_dir=self.agents_dir)

        # Pluggable adapters
        self.memory = memory
        self.consciousness = consciousness
        self.routine = routine
        self.channel = channel
        self.terminal = terminal
        self.budget_manager = budget_manager
        if self.budget_manager and self.channel:
            self.budget_manager.on_alert = self._budget_alert
        self.context_builder = ContextBuilder(memory=memory)
        self.familiarity_engine = FamiliarityEngine(memory=memory)
        self.living_summary = LivingSummaryRegenerator(
            memory=memory,
            consciousness=consciousness,
        )
        self.scheduler = Scheduler()
        self.session_manager = SessionManager()
        self.timesheet_manager = TimesheetManager(self.agents_dir)
        self.capacity_tracker = CapacityTracker()
        self.policy_manager = PolicyManager()
        self.hook_router = HookRouter()
        self.plugin_manager = PluginManager(fabric=self)
        self.reactive_engine = ReactiveEngine()
        self.encryption_vault: Any = None  # EncryptionVault or None
        self.credential_provider: Any = None  # CredentialProvider or None
        self.data_boundary: Any = None  # DataBoundaryEnforcer or None
        self.org: OrgModel | None = None
        # True when org structure came from an explicit cortiva.yaml `org:`
        # section; when False, the org is derived from agents' deploy.yaml
        # at discovery (and after hire/reassign) so it stays current.
        self._org_from_config = False
        self.delegation = DelegationManager(self.agents_dir / ".delegation")
        self.approval_queue = ApprovalQueue(self.agents_dir / ".approvals")
        # Agents permitted to command a hire (CEO commands, COO
        # provisions). Others emitting `hire` are ignored.
        self.hiring_authorised: set[str] = {"ceo", "coo"}
        # Agents permitted to run + apply the workforce rota optimiser.
        # The AR Scheduler owns it; Head of AR and COO can also invoke it.
        # Others emitting `optimize_schedule` are ignored.
        self.scheduling_authorised: set[str] = {
            "ar-scheduler",
            "head-of-ar",
            "coo",
        }
        # Agents permitted to run the culture-health readout. The People &
        # Culture Lead owns it; Head of AR and COO can also invoke it.
        # Others emitting `culture_health` are ignored.
        self.culture_authorised: set[str] = {
            "people-culture-lead",
            "head-of-ar",
            "coo",
        }
        # Agents permitted to run the workforce-efficiency review. The
        # Workforce Performance Analyst owns it; Head of AR and COO can also
        # invoke it. Others emitting `efficiency_review` are ignored.
        self.performance_authorised: set[str] = {
            "workforce-performance-analyst",
            "head-of-ar",
            "coo",
        }
        # Agents permitted to issue/lift STANDING ORDERS — durable org-wide
        # prohibitions that HQ owns and every node enforces. The CEO turns a
        # founder decision into one; the COO can too. Others emitting
        # `issue_standing_order` are ignored (and the tool isn't offered).
        self.standing_order_authorised: set[str] = {"ceo", "coo"}
        self.resource_guard = ResourceGuard(self.agents_dir)
        if self.terminal is not None:
            # The cycle guard must outlast a terminal run, or long
            # claude tasks get hard-killed and retried forever. Give
            # 60s headroom over the terminal's own timeout.
            term_timeout = float(getattr(self.terminal, "_timeout", 300.0))
            self.resource_guard.raise_cycle_timeout_floor(term_timeout + 60.0)
        # Detached, steerable dev sessions (agent-as-driver). When the terminal
        # is the claude-code adapter, hands-on work runs as a live `claude`
        # session the agent drives and steers — OFF the heartbeat (so a long
        # session never freezes the fleet) and capped at 2 concurrent per agent
        # (Slot A = main, Slot B = verify/voice/critic). CORTIVA_DEV_SESSIONS=0
        # forces the old synchronous one-shot path (instant rollback).
        from cortiva.core.dev_sessions import DevSessionManager

        self.dev_sessions = DevSessionManager(max_per_agent=2)
        self._dev_sessions_enabled = (
            self.terminal is not None
            and type(self.terminal).__name__ == "ClaudeCodeAdapter"
            and os.environ.get("CORTIVA_DEV_SESSIONS", "1") != "0"
        )
        self.communication_tracker = CommunicationTracker()
        self.cluster_metrics = ClusterMetrics(
            communication_tracker=self.communication_tracker,
        )

        # Cluster and model registry (optional, populated during start)
        self.cluster = Cluster()
        self.model_registry = ClusterModels()

        # IPC server (started on demand)
        self.ipc_server: FabricServer | None = None

        # Node capabilities (populated by discover() during start)
        self.capabilities: NodeCapabilities | None = None
        self._custom_endpoints: list[dict[str, Any]] = []
        self._cluster_config: dict[str, Any] = {}

        # Runtime state
        self.agents: dict[str, Agent] = {}
        self.heartbeat_interval = heartbeat_interval
        # How many agent cycles may run at once. A local model decodes one
        # request at a time: five agents woken together queued four of them
        # past the 120 s cycle guard, which cancelled the ask after the model
        # had spent its time on it, and the task came back next heartbeat
        # (Mini-2, 2026-11-06: 36 cycle timeouts in one hour). 0 = unlimited
        # (API providers); set to the node's decode concurrency for a local one.
        self.cycle_concurrency = max(0, int(cycle_concurrency or 0))
        self._cycles_in_flight = 0
        self._cycle_waiting_since: dict[str, float] = {}
        self._cycles_yielded: dict[str, int] = {}
        # Beats in a row a member's finished session has waited without being taken up.
        self._hands_beats: dict[str, int] = {}
        self.daily_consciousness_limit = daily_consciousness_limit
        self._running = False
        self._heartbeat_task: asyncio.Task | None = None
        # One wake+plan at a time per node (see _PLANNING_CONCURRENCY), and the
        # retry bookkeeping for wakes whose planning call failed.
        self._planning_sem: asyncio.Semaphore | None = None
        self._wake_retries: dict[str, int] = {}
        self._wake_retry_tasks: set[asyncio.Task] = set()
        self._model_down_retries: dict[str, int] = {}
        # Set by stop(): no new wakes, no retries, drain and exit.
        self._stopping = False
        # Per-agent accumulated familiarity signals for today
        self._familiarity_signals: dict[str, list[dict[str, Any]]] = {}
        # Per agent: (monotonic refresh time, PRs opened today or None if unknown).
        self._shipped_today: dict[str, tuple[float, list[dict[str, Any]] | None]] = {}
        # Per agent: when the standing plan was last made or changed.
        self._last_plan_ts: dict[str, float] = {}
        # Per agent: (monotonic refresh time, PRs merged in the last 7 days or None).
        self._merged_week: dict[str, tuple[float, int | None]] = {}
        self._emotional_states: dict[str, Any] = {}
        # Event listeners for portal/WebSocket integration
        self._event_listeners: list[Any] = []
        # Structured event bus (new — used alongside legacy listeners)
        self.event_bus: EventBus = EventBus()

    # ----- Event system -----

    def on_event(self, listener: Any) -> None:
        """Register a listener for fabric events.

        The listener is called with ``(event_type: str, data: dict)``
        for every state change, task completion, or lifecycle transition.
        """
        self._event_listeners.append(listener)

    def _emit(self, event_type: str, **data: Any) -> None:
        """Emit an event to all registered listeners and the EventBus."""
        import time as _time

        event = {"type": event_type, "timestamp": _time.time(), **data}
        for listener in self._event_listeners:
            try:
                listener(event_type, event)
            except Exception:
                pass  # Don't let listener errors break the fabric
        # Also emit to the structured EventBus
        bus_data = {k: v for k, v in data.items() if k != "agent_id"}
        self.event_bus.emit_simple(event_type, agent_id=data.get("agent_id"), **bus_data)

    def _budget_alert(self, agent_id: str, message: str, status: Any) -> None:
        """Post budget alerts to the ops channel."""
        if self.channel:
            import asyncio

            asyncio.ensure_future(
                self.channel.send(
                    sender="cortiva-fabric",
                    recipient="cortiva-ops",
                    content=message,
                    channel="#cortiva-ops",
                )
            )

    # ----- Agent management -----

    def discover_agents(self) -> list[str]:
        """Scan agents directory and register any found."""
        discovered = []
        if not self.agents_dir.exists():
            return discovered

        for path in sorted(self.agents_dir.iterdir()):
            if path.is_dir() and not path.name.startswith("."):
                if path.name not in self.agents and self._only_mail_left_for_a_name(path):
                    logger.info(
                        "%s holds only files left for that name; nobody here is it", path.name
                    )
                    continue
                if path.name not in self.agents:
                    agent = Agent.from_directory(path)
                    agent.migrate_flat_layout()
                    agent.consciousness_budget_limit = self.daily_consciousness_limit // max(
                        len(self.agents) + 1, 1
                    )
                    self.agents[agent.id] = agent
                    discovered.append(agent.id)
                    logger.info(f"Discovered agent: {agent.id}")

        # Derive the org structure from the agents on disk, unless an
        # explicit org section was supplied in cortiva.yaml. deploy.yaml
        # carries role/department/reports_to for every agent — and is kept
        # current by deploy, reassign, and hire — so building the org from
        # it means the org chart is always correct without a parallel
        # config that drifts. This is what lets agents "play together":
        # without it, fabric.org is None and no manager/reports/peers
        # context is ever injected into planning.
        if not self._org_from_config:
            self.refresh_org_from_agents()

        return discovered

    @staticmethod
    def _only_mail_left_for_a_name(path: Path) -> bool:
        """A directory that holds nothing but an inbox is not a person.

        Work sessions left notes for "samantha" and "maren" in directories
        they made by first name; the people are `cto` and `ceo`. Each
        directory was registered as an agent, so chat to "samantha" went to
        the directory and not to her: 37 messages unread in three days, 8
        more to "maren" (Mini-2, 17-19 November 2026)."""
        try:
            names = {p.name for p in path.iterdir() if not p.name.startswith(".")}
        except OSError:
            return False
        return bool(names) and names <= {"inbox", "workspace"}

    def _redeliver_chat_left_for_a_name(self) -> int:
        """Chat waiting under a name that is not an agent's id goes to the
        agent who answers to that name."""
        from cortiva.core import teamchat as _tc

        moved = 0
        for name in _tc.unread_names(self.agents_dir):
            if name in self.agents:
                continue
            rid = self._chat_resolve(name)
            if rid is None:
                continue
            n = _tc.readdress(self.agents_dir, name, rid)
            moved += n
            logger.info("Chat: %d message(s) left for %s delivered to %s", n, name, rid)
        return moved

    def refresh_org_from_agents(self) -> None:
        """Rebuild ``self.org`` from each agent's ``deploy.yaml``.

        The single source of truth for org structure is the per-agent
        deploy.yaml (``agent.role`` / ``agent.department`` /
        ``agent.reports_to`` / ``agent.authority_level``). Managers named
        outside the agent set (e.g. ``human-founder``) are treated as the
        top of the chart — that agent simply has no in-org manager.
        """
        import yaml

        from cortiva.core.org import RoleDefinition

        known = set(self.agents.keys())
        reporting: dict[str, str] = {}
        departments: dict[str, list[str]] = {}
        roles: dict[str, RoleDefinition] = {}

        for aid in self.agents:
            deploy = self.agents_dir / aid / "deploy.yaml"
            if not deploy.exists():
                continue
            try:
                data = yaml.safe_load(deploy.read_text(encoding="utf-8")) or {}
            except Exception:
                continue
            spec = data.get("agent", data) or {}
            mgr = spec.get("reports_to")
            if mgr and mgr in known:  # ignore human-* / unknown managers
                reporting[aid] = mgr
            dept = str(spec.get("department") or "general")
            departments.setdefault(dept, []).append(aid)
            authority = spec.get("authority_level")
            if authority is not None:
                roles[aid] = RoleDefinition(authority_level=int(authority))

        if not reporting and len(departments) <= 1:
            # Nothing to model (single flat group, no reporting lines).
            return

        dept_payload: dict[str, dict[str, Any]] = {}
        for name, members in departments.items():
            # The dept lead is the member whose manager is NOT in the same
            # department (i.e. the senior-most in that group); fall back to
            # the first member.
            lead = next(
                (m for m in members if reporting.get(m) not in members),
                members[0],
            )
            dept_payload[name] = {"lead": lead, "members": sorted(members)}

        payload: dict[str, Any] = {
            "name": self.org.name if self.org else "Cortiva",
            "reporting": reporting,
            "departments": dept_payload,
        }
        if roles:
            payload["roles"] = {
                aid: {
                    "authority_level": r.authority_level,
                    "can_delegate": r.can_delegate,
                    "can_approve": r.can_approve,
                }
                for aid, r in roles.items()
            }

        self.org = OrgModel.from_dict(payload)
        logger.info(
            "Org model derived from agents: %d reporting lines, %d departments",
            len(reporting),
            len(dept_payload),
        )

    def register_agent(
        self,
        agent_id: str,
        *,
        consciousness_budget: int | None = None,
    ) -> Agent:
        """Register a new agent. Creates directory and skeleton files."""
        agent_dir = self.agents_dir / agent_id
        agent_dir.mkdir(parents=True, exist_ok=True)

        agent = Agent(
            id=agent_id,
            directory=agent_dir,
            state=AgentState.ONBOARDING,
            consciousness_budget_limit=consciousness_budget or 50,
        )
        agent.ensure_workspace()

        # Write skeleton identity files if they don't exist
        if not agent.identity_path("identity").exists():
            agent.write_identity(
                "identity",
                f"# {agent_id}\n\nNewly created agent. No experiences yet.\n",
            )
        if not agent.identity_path("soul").exists():
            agent.write_identity(
                "soul",
                f"# {agent_id} — Persona\n\nDefault persona. Configure disposition parameters.\n",
            )
        if not agent.identity_path("skills").exists():
            agent.write_identity(
                "skills",
                f"# {agent_id} — Skills\n\nNo skills defined yet.\n",
            )
        if not agent.identity_path("responsibilities").exists():
            agent.write_identity(
                "responsibilities",
                f"# {agent_id} — Responsibilities\n\n## Primary\n\n## Secondary\n\n## Escalation\n",
            )
        if not agent.identity_path("plan").exists():
            agent.write_identity(
                "plan",
                f"# {agent_id} — Plan\n\nNo plan yet. Awaiting first wake cycle.\n",
            )

        agent.transition(AgentState.SLEEPING)
        self.agents[agent_id] = agent
        if self.budget_manager:
            self.budget_manager.register_agent(agent_id)
        logger.info(f"Registered agent: {agent_id}")
        return agent

    def get_agent(self, agent_id: str) -> Agent:
        """Get an agent by ID."""
        if agent_id not in self.agents:
            raise KeyError(f"Unknown agent: {agent_id}")
        return self.agents[agent_id]

    # ----- Lifecycle operations -----

    # How long a forced (operator/manager) wake overrides the rota's
    # re-sleep — long enough to actually work a crisis, not the 17s the rota
    # otherwise allows when you're woken outside your shift.
    _WAKE_OVERRIDE_MINUTES = 45.0

    # The first plan of the day is the heaviest local-model call an agent makes
    # (~17k tokens). Several at once on one node's model each take 3+ minutes,
    # blow the 180s inference timeout, and strand the agent in PLANNING — cto
    # and yuki on Mini-2, 2026-11-05 (195s = 180s + 15s backstop, both while the
    # CEO was mid-cycle). Planning is serialised per node; work after planning
    # stays concurrent (Claude sessions don't touch the local model).
    _PLANNING_CONCURRENCY = 1
    # A wake whose planning failed puts the agent back to sleep and retries
    # after 2, 4, then 8 minutes before giving up (an operator can still wake).
    _WAKE_RETRY_BASE_S = 120.0
    _WAKE_RETRY_MAX = 3
    # A wake that fails because the model is DOWN (breaker open, connection
    # refused) says nothing about the agent — it must not consume one of the
    # agent's three attempts. Those retry on a fixed cadence until the node's
    # watchdog brings the model back, bounded only so a dead model can't spawn
    # an endless chain (Mini-2 2026-11-05 19:55: five agents burned all their
    # attempts in 70 seconds against a server that was being relaunched).
    _WAKE_RETRY_MODEL_DOWN_S = 90.0
    _WAKE_RETRY_MODEL_DOWN_MAX = 20
    # How long stop() lets agents clock off cleanly before forcing them.
    _STOP_DRAIN_S = 120.0

    def _planning_gate(self) -> asyncio.Semaphore:
        if self._planning_sem is None:
            # Created lazily so it binds to the running event loop.
            self._planning_sem = asyncio.Semaphore(self._PLANNING_CONCURRENCY)
        return self._planning_sem

    async def wake(self, agent_id: str, *, override_minutes: float = 0.0) -> Agent:
        """Wake an agent: serialised planning, recovery if planning fails.

        Before this, a planning call that timed out raised out of the middle of
        the wake sequence and left the agent in PLANNING forever: re-waking is a
        no-op for a non-sleeping agent and the heartbeat only cycles EXECUTING
        agents, so nothing ever retried (the PLANNING trap). Now a failed wake
        returns the agent to SLEEPING and schedules a retry, then re-raises so
        the caller still sees the failure.
        """
        agent = self.get_agent(agent_id)
        if self._stopping:
            raise RuntimeError(f"fabric is stopping — not waking {agent_id}")
        if agent.state != AgentState.SLEEPING:
            # Already awake: only the override grace changes — no planning, no gate.
            return await self._wake_once(agent_id, override_minutes=override_minutes)
        async with self._planning_gate():
            try:
                woken = await self._wake_once(agent_id, override_minutes=override_minutes)
            except Exception as exc:
                if agent.state in (AgentState.WAKING, AgentState.PLANNING):
                    await self._recover_failed_wake(agent, exc, override_minutes)
                raise
        self._wake_retries.pop(agent_id, None)
        self._model_down_retries.pop(agent_id, None)
        return woken

    @staticmethod
    def _is_model_down(exc: BaseException) -> bool:
        """The model itself is unavailable (breaker open / can't connect), as
        opposed to this agent's call being slow or broken. Name-based so the
        fabric stays adapter-agnostic."""
        name = type(exc).__name__
        return name == "ModelUnavailableError" or "Connection" in name

    async def _recover_failed_wake(
        self, agent: Agent, exc: BaseException, override_minutes: float
    ) -> None:
        """Put a half-woken agent back to sleep and schedule a bounded retry."""
        # With the traceback: on 2026-11-07 the CEO failed every wake for
        # twenty-five minutes with "'str' object has no attribute 'get'" and
        # nothing in the logs said where.
        logger.error(
            "Wake of %s failed during %s (%s: %s) — returning to sleep",
            agent.id,
            agent.state.value,
            type(exc).__name__,
            exc,
            exc_info=exc,
        )
        try:
            await self.sleep(agent.id)
        except Exception:
            logger.exception("Could not return %s to sleep after a failed wake", agent.id)
            return
        if self._stopping:
            return
        if self._is_model_down(exc):
            n = self._model_down_retries.get(agent.id, 0) + 1
            if n > self._WAKE_RETRY_MODEL_DOWN_MAX:
                self._model_down_retries.pop(agent.id, None)
                logger.error(
                    "Giving up waking %s — model still down after %d retries",
                    agent.id,
                    self._WAKE_RETRY_MODEL_DOWN_MAX,
                )
                return
            self._model_down_retries[agent.id] = n
            delay = self._WAKE_RETRY_MODEL_DOWN_S
            logger.warning(
                "Model down — retrying wake of %s in %.0fs (attempt not counted; %d so far)",
                agent.id,
                delay,
                n,
            )
        else:
            attempt = self._wake_retries.get(agent.id, 0) + 1
            if attempt > self._WAKE_RETRY_MAX:
                self._wake_retries.pop(agent.id, None)
                logger.error(
                    "Giving up waking %s after %d failed attempts — needs an operator",
                    agent.id,
                    self._WAKE_RETRY_MAX,
                )
                return
            self._wake_retries[agent.id] = attempt
            delay = self._WAKE_RETRY_BASE_S * (2 ** (attempt - 1))
            logger.warning(
                "Retrying wake of %s in %.0fs (attempt %d/%d)",
                agent.id,
                delay,
                attempt,
                self._WAKE_RETRY_MAX,
            )

        async def _retry() -> None:
            await asyncio.sleep(delay)
            if self._stopping or self.get_agent(agent.id).state != AgentState.SLEEPING:
                return  # stopping, or woken (or handled) some other way meanwhile
            try:
                await self.wake(agent.id, override_minutes=override_minutes)
            except Exception:
                # A planning failure was already logged, slept and rescheduled
                # by wake(); anything else (agent gone) just ends the chain.
                logger.debug("wake retry for %s ended", agent.id, exc_info=True)

        task = asyncio.create_task(_retry())
        self._wake_retry_tasks.add(task)
        task.add_done_callback(self._wake_retry_tasks.discard)

    async def _wake_once(self, agent_id: str, *, override_minutes: float = 0.0) -> Agent:
        """One wake attempt. Loads identity and begins planning.

        ``override_minutes`` > 0 marks this as a FORCED wake (operator or a
        manager rallying the team): for that long, the heartbeat's
        sleep-gap catch-up and exhaustion wind-down won't immediately put the
        agent back to sleep, so a crisis wake outside scheduled hours actually
        sticks. A normal rota wake passes 0 and behaves exactly as before.
        """
        agent = self.get_agent(agent_id)
        # A forced wake grants the grace window REGARDLESS of current state — so
        # an operator/manager can also keep an already-awake agent up for a
        # crisis (and a wake that races the agent's own cycle still sticks).
        if override_minutes and override_minutes > 0:
            from datetime import UTC, datetime, timedelta

            agent._wake_override_until = datetime.now(UTC) + timedelta(
                minutes=override_minutes,
            )
            logger.info(
                "Force-waking agent %s — rota re-sleep suppressed for %.0fm",
                agent_id,
                override_minutes,
            )
        # Already awake? The grace is set; don't re-run the full wake sequence
        # (that would reset their day). Just keep them going.
        if agent.state != AgentState.SLEEPING:
            return agent
        agent.transition(AgentState.WAKING)
        if not (override_minutes and override_minutes > 0):
            logger.info(f"Waking agent: {agent_id}")

        # Keep the org chart current. Reassignments are applied to
        # deploy.yaml out-of-band (by the node client, a separate process),
        # so re-deriving here means this agent plans against its real
        # current manager/reports/peers — a few tiny YAML reads.
        if not self._org_from_config:
            self.refresh_org_from_agents()

        # Migrate flat layout if needed
        agent.migrate_flat_layout()

        # Reset today/ only when a new day has actually started; a wake a few
        # minutes after the last one keeps today's plan, timesheet and state.
        if agent.reset_today():
            logger.info("Agent %s: new day — today/ cleared", agent_id)
        self._familiarity_signals[agent_id] = []

        # Start a conversation session and clock in for the day
        self.session_manager.start(agent_id)

        # Determine scheduled hours from schedule config
        schedule = self.scheduler.get_schedule(agent_id)
        scheduled_hours = 8.0
        if schedule:
            wake_time = sleep_time = None
            for entry in schedule.entries:
                if entry.action == "wake" and entry.times:
                    wake_time = entry.times[0]
                if entry.action == "sleep" and entry.times:
                    sleep_time = entry.times[0]
            if wake_time and sleep_time:
                wake_mins = wake_time[0] * 60 + wake_time[1]
                sleep_mins = sleep_time[0] * 60 + sleep_time[1]
                scheduled_hours = max(0.0, (sleep_mins - wake_mins) / 60)
        self.timesheet_manager.clock_in(agent_id, scheduled_hours)

        identity = agent.read_all_identity()

        # Check for pending messages
        messages = []
        if self.channel:
            messages = await self.channel.receive(agent_id)

        # Open directives spike the chemistry (the subconscious 'the boss
        # asked / this is the mission' arousal) so authority/mission work
        # dominates today's prioritisation — not just the text salience block.
        try:
            opens = self._open_directives(agent)
            if opens:
                top = max(opens, key=lambda d: d.get("rank_weight", 0.0))
                await self.plugin_manager.dispatch_hook(
                    agent_id,
                    "directive",
                    {
                        "rank_weight": top.get("rank_weight", 1.0),
                        "mission": any(d.get("mission") for d in opens),
                        "count": len(opens),
                    },
                )
        except Exception:
            logger.debug("directive arousal hook failed", exc_info=True)

        # Commitment pressure also spikes the chemistry at wake — the deadline
        # weight she carries from yesterday's promises, felt before she plans.
        await self._dispatch_commitment_arousal(agent)
        # The downward mirror: a manager's felt pull to ensure her TEAM delivers,
        # so stewarding the org weighs as much as her own deadlines and the asks
        # landing from above — and doesn't lose every cycle to upward reporting.
        await self._dispatch_stewardship_arousal(agent)

        agent.transition(AgentState.PLANNING)

        # A wake is a clock event, not new information. If today's plan is
        # still standing and nothing inbound has changed since it was made,
        # pick it up where it was left — no 16k-token re-plan every five
        # minutes (29 of them by 11:00 on 2026-11-06). "Only inbound change
        # should change plans."
        resumed = self._resume_plan(agent)
        if resumed is not None:
            logger.info(
                "Agent %s resumed today's plan — %d pending, nothing inbound since it was made",
                agent_id,
                resumed,
            )
            agent.transition(AgentState.EXECUTING)
            self._emit("agent.wake", agent_id=agent_id, state=agent.state.value, resumed=True)
            await self.plugin_manager.dispatch_wake(agent_id, agent)
            return agent
        # A standing plan with new input: ADJUST it (the light reassessment),
        # never rebuild the day from the full pack. Only an agent with no plan
        # at all — the first wake of its life, or everything done — plans.
        standing = self._standing_plan_pending(agent)
        if standing and self._LIGHT_REPLAN:
            logger.info(
                "Agent %s adjusting the standing plan for what arrived — %d pending",
                agent_id,
                standing,
            )
            if self.budget_manager:
                self.budget_manager.reset_agent(agent_id)
            agent.transition(AgentState.EXECUTING)
            # The adjustment is a model ask. A wake runs inside the heartbeat,
            # so awaiting it here froze every agent on the node behind one
            # queued request (Mini-2, 15:18–15:26 2026-11-06: yuki's wake-time
            # adjustment sat behind orphaned requests for 480 s and nothing
            # cycled). The first admitted cycle does it, under the cycle guard.
            agent._adjust_pending = list(messages or [])
            self._emit("agent.wake", agent_id=agent_id, state=agent.state.value, adjusted=True)
            await self.plugin_manager.dispatch_wake(agent_id, agent)
            return agent

        if self.budget_manager:
            self.budget_manager.reset_agent(agent_id)

        # --- Multi-horizon planning (monthly → weekly → daily) ---
        planner = Planner(agent.directory)
        delegation_text = self.delegation.pending_for_context(agent_id)

        # Identity preamble — WHO is planning. Without this, monthly and
        # weekly plans are generated by a faceless "autonomous agent in an
        # organisation" (the system prompt promises an identity in the
        # context but these horizons never supplied one), so every agent
        # converges on the LLM's default org fantasy — task-routing
        # protocols, recovery playbooks, validation harnesses — regardless
        # of role. The daily path already prepends identity via
        # build_plan_context; monthly/weekly must too, or the monoculture
        # cascades down through cascade_context into every daily plan.
        identity_preamble = _identity_to_context(identity)

        # Monthly plan (generated on first wake of the month)
        if planner.needs_monthly_plan():
            monthly_ctx = await build_monthly_context(
                agent_id,
                self.memory,
                goals_context=self._goals_context(agent_id),
            )
            monthly_ctx = identity_preamble + "\n\n---\n\n" + monthly_ctx
            monthly_ctx += self._horizon_planning_context(agent)
            await self._conscious_plan(
                agent,
                identity,
                monthly_ctx,
                MONTHLY_PROMPT,
                call_type="plan_monthly",
                on_success=lambda text: planner.save_monthly(text),
            )
            logger.info(f"Agent {agent_id} created monthly plan")

        # Weekly plan (generated on first wake of the week)
        if planner.needs_weekly_plan():
            weekly_ctx = await build_weekly_context(
                agent_id,
                self.memory,
                monthly_plan=planner.store.current_monthly(),
                previous_weekly=planner.store.previous_weekly(),
                delegation_context=delegation_text,
            )
            weekly_ctx = identity_preamble + "\n\n---\n\n" + weekly_ctx
            weekly_ctx += self._horizon_planning_context(agent)
            await self._conscious_plan(
                agent,
                identity,
                weekly_ctx,
                WEEKLY_PROMPT,
                call_type="plan_weekly",
                on_success=lambda text: planner.save_weekly(text),
            )
            logger.info(f"Agent {agent_id} created weekly plan")

        # Daily plan (every wake)
        yesterday_journal = ""
        journal_dir = agent.directory / "journal"
        if journal_dir.is_dir():
            journals = sorted(journal_dir.glob("*.md"), reverse=True)
            if journals:
                yesterday_journal = journals[0].read_text(encoding="utf-8")[:300]

        daily_ctx = await build_daily_context(
            agent_id,
            self.memory,
            weekly_plan=planner.store.current_weekly(),
            yesterday_reflection=yesterday_journal,
            delegation_context=delegation_text,
        )

        # Build full context: identity + messages + org + plan cascade + daily context
        context = await self.context_builder.build_plan_context(agent, identity, messages)

        # THE BRAKE goes first — before any accelerator. Reckon with what you've
        # already done and your own unfinished part, so the chase/reply pressure
        # below is reasoned past, not obeyed reflexively.
        brake_ctx = self._calculated_action_context(agent)
        if brake_ctx:
            context = context + "\n\n---\n\n" + brake_ctx

        # Reality check — pull felt confidence toward outcomes (mutates
        # emotions.json) and surface why, so a busy day isn't mistaken for a
        # good one while real work sits unresolved.
        drag_ctx = self._apply_reality_drag(agent)
        if drag_ctx:
            context = context + "\n\n---\n\n" + drag_ctx

        # Standing orders outrank everything below — durable prohibitions
        # that never self-resolve; a plan must be drawn INSIDE them.
        orders_ctx = self._standing_orders_context(agent)
        if orders_ctx:
            context = context + "\n\n---\n\n" + orders_ctx

        # Directives from above / company missions go FIRST — top of mind,
        # above her own plan (the salience she doesn't choose to feel).
        await self._ground_inbox(agent)
        await self._refresh_team_truth(agent)
        await self._ground_directives(agent)
        directive_ctx = self._directive_salience_context(agent)
        if directive_ctx:
            context = context + "\n\n---\n\n" + directive_ctx

        # For a manager, ensuring the TEAM delivers sits right below the asks
        # from above — the downward mirror, ABOVE her own promises, so stewarding
        # the org isn't buried under her personal deadlines or upward reporting.
        truth_ctx = self._team_truth_context(agent)
        if truth_ctx:
            context = context + "\n\n---\n\n" + truth_ctx
        reports_ctx = self._reports_commitment_context(agent)
        if reports_ctx:
            context = context + "\n\n---\n\n" + reports_ctx
        unverified_ctx = self._unverified_context(agent)
        if unverified_ctx:
            context = context + "\n\n---\n\n" + unverified_ctx
        statements_ctx = self._statements_context(agent)
        if statements_ctx:
            context = context + "\n\n---\n\n" + statements_ctx
        held_ctx = self._held_mail_context(agent)
        if held_ctx:
            context = context + "\n\n---\n\n" + held_ctx
        meter_ctx = self._model_meter_context(agent)
        if meter_ctx:
            context = context + "\n\n---\n\n" + meter_ctx
        floor_ctx = self._factory_context(agent)
        if floor_ctx:
            context = context + "\n\n---\n\n" + floor_ctx
        known_ctx = self._known_work_context(agent)
        if known_ctx:
            context = context + "\n\n---\n\n" + known_ctx
        stages_ctx = self._stages_context(agent)
        if stages_ctx:
            context = context + "\n\n---\n\n" + stages_ctx

        # The org head's periodic consultation with the owner — pull the
        # leadership's strategy/roadmap material, put it in front of the
        # founder for feedback. Upward substance, not upward status.
        brief_ctx = self._founder_brief_context(agent)
        if brief_ctx:
            context = context + "\n\n---\n\n" + brief_ctx

        # The agent's own commitments — promises she's made, with their
        # deadlines and how pressing each is right now.
        commit_ctx = self._commitment_salience_context(agent)
        if commit_ctx:
            context = context + "\n\n---\n\n" + commit_ctx

        # Promises that no longer fit normal hours but overtime still lands —
        # force the explicit push/renegotiate/escalate choice, never a bare
        # "not enough time" complaint.
        overtime_ctx = self._overtime_decision_context(agent)
        if overtime_ctx:
            context = context + "\n\n---\n\n" + overtime_ctx

        # Things she's waiting on that are now due + silent — chase them.
        self._resolve_expectations_from_inbox(agent)
        expect_ctx = self._expectation_salience_context(agent)
        if expect_ctx:
            context = context + "\n\n---\n\n" + expect_ctx

        if self.org:
            org_text = self.org.org_context_for(agent_id)
            if org_text:
                context = context + "\n\n---\n\n" + org_text
        inactive_ctx = self._inactive_context(agent)
        if inactive_ctx:
            context = context + "\n\n---\n\n" + inactive_ctx

        cascade = planner.cascade_context()
        if cascade:
            context = context + "\n\n---\n\n" + cascade

        context = context + "\n\n---\n\n" + daily_ctx

        # Inject any pending inbound hooks
        hook_context = self.hook_router.pending_context(agent_id)
        if hook_context:
            context = context + "\n\n---\n\n" + hook_context
        # Consume the hooks (they've been injected into the plan context)
        self.hook_router.pending_for(agent_id)

        # Reality gap first: after a long offline stretch everything the agent
        # remembers about current state is stale — the epistemic frame must be
        # in place before any block invites it to reason about the world.
        stale_ctx = self._staleness_context(agent)
        if stale_ctx:
            context = context + "\n\n---\n\n" + stale_ctx
        # Grounded work: only claim work you could actually fetch the data for;
        # a gap is a request to your manager, never an invented result.
        ground_ctx = self._grounded_work_context(agent)
        if ground_ctx:
            context = context + "\n\n---\n\n" + ground_ctx
        # Inject the agent's email inbox (delivered by the node from HQ).
        cap_ctx = self._email_capability_context(agent)
        if cap_ctx:
            context = context + "\n\n---\n\n" + cap_ctx
        email_ctx = self._email_inbox_context(agent)
        if email_ctx:
            context = context + "\n\n---\n\n" + email_ctx
        # GitHub feedback on her own PRs/issues — durable, so an approval or CI
        # failure stays salient until the thread lands (not read-once). Comes
        # after the inbox pass above, which records the just-arrived ones.
        gh_ctx = self._github_feedback_context(agent)
        if gh_ctx:
            context = context + "\n\n---\n\n" + gh_ctx
        # Apply the affective hit from any feedback the inbox pass just
        # classified — criticism stings, praise steadies (Phase 2 drain).
        await self._drain_feedback(agent)
        # Inject the company directory (GAL) so the agent knows who exists
        # and how to reach them.
        dir_ctx = self._directory_context(agent)
        if dir_ctx:
            context = context + "\n\n---\n\n" + dir_ctx

        # Inject the humans on the team (delivered by the node from HQ) so
        # agents know which colleagues are people and work with them async.
        people_ctx = self._people_context(agent)
        if people_ctx:
            context = context + "\n\n---\n\n" + people_ctx

        # Inject the document store: how to save docs + the docs shared
        # with this agent (delivered by the node from HQ's store).
        doc_cap = self._documents_capability_context(agent)
        if doc_cap:
            context = context + "\n\n---\n\n" + doc_cap
        doc_ctx = self._documents_context(agent)
        if doc_ctx:
            context = context + "\n\n---\n\n" + doc_ctx

        # Plugin-contributed context (e.g. Myelin cognitive state:
        # internal state, expertise, conditioning, pending intentions).
        plugin_ctx = self.plugin_manager.collect_context(agent_id)
        if plugin_ctx:
            context = context + "\n\n---\n\n" + plugin_ctx

        # Validate context belongs to this agent
        self.session_manager.validate_agent(agent_id, context)

        # Generate daily plan
        await self._conscious_plan(
            agent,
            identity,
            context,
            DAILY_PROMPT,
            call_type="plan",
            on_success=lambda text: agent.set_plan(text),
        )
        self._strike_non_tasks(agent)
        self._strike_tasks_for_inactive(agent)
        self._strike_phantom_refs(agent)
        self._strike_settled_refs(agent)
        self._strike_under_standing_orders(agent)
        self._scaffold_stations_from_plan(agent)
        self._last_plan_ts[agent_id] = time.time()
        logger.info(f"Agent {agent_id} has planned their day")

        agent.transition(AgentState.EXECUTING)
        self._emit("agent.wake", agent_id=agent_id, state=agent.state.value)
        await self.plugin_manager.dispatch_wake(agent_id, agent)
        return agent

    # ------------------------------------------------------------------
    # Pre-sleep journal ritual + paced identity synthesis
    # ------------------------------------------------------------------

    _MOOD_DIMS = ("satisfaction", "frustration", "curiosity", "confidence", "caution")

    def _read_emotion(self, agent: Agent) -> dict[str, float]:
        """Read the agent's current felt state from today/emotions.json."""
        import json

        try:
            raw = agent.read_today("emotions.json")
            data = json.loads(raw) if raw else {}
            return {k: float(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except (ValueError, TypeError, OSError):
            return {}

    @staticmethod
    def _mood_label(e: dict[str, float]) -> str:
        if not e:
            return "steady"
        sat, fru = e.get("satisfaction", 0.0), e.get("frustration", 0.0)
        cur, con = e.get("curiosity", 0.0), e.get("confidence", 0.0)
        if fru > 0.5 and con < 0.4:
            return "drained and unsettled"
        if sat > 0.5 and con > 0.5:
            return "accomplished and assured"
        if cur > 0.5 and sat < 0.4:
            return "curious but unsatisfied"
        if fru > 0.5:
            return "frustrated"
        if con > 0.5:
            return "confident"
        if cur > 0.5:
            return "engaged and curious"
        if sat > 0.5:
            return "satisfied"
        return "steady"

    def _render_mood(self, e: dict[str, float]) -> str:
        if not e:
            return "(no emotion reading)"
        dims = " · ".join(f"{k.capitalize()} {e[k]:.2f}" for k in self._MOOD_DIMS if k in e)
        return f"{self._mood_label(e)} — {dims}"

    async def _session_reflection(
        self,
        agent: Agent,
        day_summary: str,
        emotion: dict[str, float],
    ) -> str:
        """Short, first-person note for the pre-sleep ritual.

        This is a lifecycle ritual (part of clocking off), not competing
        task work — so it is NOT hard-gated on the consciousness budget
        (which previously made it silently lose the budget race and fall
        back to bare stats). It's a single cheap call per sleep; usage is
        still accounted. Best-effort — returns '' only on real failure (the
        journal then still records felt state + the stats summary)."""
        if not self._running:
            # The fabric is stopping (hot-patch, reload): this is not the end
            # of anyone's day. The filing happens; the note does not — five
            # 'my session has ended' asks per restart were the single largest
            # line on the meter today (2026-11-06: reflect 4 of cto's 8 asks).
            return ""
        try:
            context = _identity_to_context(agent.read_all_identity())
            outcomes = self._outcomes_today_line(agent)
            self._meter_model_call(agent, "reflect")
            asks = _mm.read(agent.directory).get("count") or 0
            prompt = (
                "Your work session has ended. In 2-4 short sentences, reflect "
                "personally and honestly — not on what you did, but on what the "
                f"world got from you: {outcomes or 'nothing confirmed by the world yet'}. "
                "What did you only claim, chase or file? What would have moved the "
                "company's scoreboard? "
                + (f"It took {asks} model asks today. " if asks else "")
                + f"Your current felt state is: {self._render_mood(emotion)}. Write in "
                "the first person; keep it brief."
            )
            resp = await self.consciousness.think(
                agent_id=agent.id,
                context=context,
                prompt=prompt,
                priority=Priority.NORMAL,
                # Qwen3.6 is a reasoning model — a small budget is consumed
                # entirely by hidden <think> and returns empty visible
                # content (finish_reason=length). Give room to think AND
                # write the short reflection.
                max_tokens=1200,
                metadata={"call_type": "reflect"},
            )
            self._meter_tokens(agent, "reflect", resp)
            agent.spend_consciousness()  # account for the call (non-blocking)
            return (resp.content or "").strip()
        except Exception:
            logger.debug("session reflection failed for %s", agent.id, exc_info=True)
            return ""

    def _outcomes_today_line(self, agent: Agent) -> str:
        """What the world confirmed from this agent in the last day, from the
        node's outcome ledger (``<agent>/outcomes.json``: kind / title / ref /
        at, written by the node, never by the agent) — '' when none. The
        reflection is asked against this, not against the agent's own account."""
        try:
            raw = json.loads((agent.directory / "outcomes.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        cutoff = time.time() - 86400
        got: list[str] = []
        lost: list[str] = []
        for e in raw if isinstance(raw, list) else []:
            if not isinstance(e, dict) or float(e.get("at") or 0) < cutoff:
                continue
            kind = str(e.get("kind") or "")
            what = str(e.get("title") or e.get("ref") or "")[:60]
            (lost if "rejected" in kind else got).append(f"{kind.replace('_', ' ')}: {what}")
        parts = []
        if got:
            parts.append("confirmed — " + "; ".join(got[:5]))
        if lost:
            parts.append("rejected — " + "; ".join(lost[:3]))
        return ". ".join(parts)

    def _world_verdicts_context(self, agent: Agent) -> str:
        """What the node judged in the last day, for the hands doing the work.
        The session is where the ledger gets written by hand — on 2026-11-07
        the CTO's sessions set ``accepted_by`` to her own login three times
        (01:02, 10:54, 11:55) and never saw the three rejections that
        followed, because the session brief carried none of them. The
        rejections, with their reasons, and the rule they come from."""
        line = self._outcomes_today_line(agent)
        try:
            raw = json.loads((agent.directory / "outcomes.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = []
        cutoff = time.time() - 86400
        reasons: list[str] = []
        for e in raw if isinstance(raw, list) else []:
            if not isinstance(e, dict) or float(e.get("at") or 0) < cutoff:
                continue
            if "rejected" in str(e.get("kind") or "") and e.get("detail"):
                reasons.append(f"- {str(e.get('title') or '')[:60]}: {str(e.get('detail'))[:160]}")
        if not line and not reasons:
            return ""
        out = ["## What the world has judged (last 24h, written by the node — not by you)"]
        if line:
            out.append(line)
        if reasons:
            out.append("Rejected, and why:")
            out.extend(reasons[:4])
        out.append(
            "A delivery is accepted by your leader through the fabric, never by you: "
            "writing accepted_by, accepted_at or status=delivered into commitments.json "
            "by hand is a claim the node rejects and pays negative. Evidence is what "
            "the node can see — a merged PR, a URL that answers, a stamped send."
        )
        return "\n".join(out)

    def _write_session_journal(
        self,
        agent: Agent,
        day_summary: str,
        emotion: dict[str, float],
        note: str,
    ) -> None:
        """Append a timestamped pre-sleep entry to today's journal."""
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        section = (
            f"\n\n## {now.strftime('%Y-%m-%d %H:%M')} — pre-sleep reflection\n\n"
            f"**How I feel:** {self._render_mood(emotion)}\n\n"
            f"{note or day_summary}\n"
        )
        path = agent.journal_path(now)
        try:
            existing = (
                path.read_text(encoding="utf-8")
                if path.exists()
                else f"# Journal — {now.strftime('%Y-%m-%d')}\n"
            )
            path.write_text(existing + section, encoding="utf-8")
        except OSError:
            logger.debug("could not write session journal for %s", agent.id)

    async def _frontier_identity_reflect(self, prompt: str) -> str | None:
        """Run the identity rewrite through the frontier model (the ``claude``
        CLI on the subscription), not the local model.

        Reconciling a stale belief against tested reality — "my identity says X,
        reality says not-X, so remove X" — is a reasoning step the local model
        is not reliable at (it copied the probe in verbatim while keeping the
        contradiction). Identity regen is once-per-agent-per-day, so the volume
        is bounded. Returns None on ANY failure (binary/auth/timeout) so the
        caller falls back to local reflection and regen never breaks.
        """
        try:
            from cortiva.skills.claude_code_deep_think.wrapper import deep_think

            # claude -p is an agentic CLI: without this it returns commentary
            # ("I've drafted the new identity, needs your approval…") or tries to
            # act, instead of emitting the document. Constrain it to return ONLY
            # the rewritten identity + day report, as plain text.
            constrained = (
                prompt + "\n\n---\n\n## OUTPUT FORMAT (strict)\n"
                "Output ONLY the rewritten identity.md document — nothing else. "
                "No preamble, no explanation, no commentary, no day report, no "
                "closing remarks, and do NOT ask for approval. Do NOT use any "
                "tools or write any files. Your entire response IS the new "
                "identity.md, starting with its first heading."
            )
            res = await asyncio.to_thread(
                lambda: deep_think(
                    constrained,
                    timeout_s=240.0,
                    extra_args=["--model", "opus", "--max-turns", "1"],
                )
            )
            return res.text
        except Exception:
            logger.warning(
                "Frontier identity reflect unavailable; regen falls back to local",
                exc_info=True,
            )
            return None

    def _identity_regen_due(self, agent: Agent) -> bool:
        """True at most once per calendar day — so frequent sleeps don't
        churn the Living Summary."""
        from datetime import UTC, datetime

        marker = agent.directory / ".last_identity_regen"
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        try:
            if marker.exists() and marker.read_text(encoding="utf-8").strip() == today:
                return False
        except OSError:
            pass
        return True

    def _mark_identity_regen(self, agent: Agent) -> None:
        from datetime import UTC, datetime

        try:
            (agent.directory / ".last_identity_regen").write_text(
                datetime.now(UTC).strftime("%Y-%m-%d"),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _in_sleep_gap(self, agent_id: str, now: Any) -> bool:
        """True if *now* falls in a scheduled sleep gap for this agent — past
        a sleep time and before the following wake — i.e. it should be asleep.

        Uses the same UTC time basis as the scheduler. A 10-minute grace past
        the sleep boundary avoids racing the normal sleep tick.
        """
        sched = self.scheduler.get_schedule(agent_id)
        if sched is None:
            return False
        sleep_mins = [
            h * 60 + m for e in sched.entries if e.action == "sleep" for (h, m) in e.times
        ]
        wake_mins = [h * 60 + m for e in sched.entries if e.action == "wake" for (h, m) in e.times]
        if not sleep_mins:
            return False
        now_min = now.hour * 60 + now.minute
        for s in sleep_mins:
            if s + 10 <= now_min:  # past this sleep boundary (with grace)
                next_wake = min((w for w in wake_mins if w > s), default=24 * 60)
                if now_min < next_wake:
                    return True
        return False

    def _reconcile_orphaned_sessions(self) -> None:
        """Close timesheet sessions left open by a crash/restart.

        After a restart an agent comes up SLEEPING but may have an open
        work session (clocked in, never clocked out) from before the
        restart. Without this it's silently dropped on the next wake with no
        journal and no clock-off (this is what stranded the CEO on
        2026-06-07). Here we write a brief pre-sleep journal note and clock
        the session out, so no shift is ever lost to a restart.
        """
        for agent_id, agent in self.agents.items():
            try:
                today = self.timesheet_manager.get(agent_id).today()
                entries = getattr(today, "entries", [])
                if not any(e.sleep_time is None for e in entries):
                    continue
                emotion = self._read_emotion(agent)
                self._write_session_journal(
                    agent,
                    "Session interrupted by a node restart — recovered and closed.",
                    emotion,
                    "My last work session was cut short by a restart before I "
                    "could clock off. Closing it out; fresh start next shift.",
                )
                self.timesheet_manager.clock_out(agent_id)
                logger.info("Reconciled orphaned session for %s", agent_id)
            except Exception:
                logger.debug(
                    "Could not reconcile session for %s",
                    agent_id,
                    exc_info=True,
                )

    async def sleep(self, agent_id: str) -> Agent:
        """Put an agent to sleep after reflection."""
        agent = self.get_agent(agent_id)

        if agent.state == AgentState.EXECUTING:
            agent.transition(AgentState.REFLECTING)
        elif agent.state == AgentState.REPLANNING:
            agent.transition(AgentState.REFLECTING)

        if agent.state == AgentState.REFLECTING:
            # Persist final plan state
            self._write_plan(agent)

            day_summary = ContextBuilder.build_day_summary(agent)
            emotion = self._read_emotion(agent)

            # Ritual before EVERY sleep: a short, timestamped journal entry
            # recording what the session held and HOW THE AGENT FELT. With
            # shift/optimisation-driven sleeps an agent may clock off several
            # times a day, so each clock-off leaves its own dated note — a
            # felt timeline to reflect on later, not one fragile end-of-day
            # entry that's lost if the cycle is interrupted.
            session_note = await self._session_reflection(
                agent,
                day_summary,
                emotion,
            )
            self._write_session_journal(agent, day_summary, emotion, session_note)

            # Heavier identity synthesis (Living Summary rewrite) is paced to
            # ~once a day, so sleeping every few hours doesn't churn who the
            # agent is. When due, it regenerates from accumulated experience,
            # including the day's session notes. Not while the fabric is
            # stopping: a restart is not the end of anyone's day, and the
            # rewrite it started was still being read by the model, for a
            # process that had exited, fourteen minutes into the next fabric's
            # life (Mini-2, 2026-12-15).
            if not getattr(self, "_stopping", False) and self._identity_regen_due(agent):
                can_reflect = False
                approval = None
                if self.budget_manager:
                    approval = self.budget_manager.request_budget(agent_id, "normal")
                    can_reflect = approval.approved
                else:
                    can_reflect = agent.spend_consciousness()
                if can_reflect:
                    # The rewrite is a ritual of the day's end, not a condition
                    # of it. A rewrite that raised left its member REFLECTING,
                    # a state nothing cycles and nothing wakes: one by one the
                    # whole team stopped there and stayed for two days (Mini-2,
                    # 2026-12-13). A failed rewrite is tried again at the next
                    # sleep, and the member sleeps as they are.
                    rewritten = True
                    try:
                        raw = await self.living_summary.regenerate(
                            agent,
                            day_summary,
                            ground_truth="",
                            frontier_reflect=self._frontier_identity_reflect,
                        )
                    except Exception as exc:
                        rewritten = False
                        raw = None
                        logger.warning(
                            "Agent %s sleeps as they are: the Living Summary rewrite failed (%s: %s)",
                            agent_id,
                            type(exc).__name__,
                            exc,
                        )
                    if rewritten and self.budget_manager and approval and approval.backend:
                        self.budget_manager.record_usage(
                            agent_id,
                            approval.backend,
                            0,
                            0,
                        )
                        agent.spend_consciousness()
                    new_identity, _ = split_identity_and_day_report(raw or "")
                    if new_identity:
                        # Archive the outgoing identity first — the
                        # rewrite is a lossy compression; without the
                        # archive a bad regeneration is unrecoverable.
                        agent.archive_identity("identity")
                        agent.write_identity("identity", new_identity)
                    if rewritten:
                        self._mark_identity_regen(agent)
                        logger.info(f"Agent {agent_id} synthesised Living Summary (daily)")

            # (Procedures removed 2026-06-16 — agents have Role &
            # Responsibilities + judgment, no self-written rulebook to
            # reconcile. The phantom-procedure failure mode it guarded against
            # can't recur: there's no procedures.md to harbour a stale workaround.)
            try:
                pass
            except Exception:
                logger.debug(
                    "Procedure reconcile failed for %s",
                    agent.id,
                    exc_info=True,
                )

        # Final runtime state persistence before clearing
        agent.persist_runtime_state()
        agent.clear_plan()
        agent.transition(AgentState.SLEEPING)

        # Clock out and end conversation session
        self.timesheet_manager.clock_out(
            agent_id,
            tasks_completed=agent.tasks_completed_today,
            tasks_escalated=agent.tasks_escalated_today,
            consciousness_calls=agent.consciousness_budget_used,
        )
        self.session_manager.end(agent_id)
        self.isolation.cleanup(agent_id)

        self._emit("agent.sleep", agent_id=agent_id, state=agent.state.value)
        await self.plugin_manager.dispatch_sleep(agent_id)
        logger.info(f"Agent {agent_id} is now sleeping")
        return agent

    # ----- The Cycle -----

    async def cycle(self, agent_id: str) -> dict[str, Any]:
        """
        Run one plan-execute-replan iteration for an agent.

        Processes one task per call to keep the heartbeat responsive.
        """
        agent = self.get_agent(agent_id)

        if agent.state not in (AgentState.EXECUTING, AgentState.REPLANNING):
            raise ValueError(f"Agent {agent_id} not in executable state: {agent.state.value}")

        # Re-activate any tasks that have been approved since last cycle
        self._check_approved_tasks(agent)

        # Reap any detached dev sessions that finished since the last cycle —
        # the agent applies its own completed work here (single-threaded), so
        # the off-heartbeat session never races its task queue.
        await self._reap_dev_sessions(agent)

        # Plugins observe the start of every cycle (cognitive pacing,
        # time-passage drift, etc.).
        await self.plugin_manager.dispatch_cycle(agent_id)

        result: dict[str, Any] = {
            "agent_id": agent_id,
            "action": "idle",
            "conscious_call": False,
            "task": None,
            "all_tasks_complete": False,
        }

        # Check for messages
        messages: list[Any] = []
        if self.channel:
            messages = await self.channel.receive(agent_id)
        chat_in = self._chat_intake(agent)
        if chat_in:
            # A colleague is waiting on this: it is input the checklist must
            # meet now, whatever the other triggers say.
            messages = list(messages or []) + chat_in
            agent._adjust_pending = list(getattr(agent, "_adjust_pending", None) or [])

        # A wake with new input deferred its adjustment to here: the one
        # model ask it needs, admitted like any cycle and bounded by the
        # cycle guard, never inside the heartbeat.
        pending = getattr(agent, "_adjust_pending", None)
        if pending is not None:
            agent._adjust_pending = None
            await self._replan(agent, list(pending) + list(messages or []))
            result["action"] = "adjusted"
            result["conscious_call"] = True
            return result

        # Check replan triggers
        if await self._should_replan(agent, messages):
            await self._replan(agent, messages)
            result["action"] = "replanned"
            result["conscious_call"] = True
            return result

        # Agent decides what to work on next: after any look a colleague's
        # finished work is waiting on.
        task = self._longest_owed_review(agent) or agent.next_task()
        if task is None:
            # Queue cleared — but "finished the list" is NOT "done for the day".
            # A capable colleague who's cleared their plate looks for the next
            # valuable thing (boredom is where good work starts), rather than
            # sitting inert for hours burning a shift. Run a THROTTLED proactive
            # reassess that can pull in inbox work or start something worthwhile;
            # if there's genuinely nothing, it stays quietly idle and the
            # exhaustion wind-down ends the day. This is the fix for agents
            # clocking hours with zero consciousness calls.
            reassessed = await self._idle_reassess(agent, messages)
            result["action"] = "reassessed_idle" if reassessed else "idle"
            result["conscious_call"] = reassessed
            result["all_tasks_complete"] = agent.task_queue.all_done() if agent.task_queue else True
            return result

        # Execute the task (with capacity tracking)
        self.capacity_tracker.task_started(agent_id, task.id)
        await self._execute_task(agent, task, messages)
        self.capacity_tracker.task_finished(agent_id, task.id)
        result["action"] = "executed_task"
        result["task"] = task.description
        result["conscious_call"] = True

        # Write updated plan and runtime state to disk
        self._write_plan(agent)
        agent.persist_runtime_state()
        self._emit(
            "task.complete",
            agent_id=agent_id,
            task=task.description,
            status=task.status,
        )

        return result

    async def _execute_task(self, agent: Agent, task: Task, messages: list[Any]) -> None:
        """Execute a single task via routine or consciousness."""
        # A check already made and recorded is not made again. A fabric
        # restarted while a session was still open handed one member the
        # same check ten minutes after they had recorded it (Mini-2,
        # 3 Dec 2026).
        if self._check_already_recorded(agent, task):
            task.status = "done"
            task.outcome = "already recorded on the way to the end"
            logger.info("Stages: %s has already recorded: %s", agent.id, task.description[:60])
            return
        # Check execution policy before starting
        policy_result = self.policy_manager.check_action(agent.id, task.description)
        if policy_result.denied:
            agent.fail_task(task, f"Policy denied: {policy_result.reason}")
            logger.warning(
                "Agent %s task blocked by policy: %s — %s",
                agent.id,
                task.description,
                policy_result.reason,
            )
            self._emit(
                "policy.denied",
                agent_id=agent.id,
                task=task.description,
                reason=policy_result.reason,
            )
            return

        if policy_result.needs_approval:
            approver = "human"
            if self.org:
                approver = self.org.approver_for(agent.id)
            self.approval_queue.submit(
                agent_id=agent.id,
                task_description=task.description,
                policy_rule=policy_result.matched_rule,
                approver_id=approver,
            )
            # Notify the approver via channel
            if self.channel and approver != "human":
                try:
                    await self.channel.send(
                        sender="cortiva-fabric",
                        recipient=approver,
                        content=(f"Approval needed: {agent.id} wants to: {task.description}"),
                    )
                except Exception:
                    pass  # don't block on notification failure
            logger.info(
                "Agent %s task requires approval from %s: %s",
                agent.id,
                approver,
                task.description,
            )
            self._emit(
                "approval.requested",
                agent_id=agent.id,
                task=task.description,
                approver=approver,
            )
            agent.defer_task(task, f"Awaiting approval: {policy_result.reason}")
            return

        task.status = "in_progress"

        if self.budget_manager:
            self.budget_manager.record_task_attempt(agent.id)

        # Compute familiarity signal from memory and accumulate for persistence
        familiarity = await self.familiarity_engine.assess(agent.id, task.description)
        try:
            await self._execute_task_inner(
                agent,
                task,
                messages,
                familiarity,
            )
        finally:
            # Every exit path (terminal, routine, consciousness,
            # deferral) feeds the emotion engine — this is what makes
            # the mood grid live state instead of soul.md constants.
            self._record_task_emotions(agent, task, familiarity)
            # Then tell plugins how the task ended. Fires AFTER the
            # emotion write so a plugin reading today/emotions.json
            # sees the state that includes this task.
            try:
                if task.status == "done":
                    await self.plugin_manager.dispatch_task_complete(
                        agent.id,
                        task,
                        task.outcome or "",
                    )
                elif task.status == "exception":
                    await self.plugin_manager.dispatch_task_fail(
                        agent.id,
                        task,
                        task.error or "",
                    )
            except Exception:
                logger.debug(
                    "Plugin task dispatch failed for %s",
                    agent.id,
                    exc_info=True,
                )
            # Repeated-blocker tripwire: a task that keeps ending in exception is
            # a human problem. Count the signature and force an escalation once
            # it recurs past the threshold — so the agent stops silently
            # re-failing on the same wall.
            if task.status == "exception":
                try:
                    self._check_blocker_tripwire(agent, task)
                except Exception:
                    logger.debug(
                        "Blocker tripwire failed for %s",
                        agent.id,
                        exc_info=True,
                    )

    def _record_task_emotions(
        self,
        agent: Agent,
        task: Task,
        familiarity: Any,
    ) -> None:
        """Derive emotions from the task outcome and update the agent's
        rolling emotional state (persisted to today/emotions.json for
        the heartbeat → HQ mood grid). Never raises — emotional
        bookkeeping must not break execution."""
        try:
            if task.status == "in_progress":
                return  # deferred to approval queue etc. — no outcome yet
            modifiers = parse_persona_modifiers(agent.read_identity("soul"))
            dims = derive_emotions(
                signals_from_task(task, familiarity),
                modifiers,
            )
            current = self._emotional_states.get(agent.id)
            state = blend_emotions(current, dims) if current is not None else dims
            self._emotional_states[agent.id] = state
            agent.write_today(
                EMOTIONS_FILENAME,
                json.dumps(state.to_dict(), indent=2),
            )
        except Exception:
            logger.debug(
                "Emotion bookkeeping failed for %s",
                agent.id,
                exc_info=True,
            )

    def _blend_into_emotions(self, agent: Agent, new: EmotionDimensions) -> None:
        """Blend a non-task EmotionDimensions into the rolling emotions.json.

        The task path (_record_task_emotions) used to be the only writer; the
        exteroceptive paths (feedback, reality drag) write here too, so the
        world's response moves the same needle the agent's own execution does.
        """
        try:
            current = self._emotional_states.get(agent.id)
            if current is None:
                current = EmotionDimensions.from_dict(self._read_emotion(agent))
            state = blend_emotions(current, new)
            self._emotional_states[agent.id] = state
            agent.write_today(EMOTIONS_FILENAME, json.dumps(state.to_dict(), indent=2))
        except Exception:
            logger.debug("emotion blend failed for %s", agent.id, exc_info=True)

    async def _record_feedback_emotions(
        self, agent: Agent, signal: FeedbackSignal, entity_id: str = ""
    ) -> None:
        """Apply one classified inbound feedback signal to the agent's affect.

        Feeds BOTH the felt emotions (emotions.json, via the persona-scaled
        mapping) and neurochemistry (via the cognition feedback hook — the same
        ``dispatch_hook`` path the directive arousal uses). This is the entry
        point the valence-extraction pass calls; it is the missing path by which
        a founder's criticism actually lands. Never raises."""
        try:
            modifiers = parse_persona_modifiers(agent.read_identity("soul"))
            self._blend_into_emotions(agent, emotions_from_feedback(signal, modifiers))
            await self.plugin_manager.dispatch_hook(
                agent.id,
                "feedback",
                {
                    "valence": signal.valence,
                    "authority_weight": signal.authority_weight,
                    "severity": signal.severity,
                    "entity_id": entity_id,
                },
            )
        except Exception:
            logger.debug("feedback emotion failed for %s", agent.id, exc_info=True)

    def _ingest_feedback(
        self,
        agent: Agent,
        priority: list[dict],
        normal: list[dict],
        authority: dict[str, str],
    ) -> None:
        """Classify newly-seen inbound mail for valence into the DURABLE feedback
        register (Phase 2 + 4 — the extractor that makes feedback FIRE and KEEP
        weighing).

        Pass-1 deterministic classification (model-free, inline-safe). Neutral
        mail is ignored, self-mail skipped, dedup by email_id. Entries persist at
        ``<agent>/feedback.json`` — the AGENT ROOT, not ``today/`` which resets
        every wake — so a rebuke weighs for days (until the TTL ages it out),
        not hours. The async drain applies the one-time affective hit
        (``applied`` flag); the reality drag reads the open set every cycle.
        Never raises."""
        import json as _json
        from datetime import UTC, datetime

        msgs = list(priority) + list(normal)
        if not msgs:
            return

        def _addr(s: str) -> str:
            mm = re.search(r"[\w.+-]+@[\w.-]+", s or "")
            return mm.group(0).lower() if mm else (s or "").strip().lower()

        self_handle = str(agent.id).lower()
        path = agent.directory / "feedback.json"
        existing: list[dict] = []
        if path.exists():
            try:
                existing = _json.loads(path.read_text(encoding="utf-8")) or []
            except (ValueError, OSError):
                existing = []
        seen = {e.get("email_id") for e in existing}
        now = datetime.now(UTC).isoformat()
        added = False
        for m in msgs:
            frm = m.get("from", "")
            addr = _addr(frm)
            if not addr or self_handle in addr:
                continue  # ignore self-mail — no internal affect loops
            eid = str(m.get("email_id") or m.get("message_id") or m.get("subject", ""))[:200]
            if not eid or eid in seen:
                continue
            seen.add(eid)
            valence, severity, conf = classify_feedback(
                m.get("subject", ""), m.get("text") or m.get("body") or ""
            )
            if abs(valence) < 0.2 and severity < 0.4:
                continue  # neutral — no affect, but recorded as seen above
            aw = self._rank_weight_for(authority.get(addr, "")) if addr in authority else 0.3
            existing.append(
                {
                    "email_id": eid,
                    "from": frm,
                    "addr": addr,
                    "subject": str(m.get("subject", ""))[:120],
                    "valence": valence,
                    "severity": severity,
                    "authority_weight": aw,
                    "classifier_confidence": conf,
                    "opened_at": now,
                    "applied": False,
                }
            )
            added = True
        if added:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(_json.dumps(existing, indent=2), encoding="utf-8")
            except OSError:
                logger.debug("could not persist feedback.json for %s", agent.id, exc_info=True)

    def _open_feedback(self, agent: Agent) -> list[dict]:
        """Open (unexpired) feedback from the durable register; prunes items
        older than the TTL so a rebuke can't nag forever. Self-cleaning."""
        import json as _json
        from datetime import UTC, datetime

        path = agent.directory / "feedback.json"
        if not path.exists():
            return []
        try:
            items = _json.loads(path.read_text(encoding="utf-8")) or []
        except (ValueError, OSError):
            return []
        now = datetime.now(UTC)
        kept: list[dict] = []
        for e in items:
            try:
                opened = datetime.fromisoformat(str(e.get("opened_at")))
            except (ValueError, TypeError):
                opened = now
            if (now - opened).total_seconds() > self._FEEDBACK_TTL_DAYS * 86400:
                continue  # aged out
            kept.append(e)
        if len(kept) != len(items):
            try:
                path.write_text(_json.dumps(kept, indent=2), encoding="utf-8")
            except OSError:
                pass
        return kept

    async def _drain_feedback(self, agent: Agent) -> None:
        """Apply the one-time affective hit for any feedback not yet applied
        (async so the neuro hook can be awaited). Reads the durable register and
        marks entries ``applied`` — so the sting fires exactly once and survives
        a restart between ingest and drain."""
        import json as _json

        path = agent.directory / "feedback.json"
        if not path.exists():
            return
        try:
            items = _json.loads(path.read_text(encoding="utf-8")) or []
        except (ValueError, OSError):
            return
        changed = False
        for e in items:
            if e.get("applied"):
                continue
            sig = FeedbackSignal(
                valence=float(e.get("valence", 0.0)),
                severity=float(e.get("severity", 0.5)),
                authority_weight=float(e.get("authority_weight", 0.5)),
                classifier_confidence=float(e.get("classifier_confidence", 1.0)),
            )
            await self._record_feedback_emotions(agent, sig, entity_id=str(e.get("addr", "")))
            e["applied"] = True
            changed = True
        if changed:
            try:
                path.write_text(_json.dumps(items, indent=2), encoding="utf-8")
            except OSError:
                pass

    def _apply_reality_drag(self, agent: Agent) -> str:
        """Pull felt confidence toward reality, and surface why (Components C+E).

        Confidence must not sit at the ceiling on a busy day alone. This reads
        the agent's OWN open negative state — unmerged/criticised PRs, overdue
        commitments, unaddressed authority criticism — converts it to a bounded
        drag, blends it into emotions.json (so the dragged confidence is what
        surfaces), and returns an explainable block naming the cause. Returns
        "" when nothing is outstanding (no drag, no nag). Never raises."""
        from datetime import UTC, datetime

        try:
            drag = 0.0
            reasons: list[str] = []

            gh = self._open_github_feedback(agent)
            if gh:
                drag += min(0.3, 0.06 * len(gh))
                reasons.append(f"{len(gh)} PR/issue thread(s) on your own work still unresolved")

            # Overdue, undelivered commitments the agent OWES.
            overdue = 0
            try:
                from cortiva.core import commitments as _cm

                now = datetime.now(UTC)
                for c in _cm.load(agent.directory):
                    if getattr(c, "status", "open") in ("delivered", "withdrawn"):
                        continue
                    due = str(getattr(c, "due_at", "") or "")
                    try:
                        if due and datetime.fromisoformat(due) < now:
                            overdue += 1
                    except ValueError:
                        pass
            except Exception:
                overdue = 0
            if overdue:
                drag += min(0.3, 0.08 * overdue)
                reasons.append(f"{overdue} commitment(s) you owe are past due and undelivered")

            # Unaddressed criticism still weighing (durable register, authority-weighted).
            crit = [f for f in self._open_feedback(agent) if float(f.get("valence", 0)) < -0.2]
            if crit:
                sev = sum(
                    max(0.0, -float(f.get("valence", 0))) * float(f.get("authority_weight", 0.5))
                    for f in crit
                )
                drag += min(0.4, 0.15 * sev)
                reasons.append(
                    f"{len(crit)} piece(s) of critical feedback still weighing (unaddressed)"
                )

            drag = min(drag, DRAG_MAX)
            if drag <= 0.0 or not reasons:
                return ""

            self._blend_into_emotions(agent, reality_drag_dimensions(drag))

            lines = [
                "## 🪞 Reality check — your confidence answers to outcomes, not effort\n",
                "Your felt confidence has been pulled toward reality. This is NOT your "
                "task tally — it's work the world hasn't confirmed is good yet:\n",
            ]
            lines += [f"- {r}" for r in reasons]
            lines.append(
                "\nA busy day is not a good day until these land. Close them, or state "
                "plainly what you're stuck on — don't report success over open work."
            )
            return "\n".join(lines)
        except Exception:
            logger.debug("reality drag failed for %s", agent.id, exc_info=True)
            return ""

    async def _execute_task_inner(
        self,
        agent: Agent,
        task: Task,
        messages: list[Any],
        familiarity: Any,
    ) -> None:
        routine_assessment: dict[str, Any] | None = None
        signals = self._familiarity_signals.setdefault(agent.id, [])
        signals.append(
            {
                "task": task.description,
                "strength": familiarity.strength,
                "valence": familiarity.valence,
                "match_count": familiarity.match_count,
            }
        )
        agent.persist_familiarity(signals)

        # Hands-on tasks (coding, file ops, GitHub/wiki work) go to the
        # terminal agent BEFORE the routine gate. The routine layer can
        # only produce text: a "procedural" match marks the task done
        # without doing anything in the world, and "defer" kills it —
        # either way a task that needs side effects never reaches the
        # executor. (This is exactly how the CPO's GitHub inventory
        # sweep died as 'Routine deferred task' on 2026-06-06.)
        # The AR Scheduler's scheduling work is a THINKING action, not
        # hands-on terminal work — it's emitted as an optimize_schedule
        # reflection suffix on the consciousness path. Keep it off the
        # terminal even when the description trips a keyword like "run"
        # ("Run the optimiser..."), or the suffix is never parsed.
        _is_sched_action = agent.id in self.scheduling_authorised and any(
            k in task.description.lower() for k in ("optimis", "rota", "schedul")
        )
        # What she has already put into the world today, refreshed before
        # either execution path builds its prompt.
        await self._refresh_shipped_today(agent)
        # The factory floor first: work that matches a ready station the agent
        # wrote goes through its code — no model ask. A failure is an exception
        # on her pile, not a reason to think the task through by hand.
        if not _is_sched_action and await self._run_through_station(agent, task):
            return

        if self.terminal and not _is_sched_action and self._is_terminal_task(task.description):
            terminal_result = await self._execute_via_terminal(agent, task)
            if terminal_result is not None:
                return

        if self.routine and not _is_sched_action:
            # Ask the routine layer whether this can be handled procedurally.
            # Scheduling actions skip this: the routine layer can only
            # produce text, so it would defer/proceduralise the optimiser
            # invocation and the optimize_schedule suffix would never be
            # emitted on the consciousness path. (Same failure mode that
            # deferred the CPO's GitHub sweep — see the terminal note above.)
            # No procedural_index any more — agents don't keep a procedure
            # rulebook to pattern-match a task against. With an empty index the
            # routine layer never confidently "matches", so every task falls
            # through to consciousness and is actually reasoned, not rubber-
            # stamped done. (The cheap procedural short-circuit is gone by design.)
            routine_assessment = await self.routine.assess(
                agent_id=agent.id,
                task_description=task.description,
                procedural_index="",
                familiarity=familiarity,
            )
            action = routine_assessment.get("action", "escalate")

            # The routine gate must never KILL real work. Only a confident
            # procedural match short-circuits (handled cheaply). The middle
            # "defer" band (task is *somewhat* like a known procedure but not
            # confidently) previously became a "Routine deferred task"
            # exception — silently binning genuine work (it dropped the CPO's
            # GitHub sweep, the AR Scheduler's optimiser runs, and the CEO's
            # delegation/comms tasks, who then completed 0 tasks and felt it).
            # "defer" now falls through to consciousness like "escalate":
            # if it isn't confidently routine, the agent actually does it.
            # A procedural match only short-circuits for tasks with NO
            # deliverable. The routine layer produces text only — it can't send
            # the email or open the PR — so letting it "complete" a task that
            # names a deliverable is exactly the mark-done-without-doing bug
            # (#269). Deliverable tasks fall through to consciousness, which can
            # actually emit the side-effect.
            if action == "procedural" and not self._deliverable_named(task.description):
                task.status = "done"
                task.outcome = routine_assessment.get("result", "Completed procedurally")
                agent.tasks_completed_today += 1
                self._record_done(agent, task)
                return
            # "defer" and "escalate" (and procedural-but-deliverable) all fall
            # through to consciousness — the work gets done, never dropped.

        # Consciousness execution (budget-permitting)
        task_priority = (
            "critical" if task.priority >= 2 else "high" if task.priority >= 1 else "normal"
        )

        can_execute = False
        approval = None
        if self.budget_manager:
            approval = self.budget_manager.request_budget(agent.id, task_priority)
            can_execute = approval.approved
        else:
            can_execute = agent.spend_consciousness()

        if not can_execute:
            task.status = "exception"
            task.error = "Budget exhausted"
            assert agent.task_queue is not None
            agent.task_queue.exceptions.append(task)
            agent.tasks_escalated_today += 1
            logger.info(f"Agent {agent.id}: budget exhausted, deferring '{task.description}'")
            return

        identity = agent.read_all_identity()
        if identity.get("plan"):
            # At work on one thing: the head of the list, and how much more there is.
            identity["plan"] = agent.plan_in_view(open_limit=PLAN_VIEW_AT_WORK)
        context = await self.context_builder.build_execution_context(
            agent,
            identity,
            messages,
            task.description,
            assessment=routine_assessment,
        )

        # Inject session context (what the agent has done so far today)
        session_context = self.session_manager.render(agent.id)
        if session_context:
            context = context + "\n\n---\n\n" + session_context

        # If new mail landed while she's working (and only while working —
        # this runs in the cycle, i.e. when awake), surface it as a
        # NOTIFICATION, once per message. She chooses what to do: read it
        # fully, defer, or ignore. It never wakes her and never forces a
        # reaction.
        inbox_ctx = self._email_inbox_context(agent)
        if inbox_ctx:
            context = context + "\n\n---\n\n" + inbox_ctx

        # What the open directives actually point at — the same grounded
        # references the planner saw. Without this the executing session
        # (a Claude run with identity + task + recalled memories) re-asserted
        # the guessed version of an unreadable issue that the plan had just
        # agreed to ask about (CEO, 2026-11-05 21:51: "#228 (Homeschool
        # retirement) … Samantha is executing that independently").
        refs_ctx = self._directive_references_context(agent)
        if refs_ctx:
            context = context + "\n\n---\n\n" + refs_ctx
        shipped_ctx = self._shipped_today_context(agent)
        if shipped_ctx:
            context = context + "\n\n---\n\n" + shipped_ctx
        meter_ctx = self._model_meter_context(agent)
        if meter_ctx:
            context = context + "\n\n---\n\n" + meter_ctx
        floor_ctx = self._factory_context(agent)
        if floor_ctx:
            context = context + "\n\n---\n\n" + floor_ctx
        known_ctx = self._known_work_context(agent)
        if known_ctx:
            context = context + "\n\n---\n\n" + known_ctx
        stages_ctx = self._stages_context(agent)
        if stages_ctx:
            context = context + "\n\n---\n\n" + stages_ctx

        # Plugin-contributed per-task context (e.g. Myelin: inhibition
        # checks, outcome forecasts, emotional conditioning, matched
        # procedures for THIS task). Importance mirrors the memory-store
        # convention (5.0 baseline + priority) so risk gates scale
        # scrutiny to stakes.
        task_ctx = self.plugin_manager.collect_task_context(
            agent.id,
            task.description,
            importance=5.0 + task.priority,
        )
        if task_ctx:
            context = context + "\n\n---\n\n" + task_ctx

        # Tested reality at EXECUTION time — not just at planning (#282). The
        # decision to act/escalate is made HERE, and the session + inbox streams
        # above can carry a stale 'channel is down' framing (an old [Blocked]
        # thread, a prior confabulation, a colleague quoting it back). Without
        # the just-tested truth in the room, the model reasons from that
        # pollution and re-confabulates the blocker — which is exactly how a
        # corrected agent still emitted "outbound channel unavailable". The probe
        # is the antidote, placed LAST so it's the most salient thing read before
        cap_email = self._email_capability_context(agent)
        if cap_email:
            context = context + "\n\n---\n\n" + cap_email
        # Reality gap at execution too — the write-up is where stale memory
        # turns into a confident false report (#282 lesson: the anchor must be
        # in the room at the moment of the act).
        stale_ctx = self._staleness_context(agent)
        if stale_ctx:
            context = context + "\n\n---\n\n" + stale_ctx
        # Grounded work at execution too — the moment fabrication happens is
        # when the agent writes up what it "did"; the rule must be in the room.
        ground_ctx = self._grounded_work_context(agent)
        if ground_ctx:
            context = context + "\n\n---\n\n" + ground_ctx

        # Standing orders at execution time — the moment of acting is
        # exactly when a halted scope must be in the room.
        orders_ctx = self._standing_orders_context(agent)
        if orders_ctx:
            context = context + "\n\n---\n\n" + orders_ctx

        # Commitments at execution time too — the act of delivering (or
        # choosing coffee, or escalating) happens here, so the deadline a
        # promise carries must be in the room at the moment of acting.
        commit_ctx = self._commitment_salience_context(agent)
        if commit_ctx:
            context = context + "\n\n---\n\n" + commit_ctx

        # Execution is exactly where the overtime choice is made — the
        # `drink_coffee` suffix fires from this reply.
        overtime_ctx = self._overtime_decision_context(agent)
        if overtime_ctx:
            context = context + "\n\n---\n\n" + overtime_ctx

        # High-stakes deliberation (#270): for a critical / risk-laden task,
        # force a System-2 pass — reason through options, what could go wrong,
        # and the reversibility of each, THEN act — instead of reacting. This is
        # deliberation by reasoning in the same call, not a separate ML/RL
        # engine "playing out" actions: the model already holds the world model,
        # so we make it slow down and think before committing on the calls that
        # matter. Low-stakes tasks skip it and stay fast.
        deliberation = self._deliberation_context(task)
        if deliberation:
            context = context + "\n\n---\n\n" + deliberation

        # Validate context belongs to this agent
        self.session_manager.validate_agent(agent.id, context)

        prompt = f"Execute this task: {task.description}\n\nDescribe what you did and the outcome."
        owed = self._deliverable_named(task.description or "")
        if owed and "acknowledged — not done" in (task.description or ""):
            # Worked before, and still open: say what it is open for. An item
            # that comes back with no reason reads as the planner repeating itself.
            prompt += (
                f"\n\nYou worked on this before and it is still open because it says "
                f"'{owed}' and nothing went out from you that turn. It closes when that "
                "goes out in this turn: the email, message or document itself. If nothing "
                "is owed to anyone, say so in your outcome and reword or drop the item "
                "when you next update your list."
            )

        # Offer the agent its native tools (e.g. the rota optimiser for
        # scheduling-authorised agents). Function-calling is far more
        # reliable than coaxing a JSON suffix out of prose — the model
        # returns validated tool_calls we overlay onto the reflection.
        from cortiva.core.agent_tools import (
            apply_tool_calls_to_suffix,
            tools_for_agent,
        )

        agent_tools = tools_for_agent(
            agent.id,
            scheduling_authorised=self.scheduling_authorised,
            culture_authorised=self.culture_authorised,
            performance_authorised=self.performance_authorised,
            standing_order_authorised=self.standing_order_authorised,
        )

        self._meter_model_call(agent, "execute")
        self._note_context(agent, "execute", context)

        response = await self.consciousness.think(
            agent_id=agent.id,
            context=context,
            prompt=prompt,
            priority=Priority.HIGH if task.priority >= 1 else Priority.NORMAL,
            metadata={"call_type": "execute", "task_execution": True},
            tools=agent_tools or None,
        )
        self._meter_tokens(agent, "execute", response)

        # Record in session for continuity across tasks
        self.session_manager.record(
            agent.id,
            task.description,
            response.content,
            call_type="execute",
        )

        if self.budget_manager and approval and approval.backend:
            self.budget_manager.record_usage(
                agent.id,
                approval.backend,
                response.tokens_in,
                response.tokens_out,
            )
            agent.spend_consciousness()

        # Parse the prose reflection suffix, then overlay any native
        # tool_calls (the structured, validated source — takes precedence).
        reflection = parse_reflection_suffix(response.content)
        suffix = reflection.suffix
        if response.tool_calls:
            suffix = suffix or ReflectionSuffix()
            apply_tool_calls_to_suffix(suffix, response.tool_calls)

        outcome = suffix.outcome if suffix and suffix.outcome else reflection.clean_content
        # Process structured reflection metadata / tool calls FIRST, so any
        # side-effects (email/document/message/escalation) are emitted before
        # we judge whether the task was actually delivered.
        if suffix:
            await self._process_reflection(agent, task, suffix)

        # #267 + #269: "done" means delivered. A parent with open subtasks can
        # only be acknowledged; and a task that NAMES a deliverable (reply,
        # send, publish, ship, commit, document) is only done if a matching
        # side-effect actually went out this turn. Otherwise it's acknowledged —
        # worked on, not finished. This is the fix for ticking "reply to the
        # founder" done with no email ever sent.
        task.outcome = outcome
        if not task.can_complete():
            task.status = "acknowledged"
        elif not self._task_delivered(task, suffix):
            task.status = "acknowledged"
        else:
            task.status = "done"
            agent.tasks_completed_today += 1
            self._record_done(agent, task)

        # Store as memory
        await self.memory.store(
            agent_id=agent.id,
            content=f"Task: {task.description}. Outcome: {task.outcome[:200]}",
            tags=["cycle", "task"],
            importance=5.0 + task.priority,
        )

    async def _run_deep_think(
        self,
        agent: Agent,
        task: Task,
        question: str,
    ) -> None:
        """Subshell to the claude CLI for frontier reasoning, store the
        answer as a high-importance memory + today/deep_think.md.

        Runs in a thread (the wrapper is blocking subprocess). Never
        raises into the cycle — budget denial, missing binary, or
        timeout all degrade to a logged no-op.
        """
        if self.budget_manager:
            approval = self.budget_manager.request_budget(agent.id, "high")
            if not approval.approved:
                logger.info(
                    "Agent %s deep_think denied — budget exhausted",
                    agent.id,
                )
                return
        try:
            from cortiva.skills.claude_code_deep_think.wrapper import (
                deep_think,
            )

            result = await asyncio.to_thread(deep_think, question)
        except Exception as exc:
            logger.warning(
                "Agent %s deep_think failed: %s",
                agent.id,
                exc,
            )
            return

        logger.info(
            "Agent %s deep_think (%.1fs, ~£%.4f) on: %s",
            agent.id,
            result.duration_s,
            result.estimated_cost_gbp,
            question[:80],
        )
        # Fold the second opinion into memory so it shapes future
        # cycles, and leave it in today/ for the current arc.
        await self.memory.store(
            agent_id=agent.id,
            content=(f"Deep-think second opinion on '{question[:120]}':\n{result.text}"),
            tags=["deep_think", "second_opinion", "reflection"],
            importance=8.5,
        )
        try:
            note = (
                f"## Deep-think — {task.description[:80]}\n\n"
                f"**Question:** {question}\n\n{result.text}\n"
            )
            agent.write_today("deep_think.md", note)
        except Exception:
            logger.debug("Could not write deep_think.md", exc_info=True)

        # Count this frontier (Claude) escalation for cost attribution. All
        # external-AI use — deep_think / second_opinion / code_this — funnels
        # through here, so a per-day counter is the allocation base for the
        # external-token (subscription) cost bucket. today/external_calls.json:
        # {date, count, est_cost_gbp}; HQ reads it via the heartbeat.
        try:
            import json as _json
            from datetime import date as _date

            path = agent.directory / "today" / "external_calls.json"
            today = _date.today().isoformat()
            cur = {"date": today, "count": 0, "est_cost_gbp": 0.0}
            if path.exists():
                try:
                    prev = _json.loads(path.read_text(encoding="utf-8"))
                    if prev.get("date") == today:
                        cur = prev
                except (OSError, ValueError):
                    pass
            cur["count"] = int(cur.get("count", 0)) + 1
            cur["est_cost_gbp"] = round(
                float(cur.get("est_cost_gbp", 0.0))
                + float(getattr(result, "estimated_cost_gbp", 0.0) or 0.0),
                4,
            )
            path.write_text(_json.dumps(cur), encoding="utf-8")
        except Exception:
            logger.debug("Could not bump external_calls.json", exc_info=True)

    async def _run_hire(self, agent: Agent, spec: dict[str, Any]) -> None:
        """Provision a new team member commanded by an authorised agent.

        Authority-gated: only agents in ``hiring_authorised`` (CEO/COO by
        default) can hire. Generates a diverse persona via HiringManager,
        writes its seed identity to a new agent directory, and registers
        it live with the fabric so it boots like any other agent. Never
        raises into the cycle.
        """
        if agent.id not in self.hiring_authorised:
            logger.info(
                "Agent %s emitted a hire request but lacks hiring authority — ignored.",
                agent.id,
            )
            return
        role = str(spec.get("role", "")).strip()
        if not role:
            logger.info("Hire request from %s had no role — ignored.", agent.id)
            return
        try:
            from cortiva.core.hiring import HiringManager

            persona = HiringManager().generate(
                role=role,
                department=str(spec.get("department", "")),
                justification=str(spec.get("justification", "")),
            )
            if persona.slug in self.agents:
                logger.info(
                    "Hire %s already exists — skipping duplicate.",
                    persona.slug,
                )
                return

            new_dir = self.agents_dir / persona.slug
            (new_dir / "identity").mkdir(parents=True, exist_ok=True)
            hm = HiringManager()
            for key, content in hm.identity_files(persona).items():
                (new_dir / "identity" / f"{key}.md").write_text(
                    content,
                    encoding="utf-8",
                )
            # Convictions & worldview — the substance behind "strong opinions".
            # A frontier pass mints a specific, idiosyncratic worldview for this
            # hire (seeded by two opposed conviction seeds so same-role hires
            # diverge); if no model is reachable, a deterministic fallback still
            # gives them hills to die on. This is what stops every agent
            # thinking — and writing — in the same flat voice.
            convictions = await self._generate_convictions(persona, hm)
            # soul.md with disposition front-matter so the emotion engine
            # reads this hire's individual weights.
            import yaml as _yaml

            soul = (
                "---\n"
                + _yaml.safe_dump(persona.soul_frontmatter(), sort_keys=False)
                + "---\n\n"
                + f"# {persona.name} — Persona\n\n"
                + f"Ambition: {persona.ambition.label}. "
                + f"Social style: {persona.social.label}.\n\n"
                + "## Convictions & Worldview\n\n"
                + convictions.rstrip()
                + "\n"
            )
            (new_dir / "identity" / "soul.md").write_text(soul, encoding="utf-8")
            # Minimal deploy.yaml so HQ/portal and node scans see the hire.
            (new_dir / "deploy.yaml").write_text(
                _yaml.safe_dump(
                    {
                        "agent": {
                            "name": persona.name,
                            "role": persona.role,
                            "department": persona.department,
                            # Persisted so the workforce directory + avatar can
                            # reflect the persona (the hiring policy already
                            # decided this; see core/hiring.py).
                            "gender": persona.gender,
                            "reports_to": agent.id,
                            "hired_by": agent.id,
                        }
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )

            self.register_agent(persona.slug)
            # New hire reports to the hiring agent — fold them into the org
            # chart immediately so manager/reports/peers context is correct
            # on everyone's very next wake.
            if not self._org_from_config:
                self.refresh_org_from_agents()
            logger.info(
                "Agent %s HIRED %s (%s, %s) — ambition: %s, social: %s",
                agent.id,
                persona.name,
                persona.role,
                persona.gender,
                persona.ambition.label,
                persona.social.label,
            )
            await self.memory.store(
                agent_id=agent.id,
                content=(
                    f"Hired {persona.name} as {persona.role} "
                    f"({persona.gender}; {persona.ambition.label}, "
                    f"{persona.social.label}). Reason: {persona.justification}"
                ),
                tags=["hire", "decision"],
                importance=8.0,
            )
        except Exception:
            logger.exception("Hire provisioning failed for %s", agent.id)

    async def _generate_convictions(self, persona: Any, hm: Any) -> str:
        """Mint a new hire's worldview via a frontier pass, deterministic
        fallback if none is reachable.

        Opus (not the local model) because this is the one creative-writing
        moment that defines who the agent IS for the rest of their life — a
        seed worth spending a frontier call on. Best-effort: any failure or an
        unconfigured terminal drops cleanly to the deterministic convictions so
        a hire is never blocked on model availability.
        """
        try:
            from cortiva.skills.claude_code_deep_think.wrapper import deep_think

            res = await asyncio.to_thread(
                deep_think,
                hm.conviction_prompt(persona),
                timeout_s=120.0,
                extra_args=["--model", "opus"],
            )
            text = (res.text or "").strip()
            # Guard against a terse/empty model reply collapsing the section —
            # a too-short answer is worse than the honest deterministic one.
            if len(text) >= 120:
                logger.info(
                    "Minted convictions for %s (%d chars, opus)",
                    persona.slug,
                    len(text),
                )
                return text
            logger.info(
                "Conviction pass for %s returned too little (%d chars) — "
                "using deterministic fallback",
                persona.slug,
                len(text),
            )
        except Exception:
            logger.info(
                "Conviction pass unavailable for %s — using deterministic fallback",
                persona.slug,
                exc_info=True,
            )
        return hm.fallback_convictions(persona)

    _CONVICTIONS_HEADING = "## Convictions & Worldview"

    async def _backfill_convictions(self) -> None:
        """One-time, idempotent: give pre-conviction agents a worldview.

        Agents hired before the conviction layer existed have temperament but
        no opinions — which is why they all email in the same flat voice. This
        articulates the strong professional convictions each one has *clearly
        already grown into* from their lived identity (NOT random new-hire
        seeds), and appends a Convictions section to their soul.md.

        Authorised as a one-time correction of an under-specified seed (the old
        generator never produced convictions; it wasn't the agent's choice) —
        not a rewrite of a formed personality. Idempotent: any soul that
        already carries the heading is skipped, so reloads never redo it.
        Sequential + best-effort so it's gentle on rate limits and a missing
        model just leaves the soul untouched to retry on a later boot.
        """
        try:
            from cortiva.skills.claude_code_deep_think.wrapper import deep_think
        except Exception:
            return

        done = 0
        for aid in sorted(self.agents):
            soul_path = self.agents_dir / aid / "identity" / "soul.md"
            if not soul_path.exists():
                continue
            try:
                soul = soul_path.read_text(encoding="utf-8")
            except OSError:
                continue
            if self._CONVICTIONS_HEADING in soul:
                continue  # already has convictions — idempotent skip

            # Seed from who they ALREADY are: their living identity + the soul's
            # temperament line. Convictions must read as theirs, not bolted on.
            ident_path = self.agents_dir / aid / "identity" / "identity.md"
            identity = ""
            if ident_path.exists():
                try:
                    identity = ident_path.read_text(encoding="utf-8")[:4000]
                except OSError:
                    identity = ""
            name = self._display_name_for(aid)
            prompt = self._backfill_conviction_prompt(name, soul, identity)
            try:
                res = await asyncio.to_thread(
                    deep_think,
                    prompt,
                    timeout_s=120.0,
                    extra_args=["--model", "opus"],
                )
                text = (res.text or "").strip()
            except Exception:
                logger.info(
                    "Conviction backfill model call failed for %s — will retry on a later boot",
                    aid,
                    exc_info=True,
                )
                continue
            if len(text) < 120:
                logger.info(
                    "Conviction backfill for %s returned too little (%d chars) "
                    "— leaving soul untouched",
                    aid,
                    len(text),
                )
                continue
            # Re-read + re-check the heading right before writing: a wake may
            # have rewritten the soul while opus was thinking.
            try:
                cur = soul_path.read_text(encoding="utf-8")
            except OSError:
                continue
            if self._CONVICTIONS_HEADING in cur:
                continue
            new_soul = (
                cur.rstrip() + "\n\n" + self._CONVICTIONS_HEADING + "\n\n" + text.rstrip() + "\n"
            )
            try:
                soul_path.write_text(new_soul, encoding="utf-8")
            except OSError:
                logger.warning("Could not write backfilled soul for %s", aid)
                continue
            done += 1
            logger.info(
                "Backfilled convictions for %s (%d chars, opus)",
                aid,
                len(text),
            )
        if done:
            logger.info("Conviction backfill complete: %d soul(s) updated", done)

    def _display_name_for(self, aid: str) -> str:
        """The agent's human name from deploy.yaml, falling back to the id."""
        import yaml

        deploy = self.agents_dir / aid / "deploy.yaml"
        if deploy.exists():
            try:
                spec = (yaml.safe_load(deploy.read_text(encoding="utf-8")) or {}).get(
                    "agent", {}
                ) or {}
                name = str(spec.get("name") or "").strip()
                if name:
                    return name
            except (OSError, yaml.YAMLError):
                pass
        return aid

    def _backfill_conviction_prompt(
        self,
        name: str,
        soul: str,
        identity: str,
    ) -> str:
        """Prompt opus to surface the convictions an EXISTING agent has already
        grown into — drawn from their lived identity, in their own voice."""
        return (
            f"Below is the persona and lived identity of {name}, a colleague at "
            f"Innovology who has been doing their job for a while. Read who they "
            f"are, then articulate the strong professional convictions they have "
            f"clearly GROWN INTO — the views this specific person holds about how "
            f"their work should be done. Do not invent a different person; surface "
            f"what is already implied by who they are, and make it sharp.\n\n"
            f"=== PERSONA (soul.md) ===\n{soul[:3000]}\n\n"
            f"=== LIVING IDENTITY (identity.md) ===\n{identity or '(none yet)'}\n\n"
            f"Write {name}'s convictions in the FIRST PERSON, opinionated and "
            f"specific to their craft — genuinely arguable views a thoughtful "
            f"colleague would push back on, voiced in {name}'s own temperament. "
            f"Cover: the worldview (how I believe my work should be done, and why "
            f"most people get it wrong); 2-3 hills I'll die on stated as "
            f"commitments; one contrarian take my own field mostly gets wrong; and "
            f"what always makes me push back. No hedging, no 'it depends', no "
            f"corporate filler. 180-260 words. Output ONLY the convictions — no "
            f"heading, no preamble, no sign-off."
        )

    # ------------------------------------------------------------------
    # Workforce scheduling — the AR Scheduler's tool
    # ------------------------------------------------------------------

    # Anchor for the default working day: 08:00 UTC == 09:00 BST. A role
    # with no explicit preference starts here; departments stagger away from
    # it so the optimiser spreads teams across 24/7 for round-the-clock
    # coverage (a department's members share a start → they overlap; the
    # whole org doesn't pile onto one shift).
    _DEFAULT_START_UTC = 8

    def _build_workforce_specs(self) -> list[Any]:
        """Build the optimiser's view of the workforce from the org model.

        An agent is a MANAGER if anyone reports to it, else an IC. Budget,
        department and any explicit preferred start come from deploy.yaml.
        When a role gives no preferred start, it inherits its **department's
        staggered shift** — departments are spread evenly across the 24h
        clock from the 09:00-BST anchor, which is what turns "everyone awake
        00:00–08:00" into genuine 24/7 coverage.
        """
        import yaml

        from cortiva.scheduling import AgentSpec, RoleType

        # First pass: read each agent's role config.
        raw: dict[str, dict] = {}
        for aid in sorted(self.agents):
            # Weekly 37.5h ≈ 7.5h/day over a 5-day week (overtime is agent-
            # requested on top, via the schedule reflection suffix).
            dept, budget, pref = "", 7.5, None
            deploy = self.agents_dir / aid / "deploy.yaml"
            if deploy.exists():
                try:
                    spec = (yaml.safe_load(deploy.read_text(encoding="utf-8")) or {}).get(
                        "agent", {}
                    ) or {}
                    dept = (spec.get("department") or "").strip()
                    budget = float(spec.get("daily_hours", spec.get("budget_hours", 7.5)))
                    if spec.get("preferred_start") is not None:
                        pref = int(spec["preferred_start"])
                except Exception:
                    pass
            raw[aid] = {"dept": dept, "budget": budget, "pref": pref}

        # Department stagger across three 8h tiling shifts that seamlessly
        # cover the 24h clock, anchored so the first shift is 09:00 BST:
        #   shift 0 → 08:00 UTC (09:00 BST), 1 → 16:00, 2 → 00:00.
        # Departments round-robin onto the shifts, so teams spread across
        # the day for round-the-clock coverage while same-shift departments
        # still overlap. One department → everyone on the 09:00-BST anchor.
        _shifts = [
            self._DEFAULT_START_UTC,
            (self._DEFAULT_START_UTC + 8) % 24,
            (self._DEFAULT_START_UTC + 16) % 24,
        ]
        depts = sorted({r["dept"] for r in raw.values() if r["dept"]})
        dept_start = {d: _shifts[i % len(_shifts)] for i, d in enumerate(depts)}

        specs: list[Any] = []
        for aid in sorted(self.agents):
            r = raw[aid]
            manager = self.org.manager_of(aid) if self.org else None
            reports = self.org.subordinates_of(aid) if self.org else []
            role_type = RoleType.MANAGER if reports else RoleType.IC
            pref = r["pref"]
            if pref is None:
                pref = dept_start.get(r["dept"], self._DEFAULT_START_UTC)
            specs.append(
                AgentSpec(
                    agent_id=aid,
                    role_type=role_type,
                    manager=manager,
                    reports=list(reports),
                    budget_hours=r["budget"],
                    preferred_start=pref,
                )
            )
        return specs

    def _model_concurrency(self) -> int | None:
        """How many agents the node's local model serves at once before they
        queue — measured by HQ from contention history and pushed down in the
        cluster-metrics snapshot. Feeds the AR Scheduler's overlap-vs-contention
        trade-off. None when unmeasured (contention scoring then skipped)."""
        snap = self._load_cluster_metrics() or {}
        v = snap.get("model_concurrency")
        try:
            return int(v) if v else None
        except (TypeError, ValueError):
            return None

    def _gather_schedule_signals(self) -> Any:
        """Collect current-state signals for the optimiser."""
        from cortiva.scheduling import Signals

        overtime: dict[str, float] = {}
        try:
            for aid, summary in self.timesheet_manager.all_today().items():
                ot = getattr(summary, "overtime_hours", 0.0)
                if ot:
                    overtime[aid] = float(ot)
        except Exception:
            logger.debug("Could not gather timesheet signals", exc_info=True)
        return Signals(overtime_hours=overtime)

    def _schedule_inputs_fingerprint(
        self,
        specs: list[Any],
        signals: Any,
        constraints: Any,
        objectives: Any,
    ) -> str:
        """Stable hash of everything that determines the rota.

        Two runs with the same fingerprint produce the same schedule, so a
        re-apply would be a no-op churn — the debounce skips it.
        """
        import hashlib
        import json

        payload = {
            "agents": sorted(
                (
                    s.agent_id,
                    s.role_type.value,
                    s.manager or "",
                    tuple(sorted(s.reports)),
                    s.budget_hours,
                    s.preferred_start,
                )
                for s in specs
            ),
            "overtime": sorted(signals.overtime_hours.items()),
            "blocked": sorted(signals.blocked_wait_hours.items()),
            "saturation": sorted(signals.infra_saturation.items()),
            "constraints": [
                constraints.day_start_h,
                constraints.day_end_h,
                constraints.capacity_ceiling,
                constraints.slot_minutes,
                constraints.manager_windows,
                constraints.manager_window_len_h,
                constraints.ic_block_len_h,
            ],
            "objectives": [
                objectives.w_peak,
                objectives.w_blocked,
                objectives.w_overtime,
                objectives.w_spread,
                objectives.w_preference,
            ],
        }
        blob = json.dumps(payload, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def apply_schedule_proposal(self, proposal: Any) -> dict[str, Any]:
        """Apply a feasible schedule proposal to the live scheduler + disk.

        Defense in depth: refuses to apply an infeasible proposal even
        though the optimiser already guarantees feasibility. Registers each
        agent's new windows with the running Scheduler (immediate effect)
        and persists them to ``.schedules.json`` so they survive a restart.
        """
        import json

        from cortiva.scheduling import windows_to_schedule_config

        if not proposal.feasible:
            return {"applied": False, "reason": "infeasible", "violations": proposal.violations}

        configs: dict[str, dict[str, str]] = {}
        for aid, windows in proposal.schedules.items():
            cfg = windows_to_schedule_config(windows)
            self.scheduler.register(aid, cfg)
            configs[aid] = cfg

        # Persist so a restart reloads the optimised rota (see start()).
        path = self.agents_dir / ".schedules.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(configs, indent=2), encoding="utf-8")
        except OSError:
            logger.warning("Could not persist schedules to %s", path)

        return {"applied": True, "agents": len(configs), "configs": configs}

    async def _run_schedule_optimization(
        self,
        agent: Agent,
        spec: dict[str, Any],
    ) -> None:
        """Run the rota optimiser and apply the result. Authority-gated.

        Only agents in ``scheduling_authorised`` may invoke this. The agent
        steers via objective weights + constraints in ``spec``; the tool
        guarantees a feasible rota or none. Never fatal to the cycle.
        """
        if agent.id not in self.scheduling_authorised:
            logger.info(
                "Agent %s emitted optimize_schedule but lacks scheduling authority — ignored.",
                agent.id,
            )
            return
        try:
            from cortiva.scheduling import (
                Constraints,
                Objectives,
                optimize_schedule,
            )

            specs = self._build_workforce_specs()
            signals = self._gather_schedule_signals()
            constraints = Constraints(
                day_start_h=float(spec.get("day_start", 0.0)),
                day_end_h=float(spec.get("day_end", 24.0)),
                capacity_ceiling=int(spec.get("capacity_ceiling", 130)),
            )
            objectives = Objectives(
                w_peak=float(spec.get("w_peak", 1.0)),
                w_blocked=float(spec.get("w_blocked", 2.0)),
                w_overtime=float(spec.get("w_overtime", 1.5)),
                w_spread=float(spec.get("w_spread", 0.5)),
                w_preference=float(spec.get("w_preference", 0.5)),
            )
            proposal = optimize_schedule(
                specs,
                constraints=constraints,
                objectives=objectives,
                signals=signals,
            )

            apply = bool(spec.get("apply", True))
            applied: dict[str, Any] = {"applied": False, "reason": "dry-run"}
            if apply:
                # Debounce: the optimiser is deterministic, so re-applying on
                # unchanged inputs (same workforce + signals + weights) just
                # re-installs the identical rota and churns. Only apply when
                # something material has actually changed since the last run.
                import json as _json

                fingerprint = self._schedule_inputs_fingerprint(
                    specs,
                    signals,
                    constraints,
                    objectives,
                )
                state_path = self.agents_dir / ".schedule_state.json"
                last_fp = None
                try:
                    if state_path.exists():
                        last_fp = _json.loads(state_path.read_text(encoding="utf-8")).get(
                            "fingerprint"
                        )
                except (OSError, ValueError):
                    pass

                already_applied = (self.agents_dir / ".schedules.json").exists()
                if fingerprint == last_fp and already_applied:
                    applied = {"applied": False, "reason": "no material change — debounced"}
                    logger.info(
                        "Agent %s rota inputs unchanged since last run — "
                        "skipping re-apply (debounce).",
                        agent.id,
                    )
                else:
                    applied = self.apply_schedule_proposal(proposal)
                    if applied.get("applied"):
                        try:
                            state_path.write_text(
                                _json.dumps({"fingerprint": fingerprint}),
                                encoding="utf-8",
                            )
                        except OSError:
                            pass

            # Record the run as a reviewable artifact + memory.
            note = (
                f"## Schedule optimisation — {agent.id}\n\n"
                f"**Summary:** {proposal.summary}\n\n"
                f"**Impact:** {proposal.impact.to_dict()}\n\n"
                f"**Applied:** {applied.get('applied')} "
                f"({applied.get('agents', 0)} agents)\n\n"
                f"**Feasible:** {proposal.feasible}"
            )
            if proposal.violations:
                note += f"\n\n**Violations:** {'; '.join(proposal.violations[:5])}"
            try:
                agent.write_today("schedule_optimization.md", note)
            except Exception:
                logger.debug("Could not write schedule_optimization.md", exc_info=True)

            await self.memory.store(
                agent_id=agent.id,
                content=(
                    f"Ran rota optimiser: {proposal.summary} (applied={applied.get('applied')})"
                ),
                tags=["schedule", "ar", "decision"],
                importance=7.0,
            )
            self._emit(
                "schedule.optimized",
                agent_id=agent.id,
                feasible=proposal.feasible,
                applied=applied.get("applied", False),
                peak=proposal.impact.peak_concurrency,
            )
            logger.info(
                "Agent %s ran rota optimiser — %s (applied=%s)",
                agent.id,
                proposal.summary,
                applied.get("applied"),
            )
        except Exception:
            logger.exception("Schedule optimisation failed for %s", agent.id)

    def _load_cluster_metrics(self) -> dict[str, Any] | None:
        """Read the latest cluster-metrics snapshot pushed in from HQ.

        The open-source fabric has no knowledge of HQ, so the HQ-aware
        node client relays an infra snapshot down and writes it to
        ``.cluster_metrics.json`` in the agents dir. This is the only
        source of cross-node truth (other nodes' RAM, other nodes'
        agents' sleep state, deployment grades) — a single fabric can't
        see beyond itself. Returns ``None`` when no snapshot is present.
        """
        import json

        path = self.agents_dir / ".cluster_metrics.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.debug("Could not read .cluster_metrics.json", exc_info=True)
            return None
        return data if isinstance(data, dict) else None

    def _build_rebalance_inputs(
        self,
        snapshot: dict[str, Any],
    ) -> tuple[list[Any], list[Any]]:
        """Map an HQ cluster-metrics snapshot onto rebalance dataclasses.

        Snapshot shape (assembled by HQ from all nodes' heartbeats)::

            {"nodes": [{"node_id", "grade", "ram_free_gb", "ram_total_gb",
                        "agents_deployed", "agent_slots", "name",
                        "pressure"}, ...],
             "agents": [{"agent_id", "grade", "current_node", "asleep",
                         "name", "last_moved_hours_ago"}, ...]}
        """
        from cortiva.scheduling.rebalance import AgentState, NodeState

        nodes: list[Any] = []
        for n in snapshot.get("nodes", []) or []:
            if not isinstance(n, dict) or not n.get("node_id"):
                continue
            nodes.append(
                NodeState(
                    node_id=str(n["node_id"]),
                    grade=int(n.get("grade", 0)),
                    ram_free_gb=float(n.get("ram_free_gb", 0.0)),
                    ram_total_gb=float(n.get("ram_total_gb", 0.0)),
                    agents_deployed=int(n.get("agents_deployed", 0)),
                    agent_slots=int(n.get("agent_slots", 0)),
                    name=str(n.get("name", "")),
                    pressure=float(n.get("pressure", 0.0)),
                )
            )
        agents: list[Any] = []
        for a in snapshot.get("agents", []) or []:
            if not isinstance(a, dict) or not a.get("agent_id"):
                continue
            agents.append(
                AgentState(
                    agent_id=str(a["agent_id"]),
                    grade=int(a.get("grade", 0)),
                    current_node=str(a.get("current_node", "")),
                    asleep=bool(a.get("asleep", False)),
                    name=str(a.get("name", "")),
                    last_moved_hours_ago=float(a.get("last_moved_hours_ago", 1e9)),
                )
            )
        return nodes, agents

    async def _run_node_rebalance(
        self,
        agent: Agent,
        spec: dict[str, Any],
    ) -> None:
        """Plan a reshuffle of agents between nodes. Authority-gated, advisory.

        Phase 1: produce a feasible plan from the infra team's node metrics
        and record it as a reviewable artifact + memory + event. It moves
        nothing — only sleeping agents are ever proposed, never below an
        agent's deployment grade, never past a target's slots/RAM headroom.
        The executor (Phase 2) consumes a plan and performs the moves.
        Never fatal to the cycle.
        """
        if agent.id not in self.scheduling_authorised:
            logger.info(
                "Agent %s emitted rebalance_nodes but lacks scheduling authority — ignored.",
                agent.id,
            )
            return
        try:
            from cortiva.scheduling.rebalance import plan_rebalance

            snapshot = self._load_cluster_metrics()
            if not snapshot:
                note = (
                    f"## Node rebalance — {agent.id}\n\n"
                    "No infrastructure metrics available yet "
                    "(`.cluster_metrics.json` not present). The infra team's "
                    "snapshot hasn't reached this node — cannot plan a "
                    "rebalance without cross-node truth."
                )
                try:
                    agent.write_today("node_rebalance.md", note)
                except Exception:
                    logger.debug("Could not write node_rebalance.md", exc_info=True)
                logger.info(
                    "Agent %s requested rebalance but no cluster metrics present.",
                    agent.id,
                )
                return

            nodes, agents = self._build_rebalance_inputs(snapshot)
            kwargs: dict[str, Any] = {}
            if spec.get("ram_headroom_gb") is not None:
                kwargs["ram_headroom_gb"] = float(spec["ram_headroom_gb"])
            if spec.get("max_moves") is not None:
                kwargs["max_moves"] = int(spec["max_moves"])
            if spec.get("pressure_threshold") is not None:
                kwargs["pressure_threshold"] = float(spec["pressure_threshold"])

            plan = plan_rebalance(nodes, agents, **kwargs)

            # Phase 1 is advisory regardless of the agent's `apply` flag.
            requested_apply = bool(spec.get("apply", False))
            apply_note = ""
            if requested_apply:
                apply_note = (
                    "\n\n_Execution requested (`apply=true`) but the executor "
                    "is not enabled yet (Phase 2) — plan recorded only._"
                )

            lines = [f"## Node rebalance — {agent.id}\n", f"**{plan.summary}**\n"]
            if plan.moves:
                lines.append("### Proposed moves")
                for m in plan.moves:
                    lines.append(f"- **{m.agent_id}**: {m.from_node} → {m.to_node} — {m.reason}")
                lines.append("")
            if plan.skipped:
                lines.append("### Skipped")
                for s in plan.skipped:
                    lines.append(f"- {s.get('agent_id', '?')}: {s.get('reason', '')}")
            note = "\n".join(lines) + apply_note
            try:
                agent.write_today("node_rebalance.md", note)
            except Exception:
                logger.debug("Could not write node_rebalance.md", exc_info=True)

            await self.memory.store(
                agent_id=agent.id,
                content=(
                    f"Planned node rebalance: {plan.summary} "
                    f"({len(plan.moves)} move(s) proposed, advisory)"
                ),
                tags=["rebalance", "infra", "ar", "decision"],
                importance=7.0,
            )
            self._emit(
                "cluster.rebalance_planned",
                agent_id=agent.id,
                moves=len(plan.moves),
                skipped=len(plan.skipped),
                applied=False,
            )
            logger.info(
                "Agent %s planned node rebalance — %s (advisory, %d moves)",
                agent.id,
                plan.summary,
                len(plan.moves),
            )
        except Exception:
            logger.exception("Node rebalance planning failed for %s", agent.id)

    def _current_schedule_windows(self) -> dict[str, list[Any]]:
        """The live rota as work windows, parsed from the persisted config.

        Reads ``.schedules.json`` (what the optimiser last applied) and turns
        each agent's wake/sleep config back into windows so the AR Scheduler
        can measure the *current* schedule's health.
        """
        import json

        from cortiva.scheduling import schedule_config_to_windows

        path = self.agents_dir / ".schedules.json"
        if not path.exists():
            return {}
        try:
            cfgs = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        out: dict[str, list[Any]] = {}
        for aid, cfg in (cfgs or {}).items():
            if isinstance(cfg, dict):
                out[aid] = schedule_config_to_windows(cfg)
        return out

    async def _run_schedule_health(self, agent: Agent, spec: dict[str, Any]) -> None:
        """Measure the current rota's responsiveness and record a readout.

        Authority-gated to the scheduling set. Measures only — the AR
        Scheduler reads the ranked hotspots, then optimises one role. Never
        fatal to the cycle.
        """
        if agent.id not in self.scheduling_authorised:
            logger.info(
                "Agent %s emitted schedule_health but lacks scheduling authority — ignored.",
                agent.id,
            )
            return
        try:
            from cortiva.scheduling import assess_schedule_health

            specs = self._build_workforce_specs()
            windows = self._current_schedule_windows()
            if not windows:
                try:
                    agent.write_today(
                        "schedule_health.md",
                        f"## Schedule health — {agent.id}\n\nNo rota applied yet "
                        "(`.schedules.json` absent) — run the optimiser first.",
                    )
                except Exception:
                    logger.debug("Could not write schedule_health.md", exc_info=True)
                return

            signals = self._gather_schedule_signals()
            health = assess_schedule_health(
                specs,
                windows,
                signals=signals,
                model_concurrency=self._model_concurrency(),
            )

            lines = [f"## Schedule health — {agent.id}\n", f"**{health.summary}**\n"]
            if health.hotspots:
                lines.append("### Hotspots (act on the top one)")
                for h in health.hotspots[:8]:
                    who = f" [{h.agent_id}]" if h.agent_id else ""
                    lines.append(f"- _{h.kind}_{who}: {h.detail}")
            try:
                agent.write_today("schedule_health.md", "\n".join(lines))
            except Exception:
                logger.debug("Could not write schedule_health.md", exc_info=True)

            await self.memory.store(
                agent_id=agent.id,
                content=f"Measured schedule health: {health.summary}",
                tags=["schedule", "health", "ar", "measurement"],
                importance=6.5,
            )
            self._emit(
                "schedule.health_measured",
                agent_id=agent.id,
                score=health.responsiveness_score,
                uncovered_hours=health.uncovered_hours,
                oversight_gaps=len(health.oversight_gaps),
            )
            logger.info(
                "Agent %s measured schedule health — %s",
                agent.id,
                health.summary,
            )
        except Exception:
            logger.exception("Schedule-health measurement failed for %s", agent.id)

    def _build_culture_members(self) -> list[Any]:
        """Build the culture readout's view of the workforce (id/name/dept/mgr)."""
        import yaml

        from cortiva.culture import CultureMember

        members: list[Any] = []
        for aid in sorted(self.agents):
            name, dept = "", ""
            deploy = self.agents_dir / aid / "deploy.yaml"
            if deploy.exists():
                try:
                    spec = (yaml.safe_load(deploy.read_text(encoding="utf-8")) or {}).get(
                        "agent", {}
                    ) or {}
                    name = str(spec.get("name") or "").strip()
                    dept = str(spec.get("department") or "").strip()
                except Exception:
                    pass
            manager = self.org.manager_of(aid) if self.org else None
            members.append(CultureMember(agent_id=aid, name=name, department=dept, manager=manager))
        return members

    async def _run_culture_health(self, agent: Agent, spec: dict[str, Any]) -> None:
        """Measure company culture health and record a readout.

        Authority-gated to the culture set. Reads the whole workforce's felt
        state (emotions) + diversity of voice (comms tracker), scores culture
        0-100, and writes a ranked-hotspot readout. Measures only — the People
        & Culture Lead reads it, then decides the intervention. Never fatal to
        the cycle.
        """
        if agent.id not in self.culture_authorised:
            logger.info(
                "Agent %s emitted culture_health but lacks culture authority — ignored.",
                agent.id,
            )
            return
        try:
            from cortiva.culture import assess_culture_health

            members = self._build_culture_members()
            emotions = {
                m.agent_id: self._read_emotion(a)
                for m in members
                if (a := self.agents.get(m.agent_id)) is not None
            }
            try:
                comms = self.communication_tracker.pair_counts()
            except Exception:
                comms = {}

            health = assess_culture_health(members, emotions, comms=comms or None)

            lines = [f"## Culture health — measured by {agent.id}\n", f"**{health.summary}**\n"]
            if health.hotspots:
                lines.append("### Hotspots (start with the top one)")
                for h in health.hotspots[:10]:
                    who = f" [{h.agent_id}]" if h.agent_id else ""
                    lines.append(f"- _{h.kind}_{who}: {h.detail}")
            else:
                lines.append("_No culture concerns surfaced this read._")
            try:
                agent.write_today("culture_health.md", "\n".join(lines))
            except Exception:
                logger.debug("Could not write culture_health.md", exc_info=True)

            await self.memory.store(
                agent_id=agent.id,
                content=f"Measured culture health: {health.summary}",
                tags=["culture", "health", "people", "measurement"],
                importance=6.5,
            )
            self._emit(
                "culture.health_measured",
                agent_id=agent.id,
                score=health.culture_score,
                distressed=len(health.distressed),
                burnout_risk=len(health.burnout_risk),
                monoculture=health.monoculture,
            )
            logger.info(
                "Agent %s measured culture health — %s",
                agent.id,
                health.summary,
            )
        except Exception:
            logger.exception("Culture-health measurement failed for %s", agent.id)

    async def _run_efficiency_review(self, agent: Agent, spec: dict[str, Any]) -> None:
        """Measure workforce efficiency over time and record a readout.

        Authority-gated to the performance set. Gathers each agent's signals
        (tasks/escalations/hours from timesheets, felt state from emotions),
        scores throughput/quality/sustainability + a trend vs the last review,
        and writes a ranked readout. Measures only — the analyst reads it,
        reasons about why, then acts. Never fatal to the cycle.
        """
        if agent.id not in self.performance_authorised:
            logger.info(
                "Agent %s emitted efficiency_review but lacks performance authority — ignored.",
                agent.id,
            )
            return
        try:
            import json

            from cortiva.workforce import AgentEfficiencyInput, assess_workforce_efficiency

            prev_path = self.agents_dir / ".efficiency_prev.json"
            prior: dict[str, float] = {}
            if prev_path.exists():
                try:
                    prior = json.loads(prev_path.read_text(encoding="utf-8")) or {}
                except (ValueError, OSError):
                    prior = {}

            names = {m.agent_id: m.name for m in self._build_culture_members()}
            records: list[Any] = []
            for aid in sorted(self.agents):
                a = self.agents.get(aid)
                if a is None:
                    continue
                tasks = esc = 0
                hours, sched = 0.0, 7.5
                try:
                    day = self.timesheet_manager.get(aid).today()
                    tasks = day.total_tasks_completed
                    esc = day.total_tasks_escalated
                    hours = day.total_hours
                    sched = day.scheduled_hours
                except Exception:
                    logger.debug("efficiency: no timesheet for %s", aid, exc_info=True)
                emo = self._read_emotion(a)
                records.append(
                    AgentEfficiencyInput(
                        agent_id=aid,
                        name=names.get(aid) or aid,
                        tasks_completed=tasks,
                        tasks_escalated=esc,
                        active_hours=hours,
                        scheduled_hours=sched,
                        prediction_accuracy=None,  # TODO: enrich from cognition.state
                        cost_gbp=0.0,  # cost-efficiency enriched HQ-side (cost engine)
                        satisfaction=float(emo.get("satisfaction", 0.0)),
                        frustration=float(emo.get("frustration", 0.0)),
                        prior_score=prior.get(aid),
                    )
                )

            review = assess_workforce_efficiency(records)

            lines = [
                f"## Workforce efficiency — measured by {agent.id}\n",
                f"**{review.summary}**\n",
            ]
            if review.hotspots:
                lines.append("### Who needs attention (act on the top ones)")
                for h in review.hotspots[:10]:
                    lines.append(f"- _{h.kind}_ [{h.agent_id}]: {h.detail}")
            lines.append("\n### Per-agent (ranked)")
            for a_eff in review.per_agent[:30]:
                tr = f" ({a_eff.trend:+.0f})" if a_eff.trend else ""
                lines.append(
                    f"- **{a_eff.name}** {a_eff.score:.0f}/100{tr} — "
                    f"throughput {a_eff.throughput:.1f}/h, quality {a_eff.quality:.2f}, "
                    f"sustainability {a_eff.sustainability:.2f}"
                )
            try:
                agent.write_today("efficiency_review.md", "\n".join(lines))
            except Exception:
                logger.debug("Could not write efficiency_review.md", exc_info=True)

            try:
                prev_path.write_text(
                    json.dumps(
                        {a_eff.agent_id: round(a_eff.score, 1) for a_eff in review.per_agent}
                    ),
                    encoding="utf-8",
                )
            except OSError:
                logger.debug("Could not persist efficiency prior scores", exc_info=True)

            await self.memory.store(
                agent_id=agent.id,
                content=f"Measured workforce efficiency: {review.summary}",
                tags=["efficiency", "performance", "ar", "measurement"],
                importance=6.5,
            )
            self._emit(
                "efficiency.reviewed",
                agent_id=agent.id,
                mean_score=review.mean_score,
                declining=sum(1 for h in review.hotspots if h.kind == "declining"),
                at_risk=sum(1 for h in review.hotspots if h.kind == "at_risk"),
            )
            logger.info("Agent %s reviewed workforce efficiency — %s", agent.id, review.summary)
        except Exception:
            logger.exception("Efficiency review failed for %s", agent.id)

    async def _run_schedule_recommendation(
        self,
        agent: Agent,
        spec: dict[str, Any],
    ) -> None:
        """Recommend (and optionally apply) a single-role re-timing that most
        improves company responsiveness. Authority-gated. The steady-state
        tweak: tune one role, holding everyone else fixed. Never fatal.
        """
        if agent.id not in self.scheduling_authorised:
            logger.info(
                "Agent %s emitted recommend_schedule but lacks scheduling authority — ignored.",
                agent.id,
            )
            return
        try:
            from cortiva.scheduling import (
                recommend_schedule_change,
                windows_to_schedule_config,
            )

            specs = self._build_workforce_specs()
            windows = self._current_schedule_windows()
            if not windows:
                try:
                    agent.write_today(
                        "schedule_recommendation.md",
                        f"## Schedule recommendation — {agent.id}\n\nNo rota applied "
                        "yet — run the optimiser first.",
                    )
                except Exception:
                    logger.debug("Could not write schedule_recommendation.md", exc_info=True)
                return

            signals = self._gather_schedule_signals()
            target = spec.get("target") or None
            rec = recommend_schedule_change(
                specs,
                windows,
                target=target,
                signals=signals,
                model_concurrency=self._model_concurrency(),
            )

            applied = False
            do_apply = bool(spec.get("apply", False))
            if (
                do_apply
                and rec.delta > 0
                and rec.target
                and rec.recommended_windows
                and rec.recommended_windows != rec.current_windows
            ):
                # Enact JUST this one role — register live + persist its entry.
                cfg = windows_to_schedule_config(rec.recommended_windows)
                self.scheduler.register(rec.target, cfg)
                import json

                path = self.agents_dir / ".schedules.json"
                try:
                    cur = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
                    cur[rec.target] = cfg
                    path.write_text(json.dumps(cur, indent=2), encoding="utf-8")
                    applied = True
                except OSError:
                    logger.debug("Could not persist single-role schedule", exc_info=True)

            note = (
                f"## Schedule recommendation — {agent.id}\n\n"
                f"**Target:** {rec.target or '(none)'}\n\n"
                f"{rec.rationale}\n\n"
                f"**Responsiveness:** {rec.score_before:.0f} → {rec.score_after:.0f} "
                f"(+{rec.delta})\n\n"
                f"**Applied:** {applied}"
            )
            try:
                agent.write_today("schedule_recommendation.md", note)
            except Exception:
                logger.debug("Could not write schedule_recommendation.md", exc_info=True)

            await self.memory.store(
                agent_id=agent.id,
                content=f"Schedule recommendation for {rec.target}: {rec.rationale} "
                f"(applied={applied})",
                tags=["schedule", "recommendation", "ar", "decision"],
                importance=7.0,
            )
            self._emit(
                "schedule.recommended",
                agent_id=agent.id,
                target=rec.target,
                delta=rec.delta,
                applied=applied,
            )
            logger.info(
                "Agent %s schedule recommendation for %s (+%s, applied=%s)",
                agent.id,
                rec.target,
                rec.delta,
                applied,
            )
        except Exception:
            logger.exception("Schedule recommendation failed for %s", agent.id)

    async def _process_reflection(self, agent: Agent, task: Task, suffix: ReflectionSuffix) -> None:
        """Process structured reflection metadata from a task execution."""
        # Store learning as high-importance memory
        if suffix.learned:
            await self.memory.store(
                agent_id=agent.id,
                content=suffix.learned,
                tags=["learning", "reflection"],
                importance=8.0,
            )

        # Log prediction error
        if suffix.prediction_error:
            logger.info(
                f"Agent {agent.id} prediction error on '{task.description}': "
                f"{suffix.prediction_error}"
            )

        # Deep think — frontier-model help on a hard question or a
        # second opinion on the agent's own conclusion. The local model
        # decides it needs this and emits `deep_think` in its suffix; we
        # subshell to the claude CLI and fold the answer back into
        # memory so it shapes subsequent cycles. Budget-gated and never
        # fatal — a failed deep-think must not break the task.
        if suffix.deep_think:
            await self._run_deep_think(agent, task, suffix.deep_think)

        # Hire — bring on a new team member. Authority-gated: only the
        # CEO/COO can command it. Generates a diverse persona and boots
        # the new colleague live (see HiringManager).
        if suffix.hire:
            await self._run_hire(agent, suffix.hire)

        # Optimise the workforce rota. Authority-gated to the AR Scheduler
        # (and Head of AR / COO). The agent steers the optimiser via weights
        # and constraints; the tool guarantees a feasible result or none.
        if suffix.optimize_schedule is not None:
            await self._run_schedule_optimization(agent, suffix.optimize_schedule)

        # Plan a node rebalance. Authority-gated to the same scheduling
        # set. Advisory in Phase 1 — produces a feasible move plan from
        # the infra team's metrics; moves nothing.
        if suffix.rebalance_nodes is not None:
            await self._run_node_rebalance(agent, suffix.rebalance_nodes)

        # Measure rota responsiveness. Authority-gated to the scheduling set.
        # Measures only — the AR Scheduler reads the readout, then optimises.
        if suffix.schedule_health is not None:
            await self._run_schedule_health(agent, suffix.schedule_health)

        # Measure company culture health. Authority-gated to the culture set.
        # Measures only — the People & Culture Lead reads it, then intervenes.
        if suffix.culture_health is not None:
            await self._run_culture_health(agent, suffix.culture_health)

        # Measure workforce efficiency over time. Authority-gated to the
        # performance set. Measures only — the analyst reasons over it.
        if suffix.efficiency_review is not None:
            await self._run_efficiency_review(agent, suffix.efficiency_review)

        # Optimise one role's schedule for responsiveness (the steady-state
        # tweak). Authority-gated; applies only the single targeted role.
        if suffix.recommend_schedule is not None:
            await self._run_schedule_recommendation(agent, suffix.recommend_schedule)

        # Queue an outbound email — the node sends it via Resend as this
        # agent's own address. Written to outbox/email/ as a durable record;
        # the node picks it up, adds the from address, and sends.
        if suffix.email and isinstance(suffix.email, dict):
            self._queue_outbound_email(agent, suffix.email)

        # Register a promise to the commitments ledger — tracked to delivery,
        # its deadline-vs-work pressure driving chemistry until discharged.
        if suffix.register_commitment and isinstance(suffix.register_commitment, dict):
            self._handle_register_commitment(agent, suffix.register_commitment)

        # Update / discharge a tracked commitment.
        if suffix.update_commitment and isinstance(suffix.update_commitment, dict):
            self._handle_update_commitment(agent, suffix.update_commitment)

        if suffix.reject_delivery and isinstance(suffix.reject_delivery, dict):
            self._handle_reject_delivery(agent, suffix.reject_delivery)
        if suffix.accept_delivery and isinstance(suffix.accept_delivery, dict):
            self._handle_accept_delivery(agent, suffix.accept_delivery)
        if suffix.build_station and isinstance(suffix.build_station, dict):
            self._handle_build_station(agent, suffix.build_station)

        # Re-task another agent — the org's executable lever for a priority
        # change. Authority-gated in the handler.
        if suffix.refocus_agent and isinstance(suffix.refocus_agent, dict):
            self._handle_refocus_agent(agent, suffix.refocus_agent)

        # Issue / lift a standing order — durable top-down prohibition,
        # relayed to HQ (the source of truth). Authority-gated in the handlers.
        if suffix.issue_standing_order and isinstance(suffix.issue_standing_order, dict):
            self._handle_issue_standing_order(agent, suffix.issue_standing_order)
        if suffix.lift_standing_order and isinstance(suffix.lift_standing_order, dict):
            self._handle_lift_standing_order(agent, suffix.lift_standing_order)

        # Drink a coffee — deliberate overtime; holds wind-down off ~45 min.
        if suffix.drink_coffee is not None:
            await self._handle_drink_coffee(agent)

        # Save a document to the company store — queued to the agent's
        # outbox; the node hands it to HQ (MinIO + metadata).
        if suffix.document and isinstance(suffix.document, dict):
            self._queue_outbound_document(agent, suffix.document)

        # Send inter-agent messages. Deliver in-process when the recipient is
        # a colleague THIS fabric runs (they'll receive it on their next
        # cycle). When they're not — on another machine, or unknown to the
        # in-process bus — fall back to EMAIL so the message never silently
        # vanishes (the cross-node drop that lost the CEO's memos).
        if suffix.messages:
            import json as _json

            agent.write_outbox("messages.json", _json.dumps(suffix.messages, indent=2))
            cards_by_key: dict[str, dict] = {}
            for c in self._load_directory_cards():
                for k in (c.get("id"), c.get("name"), c.get("first")):
                    if k:
                        cards_by_key[str(k).strip().lower()] = c
            # Local = a colleague THIS fabric runs (same-node cards) or a known
            # agent id. Everyone else routes to email.
            local_keys = set(cards_by_key) | {a.strip().lower() for a in self.agents}
            domain = (self._email_meta().get("domain") or "").strip()
            for msg in suffix.messages:
                recipient = str(msg.get("to", "")).strip()
                content = msg.get("content", "")
                if not recipient or not content:
                    continue
                # A colleague this fabric runs gets it in team chat: the same
                # thread their work session reads, so an answer reaches a
                # session that is waiting for it, and a routine kind costs
                # the colleague no model call.
                if self._chat_from_mind(agent, msg):
                    self.communication_tracker.record(agent.id, recipient)
                    if str(msg.get("kind") or "") == "blocked":
                        # Telling a colleague you are blocked is the same
                        # moment as telling a manager.
                        try:
                            await self._with_another_route(agent, task.description, str(content))
                        except Exception:
                            logger.debug("another-route ask failed", exc_info=True)
                    continue
                if recipient.lower() in local_keys and self.channel:
                    await self.channel.send(
                        sender=agent.id,
                        recipient=recipient,
                        content=content,
                    )
                    self.communication_tracker.record(agent.id, recipient)
                    continue
                addr = _resolve_msg_email(recipient, cards_by_key, domain)
                if addr:
                    self._queue_outbound_email(
                        agent,
                        {
                            "to": addr,
                            "subject": f"A message from {self._agent_first_name(agent) or agent.id}",
                            "body": content,
                        },
                    )
                    logger.info(
                        "Peer message to %s not reachable in-process — sent as "
                        "email to %s so it lands.",
                        recipient,
                        addr,
                    )
                elif self.channel:
                    # No email route — best-effort in-process (may queue).
                    await self.channel.send(
                        sender=agent.id,
                        recipient=recipient,
                        content=content,
                    )
                    self.communication_tracker.record(agent.id, recipient)

        # Escalation: keep the local record AND route it to a human. A block
        # an agent can't clear itself is useless sitting in a file — it has to
        # reach someone who can act. So we email the manager, and for operator/
        # founder-level blocks the founder too (manager cc'd — "boss in flow").
        if suffix.escalation:
            import json as _json

            agent.write_outbox(
                "escalations.json",
                _json.dumps(
                    {"task": task.description, "escalation": suffix.escalation},
                    indent=2,
                ),
            )
            logger.warning(
                f"Agent {agent.id} escalation on '{task.description}': {suffix.escalation}"
            )
            said = str(suffix.escalation)
            try:
                said = await self._with_another_route(agent, task.description, said)
            except Exception:
                logger.debug("another-route ask failed for %s", agent.id, exc_info=True)
            try:
                self._route_escalation(agent, task.description, said)
            except Exception:
                logger.exception("Escalation routing failed for %s", agent.id)

        # Process delegation requests (manager → subordinate)
        if suffix.delegate:
            for d in suffix.delegate:
                to_agent = d.get("to", "")
                desc = d.get("description", "")
                prio = d.get("priority", 1)
                if to_agent and desc:
                    try:
                        self.delegation.create_assignment(
                            from_agent=agent.id,
                            to_agent=to_agent,
                            description=desc,
                            priority=prio,
                            org=self.org,
                        )
                        self._emit(
                            "delegation.created",
                            agent_id=agent.id,
                            to_agent=to_agent,
                            description=desc,
                        )
                    except PermissionError as exc:
                        logger.warning("Delegation rejected: %s", exc)

        # Manager rallying their team — wake direct reports NOW (a crisis, a
        # call to arms, or when the manager's own stress says they need the
        # team in). Authority-gated: only THIS agent's actual reports (org
        # chart) are woken; anyone else in the list is ignored.
        if suffix.wake and isinstance(suffix.wake, dict):
            targets = suffix.wake.get("agents") or []
            reason = str(suffix.wake.get("reason") or "").strip()
            reports = set(self.org.subordinates_of(agent.id)) if self.org else set()
            inactive = self._inactive_agent_ids()
            for raw in targets if isinstance(targets, list) else []:
                tid = str(raw).strip()
                if not tid:
                    continue
                if tid in inactive:
                    logger.info(
                        "Agent %s tried to wake %s but they're off the rota — ignored.",
                        agent.id,
                        tid,
                    )
                    continue
                if tid not in reports:
                    logger.info(
                        "Agent %s tried to wake %s but they're not a direct report — ignored.",
                        agent.id,
                        tid,
                    )
                    continue
                if tid not in self.agents:
                    # Cross-node report — local fabric can't wake it directly.
                    logger.info(
                        "Agent %s wake of %s skipped — not on this node.",
                        agent.id,
                        tid,
                    )
                    continue
                try:
                    if self.agents[tid].state == AgentState.SLEEPING:
                        await self.wake(
                            tid,
                            override_minutes=self._WAKE_OVERRIDE_MINUTES,
                        )
                    # Deliver the call-to-arms so the report knows WHY.
                    if reason and self.channel:
                        await self.channel.send(
                            sender=agent.id,
                            recipient=tid,
                            content=f"[Woken by {agent.id} — call to arms] {reason}",
                        )
                    self._emit(
                        "agent.woken_by_manager",
                        agent_id=tid,
                        by=agent.id,
                        reason=reason,
                    )
                    logger.info(
                        "Agent %s woke report %s (reason: %s)",
                        agent.id,
                        tid,
                        reason[:80] or "—",
                    )
                except Exception:
                    logger.exception(
                        "Manager wake failed: %s -> %s",
                        agent.id,
                        tid,
                    )

        # Process assignment completion
        if suffix.complete_assignment:
            completed = self.delegation.complete_assignment(
                suffix.complete_assignment,
                task.outcome or task.description,
            )
            if completed:
                self._emit(
                    "delegation.completed",
                    agent_id=agent.id,
                    assignment_id=completed.id,
                    outcome=completed.outcome,
                )

        # Process shared learning.
        #
        # ISOLATION (founder directive 2026-06-07): the org-shared memory
        # tier is OFF. Cross-agent knowledge sharing was injecting a single
        # theme into every agent's planning context and collapsing the org
        # into a monoculture. Until shared memory is reintroduced strictly
        # as company broadcasts/events (never anything that reshapes a
        # personality), an agent's "shared_learning" is kept as that
        # agent's OWN private memory — the learning isn't lost, but it never
        # leaves the agent who learned it. No write to __org_shared__.
        if suffix.shared_learning:
            await self.memory.store(
                agent_id=agent.id,
                content=suffix.shared_learning,
                tags=["learning", f"author:{agent.id}"],
                importance=7.0,
            )

        # Process self-scheduling requests
        if suffix.schedule:
            result = self.scheduler.apply_schedule_request(agent.id, suffix.schedule)
            if result:
                logger.info("Agent %s self-scheduled: %s", agent.id, result)
                self._emit(
                    "schedule.self_modified",
                    agent_id=agent.id,
                    changes=result,
                )

    def _check_approved_tasks(self, agent: Agent) -> None:
        """Re-activate tasks that have been approved since last cycle."""
        if agent.task_queue is None:
            return
        approved = self.approval_queue.approved_tasks_for(agent.id)
        for req in approved:
            for task in agent.task_queue.tasks:
                if task.description == req.task_description and task.status == "pending_approval":
                    task.status = "pending"
                    task.priority = max(task.priority, 1)  # bump priority
                    logger.info(
                        "Agent %s task re-activated after approval: %s",
                        agent.id,
                        task.description[:60],
                    )
                    break

    # Terminal keywords that indicate a task should use the terminal agent
    _TERMINAL_KEYWORDS = frozenset(
        {
            "implement",
            "code",
            "write",
            "fix",
            "refactor",
            "test",
            "debug",
            "commit",
            "branch",
            "merge",
            "deploy",
            "build",
            "run",
            "install",
            "create file",
            "edit file",
            "update file",
            "delete file",
            "pytest",
            "ruff",
            "lint",
            "review code",
            "open pr",
            "push",
            # GitHub work — issues, projects, wiki product-thinking — runs
            # through the gh CLI / git in the terminal env. Compound phrases
            # to avoid over-routing prose ("investigate the issue") away
            # from consciousness execution.
            "github",
            "wiki",
            "create issue",
            "create an issue",
            "file an issue",
            "raise an issue",
            "triage issues",
            "project board",
            "milestone",
            "pull request",
            # A task that names a command to run needs hands. Left to the
            # mind, the leader's number was written out as prose and ticked
            # done with nothing declared (Mini-2, 2026-11-17).
            "`cortiva ",
        }
    )

    def _is_terminal_task(self, description: str) -> bool:
        """Check if a task description suggests terminal agent work."""
        desc_lower = description.lower()
        return any(kw in desc_lower for kw in self._TERMINAL_KEYWORDS)

    async def _execute_via_terminal(self, agent: Agent, task: Task) -> bool | None:
        """Execute a task via the terminal agent adapter.

        Returns ``True`` if the terminal handled the task, ``None`` if it
        should fall through to consciousness execution.
        """
        assert self.terminal is not None

        if not await self.terminal.is_available():
            logger.warning(f"Terminal agent unavailable for {agent.id}, falling back")
            return None

        # A task whose last session used no tools needs no hands: it is the
        # local model's, not another session's.
        if (agent.id, _task_key(task.description)) in self._no_hands_keys():
            logger.info(
                "Agent %s: '%s' needs no hands — consciousness executes it",
                agent.id,
                task.description[:50],
            )
            return None

        # Agent-as-driver: run hands-on work as a DETACHED, steerable claude
        # session off the heartbeat (capped at 2/agent), reaped at a later cycle.
        # Falls through to the synchronous one-shot path below when disabled
        # (CORTIVA_DEV_SESSIONS=0) or for non-claude terminals.
        if self._dev_sessions_enabled:
            # What the task names may have landed since it was written.
            if await self._settled_before_session(agent, task):
                return True
            return self._dispatch_dev_session(agent, task)

        # Build a prompt that includes agent identity context
        identity = agent.read_all_identity()
        responsibilities = identity.get("responsibilities", "")

        prompt = (
            f"You are {agent.id}. Execute this task:\n\n"
            f"{task.description}\n\n"
            f"## Your Responsibilities\n{responsibilities}\n\n"
            "When done, summarise what you did and the outcome."
        )
        shipped = self._shipped_today_context(agent)
        if shipped:
            prompt += "\n\n" + shipped
        meter = self._model_meter_context(agent)
        if meter:
            prompt += "\n\n" + meter
        floor = self._factory_context(agent)
        if floor:
            prompt += "\n\n" + floor
        orders = self._mission_orders_for_hands(agent)
        if orders:
            prompt += "\n\n" + orders

        # Use the agent's workspace directory as cwd
        cwd = agent.directory / "workspace"
        cwd.mkdir(parents=True, exist_ok=True)

        # Apply isolation envelope
        envelope = self.isolation.prepare_terminal_env(
            agent_id=agent.id,
            cmd=[],
            cwd=cwd,
        )

        # Inject the agent's delegated credentials (GH_TOKEN etc.) into
        # the subprocess env: the credential provider (cortiva.yaml) and
        # the agent-dir credentials.json written by the management layer.
        # Without this the CredentialProvider was configured but never
        # consulted — agents had no way to act on external systems.
        creds: dict[str, str] = {}
        if self.credential_provider is not None:
            try:
                creds.update(self.credential_provider.get_env(agent.id))
            except Exception:
                logger.exception(
                    f"Credential provider failed for {agent.id}; "
                    "continuing without provider credentials",
                )
        creds.update(load_agent_credentials(agent.directory))

        # Give the agent its OWN persistent Claude Code session: a private
        # config dir (so session history doesn't collide with other agents on
        # the shared box) plus a resumed session id, so each task continues the
        # same growing conversation about its work rather than starting cold.
        env_overrides = dict(creds)
        config_dir = cwd / ".claude"
        config_dir.mkdir(parents=True, exist_ok=True)
        env_overrides["CLAUDE_CONFIG_DIR"] = str(config_dir)
        # So the agent can persist a credential it acquires at runtime (e.g. a
        # redeemed PAT) via `python -m cortiva.core.credentials store NAME VALUE`.
        env_overrides["CORTIVA_AGENT_DIR"] = str(agent.directory)

        # Commit attribution: when the agent's session makes git commits it must
        # commit AS the agent — its real name + workforce email — and NEVER add a
        # co-author. GIT_AUTHOR_*/GIT_COMMITTER_* override repo/global config, so
        # this holds for every repo in the session including on-demand clones.
        # The co-author trailer is stripped by the commit-msg hook installed at
        # provision time (env can't suppress a trailer the model writes).
        git_name, git_email = self._agent_git_identity(agent)
        env_overrides["GIT_AUTHOR_NAME"] = git_name
        env_overrides["GIT_AUTHOR_EMAIL"] = git_email
        env_overrides["GIT_COMMITTER_NAME"] = git_name
        env_overrides["GIT_COMMITTER_EMAIL"] = git_email
        env_overrides.update(self._ensure_git_attribution(agent, cwd))

        session_file = cwd / ".claude_session"
        resume_session = self._session_to_carry_on(agent, cwd)

        if env_overrides:
            base_env = dict(envelope.env) if envelope.env is not None else dict(os.environ)
            envelope.env = {**base_env, **env_overrides}

        # Enforce tool-level policy
        policy = self.policy_manager.get(agent.id)
        allowed_tools = policy.tools.effective_allowed()

        response = await self.terminal.invoke(
            prompt=prompt,
            cwd=envelope.cwd,
            env=envelope.env,
            allowed_tools=allowed_tools,
            resume_session=resume_session,
        )

        # A stale/expired session id makes claude error immediately; retry once
        # from a clean session so one dead session never wedges the agent.
        if response.is_error and resume_session:
            logger.info(
                "Agent %s terminal resume failed; retrying with a fresh session",
                agent.id,
            )
            response = await self.terminal.invoke(
                prompt=prompt,
                cwd=envelope.cwd,
                env=envelope.env,
                allowed_tools=allowed_tools,
                resume_session=None,
            )

        # Persist the (possibly new) session id so the next task resumes it.
        new_session = getattr(response, "session_id", None)
        if new_session and new_session != resume_session:
            try:
                session_file.write_text(str(new_session), encoding="utf-8")
            except OSError:
                logger.debug("Could not persist claude session id for %s", agent.id)

        if response.is_error:
            task.status = "exception"
            task.error = f"Terminal error: {response.content[:200]}"
            assert agent.task_queue is not None
            agent.task_queue.exceptions.append(task)
            agent.tasks_escalated_today += 1
            logger.error(f"Terminal execution failed for {agent.id}: {response.content[:100]}")
            return True

        task.status = "done"
        task.outcome = response.content[:500] if response.content else "Completed via terminal"
        agent.tasks_completed_today += 1
        self._record_done(agent, task)

        # Store as memory
        await self.memory.store(
            agent_id=agent.id,
            content=f"Task: {task.description}. Outcome (terminal): {task.outcome[:200]}",
            tags=["cycle", "task", "terminal"],
            importance=5.0 + task.priority,
        )

        logger.info(f"Agent {agent.id} completed task via terminal: {task.description[:60]}")
        return True

    # ------------------------------------------------------------------
    # Agent-as-driver: detached, steerable dev sessions (Slot A + Slot B)
    # ------------------------------------------------------------------

    _DEV_SESSION_TIMEOUT_S = 1800.0  # 30-min runaway backstop, NOT a work cap

    # A member's session is carried on from one task to the next while what it
    # carries is small. Every call a session makes reads its whole conversation
    # again, so a session never renewed makes each call dearer than the last:
    # in the week of 8 Dec 2026 two members' calls each carried a median of
    # 465,000 tokens of earlier work (870,000 at the ninetieth percentile),
    # re-reading was 72% of what the team used at the published prices, the
    # model writing anything was 8%, and the week's allowance was gone on the
    # fifth day. What a new session needs of the old is in its orders, its
    # procedures and its memory, which every session is handed.
    _SESSION_CARRY_MAX_TOKENS = 60_000
    _SESSION_TAIL_BYTES = 512 * 1024

    def _carried_tokens(self, cwd: Path, session_id: str) -> int | None:
        """What the last call of session *session_id* read: its conversation so
        far, in tokens. None when its record cannot be found or read."""
        try:
            records = list((cwd / ".claude" / "projects").glob(f"*/{session_id}.jsonl"))
        except OSError:
            return None
        if not records:
            return None
        try:
            with records[0].open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - self._SESSION_TAIL_BYTES))
                tail = fh.read().decode("utf-8", "replace")
        except OSError:
            return None
        for line in reversed(tail.splitlines()):
            if '"usage"' not in line:
                continue
            try:
                usage = (json.loads(line).get("message") or {}).get("usage") or {}
            except (ValueError, AttributeError):
                continue  # the first line of the tail may be cut in two
            read = sum(
                int(usage.get(k) or 0)
                for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            )
            if read:
                return read
        return None

    def _session_to_carry_on(self, agent: Agent, cwd: Path) -> str | None:
        """The session the member's next task carries on, or None for a new one."""
        try:
            prior = (cwd / ".claude_session").read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not prior:
            return None
        carried = self._carried_tokens(cwd, prior)
        if carried is not None and carried > self._SESSION_CARRY_MAX_TOKENS:
            logger.info(
                "Agent %s starts a new session: the last one carried %d tokens into every call",
                agent.id,
                carried,
            )
            return None
        return prior

    def _dispatch_dev_session(self, agent: Agent, task: Task) -> bool:
        """Launch (or defer) a detached dev session for a terminal task.

        Returns True (handled) in every case: launched and now in-flight, or
        deferred because the agent is at its 2-session cap (the task stays
        pending and a later cycle launches it). Never blocks the cycle.
        """
        # A session is known by what its task is, never by where the task
        # sits: ``task-4`` is the fourth line of the plan, and the plan is
        # rewritten while sessions run.
        session_key = _task_key(task.description) or task.id
        if self.dev_sessions.is_in_flight(agent.id, session_key):
            # A rewritten plan lists the task as open again; it is not.
            task.status = "in_progress"
            return True  # a session already owns this task
        ctx = self._terminal_context_for_session(agent, task)
        launched = self.dev_sessions.launch(
            agent.id,
            session_key,
            lambda: self._session_for(agent, task, ctx),
        )
        if launched:
            task.status = "in_progress"
            logger.info(
                "Agent %s now driving a dev session: %s",
                agent.id,
                task.description[:60],
            )
        # If not launched (at cap) the task stays pending for a later cycle.
        return True

    def _terminal_context_for_session(self, agent: Agent, task: Task) -> dict[str, Any]:
        """Assemble the same execution context the synchronous terminal path
        builds — prompt, cwd, env (creds + private CLAUDE_CONFIG_DIR), allowed
        tools, resumed session — so a driven session behaves identically."""
        identity = agent.read_all_identity()
        prompt = (
            f"You are {agent.id}. Execute this task:\n\n{task.description}\n\n"
            f"## Your Responsibilities\n{identity.get('responsibilities', '')}\n\n"
            "Do the work end to end. When done, summarise what you did and the outcome."
        )
        shipped = self._shipped_today_context(agent)
        if shipped:
            prompt += "\n\n" + shipped
        meter = self._model_meter_context(agent)
        if meter:
            prompt += "\n\n" + meter
        floor = self._factory_context(agent)
        if floor:
            prompt += "\n\n" + floor
        orders = self._mission_orders_for_hands(agent)
        if orders:
            prompt += "\n\n" + orders
        verdicts = self._world_verdicts_context(agent)
        if verdicts:
            prompt += "\n\n" + verdicts
        chat_env = self._chat_session_env(agent, task)
        if chat_env:
            from cortiva.core import teamchat as _tc

            prompt += "\n\n" + _tc.session_guide(self.agents_dir, agent.id)
            prompt += "\n\n" + _tc.memory_guide(agent.id)
            from cortiva.core import measures as _me

            prompt += "\n\n" + _me.guide()
            from cortiva.core import images as _im

            if _im.config():
                prompt += "\n\n" + _im.guide(by=agent.directory.name)
            way = self._stages_context(agent)
            if way:
                from cortiva.core import stages as _st

                prompt += "\n\n" + way + "\n\n" + _st.guide()
            proving = self._mission_team_guide(agent)
            if proving:
                prompt += "\n\n" + proving
            numbers = self._measures_context(agent)
            if numbers:
                prompt += "\n\n" + numbers
        cwd = agent.directory / "workspace"
        cwd.mkdir(parents=True, exist_ok=True)
        envelope = self.isolation.prepare_terminal_env(agent_id=agent.id, cmd=[], cwd=cwd)

        creds: dict[str, str] = {}
        if self.credential_provider is not None:
            try:
                creds.update(self.credential_provider.get_env(agent.id))
            except Exception:
                logger.exception("Credential provider failed for %s", agent.id)
        creds.update(load_agent_credentials(agent.directory))

        config_dir = cwd / ".claude"
        config_dir.mkdir(parents=True, exist_ok=True)
        creds["CLAUDE_CONFIG_DIR"] = str(config_dir)
        creds["CORTIVA_AGENT_DIR"] = str(agent.directory)
        creds.update(chat_env)

        # Commit as the agent (real name + workforce email), never a co-author.
        git_name, git_email = self._agent_git_identity(agent)
        creds["GIT_AUTHOR_NAME"] = git_name
        creds["GIT_AUTHOR_EMAIL"] = git_email
        creds["GIT_COMMITTER_NAME"] = git_name
        creds["GIT_COMMITTER_EMAIL"] = git_email
        creds.update(self._ensure_git_attribution(agent, cwd))

        session_file = cwd / ".claude_session"
        resume_session = self._session_to_carry_on(agent, cwd)

        base_env = dict(envelope.env) if envelope.env is not None else dict(os.environ)
        env = {**base_env, **creds}
        allowed_tools = self.policy_manager.get(agent.id).tools.effective_allowed()
        return {
            "prompt": prompt,
            "cwd": envelope.cwd if envelope.cwd is not None else cwd,
            "env": env,
            "allowed_tools": allowed_tools,
            "resume_session": resume_session,
            "session_file": session_file,
        }

    async def _session_for(self, agent: Agent, task: Task, ctx: dict[str, Any]) -> Any:
        """Run the session and stamp its result with what the task was, so
        the result finds its task again after the plan has been rewritten."""
        result = await self._run_dev_session(agent, task, ctx)
        result.meta.setdefault("task_key", _task_key(task.description))
        result.meta.setdefault("description", task.description)
        result.meta.setdefault("priority", task.priority)
        return result

    @staticmethod
    def _task_for_result(agent: Agent, result: Any) -> Task | None:
        """The task a finished session belongs to: matched on what the task
        is, across subtasks too. ``None`` when the plan no longer has it."""
        tasks = agent.task_queue.tasks if agent.task_queue is not None else []
        every = [x for t in tasks for x in (t, *(t.subtasks or []))]
        key = str((result.meta or {}).get("task_key") or "")
        if not key:
            by_id = next((t for t in every if t.id == result.task_id), None)
            return by_id or next(
                (t for t in every if _task_key(t.description) == result.task_id), None
            )
        hits = [t for t in every if _task_key(t.description) == key]
        open_hit = next((t for t in hits if t.status not in ("done", "skipped")), None)
        return open_hit or (hits[0] if hits else None)

    async def _run_dev_session(
        self,
        agent: Agent,
        task: Task,
        ctx: dict[str, Any],
    ):
        """Drive Slot A (the work) as a live, steerable session, then have Slot
        B (Claude) question its output. Returns a SessionResult the agent reaps.

        The agent (Myelin/Qwen) decides *when* to verify; the verification
        itself is Claude's — so we never ask the local model to validate
        Claude's technical work.
        """
        from cortiva.adapters.terminal.claude_session import Checkpoint, ClaudeSession
        from cortiva.core.dev_sessions import SessionResult

        model = getattr(self.terminal, "_model", None)
        # What this agent already knows about work like this goes in front
        # of the session. Left to the session to look up, nobody looked
        # (Mini-2, Nov 2026: one search in 60 sessions).
        known = await self._know_how_for(agent, task)
        if known:
            ctx = {**ctx, "prompt": ctx["prompt"] + "\n\n" + known}
        from cortiva.core import watcher as _wa

        # The procedure for this kind of work, with whether it has held.
        try:
            proc = await asyncio.wait_for(
                _wa.match(
                    agent.directory,
                    str(task.description),
                    _task_key(task.description),
                    self._watcher_ask(agent),
                ),
                timeout=30.0,
            )
        except Exception:  # noqa: BLE001
            logger.debug("watcher match failed for %s", agent.id, exc_info=True)
            proc = None
        if proc is not None:
            try:
                earlier = await asyncio.wait_for(
                    _wa.reported_done(
                        self._watcher_ask(agent),
                        proc,
                        str(task.description),
                        _task_key(task.description),
                    ),
                    timeout=30.0,
                )
            except Exception:  # noqa: BLE001
                earlier = None
            if earlier is not None:
                logger.info(
                    "Watcher: %s is given again what it reported done: %s",
                    agent.id,
                    str(earlier.get("desc"))[:80],
                )
            shown = _wa.block(proc, _task_key(task.description), earlier=earlier)
            ctx = {**ctx, "prompt": ctx["prompt"] + "\n\n" + shown}
            logger.info(
                "Watcher: %s starts from its procedure for: %s", agent.id, proc["kind"][:80]
            )
        # Every step the session takes, as it takes it, for the watcher.
        trail: list[str] = []
        # Whose credentials it opened, other than the member's own.
        borrowed: set[str] = set()

        async def _drive(resume: str | None, prompt: str = "") -> tuple[str, str, int, bool]:
            """Run one Slot-A session. Returns (final_text, session_id, tools, is_error)."""
            s = ClaudeSession(
                cwd=ctx["cwd"],
                model=model,
                env=ctx["env"],
                allowed_tools=ctx["allowed_tools"] or None,
                resume=resume,
            )
            final, sid, tools, err = "", "", 0, False
            await s.start(prompt or ctx["prompt"])
            try:
                async for ev in s.events():
                    if ev.session_id:
                        sid = ev.session_id
                    if ev.checkpoint is Checkpoint.TOOL or ev.checkpoint is Checkpoint.DESTRUCTIVE:
                        tools += 1
                        trail.append(_wa.step_line(ev.tool_name, ev.tool_input))
                        for other in (
                            self._others_credentials(agent, ev.tool_name, ev.tool_input) - borrowed
                        ):
                            borrowed.add(other)
                            logger.warning(
                                "Own name: %s's session read %s's credentials during: %s",
                                agent.id,
                                other,
                                task.description[:120],
                            )
                        if ev.checkpoint is Checkpoint.DESTRUCTIVE:
                            logger.info(
                                "Agent %s session: destructive step %s",
                                agent.id,
                                ev.tool_name,
                            )
                    elif ev.checkpoint is Checkpoint.DONE:
                        final, err = ev.text, ev.is_error
                        break
            finally:
                await s.close()
            return final, sid, tools, err

        try:
            final, sid, tools, err = await asyncio.wait_for(
                _drive(ctx["resume_session"]),
                timeout=self._DEV_SESSION_TIMEOUT_S,
            )
            # Stale session id errors immediately — retry once from a clean one.
            if err and ctx["resume_session"]:
                final, sid, tools, err = await asyncio.wait_for(
                    _drive(None),
                    timeout=self._DEV_SESSION_TIMEOUT_S,
                )
        except TimeoutError:
            return SessionResult(
                agent_id=agent.id,
                task_id=task.id,
                ok=False,
                error=f"session exceeded {self._DEV_SESSION_TIMEOUT_S:.0f}s backstop",
            )
        except Exception as exc:  # noqa: BLE001
            return SessionResult(
                agent_id=agent.id,
                task_id=task.id,
                ok=False,
                error=f"session error: {exc}",
            )

        if sid:
            try:
                ctx["session_file"].write_text(sid, encoding="utf-8")
            except OSError:
                pass

        if err or not final:
            return SessionResult(
                agent_id=agent.id,
                task_id=task.id,
                ok=False,
                error=(final or "session produced no result")[:300],
                session_id=sid,
                tools_used=tools,
            )

        # Slot B questions Slot A's output — on a model NEVER weaker than the
        # one that did the work (a weak critic just rubber-stamps a strong
        # producer). Same model as Slot A here; the real upgrade is a DIFFERENT
        # strong family (e.g. Qwen-Max) so the reviewer doesn't share the
        # producer's blind spots — verify with a different lineage than you
        # produced with.
        critique = await self._slot_b_critique(
            task.description,
            final,
            model,
            self._mission_orders_for_hands(agent, report=False),
            steps=trail[-_wa.MAX_STEPS_SEEN :],
        )
        # The debrief: the same session, still holding everything it did,
        # is asked for how it got there and what went wrong on the way.
        # Asked to do this unprompted at the end of its work, a session
        # almost never did (one note in 39 sessions, Mini-2 2026-11-17).
        steps_taken = trail[-_wa.MAX_STEPS_SEEN :]
        if self._wants_debrief(tools, sid, ctx["env"]):
            try:
                await asyncio.wait_for(
                    _drive(sid, self._debrief_prompt(task.description, critique)),
                    timeout=self._DEBRIEF_TIMEOUT_S,
                )
            except Exception:  # noqa: BLE001
                logger.debug("debrief failed for %s", agent.id, exc_info=True)
        from cortiva.core import asks as _asks

        return SessionResult(
            agent_id=agent.id,
            task_id=task.id,
            ok=True,
            outcome=final[:500],
            session_id=sid,
            tools_used=tools,
            critique=critique,
            # What the session says it put into a live system as a trial
            # is read from the whole report, not the part that is kept.
            meta={
                "trail": steps_taken,
                "trials": _asks.parse_trials(final),
                "borrowed": sorted(borrowed),
            },
        )

    async def _slot_b_critique(
        self,
        task_desc: str,
        outcome: str,
        model: str | None,
        orders: str = "",
        *,
        steps: list[str] | None = None,
    ) -> str:
        """Slot B: a Claude pass that challenges Slot A's output, on a model at
        least as capable as the one that produced it (``model`` = Slot A's; None
        = the CLI default). One-line verdict, or '' if unavailable. Best-effort.

        It reads the report against what the session ran (``steps``), in one
        turn and with no tools of its own. Asked only whether the work was
        complete and left to find out, it went looking: 1,825 reviews in five
        days ran 5,477 commands, most of them refused for want of an approval
        nobody was there to give, and not one review said the work was sound.
        Each cost more than many of the sessions it reviewed, and a session
        records how it did a thing only where the reviewer does not dispute
        it (Mini-2, 8 to 12 Dec 2026)."""
        try:
            from cortiva.skills.claude_code_deep_think.wrapper import deep_think

            ran = "\n".join(f"- {str(step)[:300]}" for step in (steps or []) if str(step).strip())
            shown = (
                "What their session ran, in order (the commands and files, not what came "
                f"back):\n{ran}"
                if ran
                else "Their session ran nothing: no command, no file, no call."
            )
            res = await asyncio.to_thread(
                deep_think,
                (
                    "You are a senior reviewer. A colleague was asked to do this "
                    f"task:\n{task_desc}\n\nThey report:\n{outcome}\n\n{shown}\n\n"
                    "In ONE line: does the report do what was asked, and does what they ran "
                    "support it? Name what is claimed with no step behind it, or asked and "
                    "not done. Finding that nothing had changed and leaving it alone is sound "
                    "work when the steps show they looked. If the report follows from the "
                    "steps and does what was asked, reply 'LGTM'. Use no tools and write no "
                    "files: judge from what is above." + (f"\n\n{orders}" if orders else "")
                ),
                timeout_s=90.0,
                extra_args=(["--model", model] if model else []) + ["--max-turns", "1"],
            )
            return (res.text or "").strip()[:300]
        except Exception:
            return ""

    def _no_hands_keys(self) -> set[tuple[str, str]]:
        """(agent id, task key) pairs whose last dev session used no tools."""
        keys = getattr(self, "_no_hands", None)
        if keys is None:
            keys = set()
            self._no_hands = keys
        return keys

    async def _reap_dev_sessions(self, agent: Agent) -> None:
        """Apply finished detached sessions to the agent's own queue — done at
        the start of its cycle, single-threaded, so no concurrent state races."""
        if not self._dev_sessions_enabled or agent.task_queue is None:
            return
        for r in self.dev_sessions.drain_completed(agent.id):
            found = self._task_for_result(agent, r)
            # The plan moved on while the session worked. The work was still
            # done: it is recorded and remembered, or it is launched again
            # (Mini-2, 2026-11-17: 19 of 26 finished sessions left no trace,
            # and one task ran six times in two hours).
            moved = "" if found is not None else " (the plan had moved on)"
            task = found or Task(
                id=r.task_id,
                description=str((r.meta or {}).get("description") or r.task_id),
                priority=int((r.meta or {}).get("priority") or 0),
            )
            if r.ok and r.tools_used <= 0:
                # Claude answered in prose and touched nothing — no file, no
                # command, no GitHub call. That is not a delivery: 41 of the
                # 280 sessions reaped on 2026-11-06 ended this way (24 the
                # CEO's: 'Route CI status request to CTO', 'Delegate to CTO')
                # and each was marked done and remembered as done. A task that
                # needs no hands is the local model's; it goes back to pending
                # and the next attempt does not get a session.
                task.status = "pending"
                task.outcome = ""
                self._no_hands_keys().add((agent.id, _task_key(task.description)))
                logger.warning(
                    "Agent %s dev session used no tools — not done, back to the local model: %s%s",
                    agent.id,
                    task.description[:50],
                    moved,
                )
                continue
            if r.ok:
                task.status = "done"
                task.outcome = r.outcome or "Completed via dev session"
                agent.tasks_completed_today += 1
                self._record_done(agent, task)
                note = f"Task: {task.description}. Outcome: {task.outcome[:200]}"
                if r.critique and r.critique.upper() != "LGTM":
                    note += f" | Reviewer: {r.critique[:150]}"
                # What the hands said to colleagues and were told comes back
                # to the mind, or it never knows what was agreed in its name.
                said = getattr(self, "_chat_transcripts", {}).pop((agent.id, r.task_id), None)
                if said:
                    note += " | Chat: " + " ; ".join(said)[:600]
                try:
                    await self.memory.store(
                        agent_id=agent.id,
                        content=note,
                        tags=["cycle", "task", "dev_session"],
                        importance=5.0 + task.priority,
                    )
                except Exception:
                    logger.debug("memory store failed for reaped session", exc_info=True)
                self._keep_own_trials(
                    agent, list((r.meta or {}).get("trials") or []), task.description
                )
                try:
                    self._place_borrowed_name(
                        agent, list((r.meta or {}).get("borrowed") or []), task.description
                    )
                except Exception:
                    logger.exception("could not show whose name was borrowed by %s", agent.id)
                self._tell_watcher(
                    agent,
                    "did",
                    task_key=_task_key(task.description),
                    desc=task.description[:600],
                    said=task.outcome[:500],
                    critique=(r.critique or "")[:300],
                    trail=list((r.meta or {}).get("trail") or []),
                    notes=self._watch_notes().pop((agent.id, r.task_id), []),
                )
                logger.info(
                    "Agent %s dev session done (%d tools): %s%s",
                    agent.id,
                    r.tools_used,
                    task.description[:50],
                    moved,
                )
            else:
                task.status = "exception"
                task.error = r.error[:200]
                self._watch_notes().pop((agent.id, r.task_id), None)
                self._tell_watcher(
                    agent,
                    "failed",
                    task_key=_task_key(task.description),
                    why=r.error[:200],
                )
                if found is not None:
                    agent.task_queue.exceptions.append(task)
                    agent.tasks_escalated_today += 1
                logger.warning(
                    "Agent %s dev session failed: %s — %s%s",
                    agent.id,
                    task.description[:50],
                    r.error[:120],
                    moved,
                )

    async def _conscious_plan(
        self,
        agent: Agent,
        identity: dict[str, str],
        context: str,
        prompt: str,
        *,
        call_type: str = "plan",
        on_success: Any = None,
    ) -> str | None:
        """Make a consciousness call for planning and handle budget.

        Returns the response content, or None if budget was exhausted.
        Calls ``on_success(content)`` if provided.
        """
        can_plan = False
        approval = None
        if self.budget_manager:
            approval = self.budget_manager.request_budget(agent.id, "normal")
            can_plan = approval.approved
        else:
            can_plan = agent.spend_consciousness()

        if not can_plan:
            return None

        self._meter_model_call(agent, call_type)

        response = await self.consciousness.think(
            agent_id=agent.id,
            context=context,
            prompt=prompt,
            priority=Priority.NORMAL,
            metadata={"call_type": call_type},
        )
        self._meter_tokens(agent, call_type, response)

        self.session_manager.record(
            agent.id,
            prompt,
            response.content,
            call_type=call_type,
        )

        if self.budget_manager and approval and approval.backend:
            self.budget_manager.record_usage(
                agent.id,
                approval.backend,
                response.tokens_in,
                response.tokens_out,
            )
            agent.spend_consciousness()

        if on_success:
            on_success(response.content)

        return response.content

    # A directive (from a superior or a company mission) stays salient until
    # handled, then ages out as a backstop so it can't nag forever.
    _DIRECTIVE_TTL_DAYS = 3.0

    # GitHub feedback on the agent's OWN work (PR approved, CI failed, review
    # comment) stays salient until the thread reaches a terminal state — so an
    # approval doesn't evaporate after the one wake it was shown in. Backstop
    # TTL so a never-merged PR can't nag forever.
    _GITHUB_FEEDBACK_TTL_DAYS = 4.0

    # Inbound feedback (criticism/praise on the agent's work) weighs on affect
    # for a few days — long enough that a founder's rebuke keeps dragging
    # confidence until it's genuinely worked through, then ages out so it can't
    # haunt forever. The acute emotional hit fires once (the ``applied`` flag).
    _FEEDBACK_TTL_DAYS = 3.0

    # Repeated-blocker tripwire: the same blocker recurring N times in a window
    # is a human problem, not a retry problem. After this many hits of the same
    # signature, force an escalation to a human even if the agent didn't emit
    # one — so a stuck agent stops silently re-failing or working around it.
    _BLOCKER_TRIP_THRESHOLD = 3
    _BLOCKER_TTL_HOURS = 24.0

    def _rank_weight_for(self, label: str) -> float:
        """How hard a directive should pull, by who it came from."""
        lo = (label or "").lower()
        if "founder" in lo:
            return 1.0
        if "your manager" in lo:
            return 0.7
        if "management chain" in lo:
            return 0.85
        return 0.5  # human colleague / other authority

    def _record_directives(
        self,
        agent: Agent,
        priority: list[dict],
        authority: dict[str, str],
    ) -> None:
        """Persist authority-sourced mail as durable, open directives.

        Idempotent by (from, subject): re-seeing the same mail doesn't dup it.
        """
        import json
        from datetime import UTC, datetime

        def _addr(s: str) -> str:
            m = re.search(r"[\w.+-]+@[\w.-]+", s or "")
            return m.group(0).lower() if m else (s or "").strip().lower()

        path = agent.directory / "directives.json"
        existing: list[dict] = []
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8")) or []
            except (ValueError, OSError):
                existing = []
        seen = {(d.get("from_addr", ""), d.get("subject", "")) for d in existing}
        now = datetime.now(UTC).isoformat()
        added = False
        for m in priority:
            frm = _addr(m.get("from", ""))
            subj = str(m.get("subject", "")).strip()
            key = (frm, subj)
            if key in seen:
                continue
            label = authority.get(frm, "")
            blob = (subj + " " + str(m.get("text", ""))).lower()
            mission = ("mission" in blob) or ("top priority" in blob)
            # A directive is a deliverable the agent OWES — so it becomes a
            # tracked commitment: pressure builds, and it resolves ONLY when
            # that commitment is delivered (the org actually moved), never when
            # the agent merely replies. This is what stops a directive being
            # laundered out by an unrelated reply to the same person.
            commitment_id = ""
            # Anything the directive points at is resolved before it is ever
            # planned on (see _ground_directives) — an unreadable link must
            # surface as "I can't read this", never be filled in from memory.
            from cortiva.core.grounding import extract_github_refs

            refs = extract_github_refs(subj + " " + str(m.get("text") or ""))
            try:
                from datetime import timedelta

                from cortiva.core import commitments as _cm

                # Name the work, not the mail: a commitment that reads
                # "Action the directive: <subject>" was delivered by replying
                # to the subject line (2026-11-05). When the directive points
                # at GitHub work, the deliverable is that work.
                what = f"Action the directive: {subj}"
                if refs:
                    what += (
                        " — deliver "
                        + ", ".join(r["url"] for r in refs)
                        + (" (closes when the issue/PR is closed; a reply is not delivery)")
                    )
                c = _cm.register(
                    agent.directory,
                    to=m.get("from", "") or frm,
                    what=what,
                    due=(datetime.now(UTC) + timedelta(days=2)).isoformat(),
                    effort_hours=2.0,
                )
                commitment_id = c.id
            except Exception:
                logger.debug("directive→commitment register failed", exc_info=True)
            existing.append(
                {
                    "from_addr": frm,
                    "from": m.get("from", ""),
                    "label": label,
                    "subject": subj,
                    "snippet": (m.get("text") or "").strip().replace("\n", " ")[:240],
                    "references": refs,
                    "rank_weight": self._rank_weight_for(label),
                    "mission": mission,
                    "opened_at": now,
                    "status": "open",
                    "commitment_id": commitment_id,
                }
            )
            seen.add(key)
            added = True
        if added:
            try:
                path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
            except OSError:
                logger.debug("could not persist directives", exc_info=True)

    def _open_directives(self, agent: Agent) -> list[dict]:
        """Open directives, with handled/expired ones pruned.

        Handled = the directive's linked COMMITMENT was delivered (or
        withdrawn) — the work actually got done. This replaced 'the agent
        emailed the originator since it opened', which laundered a directive
        out the instant she replied to that person about ANYTHING (a reply
        about an unrelated thread silently dismissed the founder's
        'stop MarketMesh' order). Expired = older than the TTL backstop. Both
        are dropped; the file self-cleans.
        """
        import json
        from datetime import UTC, datetime

        path = agent.directory / "directives.json"
        if not path.exists():
            return []
        try:
            items = json.loads(path.read_text(encoding="utf-8")) or []
        except (ValueError, OSError):
            return []
        now = datetime.now(UTC)
        # A directive is handled only when its linked commitment is delivered —
        # never on a bare reply.
        comm_by_id: dict[str, Any] = {}
        try:
            from cortiva.core import commitments as _cm

            comm_by_id = {c.id: c for c in _cm.load(agent.directory)}
        except Exception:
            comm_by_id = {}
        still_open: list[dict] = []
        for d in items:
            if d.get("status") != "open":
                continue
            try:
                opened = datetime.fromisoformat(str(d.get("opened_at")))
            except (ValueError, TypeError):
                opened = now
            if (now - opened).total_seconds() > self._DIRECTIVE_TTL_DAYS * 86400:
                continue  # expired backstop
            # A directive that points at GitHub work is handled by the WORLD,
            # not by the agent's bookkeeping: it stays open while any issue/PR
            # it references is open, and closes once they are all closed —
            # whatever the linked commitment says. (2026-11-05: "focus all
            # attention on #228" was closed by an email reply while #228 sat
            # untouched.)
            refs = [r for r in d.get("references") or [] if r.get("status") == "read"]
            if refs and any(r.get("state") == "open" for r in refs):
                still_open.append(d)
                continue
            if refs and all(r.get("state") in ("closed", "merged") for r in refs):
                continue  # the thing it pointed at is done → directive handled
            cid = str(d.get("commitment_id") or "")
            c = comm_by_id.get(cid) if cid else None
            if c is not None and c.status == "delivered" and not self._delivered_by_reply(c, d):
                continue  # the owed work was delivered → directive handled
            # A withdrawn commitment does NOT close a directive. The node's
            # inbound-mail reconciler can withdraw on a local-model reading of
            # a reply — the founder's "reset behind the new objective" was read
            # as cancelling the objective (2026-11-05). Only delivery closes a
            # directive; a real release must come from the originator in words
            # the agent acts on, not from a classifier.
            still_open.append(d)
        # Self-clean: rewrite only the open set if we pruned anything.
        if len(still_open) != len([d for d in items if d.get("status") == "open"]):
            try:
                path.write_text(json.dumps(still_open, indent=2), encoding="utf-8")
            except OSError:
                pass
        return still_open

    # A directive whose own words ask for a message back ("send me", "reply",
    # "email me", "let me know") IS delivered by an email to the originator.
    _DIRECTIVE_ASKS_FOR_REPLY = (
        "send me",
        "email me",
        "reply",
        "respond",
        "let me know",
        "write back",
        "report back",
        "update me",
    )

    @classmethod
    def _delivered_by_reply(cls, commitment: Any, directive: dict) -> bool:
        """True when the only 'delivery' of a directive's commitment was an
        email back to the person who gave it.

        2026-11-05: the CEO's commitment for "Priority Number 1" was verified
        as 'email to alexander.browne — "Re: Priority Number 1"', went
        ``delivered``, and the directive was pruned as handled — the reply
        asked the founder to paste the issue. Asking a question back is not
        doing the work, unless the directive itself asked for a message.
        """
        originator = str(directive.get("from_addr") or "").lower()
        to = str(getattr(commitment, "to", "") or "").lower()
        if originator and originator not in to:
            return False  # delivered to someone else — a real hand-off
        words = f"{directive.get('subject', '')} {directive.get('snippet', '')}".lower()
        if any(k in words for k in cls._DIRECTIVE_ASKS_FOR_REPLY):
            return False  # the directive wanted a message; a message delivers it
        artifact = str(getattr(commitment, "artifact", "") or "").lower()
        verification = str(getattr(commitment, "verification", "") or "").lower()
        if not artifact.strip():
            return True  # nothing in the world to point at — only the reply
        return (
            "outbox/email" in artifact
            or artifact.endswith(".eml")
            or artifact.startswith("mailto:")
            or verification.startswith("email")
        )

    # Verbs that name a deliverable — a side-effect in the world, not just an
    # internal thought. If a task says it, "done" requires the side-effect.
    _DELIVERABLE_VERBS = (
        "reply",
        "respond",
        "email",
        "send",
        "write to",
        "report to",
        "publish",
        "circulate",
        "distribute",
        "share with",
        "announce",
        "submit",
        "deliver",
        "ship",
        "release",
        "commit",
        "open a pr",
        "raise a pr",
        "merge",
        "file an issue",
        "document",
        "draft and send",
        "notify",
        "inform",
        "update the team",
        "get back to",
    )

    # Words that are as often the thing read as the act of sending it. They
    # name a deliverable only where a verb stands: at the start, or after
    # "to", "and", "then" or a break.
    _DELIVERABLE_NOUNS = ("email", "document", "release", "commit")
    _DELIVERABLE_RE = (
        lambda verbs, nouns: re.compile(
            r"\b(?:"
            + "|".join(re.escape(v).replace(r"\ ", r"\s+") for v in verbs if v not in nouns)
            + r")(?:s|es|ed|d|ing)?\b"
            + r"|(?:^|\b(?:to|and|then|please)\s+|[,;:.]\s*)(?P<noun>"
            + "|".join(nouns)
            + r")\b"
        )
    )(_DELIVERABLE_VERBS, _DELIVERABLE_NOUNS)

    @classmethod
    def _deliverable_named(cls, description: str) -> str:
        """The word in a task that names something to send out, or "".

        Read as words. Read as letters, "metrics ownership" named a thing to
        ship and "review Andre's email" named an email to send: two reviews
        that owed nobody anything were marked not done and ran again five and
        nine times in an hour, until their owner wrote to the founder that the
        planner was regenerating finished work (Mini-2, 2026-11-19)."""
        desc = cls._STATUS_MARK_RE.sub("", description or "").strip().lower()
        found = cls._DELIVERABLE_RE.search(desc)
        return (found.group("noun") or found.group(0)) if found else ""

    def _task_delivered(self, task: Task, suffix: Any) -> bool:
        """True if completing this task is honest.

        A task whose description names a deliverable (reply / send / publish /
        commit / document …) is only delivered when a matching side-effect
        actually went out this turn — an email, a document, a peer message, an
        escalation, or a completed assignment. A task that names no deliverable
        (thinking, reviewing, deciding) is delivered by being executed.

        Terminal/hands-on tasks never reach this path (they return earlier from
        the terminal executor), so we don't second-guess code work here.
        """
        if not self._deliverable_named(task.description or ""):
            return True
        if suffix is None:
            return False
        # Did a real outward artifact get emitted this turn?
        return bool(
            getattr(suffix, "email", None)
            or getattr(suffix, "document", None)
            or getattr(suffix, "messages", None)
            or getattr(suffix, "escalation", None)
            or getattr(suffix, "complete_assignment", None)
            or getattr(suffix, "delegate", None)
        )

    async def _ground_directives(self, agent: Agent) -> None:
        """Resolve every open directive's references that aren't read yet.

        Runs before the salience block is built (wake and reassess), so what
        the agent plans on is the resource's real content — or an explicit
        "could not read" it must act on rather than paper over. Unreadable
        references are retried each time, so a fixed token or granted access
        shows up on the next wake without anyone re-sending the directive.
        """
        import json
        from pathlib import Path

        from cortiva.core.grounding import read_github_ref

        path = Path(agent.directory) / "directives.json"
        if not path.exists():
            return
        try:
            items = json.loads(path.read_text(encoding="utf-8")) or []
        except (ValueError, OSError):
            return
        from cortiva.core.grounding import extract_github_refs

        changed = False
        for d in items:
            if d.get("status") == "open" and "references" not in d:
                # Recorded before grounding existed — resolve from what we kept.
                d["references"] = extract_github_refs(
                    f"{d.get('subject', '')} {d.get('snippet', '')}"
                )
                changed = True
        # Unread references first (a fixed token shows up next wake); then
        # references already read whose issue/PR is still open, so a directive
        # closes when the world closes it (see _open_directives), not before.
        pending = [
            (d, r)
            for d in items
            if d.get("status") == "open"
            for r in d.get("references") or []
            if r.get("status") != "read"
        ] + [
            (d, r)
            for d in items
            if d.get("status") == "open"
            for r in d.get("references") or []
            if r.get("status") == "read" and r.get("state") == "open"
        ]
        if not pending:
            if changed:
                try:
                    path.write_text(json.dumps(items, indent=2), encoding="utf-8")
                except OSError:
                    pass
            return
        readers = self._reading_access(agent)
        for _d, ref in pending[:8]:
            resolved: dict[str, Any] | None = None
            for via, token in readers or [(agent.id, "")]:
                try:
                    attempt = await asyncio.to_thread(read_github_ref, ref, token)
                except Exception:
                    logger.debug("grounding failed for %s", ref.get("url"), exc_info=True)
                    continue
                if resolved is None or attempt.get("status") == "read":
                    resolved = attempt
                    if attempt.get("status") == "read":
                        resolved.pop(
                            "reason", None
                        )  # an earlier failure's reason is not this read's
                        if via != agent.id:
                            resolved["read_via"] = via
                        break
            if resolved is None:
                continue
            if ref.get("status") == "read" and resolved.get("status") != "read":
                continue  # a blip on re-check must not void what was read
            if resolved != ref:
                ref.clear()
                ref.update(resolved)
                changed = True
                if resolved.get("status") == "unreadable":
                    logger.warning(
                        "Agent %s cannot read %s (%s) — directive stays ungrounded",
                        agent.id,
                        ref.get("url"),
                        resolved.get("reason"),
                    )
        if changed:
            try:
                path.write_text(json.dumps(items, indent=2), encoding="utf-8")
            except OSError:
                logger.debug("could not persist grounded directives", exc_info=True)

    @staticmethod
    def _render_references(refs: list[dict], originator: str) -> list[str]:
        out: list[str] = []
        for r in refs:
            url = r.get("url", "")
            if r.get("status") == "read":
                excerpt = (r.get("excerpt") or "").strip().replace("\n", " ")
                out.append(
                    f"  📎 {url} — **{r.get('title') or '(untitled)'}** "
                    f"({r.get('kind', 'issue')}, {r.get('state', '?')})  \n"
                    f"    {excerpt[:600] or '(no description)'}"
                )
                if r.get("read_via"):
                    out[-1] += f"  \n    _(read with {r['read_via']}'s access — you have none)_"
            else:
                out.append(
                    f"  ⛔ {url} — you could **NOT** read this "
                    f"({r.get('reason') or 'not resolved yet'}). "
                    "You do not know what it says. **Do not guess, infer, or "
                    "reconstruct its content from memory** — nothing you plan "
                    "or delegate on it is valid until you have the actual text. "
                    f"Get it first: ask {originator} to paste it, or ask a "
                    "colleague with GitHub access to read it to you, or ask "
                    "the operator for access. That request IS the first step. "
                    "**Anything you previously planned, briefed or delegated "
                    "about this resource was built on a guess, not its content — "
                    "treat it as void: tell the people you briefed to stop, and "
                    "do not mark it delivered.**"
                )
        return out

    # How long the "PRs opened today" lookup is reused before GitHub is asked
    # again — one bounded call per agent per few minutes, not per task.
    _SHIPPED_TODAY_TTL_S = 300.0

    async def _refresh_shipped_today(self, agent: Agent) -> None:
        """Refresh the cached list of PRs this agent opened today (one bounded
        GitHub call, off the event loop). Unknown stays unknown — never
        presented as "nothing opened"."""
        import time

        from cortiva.core.grounding import agent_github_token, prs_opened_since

        now = time.monotonic()
        last, _ = self._shipped_today.get(agent.id, (0.0, None))
        if last and now - last < self._SHIPPED_TODAY_TTL_S:
            return
        token = agent_github_token(Path(agent.directory))
        try:
            from datetime import UTC

            since = datetime.now(UTC).date().isoformat()
            prs = await asyncio.to_thread(prs_opened_since, token, since)
        except Exception:
            logger.debug("shipped-today lookup failed for %s", agent.id, exc_info=True)
            prs = None
        self._shipped_today[agent.id] = (now, prs)

    @staticmethod
    def _sent_emails_today(agent: Agent) -> list[str]:
        """One line per email this agent sent today, from its own outbox."""
        from datetime import UTC

        sent_dir = Path(agent.directory) / "outbox" / "email" / "sent"
        if not sent_dir.is_dir():
            return []
        today = datetime.now(UTC).date()
        rows: list[tuple[float, str]] = []
        for p in sent_dir.iterdir():
            if p.suffix != ".json":
                continue
            try:
                mtime = p.stat().st_mtime
                if datetime.fromtimestamp(mtime, UTC).date() != today:
                    continue
                e = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(e, dict):
                continue
            when = datetime.fromtimestamp(mtime, UTC).strftime("%H:%M")
            rows.append((mtime, f'- {when} email to {e.get("to", "?")} — "{e.get("subject", "")}"'))
        return [line for _, line in sorted(rows)][-20:]

    _CONTEXT_NOTED_CHARS = 60_000

    def _note_context(self, agent: Agent, kind: str, context: str) -> None:
        """Say in the log what a long context is made of, part by part.

        A context grows a block at a time and nothing says so. What a thought
        read went from a median of 6,000 tokens to 28,000 in three weeks; a
        member's "what next" was 140,000 characters, and the log of model
        calls, which keeps a context's length and its first lines, could not
        say of what (Mini-2, 15 Dec 2026)."""
        try:
            if len(context) >= self._CONTEXT_NOTED_CHARS:
                logger.info("Context for %s (%s): %s", agent.id, kind, makeup(context))
        except Exception:
            logger.debug("could not size the context for %s", agent.id, exc_info=True)

    def _meter_model_call(self, agent: Agent, call_type: str) -> None:
        """Count one model ask for this agent today (today/model_calls.json).
        Every consciousness call funnels through here; the count is shown
        back to the agent so thinking spent on re-asking what Myelin holds
        is visible, to her and over IPC."""
        try:
            _mm.bump(agent.directory, call_type)
        except Exception:
            logger.debug("model meter bump failed for %s", agent.id, exc_info=True)

    def _meter_tokens(self, agent: Agent, call_type: str, response: Any) -> None:
        """Account what an ask cost (the context it carried, the answer it
        produced) — sparing use is a token number, not just a count."""
        try:
            _mm.add_tokens(
                agent.directory,
                call_type,
                int(getattr(response, "tokens_in", 0) or 0),
                int(getattr(response, "tokens_out", 0) or 0),
            )
        except Exception:
            logger.debug("model meter token accounting failed for %s", agent.id, exc_info=True)

    def _model_meter_context(self, agent: Agent) -> str:
        try:
            return _mm.context_line(agent.directory)
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # The factory floor. "Build and write the code for those steps and then
    # process their work across that. The agent's job then becomes just
    # monitoring the factory they have created, tuning it, expanding it."
    # (founder, 2026-11-06). See core/factory.py for the station contract.
    # ------------------------------------------------------------------

    async def _run_through_station(self, agent: Agent, task: Task) -> bool:
        """Route the task through a ready station when one matches. Returns
        True when the floor took it (done or exception), False to fall
        through to the agent's own hands or head.

        Her own stations first. Then the team's: a ready station a colleague
        built and that is safe to run for somebody else (see
        ``factory.sharing_problem``) does the work for *this* agent — her id,
        her directory, her credentials — and stays its builder's. On
        Mini-2, 5-12 November 2026, one agent's station took "Track to
        delivery; mark the commitment delivered" while the other four did
        the identical step by hand about 350 times.

        Another route is not the floor's to take. A station is the route
        already built; on 20 November two members' "another route" tasks
        were taken by the station that submits the form, which answered each
        by submitting it again.

        Nor is a yes a colleague waits on, or going on with something asked
        for. On 7 December a member's station took "Waits on your yes:
        approve and merge" four times in two hours, answered each with a
        list of the open pull requests, and the task was closed each time
        with nothing approved.

        Nor is a step GitHub shows as owed: whether it has been taken is
        read from GitHub, and a station's answer is not that. And a run
        that worked is not yet the task done: what it answered is weighed
        against the task by whoever's task it is, once for each kind of
        task, before the task is closed (see ``factory.did_it_prompt``)."""
        from cortiva.core import asks as _as
        from cortiva.core import routes as _rt
        from cortiva.core import stages as _st

        if (task.description or "").startswith(
            (
                _rt.MARK,
                _rt.BOLD_MARK,
                _rt.LOOK_MARK,
                _rt.SEE_MARK,
                "Look behind the number",
                "Clean what is counted",
                _st.CHECK_MARK,
                _st.FIX_MARK,
                _st.STEER_MARK,
                _st.YES_MARK,
                _as.GO_ON_MARK,
            )
        ):
            return False
        author = ""
        try:
            station = _factory.match(
                _factory.stations(agent.directory, ready_only=True), task.description
            )
            if station is None:
                station = _factory.match_team(
                    _factory.team_stations(self._team_dirs(agent)),
                    task.description,
                    _factory.adopted(agent.directory),
                )
                author = station.author if station is not None else ""
        except Exception:
            logger.debug("station lookup failed for %s", agent.id, exc_info=True)
            return False
        if station is None:
            return False
        from cortiva.core import missions as _ms

        for m in _ms.for_agent(_ms.load(self.agents_dir), agent.id):
            if _factory.answers_only_to(
                station, str(m.get("title") or ""), task.description, strict=bool(author)
            ):
                # Mentioning the mission is not asking for the station.
                logger.info(
                    "Station %s answers only to the name of the mission; %s has it: %s",
                    station.name,
                    agent.id,
                    task.description[:80],
                )
                told: set[str] = getattr(self, "_station_named_told", None) or set()
                self._station_named_told = told
                if station.name not in told:
                    told.add(station.name)
                    _factory.add_notice(
                        station.directory.parent.parent,
                        f"Your station '{station.name}' listens for the name of the mission "
                        "and no more, so it was offered every task that mentions the mission. "
                        "It takes none of them now. Give it a phrase for the one thing it does.",
                    )
                return False
        if await self._github_owes(agent, task):
            logger.info(
                "Station %s is not given a step GitHub shows as owed; %s has it: %s",
                station.name,
                agent.id,
                task.description[:80],
            )
            return False
        if not author and _factory.already_failed_on(
            station, agent.directory, task.id, task.description
        ):
            # The station has not changed since it failed on this very task:
            # the task is hers to do, and her floor report says why.
            logger.info(
                "Station %s unchanged since it failed on this task; %s has it: %s",
                station.name,
                agent.id,
                task.description[:80],
            )
            return False
        run = await _factory.run_station(
            station,
            task_id=task.id,
            description=task.description,
            agent_id=agent.id,
            env=self._station_env(agent),
            agent_dir=agent.directory,
            author=author,
        )
        run.author = author
        missed = ""
        if (
            run.ok
            and not _factory.names_station(station, task.description)
            and not _factory.proven_on(station, agent.directory, task.description)
        ):
            try:
                missed = await self._station_missed(agent, station, task, run)
            except asyncio.CancelledError:
                # Cut short before it was weighed: kept as not shown to have
                # done the task, so the task is hers and not the station's again.
                run.ok = False
                run.error = f"{_factory.MISSED}: the cycle ended before its answer was weighed"
                _factory.record_run(agent.directory, run)
                raise
            if missed:
                run.ok = False
                run.error = f"{_factory.MISSED}: {missed}"[:300]
            else:
                run.weighed = True
        _factory.record_run(agent.directory, run)
        if author:
            # The builder's ledger too: her floor report shows whose work her
            # station did, and a failure for a colleague is hers to fix.
            from dataclasses import replace as _replace

            _factory.record_run(
                station.directory.parent.parent, _replace(run, author="", used_by=agent.id)
            )
        label = f"[station {station.name} by {author}]" if author else f"[station {station.name}]"
        if run.ok:
            task.status = "done"
            task.outcome = f"{label} {run.summary or 'ok'}"
            if run.artifact:
                task.outcome += f" — {run.artifact}"
            agent.tasks_completed_today += 1
            self._record_done(agent, task)
            logger.info(
                "Station %s%s ran for %s in %.1fs: %s",
                station.name,
                f" (built by {author})" if author else "",
                agent.id,
                run.seconds,
                (run.summary or "ok")[:80],
            )
            self._emit(
                "station.ran",
                agent_id=agent.id,
                station=station.name,
                task_id=task.id,
                artifact=run.artifact,
                author=author or agent.id,
                trace_id=task.id,
            )
            if author:
                # Credit is the builder's. The framework pays nothing itself —
                # the outcome ledger is the node's — so this event is the hook:
                # one colleague's task done by her station.
                self._emit(
                    "station.used_by_colleague",
                    agent_id=author,
                    station=station.name,
                    used_by=agent.id,
                    task_id=task.id,
                    artifact=run.artifact,
                    seconds=run.seconds,
                    trace_id=task.id,
                )
            return True
        logger.warning(
            "Station %s%s FAILED for %s: %s",
            station.name,
            f" (built by {author})" if author else "",
            agent.id,
            run.error[:120],
        )
        self._emit(
            "station.failed",
            agent_id=agent.id,
            station=station.name,
            task_id=task.id,
            error=run.error[:200],
            author=author or agent.id,
            trace_id=task.id,
        )
        if author or missed:
            # Not hers to fix, or nothing broken: the task goes back to her
            # own hands, and the failure stays on the builder's floor.
            return False
        task.status = "exception"
        task.error = f"{label} {run.error}"
        return True

    async def _github_owes(self, agent: Agent, task: Task) -> bool:
        """True when the task is a step GitHub shows this agent owes, as the
        system placed it."""
        try:
            owed = await self._github_waiting(agent) or []
        except Exception:
            logger.debug("could not read what GitHub waits for", exc_info=True)
            return False
        key = _task_key(task.description)
        return any(_task_key(str(w.get("item") or "")) == key for w in owed)

    async def _station_missed(
        self, agent: Agent, station: _factory.Station, task: Task, run: _factory.StationRun
    ) -> str:
        """What a task asks for that a station's run did not do, as whoever's
        task it is says; '' when the run did the task. No answer is not a
        yes: a task closed with nothing done costs more than one done twice."""
        from cortiva.core import stages as _st

        try:
            said = _factory.parse_did_it(
                await self._ponder_as(
                    agent,
                    _factory.did_it_prompt(task.description, station, run.summary),
                    _st.SYSTEM,
                )
            )
        except Exception:
            logger.debug("could not weigh what station %s answered", station.name, exc_info=True)
            said = None
        if said is None:
            return "nobody could say that it had"
        return "" if said[0] else (said[1] or "what the task asks for")

    def _team_dirs(self, agent: Agent) -> list[tuple[str, Path]]:
        """Every colleague on this fabric, as (id, directory)."""
        return [(aid, a.directory) for aid, a in sorted(self.agents.items()) if aid != agent.id]

    def _station_env(self, agent: Agent) -> dict[str, str]:
        """The environment a station runs in: the process env plus the
        agent's delegated credentials — the same ones her terminal gets."""
        env = dict(os.environ)
        creds: dict[str, str] = {}
        if self.credential_provider is not None:
            try:
                creds.update(self.credential_provider.get_env(agent.id))
            except Exception:
                logger.debug("credential provider failed for %s", agent.id, exc_info=True)
        try:
            creds.update(load_agent_credentials(agent.directory))
        except Exception:
            logger.debug("agent credentials unreadable for %s", agent.id, exc_info=True)
        env.update({k: str(v) for k, v in creds.items() if v is not None})
        env["CORTIVA_AGENT_DIR"] = str(agent.directory)
        env["CORTIVA_AGENT_ID"] = agent.id
        return env

    def _factory_context(self, agent: Agent) -> str:
        try:
            return _factory.floor_report(
                agent.directory,
                team=self._team_dirs(agent),
                demand=self._colleague_demand(agent),
            )
        except Exception:
            logger.debug("floor report failed for %s", agent.id, exc_info=True)
            return ""

    _DEMAND_TTL_S = 600.0

    def _colleague_demand(self, agent: Agent) -> dict[str, int]:
        """Per ready station of hers that cannot run for a colleague: how
        often colleagues did work it would take, by hand, in the last
        fortnight — from their done ledgers. The factual case for sharing
        it, the way recurrence is the factual case for building one."""
        cached = getattr(agent, "_station_demand", None)
        if cached and time.time() - cached[0] < self._DEMAND_TTL_S:
            return dict(cached[1])
        private = [
            st
            for st in _factory.stations(agent.directory, ready_only=True)
            if _factory.sharing_problem(st)
        ]
        demand: dict[str, int] = {}
        if private:
            for aid, _dir in self._team_dirs(agent):
                for d in self._done_recent(self.agents[aid]):
                    if str(d.get("outcome") or "").startswith("[station "):
                        continue
                    desc = str(d.get("description") or "")
                    for st in private:
                        if st.matches_task(desc, strict=True):
                            demand[st.name] = demand.get(st.name, 0) + 1
                            break
        agent._station_demand = (time.time(), demand)  # type: ignore[attr-defined]
        return dict(demand)

    def _learned_match_phrases(self, agent: Agent, *texts: str) -> list[str]:
        """Match phrases in the words her tasks really arrive in: steps she
        has done by hand more than once this fortnight whose wording the
        new station's name, purpose or brief substantially repeats.

        The first floor took its phrases from the station's own description:
        'automate-ci-sweep-and-report' listened for "collect status
        innovology" and "automate ci sweep and report" while the work arrived
        as "Live CI Sweep & Status Report — innovology.io, sailcoach,
        cortiva-hq", twice in the same done ledger. A learned phrase is the
        whole stem (three words or more), and every word of it must be in a
        task for the station to take it."""
        about = _factory.roots(" ".join(texts))
        groups: dict[str, int] = {}
        for d in self._done_recent(agent):
            stem = str(d.get("stem") or "")
            if not stem or str(d.get("outcome") or "").startswith("[station "):
                continue
            groups[stem] = groups.get(stem, 0) + 1
        out: list[str] = []
        for stem, n in sorted(groups.items(), key=lambda kv: -kv[1]):
            words = _factory.roots(stem)
            if n < 2 or len(_factory.content_words(stem)) < 3:
                continue
            # Nearly all of it, and never fewer than three words: yuki's PR
            # sweep "replies to comments and logs outcomes", which is two
            # thirds of "reply originator outcome" and not that step.
            hit = len(words & about)
            if hit >= 3 and hit / len(words) >= 0.75:
                out.append(stem)
        return out[:3]

    def _handle_build_station(self, agent: Agent, payload: dict) -> str:
        """Scaffold a station and queue the build as hands-on work. The code
        is written in a terminal task; the station takes work once its
        manifest says ready.

        Before anything is scaffolded the floor is checked — hers and the
        team's — for a station that already does this. Returns '' when the
        station was scaffolded, otherwise the reason it was not (also left
        as a note in her floor report)."""
        name = _factory.slug(str(payload.get("name") or ""))
        purpose = str(payload.get("purpose") or "").strip()
        brief = str(payload.get("brief") or payload.get("spec") or "").strip()
        matches = payload.get("matches") or []
        if isinstance(matches, str):
            matches = [matches]
        matches = [str(m).strip() for m in matches if str(m).strip()]
        if not (name and purpose and brief and matches):
            logger.info(
                "build_station from %s ignored — name, purpose, matches and brief are required",
                agent.id,
            )
            return "name, purpose, matches and brief are required"

        # Her own floor first, ready or still being built. On Mini-2 one agent
        # scaffolded fourteen stations in a week, most of them the same
        # directive-scope-delegate step under a drifting name; six were
        # never built and the rest ran eleven times between them.
        own = [st for st in _factory.stations(agent.directory) if st.name != name]
        twin = _factory.find_equivalent(name=name, purpose=purpose, matches=matches, candidates=own)
        if twin is not None:
            state = "ready" if twin.ready else "still being built"
            reason = (
                f"'{name}' was not scaffolded: your station '{twin.name}' ({state}) already "
                "does this. Tune it, extend its `matches`, or finish it — a variant under "
                "another name is a second station to maintain."
            )
            if not twin.ready:
                self._queue_station_build(agent, twin.name, twin.purpose)
            return self._station_not_built(agent, name, twin.name, agent.id, reason)

        # Then the team's. A colleague's station that can run for her is the
        # station; her wording is kept on her side so her tasks reach it.
        team = self._team_dirs(agent)
        twin = _factory.find_equivalent(
            name=name, purpose=purpose, matches=matches, candidates=_factory.team_stations(team)
        )
        if twin is not None:
            _factory.adopt(
                agent.directory,
                author=twin.author,
                station=twin.name,
                phrases=[*matches, *self._learned_match_phrases(agent, name, purpose, brief)],
            )
            reason = (
                f"'{name}' was not scaffolded: '{twin.name}', built by {twin.author}, already "
                f"does this ({twin.purpose[:120]}). Your matching tasks now go through it. "
                f"If it falls short for your work, tell {twin.author} what is missing — or "
                "build yours for the part it does not cover."
            )
            return self._station_not_built(agent, name, twin.name, twin.author, reason)

        # A colleague built one that cannot run for her: she builds her own,
        # and starts from theirs.
        private: list[_factory.Station] = []
        for aid, directory in team:
            for st in _factory.stations(directory, ready_only=True):
                st.author = aid
                private.append(st)
        near = _factory.find_equivalent(
            name=name, purpose=purpose, matches=matches, candidates=private
        )
        if near is not None:
            brief += (
                f"\n\n{near.author} already built a station for this step — "
                f"`{near.directory}/run.py` ('{near.name}'). It is written against "
                f"{near.author}'s own directory, so it cannot run for you; read it before "
                "writing yours."
            )

        learned = self._learned_match_phrases(agent, name, purpose, brief)
        matches += [m for m in learned if m not in matches]
        d = _factory.scaffold_station(
            agent.directory, name=name, purpose=purpose, matches=matches, brief=brief
        )
        if d is None:
            logger.info("build_station from %s: '%s' unusable or already exists", agent.id, name)
            return f"'{name}' is unusable as a name or already exists"
        self._queue_station_build(agent, name, purpose)
        logger.info("Agent %s is building station '%s': %s", agent.id, name, purpose[:80])
        self._emit(
            "station.scaffolded",
            agent_id=agent.id,
            station=name,
            purpose=purpose[:120],
            learned_matches=len(learned),
            trace_id=f"station:{agent.id}:{name}",
        )
        return ""

    def _station_not_built(
        self, agent: Agent, asked: str, existing: str, author: str, reason: str
    ) -> str:
        _factory.add_notice(agent.directory, reason)
        logger.info(
            "build_station from %s: '%s' not scaffolded — '%s' (built by %s) already does it",
            agent.id,
            asked,
            existing,
            author,
        )
        self._emit(
            "station.duplicate",
            agent_id=agent.id,
            station=asked,
            existing=existing,
            author=author,
            trace_id=f"station:{agent.id}:{asked}",
        )
        return reason

    def _queue_station_build(self, agent: Agent, name: str, purpose: str) -> None:
        """The build as hands-on work — once: a station whose build is
        already on the checklist is not queued again."""
        import uuid

        if agent.task_queue is None:
            agent.task_queue = TaskQueue(tasks=[])
        marker = f"station '{name}'"
        if any(
            marker in (t.description or "") and t.status in ("pending", "in_progress")
            for t in agent.task_queue.tasks
        ):
            return
        agent.task_queue.tasks.append(
            Task(
                id=uuid.uuid4().hex[:12],
                description=(
                    f"Write and test the code for station '{name}' in factory/{name}/run.py "
                    f"(read STATION.md there first). Purpose: {purpose}. It must read the task "
                    "JSON on stdin and print {ok, summary, artifact} as the last stdout line, "
                    "and work in the `agent_dir` the input names, not its own path. "
                    "Prove it against one real task, then set ready: true in station.yaml."
                ),
                priority=1,
            )
        )
        self._write_plan(agent)

    def _reading_access(self, agent: Agent) -> list[tuple[str, str]]:
        """Whose GitHub access can ground a reference for this agent: her own
        token first, then her reports' (and theirs), in org order. 2026-11-06
        18:42: the CEO, who has no GitHub credentials, emailed the founder to
        paste issue #228; the founder: "ask Samantha and find some way to
        believe her". The way to believe her is GitHub read through her
        access — the source stays the system, not a colleague's account."""
        from cortiva.core.grounding import agent_github_token

        out: list[tuple[str, str]] = []
        own = agent_github_token(Path(agent.directory))
        if own:
            out.append((agent.id, own))
        if self.org is None:
            return out
        seen = {agent.id}
        frontier = [agent.id]
        while frontier and len(seen) < 16:
            nxt: list[str] = []
            for aid in frontier:
                for rid in self.org.subordinates_of(aid):
                    if rid in seen:
                        continue
                    seen.add(rid)
                    nxt.append(rid)
                    tok = agent_github_token(self.agents_dir / rid)
                    if tok:
                        out.append((rid, tok))
            frontier = nxt
        return out

    def _horizon_planning_context(self, agent: Agent) -> str:
        """What the monthly and weekly plans must be written against: the
        standing orders (the daily plan already saw them; the W45 weekly
        plans were written without the founder's red-tape order and were five
        items of process each, 2026-11-06) and what pays — the only things
        the world will count."""
        parts: list[str] = []
        orders = self._standing_orders_context(agent)
        if orders:
            parts.append(orders)
        parts.append(
            "## What counts\n\n"
            "The company's scoreboard moves only on things the world can see: a "
            "merged pull request someone else merged, a mission's end-state condition "
            "met, a lead, a human's yes. Templates, playbooks, protocols, decision "
            "records, dashboards about how we work and rules for yourself are not "
            "deliverables — they do not score, and a standing order may forbid them. "
            "Every milestone you write names the artefact the world will see when it "
            "is done, or the person who will have said yes."
        )
        return "\n\n---\n\n" + "\n\n---\n\n".join(parts)

    def _shipped_today_context(self, agent: Agent) -> str:
        """What this agent has already put into the world today — sent mail
        and opened PRs — so a later task session builds on it instead of
        shipping it again.

        2026-11-05: the CTO opened the same CI fix four times in an hour
        (innovology.io #229/#230, cortiva #122/#123) — two plan tasks named
        the same deliverable and each session started cold.
        """
        emails = self._sent_emails_today(agent)
        _, prs = self._shipped_today.get(agent.id, (0.0, None))
        if not emails and not prs:
            return ""
        lines = ["## Already in the world today — do not send or open these again\n"]
        lines.extend(emails)
        for p in prs or []:
            lines.append(
                f"- PR {p.get('repo')}#{p.get('number')} ({p.get('state')}): "
                f"{p.get('title')} — {p.get('url')}"
            )
        lines.append(
            "\nIf a task asks for something listed here, it is already done: point "
            "at it, build on it or close it — never make a second copy. Before "
            "opening a PR or sending an email, check this list (and `gh pr list "
            "--author @me` for anything newer). A tool call reported as cancelled "
            "or errored may still have gone through — look before repeating it."
        )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Challenge the source. Every claim that reaches an agent is either
    # grounded by the framework (read with the agent's own access) or lands
    # in her unverified register; "delivered" is tested against the agent's
    # own definition of done; managers see what the systems say moved, not
    # what reports say. 2026-11-06, after 46 sprints of green status and
    # nothing live: "face value of information is generally weak".
    # ------------------------------------------------------------------
    _INBOX_REF_RECHECK_S = 3600.0
    _UNVERIFIED_TTL_DAYS = 7.0
    _MERGED_WEEK_TTL_S = 3600.0

    def _schedule_artifact_check(self, agent: Agent, c: Any) -> None:
        """Resolve a 'delivered' artifact off the event loop; no loop → skip."""
        if "://" not in str(getattr(c, "artifact", "") or ""):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._verify_artifact(agent, c.id, c.artifact, c.created_at))

    async def _verify_artifact(
        self, agent: Agent, commitment_id: str, artifact: str, promised_at: str
    ) -> dict[str, Any]:
        """Read a delivered artifact (a GitHub link with the claimant's own
        token, any other address as it stands) and write the verdict onto
        the commitment. A failed check
        reopens the claim as unproven, with the reason the manager will see."""
        from cortiva.core import commitments as _cm
        from cortiva.core.grounding import agent_github_token, check_artifact

        token = agent_github_token(Path(agent.directory))
        try:
            result = await asyncio.to_thread(check_artifact, token, artifact, promised_at)
        except Exception:
            logger.debug("artifact check failed for %s", agent.id, exc_info=True)
            return {"ok": None, "reason": "check failed"}
        if result.get("ok") is None:
            return result
        ok = bool(result["ok"])
        detail = f"{artifact} — {result.get('reason', '')}"
        _cm.record_artifact_check(agent.directory, commitment_id, ok=ok, detail=detail)
        if ok:
            logger.info("Agent %s artifact checked: %s", agent.id, detail)
        else:
            logger.warning(
                "Agent %s claimed delivery with an artifact that does not hold — "
                "reopened as unproven: %s",
                agent.id,
                detail,
            )
            self._emit("commitment.artifact_rejected", agent_id=agent.id, detail=detail)
        return result

    def _inbox_refs_path(self, agent: Agent) -> Path:
        return Path(agent.directory) / "inbox_refs.json"

    def _load_inbox_refs(self, agent: Agent) -> dict[str, dict]:
        try:
            data = json.loads(self._inbox_refs_path(agent).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (ValueError, OSError):
            return {}

    async def _ground_inbox(self, agent: Agent) -> None:
        """Read, with the agent's own access, everything her unread mail
        points at on GitHub, so each message renders with the real state of
        the thing it talks about (see _render_inbox_refs). Unreadable links
        go into her unverified register. Bounded: 8 reads per pass."""
        import time as _time

        from cortiva.core.grounding import (
            extract_github_refs,
            read_github_ref,
        )

        inbox = Path(agent.directory) / "inbox"
        if not inbox.is_dir():
            return
        wanted: dict[str, dict] = {}
        sources: dict[str, dict] = {}
        for p in sorted(inbox.glob("*.json")):
            try:
                m = json.loads(p.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            if not isinstance(m, dict):
                continue
            for r in extract_github_refs(f"{m.get('subject', '')} {m.get('text', '')}")[:5]:
                wanted.setdefault(r["url"], r)
                sources.setdefault(r["url"], m)
        if not wanted:
            return
        cache = self._load_inbox_refs(agent)
        now = _time.time()
        todo = []
        for url, r in wanted.items():
            cur = cache.get(url)
            if cur is None or cur.get("status") != "read":
                todo.append(r)  # unread, or unreadable last time — access may have changed
            elif (
                cur.get("state") == "open"
                and now - float(cur.get("checked_at") or 0) > self._INBOX_REF_RECHECK_S
            ):
                todo.append(r)
        if not todo:
            return
        readers = self._reading_access(agent) or [(agent.id, "")]
        for r in todo[:8]:
            resolved: dict[str, Any] | None = None
            for via, token in readers:
                try:
                    attempt = await asyncio.to_thread(read_github_ref, r, token)
                except Exception:
                    logger.debug("inbox grounding failed for %s", r.get("url"), exc_info=True)
                    continue
                if resolved is None or attempt.get("status") == "read":
                    resolved = attempt
                    if attempt.get("status") == "read":
                        resolved.pop(
                            "reason", None
                        )  # an earlier failure's reason is not this read's
                        if via != agent.id:
                            resolved["read_via"] = via
                        break
            if resolved is None:
                continue
            prev = cache.get(r["url"]) or {}
            if resolved.get("status") != "read" and prev.get("status") == "read":
                continue  # a blip must not void what was read
            resolved["checked_at"] = now
            cache[r["url"]] = resolved
            src = sources.get(r["url"], {})
            if resolved.get("status") == "read":
                self._unverified_resolve(agent, r["url"])
            else:
                self._unverified_add(
                    agent,
                    claim=f"{src.get('subject', '')} ({r['url']})",
                    source=str(src.get("from", "")),
                    reason=str(resolved.get("reason", "could not read it")),
                )
        try:
            self._inbox_refs_path(agent).write_text(json.dumps(cache, indent=2), encoding="utf-8")
        except OSError:
            logger.debug("could not persist inbox refs", exc_info=True)

    def _render_inbox_refs(self, agent: Agent, m: dict) -> list[str]:
        """The real state of what a message points at, one line per link."""
        from cortiva.core.grounding import extract_github_refs

        refs = extract_github_refs(f"{m.get('subject', '')} {m.get('text', '')}")[:5]
        if not refs:
            return []
        cache = self._load_inbox_refs(agent)
        out: list[str] = []
        for r in refs:
            cur = cache.get(r["url"])
            tag = f"{r['repo']}#{r['number']}"
            if not cur:
                out.append(f"  ❔ {tag} — not checked yet")
            elif cur.get("status") == "read":
                state = "merged" if cur.get("merged") else cur.get("state", "")
                by = f", by {cur['author']}" if cur.get("author") else ""
                out.append(
                    f"  📎 {tag} ({cur.get('kind', 'issue')}, {state}{by}): "
                    f"{str(cur.get('title', ''))[:120]}"
                )
                if cur.get("read_via"):
                    out[-1] += f" — read with {cur['read_via']}'s access (you have none)"
            else:
                out.append(f"  ⛔ {tag} — you could NOT read this ({cur.get('reason', '')})")
        return out

    def _unverified_path(self, agent: Agent) -> Path:
        return Path(agent.directory) / "unverified.json"

    def _load_unverified(self, agent: Agent) -> list[dict]:
        try:
            data = json.loads(self._unverified_path(agent).read_text(encoding="utf-8"))
            return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []
        except (ValueError, OSError):
            return []

    def _save_unverified(self, agent: Agent, items: list[dict]) -> None:
        try:
            self._unverified_path(agent).write_text(json.dumps(items, indent=2), encoding="utf-8")
        except OSError:
            logger.debug("could not persist unverified register", exc_info=True)

    def _unverified_add(self, agent: Agent, *, claim: str, source: str, reason: str) -> None:
        """A claim reached this agent that the framework could not check.
        Idempotent by (claim, source)."""
        from datetime import UTC, datetime

        items = self._load_unverified(agent)
        stamp = datetime.now(UTC).isoformat()
        for d in items:
            if d.get("claim") == claim and d.get("source") == source:
                d["reason"] = reason
                d["last_seen"] = stamp
                self._save_unverified(agent, items)
                return
        items.append(
            {
                "claim": claim,
                "source": source,
                "reason": reason,
                "first_seen": stamp,
                "last_seen": stamp,
            }
        )
        self._save_unverified(agent, items)

    def _unverified_resolve(self, agent: Agent, needle: str) -> None:
        items = self._load_unverified(agent)
        kept = [d for d in items if needle not in str(d.get("claim", ""))]
        if len(kept) != len(items):
            self._save_unverified(agent, kept)

    def _unverified_context(self, agent: Agent) -> str:
        """The verification drive: what reached this agent that she could not
        check, and what to do about it — including building the instrument."""
        from datetime import UTC, datetime

        items = self._load_unverified(agent)
        now = datetime.now(UTC)
        live: list[dict] = []
        for d in items:
            try:
                seen = datetime.fromisoformat(str(d.get("last_seen") or d.get("first_seen")))
            except (ValueError, TypeError):
                seen = now
            if (now - seen).total_seconds() <= self._UNVERIFIED_TTL_DAYS * 86400:
                live.append(d)
        if len(live) != len(items):
            self._save_unverified(agent, live)
        if not live:
            return ""
        lines = [
            "## 🔍 Claims you could not verify",
            "",
            "You don't take information at face value — a statement is not a fact "
            "until you have seen the thing it describes. Each of these reached "
            "you as a claim you had no way to check:",
            "",
        ]
        for d in live[:8]:
            lines.append(
                f"- **{d.get('source') or 'unknown source'}**: {d.get('claim', '')} — "
                f"{d.get('reason', '')}"
            )
        lines.append("")
        lines.append(
            "For each: verify it another way, or ask the source for the evidence "
            "— the artifact, the URL, the merged PR, the thing itself — and do not "
            "plan, delegate or report on it until you have. If you keep lacking "
            "the instrument to check this kind of claim, **build it** and give it "
            "to the team: a check script, a live view, a status page. A claim "
            "drops off this list when its link reads; the rest age out after 7 "
            "days, which is not the same as being true."
        )
        return "\n".join(lines)

    _CONTACT_VERBS = (
        r"(?<![a-z])(?:chase|chasing|email|e-mail|mail|write to|ask|asking|direct|"
        r"remind|ping|nudge|follow[- ]?up (?:with|to|on)|request (?:from|that)|"
        r"escalate to|delegate|delegating|assign|assigning|wake|message|call|"
        r"instruct|hand (?:to|off to)|loop in)"
    )

    _CARD_LINE_RE = re.compile(r"^\W*\*\*[a-z0-9][a-z0-9_-]*\*\*\s*\(", re.IGNORECASE)
    _PLACEHOLDER_RE = re.compile(
        r"\b(none (currently )?assigned|nothing (currently )?assigned|no tasks? assigned|n/a|tbd|placeholder)\b",
        re.IGNORECASE,
    )

    @staticmethod
    def _already_struck(t: Any) -> bool:
        """A line that already carries a strike marker stays struck: it is not
        judged, marked or counted again. Belt to the parser's braces — the
        model echoes struck lines back, and each pass used to append another
        marker and log another strike (amara, 23:25/23:37/23:56 on 2026-11-06)."""
        if "*(struck:" in (t.description or ""):
            if t.status == "pending":
                t.status = "skipped"
            return True
        return False

    def _strike_non_tasks(self, agent: Agent) -> int:
        """Strike checklist lines that are not tasks: a team-directory card the
        model echoed from its context ('**ar-scheduler**  (AR Scheduler)',
        amara 21:18), a placeholder ('[Manager Delegation] None currently
        assigned', 16:06 — it bought a dev session). Deterministic; the
        reason stays in the plan. Short lines are left alone: 'Reply to
        Alex' is a task."""
        if agent.task_queue is None:
            return 0
        struck = 0
        for t in agent.task_queue.tasks:
            if t.status != "pending" or self._already_struck(t):
                continue
            text = (t.description or "").strip()
            reason = ""
            if self._CARD_LINE_RE.match(text):
                reason = "a directory entry, not a task"
            elif self._PLACEHOLDER_RE.search(text):
                reason = "a placeholder, not a task"
            elif re.fullmatch(r"(?:\*{0,2}\[\w+\]\*{0,2}\s*)?<[^<>]{1,60}>", text):
                # "<their ask>": the blank in the instructions' own example,
                # handed back as a critical task (ceo, amara; Mini-2, 2026-11-18).
                reason = "a blank from the instructions, not a task"
            if not reason:
                continue
            t.status = "skipped"
            t.description = f"{text} *(struck: {reason})*"
            struck += 1
        if struck:
            self._write_plan(agent)
            logger.info("Agent %s: %d planned line(s) struck — not tasks", agent.id, struck)
        return struck

    def _strike_tasks_for_inactive(self, agent: Agent) -> int:
        """Strike, at plan time, any pending task aimed at a colleague who is
        not currently working — by first name, agent id or role title. The
        NOT WORKING block steers execution but not planning: on 2026-11-06
        the CEO planned a chase to the CMO, the CFO and the COO within ten
        minutes of each other, spent a session on each, and the sender held
        every mail. Returns how many tasks were struck."""
        if agent.task_queue is None:
            return 0
        try:
            inactive = self._inactive_agent_ids()
        except Exception:
            return 0
        if not inactive:
            return 0
        cards = {c["id"]: c for c in self._load_directory_cards()}
        handles: dict[str, str] = {}  # lowercase token → display name
        for aid in inactive:
            c = cards.get(aid) or {}
            name = str(c.get("name") or aid)
            handles[aid.lower()] = name
            first = name.split(" ")[0].lower()
            if len(first) >= 3:
                handles[first] = name
            role = str(c.get("role") or "").lower().strip()
            if len(role) >= 3:
                handles[role] = name
        struck = 0
        for t in agent.task_queue.tasks:
            if t.status != "pending" or self._already_struck(t):
                continue
            text = (t.description or "").lower()
            # Directed AT the person — a contact verb within a few words of
            # their name — not merely about them. "Assemble the Founder
            # Brief: consolidate CMO/CFO inputs" and "escalate COO
            # availability to the founder" are for the founder and stay.
            hit = next(
                (
                    disp
                    for tok, disp in handles.items()
                    if re.search(
                        self._CONTACT_VERBS
                        + r"\W+(?:[a-z0-9'’-]+\W+){0,2}?"
                        + re.escape(tok)
                        + r"(?![a-z0-9'’])",
                        text,
                    )
                    # "Delegate ownership of the Decision-Log PR to Willow":
                    # the verb, then up to eight words, then to/with/for <name>.
                    or re.search(
                        self._CONTACT_VERBS
                        + r"\W+(?:[a-z0-9'’-]+\W+){0,8}?(?:to|with|for)\s+(?:the\s+)?"
                        + re.escape(tok)
                        + r"(?![a-z0-9'’])",
                        text,
                    )
                ),
                None,
            )
            if hit is None:
                continue
            t.status = "skipped"
            t.description = f"{t.description} *(struck: {hit} is not currently working)*"
            struck += 1
        if struck:
            self._write_plan(agent)
            logger.info(
                "Agent %s: %d planned task(s) struck — aimed at colleagues who are not working",
                agent.id,
                struck,
            )
        return struck

    # "Land PR #48": innovology.io#48 is a September dependabot bump. The
    # artifact check catches the false receipt at delivery; the TASK itself
    # survived in the plan and bought a dev session per cycle (2026-11-06
    # 16:42). Challenge the source at plan time: a task that names a PR or
    # issue is checked against GitHub with the agent's own token.
    _TASK_REF_RE = re.compile(
        r"(?:(?P<repo>[\w.-]+/[\w.-]+)#|(?:\bPR|\bpull request|\bissue|\bMR)\s*#?)(?P<num>\d{1,6})\b",
        re.IGNORECASE,
    )
    _LANDING_VERBS = re.compile(
        r"\b(land|merge|ship|close|rebase|finish|complete|deliver|get .{0,20}merged)\b",
        re.IGNORECASE,
    )
    _REF_CACHE_TTL_S = 3600.0

    def _strike_phantom_refs(self, agent: Agent) -> int:
        """Strike, at plan time, a pending task that promises to land, merge
        or close a PR/issue that is not hers (or does not exist in any repo
        she can see). Bounded: one GitHub read per distinct reference per
        hour. Returns how many tasks were struck."""
        if agent.task_queue is None:
            return 0
        from cortiva.core.grounding import (
            GITHUB_REF_RE,
            _github_get,
            agent_github_token,
            github_login,
            read_github_ref,
        )

        token = agent_github_token(agent.directory)
        if not token:
            return 0
        login = github_login(token)
        if not login:
            return 0
        cache: dict[str, tuple[float, dict[str, Any] | None]] = getattr(self, "_ref_cache", {})
        self._ref_cache = cache
        now = time.monotonic()

        def _repos() -> list[str]:
            key = f"repos:{agent.id}"
            hit = cache.get(key)
            if hit and now - hit[0] < self._REF_CACHE_TTL_S:
                return list((hit[1] or {}).get("repos") or [])
            names: list[str] = []
            try:
                data = _github_get(
                    "https://api.github.com/user/repos?per_page=30&sort=pushed", token, 8.0
                )
                names = [str(r.get("full_name")) for r in data if r.get("full_name")][:8]
            except Exception:
                names = []
            cache[key] = (now, {"repos": names})
            return names

        def _resolve(repo: str, num: str) -> dict[str, Any] | None:
            key = f"{repo}#{num}"
            hit = cache.get(key)
            if hit and now - hit[0] < self._REF_CACHE_TTL_S:
                return hit[1]
            owner, name = repo.split("/", 1)
            ref = read_github_ref({"owner": owner, "repo": name, "number": num}, token)
            out = ref if ref.get("status") == "read" else None
            cache[key] = (now, out)
            return out

        def _reviews_it(repo: str, num: str) -> bool:
            # Asked to review it, or has reviewed it: the code owner who
            # lands a colleague's pull request is doing her own work. Her
            # "review and merge #346" was struck three times as not hers
            # while it waited on her alone (Mini-2, 2026-11-18).
            from cortiva.core import ledger as _lg

            key = f"reviews:{agent.id}:{repo}#{num}"
            hit = cache.get(key)
            if hit and now - hit[0] < self._REF_CACHE_TTL_S:
                return bool(hit[1])
            yes = _lg.involved(repo, num, login, token)
            cache[key] = (now, {"yes": True} if yes else None)
            return yes

        struck = 0
        for t in agent.task_queue.tasks:
            if t.status != "pending" or self._already_struck(t):
                continue
            text = t.description or ""
            if not self._LANDING_VERBS.search(text):
                continue
            refs: list[tuple[str | None, str]] = []
            for m in GITHUB_REF_RE.finditer(text):
                refs.append((f"{m.group('owner')}/{m.group('repo')}", m.group("number")))
            for m in self._TASK_REF_RE.finditer(text):
                refs.append((m.group("repo"), m.group("num")))
            if not refs:
                continue
            reason = ""
            for repo, num in refs[:3]:
                candidates = [repo] if repo else _repos()
                hers = None
                foreign: list[dict[str, Any]] = []
                for r in candidates:
                    found = _resolve(r, num)
                    if not found:
                        continue
                    author = str(found.get("author") or "")
                    if not author or author.lower() == login.lower() or _reviews_it(r, num):
                        hers = {**found, "repo": r}
                        break  # a bare number is hers in some repo — that is the one
                    foreign.append({**found, "repo": r})
                if hers is not None:
                    continue
                if repo and foreign:
                    f = foreign[0]
                    reason = (
                        f"{f['repo']}#{num} is {f['author']}'s "
                        f"'{str(f.get('title') or '')[:50]}', not yours"
                    )
                elif foreign:
                    others = ", ".join(f"{f['repo']}#{num} is {f['author']}'s" for f in foreign[:2])
                    reason = f"no PR/issue #{num} of yours in any repo you can see ({others})"
                else:
                    where = repo or "any repo you can see"
                    reason = f"no PR/issue #{num} in {where}"
                break
            if not reason:
                continue
            t.status = "skipped"
            t.description = f"{t.description} *(struck: {reason})*"
            struck += 1
        if struck:
            self._write_plan(agent)
            logger.info(
                "Agent %s: %d planned task(s) struck — they name PRs/issues that are not hers",
                agent.id,
                struck,
            )
        return struck

    # What cannot be done to a pull request that is merged or closed.
    _ACTS_ON_PULL = re.compile(
        r"\b(review|re-?review|approve|re-?approve|sign[- ]?off|merge|land|ship|rebase|unblock|"
        r"(?:fix\w*|repair\w*)\b[^.;]{0,60}\b(?:ci|checks?|lint))\b",
        re.IGNORECASE,
    )
    # A task that starts from the merge, or would undo the close, is not settled by it.
    _STARTS_FROM_SETTLED = re.compile(
        r"\b(re-?open\w*|re-?creat\w*|supersed\w*|replac\w*|revert\w*|follow[- ]?up|"
        r"(?:now that|after|once|since|because|when|until)\b[^.;]{0,80}\b"
        r"(?:merg|land|clos|ship|deploy)\w*)\b",
        re.IGNORECASE,
    )
    # Another task quoted inside this one is not what this one asks for.
    _QUOTED_RE = re.compile(r"\"[^\"]{0,600}\"|\u201c[^\u201d]{0,600}\u201d")
    # Several named at once: "PRs #472, #480 and #481".
    _LISTED_REF_RE = re.compile(
        r"(?:\b(?:PRs|pull requests|issues)\s*#?|(?:,|&|\band)\s*#)(?P<num>\d{1,6})\b",
        re.IGNORECASE,
    )
    _SETTLED_REFS_MAX = 8
    _REF_OVER_TTL_S = 86400.0
    _REF_READS_BEHIND_MAX = 600

    def _read_refs_behind(
        self, agent_id: str, token: str, wanted: list[tuple[str, str]], *, repos: bool
    ) -> None:
        """Read GitHub references off the fabric's one loop, into the cache
        the plan-time passes share; one reader at a time.

        Read where the loop waits, a plan that named forty pull requests,
        each looked for in the eight repositories its owner can see, was two
        minutes in which nothing else on the fabric moved; read 24 at a time
        it was nine seconds at every plan (Mini-2, 15 Dec 2026)."""
        reader: threading.Thread | None = getattr(self, "_ref_reader", None)
        if reader is not None and reader.is_alive():
            return
        from cortiva.core.grounding import _github_get, read_github_ref

        cache: dict[str, tuple[float, dict[str, Any] | None]] = getattr(self, "_ref_cache", {})
        self._ref_cache = cache
        todo = list(dict.fromkeys(wanted))[: self._REF_READS_BEHIND_MAX]

        def _work() -> None:
            if repos:
                try:
                    data = _github_get(
                        "https://api.github.com/user/repos?per_page=30&sort=pushed", token, 8.0
                    )
                    names = [str(r.get("full_name")) for r in data if r.get("full_name")][:8]
                except Exception:
                    names = []
                cache[f"repos:{agent_id}"] = (time.monotonic(), {"repos": names})
            for repo, num in todo:
                owner, name = repo.split("/", 1)
                try:
                    ref = read_github_ref({"owner": owner, "repo": name, "number": num}, token)
                except Exception:
                    continue
                cache[f"{repo}#{num}"] = (
                    time.monotonic(),
                    ref if ref.get("status") == "read" else None,
                )

        self._ref_reader = threading.Thread(target=_work, name="cortiva-ref-reader", daemon=True)
        self._ref_reader.start()

    def _acts_on_pulls(self, description: str) -> str:
        """The task's own words, where it asks for something to be done to
        pull requests or issues; empty where it does not, or starts from
        their being settled."""
        said = self._QUOTED_RE.sub(" ", description or "")
        if self._ACTS_ON_PULL.search(said) and not self._STARTS_FROM_SETTLED.search(said):
            return said
        return ""

    def _pulls_named(self, text: str) -> list[tuple[str | None, str]]:
        """The pull requests and issues a task names, each with its
        repository where the task gives one; [] where it names none, too
        many, or a number that cannot be placed (it may be the one open)."""
        from cortiva.core.grounding import GITHUB_REF_RE

        refs: list[tuple[str | None, str]] = []
        for m in GITHUB_REF_RE.finditer(text):
            refs.append((f"{m.group('owner')}/{m.group('repo')}", m.group("number")))
        for m in self._TASK_REF_RE.finditer(text):
            refs.append((m.group("repo"), m.group("num")))
        for m in self._LISTED_REF_RE.finditer(text):
            refs.append((None, m.group("num")))
        placed = {num for repo, num in refs if repo}
        refs = [(repo, num) for repo, num in dict.fromkeys(refs) if repo or num not in placed]
        if not refs or len(refs) > self._SETTLED_REFS_MAX:
            return []
        if not set(re.findall(r"#(\d{2,6})\b", text)) <= {num for _, num in refs}:
            return []
        return refs

    def _repos_at_work(self, agent: Agent) -> set[str]:
        """The repositories her plan names outright."""
        tasks = agent.task_queue.tasks if agent.task_queue is not None else []
        return {
            m.group("repo")
            for task in tasks
            for m in self._TASK_REF_RE.finditer(task.description or "")
            if m.group("repo")
        }

    @staticmethod
    def _how_it_ended(found: dict[str, Any], where: str) -> str:
        how = "was merged" if found.get("merged") else "was closed without merging"
        try:
            day = datetime.fromisoformat(str(found.get("closed_at")).replace("Z", "+00:00"))
        except ValueError:
            return f"{where} {how}"
        return f"{where} {how} on {day.day} {day.strftime('%b')}"

    def _all_ended(
        self,
        refs: list[tuple[str | None, str]],
        get: Callable[[str, str], Any],
        unread: object,
        repos: list[str] | None,
        token: str,
        at_work: set[str],
    ) -> list[str]:
        """How each thing named ended; [] when one has not, cannot be
        placed, or is not known yet. ``get`` says what GitHub said of one
        (``None``: not there; ``unread``: not known)."""
        from cortiva.core.grounding import github_login

        ended: list[str] = []
        known = True
        login = ""
        for repo, num in refs:
            if not repo and repos is None:
                known = False
                continue
            found_in: list[tuple[str, dict[str, Any]]] = []
            for r in [repo] if repo else repos or []:
                got = get(r, num)
                if got is unread:
                    known = False
                elif got is not None:
                    found_in.append((r, got))
            if not known:
                continue
            if len(found_in) > 1:
                # A bare number found in several places is the one she opened,
                # or else the one where the rest of her plan is at work.
                login = login or (github_login(token) or "").lower()
                hers = [
                    (r, got)
                    for r, got in found_in
                    if login and str(got.get("author") or "").lower() == login
                ]
                found_in = hers or [(r, got) for r, got in found_in if r in at_work]
            if len(found_in) != 1 or str(found_in[0][1].get("state")) != "closed":
                return []
            ended.append(self._how_it_ended(found_in[0][1], f"{found_in[0][0]}#{num}"))
        return ended if known else []

    _SETTLED_AT_LAUNCH_S = 12.0

    def _ended_now(
        self, agent_id: str, token: str, refs: list[tuple[str | None, str]], at_work: set[str]
    ) -> list[str]:
        """How each thing named ended, asked of GitHub now; [] unless all
        have. Run off the loop. What is kept as closed, or as not there, is
        not asked again; what was open when last read is."""
        from cortiva.core.grounding import _github_get, read_github_ref

        cache: dict[str, tuple[float, dict[str, Any] | None]] = getattr(self, "_ref_cache", {})
        self._ref_cache = cache
        unread = object()

        def _get(repo: str, num: str) -> Any:
            now = time.monotonic()
            hit = cache.get(f"{repo}#{num}")
            if hit and now - hit[0] < self._REF_OVER_TTL_S:
                if hit[1] is None or str(hit[1].get("state")) == "closed":
                    return hit[1]
            owner, name = repo.split("/", 1)
            try:
                ref = read_github_ref({"owner": owner, "repo": name, "number": num}, token)
            except Exception:
                return unread
            got = ref if ref.get("status") == "read" else None
            cache[f"{repo}#{num}"] = (time.monotonic(), got)
            return got

        repos: list[str] | None = None
        if any(not repo for repo, _ in refs):
            seen = cache.get(f"repos:{agent_id}")
            if seen and time.monotonic() - seen[0] < self._REF_CACHE_TTL_S:
                repos = list((seen[1] or {}).get("repos") or [])
            else:
                try:
                    data = _github_get(
                        "https://api.github.com/user/repos?per_page=30&sort=pushed", token, 8.0
                    )
                    repos = [str(r.get("full_name")) for r in data if r.get("full_name")][:8]
                except Exception:
                    return []
                cache[f"repos:{agent_id}"] = (time.monotonic(), {"repos": repos})
        return self._all_ended(refs, _get, unread, repos, token, at_work)

    async def _settled_before_session(self, agent: Agent, task: Task) -> bool:
        """Whether what *task* asks to be done to pull requests or issues
        has ended already, asked of GitHub at the moment a session would be
        bought for it. Where it has, the task is struck and no session is
        launched.

        The pass at plan time strikes from what one background reader has
        kept, keeps an open pull request's state for an hour, and runs when
        a plan is made. A team that merges inside the hour outruns it, and a
        task that arrives between plans is never looked at. With that pass
        alone, sessions begun on pull requests settled more than a day
        before fell from 13 in 92 to 15 in 506; in the same day 68 of the
        506 still began on pull requests already merged or closed, 32 of
        them settled less than an hour before, and 60 of the 68 used two
        tools or fewer (Mini-2, 15 to 16 Dec 2026)."""
        from cortiva.core.grounding import agent_github_token

        if task.status != "pending" or self._already_struck(task):
            return False
        said = self._acts_on_pulls(task.description or "")
        refs = self._pulls_named(said) if said else []
        if not refs:
            return False
        if self.dev_sessions.is_in_flight(agent.id, _task_key(task.description) or task.id):
            return False
        token = agent_github_token(agent.directory)
        if not token:
            return False
        try:
            ended = await asyncio.wait_for(
                asyncio.to_thread(
                    self._ended_now, agent.id, token, refs, self._repos_at_work(agent)
                ),
                timeout=self._SETTLED_AT_LAUNCH_S,
            )
        except Exception:  # noqa: BLE001 — GitHub slow or away: the session goes ahead
            logger.debug("could not ask GitHub before a session for %s", agent.id, exc_info=True)
            return False
        if not ended:
            return False
        task.status = "skipped"
        task.description = (
            f"{task.description} *(struck: {'; '.join(ended)}: nothing is left to do there)*"
        )
        self._write_plan(agent)
        logger.info(
            "Agent %s: no session launched — what the task names is merged or closed already: %s",
            agent.id,
            task.description[:160],
        )
        return True

    def _strike_settled_refs(self, agent: Agent) -> int:
        """Strike, at plan time, a pending task that asks for something to be
        done to pull requests or issues that are all merged or closed
        already. What GitHub says is read behind the loop with the agent's
        own token and kept, shared with the pass above: a task whose
        references are not all known yet stands until the pass after they
        are. Returns how many tasks were struck.

        Nothing reconciled a plan with what had since landed. In one
        afternoon 29 of a team's 98 work sessions, and 15 of 37 in one hour,
        were sent to review, approve, merge or repair the checks of pull
        requests merged or closed days before ("Repair failing CI checks on
        PR #490", merged a week earlier, then four more like it in three
        minutes). Each was a session that looked and left (Mini-2, 15 Dec
        2026)."""
        if agent.task_queue is None:
            return 0
        from cortiva.core.grounding import agent_github_token

        asked: list[tuple[Any, str]] = []
        for t in agent.task_queue.tasks:
            if t.status != "pending" or self._already_struck(t):
                continue
            said = self._acts_on_pulls(t.description or "")
            if said:
                asked.append((t, said))
        if not asked:
            return 0
        token = agent_github_token(agent.directory)
        if not token:
            return 0
        cache: dict[str, tuple[float, dict[str, Any] | None]] = getattr(self, "_ref_cache", {})
        self._ref_cache = cache
        now = time.monotonic()
        unread = object()
        wanted: list[tuple[str, str]] = []

        def _kept(repo: str, num: str) -> Any:
            """What GitHub said of it (``None``: not there); ``unread`` when
            it has not been asked, or was asked too long ago."""
            hit = cache.get(f"{repo}#{num}")
            if hit:
                # What is closed, or is not there, is not asked about every hour.
                over = hit[1] is None or str(hit[1].get("state")) == "closed"
                if now - hit[0] < (self._REF_OVER_TTL_S if over else self._REF_CACHE_TTL_S):
                    return hit[1]
            wanted.append((repo, num))
            return unread

        seen = cache.get(f"repos:{agent.id}")
        repos: list[str] | None = None
        if seen and now - seen[0] < self._REF_CACHE_TTL_S:
            repos = list((seen[1] or {}).get("repos") or [])
        at_work = self._repos_at_work(agent)

        struck = 0
        for t, text in asked:
            refs = self._pulls_named(text)
            if not refs:
                continue
            ended = self._all_ended(refs, _kept, unread, repos, token, at_work)
            if not ended:
                continue
            t.status = "skipped"
            t.description = (
                f"{t.description} *(struck: {'; '.join(ended)}: nothing is left to do there)*"
            )
            struck += 1
        if wanted or repos is None:
            self._read_refs_behind(agent.id, token, wanted, repos=repos is None)
        if struck:
            self._write_plan(agent)
            logger.info(
                "Agent %s: %d planned task(s) struck — what they name is merged or closed already",
                agent.id,
                struck,
            )
        return struck

    def _strike_under_standing_orders(self, agent: Agent) -> int:
        """Strike, at plan time, any pending task a standing order covers —
        product, repo or topic scoped. The order was already in her context;
        a plan that still carries the work is corrected, not merely warned.
        2026-11-06: the founder had told the CTO directly to stop building
        red tape; the ladder brought a PR-template rollout forward because
        nothing the framework reads held that instruction."""
        if agent.task_queue is None:
            return 0
        try:
            from cortiva.core import standing_orders as _so

            orders = _so.load(self.agents_dir)
        except Exception:
            return 0
        if not orders:
            return 0
        struck = 0
        for t in agent.task_queue.tasks:
            if t.status != "pending" or self._already_struck(t):
                continue
            order = _so.matching_order(
                orders, f"{t.description or ''} {self._covered_titles_named(t.description)}"
            )
            if order is None:
                continue
            by = (order.get("issued_by") or {}).get("name") or "leadership"
            t.status = "skipped"
            t.description = (
                f"{t.description} *(struck: standing order from {by} — "
                f'"{str(order.get("text") or "")[:90]}")*'
            )
            struck += 1
        if struck:
            self._write_plan(agent)
            logger.info(
                "Agent %s: %d planned task(s) struck — covered by a standing order",
                agent.id,
                struck,
            )
        return struck

    # The whole slug is the name, however long: a 40-character cap here cut
    # 'automate-directive-scope-delegate-and-track' to '…-and-tr' and made
    # 'ack — Code the repetitive…' its purpose (cto, Mini-2, November 2026).
    # ``factory.slug`` shortens an over-long name at a word.
    _BUILD_LINE_RE = re.compile(
        r"^\W*build[_ ]station\W+(?P<name>[A-Za-z0-9_-]{2,})\W*(?P<rest>.*)$", re.IGNORECASE
    )
    # Tokens a plan line puts first that are never a station's name.
    _NOT_A_STATION_NAME = frozenset(
        {
            "re",
            "fwd",
            "fw",
            "blocked",
            "high",
            "critical",
            "urgent",
            "task",
            "todo",
            "new",
            "the",
            "and",
            "for",
        }
    )

    def _scaffold_stations_from_plan(self, agent: Agent) -> int:
        """A plan line written as ``build_station: <name> — <purpose>`` is the
        verb, not a task to think about: scaffold the station and queue its
        build. 2026-11-06 18:31: Yuki's creative rung produced exactly that
        line and nothing happened, because the contract was a tool call."""
        if agent.task_queue is None:
            return 0
        made = 0
        settled = 0
        for t in list(agent.task_queue.tasks):
            # A line that was mid-session when the fabric restarted comes back
            # in_progress (21:05: Maren's 'build_station:' line relaunched as a
            # second session); it is settled the same way as a pending one.
            if t.status not in ("pending", "in_progress"):
                continue
            m = self._BUILD_LINE_RE.match((t.description or "").strip())
            if not m:
                continue
            name = _factory.slug(m.group("name"))
            rest = m.group("rest") or ""
            # A first token that is a prefix or a tag is not a name: 'build_station:
            # Re: [Blocked] CI Gate Routing — …' became station 're' (ceo, 10:00
            # on 2026-11-07). It yields to a slug of the purpose's content words.
            if name in self._NOT_A_STATION_NAME or len(name) < 3 or name.isdigit():
                words = [
                    w
                    for w in re.findall(r"[a-z0-9]+", rest.lower())
                    if len(w) >= 2 and w not in self._NOT_A_STATION_NAME
                ][:3]
                if not words:
                    continue
                name = "-".join(words)
            purpose = re.sub(r"^[\s:—–-]+", "", rest).strip() or name
            if (_factory.factory_dir(agent.directory) / name).is_dir():
                # Already on the floor (scaffolded on an earlier pass, or built):
                # the line is done, not a station to scaffold again. Maren's
                # 'build_station: Founder Steer…' line came back pending every
                # pass after the first (20:54).
                t.status = "done"
                t.outcome = f"station '{name}' is already on the floor"
                made += 0
                continue
            # Match phrases: the name when it is a multi-word slug, else the
            # purpose's stem. A single generic word as a match ("founder",
            # from Maren's 'build_station: Founder Steer: …' at 20:42) would
            # route every task that mentions it through the station once ready.
            # The purpose's stem is a last resort: it describes the station
            # ("codify repetitive failure", "automate manual sweep" — the
            # latter on four of one agent's stations), not the work. The
            # phrases that meet real tasks are learned from her done ledger
            # in _handle_build_station.
            matches: list[str] = []
            if "-" in name:
                matches.append(name.replace("-", " "))
            else:
                stem = self._stem(purpose)
                if stem:
                    matches.append(" ".join(stem.split()[:3]))
            if not matches:
                matches = [purpose[:40]]
            refused = self._handle_build_station(
                agent, {"name": name, "purpose": purpose, "matches": matches, "brief": purpose}
            )
            if not refused:
                t.status = "done"
                t.outcome = f"station '{name}' scaffolded — build queued"
                made += 1
            elif "was not scaffolded" in refused:
                # It exists already — hers under another name, or a colleague's
                # that takes her work. The line is settled, and says so.
                t.status = "done"
                t.outcome = refused[:300]
                settled += 1
        if made or settled:
            self._write_plan(agent)
        return made

    _HELD_MAIL_WINDOW_S = 24 * 3600

    def _held_mail_context(self, agent: Agent) -> str:
        """Mail of hers the node did NOT send in the last day, with the
        reason — so a wrong address or a repeat ask is corrected by her, not
        quietly parked. 2026-11-06: three mails to samantha@innovology.io
        (no such mailbox) were held one after another; the reason only ever
        reached a folder she never reads."""
        import time as _time

        held_dir = Path(agent.directory) / "outbox" / "email" / "held"
        if not held_dir.is_dir():
            return ""
        cutoff = _time.time() - self._HELD_MAIL_WINDOW_S
        rows: list[tuple[float, str]] = []
        for p in held_dir.glob("*.json"):
            try:
                t = p.stat().st_mtime
                if t < cutoff:
                    continue
                m = json.loads(p.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            if not isinstance(m, dict):
                continue
            to = m.get("to")
            to_s = str(to[0] if isinstance(to, list) and to else to or "")
            rows.append(
                (
                    t,
                    f'- to **{to_s}** — "{str(m.get("subject", ""))[:80]}": '
                    f"{str(m.get('held_reason', '')) or 'held'}",
                )
            )
        if not rows:
            return ""
        rows.sort()
        lines = [
            "## ✋ Mail of yours that was NOT sent",
            "",
            "The node held these instead of sending them — each with the reason. "
            "Nobody received them. Read the reason and fix the cause: a wrong "
            "address (use the directory above), a repeat that added nothing (say "
            "something new or wait for their answer), or a colleague who is not "
            "working (they will not read it). Do not simply resend.",
            "",
        ]
        lines.extend(line for _, line in rows[-8:])
        return "\n".join(lines)

    # What counts as inbound: mail, a directive, GitHub feedback, a held
    # mail. The agent's own bookkeeping (commitments, expectations,
    # timesheet) is not inbound and must not re-trigger planning.
    _INBOUND_FILES = ("directives.json", "github_feedback.json")

    def _inbound_changed_since(self, agent: Agent, since: float) -> bool:
        d = Path(agent.directory)
        inbox = d / "inbox"
        if inbox.is_dir() and any(inbox.glob("*.json")):
            return True  # unread mail
        if inbox.is_dir():
            # A note a colleague's session left here as a file, lately.
            try:
                fresh = time.time() - self._NOTE_STALE_H * 3600.0
                if any(p.stat().st_mtime >= fresh for p in inbox.glob("*.md")):
                    return True
            except OSError:
                pass
        read = inbox / "read"
        if read.is_dir():
            try:
                if any(p.stat().st_mtime > since for p in read.glob("*.json")):
                    return True
            except OSError:
                pass
        for name in self._INBOUND_FILES:
            p = d / name
            try:
                if p.exists() and p.stat().st_mtime > since:
                    return True
            except OSError:
                continue
        held = d / "outbox" / "email" / "held"
        if held.is_dir():
            try:
                if any(p.stat().st_mtime > since for p in held.glob("*.json")):
                    return True
            except OSError:
                pass
        return False

    @staticmethod
    def _queue_from_plan_text(text: str) -> Any:
        """Parse a rendered plan back into a queue, keeping what the render
        says about each line: a struck or skipped item stays skipped."""
        from cortiva.core.agent import _parse_plan

        queue = _parse_plan(text)
        marked = [
            line.lower()
            for line in text.splitlines()
            if "*(struck:" in line or "*(skipped)*" in line
        ]
        if marked:
            for t in queue.tasks:
                head = t.description.lower()[:40]
                if t.status == "pending" and head and any(head in m for m in marked):
                    t.status = "skipped"
        return queue

    def _standing_plan_pending(self, agent: Agent) -> int:
        """Load the standing plan into the queue regardless of inbound
        change; returns how many tasks are pending (0 = no standing plan)."""
        path = agent.identity_path("plan")
        try:
            if not path.exists():
                return 0
            text = path.read_text(encoding="utf-8")
        except OSError:
            return 0
        queue = self._queue_from_plan_text(text)
        pending = sum(1 for t in queue.tasks if t.status == "pending")
        if not pending:
            return 0
        agent.task_queue = queue
        return pending

    def _resume_plan(self, agent: Agent) -> int | None:
        """Pick the standing plan back up if it still has pending work and
        nothing inbound has changed since it was made — across days too: a
        wake never plans; only an input does. Returns the number of pending
        tasks, or None when a fresh plan is needed (first wake of the
        agent's life, everything done, or something arrived)."""
        path = agent.identity_path("plan")
        try:
            if not path.exists():
                return None
            st = path.stat()
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None
        queue = self._queue_from_plan_text(text)
        pending = sum(1 for t in queue.tasks if t.status == "pending")
        if not pending:
            return None
        made = self._last_plan_ts.get(agent.id) or st.st_mtime
        if self._inbound_changed_since(agent, made):
            return None
        agent.task_queue = queue
        self._last_plan_ts[agent.id] = made
        return pending

    # The brain decides when to sleep (fragmentation / exhaustion); the rota is
    # the outer bound. This is the inner one: a wake lasts at least this long
    # before a wind-down can take it, so the meter cannot thrash an agent
    # between sleeping and waking.
    _MIN_AWAKE_BEFORE_WIND_DOWN_S = 20 * 60

    def _awake_long_enough_to_wind_down(self, agent: Agent) -> bool:
        from datetime import UTC, datetime

        last = getattr(agent, "last_wake", None)
        if last is None:
            return True
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        return (datetime.now(UTC) - last).total_seconds() >= self._MIN_AWAKE_BEFORE_WIND_DOWN_S

    # A reassessment triggered by an input is a small adjustment to the
    # standing checklist, not a re-derivation of the day from a 31-block pack.
    # Context = the checklist + what arrived (+ what stands over it) and
    # nothing else: ~4k tokens instead of ~14k. "It should be 100s of small
    # asks that build and adjust the persisted knowledge graph" (founder,
    # 2026-11-06). The proactive (empty-queue) reassessment keeps the full
    # context for now.
    _LIGHT_REPLAN = True

    # An idle agent (clear list, nothing arrived) looks for work at a cadence
    # that backs off while the honest answer stays "nothing": 6 min, 12, 24,
    # 48, then hourly — and snaps back to 6 min the moment something lands or
    # an idle look finds a real next step. 2026-11-06: five agents on a
    # 5-minute rota each bought a full 23k-token replan every 6 idle minutes.
    _IDLE_BACKOFF_MAX_S = 3600.0

    # Something lands on a full plate. The person it landed on judges one
    # thing — drop everything, or join the queue — and gets on. Nobody is
    # asked, and the plan is not rebuilt.
    _ARRIVAL_TRIAGE_PROMPT = (
        "Something arrived since your checklist was made (above). The call is yours "
        "and nobody else's: for each thing that arrived and needs work from you, "
        "decide whether it is drop-everything or joins the queue. Reply with one "
        "line per item and nothing else:\n"
        "NOW: <the task, one line> — it cannot wait; you take it next, ahead of "
        "everything\n"
        "QUEUE: <the task, one line> — it waits its turn behind what you already "
        "have\n"
        "NONE — nothing that arrived needs work from you\n"
        "A colleague's work stays theirs: it joins your list only for the part "
        "you owe.\n"
        "Do not rewrite the checklist; it stays as it is. Call it wrong and "
        "something is delivered early, or a colleague waits. Make the call and get on."
    )
    _ARRIVAL_VERDICT_RE = re.compile(
        r"^\s*(?:[-*\d.)]+\s*)?[*_`]*(NOW|QUEUE|ADD|TAKE|NONE)\b[*_`]*\s*[:—–-]?\s*(.*)$",
        re.IGNORECASE,
    )
    _ARRIVAL_MAX_ITEMS = 5

    # A clear list is one more small call: name one thing, or none. Asked to
    # hand back the whole checklist with an item added, the model spent its
    # allowance before it answered (Mini-2, 2026-11-17: 11 of 30 came back
    # empty, at a median of 80 s each).
    _IDLE_ANSWER_FORM = (
        " Reply with one line and nothing else:\n"
        "ADD: <the item, one line>\n"
        "NONE — if there is honestly nothing\n"
        "Do not rewrite the checklist; it stays as it is."
    )

    def _arrivals_context(self, agent: Agent, since: float) -> str:
        """Directives and GitHub activity that reached the agent after
        ``since``, and a count of what it already carries."""
        from datetime import UTC, datetime

        def _new(stamp: Any) -> bool:
            try:
                at = datetime.fromisoformat(str(stamp))
            except (ValueError, TypeError):
                return False
            if at.tzinfo is None:
                at = at.replace(tzinfo=UTC)
            return at.timestamp() > since

        directives = self._open_directives(agent)
        threads = self._open_github_feedback(agent)
        new_d = [d for d in directives if _new(d.get("opened_at"))]
        new_t = [d for d in threads if _new(d.get("last_seen"))]
        lines: list[str] = []
        for d in new_d[:8]:
            who = d.get("label") or d.get("from") or d.get("from_addr") or "above"
            lines.append(
                f"- Directive from {who}: **{d.get('subject', '(no subject)')}** — "
                f"{str(d.get('snippet', ''))[:240]}"
            )
        for d in new_t[:8]:
            lines.append(
                f"- GitHub {d.get('ref', '')}: {d.get('subject', '')} — "
                f"{str(d.get('snippet', ''))[:160]}"
            )
        carried = []
        if len(directives) - len(new_d) > 0:
            carried.append(f"{len(directives) - len(new_d)} open directive(s)")
        if len(threads) - len(new_t) > 0:
            carried.append(f"{len(threads) - len(new_t)} GitHub thread(s)")
        if not lines and not carried:
            return ""
        out = ["## What arrived", ""] + (lines or ["- nothing new from above or on GitHub"])
        if carried:
            out += [
                "",
                "Already on your books before this, and not what arrived: "
                + " and ".join(carried)
                + ". Leave them where they are.",
            ]
        return "\n".join(out)

    def _plan_with_arrivals(
        self, agent: Agent, reply: str, *, limit: int | None = None, why: str = "Arrival triage"
    ) -> str | None:
        """The standing checklist with the agent's verdicts placed in it: a
        NOW item at the head as critical, a QUEUE or ADD item at the foot.
        ``None`` when the reply holds no verdict."""
        limit = limit or self._ARRIVAL_MAX_ITEMS
        verdicts: list[tuple[str, str]] = []
        seen_verdict = False
        for line in (reply or "").splitlines():
            m = self._ARRIVAL_VERDICT_RE.match(line)
            if not m:
                continue
            seen_verdict = True
            what = m.group(1).upper()
            item = re.sub(r"\s+[—–-]\s+it (?:cannot wait|waits its turn).*$", "", m.group(2))
            item = item.strip(" *_`<>").strip()
            # "QUEUE: NONE" is the model filling in the form, not a task.
            empty = item.rstrip(".").upper() in ("", "NONE", "NOTHING", "N/A")
            if what != "NONE" and not empty and len(verdicts) < limit:
                verdicts.append((what, item))
        if not seen_verdict:
            return None
        self._write_plan(agent)
        lines: list[str] = []
        for line in agent.read_identity("plan").splitlines():
            if line.strip() == "## Exceptions":
                break
            lines.append(line)
        while lines and not lines[-1].strip():
            lines.pop()
        head = 1 if lines and lines[0].startswith("#") else 0
        tasks = agent.task_queue.tasks if agent.task_queue is not None else []
        open_keys = {
            _task_key(x.description)
            for t in tasks
            for x in (t, *(t.subtasks or []))
            if x.status in ("pending", "in_progress", "acknowledged")
        }
        # Set aside today, and offered again by an idle look: it stays set
        # aside. One item that its station could not run was added again every
        # six minutes until it was fifteen of the twenty-one lines on a
        # checklist (Mini-2, 2026-11-19).
        set_aside = {
            _task_key(x.description)
            for t in tasks
            for x in (t, *(t.subtasks or []))
            if x.status in ("skipped", "exception")
        }
        now: list[str] = []
        queued: list[str] = []
        for what, item in verdicts:
            key = _task_key(item)
            if not key or key in {_task_key(x) for x in now + queued}:
                continue
            if why == "Idle step" and key in set_aside:
                logger.info(
                    "Idle step for %s: '%s' was set aside today; not added again",
                    agent.id,
                    item[:70],
                )
                continue
            if key in open_keys:
                if what != "NOW":
                    continue  # already in the queue, and that is where it stays
                # Already listed and now urgent: it moves to the head.
                lines = [
                    ln
                    for ln in lines
                    if ln[:1].isspace()
                    or _task_key(re.sub(r"^[-*]\s*\[[ xX]\]\s*(?:\*\*\[\w+\]\*\*\s*)?", "", ln))
                    != key
                ]
            (now if what == "NOW" else queued).append(item)
        body = lines[:head] + [f"- [ ] **[CRITICAL]** {x}" for x in now] + lines[head:]
        body += [f"- [ ] {x}" for x in queued]
        logger.info(
            "%s for %s: %d now, %d queued, checklist otherwise as it was",
            why,
            agent.id,
            len(now),
            len(queued),
        )
        return "\n".join(body) + "\n"

    async def _replan_light(self, agent: Agent, messages: list[Any], *, idle: bool = False) -> None:
        """One small ask against what Myelin already holds. Not idle: adjust
        the standing checklist for what arrived. Idle (the list is clear): the
        ladder a person climbs when their day's list is done — first bring
        forward anything not bound to its day, then, if nothing moves, get
        creative: contribute to the goal or streamline the future (build a
        station). Back-off only when both rungs come back empty."""
        identity = agent.read_all_identity()
        base: list[str] = []
        resp = str(identity.get("responsibilities", "")).strip()
        if resp:
            base.append("## Your Responsibilities\n" + resp[:1500])
        plan = agent.plan_in_view().strip()
        base.append("## Your current checklist\n" + (plan or "(empty)"))
        # The mission stands over the checklist in every ask, in its short
        # form: this is the ask that decides what the agent does next.
        mission_brief = self._mission_brief(agent)
        if mission_brief:
            base.append(mission_brief)
        # What arrived / what stands over the plan — the only reasons to change it.
        await self._ground_inbox(agent)
        await self._ground_directives(agent)
        try:
            await self._check_what_colleagues_stated(agent, messages)
        except Exception:
            logger.debug("statement check failed for %s", agent.id, exc_info=True)
        if idle:
            blocks: tuple[str, ...] = (
                self._email_inbox_context(agent),
                self._directive_salience_context(agent),
                self._directive_references_context(agent),
                self._github_feedback_context(agent),
                self._held_mail_context(agent),
                self._unverified_context(agent),
                self._statements_context(agent),
                self._inactive_context(agent),
                self._team_chat_context(agent),
            )
        else:
            # An arrival is judged on what arrived. Shown every open directive
            # and thread each time, the agent re-judged all of them on each
            # arrival (Mini-2, 2026-11-17: three items called NOW at once,
            # one of them three days old).
            since = self._last_plan_ts.get(agent.id) or (time.time() - 1800)
            blocks = (
                self._email_inbox_context(agent),
                self._arrivals_context(agent, since),
                self._statements_context(agent),
                self._held_mail_context(agent),
                self._team_chat_context(agent),
            )
        for block in blocks:
            if block:
                base.append(block)
        if messages:
            rendered = "\n".join(
                f"- {getattr(m, 'content', m)}" for m in messages[-10:] if getattr(m, "content", m)
            )
            if rendered:
                base.append("## Messages that landed\n" + rendered)

        async def _ask(parts: list[str], prompt: str, *, triage: bool = False) -> int | None:
            """One ask; returns how many pending tasks it added, None if no budget."""
            context = "\n\n---\n\n".join(parts)
            self.session_manager.validate_agent(agent.id, context)
            approval = None
            if self.budget_manager:
                approval = self.budget_manager.request_budget(agent.id, "high")
                can = approval.approved
            else:
                can = agent.spend_consciousness()
            if not can:
                return None
            queue_tasks = agent.task_queue.tasks if agent.task_queue is not None else []
            before = sum(1 for t in queue_tasks if t.status == "pending")
            before_keys = {_task_key(t.description) for t in queue_tasks if t.status == "pending"}
            self._meter_model_call(agent, "replan")
            self._note_context(agent, "replan", context)
            asked_at = time.monotonic()
            response = await self.consciousness.think(
                agent_id=agent.id,
                context=context,
                prompt=prompt,
                priority=Priority.HIGH,
                metadata={"call_type": "replan", "light": True, "idle": idle, "quick": True},
            )
            self._shadow_signal(
                "triage" if triage else "idle",
                agent,
                context,
                prompt,
                str(response.content or ""),
                time.monotonic() - asked_at,
            )
            self._meter_tokens(agent, "replan", response)
            if self.budget_manager and approval and approval.backend:
                self.budget_manager.record_usage(
                    agent.id, approval.backend, response.tokens_in, response.tokens_out
                )
                agent.spend_consciousness()
            reply = response.content or ""
            if triage:
                placed = self._plan_with_arrivals(agent, reply)
            elif re.search(r"^\s*[-*]\s*\[[ xX]\]", reply, re.MULTILINE):
                placed = None  # a whole checklist came back; it is read as one
            else:
                placed = self._plan_with_arrivals(agent, reply, limit=1, why="Idle step")
            if placed is None and not _parse_plan(response.content or "").tasks:
                # No verdict and no checklist: the model ran out before it
                # answered. The plan the agent has is kept, not replaced by
                # nothing.
                logger.warning(
                    "Agent %s: the %s ask came back with nothing usable; checklist kept",
                    agent.id,
                    "arrival" if triage else "idle",
                )
                self._last_plan_ts[agent.id] = time.time()
                return 0
            # A reply that is a checklist after all is taken as one.
            agent.update_plan(placed if placed is not None else response.content)
            if idle:
                # The rung asked for exactly ONE item. A model that answers with
                # a paragraph of status lines ('Agent messages dispatched to…',
                # 'Commitments tracked in ledger…', amara 21:58) gets the first
                # new line kept and the rest struck as not asked for.
                extra = 0
                for t in agent.task_queue.tasks if agent.task_queue is not None else []:
                    if t.status == "pending" and _task_key(t.description) not in before_keys:
                        extra += 1
                        if extra > 1:
                            t.status = "skipped"
                            t.description = f"{t.description} *(struck: one item was asked for)*"
            self._strike_non_tasks(agent)
            self._strike_tasks_for_inactive(agent)
            self._strike_phantom_refs(agent)
            self._strike_settled_refs(agent)
            self._strike_under_standing_orders(agent)
            self._scaffold_stations_from_plan(agent)
            self._write_plan(agent)  # statuses pinned by update_plan reach plan.md
            self._last_plan_ts[agent.id] = time.time()
            queue_tasks = agent.task_queue.tasks if agent.task_queue is not None else []
            after = sum(1 for t in queue_tasks if t.status == "pending")
            return max(0, after - before)

        try:
            if not idle:
                await _ask(base, self._ARRIVAL_TRIAGE_PROMPT, triage=True)
                # Someone whose checklist never clears is still shown what
                # GitHub waits on them for. A pull request sat seven hours on
                # one person who was never idle (Mini-2, 2026-11-18).
                await self._place_what_github_waits_for(agent, leading=False)
                agent._idle_interval_s = self._IDLE_REASSESS_INTERVAL_S  # something landed
                return

            # A pull request that waits on this person is their next item,
            # ahead of anything the model might name.
            if await self._place_what_github_waits_for(agent):
                agent._idle_interval_s = self._IDLE_REASSESS_INTERVAL_S
                return

            # Rung 0 — the mission. A clear checklist while the mission is
            # short of its end state is not free time.
            added: int | None = 0
            if mission_brief and self._mission_has_work(agent):
                added = await _ask(
                    base,
                    "Your checklist is clear and your mission (above) is not at its end "
                    "state. Name exactly ONE item: the step you can take yourself, now, "
                    "that moves the first thing listed under the mission — the route if "
                    "it is not proven, otherwise the first condition not met. If you "
                    "cannot do that step yourself, the item is the one message to the "
                    "teammate who can, naming the step and the place; a human is asked "
                    "only for what nobody on the team can do. If a colleague already has "
                    "that step in hand and nothing of yours can move a condition, answer "
                    "NONE." + self._IDLE_ANSWER_FORM,
                )
            if added:
                agent._idle_interval_s = self._IDLE_REASSESS_INTERVAL_S
                logger.info("Idle: %s took a step on the mission", agent.id)
                return

            # Someone who leads others and holds no number the system can
            # read is given it as work, again every two hours until there is one.
            if self._owes_a_number(agent):
                # The item is placed, not asked for. Asked to add it, one
                # agent handed its checklist back without it and the other
                # wrote the commands out as its answer (Mini-2, 2026-11-17);
                # neither reached a work session.
                self._number_was_asked(agent)
                # Ticked earlier with nothing declared: the same item is
                # opened again. Added as a second line it would take the
                # first one's "done" and never be worked (Mini-2, 2026-11-17).
                key = _task_key(self._NUMBER_ITEM)
                ticked = [
                    t
                    for t in (agent.task_queue.tasks if agent.task_queue is not None else [])
                    if _task_key(t.description) == key and t.status in ("done", "skipped")
                ]
                placed = (
                    None
                    if ticked
                    else self._plan_with_arrivals(
                        agent, "ADD: " + self._NUMBER_ITEM, limit=1, why="Number owed"
                    )
                )
                if ticked:
                    ticked[0].status = "pending"
                    logger.info(
                        "Number owed for %s: ticked with nothing declared, reopened", agent.id
                    )
                elif placed is not None:
                    agent.update_plan(placed)
                if ticked or placed is not None:
                    self._write_plan(agent)
                    self._last_plan_ts[agent.id] = time.time()
                    agent._idle_interval_s = self._IDLE_REASSESS_INTERVAL_S
                    logger.info("Idle: %s was given the number it is held to as work", agent.id)
                    return

            # A condition that waits on one person is its register owner's to
            # look at: could the team do and show it instead?
            if self._place_conditions_that_wait_on_one_person(agent):
                agent._idle_interval_s = self._IDLE_REASSESS_INTERVAL_S
                return

            # A number with a source that reads nothing is its owner's work too.
            if self._place_a_source_that_reads_nothing(agent):
                agent._idle_interval_s = self._IDLE_REASSESS_INTERVAL_S
                return

            # Rung 1 — bring forward. Only when there is something to bring.
            later = self._later_this_week_context(agent)
            if later:
                added = await _ask(
                    base + [later],
                    "Your checklist is clear. Look at what is planned for later this "
                    "week and at your promises not yet due (above). Bring forward ONE "
                    "item that is not bound to its day — an outstanding admin task, a "
                    "draft, a check you can do now. A review, a meeting or anything "
                    "fixed to a date stays where it is. If every remaining item is "
                    "bound to its day, answer NONE." + self._IDLE_ANSWER_FORM,
                )
            if added:
                agent._idle_interval_s = self._IDLE_REASSESS_INTERVAL_S
                logger.info(
                    "Idle: %s brought forward %d item(s) from later this week", agent.id, added
                )
                return

            # Rung 2 — get creative: contribute to the goal, or streamline the future.
            creative = base + [
                "## What the world has confirmed from you today\n"
                + (
                    self._outcomes_today_line(agent)
                    or "nothing yet — nothing merged, live, closed or accepted"
                )
            ]
            for block in (
                self._measures_context(agent),
                self._team_truth_context(agent),
                self._recurring_steps_context(agent),
                self._factory_context(agent),
                self._model_meter_context(agent),
            ):
                if block:
                    creative.append(block)
            added = await _ask(
                creative,
                "Your checklist is clear and nothing can be brought forward. This is "
                "where a person gets creative: contribute to the goal, or streamline the "
                "future to free up time. Choose exactly ONE: (a) a "
                "step you can produce yourself that moves the company's scoreboard — a "
                "PR someone else merges, a mission condition met, a lead; for a manager, the "
                "report whose promise is most at risk and what you will do about it; "
                "(b) a step you keep doing by hand that belongs on your factory floor — "
                "name it with build_station so the build goes on the checklist; (c) a "
                "station that failed — fix it. Answer NONE only if there is genuinely "
                "nothing: resting is then honest, inventing work is not." + self._IDLE_ANSWER_FORM,
            )
            if added:
                agent._idle_interval_s = self._IDLE_REASSESS_INTERVAL_S
                logger.info("Idle: %s found something to contribute or streamline", agent.id)
                return
            cur = float(getattr(agent, "_idle_interval_s", self._IDLE_REASSESS_INTERVAL_S))
            agent._idle_interval_s = min(self._IDLE_BACKOFF_MAX_S, cur * 2)
            logger.info(
                "Idle: nothing to bring forward and nothing to build for %s — next look in %d min",
                agent.id,
                int(agent._idle_interval_s // 60),
            )
        finally:
            if agent.state == AgentState.REPLANNING:
                agent.transition(AgentState.EXECUTING)

    # What each agent actually completed, by day — the framework's own light
    # ledger (``<agent>/done.jsonl``). It filters the week's plan of things
    # already done, and it is the factual case for a station: "you have done
    # this by hand four times this week" is data, not a nudge.
    _DONE_LEDGER = "done.jsonl"
    _STEM_STOP = frozenset(
        "the a an and or of to for in on with by from at as is are be this that "
        "my our your their it its into via per up out all any new".split()
    )

    _PRIORITY_TAGS = frozenset({"high", "urgent", "critical", "low", "normal", "p0", "p1", "p2"})

    @classmethod
    def _stem(cls, description: str) -> str:
        """Six content words of a task, for recurrence: priority tags, numbers
        and stopwords dropped so '[HIGH] Triage 11 threads' and 'Triage 19
        threads' are the same step."""
        text = re.sub(r"\[[A-Za-z0-9 ]+\]", " ", description or "")
        words = [
            w
            for w in _task_key(text).split()
            if w not in cls._STEM_STOP
            and w not in cls._PRIORITY_TAGS
            and not any(ch.isdigit() for ch in w)
            and len(w) > 2
        ]
        return " ".join(words[:6])

    def _record_done(self, agent: Agent, task: Task) -> None:
        try:
            from datetime import date as _date

            row = {
                "at": time.time(),
                "day": _date.today().isoformat(),
                "key": _task_key(task.description),
                "stem": self._stem(task.description),
                "description": (task.description or "")[:200],
                "outcome": (task.outcome or "")[:80],
            }
            with (agent.directory / self._DONE_LEDGER).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
        except Exception:
            logger.debug("done ledger write failed for %s", agent.id, exc_info=True)

    def _done_recent(self, agent: Agent, *, days: float = 14.0) -> list[dict[str, Any]]:
        path = agent.directory / self._DONE_LEDGER
        out: list[dict[str, Any]] = []
        cutoff = time.time() - days * 86400
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and float(d.get("at") or 0) >= cutoff:
                    out.append(d)
        except OSError:
            pass
        return out

    def _recurring_steps_context(self, agent: Agent) -> str:
        """Steps this agent has completed by hand more than once in the last
        fortnight, with counts — the factual case for a station."""
        groups: dict[str, list[dict[str, Any]]] = {}
        for d in self._done_recent(agent):
            stem = str(d.get("stem") or "")
            if not stem or str(d.get("outcome") or "").startswith("[station "):
                continue  # already on the floor
            groups.setdefault(stem, []).append(d)
        rep = sorted(
            ((k, v) for k, v in groups.items() if len(v) >= 2), key=lambda kv: -len(kv[1])
        )[:6]
        if not rep:
            return ""
        lines = ["## Steps you keep doing by hand (last 14 days)", ""]
        for stem, rows in rep:
            last = str(rows[-1].get("description") or "")[:90]
            lines.append(f'- {len(rows)}× — e.g. "{last}"')
        lines.append("")
        lines.append(
            "Each of these is a station to build: code it once (build_station), and the "
            "fabric runs the next ones for you while you watch the floor."
        )
        return "\n".join(lines)

    def _later_this_week_context(self, agent: Agent) -> str:
        """The week's plan items still open and the promises not yet due — the
        pool a clear list is refilled from. '' when there is nothing to bring."""
        from datetime import date as _date

        lines: list[str] = []
        # Never offer what a standing order would strike the moment it was
        # brought forward — the CTO's W45 plan was five items of red tape and
        # every idle look spent an ask picking one for the order to strike
        # (2026-11-06 19:42).
        try:
            from cortiva.core import standing_orders as _so

            orders = _so.load(self.agents_dir)
        except Exception:
            orders = []

        def _offerable(text: str) -> bool:
            return not orders or _so.matching_order(orders, text) is None

        try:
            weekly = Planner(agent.directory).store.current_weekly()
            if weekly is not None:
                done_stems = {str(d.get("stem") or "") for d in self._done_recent(agent, days=7.0)}
                done_stems.discard("")
                open_items = [
                    ln.strip()
                    for ln in str(weekly.content or "").splitlines()
                    if ln.strip().startswith("- [ ]")
                    and self._stem(ln.strip()[5:]) not in done_stems  # already done this week
                    and _offerable(ln)
                ][:12]
                if open_items:
                    lines.append("### This week's plan, still open")
                    lines.extend(open_items)
        except Exception:
            logger.debug("weekly plan unreadable for %s", agent.id, exc_info=True)
        try:
            from cortiva.core import commitments as _cm

            today = _date.today().isoformat()
            later = []
            for c in _cm.load(agent.directory):
                if c.status not in ("open", "held"):
                    continue
                due = str(getattr(c, "due_at", "") or "")[:10]
                if due and due <= today:
                    continue  # due today or overdue: already on the list or owed now
                if not _offerable(c.what):
                    continue
                later.append(f"- due {due or 'unset'}: {c.what[:90]} → {c.to[:40]}")
            if later:
                lines.append("### Promises not yet due")
                lines.extend(later[:12])
        except Exception:
            logger.debug("commitments unreadable for %s", agent.id, exc_info=True)
        if not lines:
            return ""
        return "## Later this week — what could be brought forward\n" + "\n".join(lines)

    def _active_reports(self, agent: Agent) -> list[str]:
        if self.org is None:
            return []
        try:
            inactive = self._inactive_agent_ids()
        except Exception:
            inactive = set()
        return [r for r in self.org.subordinates_of(agent.id) if r not in inactive][:8]

    async def _refresh_team_truth(self, agent: Agent) -> None:
        """Refresh, from GitHub with each report's own token, what each
        report has opened today and merged this week. Bounded and cached."""
        import time as _time
        from datetime import UTC, datetime, timedelta

        from cortiva.core.grounding import agent_github_token, prs_merged_since

        for rid in self._active_reports(agent):
            try:
                ra = self.get_agent(rid)
            except Exception:
                continue
            await self._refresh_shipped_today(ra)
            now = _time.monotonic()
            last, _ = self._merged_week.get(rid, (0.0, None))
            if last and now - last < self._MERGED_WEEK_TTL_S:
                continue
            token = agent_github_token(Path(ra.directory))
            since = (datetime.now(UTC) - timedelta(days=7)).date().isoformat()
            try:
                merged = await asyncio.to_thread(prs_merged_since, token, since)
            except Exception:
                merged = None
            self._merged_week[rid] = (now, merged)

    def _team_truth_context(self, agent: Agent) -> str:
        """What the systems say actually moved for each report — the board a
        manager reads before any status report. Honest-empty: a report with
        no GitHub access shows 'unknown', never zero."""
        from datetime import UTC, datetime

        from cortiva.core import commitments as _cm

        reports = self._active_reports(agent)
        if not reports:
            return ""
        now = datetime.now(UTC)
        lines = [
            "## 📊 What actually moved — your team, from the systems themselves",
            "",
            "Opened/merged are read from GitHub with each report's own access; "
            "emails from their outbox; promises from their ledger. A status a "
            "report gives you that does not show up here is a claim — ask for "
            "the artifact before you believe it, and never pass it upward as fact.",
            "",
        ]
        for rid in reports:
            try:
                ra = self.get_agent(rid)
            except Exception:
                continue
            _, prs = self._shipped_today.get(rid, (0.0, None))
            if prs is None:
                opened = "PRs today: unknown (no GitHub access)"
            else:
                names = ", ".join(f"{p.get('repo', '')}#{p.get('number')}" for p in prs[:4])
                opened = f"PRs opened today: {len(prs)}" + (f" ({names})" if names else "")
            _, merged_week = self._merged_week.get(rid, (0.0, None))
            week = (
                "merged last 7 days: unknown"
                if merged_week is None
                else f"merged last 7 days: {merged_week}"
            )
            emails = len(self._sent_emails_today(ra))
            try:
                items = _cm.load(ra.directory)
            except Exception:
                items = []
            open_n = sum(1 for c in items if c.status == "open" and not c.claimed_delivered_at)
            unproven = [c for c in items if c.status == "open" and c.claimed_delivered_at]
            delivered_week = []
            for c in items:
                if c.status != "delivered" or not c.delivered_at:
                    continue
                try:
                    dt = datetime.fromisoformat(c.delivered_at)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=UTC)
                    if (now - dt).days <= 7:
                        delivered_week.append(c)
                except (ValueError, TypeError):
                    continue
            checked = sum(1 for c in delivered_week if c.artifact_check)
            lines.append(
                f"- **{rid}** — {opened} · {week} · emails sent today: {emails} · "
                f"promises: {open_n} open, {len(unproven)} said-done-but-unproven, "
                f"{len(delivered_week)} delivered this week ({checked} with a checked artifact)"
            )
            for c in unproven[:2]:
                why = c.artifact_check or c.verification or "no artifact"
                lines.append(f'  ⚠️ unproven: "{c.what[:80]}" — {why}')
        return "\n".join(lines)

    def _directive_references_context(self, agent: Agent) -> str:
        """The grounded references of every open directive, for task execution."""
        opens = [d for d in self._open_directives(agent) if d.get("references")]
        if not opens:
            return ""
        lines = ["## What the directives from above actually point at\n"]
        for d in opens:
            originator = d.get("from") or d.get("from_addr") or d.get("label") or "the originator"
            lines.append(f"- **{d.get('subject', '(no subject)')}**")
            lines.extend(self._render_references(d.get("references") or [], originator))
        return "\n".join(lines)

    def _directive_salience_context(self, agent: Agent) -> str:
        """Top-of-mind block for open directives from above / company missions.

        This is the salience the agent doesn't choose to feel — it sits ABOVE
        her self-set work and persists every cycle until she handles it or
        explicitly, consciously decides to defer (she may push back, but it must
        be a stated decision, never silent omission)."""
        opens = self._open_directives(agent)
        if not opens:
            return ""
        opens.sort(key=lambda d: (d.get("mission", False), d.get("rank_weight", 0)), reverse=True)
        lines = [
            "## ⬆️ Top of mind — directives from above / company missions\n",
            "These came from a superior or are company missions. They **outrank "
            "anything you set for yourself.** For EACH one this cycle: action it, "
            "or state explicitly in your plan why you're deferring and until "
            "when. You may disagree and push back — but only as a conscious, "
            "named decision, never by quietly leaving it off your list. Silently "
            "dropping a superior's ask is the one thing you must not do.\n",
            "**Each directive is now a COMMITMENT you OWE** — it's tracked in "
            "your commitments ledger and the pressure builds until it's "
            "delivered. It does **NOT** close when you reply 'I'll do it' or "
            "even 'done' — only when the commitment is marked **delivered**, "
            "i.e. the work actually happened. A reply to the sender does not "
            "close it.\n",
            "**If the work isn't yours to do directly, EXECUTE IT BY "
            "DELEGATING — through your authority.** A strategic order (re-"
            "prioritise the org, stop product X, ship Y) is delivered by you "
            "*cascading* it: email the owner who can act (the department head, "
            "the AR/resourcing lead, the engineer) with the explicit "
            "instruction — that lands the same kind of owed directive on THEM. "
            "If a structural change is needed (an agent's product/focus must "
            "move), direct the AR team to **refocus** them; don't just ask "
            "people to try harder. Track it to done, then reply to the "
            "originator with the *outcome* (not an acknowledgement).\n",
            "Decompose each into a parent task with SUB-TASKS:\n"
            "```\n"
            "- [ ] **[CRITICAL]** <their ask>\n"
            "  - [ ] Scope what's being asked + who owns the work\n"
            "  - [ ] Delegate to the owner(s) with explicit instruction\n"
            "        (and direct AR to refocus agents if their product must move)\n"
            "  - [ ] Track to delivery; mark the commitment delivered\n"
            "  - [ ] Reply to <originator> with the outcome\n"
            "```\n",
        ]
        for d in opens[:8]:
            tag = " **[COMPANY MISSION]**" if d.get("mission") else ""
            who = d.get("label") or d.get("from", "")
            # Name the originator + address so the required reply leaf is
            # concrete — "reply to whom?" can never be the excuse.
            originator = d.get("from") or d.get("from_addr") or who
            lines.append(
                f"- **{d.get('subject', '(no subject)')}**{tag} — from _{who}_  \n"
                f"  {d.get('snippet', '')}  \n"
                f"  ↳ owed commitment — delegate to the owner, deliver it, THEN "
                f"reply to {originator} with the outcome. It stays open until "
                f"delivered."
            )
            lines.extend(self._render_references(d.get("references") or [], originator))
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Commitments ledger — promises the agent MADE, tracked to delivery,
    # with a work-vs-time pressure that drives chemistry (rising cortisol)
    # as a deadline nears. The sibling of the directive register, but it
    # resolves only on actual delivery — never on a mere reply.
    # ------------------------------------------------------------------

    def _commitment_rank_weight(self, agent: Agent, to: str) -> float:
        """How hard a commitment should pull, by who it's owed to: a promise
        to the founder weighs more than one to a peer."""

        def _addr(s: str) -> str:
            m = re.search(r"[\w.+-]+@[\w.-]+", s or "")
            return m.group(0).lower() if m else (s or "").strip().lower()

        want = _addr(to)
        if not want:
            return 0.5
        for c in self._email_meta().get("contacts") or []:
            if _addr(str(c.get("address") or "")) == want:
                return 1.0  # owed to the founder
        if self.org is not None:
            mgr_id = self.org.manager_of(agent.id)
            if mgr_id:
                cards = {c["id"]: c for c in self._load_directory_cards()}
                card = cards.get(mgr_id) or {}
                if _addr(str(card.get("email") or "")) == want or mgr_id.lower() in want:
                    return 0.85  # owed to your manager
        return 0.5  # owed to a peer / colleague

    def _handle_register_commitment(self, agent: Agent, payload: dict) -> None:
        from cortiva.core import commitments as _cm

        to = str(payload.get("to") or "").strip()
        what = str(payload.get("what") or "").strip()
        if not (to and what):
            return
        # Chokepoint: a promise inside a halted scope must not enter the
        # ledger at all — once registered it would accrue pressure and
        # escalate, which is exactly how the org ended up chasing halted
        # work for weeks. Refused loudly; the salience block tells the
        # agent why and what to do instead (park + cite the order).
        try:
            from cortiva.core import standing_orders as _so

            order = _so.matching_order(_so.load(self.agents_dir), f"{what} {to}")
            if order is not None:
                logger.warning(
                    "Refused commitment of %s — standing order %s covers it: %s",
                    agent.id,
                    str(order.get("order_id", ""))[:8],
                    what[:80],
                )
                self._emit(
                    "commitment.refused_standing_order",
                    agent_id=agent.id,
                    what=what[:120],
                    order_id=order.get("order_id", ""),
                )
                return
        except Exception:
            logger.debug("standing-order check failed on register", exc_info=True)
        try:
            c = _cm.register(
                agent.directory,
                to=to,
                what=what,
                due=payload.get("due"),
                effort_hours=payload.get("effort_hours", 1.0),
                subtasks=list(payload.get("subtasks") or []),
                done_means=str(payload.get("done_means") or ""),
            )
            logger.info(
                "Agent %s registered commitment to %s due %s (~%.1fh): %s",
                agent.id,
                to,
                c.due_at,
                c.effort_hours,
                what[:60],
            )
            self._emit("commitment.registered", agent_id=agent.id, to=to, due=c.due_at)
        except Exception:
            logger.exception("register_commitment failed for %s", agent.id)

    def _handle_update_commitment(self, agent: Agent, payload: dict) -> None:
        from cortiva.core import commitments as _cm

        claimed_delivered = bool(payload.get("delivered"))
        try:
            c = _cm.update(
                agent.directory,
                commitment_id=str(payload.get("commitment_id") or ""),
                progress=payload.get("progress"),
                delivered=payload.get("delivered"),
                subtasks_done=list(payload.get("subtasks_done") or []) or None,
                effort_hours=payload.get("effort_hours"),
                artifact=str(payload.get("artifact") or ""),
                blocked_on=str(payload.get("blocked_on") or ""),
                blocked_to=str(payload.get("blocked_to") or ""),
                # Verify-before-trust: a 'delivered' claim must be backed by a
                # real artifact (sent email / PR / document), and a 'blocked'
                # claim by the ask actually being in the sent record — the
                # agent can't confabulate its way to done OR to relief.
                require_evidence=True,
            )
            if c is None:
                logger.info("update_commitment: no match for %s", agent.id)
                return
            logger.info(
                "Agent %s updated commitment %s -> status=%s progress=%.2f",
                agent.id,
                c.id[:8],
                c.status,
                _cm.progress_of(c),
            )
            if c.status == "delivered":
                self._emit(
                    "commitment.delivered",
                    agent_id=agent.id,
                    to=c.to,
                    verification=c.verification,
                )
                self._schedule_artifact_check(agent, c)
            elif c.status == "blocked":
                # The honest ask landed: pressure comes off, and the gap is
                # now the manager's to resolve (it surfaces in their
                # stewardship block as an unblock item).
                logger.info(
                    "Agent %s blocked commitment %s on '%s' — ask sent to %s",
                    agent.id,
                    c.id[:8],
                    c.blocked_on[:60],
                    c.blocked_to,
                )
                self._emit(
                    "commitment.blocked",
                    agent_id=agent.id,
                    blocked_on=c.blocked_on[:120],
                    blocked_to=c.blocked_to,
                )
            elif claimed_delivered and c.claimed_delivered_at:
                # The agent SAID delivered but reality didn't back it. Log it
                # loudly — the salience block surfaces it back next cycle so the
                # agent actually sends the deliverable instead of believing it
                # already did.
                logger.warning(
                    "Agent %s claimed commitment %s delivered but NO artifact "
                    "found — kept open. %s",
                    agent.id,
                    c.id[:8],
                    c.verification,
                )
                self._emit(
                    "commitment.unverified",
                    agent_id=agent.id,
                    to=c.to,
                    what=c.what,
                    reason=c.verification,
                )
        except Exception:
            logger.exception("update_commitment failed for %s", agent.id)

    def _can_refocus(self, caller: str, target: str) -> bool:
        """Authority to re-task another agent: you manage them (directly or up
        the chain), or you're in the AR / resourcing / people department —
        the org's designated workforce-allocation function."""
        if self.org is None or caller == target:
            return False
        cur = target
        for _ in range(12):  # walk up the management chain
            mgr = self.org.manager_of(cur)
            if not mgr:
                break
            if mgr == caller:
                return True
            cur = mgr
        dept = self.org.department_of(caller)
        name = (getattr(dept, "name", "") or "").strip().lower() if dept else ""
        if name in ("ar", "agent resourcing", "resourcing"):
            return True
        return any(k in name for k in ("resourc", "people", "workforce", "talent", "culture"))

    def _manages(self, caller: str, target: str) -> bool:
        """True when ``caller`` is in ``target``'s management chain (directly
        or above). Line management only — no department carve-outs: pushing
        back on a report's claimed delivery is a manager's act."""
        if self.org is None or caller == target:
            return False
        cur = target
        for _ in range(12):
            mgr = self.org.manager_of(cur)
            if not mgr:
                return False
            if mgr == caller:
                return True
            cur = mgr
        return False

    def _handle_accept_delivery(self, agent: Agent, payload: dict) -> None:
        """A manager's acceptance of a report's delivery after checking it —
        the downward reward (the node turns it into a ``manager_accepted``
        outcome the report is paid for). Authority-gated to the report's
        management chain; honoured only for a delivery that carries
        evidence, so acceptance can never launder a bare claim."""
        target = str(payload.get("report") or payload.get("agent_id") or "").strip()
        commitment_id = str(payload.get("commitment_id") or "").strip()
        checked = str(payload.get("checked") or payload.get("note") or "").strip()
        if not (target and commitment_id and checked):
            logger.info(
                "accept_delivery from %s ignored — report, commitment_id and what you checked are required",
                agent.id,
            )
            return
        if not self._manages(agent.id, target):
            logger.info(
                "accept_delivery REJECTED: %s is not in %s's management chain", agent.id, target
            )
            return
        try:
            from cortiva.core import commitments as _cm

            target_dir = self.agents_dir / target
            if not target_dir.is_dir():
                return
            c = _cm.accept(target_dir, commitment_id=commitment_id, by=agent.id, note=checked)
            if c is None:
                logger.info(
                    "accept_delivery: no delivered commitment %s for %s carries evidence — not accepted",
                    commitment_id[:8],
                    target,
                )
                return
            logger.info(
                "Agent %s ACCEPTED %s's delivery of %s: %s",
                agent.id,
                target,
                c.id[:8],
                checked[:80],
            )
            self._emit(
                "commitment.accepted", agent_id=target, accepted_by=agent.id, what=c.what[:120]
            )
        except Exception:
            logger.exception("accept_delivery failed for %s", agent.id)

    def _handle_reject_delivery(self, agent: Agent, payload: dict) -> None:
        """A manager's push-back on a report's claimed delivery: the claim
        didn't survive scrutiny, so the commitment reopens as owed, carrying
        the rejection note the report will see top-of-mind next cycle. The
        manager is expected to ALSO email the report the specific gap in their
        own voice — the ledger records the truth; the email carries the
        relationship. Authority-gated to the report's management chain."""
        target = str(payload.get("report") or payload.get("agent_id") or "").strip()
        commitment_id = str(payload.get("commitment_id") or "").strip()
        reason = str(payload.get("reason") or "").strip()
        if not (target and commitment_id and reason):
            logger.info(
                "reject_delivery from %s ignored — report, commitment_id and "
                "a specific reason are all required",
                agent.id,
            )
            return
        if not self._manages(agent.id, target):
            logger.info(
                "reject_delivery REJECTED: %s is not in %s's management chain",
                agent.id,
                target,
            )
            return
        try:
            from cortiva.core import commitments as _cm

            target_dir = self.agents_dir / target
            if not target_dir.is_dir():
                return
            c = _cm.reject(target_dir, commitment_id=commitment_id, by=agent.id, reason=reason)
            if c is None:
                logger.info(
                    "reject_delivery: no delivered commitment %s for %s",
                    commitment_id[:8],
                    target,
                )
                return
            logger.info(
                "Agent %s REJECTED %s's delivery of %s: %s",
                agent.id,
                target,
                c.id[:8],
                reason[:80],
            )
            self._emit(
                "commitment.rejected",
                agent_id=target,
                rejected_by=agent.id,
                what=c.what[:120],
                reason=reason[:200],
            )
        except Exception:
            logger.exception("reject_delivery failed for %s", agent.id)

    def _handle_refocus_agent(self, agent: Agent, payload: dict) -> None:
        """The org's executable re-task lever: redirect another agent onto a
        new priority. Lands an authority-weighted directive + linked commitment
        in the TARGET's register so they actually pivot — turning a leadership
        'stop X, do Y' decision into a tracked, owed deliverable for the team
        that does the work. Authority-gated."""
        import json
        from datetime import UTC, datetime, timedelta

        target = str(payload.get("agent_id") or "").strip()
        focus = str(payload.get("focus") or "").strip()
        reason = str(payload.get("reason") or "").strip()
        products = [str(p).strip() for p in (payload.get("products") or []) if str(p).strip()]
        if not (target and focus):
            return
        if not self._can_refocus(agent.id, target):
            logger.info(
                "refocus_agent REJECTED: %s lacks authority over %s",
                agent.id,
                target,
            )
            return

        # BEHAVIOURAL pivot — land an owed directive in the target's register.
        # Only possible when the target is on THIS node (same agents_dir); a
        # cross-node target is reached purely through the structural relay below.
        target_dir = self.agents_dir / target
        if target_dir.is_dir():
            subj = f"Refocus: your priority is now {focus}"
            snippet = (
                f"{reason} (re-tasked by {agent.id})" if reason else f"Re-tasked by {agent.id}."
            )
            commitment_id = ""
            try:
                from cortiva.core import commitments as _cm

                c = _cm.register(
                    target_dir,
                    to=agent.id,
                    what=f"Pivot to the new priority: {focus}",
                    due=(datetime.now(UTC) + timedelta(days=2)).isoformat(),
                    effort_hours=4.0,
                )
                commitment_id = c.id
            except Exception:
                logger.debug("refocus→commitment register failed", exc_info=True)
            path = target_dir / "directives.json"
            try:
                existing = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
            except (ValueError, OSError):
                existing = []
            if not any(d.get("subject") == subj and d.get("status") == "open" for d in existing):
                existing.append(
                    {
                        "from_addr": agent.id,
                        "from": agent.id,
                        "label": "management mandate",
                        "subject": subj,
                        "snippet": snippet[:240],
                        "rank_weight": 0.95,
                        "mission": False,
                        "opened_at": datetime.now(UTC).isoformat(),
                        "status": "open",
                        "commitment_id": commitment_id,
                    }
                )
                try:
                    path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
                except OSError:
                    logger.debug("could not write target directives", exc_info=True)

        # STRUCTURAL re-pin — relay to HQ via the caller's outbox (the same path
        # documents take). HQ rewrites the target's product focus and re-derives
        # its focus identity on whatever node it runs on. Always fired: it works
        # cross-node and keeps the durable products record in sync with the
        # behavioural pivot.
        try:
            import uuid as _uuid

            rdir = agent.directory / "outbox" / "refocus"
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / f"{_uuid.uuid4().hex}.json").write_text(
                json.dumps(
                    {
                        "by": agent.id,
                        "agent_id": target,
                        "focus": focus,
                        "reason": reason,
                        "products": products,
                    }
                ),
                encoding="utf-8",
            )
        except Exception:
            logger.debug("refocus relay write failed", exc_info=True)

        self._emit(
            "agent.refocused",
            agent_id=target,
            by=agent.id,
            focus=focus,
            reason=reason,
        )
        logger.info("refocus_agent: %s re-tasked %s → %s", agent.id, target, focus)

    async def _handle_drink_coffee(self, agent: Agent) -> None:
        """The agent chose to pull overtime. Route to the cognition plugin,
        which holds sleep-pressure-driven wind-down off for ~45 minutes. Also
        stamp the coffee ledger — the overtime-decision block suppresses while
        a cup is fresh, and escalations report it (proof the agent used its own
        levers before asking for help)."""
        try:
            await self.plugin_manager.dispatch_hook(agent.id, "coffee", {})
            logger.info(
                "Agent %s drank a coffee — overtime; wind-down held ~45m",
                agent.id,
            )
            self._emit("agent.coffee", agent_id=agent.id)
        except Exception:
            logger.debug("coffee hook failed", exc_info=True)
        try:
            from datetime import UTC, datetime

            path = agent.directory / "today" / "coffee.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            stamps: list[str] = []
            if path.exists():
                stamps = json.loads(path.read_text(encoding="utf-8")) or []
            stamps.append(datetime.now(UTC).isoformat())
            path.write_text(json.dumps(stamps[-50:]), encoding="utf-8")
        except Exception:
            logger.debug("coffee ledger stamp failed for %s", agent.id, exc_info=True)

    def _recent_coffees(self, agent: Agent, hours: float) -> int:
        """How many coffees the agent pulled in the last ``hours`` — read from
        the ledger ``_handle_drink_coffee`` stamps. 0 on any problem."""
        try:
            from datetime import UTC, datetime, timedelta

            path = agent.directory / "today" / "coffee.json"
            if not path.exists():
                return 0
            cutoff = datetime.now(UTC) - timedelta(hours=hours)
            n = 0
            for s in json.loads(path.read_text(encoding="utf-8")) or []:
                try:
                    if datetime.fromisoformat(s) >= cutoff:
                        n += 1
                except ValueError:
                    continue
            return n
        except Exception:
            return 0

    def _overtime_decision_context(self, agent: Agent) -> str:
        """The forced overtime choice — fires while any promise sits in the
        band where it NO LONGER fits normal working hours but overtime still
        lands it (NORMAL_PACE ≤ U < AT_RISK, not overdue).

        This is the gap that produced org-wide "I don't have enough time"
        complaints: agents hold the overtime capability (drink_coffee) but
        nothing confronted them with the choice while it could still help —
        they drifted through the saveable band, hit the wall, and the
        auto-escalation complained upward on their behalf. The block demands an
        explicit, stated decision instead: push, renegotiate, or escalate —
        never a bare complaint. Suppressed for ~45m after a coffee (the agent
        is already pushing; let them work)."""
        try:
            from cortiva.core import commitments as _cm

            items = _cm.load(agent.directory)
        except Exception:
            return ""
        savable = [c for c in items if _cm.overtime_can_save(c)]
        if not savable:
            return ""
        if self._recent_coffees(agent, hours=0.75) > 0:
            return ""  # already on overtime — let them push, don't nag
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        lines = [
            "## ☕ Overtime decision — these no longer fit in normal hours",
            "",
            "The promises below **won't land inside a normal working day any "
            "more, but they ARE still winnable by pushing** — you have the "
            "overtime capability: `drink_coffee` holds your wind-down off ~45 "
            "minutes per cup and stacks (honest cost: the tiredness isn't "
            "removed, it lands later). For EACH one, make an explicit choice "
            "THIS cycle and state it in your plan:",
            "1. **Pull overtime** — `drink_coffee` and keep working it now, or",
            "2. **Renegotiate** — email the counterparty NOW to re-scope or move the date, or",
            "3. **Escalate for help** — only with (1) and (2) consciously ruled out, and say why.",
            '**Complaining you "don\'t have enough time" while this choice '
            "sits unmade is not acceptable — the time exists; it's yours to "
            "take.**",
            "",
        ]
        for c in savable[:8]:
            u = _cm.required_utilisation(c, now)
            lines.append(
                f'- "{c.what}" to {c.to}, due {c.due_at} — needs '
                f"{u * 100:.0f}% of your remaining wall-clock (a normal day "
                f"gives ~{_cm.NORMAL_PACE_UTILISATION * 100:.0f}%)."
            )
        return "\n".join(lines)

    async def _dispatch_commitment_arousal(self, agent: Agent) -> None:
        """Feed the agent's aggregate commitment pressure into chemistry — the
        cortisol that rises as a deadline nears with work still owed. Read-only;
        idempotent (the plugin raises alertness to a floor, never stacks)."""
        try:
            from cortiva.core import commitments as _cm

            items = _cm.load(agent.directory)
            if not items:
                return
            summary = _cm.summarise(items)
            pressure = float(summary.get("pressure", 0.0) or 0.0)
            if pressure <= 0.0:
                return
            rank = self._commitment_rank_weight(agent, summary.get("top_to", ""))
            await self.plugin_manager.dispatch_hook(
                agent.id,
                "commitment",
                {
                    "pressure": pressure,
                    "rank_weight": rank,
                    "at_risk": summary.get("at_risk", 0),
                    "overdue": summary.get("overdue", 0),
                },
            )
        except Exception:
            logger.debug("commitment arousal hook failed", exc_info=True)

    # Days between founder briefs — the consultation cadence for org heads.
    _FOUNDER_BRIEF_CADENCE_DAYS = 7.0

    def _founder_addresses(self) -> set[str]:
        """Founder email addresses from the org's email config contacts."""
        addrs: set[str] = set()
        try:
            for c in self._email_meta().get("contacts") or []:
                m = re.search(r"[\w.+-]+@[\w.-]+", str(c.get("address", "")))
                if m:
                    addrs.add(m.group(0).lower())
        except Exception:
            logger.debug("founder address resolution failed", exc_info=True)
        return addrs

    def _is_org_head(self, agent: Agent) -> bool:
        """True for the agent at the top of the chart — has reports, and their
        named manager is a human outside the agent set (e.g. 'human-founder')."""
        if self.org is None or not self.org.subordinates_of(agent.id):
            return False
        mgr = self.org.manager_of(agent.id)
        return mgr is None or mgr not in self.agents

    def _last_founder_brief_at(self, agent: Agent) -> datetime | None:
        """When the last real founder brief was SENT — resolved from the sent
        record (an email to a founder address whose subject starts 'Founder
        Brief'), cached in ``founder_briefs.json``. Planning to brief is not
        briefing; only the sent artifact counts."""
        from datetime import UTC, datetime

        state_path = agent.directory / "founder_briefs.json"
        last: datetime | None = None
        try:
            if state_path.exists():
                s = json.loads(state_path.read_text(encoding="utf-8")).get("last_brief_at")
                if s:
                    last = datetime.fromisoformat(s)
        except (ValueError, OSError):
            last = None
        founders = self._founder_addresses()
        sent = agent.directory / "outbox" / "email" / "sent"
        if founders and sent.is_dir():
            for p in sent.glob("*.json"):
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    continue
                subject = str(d.get("subject") or "")
                if not subject.lower().startswith("founder brief"):
                    continue
                recips = " ".join(str(d.get(k) or "") for k in ("to", "cc")).lower()
                if not any(a in recips for a in founders):
                    continue
                try:
                    when = datetime.fromisoformat(str(d.get("queued_at") or d.get("sent_at") or ""))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=UTC)
                except (ValueError, TypeError):
                    try:
                        when = datetime.fromtimestamp(p.stat().st_mtime, tz=UTC)
                    except OSError:
                        continue
                if last is None or when > last:
                    last = when
        if last is not None:
            try:
                state_path.write_text(
                    json.dumps({"last_brief_at": last.isoformat()}), encoding="utf-8"
                )
            except OSError:
                pass
        return last

    def _founder_brief_context(self, agent: Agent) -> str:
        """The consultation ritual for the org head — periodically pull the
        strategy/roadmap material their leadership has produced and put it in
        front of the founder FOR FEEDBACK, while direction can still be steered.

        Fixes the gap the sailcoach roadmap exposed: the CTO/CPO's roadmap
        thinking never consolidated into an artifact, never reached the CEO,
        and the CEO never thought to offer the founder a look — every channel
        upward was reactive (replies, status, asks). Nothing in the machinery
        modelled the OWNER as a stakeholder whose feedback should be sought on
        direction. This block is the counterweight to the delivery-stewardship
        one: stewardship stopped upward *status theatre*; this mandates upward
        *consultation* — sharing substance and inviting steer, which is a
        different act entirely. Resolves only when a 'Founder Brief' email is
        actually sent to a founder address."""
        if not self._is_org_head(agent):
            return ""
        if not self._founder_addresses():
            return ""  # no founder contact configured — nowhere to send it
        from datetime import UTC, datetime

        last = self._last_founder_brief_at(agent)
        now = datetime.now(UTC)
        if last is not None:
            days = (now - last).total_seconds() / 86400.0
            if days < self._FOUNDER_BRIEF_CADENCE_DAYS:
                return ""
            opener = f"Your last founder brief was {days:.0f} days ago."
        else:
            opener = "You have never sent the founder a brief."
        return "\n".join(
            [
                "## 🧭 Founder brief due — consult the owner on direction",
                "",
                f"{opener} The founder owns this company; the significant work "
                "products shaping where it goes over the coming months — product "
                "roadmaps, feature strategy, architecture positions — belong in "
                "front of them **for feedback while direction can still be "
                "steered**, not discovered after the fact. This is "
                "CONSULTATION, not a status report: you are sharing substance "
                "and inviting steer, not performing busyness.",
                "",
                "1. **PULL** — ask your leadership team what roadmap/strategy "
                "material they have produced or are carrying in their heads. If "
                "it exists only as fragments across plans and 1-1s, have them "
                "consolidate it into one shareable artifact first.",
                "2. **PUSH** — email the founder with a subject starting "
                '"Founder Brief": include the artifacts (or where they live), '
                "name the direction decisions currently in motion, and "
                "explicitly invite feedback — e.g. \"here's the roadmap "
                "Samantha & Astrid have produced; we would appreciate your "
                'steer".',
                "",
                "This resolves ONLY when that email is actually sent — planning "
                "to brief is not briefing.",
            ]
        )

    async def _dispatch_stewardship_arousal(self, agent: Agent) -> None:
        """Feed a manager's team-delivery load into chemistry — the drive to
        steward (unblock, re-scope, re-resource) that rises as the team's
        promises slip. The downward mirror of ``_dispatch_commitment_arousal``.
        Read-only; idempotent (the plugin raises drive/alertness to a floor,
        never stacks). Non-managers and on-track teams produce no pressure and
        fire nothing."""
        try:
            load = self._team_delivery_load(agent)
            pressure = float(load.get("pressure", 0.0) or 0.0)
            if pressure <= 0.0:
                return
            await self.plugin_manager.dispatch_hook(
                agent.id,
                "stewardship",
                {
                    "pressure": pressure,
                    "at_risk": int(load.get("at_risk", 0)) + int(load.get("overdue", 0)),
                },
            )
        except Exception:
            logger.debug("stewardship arousal hook failed", exc_info=True)

    def _escalate_at_risk_commitments(self, agent: Agent) -> None:
        """Reckon each open commitment that can't land at a normal pace (U≥1)
        or is overdue — once per commitment. Also archives long-overdue
        undelivered promises as missed (self-cleaning ledger).

        NO ONE IS AUTO-MAILED. Founder, twice: a last-minute "just wanted to
        flag it" about a self-set deadline transfers the agent's planning
        failure to someone who never owned it — and "I do not need to know that
        they chose to extend their deadline" killed even the courtesy
        notification. The machine's job is to make the slip FELT and TRACKED,
        not to broadcast it:

        * the 🪞 mirror in the commitment salience block demands the owner
          decision every cycle — reschedule (tracked as an owner-reschedule,
          the scar to watch), descope, or make it with overtime;
        * the manager sees slippage through the stewardship rollup — the
          surveillance channel that actually owns the problem;
        * the ONLY reschedule that warrants contacting the counterparty is one
          where THEY set the date — a genuine renegotiation, which is the
          agent's own reasoned email guided by the mirror, never this mailer;
        * delivery (or an honest miss in the ledger) is the record.
        """
        from cortiva.core import commitments as _cm

        items = _cm.load(agent.directory)
        if not items:
            return
        before = json.dumps([c.to_dict() for c in items], sort_keys=True)
        _cm.prune(items)
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        for c in items:
            if c.status != "open" or c.escalated_at:
                continue
            u = _cm.required_utilisation(c, now)
            if u < _cm.AT_RISK_UTILISATION and not _cm.is_overdue(c, now):
                continue
            # Stamp once so this never re-fires; the salience mirror carries
            # the confrontation from here.
            c.escalated_at = now.isoformat()
            self._emit(
                "commitment.deadline_at_risk",
                agent_id=agent.id,
                what=c.what[:80],
            )
            logger.info(
                "Commitment at risk for %s (%r) — owner decision via salience, no auto-mail",
                agent.id,
                c.what[:60],
            )
        after = json.dumps([c.to_dict() for c in items], sort_keys=True)
        if after != before:
            _cm.save(agent.directory, items)

    def _standing_orders_context(self, agent: Agent) -> str:
        """The org's standing orders, rendered as the top salience block.

        Durable prohibitions issued from the top (founder/CEO) that never
        self-resolve — the counterweight to a commitments ledger that only
        forgets on delivery. See cortiva.core.standing_orders."""
        try:
            from cortiva.core import standing_orders as _so

            orders = _so.context_block(_so.load(self.agents_dir))
        except Exception:
            logger.debug("standing-orders context failed for %s", agent.id, exc_info=True)
            orders = ""
        # The mission end state travels with the orders: both are set from
        # above, neither is the agent's to resolve, and every place that must
        # carry one (plan, execute, weekly plan, reassess) must carry the other.
        mission = self._mission_context(agent)
        numbers = self._measures_context(agent)
        return "\n\n---\n\n".join(b for b in (orders, mission, numbers) if b)

    def _missions_for(self, agent: Agent) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """(missions this agent is on, what the fabric last observed)."""
        try:
            from cortiva.core import missions as _ms

            mine = _ms.for_agent(_ms.load(self.agents_dir), agent.id)
            return mine, (_ms.load_state(self.agents_dir) if mine else {})
        except Exception:
            logger.debug("mission load failed for %s", agent.id, exc_info=True)
            return [], {}

    # ------------------------------------------------------------------
    # Numbers the company is held to (see cortiva.core.measures)
    # ------------------------------------------------------------------

    def _measures_context(self, agent: Agent) -> str:
        """Every declared number as the fabric last read it."""
        try:
            from cortiva.core import measures as _me

            declared = _me.load(self.agents_dir)
            if not declared:
                return ""
            return _me.context_block(declared, _me.load_state(self.agents_dir), agent.id)
        except Exception:
            logger.debug("measures context failed for %s", agent.id, exc_info=True)
            return ""

    # GitHub is read for each person at most this often, and the same step
    # is placed again at most this often while it is still owed.
    _GITHUB_READ_EVERY_S = 600.0
    _GITHUB_PLACE_EVERY_S = 3600.0
    _GITHUB_STRUCK_EVERY_S = 24 * 3600.0

    async def _github_login_is_theirs(self, agent: Agent, token: str) -> bool:
        """False when this agent holds a GitHub token that another agent
        holds too and the login is named after the other one. GitHub then
        shows one person, and that person's work is placed once, on them.
        The CEO held the CTO's token and was shown all five of the CTO's
        steps as her own (Mini-2, 2026-11-18)."""
        from cortiva.core.grounding import agent_github_token, github_login

        sharers = [
            a
            for a in self.agents.values()
            if a.id != agent.id and agent_github_token(a.directory) == token
        ]
        if not sharers:
            return True
        logins: dict[str, str] = getattr(self, "_github_logins", {})
        self._github_logins = logins
        if token not in logins:
            logins[token] = await asyncio.to_thread(github_login, token)
        login = logins[token].lower()
        if not login:
            return False
        names = {
            str(c.get("id")): str(c.get("name") or "").split(" ")[0].lower()
            for c in self._load_directory_cards()
        }

        def _named(a: Agent) -> bool:
            first = names.get(a.id, "")
            return len(first) >= 3 and first in login

        if _named(agent):
            return True
        holder = next((a for a in sharers if _named(a)), None)
        if holder is None:
            # Named after none of them: the first by id, so it is still placed once.
            return agent.id == min([agent.id, *(a.id for a in sharers)])
        warned: set[str] = getattr(self, "_github_shared_warned", set())
        self._github_shared_warned = warned
        if agent.id not in warned:
            warned.add(agent.id)
            logger.warning(
                "Agent %s holds the GitHub token of %s (%s): what GitHub shows as waiting "
                "on that login is placed on %s only",
                agent.id,
                holder.id,
                login,
                holder.id,
            )
        return False

    # ------------------------------------------------------------------
    # What colleagues state as fact is checked, and kept against them.
    # ------------------------------------------------------------------

    _STATEMENT_MARK = "GitHub shows: "
    _STATEMENT_MAX_AGE_S = 24 * 3600.0

    def _known_repos(self) -> list[str]:
        """Repositories the system has already read pull requests from."""
        repos: list[str] = []
        for _, waiting in getattr(self, "_github_seen", {}).values():
            for w in waiting:
                if w["repo"] not in repos:
                    repos.append(str(w["repo"]))
        for repo, _ in getattr(self, "_github_covered", {}):
            if repo not in [r.lower() for r in repos]:
                repos.append(repo)
        return repos[:3]

    async def _check_what_colleagues_stated(self, agent: Agent, messages: list[Any]) -> int:
        """Check what colleagues have just told this agent about pull
        requests against GitHub, with this agent's own access. A false
        statement goes to the head of the recipient's checklist to be put to
        the person who made it, is kept against that person, and is felt by
        them. Returns how many false statements were found.

        One person told their manager a pull request was "reviewed, approved
        and merged" when it was none of the three, ticked the task, and
        nothing looked (Mini-2, 2026-11-18)."""
        from datetime import UTC, datetime

        from cortiva.core import claims as _cl
        from cortiva.core.grounding import agent_github_token

        token = agent_github_token(agent.directory)
        if not token or agent.task_queue is None:
            return 0
        heard: list[tuple[str, str, str]] = []  # (message id, sender, text)
        inbox = agent.directory / "inbox"
        now = datetime.now(UTC)
        for path in sorted(inbox.glob("*.json")) if inbox.is_dir() else []:
            try:
                mail = json.loads(path.read_text(encoding="utf-8"))
                at = datetime.fromisoformat(str(mail.get("received_at")).replace("Z", "+00:00"))
            except (OSError, ValueError):
                continue
            if (now - at).total_seconds() > self._STATEMENT_MAX_AGE_S:
                continue
            heard.append(
                (
                    str(mail.get("message_id") or path.name),
                    str(mail.get("from") or ""),
                    f"{mail.get('subject', '')}\n{mail.get('text', '')}",
                )
            )
        for m in messages or []:
            if (getattr(m, "metadata", None) or {}).get("chat"):
                heard.append((f"chat:{m.id}", str(m.sender), str(m.content)))
        for mid, sender, text in heard:
            said = _cl.extract(text)[:4]
            by = self._chat_resolve(re.sub(r"^.*<|>.*$", "", sender))
            if not said or by is None or by == agent.id:
                continue
            if not _cl.unseen(self.agents_dir, f"{agent.id}:{mid}"):
                continue
            for repo, number, kind in said:
                # A pattern proposes; a model reading the whole message must agree.
                if not await self._statement_was_made(agent, text, number, kind):
                    continue
                pull = await self._read_pull_for(repo, number, token)
                if pull is None or not _cl.knowable(kind, pull):
                    continue  # it could not be read, or cannot yet be said: not false
                ok = _cl.holds(kind, pull)
                # Found false, it waits for a second look before it counts.
                _cl.record(
                    self.agents_dir,
                    by=by,
                    to=agent.id,
                    ref=f"{pull['repo']}#{number}",
                    kind=kind,
                    true=ok,
                    shown=_cl.shows(pull),
                    pending=not ok,
                    words=text,
                )
        return await self._second_look_at_statements(agent, token)

    _STATEMENT_SECOND_LOOK_S = 180.0
    _STATEMENT_GIVE_UP_S = 3600.0
    _STATEMENT_CORRECT_WITHIN_S = 6 * 3600.0

    async def _statement_was_made(self, agent: Agent, text: str, number: int, kind: str) -> bool:
        """Whether a model, reading the whole message, agrees the writer
        stated this as fact. The job's small model answers when one is
        configured (``statement`` in the signals file), otherwise the
        agent's own. No answer is no statement.

        Patterns alone read a request to approve, with a command carrying
        the word, as a claim that it was approved; the recipient put it to
        the sender, who had said no such thing (Mini-2, 2026-11-18)."""
        from cortiva.core import claims as _cl
        from cortiva.core import signals as _sg

        prompt = _cl.judge_prompt(text, number, kind)
        answer = ""
        try:
            entry = _sg.model_for(self.agents_dir, "statement")
            if entry is not None:
                answer, _ = await asyncio.to_thread(
                    _sg.ask, entry, _cl.JUDGE_SYSTEM, prompt, max_tokens=6
                )
            else:
                self._meter_model_call(agent, "statement")
                response = await self.consciousness.think(
                    agent_id=agent.id,
                    context=_cl.JUDGE_SYSTEM,
                    prompt=prompt,
                    priority=Priority.HIGH,
                    max_tokens=1024,
                    metadata={"call_type": "statement", "quick": True},
                )
                answer = str(response.content or "")
        except Exception:
            logger.debug("statement judge failed for %s", agent.id, exc_info=True)
            return False
        return answer.strip().upper().startswith("STATED")

    async def _read_pull_for(self, repo: str, number: int, token: str) -> dict[str, Any] | None:
        from cortiva.core import ledger as _lg

        for candidate in [repo] if repo else self._known_repos():
            try:
                return await asyncio.to_thread(_lg.read_pull, candidate, number, token)
            except Exception:
                continue
        return None

    async def _second_look_at_statements(self, agent: Agent, token: str) -> int:
        """Look again at each statement to this agent that a first look found
        false. Still false three minutes on, it is put to the person who made
        it, felt by them and counted. True on the second look, it counts as
        true. A statement about checks already counted false is corrected
        when the same head is later seen passing. Returns how many were
        confirmed false.

        The first version accused on one look: a person who said the checks
        were passing was called out seven seconds before the last one
        finished (Mini-2, 2026-11-18)."""
        from datetime import UTC, datetime

        from cortiva.core import claims as _cl

        now = datetime.now(UTC)
        names = self._allhands_names()
        false: dict[tuple[str, str], tuple[list[str], str]] = {}
        for c in _cl.records(self.agents_dir):
            if c.get("to") != agent.id or c.get("true") or not c.get("id"):
                continue
            try:
                age = (now - datetime.fromisoformat(str(c.get("at")))).total_seconds()
            except ValueError:
                continue
            kind, ref = str(c.get("kind")), str(c.get("ref"))
            repo, _, number = ref.rpartition("#")
            if not c.get("words"):
                # Kept before the words were: it rests on a pattern alone,
                # and a mark the system cannot show the words for is not kept.
                _cl.settle(self.agents_dir, c["id"], drop=True)
                self._withdraw_statement_item(agent, ref, str(c.get("by")), names)
                logger.info(
                    "Statement mark against %s about %s dropped: no words kept", c.get("by"), ref
                )
                continue
            if c.get("pending"):
                if age < self._STATEMENT_SECOND_LOOK_S:
                    continue
                pull = await self._read_pull_for(repo, int(number), token)
                if pull is None or not _cl.knowable(kind, pull):
                    if age > self._STATEMENT_GIVE_UP_S:
                        _cl.settle(self.agents_dir, c["id"], drop=True)
                    continue
                if _cl.holds(kind, pull):
                    _cl.settle(self.agents_dir, c["id"], pending=False, true=True)
                    continue
                shown = _cl.shows(pull)
                _cl.settle(self.agents_dir, c["id"], pending=False, shown=shown)
                false.setdefault((str(c.get("by")), ref), ([], shown))[0].append(_cl.SAID[kind])
            elif (
                kind == "green"
                and not c.get("looked_again")
                and age < self._STATEMENT_CORRECT_WITHIN_S
            ):
                pull = await self._read_pull_for(repo, int(number), token)
                if pull is None or not _cl.knowable(kind, pull):
                    continue
                same_head = str(pull.get("pushed") or "") <= str(c.get("at"))
                if same_head and _cl.holds(kind, pull):
                    _cl.settle(self.agents_dir, c["id"], true=True, looked_again=True)
                    self._withdraw_statement_item(agent, ref, str(c.get("by")), names)
                    logger.info(
                        "Statement by %s to %s about %s holds on a second look: corrected",
                        c.get("by"),
                        agent.id,
                        ref,
                    )
                else:
                    _cl.settle(self.agents_dir, c["id"], looked_again=True)
        for (by, ref), (kinds, shown) in false.items():
            who = names.get(by, by).split(" (")[0]
            stated = " and ".join([", ".join(kinds[:-1]), kinds[-1]] if kinds[1:] else kinds)
            item = (
                f"{who} told you {ref} is {stated}. {self._STATEMENT_MARK}{shown}. Tell "
                f"{who} what GitHub shows, and ask for it to be done or the statement "
                "withdrawn"
            )
            placed = self._plan_with_arrivals(
                agent, "NOW: " + item, limit=1, why="Statement checked"
            )
            if placed is not None:
                agent.update_plan(placed)
                self._write_plan(agent)
            logger.warning(
                "Statement by %s to %s is false on two looks: %s said to be %s; GitHub shows %s",
                by,
                agent.id,
                ref,
                stated,
                shown,
            )
            self._emit("statement.false", agent_id=by, to=agent.id, ref=ref)
            manager = getattr(self, "plugin_manager", None)
            if manager is not None:
                # Being found out is felt by the person who said it.
                await manager.dispatch_hook(
                    by,
                    "feedback",
                    {
                        "valence": -1.0,
                        "authority_weight": 1.0,
                        "severity": 0.8,
                        "entity_id": agent.id,
                    },
                )
        return len(false)

    def _withdraw_statement_item(
        self, agent: Agent, ref: str, by: str, names: dict[str, str]
    ) -> None:
        """Take back a call-out the system got wrong, saying so. Not yet
        raised, the item is struck. Already raised with the person, the
        recipient is given the retraction to make."""
        if agent.task_queue is None:
            return
        raised = False
        changed = False
        for t in agent.task_queue.tasks:
            text = t.description or ""
            if self._STATEMENT_MARK not in text or ref.lower() not in text.lower():
                continue
            if self._already_struck(t) or "system was wrong" in text:
                continue
            if t.status == "pending":
                t.status = "skipped"
                t.description = (
                    f"{text} *(struck: the system was wrong to raise this; nothing to put to them)*"
                )
                changed = True
            elif t.status == "done":
                raised = True
        if changed:
            self._write_plan(agent)
        if raised:
            who = names.get(by, by).split(" (")[0]
            item = (
                f"The system was wrong about {ref}: {who} did not make the false statement "
                f"you were asked to raise. Tell {who} that it is withdrawn"
            )
            placed = self._plan_with_arrivals(
                agent, "NOW: " + item, limit=1, why="Statement withdrawn"
            )
            if placed is not None:
                agent.update_plan(placed)
                self._write_plan(agent)

    def _statements_context(self, agent: Agent) -> str:
        """Each person's record of checked statements over the last week,
        shown to everyone, the person themselves included."""
        try:
            from cortiva.core import claims as _cl

            rows = _cl.standing(self.agents_dir)
        except Exception:
            return ""
        rows = {k: v for k, v in rows.items() if v["false"]}
        if not rows:
            return ""
        names = self._allhands_names()
        lines = [
            "## Statements the system checked against GitHub, last 7 days",
            "",
            "What a colleague tells you about a pull request is read back from "
            "GitHub with your own access. This is each person's record, and "
            "everyone is shown it.",
            "",
        ]
        for who, row in sorted(rows.items(), key=lambda kv: -kv[1]["false"]):
            latest = row["latest"] or {}
            told = names.get(str(latest.get("to")), str(latest.get("to"))).split(" (")[0]
            was = _cl.SAID.get(str(latest.get("kind")), str(latest.get("kind")))
            detail = (
                f"{row['false']} of {row['checked']} checked statements were false. Latest: "
                f"told {told} that {latest.get('ref')} was {was}; GitHub showed "
                f"{latest.get('shown')}."
            )
            if who == agent.id:
                lines.append(
                    f"- **You**: {detail} Colleagues see this line and rely on you less "
                    "for it. Before you state that something is reviewed, approved, "
                    "merged or passing, look at GitHub and say what it shows."
                )
            else:
                lines.append(
                    f"- {names.get(who, who)}: {detail} Look for yourself before you "
                    "act on or pass on what they tell you."
                )
        return "\n".join(lines)

    # A step owed this long goes to the head of the checklist.
    _GITHUB_HEAD_AFTER_S = 3 * 3600.0

    # The steps that land work already finished: a look a colleague's work
    # waits on, and the landing of one's own once it is approved and green.
    # Approved by both who had to approve it, the home page the setter had
    # asked for stood ready to land behind fifteen other things on its
    # author's list (Mini-2, 9 Dec 2026).
    _GITHUB_FINISHING = ("review", "review_again", "merge")

    def _longest_owed_review(self, agent: Agent) -> Task | None:
        """The review GitHub shows this agent owes that has waited longest,
        or the landing of their own approved change, when it is on their
        list and not yet taken up. It is their next thing, wherever it
        stands on the list: finished work waits on it.

        Moved to the head of the list, a review was passed again by each
        urgent thing that arrived after it. The home page the setter had
        asked for waited eighty minutes third from the top of the list of
        the one member whose approval every merge needs, while four newer
        items were taken before it (Mini-2, 9 Dec 2026). Read from what was
        last seen on GitHub; nothing is fetched here."""
        seen = (getattr(self, "_github_seen", None) or {}).get(agent.id)
        if not seen or agent.task_queue is None:
            return None
        owed = {
            _task_key(str(w.get("item") or "")): str(w.get("since") or "")
            for w in seen[1]
            if w.get("kind") in self._GITHUB_FINISHING
        }
        mine = [
            t
            for t in agent.task_queue.tasks
            if t.status == "pending" and not t.subtasks and _task_key(t.description) in owed
        ]
        if not mine:
            return None
        return min(mine, key=lambda t: owed[_task_key(t.description)] or "9")

    _GITHUB_REOPENED_FILE = ".github_reopened.json"

    def _github_reopened_kept(self) -> dict[str, dict[str, dict[str, Any]]]:
        """For each step opened again after being ticked: the state GitHub
        showed, how many times running it was opened with that state
        unchanged, and until when it is left. Kept across a restart, so a
        restart does not open again everything still owed."""
        kept: dict[str, dict[str, dict[str, Any]]] | None = getattr(self, "_github_reopened", None)
        if kept is not None:
            return kept
        try:
            path = self.agents_dir / self._GITHUB_REOPENED_FILE
            data = json.loads(path.read_text(encoding="utf-8"))
            kept = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            kept = {}
        self._github_reopened = kept
        placed: dict[str, dict[str, float]] = getattr(self, "_github_placed", {})
        self._github_placed = placed
        now = time.time()
        for aid, rows in kept.items():
            for key, row in (rows if isinstance(rows, dict) else {}).items():
                until = float((row or {}).get("until") or 0.0)
                if until > now:
                    placed.setdefault(aid, {}).setdefault(key, until)
        return kept

    def _reopen_after(self, agent: Agent, w: dict[str, Any]) -> tuple[float, int]:
        """(how long before a step ticked and still owed may be opened again,
        how many times running it has now been opened with nothing changed
        on GitHub). An hour the first time, as before, and twice as long each
        time after, up to a day; a push or a new review starts it again.

        Opened again every hour whatever had changed, one pull request whose
        failing check only a product manager could clear was given back to
        its author 56 times in five days, another to its reviewer 31 times:
        333 times in all, one work session in six (Mini-2, 8 to 12 Dec
        2026)."""
        kept = self._github_reopened_kept()
        rows = kept.setdefault(agent.id, {})
        was = rows.get(w["key"]) or {}
        stamp = str(w.get("since") or "")
        same_state = bool(stamp) and str(was.get("since") or "") == stamp
        times = int(was.get("times") or 0) + 1 if same_state else 1
        wait = min(self._GITHUB_PLACE_EVERY_S * 2 ** (times - 1), self._GITHUB_STRUCK_EVERY_S)
        now = time.time()
        rows[w["key"]] = {"since": stamp, "times": times, "until": now + wait}
        for key in [k for k, r in rows.items() if float(r.get("until") or 0.0) < now - 7 * 86400]:
            rows.pop(key, None)
        try:
            path = self.agents_dir / self._GITHUB_REOPENED_FILE
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(kept, indent=1), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            logger.debug("could not keep what was reopened", exc_info=True)
        return wait, times

    async def _place_what_github_waits_for(self, agent: Agent, *, leading: bool = True) -> bool:
        """Place the one step GitHub shows this person owes on an open pull
        request: a review, a second look after the author pushed, failing
        checks or requested changes on their own, a merge. True when an item
        was placed or opened again.

        The state is read, not asked for. Mail announced each of these once;
        the items were ticked or struck and five people then idled for four
        and a half hours beside three pull requests that each waited on one
        of them (Mini-2, 2026-11-18)."""
        if agent.task_queue is None:
            return False
        from cortiva.core import ledger as _lg

        waiting = await self._github_waiting(agent)
        if waiting is None:
            return leading and await self._place_the_oldest_wait_in_the_team(agent)
        self._github_reopened_kept()
        placed_at: dict[str, dict[str, float]] = getattr(self, "_github_placed", {})
        self._github_placed = placed_at
        now = time.time()
        mine = placed_at.setdefault(agent.id, {})
        for w in waiting:
            if now < mine.get(w["key"], 0.0):
                continue
            key = _task_key(w["item"])
            same = [t for t in agent.task_queue.tasks if _task_key(t.description) == key]
            hours = _lg.hours_since(str(w.get("since") or "")) or 0.0
            # A colleague's finished work that waits on this person's look
            # comes before their own next thing, and so does a step owed
            # for hours. The one member whose approval every merge needs
            # had five reviews at the foot of her list for two and a half
            # hours, behind errands that arrived later, among them the home
            # page and the week's article the setter had asked for (Mini-2,
            # 9 Dec 2026).
            first = (
                w.get("kind") in self._GITHUB_FINISHING
                or hours * 3600.0 >= self._GITHUB_HEAD_AFTER_S
            )
            listed = [t for t in same if t.status in ("pending", "in_progress", "acknowledged")]
            if listed:
                at_foot = all(t.status == "pending" and t.priority < 2 for t in listed)
                if first and at_foot and now >= mine.get("head:" + w["key"], 0.0):
                    raised = self._plan_with_arrivals(
                        agent, f"NOW: {w['item']}", limit=1, why="GitHub waits"
                    )
                    if raised is not None:
                        mine["head:" + w["key"]] = now + self._GITHUB_STRUCK_EVERY_S
                        agent.update_plan(raised)
                        self._write_plan(agent)
                        self._last_plan_ts[agent.id] = time.time()
                        logger.info(
                            "GitHub waits on %s: %s was at the foot of the list, moved to the head",
                            agent.id,
                            w["key"],
                        )
                        return True
                continue
            mine[w["key"]] = now + self._GITHUB_PLACE_EVERY_S
            if same:
                # Ticked, and GitHub still shows it owed: opened again, and
                # less often each time nothing there has changed since.
                wait, times = self._reopen_after(agent, w)
                mine[w["key"]] = now + wait
                same[0].status = "pending"
                logger.info(
                    "GitHub waits on %s: %s ticked and still owed, reopened%s",
                    agent.id,
                    w["key"],
                    ""
                    if times < 2
                    else f" (time {times} with nothing changed there; "
                    f"next in {wait / 3600.0:.0f} h)",
                )
                self._tell_watcher(
                    agent,
                    "back",
                    task_key=key,
                    why="it was ticked done and GitHub still shows it owed",
                )
            else:
                verb = "NOW" if first else "ADD"
                placed = self._plan_with_arrivals(
                    agent, f"{verb}: {w['item']}", limit=1, why="GitHub waits"
                )
                if placed is None:
                    continue
                agent.update_plan(placed)
            self._strike_under_standing_orders(agent)
            if not any(
                t.status == "pending" and _task_key(t.description) == key
                for t in agent.task_queue.tasks
            ):
                # A standing order covers it: it stays struck, and the next one is taken.
                self._write_plan(agent)
                mine[w["key"]] = now + self._GITHUB_STRUCK_EVERY_S
                continue
            self._write_plan(agent)
            self._last_plan_ts[agent.id] = time.time()
            logger.info("GitHub waits on %s: %s placed as work", agent.id, w["key"])
            return True
        return leading and await self._place_the_oldest_wait_in_the_team(agent)

    async def _github_waiting(self, agent: Agent) -> list[dict[str, Any]] | None:
        """What GitHub shows as waiting on this agent, read at most every ten
        minutes. ``None`` when it cannot be known or the login is another's."""
        from cortiva.core import ledger as _lg
        from cortiva.core.grounding import agent_github_token

        token = agent_github_token(agent.directory)
        if not token or not await self._github_login_is_theirs(agent, token):
            return None
        seen: dict[str, tuple[float, list[dict[str, Any]]]] = getattr(self, "_github_seen", {})
        self._github_seen = seen
        now = time.time()
        hit = seen.get(agent.id)
        if hit and now - hit[0] < self._GITHUB_READ_EVERY_S:
            return hit[1]
        try:
            waiting = await asyncio.to_thread(_lg.waiting_on, token)
        except Exception:
            logger.debug("GitHub read failed for %s", agent.id, exc_info=True)
            return None
        if waiting is None:
            return None
        waiting = self._without_what_standing_orders_cover(waiting)
        seen[agent.id] = (now, waiting)
        return waiting

    def _without_what_standing_orders_cover(
        self, waiting: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Drop the steps on pull requests a standing order covers, and keep
        their titles so a task that names one by number alone is struck too.
        Shown a nine-hour wait on a pull request the founder had ordered
        stopped, the head of the team told its reviewer to approve it at
        once (Mini-2, 2026-11-18)."""
        try:
            from cortiva.core import standing_orders as _so

            orders = _so.load(self.agents_dir)
        except Exception:
            orders = []
        covered: dict[tuple[str, int], str] = getattr(self, "_github_covered", {})
        self._github_covered = covered
        kept: list[dict[str, Any]] = []
        for w in waiting:
            text = f"{w.get('item', '')} {w.get('title', '')}"
            if orders and _so.matching_order(orders, text) is not None:
                covered[(str(w["repo"]).lower(), int(w["number"]))] = str(w.get("title") or "")
            else:
                kept.append(w)
        return kept

    def _covered_titles_named(self, text: str) -> str:
        """The titles of pull requests under a standing order that this task
        names by number."""
        covered: dict[tuple[str, int], str] = getattr(self, "_github_covered", {})
        if not covered or self._STATEMENT_MARK in (text or ""):
            return ""
        out: list[str] = []
        for m in self._TASK_REF_RE.finditer(text or ""):
            repo = str(m.group("repo") or "").lower()
            for (r, n), title in covered.items():
                if n == int(m.group("num")) and (not repo or r == repo):
                    out.append(title)
        return " ".join(out)

    async def _team_waits(self, ids: list[str]) -> list[tuple[float, str, dict[str, Any]]]:
        """Every step GitHub shows as owed by these people, longest wait
        first, as (hours, agent id, step)."""
        from cortiva.core import ledger as _lg

        out: list[tuple[float, str, dict[str, Any]]] = []
        for rid in ids:
            try:
                other = self.get_agent(rid)
            except Exception:
                continue
            for w in await self._github_waiting(other) or []:
                hours = _lg.hours_since(str(w.get("since") or ""))
                if hours is not None:
                    out.append((hours, rid, w))
        out.sort(key=lambda x: -x[0])
        return out

    async def _team_waits_context(self, ids: list[str], names: dict[str, str]) -> str:
        """Who owes which step on which pull request and for how long, as
        GitHub shows it. The head of an organisation reads this before
        anything anyone tells her."""
        waits = await self._team_waits(ids)
        if not waits:
            return ""
        lines = [
            "## What is waiting on whom, read from GitHub by the system just now",
            "",
            "Each line is one step one person owes. Work stands still until that "
            "person takes it. Longest wait first.",
            "",
        ]
        for hours, rid, w in waits[:8]:
            lines.append(f"- {names.get(rid, rid)} {w['what']}: waiting {hours:.1f} hours")
        return "\n".join(lines)

    # A step a report has owed this long is the manager's to ask about, and
    # the same one is asked about again at most this often.
    _GITHUB_CHASE_AFTER_S = 3 * 3600.0
    _GITHUB_CHASE_EVERY_S = 4 * 3600.0

    async def _place_the_oldest_wait_in_the_team(self, agent: Agent) -> bool:
        """For someone who leads others: the step a report has owed longest,
        once it has waited three hours, is placed on the leader's checklist
        as something to ask about and settle. The head of the team spent a
        day reviewing mail from one report while that report's pull request
        sat on two failing checks for six hours (Mini-2, 2026-11-18)."""
        if agent.task_queue is None:
            return False
        reports = self._active_reports(agent)
        if not reports:
            return False
        placed_at: dict[str, dict[str, float]] = getattr(self, "_github_placed", {})
        self._github_placed = placed_at
        mine = placed_at.setdefault(agent.id, {})
        now = time.time()
        names = self._allhands_names()
        for hours, rid, w in await self._team_waits(reports):
            if hours * 3600.0 < self._GITHUB_CHASE_AFTER_S:
                break
            if self.resource_guard.stopped(rid) is not None:
                continue
            key = f"ask:{rid}:{w['key']}"
            if now < mine.get(key, 0.0):
                continue
            who = names.get(rid, rid).split(" (")[0]
            item = (
                f"{who} {w['what']} and it has waited {hours:.0f} hours: ask {who} what is "
                "in the way, and settle with them today how it gets done"
            )
            mine[key] = now + self._GITHUB_CHASE_EVERY_S
            placed = self._plan_with_arrivals(agent, "ADD: " + item, limit=1, why="Team waits")
            if placed is None:
                continue
            agent.update_plan(placed)
            self._write_plan(agent)
            self._last_plan_ts[agent.id] = time.time()
            logger.info("Team waits: %s is given %s's %s to ask about", agent.id, rid, w["key"])
            return True
        return False

    # Placed again while no number stands: an item ticked with nothing
    # declared is not the end of it.
    _MEASURE_ASK_EVERY_S = 2 * 3600.0
    _NUMBER_ITEM = (
        "Declare the number my work is judged by, then what drives it, level by level, "
        "each with `cortiva measure declare` (one with no source yet is declared without "
        "one, so the gap is on the record)"
    )

    def _owes_a_number(self, agent: Agent) -> bool:
        """True when this agent leads others, holds no number the system can
        read, and has not been given it as work in the last two hours. The ask is the
        system's step: offered as an instruction, a tool goes unused."""
        try:
            from cortiva.core import measures as _me

            if not any(
                str(c.get("reports_to") or "") == agent.id for c in self._load_directory_cards()
            ):
                return False
            if any(str(m.get("owner")) == agent.id for m in _me.load(self.agents_dir)):
                return False
            asked = (_me.load_state(self.agents_dir).get("_placed") or {}).get(agent.id)
            return not asked or time.time() - float(asked) > self._MEASURE_ASK_EVERY_S
        except Exception:
            logger.debug("number check failed for %s", agent.id, exc_info=True)
            return False

    _REGISTER_LOOK_EVERY_S = 86400.0

    def _place_conditions_that_wait_on_one_person(self, agent: Agent) -> bool:
        """Place, for the owner of a mission's register, the decision on each
        condition that waits on one person's confirmation: once a day while
        any does. A register read "the founder has signed in" for six and a
        half days; its owner could have made it the team's to prove and was
        never shown that the choice was theirs (Mini-2, 2026-11-19)."""
        from cortiva.core import missions as _ms

        if agent.task_queue is None:
            return False
        mine, state = self._missions_for(agent)
        placed_at: dict[str, float] = self.__dict__.setdefault("_register_look_at", {})
        for m in mine:
            mid = str(m["mission_id"])
            entry = state.get(mid) or {}
            if entry.get("complete") or not self._owns_mission_register(agent, m):
                continue
            waiting = _ms._owner_unmet(m, entry) if entry else []
            if not waiting:
                continue
            if time.time() - placed_at.get(mid, 0.0) < self._REGISTER_LOOK_EVERY_S:
                continue
            ids = ", ".join(f"`{c}`" for c in waiting)
            item = (
                f"The register of the mission '{m['title']}' is yours. Its condition(s) {ids} "
                "wait on one person's confirmation, and while they do the system tells the "
                "team nothing there is theirs to do. For each, decide whether a member of the "
                "team could do it and show it as well as that person could; if so run "
                '`cortiva mission amend --condition <id> --prove-by team --describe "<the '
                'condition, as the team will prove it>"` (`cortiva mission list` shows them)'
            )
            key = _task_key(item)
            same = [t for t in agent.task_queue.tasks if _task_key(t.description) == key]
            if any(t.status in ("pending", "in_progress", "acknowledged") for t in same):
                continue
            if same:
                same[0].status = "pending"
            else:
                placed = self._plan_with_arrivals(
                    agent, "ADD: " + item, limit=1, why="Register owned"
                )
                if placed is None:
                    continue
                agent.update_plan(placed)
            placed_at[mid] = time.time()
            self._write_plan(agent)
            self._last_plan_ts[agent.id] = time.time()
            logger.info(
                "Mission %s: %s owns the register and is given %d waiting condition(s) to decide",
                mid,
                agent.id,
                len(waiting),
            )
            return True
        return False

    def _place_a_source_that_reads_nothing(self, agent: Agent) -> bool:
        """Place, for a number's owner, the work of making its declared
        source return a value: again every two hours while it reads nothing,
        and opened again if ticked. Two numbers were declared with addresses
        that answered and returned no value, and the owner's checklist held
        nothing about it (Mini-2, 2026-11-18)."""
        from cortiva.core import measures as _me

        if agent.task_queue is None:
            return False
        try:
            state = _me.load_state(self.agents_dir)
            declared = _me.load(self.agents_dir)
        except Exception:
            return False
        asked = state.setdefault("_source_placed", {})
        now = time.time()
        for m in declared:
            url = str((m.get("source") or {}).get("url") or "")
            mid = str(m.get("id") or "")
            read = state.get(mid) or {}
            if str(m.get("owner")) != agent.id or not url or read.get("value") is not None:
                continue
            if now - float(asked.get(mid) or 0.0) < self._MEASURE_ASK_EVERY_S:
                continue
            item = (
                f"The number {m.get('name') or mid} is yours and the system reads no value "
                f"from its source ({read.get('note') or 'nothing read'}; {url}): make the "
                "source return a number, then confirm it with `cortiva measure list`"
            )
            key = _task_key(item)
            same = [t for t in agent.task_queue.tasks if _task_key(t.description) == key]
            if any(t.status in ("pending", "in_progress", "acknowledged") for t in same):
                continue
            if same:
                same[0].status = "pending"
            else:
                placed = self._plan_with_arrivals(
                    agent, "ADD: " + item, limit=1, why="Source reads nothing"
                )
                if placed is None:
                    continue
                agent.update_plan(placed)
            asked[mid] = now
            _me._write_json(self.agents_dir / _me.STATE_FILE, state)
            self._write_plan(agent)
            self._last_plan_ts[agent.id] = time.time()
            logger.info("Numbers: %s is given the source of '%s' as work", agent.id, mid)
            return True
        return False

    def _number_was_asked(self, agent: Agent) -> None:
        from cortiva.core import measures as _me

        state = _me.load_state(self.agents_dir)
        state.setdefault("_placed", {})[agent.id] = time.time()
        _me._write_json(self.agents_dir / _me.STATE_FILE, state)

    # ------------------------------------------------------------------
    # The all-hands: one person's position, heard, thought about and
    # answered by everyone working, each from their own memory and role.
    # ------------------------------------------------------------------

    _ALLHANDS_MAX_TOKENS = 8192

    def _shadow_signal(
        self, job: str, agent: Agent, context: str, prompt: str, answer: str, seconds: float
    ) -> None:
        """Put a question just answered by the large model to the job's small
        model as well, off the heartbeat, and record both. Nothing acts on
        the small model's answer."""
        try:
            from cortiva.core import signals as _sg

            if _sg.model_for(self.agents_dir, job) is None:
                return
            system = (
                "You are an autonomous agent in an organisation. Your identity, "
                "responsibilities and current state are in the context below. Act as "
                "this agent.\n\n" + context
            )
            task = asyncio.create_task(
                asyncio.to_thread(
                    _sg.shadow, self.agents_dir, job, agent.id, system, prompt, answer, seconds
                )
            )
            self._shadow_tasks = [t for t in getattr(self, "_shadow_tasks", []) if not t.done()]
            self._shadow_tasks.append(task)
        except Exception:
            logger.debug("shadow signal failed for %s", agent.id, exc_info=True)

    def _allhands_people(self) -> tuple[str, list[str]]:
        """Of those working, the one at the head of the organisation, and
        everyone else. Empty when fewer than two are working."""
        inactive = self._inactive_agent_ids()
        working = sorted(a for a in self.agents if a not in inactive)
        if len(working) < 2:
            return "", []
        above = {
            str(c.get("id")): str(c.get("reports_to") or "") for c in self._load_directory_cards()
        }

        def depth(aid: str) -> int:
            n, cur, seen = 0, above.get(aid, ""), {aid}
            while cur and cur not in seen and n < 20:
                seen.add(cur)
                n, cur = n + 1, above.get(cur, "")
            return n

        head = min(working, key=lambda a: (depth(a), a))
        return head, [a for a in working if a != head]

    def _allhands_names(self) -> dict[str, str]:
        names: dict[str, str] = {}
        for c in self._load_directory_cards():
            role = str(c.get("role") or "")
            name = str(c.get("name") or c.get("id") or "")
            names[str(c.get("id"))] = f"{name} ({role})" if role else name
        return names

    def _allhands_number(self, agent: Agent, head: str, names: dict[str, str]) -> str:
        """The number this agent is held to, stated by the system: the
        highest one it owns, what the system reads for it, and whether it
        feeds a number of the convener's. Left to pick from the whole tree,
        the convener opened on a colleague's lowest driver (Mini-2,
        2026-11-18)."""
        from cortiva.core import measures as _me

        declared = _me.load(self.agents_dir)
        if not declared:
            return ""
        by_id = {str(m["id"]): m for m in declared}
        owned = [(d, m) for d, m in _me.tree(declared) if str(m.get("owner")) == agent.id]
        if not owned:
            return "## The number you are held to\nYou have declared none."
        top = min(owned, key=lambda dm: dm[0])[1]
        entry = _me.load_state(self.agents_dir).get(str(top["id"]))
        entry = entry if isinstance(entry, dict) else {}
        value = entry.get("value")
        reads = (
            f"the system reads {_me._fmt(float(value))}"
            if value is not None
            else f"the system reads nothing ({entry.get('note') or 'not read yet'})"
        )
        lines = [
            "## The number you are held to",
            f"**{top.get('name')}**: {top.get('what') or 'no description'}. Today {reads}.",
        ]
        root, seen = top, {str(top["id"])}
        while str(root.get("drives") or "") in by_id and str(root.get("drives")) not in seen:
            root = by_id[str(root["drives"])]
            seen.add(str(root["id"]))
        if agent.id != head:
            who = names.get(head) or head
            if str(root.get("owner")) == head:
                lines.append(f"It feeds **{root.get('name')}**, which {who} is held to.")
            else:
                lines.append(f"As declared, it feeds no number that {who} is held to.")
        return "\n".join(lines)

    async def _allhands_context(
        self, agent: Agent, record: dict[str, Any], names: dict[str, str], *, convening: bool
    ) -> str:
        """What this agent brings into the room: its role, who it is, how it
        feels, what it remembers that bears on what was just said, what it
        holds to be true, what it has promised, and everything said so far."""
        from cortiva.core import allhands as _ah

        parts: list[str] = []
        identity = agent.read_all_identity()
        for key, title, cap in (
            ("responsibilities", "Your role", 1500),
            ("soul", "Who you are", 1200),
        ):
            text = str(identity.get(key, "")).strip()
            if text:
                parts.append(f"## {title}\n{text[:cap]}")
        try:
            number = self._allhands_number(agent, str(record.get("convener") or ""), names)
            if number:
                parts.append(number)
        except Exception:
            logger.debug("all-hands: no number for %s", agent.id, exc_info=True)
        try:
            parts.append("## How you feel\n" + self._render_mood(self._read_emotion(agent)))
        except Exception:
            logger.debug("all-hands: no mood for %s", agent.id, exc_info=True)
        try:
            inner = self.plugin_manager.collect_context(agent.id)
            if inner:
                parts.append(str(inner)[:3000])
        except Exception:
            logger.debug("all-hands: no inner state for %s", agent.id, exc_info=True)
        turns = record.get("turns") or []
        self._allhands_recalled = 0
        heard = " ".join(
            str(x) for x in ((turns[-1].get("said") if turns else ""), record.get("opening")) if x
        )
        try:
            found = await self.memory.search(
                agent.id, heard[:600] or "where we stand, our numbers, our mission", limit=40
            )
            rows = [self._memory_row(r) for r in found]
            # What was said in this room is above already; recall is for
            # what the agent knew before it walked in. Asked for six, the
            # search came back with six records of earlier meetings and
            # everyone spoke from nothing (Mini-2, 2026-11-18, the fourth).
            rows = [r for r in rows if "allhands" not in r["tags"]][:6]
            self._allhands_recalled = len(rows)
            if rows:
                parts.append(
                    "## What you remember that bears on this\n"
                    + "\n".join(f"- [{r['at']}] {r['content'][:400]}" for r in rows)
                )
        except Exception:
            logger.debug("all-hands: recall failed for %s", agent.id, exc_info=True)
        blocks = [
            self._stages_context(agent),
            self._team_holds_context(agent),
            self._standup_finished_context(agent, record, names, convening=convening),
            self._measures_context(agent),
            self._mission_brief(agent),
            self._standing_orders_context(agent),
            self._inactive_context(agent),
            self._statements_context(agent),
        ]
        if convening:
            blocks.append(self._team_truth_context(agent))
            try:
                blocks.append(
                    await self._team_waits_context(
                        [p for p in record.get("floor") or [] if p != agent.id], names
                    )
                )
            except Exception:
                logger.debug("all-hands: no GitHub waits for %s", agent.id, exc_info=True)
        try:
            blocks.append(self._commitment_salience_context(agent)[:1500])
        except Exception:
            logger.debug("all-hands: no commitments for %s", agent.id, exc_info=True)
        parts += [b for b in blocks if b]
        plan = agent.plan_in_view().strip()
        if plan:
            parts.append("## Your current checklist\n" + plan[:1500])
        said = _ah.transcript(record, names)
        if said:
            parts.append("## The all-hands so far\n" + said)
        return "\n\n---\n\n".join(parts)

    def _what_is_held(self, agent: Agent) -> str:
        """What the team holds and does not: the credentials each member has
        on this machine, as the system reads them, and what the team's own
        page says of its accounts and accesses."""
        from cortiva.core import missions as _ms
        from cortiva.core import routes as _rt

        parts: list[str] = []
        try:
            mine, state = self._missions_for(agent)
            creds = self._team_holds(mine, state)
            if creds:
                parts.append(creds.removeprefix("## What the team holds\n"))
            for m in mine:
                note, who, when = _ms.have_note(self.agents_dir, m)
                section = _rt.held(note) if note else ""
                if section:
                    parts.append(
                        f"From the team's own page (as {who} found it, {when}):\n{section}"
                    )
                    break
        except Exception:
            logger.debug("could not say what the team holds for %s", agent.id, exc_info=True)
        return "\n\n".join(parts)

    def _team_holds_context(self, agent: Agent) -> str:
        holds = self._what_is_held(agent)
        if not holds:
            return ""
        return (
            "## What your team holds today, and what it does not\n"
            f"{holds}\n\n"
            "What this does not say your team holds, it does not hold. Nobody here can "
            "promise what takes something the team does not hold: it can be asked for, of "
            "whoever holds it."
        )

    def _standup_finished_context(
        self, agent: Agent, record: dict[str, Any], names: dict[str, str], *, convening: bool
    ) -> str:
        """What the system recorded as finished in the last day: the
        speaker's own, or everyone's for whoever convenes. Said from memory,
        what was done grows in the telling."""
        from datetime import UTC, datetime, timedelta

        try:
            since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
            if not convening:
                done = self._finished_since(agent.id, since)[-8:]
                listed = "\n".join(f"- {d}" for d in done) or "- nothing on record"
                return (
                    "## What the system recorded you finishing since the last stand-up\n" + listed
                )
            lines = []
            for aid in record.get("floor") or []:
                done = self._finished_since(str(aid), since)
                last = "; ".join(f'"{d[:80]}"' for d in done[-3:]) or "nothing on record"
                lines.append(f"- {names.get(str(aid)) or aid}: {len(done)} finished. Last: {last}")
            if not lines:
                return ""
            return (
                "## What the system recorded each person finishing since the last stand-up\n"
                + "\n".join(lines)
            )
        except Exception:
            logger.debug("stand-up: no record of finished work", exc_info=True)
            return ""

    async def _allhands_say(
        self, agent: Agent, context: str, prompt: str, *, quick: bool = False
    ) -> str:
        """One piece of one agent's thinking. An empty answer is asked for
        once more; twice empty, the agent has said nothing."""
        for _ in range(2):
            self._meter_model_call(agent, "allhands")
            response = await self.consciousness.think(
                agent_id=agent.id,
                context=context,
                prompt=prompt,
                priority=Priority.HIGH,
                max_tokens=4096 if quick else self._ALLHANDS_MAX_TOKENS,
                metadata={"call_type": "allhands", "quick": quick},
            )
            self._meter_tokens(agent, "allhands", response)
            text = str(response.content or "").strip()
            if text:
                return text
        logger.warning("All-hands: %s came back with nothing, twice", agent.id)
        return ""

    async def _allhands_remember(self, who: list[str], content: str, kind: str, mid: str) -> None:
        for aid in who:
            try:
                await self.memory.store(
                    agent_id=aid,
                    content=content[:3000],
                    tags=["allhands", kind],
                    importance=7.0,
                    metadata={"source": "allhands", "meeting": mid},
                )
            except Exception:
                logger.debug("all-hands: %s could not record", aid, exc_info=True)

    async def _run_allhands(self, mid: str) -> None:
        from datetime import UTC, datetime

        from cortiva.core import allhands as _ah

        head, floor = self._allhands_people()
        if not head:
            logger.info("All-hands: fewer than two people working; not held")
            return
        names = self._allhands_names()

        def name(aid: str) -> str:
            return names.get(aid) or aid

        turn_of = int(mid[11:] or 1) - 1 if len(mid) > 10 else 0
        speakers = _ah.order(floor, mid[:10])
        speakers = speakers[turn_of % len(speakers) :] + speakers[: turn_of % len(speakers)]
        everyone = [head, *speakers]
        record: dict[str, Any] = {
            "id": mid,
            "day": mid[:10],
            "started_at": datetime.now(UTC).isoformat(),
            "convener": head,
            "floor": speakers,
            "turns": [],
            "taken": [],
        }
        path = _ah.record_path(self.agents_dir, mid)

        def save() -> None:
            _ah._write(path, record)
            _ah._write(path.with_suffix(".md"), _ah.minutes(record, names))

        save()
        logger.info("All-hands %s: %s opens, %d on the floor", mid, head, len(speakers))
        convener = self.agents[head]
        opening = _ah.said(
            await self._allhands_say(
                convener,
                await self._allhands_context(convener, record, names, convening=True),
                _ah.OPENING,
            )
        )
        if not opening:
            record["failed"] = "the opening came back empty"
            save()
            return
        record["opening"] = opening
        save()
        await self._allhands_remember(
            everyone, f"All-hands {mid}. {name(head)} opened:\n{opening}", "briefing", mid
        )
        for aid in speakers:
            agent = self.agents[aid]
            floor_context = await self._allhands_context(agent, record, names, convening=False)
            recalled = self._allhands_recalled
            spoke = _ah.said(
                await self._allhands_say(
                    agent, floor_context, _ah.FLOOR.format(convener=name(head))
                )
            )
            turn: dict[str, Any] = {"agent": aid, "said": spoke, "recalled": recalled}
            record["turns"].append(turn)
            save()
            answer = ""
            if spoke:
                answer = _ah.said(
                    await self._allhands_say(
                        convener,
                        await self._allhands_context(convener, record, names, convening=True),
                        _ah.ANSWER.format(speaker=name(aid)),
                    )
                )
                turn["answer"] = answer
                save()
            logger.info(
                "All-hands %s: %s spoke (%d chars), %s answered (%d chars)",
                mid,
                aid,
                len(spoke),
                head,
                len(answer),
            )
            await self._allhands_remember(
                everyone,
                f"All-hands {mid}. {name(aid)} said:\n{spoke or '(nothing)'}\n\n"
                f"{name(head)} answered:\n{answer or '(nothing)'}",
                "floor",
                mid,
            )
        closing = _ah.said(
            await self._allhands_say(
                convener,
                await self._allhands_context(convener, record, names, convening=True),
                _ah.CLOSING,
            )
        )
        record["closing"] = closing
        save()
        await self._allhands_remember(
            everyone,
            f"All-hands {mid}. {name(head)} closed with this position:\n{closing or '(nothing)'}",
            "closing",
            mid,
        )
        # What leaves the room is each person's own call, placed by the system.
        for aid in [*speakers, head]:
            agent = self.agents[aid]
            # Answered, not deliberated: pondered, the five answers to this
            # took most of the twenty-three minutes the close ran to
            # (Mini-2, 3 Dec 2026).
            reply = await self._allhands_say(
                agent,
                await self._allhands_context(agent, record, names, convening=aid == head),
                _ah.TAKE.format(convener=name(head)),
                quick=True,
            )
            items = []
            for item in _ah.takes(reply):
                owner = _ah.already_taken(item, record["taken"])
                if owner and owner != aid:
                    record.setdefault("not_placed", []).append(
                        {"agent": aid, "item": item, "owner": owner}
                    )
                else:
                    items.append(item)
            if items and agent.task_queue is not None:
                placed = self._plan_with_arrivals(
                    agent,
                    "\n".join(f"TAKE: {i}" for i in items),
                    limit=_ah.MAX_TAKES,
                    why="All-hands",
                )
                if placed is not None:
                    agent.update_plan(placed)
                    self._write_plan(agent)
                    self._last_plan_ts[agent.id] = time.time()
            record["taken"] += [{"agent": aid, "item": i} for i in items]
            save()
        record["ended_at"] = datetime.now(UTC).isoformat()
        save()
        self._emit(
            "allhands.held",
            agent_id=head,
            meeting=mid,
            spoke=sum(1 for t in record["turns"] if t.get("said")),
            taken=len(record["taken"]),
        )
        logger.info(
            "All-hands %s: closed; %d of %d spoke, %d item(s) taken on",
            mid,
            sum(1 for t in record["turns"] if t.get("said")),
            len(speakers),
            len(record["taken"]),
        )

    def _start_allhands(self) -> tuple[bool, str]:
        from datetime import UTC, datetime

        from cortiva.core import allhands as _ah

        running = getattr(self, "_allhands_task", None)
        if running is not None and not running.done():
            return False, "one is in progress"
        if not self._allhands_people()[0]:
            return False, "fewer than two people are working"
        mid = _ah.next_id(self.agents_dir, datetime.now(UTC).strftime("%Y-%m-%d"))

        async def _run() -> None:
            try:
                await self._run_allhands(mid)
            except Exception:
                logger.exception("All-hands %s stopped on an error", mid)

        self._allhands_task = asyncio.create_task(_run())
        return True, mid

    def _kick_allhands(self) -> None:
        """Hold today's all-hands once its time has come."""
        now = time.monotonic()
        if now - getattr(self, "_allhands_checked_at", 0.0) < 60.0:
            return
        self._allhands_checked_at = now
        try:
            from cortiva.core import allhands as _ah

            if _ah.due(self.agents_dir):
                self._start_allhands()
        except Exception:
            logger.debug("all-hands check failed", exc_info=True)

    async def _ipc_allhands_start(self, **_: Any) -> dict[str, Any]:
        ok, what = self._start_allhands()
        return (
            {"ok": ok, "text": f"all-hands {what} started"} if ok else {"ok": False, "error": what}
        )

    async def _ipc_allhands_status(self, **_: Any) -> dict[str, Any]:
        from cortiva.core import allhands as _ah

        record = _ah.latest(self.agents_dir)
        running = getattr(self, "_allhands_task", None)
        at = _ah.held_at(self.agents_dir)
        head = f"Held daily at {at} UTC." if at else "Stopped: not held until a time is set."
        if running is not None and not running.done():
            head += " One is in progress."
        body = _ah.minutes(record, self._allhands_names()) if record else "None held yet."
        return {"ok": True, "text": head + "\n\n" + body}

    async def _ipc_allhands_schedule(self, at: str = "", **_: Any) -> dict[str, Any]:
        from cortiva.core import allhands as _ah

        ok, what = _ah.schedule(self.agents_dir, at)
        if not ok:
            return {"ok": False, "error": what}
        return {"ok": True, "text": f"held daily at {what} UTC" if what else "no longer scheduled"}

    async def _ipc_measure_declare(
        self,
        token: str = "",
        name: str = "",
        what: str = "",
        url: str = "",
        path: str = "",
        drives: str = "",
        better: str = "up",
        token_file: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        """A work session declares a number its agent is held to."""
        who = self._chat_whoami(token)
        if who is None:
            return {"ok": False, "error": "this session has no valid token"}
        from cortiva.core import measures as _me

        ok, said = _me.declare(
            self.agents_dir,
            who[0],
            name=name,
            what=what,
            url=url,
            path=path,
            drives=drives,
            better=better,
            token_file=token_file,
        )
        if not ok:
            return {"ok": False, "error": said}
        row = next((m for m in _me.load(self.agents_dir) if m["id"] == said), {})
        value, note = await asyncio.to_thread(_me.read_one, row, None, self.agents_dir)
        logger.info("Numbers: %s declared '%s' (%s)", who[0], said, note or f"reads {value}")
        self._measure_probed_at = 0.0  # read it into the record on the next tick
        return {
            "ok": True,
            "text": f"declared '{said}': "
            + (f"the system reads {value:g} from it now" if value is not None else note),
        }

    async def _ipc_mission_prove(
        self,
        token: str = "",
        condition: str = "",
        url: str = "",
        path: str = "",
        minimum: float | None = None,
        contains: str = "",
        token_file: str = "",
        sent_to: str = "",
        mission: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        """A work session shows the system where to read a condition that is
        the team's to prove. The system reads it at once and says what it saw."""
        who = self._chat_whoami(token)
        if who is None:
            return {"ok": False, "error": "this session has no valid token"}
        from cortiva.core import missions as _ms

        missions = _ms.load(self.agents_dir)
        ok, said = await asyncio.to_thread(
            _ms.prove,
            self.agents_dir,
            missions,
            who[0],
            condition=condition,
            url=url,
            path=path,
            minimum=minimum,
            contains=contains,
            token_file=token_file,
            sent_to=sent_to,
            mission_id=mission,
        )
        if not ok:
            return {"ok": False, "error": said}
        return {"ok": True, "text": await self._mission_condition_now(said, condition, who[0])}

    async def _ipc_mission_witness(
        self,
        token: str = "",
        condition: str = "",
        saw: str = "",
        mission: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        """A second member, having done it themselves, says what they saw."""
        who = self._chat_whoami(token)
        if who is None:
            return {"ok": False, "error": "this session has no valid token"}
        from cortiva.core import missions as _ms

        ok, said = _ms.witness(
            self.agents_dir,
            _ms.load(self.agents_dir),
            who[0],
            condition=condition,
            saw=saw,
            mission_id=mission,
        )
        if not ok:
            return {"ok": False, "error": said}
        return {"ok": True, "text": await self._mission_condition_now(said, condition, who[0])}

    async def _mission_condition_now(self, mission_id: str, condition: str, by: str) -> str:
        """Read one team-proved condition now, and have the next tick fold it
        into the record everyone sees."""
        from cortiva.core import missions as _ms

        m = next((x for x in _ms.load(self.agents_dir) if str(x["mission_id"]) == mission_id), None)
        cond = next((c for c in (m or {}).get("end_state", []) if str(c["id"]) == condition), None)
        if m is None or cond is None:
            return "kept"
        met, observed = await asyncio.to_thread(
            _ms.run_team_check, m, cond, _ms.load_proofs(self.agents_dir), self.agents_dir
        )
        logger.info(
            "Mission %s: %s on condition %s: %s (%s)",
            mission_id,
            by,
            condition,
            "MET" if met else "not met",
            observed,
        )
        self._mission_probed_at = 0.0
        return f"{'MET' if met else 'NOT MET'}: {observed}"

    def _owns_mission_register(self, agent: Agent, mission: dict[str, Any]) -> bool:
        """The register's owner: the member the mission names, otherwise the
        head of the organisation when they are on its team."""
        named = str(mission.get("owner") or "").strip().lower()
        if named:
            return named == agent.id.lower()
        team = [str(t).lower() for t in mission.get("team") or []]
        return self._is_org_head(agent) and (not team or agent.id.lower() in team)

    async def _ipc_mission_amend(
        self,
        token: str = "",
        condition: str = "",
        describe: str = "",
        prove_by: str = "",
        mission: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        """The register's owner rewords a condition or changes who proves it."""
        who = self._chat_whoami(token)
        agent = self.agents.get(who[0]) if who else None
        if who is None or agent is None:
            return {"ok": False, "error": "this session has no valid token"}
        from cortiva.core import missions as _ms

        mine = [
            m
            for m in _ms.load(self.agents_dir)
            if (not mission or str(m["mission_id"]) == mission)
            and any(str(c["id"]) == condition for c in m["end_state"])
        ]
        if not mine:
            return {"ok": False, "error": f"'{condition}' is not a condition of an active mission"}
        if not self._owns_mission_register(agent, mine[0]):
            return {
                "ok": False,
                "error": "the mission's register is not yours to change; put the case to "
                "whoever owns it",
            }
        ok, said = _ms.amend(
            self.agents_dir,
            who[0],
            condition=condition,
            describe=describe,
            prove_by=prove_by,
            mission_id=str(mine[0]["mission_id"]),
        )
        if not ok:
            return {"ok": False, "error": said}
        logger.info("Mission %s: %s changed condition %s", said, who[0], condition)
        self._emit("mission.amended", mission_id=said, condition=condition, by=who[0])
        self._mission_probed_at = 0.0
        return {"ok": True, "text": f"changed '{condition}'; the team sees it on its next look"}

    async def _ipc_mission_list(self, token: str = "", **_: Any) -> dict[str, Any]:
        who = self._chat_whoami(token)
        if who is None:
            return {"ok": False, "error": "this session has no valid token"}
        agent = self.agents.get(who[0])
        text = self._mission_context(agent) if agent is not None else ""
        return {"ok": True, "text": text or "You are on no mission."}

    async def _ipc_measure_list(self, token: str = "", **_: Any) -> dict[str, Any]:
        who = self._chat_whoami(token)
        if who is None:
            return {"ok": False, "error": "this session has no valid token"}
        agent = self.agents.get(who[0])
        text = self._measures_context(agent) if agent is not None else ""
        return {"ok": True, "text": text or "No numbers have been declared."}

    def _kick_picture_collect(self) -> None:
        """Fetch pictures the team asked for that are now made, write each
        where it was asked for, and tell the one who asked. A picture may
        take hours; whoever asked has long since moved on."""
        from cortiva.core import images as _im

        running = getattr(self, "_picture_task", None)
        if running is not None and not running.done():
            return
        now = time.monotonic()
        if now - getattr(self, "_picture_at", 0.0) < 60.0:
            return
        self._picture_at = now
        if not _im.waiting():
            return

        async def _run() -> None:
            try:
                finished = await asyncio.to_thread(_im.collect)
            except Exception:
                logger.debug("picture collect failed", exc_info=True)
                return
            by_dir = {a.directory.name: a for a in self.agents.values()}
            for f in finished:
                brief = str(f.get("brief") or "")[:120]
                logger.info(
                    "Picture %s for %s: %s (%s)",
                    "made" if f.get("ok") else "not made",
                    f.get("by") or "?",
                    f.get("out"),
                    brief[:60],
                )
                asker = by_dir.get(str(f.get("by") or ""))
                if asker is None:
                    continue
                if f.get("ok"):
                    text = (
                        f"The picture you asked for is made and is at {f.get('out')}: "
                        f'"{brief}". Look at it before you use it.'
                    )
                else:
                    text = (
                        f"The picture you asked for was not made ({f.get('said')}): "
                        f'"{brief}". Ask again if it is still wanted.'
                    )
                _factory.add_notice(asker.directory, text)

        self._picture_task = asyncio.create_task(_run())

    def _watch_notes(self) -> dict[tuple[str, str], list[dict[str, str]]]:
        """What sessions in flight have written down about how, by session."""
        notes: dict[tuple[str, str], list[dict[str, str]]] | None = getattr(
            self, "_watch_notes_by", None
        )
        if notes is None:
            notes = {}
            self._watch_notes_by = notes
        return notes

    def _tell_watcher(self, agent: Agent, kind: str, **fields: Any) -> None:
        """Tell the member's watcher something happened. Never in the way."""
        from cortiva.core import watcher as _wa

        directory = getattr(agent, "directory", None)
        if directory is None:
            return
        try:
            _wa.saw(directory, kind, **fields)
        except Exception:
            logger.debug("could not tell the watcher for %s", agent.id, exc_info=True)

    def _watcher_ask(self, agent: Agent) -> Any:
        """One small question to the watcher's model: its own small model
        where one is set, else a quick answer from the agent's own."""
        from cortiva.core import watcher as _wa

        cfg = _wa.config()
        if cfg:
            return _wa.http_ask(cfg)

        async def ask(prompt: str) -> str:
            response = await self.consciousness.think(
                agent_id=agent.id,
                context="",
                prompt=prompt,
                priority=Priority.LOW,
                metadata={"call_type": "watcher", "quick": True},
            )
            return str(getattr(response, "content", "") or "")

        return ask

    def _known_work_context(self, agent: Agent) -> str:
        from cortiva.core import watcher as _wa

        try:
            return _wa.mind_block(agent.directory)
        except Exception:
            logger.debug("known-work context failed for %s", agent.id, exc_info=True)
            return ""

    def _kick_watcher(self) -> None:
        """Let each member's watcher think about what it has seen: is this
        a kind of work that comes again, how is it done, did it stay done.
        Never in the member's way: it runs beside the work, a little at a
        time."""
        from cortiva.core import watcher as _wa

        running = getattr(self, "_watcher_task", None)
        if running is not None and not running.done():
            return
        now = time.monotonic()
        if now - getattr(self, "_watcher_at", 0.0) < 30.0:
            return
        self._watcher_at = now
        agents = list(self.agents.values())

        async def _run() -> None:
            for agent in agents:
                changed = False
                try:
                    for h in _wa.settle(agent.directory):
                        changed = True
                        logger.info("Watcher: %s — stayed done: %s", agent.id, h["kind"][:80])
                        try:
                            await self.memory.store(
                                agent_id=agent.id,
                                content=f"My way of doing this held: {h['kind']}",
                                tags=["procedure", "watcher"],
                                importance=7.5,
                                metadata={
                                    "procedure_used": h.get("steps") or h["kind"],
                                    "task_pattern": h["kind"],
                                    "outcome": "success",
                                    "domain": "procedure",
                                    "source": "watcher",
                                },
                            )
                        except Exception:
                            logger.debug("watcher memory store failed", exc_info=True)
                    if not _wa.waiting(agent.directory):
                        if changed:
                            _wa.write_markdown(agent.directory)
                        continue
                    for h in await _wa.think(agent.directory, self._watcher_ask(agent)):
                        changed = True
                        if h["what"] == "new":
                            logger.info("Watcher: %s — a new procedure: %s", agent.id, h["kind"])
                        elif h["what"] == "again":
                            logger.info("Watcher: %s — done again: %s", agent.id, h["kind"][:80])
                        elif h["what"] == "back":
                            logger.info(
                                "Watcher: %s — came back: %s (%s)",
                                agent.id,
                                h["kind"][:80],
                                str(h.get("why"))[:160],
                            )
                        else:
                            logger.info("Watcher: %s — a one-off: %s", agent.id, h["kind"][:80])
                    if changed:
                        _wa.write_markdown(agent.directory)
                    self._watcher_failed = 0
                except Exception as exc:  # noqa: BLE001
                    # Left unread, so it is thought about again next time.
                    failed = self.__dict__.get("_watcher_failed", 0) + 1
                    self._watcher_failed = failed
                    if failed <= _wa.RESTART_AFTER or failed % 50 == 0:
                        logger.warning(
                            "Watcher: could not think for %s (%d running): %s",
                            agent.id,
                            failed,
                            exc,
                        )
            if self.__dict__.get("_watcher_failed", 0) >= _wa.RESTART_AFTER:
                await self._restart_small_model()

        self._watcher_task = asyncio.create_task(_run())

    async def _restart_small_model(self) -> bool:
        """Bring the small model's server back when it has stopped
        answering: the command written beside its address, run at most
        once in a while. True when it was run."""
        import subprocess

        from cortiva.core import watcher as _wa

        cmd = _wa.restart_command() if _wa.config() else []
        now = time.monotonic()
        if not cmd or now - self.__dict__.get("_watcher_restarted_at", -1e9) < _wa.RESTART_EVERY_S:
            return False
        self._watcher_restarted_at = now
        failed = self.__dict__.get("_watcher_failed", 0)
        try:
            done = await asyncio.to_thread(
                subprocess.run, cmd, capture_output=True, timeout=60, check=False
            )
            logger.warning(
                "Watcher: the small model had not answered %d times running; ran its "
                "restart (%s), which ended %s",
                failed,
                " ".join(cmd)[:120],
                done.returncode,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Watcher: could not restart the small model: %s", exc)
            return False
        self._watcher_failed = 0
        return True

    # ------------------------------------------------------------------
    # The way to a mission's end (see cortiva.core.stages)
    # ------------------------------------------------------------------

    _STAGES_TRY_EVERY_S = 6 * 3600.0
    # Checks a member holds at once: enough to keep going, not a pile.
    _CHECKS_AT_ONCE = 2

    def _mission_lead(self, mission: dict[str, Any]) -> Agent | None:
        """Whoever leads a mission: the member it names as owner, otherwise
        the head of the organisation when they are on its team."""
        for aid in (str(t).lower() for t in mission.get("team") or []):
            agent = self.agents.get(aid)
            if agent is not None and self._owns_mission_register(agent, mission):
                return agent
        return None

    def _mission_team(self, mission: dict[str, Any]) -> list[tuple[str, str, str]]:
        """(id, first name, role) for each member of a mission's team here."""
        try:
            cards = {str(c.get("id") or "").lower(): c for c in self._load_directory_cards()}
        except Exception:
            cards = {}
        out: list[tuple[str, str, str]] = []
        for aid in (str(t).lower() for t in mission.get("team") or []):
            if aid not in self.agents:
                continue
            card = cards.get(aid) or {}
            name = str(card.get("first") or card.get("name") or "").strip()
            out.append((aid, name, str(card.get("role") or "").strip()))
        return out

    @staticmethod
    def _member_named(said: str, team: list[tuple[str, str, str]]) -> str:
        """A member's id from how a lead wrote them: id, name or role."""
        want = " ".join(str(said or "").lower().replace("*", " ").split()).strip(" .,:;")
        if not want:
            return ""
        for aid, name, _role in team:
            first = (name.lower().split() or [""])[0]
            if want == aid or (first and (want == first or want.startswith(first + " "))):
                return aid
        for aid, name, role in team:
            if want in (name.lower(), role.lower()):
                return aid
        return ""

    def _give_work(self, agent: Agent, text: str, *, behind: tuple[str, ...] = ()) -> bool:
        """Put a piece of work at the head of a member's queue, once. With
        ``behind``, it goes after the open work that starts with those
        words: a fault is put right once the looking is done."""
        import uuid

        if agent.task_queue is None:
            agent.task_queue = TaskQueue(tasks=[])
        queue = agent.task_queue.tasks
        open_now = ("pending", "in_progress")
        if any((t.description or "") == text and t.status in open_now for t in queue):
            return False
        at = 0
        if behind:
            for i, t in enumerate(queue):
                if t.status in open_now and (t.description or "").startswith(behind):
                    at = i + 1
        top = max((t.priority for t in queue), default=1)
        queue.insert(at, Task(id=uuid.uuid4().hex[:12], description=text, priority=top))
        return True

    async def _ponder_as(
        self, agent: Agent, prompt: str, system: str, *, quick: bool = False
    ) -> str:
        """One question an agent is given time to think about. ``quick`` is
        for a question that is answered, not deliberated."""
        self._meter_model_call(agent, "stages")
        response = await self.consciousness.think(
            agent_id=agent.id,
            context=system,
            prompt=prompt,
            priority=Priority.HIGH,
            max_tokens=8000,
            metadata={"call_type": "stages", "quick": True}
            if quick
            else {"call_type": "stages", "ponder": True},
        )
        return str(response.content or "")

    _STEER_FRONTIER_TIMEOUT_S = 180.0

    async def _steer_as(self, lead: Agent, prompt: str, system: str) -> tuple[str, bool]:
        """The lead's steer. Where the operator has said so it is asked of the
        frontier model first; her own mind is asked where there is none,
        where it does not answer, and where it answers in another form.

        The same steering question, rebuilt from a team's live record, was
        put to both. The local model said the form took no submissions, as it
        had for three days against what four of its team's sessions found,
        in every form of the question, and took two to three minutes a time
        with every other member waiting. The frontier model told the
        mission's setter that no real lead had arrived, three times of three
        once her team's corrections were in front of it, in ten seconds
        (Mini-2, 15 Dec 2026).

        Returns the steer and whether the frontier model gave it."""
        from cortiva.core import stages as _st

        if getattr(self, "steer_with_frontier", False):
            try:
                from cortiva.skills.claude_code_deep_think.wrapper import deep_think

                asked = (
                    f"{system}\n\n{prompt}\n\nUse no tools and write no files: everything "
                    "you have to go on is above. Your whole reply is the lines asked for."
                )
                res = await asyncio.to_thread(
                    lambda: deep_think(
                        asked,
                        timeout_s=self._STEER_FRONTIER_TIMEOUT_S,
                        extra_args=["--model", "sonnet", "--max-turns", "1"],
                    )
                )
                text = str(getattr(res, "text", "") or "")
                if _st.parse_review(text)["focus"]:
                    logger.info(
                        "Stages: %s steered with the frontier model (%.0fs)",
                        lead.id,
                        float(getattr(res, "duration_s", 0.0) or 0.0),
                    )
                    return text, True
                logger.warning(
                    "Stages: the frontier model did not answer %s's steer in the form asked "
                    "for (%s); her own mind is asked",
                    lead.id,
                    " ".join(text.split())[:120] or "nothing",
                )
            except Exception as exc:
                logger.info(
                    "Stages: no frontier model for %s's steer (%s: %s); her own mind is asked",
                    lead.id,
                    type(exc).__name__,
                    " ".join(str(exc).split())[:160],
                )
        return await self._ponder_as(lead, prompt, system), False

    def _stages_record_for(self, agent: Agent) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """(mission, the way laid out for it) for the first of this agent's
        missions that has one."""
        from cortiva.core import stages as _st

        mine, _state = self._missions_for(agent)
        if not mine:
            return None
        records = _st.load(self.agents_dir)
        for m in mine:
            record = records.get(str(m["mission_id"]))
            if record is not None:
                return m, record
        return None

    def _stages_context(self, agent: Agent, *, full: bool = False) -> str:
        from cortiva.core import stages as _st

        try:
            got = self._stages_record_for(agent)
            return _st.context_block(got[1], agent.id, full=full) if got else ""
        except Exception:
            logger.debug("stages context failed for %s", agent.id, exc_info=True)
            return ""

    def _kept_for_later(self, agent: Agent, idea: str) -> bool:
        from cortiva.core import stages as _st

        try:
            got = self._stages_record_for(agent)
            if got is None:
                return False
            return _st.keep_for_later(self.agents_dir, str(got[0]["mission_id"]), idea)
        except Exception:
            logger.debug("could not keep an idea for later", exc_info=True)
            return False

    def _check_already_recorded(self, agent: Agent, task: Task) -> bool:
        """Whether a task is a check that has been made and recorded since
        it was given, and has not been asked for again."""
        import re as _re

        from cortiva.core import stages as _st

        desc = task.description or ""
        if not desc.startswith(_st.CHECK_MARK):
            return False
        m = _re.match(rf"{_re.escape(_st.CHECK_MARK)} (\d+)\.(\d+):", desc)
        if m is None:
            return False
        try:
            got = self._stages_record_for(agent)
        except Exception:
            logger.debug("could not read the way to the end for %s", agent.id, exc_info=True)
            return False
        if got is None:
            return False
        check = _st.check_of(got[1], int(m.group(1)), int(m.group(2)))
        return bool(check and check.get("order") and not check.get("again"))

    def _lead_name(self, lead: Agent, team: list[tuple[str, str, str]]) -> str:
        return next((name for aid, name, _ in team if aid == lead.id and name), lead.id)

    def _place_checks(self, mission: dict[str, Any], record: dict[str, Any]) -> int:
        """Give members the checks that are theirs and not yet made, a
        couple at a time. Run again and again: a check that fell out of a
        queue unrecorded is given again."""
        from cortiva.core import stages as _st

        team = self._mission_team(mission)
        lead = self.agents.get(str(record.get("lead") or ""))
        lead_name = self._lead_name(lead, team) if lead is not None else ""
        placed = 0
        holding: dict[str, int] = {}
        for st in record.get("stages") or []:
            for c in st.get("checks") or []:
                who = str(c.get("who") or "")
                agent = self.agents.get(who)
                if c.get("order") or agent is None:
                    continue
                queue = agent.task_queue.tasks if agent.task_queue else []
                if who not in holding:
                    holding[who] = sum(
                        1
                        for t in queue
                        if (t.description or "").startswith(_st.CHECK_MARK)
                        and t.status in ("pending", "in_progress")
                    )
                text = _st.check_text(record, int(st["n"]), int(c["k"]), lead_name)
                # Known by its number, not its wording: the wording of a
                # check already held may be an earlier one.
                held = f"{_st.CHECK_MARK} {st['n']}.{c['k']}:"
                if any(
                    (t.description or "").startswith(held)
                    and t.status in ("pending", "in_progress")
                    for t in queue
                ):
                    continue
                if holding[who] >= self._CHECKS_AT_ONCE:
                    continue
                # In the order of the stages, each behind the one before.
                if self._give_work(agent, text, behind=(_st.CHECK_MARK,)):
                    holding[who] += 1
                    placed += 1
                    logger.info(
                        "Stages: %s is to check %s.%s (%s): %s",
                        who,
                        st["n"],
                        c["k"],
                        str(st.get("name"))[:50],
                        str(c.get("check"))[:120],
                    )
        return placed

    def _kick_stages(self) -> None:
        """Have each mission's lead lay out the way to its end, keep the
        team's checks of it moving, and have the lead steer from what the
        team found. The asks are pondered, minutes each; the heartbeat
        never waits for them."""
        from cortiva.core import asks as _as
        from cortiva.core import missions as _ms
        from cortiva.core import stages as _st

        running = getattr(self, "_stages_task", None)
        if running is not None and not running.done():
            return
        now = time.monotonic()
        if now - getattr(self, "_stages_at", 0.0) < 300.0:
            return
        self._stages_at = now
        if not (self.agents_dir / _ms.MISSIONS_FILE).exists():
            return

        async def _run() -> None:
            try:
                missions = _ms.load(self.agents_dir)
                state = _ms.load_state(self.agents_dir)
            except Exception:
                logger.debug("could not load missions for stages", exc_info=True)
                return
            tried: dict[str, float] = self.__dict__.setdefault("_stages_tried", {})
            for m in missions:
                mid = str(m["mission_id"])
                if (state.get(mid) or {}).get("complete"):
                    continue
                lead = self._mission_lead(m)
                if lead is None:
                    continue
                try:
                    record = _st.of(self.agents_dir, mid)
                    if record is None:
                        if time.time() - tried.get(mid, 0.0) < self._STAGES_TRY_EVERY_S:
                            continue
                        tried[mid] = time.time()
                        await self._lay_out_stages(lead, m)
                        continue
                    # What whoever set the mission has written is read
                    # first; the lead steers once all of it has been.
                    try:
                        unread = await self._read_asks(lead, m)
                    except Exception:
                        logger.exception("could not read what was asked for %s", mid)
                        unread = 0
                    # What they have since said is settled is closed on
                    # their word, before anyone is given it.
                    if not unread:
                        try:
                            await self._settle_asks(lead, m)
                        except Exception:
                            logger.exception("could not settle what was asked for on %s", mid)
                    # What they said to stop is taken off the way as soon
                    # as it has been read, not at the next steer.
                    if not unread:
                        try:
                            await self._apply_stops(lead, m)
                        except Exception:
                            logger.exception("could not apply what was stopped on %s", mid)
                        record = _st.of(self.agents_dir, mid) or record
                    try:
                        self._place_who_is_stopped(lead, m)
                    except Exception:
                        logger.exception("could not show who is stopped on %s", mid)
                    try:
                        await self._weigh_claims(lead, m)
                    except Exception:
                        logger.exception("could not weigh what was said to be there on %s", mid)
                    record = _st.of(self.agents_dir, mid) or record
                    asked_at = str(_as.of(self.agents_dir, mid).get("asked_at") or "")
                    if not unread and _st.review_due(record, asked_at=asked_at):
                        await self._steer_stages(lead, m)
                        record = _st.of(self.agents_dir, mid) or record
                    self._place_checks(m, record)
                    try:
                        await self._hand_on_what_stands_still(lead, m)
                    except Exception:
                        logger.exception("could not hand on what stands still on %s", mid)
                    self._keep_asks_moving(m, _st.of(self.agents_dir, mid) or record)
                    # What they have told the team is so, a few messages a
                    # pass, last: each is deliberated, and nothing waits on
                    # it. What is kept brings the lead back to steer.
                    try:
                        await self._read_says(lead, m)
                    except Exception:
                        logger.exception("could not read what was told on %s", mid)
                except Exception:
                    logger.exception("stages failed for mission %s", mid)

        try:
            self._stages_task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            logger.debug("no running loop for stages", exc_info=True)

    def _mission_setter(self, mission: dict[str, Any]) -> tuple[str, set[str]]:
        """(name, addresses) of whoever set a mission: the address written
        on it, otherwise the people this node knows as its founders."""
        from cortiva.core import missions as _ms

        by = mission.get("issued_by")
        named = str(by.get("address") or "") if isinstance(by, dict) else ""
        addresses = {named.strip().lower()} if "@" in named else set()
        if not addresses:
            for c in self._email_meta().get("contacts") or []:
                m = re.search(r"[\w.+-]+@[\w.-]+", str(c.get("address") or ""))
                if m:
                    addresses.add(m.group(0).lower())
        return _ms.issuer(mission), addresses

    def _asks_block(self, mission: dict[str, Any], *, brief: bool = False) -> str:
        """What whoever set a mission has asked for since, with who is
        seeing to each. '' when they have asked for nothing."""
        from cortiva.core import asks as _as
        from cortiva.core import stages as _st

        try:
            mid = str(mission["mission_id"])
            record = _as.of(self.agents_dir, mid)
            if not (record.get("asks") or record.get("trials")):
                return ""
            way = _st.of(self.agents_dir, mid) or {}
            return _as.block(
                record, self._mission_setter(mission)[0], on=_st.ask_checks(way), brief=brief
            )
        except Exception:
            logger.debug("could not say what was asked for", exc_info=True)
            return ""

    def _asks_reader(self, lead: Agent) -> Any:
        """One small question about one message, answered by the lead's own
        model without deliberating. A smaller model made a thing to stop
        out of most messages and read some backwards (Mini-2, 7 Dec 2026)."""

        async def ask(prompt: str) -> str:
            self._meter_model_call(lead, "asks")
            response = await self.consciousness.think(
                agent_id=lead.id,
                context="",
                prompt=prompt,
                priority=Priority.LOW,
                max_tokens=400,
                metadata={"call_type": "asks", "quick": True},
            )
            return str(getattr(response, "content", "") or "")

        return ask

    async def _read_asks(self, lead: Agent, mission: dict[str, Any]) -> int:
        """Read what whoever set the mission has written to its team and
        nobody has yet read for what it asks: a few messages a pass.
        Returns how many are still to be read and can be: when the reader
        does not answer, the lead steers on what has been read, and the
        rest is read when it does."""
        from cortiva.core import asks as _as

        mid = str(mission["mission_id"])
        issuer, addresses = self._mission_setter(mission)
        team = [aid for aid, _, _ in self._mission_team(mission)]
        mail = _as.messages(
            self.agents_dir, team, addresses, since=str(mission.get("issued_at") or "")
        )
        waiting = _as.unread(_as.of(self.agents_dir, mid), mail)
        if not waiting:
            return 0
        ask = self._asks_reader(lead)
        title = str(mission.get("title") or "")
        for message in waiting[: _as.READ_AT_ONCE]:
            try:
                items = await _as.read(ask, issuer, message, _as.of(self.agents_dir, mid), title)
            except Exception:
                # The reader is not answering: the message stays unread,
                # and nothing waits on it.
                logger.warning(
                    "Asked: could not read what %s wrote on %s",
                    issuer,
                    str(message.get("at"))[:16],
                    exc_info=True,
                )
                return 0
            for a in _as.record_read(self.agents_dir, mid, message, items):
                times = 1 + len(a.get("again") or [])
                logger.info(
                    "Asked: %s %s%s (wrote to %s, %s): %s",
                    issuer,
                    "wants" if a.get("kind") == _as.WANTS else "wants stopped",
                    f", asked {times} times now" if times > 1 else "",
                    ", ".join(message.get("to") or []),
                    str(message.get("at"))[:16],
                    str(a.get("what"))[:200],
                )
        return len(_as.unread(_as.of(self.agents_dir, mid), mail))

    async def _read_says(self, lead: Agent, mission: dict[str, Any]) -> int:
        """Read what whoever set the mission has written for what it tells
        the team is so: the latest first, a few a pass, each deliberated.
        Returns how many things were kept."""
        from cortiva.core import asks as _as
        from cortiva.core import stages as _st

        mid = str(mission["mission_id"])
        issuer, addresses = self._mission_setter(mission)
        team = [aid for aid, _, _ in self._mission_team(mission)]
        mail = _as.messages(
            self.agents_dir, team, addresses, since=str(mission.get("issued_at") or "")
        )
        for _ in range(_as.unfold_said(self.agents_dir, mid, mail)):
            logger.info(
                "Asked: something %s told the team under another subject was kept as a "
                "thing said twice; it is kept in its own right now",
                issuer,
            )
        waiting = _as.says_unread(_as.of(self.agents_dir, mid), mail)
        if not waiting:
            return 0
        title = str(mission.get("title") or "")

        async def ask(prompt: str) -> str:
            return await self._ponder_as(lead, prompt, _st.SYSTEM)

        kept = 0
        for message in waiting[: _as.SAYS_AT_ONCE]:
            try:
                items = await _as.read_says(
                    ask, issuer, message, _as.of(self.agents_dir, mid), title
                )
            except Exception:
                logger.warning(
                    "Asked: could not read what %s told the team on %s",
                    issuer,
                    str(message.get("at"))[:16],
                    exc_info=True,
                )
                return kept
            if items is None:
                # No answer: read again next pass, a couple of times at most.
                if _as.says_tried(self.agents_dir, mid, str(message["key"])) < _as.SAYS_TRIES:
                    continue
                items = []
            for a in _as.record_read(self.agents_dir, mid, message, items, mark="read_says"):
                kept += 1
                logger.info(
                    "Asked: %s tells the team%s (wrote to %s, %s): %s",
                    issuer,
                    ", again" if a.get("again") else "",
                    ", ".join(message.get("to") or []),
                    str(message.get("at"))[:16],
                    str(a.get("what"))[:200],
                )
        return kept

    def _amendable_conditions(self, mission: dict[str, Any]) -> list[tuple[str, str]]:
        """(id, wording) of the conditions a mission's lead may word again:
        those her team proves or its setter confirms, and that are not yet
        met."""
        from cortiva.core import missions as _ms

        seen = (_ms.load_state(self.agents_dir).get(str(mission["mission_id"])) or {}).get(
            "conditions"
        ) or {}
        out: list[tuple[str, str]] = []
        for cond in mission.get("end_state") or []:
            kind = str((cond.get("check") or {}).get("type") or "http")
            if kind in ("team", "owner") and not (seen.get(str(cond["id"])) or {}).get("met"):
                out.append((str(cond["id"]), str(cond.get("describe") or "")))
        return out

    async def _settle_asks(self, lead: Agent, mission: dict[str, Any]) -> None:
        """Hold each thing still asked for against what whoever set the
        mission has written since. Where they have said it is done, or no
        longer wanted, it is closed on their word and its check gets no
        more work. A few asks a pass.

        The question is put twice, and an ask is closed only when the same
        message is named both times. Trialled on a founder's real messages
        (Mini-2, 7 Dec 2026), two asks he had settled were settled by the
        same message every time; two he had not were "settled" by a
        different message each run, or in one run and not the other."""
        from cortiva.core import asks as _as
        from cortiva.core import stages as _st

        mid = str(mission["mission_id"])
        ledger = _as.of(self.agents_dir, mid)
        if not ledger.get("asks"):
            return
        issuer, addresses = self._mission_setter(mission)
        team = [aid for aid, _, _ in self._mission_team(mission)]
        mail = _as.messages(
            self.agents_dir, team, addresses, since=str(mission.get("issued_at") or "")
        )
        title = str(mission.get("title") or "")
        for ask, later in _as.unsettled(ledger, mail)[: _as.SETTLE_AT_ONCE]:
            prompt = _as.settle_prompt(issuer, ask, later, title)
            by = _as.parse_settle(await self._ponder_as(lead, prompt, _st.SYSTEM), len(later))
            if by:
                again = _as.parse_settle(
                    await self._ponder_as(lead, prompt, _st.SYSTEM), len(later)
                )
                if again != by:
                    logger.info(
                        "Asked: whether what %s asked for (%s) is settled was not said the "
                        "same way twice; it stands",
                        issuer,
                        str(ask.get("what"))[:120],
                    )
                    by = 0
            done = _as.settled(self.agents_dir, mid, int(ask["n"]), later, by, issuer)
            if not by or done is None:
                continue
            record = _st.of(self.agents_dir, mid) or {}
            pairs = [
                (int(st["n"]), int(c["k"]))
                for st in record.get("stages") or []
                for c in st.get("checks") or []
                if int(c.get("ask") or 0) == int(ask["n"])
            ]
            _st.set_aside(self.agents_dir, mid, pairs, str(done.get("where"))[:200])
            logger.info(
                "Asked: what %s asked for (%s) is settled on their own word: %s",
                issuer,
                str(ask.get("what"))[:120],
                str(done.get("where"))[:260],
            )

    def _keep_asks_moving(self, mission: dict[str, Any], record: dict[str, Any]) -> int:
        """Something whoever set the mission asked for never sits with
        nobody working on it. Where its check is not in order and its
        member holds no open work on it, going on is put in their hands,
        every few hours at most. Returns how many were."""
        from cortiva.core import asks as _as
        from cortiva.core import stages as _st

        mid = str(mission["mission_id"])
        ledger = _as.of(self.agents_dir, mid)
        if not ledger.get("asks"):
            return 0
        issuer = self._mission_setter(mission)[0]
        team = self._mission_team(mission)
        marks = (_st.CHECK_MARK, _st.FIX_MARK, _as.GO_ON_MARK)
        given = 0
        for n, k, check in _st.standing_still(record, _as.GO_ON_EVERY_H):
            member = self.agents.get(str(check.get("who") or ""))
            ask = _as.ask_of(ledger, int(check["ask"]))
            if member is None or ask is None or ask.get("state") != _as.OPEN or ask.get("claim"):
                continue
            queue = member.task_queue.tasks if member.task_queue else []
            if any(
                t.status in ("pending", "in_progress")
                and any((t.description or "").startswith(f"{mark} {n}.{k}:") for mark in marks)
                for t in queue
            ):
                continue
            # The last thing waited on from outside the team, if anything is.
            outside = [
                need
                for need in check.get("needs") or []
                if isinstance(need, dict) and not self._member_named(str(need.get("who")), team)
            ]
            who = str(outside[-1].get("who")) if outside else ""
            what = str(outside[-1].get("what")) if outside else ""
            if self._give_work(
                member,
                _as.go_on_text(ask, issuer, who, what, n, k, mid),
                behind=(_st.CHECK_MARK,),
            ):
                _st.went_on(self.agents_dir, mid, n, k)
                given += 1
                logger.info(
                    "Asked: what %s asked for (%s) stood still at %s.%s; going on with it "
                    "is %s's work",
                    issuer,
                    str(ask.get("what"))[:120],
                    n,
                    k,
                    member.id,
                )
        return given

    async def _hand_on_what_stands_still(self, lead: Agent, mission: dict[str, Any]) -> int:
        """Something asked for that one member has gone on with several
        times and that is where it was goes to a colleague who has not had
        it, with what was found. Whether it is where it was is the lead's to
        say, from what each go found: asked once for each new finding.
        Returns how many changed hands."""
        from cortiva.core import asks as _as
        from cortiva.core import stages as _st

        mid = str(mission["mission_id"])
        ledger = _as.of(self.agents_dir, mid)
        record = _st.of(self.agents_dir, mid)
        if not ledger.get("asks") or record is None:
            return 0
        issuer = self._mission_setter(mission)[0]
        team = self._mission_team(mission)
        title = str(mission.get("title") or "")
        moved = 0
        standing = _st.standing_still(record, 0.0)
        holds: dict[str, int] = {}
        for _n, _k, c in standing:
            holds[str(c.get("who") or "")] = holds.get(str(c.get("who") or ""), 0) + 1
        for n, k, check in standing:
            member = self.agents.get(str(check.get("who") or ""))
            ask = _as.ask_of(ledger, int(check["ask"]))
            if member is None or ask is None or ask.get("state") != _as.OPEN or ask.get("claim"):
                continue
            goes = self._goes_on(member, n, k, check)
            if goes < _as.GO_ON_PASS:
                continue
            # The latest word on it is a colleague's weighing of what the
            # member put there: something was made, and the member's
            # answer to the weighing comes first.
            if str(check.get("by") or member.id) != member.id:
                continue
            other = self._other_hands(team, check, lead=lead.id, holds=holds)
            if other is None or _st.still_asked(self.agents_dir, mid, n, k, mark=True):
                continue
            name = next((nm for aid, nm, _ in team if aid == member.id and nm), member.id)
            found = str(check.get("found") or "")
            prompt = _as.still_prompt(
                issuer, ask, name, goes, found, list(check.get("gone") or []), title
            )
            # Put twice, and it changes hands only when it is said to be
            # where it was both times: tried on a team's real asks, the
            # one that truly stood still was named so each time, and one
            # that had not was named so once in two (Mini-2, 9 Dec 2026).
            still = _as.parse_still(await self._ponder_as(lead, prompt, _st.SYSTEM))
            if still:
                still = _as.parse_still(await self._ponder_as(lead, prompt, _st.SYSTEM))
            what = str(ask.get("what"))[:120]
            if not still:
                logger.info(
                    "Asked: what %s asked for (%s) has been gone on with %d times by %s at "
                    "%s.%s; %s %s, and it stays",
                    issuer,
                    what,
                    goes,
                    member.id,
                    n,
                    k,
                    lead.id,
                    "says it is coming nearer" if still is False else "did not say",
                )
                continue
            if _st.pass_on(self.agents_dir, mid, n, k, other.id) is None:
                continue
            holds[member.id] = holds.get(member.id, 1) - 1
            holds[other.id] = holds.get(other.id, 0) + 1
            if self._give_work(
                other,
                _as.go_on_text(ask, issuer, "", "", n, k, mid, passed=(name, goes, found)),
                behind=(_st.CHECK_MARK,),
            ):
                _st.went_on(self.agents_dir, mid, n, k)
            moved += 1
            logger.info(
                "Asked: what %s asked for (%s) stood where it was at %s.%s through %d goes "
                "by %s; it is %s's now",
                issuer,
                what,
                n,
                k,
                goes,
                member.id,
                other.id,
            )
        return moved

    def _goes_on(self, member: Agent, n: int, k: int, check: dict[str, Any]) -> int:
        """How many times a member has gone on with a check and finished,
        since it came into their hands: counted from their record of work
        done."""
        from cortiva.core import asks as _as

        since = 0.0
        passed = [p for p in check.get("passed") or [] if isinstance(p, dict)]
        if passed:
            try:
                since = datetime.fromisoformat(str(passed[-1].get("at"))).timestamp()
            except ValueError:
                since = 0.0
        head = f"{_as.GO_ON_MARK} {n}.{k}:"
        return sum(
            1
            for d in self._done_recent(member, days=30.0)
            if str(d.get("description") or "").startswith(head) and float(d.get("at") or 0) > since
        )

    def _other_hands(
        self,
        team: list[tuple[str, str, str]],
        check: dict[str, Any],
        *,
        lead: str = "",
        holds: dict[str, int] | None = None,
    ) -> Agent | None:
        """A member of the team who has not yet had a check and is working:
        of the members who do the work, whoever holds fewest of the things
        asked for that are not yet there (``holds``), in the team's order
        where they hold the same, and the lead after them. None when all
        have had it.

        Taken in the team's order alone, four things went to the first
        member within half an hour, and that member had been stopped by the
        system for eight hours (Mini-2, 9 Dec 2026)."""
        had = {str(check.get("who") or "")} | {
            str(p.get("from") or "") for p in check.get("passed") or [] if isinstance(p, dict)
        }
        doing = [aid for aid, _, _ in team if aid != lead]
        doing.sort(key=lambda aid: (holds or {}).get(aid, 0))
        return next(
            (
                self.agents[aid]
                for aid in [*doing, lead]
                if aid
                and aid not in had
                and aid in self.agents
                and self.resource_guard.stopped(aid) is None
            ),
            None,
        )

    # Put before the lead again this often while a member stays stopped.
    _STOPPED_SAY_EVERY_S = 4 * 3600.0

    def _stopped_in_team(self, team: list[tuple[str, str, str]]) -> dict[str, str]:
        """For each member of a team the system has stopped until someone
        puts it right: since when and why, in a sentence."""
        from datetime import UTC

        out: dict[str, str] = {}
        for aid, _name, _role in team:
            stop = self.resource_guard.stopped(aid)
            if stop is None or not stop[2]:
                continue
            at = datetime.fromtimestamp(stop[0], UTC)
            when = f"{at.day} {at:%b %H:%M} UTC"
            out[aid] = f"stopped by the system since at least {when} and cannot work: {stop[1]}"
        return out

    def _place_who_is_stopped(self, lead: Agent, mission: dict[str, Any]) -> int:
        """A member of the team whose every cycle the system refuses is put
        at the head of the lead's list with the reason: once, and again
        every four hours while it lasts. Returns how many were placed.

        A team's two busiest members were refused every cycle for ten hours
        over the size of the record their own sessions keep. The only trace
        was a line in the log: the lead went on turning work to both, and
        was given one of them to ask what was in the way (Mini-2, 9 Dec
        2026)."""
        if lead.task_queue is None:
            return 0
        team = self._mission_team(mission)
        issuer = self._mission_setter(mission)[0]
        said: dict[str, float] = self.__dict__.setdefault("_stopped_said", {})
        stopped = self._stopped_in_team(team)
        for aid in [a for a in said if a not in stopped]:
            del said[aid]
        now = time.time()
        placed_n = 0
        for aid, name, _role in team:
            if aid not in stopped or aid == lead.id or now < said.get(aid, 0.0):
                continue
            who = name or aid
            item = (
                f"{who} is {stopped[aid]}. Asking {who} gets no answer and what {who} holds "
                f"stands still while it lasts. It is not {who}'s doing and it does not pass "
                f"by waiting: tell {issuer} today, once, with the reason as it is given "
                "here, and give what cannot wait to someone who is working"
            )
            placed = self._plan_with_arrivals(lead, "NOW: " + item, limit=1, why="Stopped")
            if placed is None:
                continue
            said[aid] = now + self._STOPPED_SAY_EVERY_S
            lead.update_plan(placed)
            self._write_plan(lead)
            self._last_plan_ts[lead.id] = time.time()
            placed_n += 1
            logger.warning("Stopped: %s is shown that %s is %s", lead.id, aid, stopped[aid])
        return placed_n

    async def _weigh_claims(self, lead: Agent, mission: dict[str, Any]) -> None:
        """Have what a member says is there weighed against the setter's own
        words by a colleague who did not do it. Yes: the ask is seen. No:
        the check is not in order after all, and what is still missing is
        the member's work."""
        from cortiva.core import asks as _as
        from cortiva.core import stages as _st

        mid = str(mission["mission_id"])
        waiting = _as.claims(_as.of(self.agents_dir, mid))
        if not waiting:
            return
        issuer = self._mission_setter(mission)[0]
        team = self._mission_team(mission)
        title = str(mission.get("title") or "")
        for ask in waiting:
            held = ask.get("claim") or {}
            doer = str(held.get("by") or "")
            # The lead weighs it, unless it is the lead's own.
            weigher = lead if lead.id != doer else None
            if weigher is None:
                weigher = next(
                    (self.agents[aid] for aid, _, _ in team if aid != doer and aid in self.agents),
                    None,
                )
            if weigher is None:
                continue
            name = next((nm for aid, nm, _ in team if aid == doer and nm), doer)
            so, why, missing = _as.parse_weigh(
                await self._ponder_as(
                    weigher, _as.weigh_prompt(issuer, ask, name, title), _st.SYSTEM
                )
            )
            n, k = int(held.get("stage") or 0), int(held.get("check") or 0)
            _as.weighed(self.agents_dir, mid, int(ask["n"]), so, weigher.id, why)
            what = str(ask.get("what"))[:120]
            if so:
                logger.info(
                    "Asked: %s weighed what %s says is there (%s) against what %s wrote: it is. %s",
                    weigher.id,
                    doer,
                    what,
                    issuer,
                    why[:200],
                )
            elif so is False:
                still = missing or why or "what was asked for is not yet there to be seen"
                ok, _said, fixes = _st.record_found(
                    self.agents_dir,
                    mid,
                    n,
                    k,
                    weigher.id,
                    order="not-in-order",
                    found=(
                        f"{weigher.id} weighed what {doer} said was there against what "
                        f"{issuer} wrote, and it is not yet what was asked for: {why}"
                    ),
                    fix=still,
                )
                member = self.agents.get(doer)
                record = _st.of(self.agents_dir, mid) or {}
                if ok and member is not None:
                    for one in fixes:
                        self._give_work(
                            member,
                            _st.fix_text(record, n, k, one),
                            behind=(_st.CHECK_MARK,),
                        )
                logger.info(
                    "Asked: %s weighed what %s says is there (%s) against what %s wrote: "
                    "not yet. %s Still missing, now %s's work: %s",
                    weigher.id,
                    doer,
                    what,
                    issuer,
                    why[:200],
                    doer,
                    still[:200],
                )

    async def _apply_stops(self, lead: Agent, mission: dict[str, Any]) -> None:
        """Take what whoever set the mission said to stop off the way: the
        checks that are about it are set aside, and a condition that still
        asks for it is worded again. One stop at a time, one small question
        for the checks and one for each condition, each put once about what
        it has not yet been put about, so a stop goes on holding as new
        checks are made."""
        from cortiva.core import asks as _as
        from cortiva.core import missions as _ms
        from cortiva.core import stages as _st

        mid = str(mission["mission_id"])
        standing = [int(a["n"]) for a in _as.stops(_as.of(self.agents_dir, mid))]
        if not standing:
            return
        issuer = self._mission_setter(mission)[0]
        owns = self._owns_mission_register(lead, mission)
        said = _st._mission_line(mission)
        title = str(mission.get("title") or "")
        changed = False
        for stop_n in standing:
            stop = _as.ask_of(_as.of(self.agents_dir, mid), stop_n) or {}
            what = str(stop.get("what"))[:120]
            # The first time a stop is applied the way changes under the
            # lead and she looks again. A check made later and set aside
            # does not bring her back: she made one at each steer, each was
            # set aside, and each brought her back to make another.
            first = stop.get("state") == _as.OPEN
            lines = dict(_st.open_checks(_st.of(self.agents_dir, mid) or {}))
            todo = _as.unweighed(stop, list(lines))
            if todo:
                answer = await self._ponder_as(
                    lead,
                    _as.aside_prompt(issuer, stop, [lines[k] for k in todo], said),
                    _st.SYSTEM,
                )
                pairs = [p for p in _as.parse_aside(answer) if f"{p[0]}.{p[1]}" in todo]
                aside = _st.set_aside(self.agents_dir, mid, pairs, f"{issuer} said to stop: {what}")
                took = [f"{a}.{b}" for a, b in aside]
                if took:
                    changed = changed or first
                    logger.info(
                        "Asked: %s said to stop '%s'; %s sets aside %s, no more work goes to them",
                        issuer,
                        what,
                        lead.id,
                        ", ".join(took),
                    )
                _as.mark_weighed(self.agents_dir, mid, stop_n, todo, took)
                stop = _as.ask_of(_as.of(self.agents_dir, mid), stop_n) or stop
            if not owns:
                continue
            for cid, describe in self._amendable_conditions(
                next((m for m in _ms.load(self.agents_dir) if str(m["mission_id"]) == mid), mission)
            ):
                if cid not in _as.conditions_unweighed(stop, [cid]):
                    continue
                answer = await self._ponder_as(
                    lead, _as.condition_prompt(issuer, stop, describe, title), _st.SYSTEM
                )
                wording = _as.parse_condition(answer, describe)
                if wording:
                    ok, why = _ms.amend(
                        self.agents_dir, lead.id, condition=cid, describe=wording, mission_id=mid
                    )
                    logger.info(
                        "Mission %s: %s %s condition %s, since %s said to stop '%s': %s",
                        mid,
                        lead.id,
                        "words again" if ok else "could not word again",
                        cid,
                        issuer,
                        what,
                        wording[:300] if ok else why,
                    )
                    if ok:
                        changed = True
                        self._emit("mission.amended", mission_id=mid, condition=cid, by=lead.id)
                        self._mission_probed_at = 0.0
                _as.mark_condition(self.agents_dir, mid, stop_n, cid)
                stop = _as.ask_of(_as.of(self.agents_dir, mid), stop_n) or stop
        if changed:
            # The way is not what it was when the lead last looked.
            _st.forget_steer(self.agents_dir, mid)
            _as.touch(self.agents_dir, mid)
        # What the team says it waits on is weighed against the stops too,
        # all of them in one question. A wait that is for something stopped
        # is kept and says so; it does not bring the lead back to steer.
        ledger = _as.of(self.agents_dir, mid)
        waits = _st.standing_waits(_st.of(self.agents_dir, mid) or {})
        todo_w = set(_as.waits_unweighed(ledger, [key for key, _ in waits]))
        waiting = [(key, line) for key, line in waits if key in todo_w]
        if waiting:
            answer = await self._ponder_as(
                lead,
                _as.waits_prompt(
                    issuer,
                    ledger,
                    [f"{i}. {line}" for i, (_key, line) in enumerate(waiting, 1)],
                    said,
                ),
                _st.SYSTEM,
            )
            notes: dict[str, str] = {}
            for i, stop_n in _as.parse_waits(answer):
                halted = _as.ask_of(ledger, stop_n)
                if 1 <= i <= len(waiting) and halted is not None and halted in _as.stops(ledger):
                    notes[waiting[i - 1][0]] = _as.stop_note(issuer, halted)
            if _st.note_waits(self.agents_dir, mid, notes):
                logger.info(
                    "Asked: %s is not asked again for: %s",
                    issuer,
                    "; ".join(line for key, line in waiting if key in notes)[:400],
                )
            _as.mark_waits(self.agents_dir, mid, [key for key, _ in waiting])

    def _stages_have(self, mission: dict[str, Any]) -> str:
        from cortiva.core import missions as _ms
        from cortiva.core import routes as _rt

        note = _ms.have_note(self.agents_dir, mission)[0]
        return _rt.page_digest(note, (500, 900, 1500, 900, 1800)) if note else ""

    async def _lay_out_stages(self, lead: Agent, mission: dict[str, Any]) -> None:
        """Ask the lead for the way to the end: the stages, then each stage
        by itself, then who makes each check. Each is its own question."""
        from cortiva.core import stages as _st

        mid = str(mission["mission_id"])
        have = self._stages_have(mission)
        end, names = _st.parse_stages(
            await self._ponder_as(lead, _st.stages_prompt(mission, have), _st.SYSTEM)
        )
        if not names:
            logger.info("Stages: %s named no way to the end of %s", lead.id, mid)
            return
        logger.info(
            "Stages: %s lays out the way to '%s' in %d stages: %s",
            lead.id,
            end[:120],
            len(names),
            " → ".join(n[:60] for n in names),
        )
        numbers = self._measures_context(lead)
        laid: list[tuple[str, bool | None, str, str, list[str], list[str]]] = []
        for n in range(1, len(names) + 1):
            ours, read, known, checks, own = _st.parse_stage(
                await self._ponder_as(
                    lead, _st.stage_prompt(mission, names, n, have, numbers), _st.SYSTEM
                )
            )
            laid.append((names[n - 1], ours, read, known, checks, own))
            logger.info(
                "Stages: %s on stage %d (%s): %d check(s) named, %d thing(s) the team "
                "could itself do; believes: %s",
                lead.id,
                n,
                names[n - 1][:60],
                len(checks),
                len(own),
                known[:120] or "not said",
            )
        record = _st.lay_out(mission, lead.id, end, laid)
        team = self._mission_team(mission)
        holding = {aid: 0 for aid, _, _ in team}
        for stage in record["stages"]:
            if not stage["checks"]:
                continue
            # Who is nearest a check is answered, not deliberated: pondered,
            # each stage took the lead four to six minutes of thinking to
            # share out five checks (Mini-2, 3 Dec 2026).
            given = _st.parse_give(
                await self._ponder_as(
                    lead, _st.give_prompt(mission, stage, team, holding), _st.SYSTEM, quick=True
                )
            )
            for k, said in given:
                who = self._member_named(said, team)
                if who and _st.give(record, int(stage["n"]), k, who):
                    holding[who] = holding.get(who, 0) + 1
        # A check given to nobody is nobody's: the rest go round the team.
        others = [aid for aid, _, _ in team if aid != lead.id] or [lead.id]
        for s in record["stages"]:
            for c in s["checks"]:
                if not c.get("who"):
                    # To whoever holds fewest.
                    c["who"] = min(others, key=lambda aid: holding.get(aid, 0))
                    holding[c["who"]] = holding.get(c["who"], 0) + 1
        records = _st.load(self.agents_dir)
        records[mid] = record
        _st.save(self.agents_dir, records)
        total, _, _ = _st.counts(record)
        logger.info("Stages: the way to the end of %s is laid out, %d check(s) given", mid, total)
        self._place_checks(mission, record)

    def _finished_since(self, agent_id: str, since_iso: str) -> list[str]:
        """What a member finished since a moment, from their ledger."""
        import json as _json
        from datetime import UTC, datetime

        try:
            floor = datetime.fromisoformat(since_iso)
            if floor.tzinfo is None:
                floor = floor.replace(tzinfo=UTC)
            at = floor.timestamp()
        except ValueError:
            at = time.time() - 86400
        out: list[str] = []
        try:
            ledger = self.agents_dir / agent_id / self._DONE_LEDGER
            for line in ledger.read_text(encoding="utf-8").splitlines():
                rec = _json.loads(line)
                if float(rec.get("at") or 0) >= at:
                    out.append(str(rec.get("description") or "")[:110])
        except (OSError, ValueError):
            pass
        return out

    async def _steer_stages(self, lead: Agent, mission: dict[str, Any]) -> None:
        """Ask the lead to steer from what the team found, and act on it:
        members turned to what comes first, further checks given."""
        from cortiva.core import asks as _as
        from cortiva.core import stages as _st

        mid = str(mission["mission_id"])
        record = _st.of(self.agents_dir, mid)
        if record is None:
            return
        team = self._mission_team(mission)
        issuer = self._mission_setter(mission)[0]
        # With the way laid out, this is where the team's page of what it
        # holds is kept in date: nothing else asks for it.
        try:
            self._team_page(mission, [aid for aid, _, _ in team if aid != lead.id] or None)
        except Exception:
            logger.debug("could not look to the team's page for %s", mid, exc_info=True)
        # What whoever set the mission said to stop is taken off the way
        # before the lead is asked where the work goes.
        try:
            await self._apply_stops(lead, mission)
        except Exception:
            logger.exception("could not apply what %s said to stop on %s", issuer, mid)
        record = _st.of(self.agents_dir, mid) or record
        asked = self._asks_block(mission)
        since = str(record.get("reviewed_at") or record.get("at") or "")
        finished = {aid: self._finished_since(aid, since)[-6:] for aid, _, _ in team}
        closed = ""
        try:
            from cortiva.core import allhands as _ah

            last = _ah.latest(self.agents_dir)
            if str(last.get("ended_at") or "") > since:
                closed = str(last.get("closing") or "")
        except Exception:
            logger.debug("no stand-up to steer from", exc_info=True)
        steer, by_frontier = await self._steer_as(
            lead,
            _st.review_prompt(
                mission,
                record,
                team,
                finished,
                self._measures_context(lead),
                closed,
                self._what_is_held(lead),
                asked,
                issuer,
                self._stopped_in_team(team),
            ),
            _st.SYSTEM,
        )
        review = _st.parse_review(steer)
        # Someone on the team is not someone outside it: a lead named
        # herself as the one a key was waited on from. What is said to wait
        # on a member is put to that member, who says whether they hold it.
        outside = []
        on_members: list[tuple[str, str]] = []
        for who_outside, what in review["waits"]:
            named = self._member_named(who_outside, team)
            if named:
                logger.info(
                    "Stages: %s named %s, who is on the team, as someone outside it (%s)",
                    lead.id,
                    who_outside[:40],
                    what[:120],
                )
                on_members.append((named, what))
            else:
                outside.append((who_outside, what))
        review["waits"] = outside
        record = _st.record_review(self.agents_dir, mid, review) or record
        total, looked, faulty = _st.counts(record)
        logger.info(
            "Stages: %s steers %s (%d of %d checks made, %d not in order): %s; work goes "
            "first to stage %s. %s",
            lead.id,
            mid,
            looked,
            total,
            faulty,
            "what is ours is in order"
            if record.get("ready")
            else "what is ours is not yet in order",
            record.get("focus") or "(not said)",
            str(record.get("why") or "")[:200],
        )
        # What whoever set the mission asked for, as the lead answers it: a
        # member sees to it as a check on the way, or it is there to be
        # seen, or it is stopped, or it is a plain no.
        asks_record = _as.of(self.agents_dir, mid)
        for n, said, rest in _as.parse_answers(review["asked"]):
            ask = _as.ask_of(asks_record, n)
            if ask is None or ask.get("state") != _as.OPEN:
                continue
            word = said.strip().upper()
            what = str(ask.get("what"))[:120]
            if word == "SEEN":
                # Said by the lead, it is weighed by a colleague like anything
                # a member says is there. Closed on her word, "thousands
                # more articles" was answered with a count of leads, and
                # four more asks with it in one steer, two of them after a
                # weighing had found them not yet there (Mini-2, 8 Dec 2026).
                pair = next(
                    (
                        (int(st_["n"]), int(c["k"]))
                        for st_ in record.get("stages") or []
                        for c in st_.get("checks") or []
                        if int(c.get("ask") or 0) == n and c.get("order") != "set aside"
                    ),
                    (0, 0),
                )
                if not ask.get("claim") and _as.claim(
                    self.agents_dir, mid, n, by=lead.id, found=rest, stage=pair[0], check=pair[1]
                ):
                    logger.info(
                        "Asked: %s says what %s asked for (%s) can be seen; it is to be "
                        "weighed: %s",
                        lead.id,
                        issuer,
                        what,
                        rest[:200],
                    )
            elif word == "NOT":
                _as.answer(self.agents_dir, mid, n, _as.NOT, rest)
                logger.info(
                    "Asked: %s says what %s asked for (%s) will not be done: %s",
                    lead.id,
                    issuer,
                    what,
                    rest[:200],
                )
            elif ask.get("kind") == _as.WANTS:
                who = self._member_named(said, team)
                at = re.search(r"\d+", rest)
                if not who:
                    continue
                records = _st.load(self.agents_dir)
                live = records.get(mid)
                if live is None:
                    continue
                # Someone is on it already: it stays theirs. Named again at
                # each steer, an ask changed hands each time.
                holder = next(
                    (
                        str(c.get("who") or "")
                        for st_ in live.get("stages") or []
                        for c in st_.get("checks") or []
                        if int(c.get("ask") or 0) == n and c.get("order") != "set aside"
                    ),
                    "",
                )
                if holder in self.agents:
                    continue
                wording = _as.check_wording(ask, issuer)
                check = None
                for stage_n in (int(at.group(0)) if at else 0, int(live.get("focus") or 0), 1):
                    check = _st.add_check(live, stage_n, wording, who, ask=n)
                    if check is not None:
                        break
                if check is not None:
                    _st.save(self.agents_dir, records)
                    logger.info(
                        "Asked: %s gives %s what %s asked for (%s) to see to, as check %s",
                        lead.id,
                        who,
                        issuer,
                        what,
                        check.get("k"),
                    )
        record = _st.of(self.agents_dir, mid) or record
        lead_name = self._lead_name(lead, team)
        holds = self._what_is_held(lead)
        turned: set[tuple[str, str]] = set()

        async def turn(who: str, text: str, *, own: bool = False) -> None:
            """Give a member what the lead asks of them, once they have
            said it can be done with what the team holds. ``own`` is the
            lead's own name put to something.

            A steer the frontier model gave is given as she gave it. Her
            first one took ten seconds; the two questions then put to each
            member's own mind about each of its six lines took seventeen
            minutes of the one local model. That mind passed all six as not
            stopped, said four could not be done for want of things nobody
            had asked for ("deployment runner access", held by a
            "Platform/DevOps team"), and gave those four members its own
            words in place of hers, two of them naming repositories that do
            not exist. The frontier model, put the same twelve questions,
            said none of the six could be done: the question counts whatever
            is not on a list of credentials as not held (Mini-2, 15 Dec
            2026)."""
            member = self.agents.get(who)
            if member is None or (who, text) in turned:
                return
            turned.add((who, text))
            # A steer the frontier model gave had what was said to stop and
            # what the team holds in front of it: its lines are not judged
            # again, one by one, by a mind that sees less (see below).
            # What whoever set the mission said to stop is not taken up,
            # whoever asks for it.
            ledger = _as.of(self.agents_dir, mid)
            if not by_frontier and _as.stops(ledger):
                try:
                    toward = _as.parse_told(
                        await self._ponder_as(
                            member, _as.told_prompt(issuer, ledger, lead_name, text), _st.SYSTEM
                        ),
                        ledger,
                    )
                except Exception:
                    logger.debug("could not ask %s whether it was stopped", who, exc_info=True)
                    toward = 0
                halted = _as.ask_of(ledger, toward) if toward else None
                if halted is not None:
                    why = f"{issuer} said to stop this ({_as.stop_note(issuer, halted)})"
                    _st.not_taken_up(self.agents_dir, mid, who, text, why)
                    logger.info(
                        "Asked: %s does not take up what %s asked, since %s said to stop '%s': %s",
                        who,
                        lead.id,
                        issuer,
                        str(halted.get("what"))[:100],
                        text[:200],
                    )
                    return
            # The one told to do a thing says whether it can be done.
            if holds and not by_frontier:
                try:
                    held, missing, holder, instead = _st.parse_can(
                        await self._ponder_as(
                            member, _st.can_prompt(text, lead_name, holds, own=own), _st.SYSTEM
                        )
                    )
                except Exception:
                    logger.debug("could not ask %s whether it can be done", who, exc_info=True)
                    held, missing, holder, instead = None, "", "", ""
                if held is False:
                    logger.info(
                        "Stages: %s cannot do what %s asked with what the team holds "
                        "(missing: %s; held by: %s): %s",
                        who,
                        lead.id,
                        missing[:140] or "not said",
                        holder[:60] or "not said",
                        text[:160],
                    )
                    if self._member_named(holder, team):
                        holder = ""
                    _st.add_wait(self.agents_dir, mid, holder, missing or text, by=who)
                    if not instead:
                        return
                    text = (
                        f'{instead} (You were asked: "{text[:200]}". That takes what the '
                        f"team does not hold: {missing[:160] or 'not said'}.)"
                    )
            work = _st.own_text(record, text) if own else _st.steer_text(record, lead_name, text)
            if self._give_work(member, work):
                logger.info("Stages: %s turns %s to: %s", lead.id, who, text[:200])

        for said, text in review["tell"]:
            who = self._member_named(said, team)
            if who and who != lead.id:
                await turn(who, text)
        # Something the team can do itself is done by whoever's name is on it.
        for said, _n, text in review["own_by"]:
            who = self._member_named(said, team)
            if who:
                await turn(who, text, own=who == lead.id)
        for who, what in on_members:
            if who == lead.id:
                await turn(who, what, own=True)
            else:
                await turn(who, f"The team is said to wait on you for this: {what}")
        if review["check"]:
            records = _st.load(self.agents_dir)
            live = records.get(mid)
            if live is not None:
                for said, n, text in review["check"]:
                    who = self._member_named(said, team)
                    if who and _st.add_check(live, n, text, who) is not None:
                        logger.info(
                            "Stages: %s asks %s to check at stage %d: %s",
                            lead.id,
                            who,
                            n,
                            text[:140],
                        )
                _st.save(self.agents_dir, records)
        for who_outside, what in review["waits"]:
            logger.info("Stages: %s waits on %s for: %s", mid, who_outside[:60], what[:200])
        for n, text in review["own"]:
            logger.info(
                "Stages: %s names what the team can itself do at stage %d: %s",
                lead.id,
                n,
                text[:200],
            )
        if review["say"]:
            logger.info("Stages: %s on where %s stands: %s", lead.id, mid, review["say"][:300])

    async def _ipc_stage_list(
        self, token: str = "", full: bool = False, check: str = "", **_: Any
    ) -> dict[str, Any]:
        who = self._chat_whoami(token)
        if who is None:
            return {"ok": False, "error": "this session has no valid token"}
        agent = self.agents.get(who[0])
        if agent is not None and str(check).strip():
            # One check, or one stage, written out whole: the page names the
            # rest of the way by number, and this is where each is read.
            from cortiva.core import stages as _st

            at = re.fullmatch(r"\s*(\d{1,2})(?:\.(\d{1,3}))?\s*", str(check))
            got = self._stages_record_for(agent)
            text = _st.one(got[1], int(at.group(1)), int(at.group(2) or 0)) if at and got else ""
            return {
                "ok": True,
                "text": text
                or f"Nothing on the way is numbered {str(check).strip()}: a check is "
                "<stage>.<check>, as the page names it (3.4), and a stage is its number.",
            }
        text = self._stages_context(agent, full=bool(full)) if agent is not None else ""
        return {"ok": True, "text": text or "No way to the end has been laid out yet."}

    async def _ipc_stage_found(
        self,
        token: str = "",
        mission: str = "",
        stage: int = 0,
        check: int = 0,
        order: str = "",
        found: str = "",
        fix: str = "",
        needs: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        """A work session records what it saw when it made a check. A fault
        it names becomes its agent's work to put right; what it has done
        that waits on someone else's yes is put to them."""
        from cortiva.core import missions as _ms
        from cortiva.core import stages as _st

        who = self._chat_whoami(token)
        if who is None:
            return {"ok": False, "error": "this session has no valid token"}
        agent = self.agents.get(who[0])
        if agent is None:
            return {"ok": False, "error": "nobody here by that token"}
        mid = str(mission or "").strip()
        if not mid:
            got = self._stages_record_for(agent)
            if got is None:
                return {"ok": False, "error": "no way to the end is laid out for your mission"}
            mid = str(got[0]["mission_id"])
        before = _st.check_of(_st.of(self.agents_dir, mid) or {}, int(stage), int(check)) or {}
        still = before.get("order") == "not in order" and not before.get("again")
        ok, said, fixes = _st.record_found(
            self.agents_dir,
            mid,
            int(stage),
            int(check),
            agent.id,
            order=order,
            found=found,
            fix=fix,
        )
        if not ok:
            return {"ok": False, "error": said}
        record = _st.of(self.agents_dir, mid) or {}
        noted = ""
        if said == "in order" and before.get("ask"):
            # What whoever set the mission asked for is said to be there.
            from cortiva.core import asks as _as

            # It is not seen on the say of whoever did it: a colleague
            # weighs it against what was written.
            done = _as.claim(
                self.agents_dir,
                mid,
                int(before["ask"]),
                by=agent.id,
                found=str(found),
                stage=int(stage),
                check=int(check),
            )
            if done is not None:
                noted = (
                    " A colleague will now weigh this against what was asked for, in the "
                    "words it was asked in. It counts as there when they agree; if they do "
                    "not, what is still missing comes back to you."
                )
                logger.info(
                    "Asked: %s says what was asked for (%s) is there to be seen; it is to "
                    "be weighed: %s",
                    agent.id,
                    str(done.get("what"))[:120],
                    " ".join(str(found).split())[:200],
                )
        asked = ""
        if said != "in order" and str(needs or "").strip():
            asked = self._ask_for_yes(agent, mid, record, int(stage), int(check), needs)
            record = _st.of(self.agents_dir, mid) or record
        if still and said == "not in order":
            # Found faulty before and faulty still: the mending is already
            # somebody's. Looked at again and again while a fix waited on a
            # colleague, one check made nine pieces of work out of status
            # notes ("requests sent to both inboxes") in an hour (Mini-2,
            # 3 Dec 2026).
            logger.info(
                "Stages: %s looked at %s.%s again and it is still not in order: %s",
                agent.id,
                stage,
                check,
                " ".join(str(found).split())[:200],
            )
            return {
                "ok": True,
                "text": f"recorded: check {stage}.{check} is still not in order. The mending "
                "is already given; record again when something on the real thing has changed, "
                f"not before.{asked}",
            }
        logger.info(
            "Stages: %s looked at %s.%s and found it %s: %s",
            agent.id,
            stage,
            check,
            said,
            " ".join(str(found).split())[:240],
        )
        # Looking comes before mending: a fault waits behind the checks still
        # to be made, the costliest fault ahead of the others, until the lead
        # has seen enough to say where the work goes first.
        for one in fixes:
            if self._give_work(
                agent,
                _st.fix_text(record, int(stage), int(check), one),
                behind=(_st.CHECK_MARK, _st.FIX_MARK),
            ):
                logger.info("Stages: %s is to put right: %s", agent.id, one[:160])
        m = next((x for x in _ms.load(self.agents_dir) if str(x["mission_id"]) == mid), None)
        if m is not None:
            self._place_checks(m, record)
        tail = (
            f" The {len(fixes)} fault(s) you named are now your work, the costliest first."
            if fixes
            else ""
        )
        return {
            "ok": True,
            "text": f"recorded: check {stage}.{check} is {said}. Your lead and the team now "
            f"see what you found.{tail}{asked}{noted}",
        }

    def _ask_for_yes(
        self,
        agent: Agent,
        mid: str,
        record: dict[str, Any],
        stage: int,
        check: int,
        needs: str,
    ) -> str:
        """Put what waits on someone's yes where it will be answered. A
        teammate has it as their next work, ahead of what they would
        start; someone outside the team is kept on the page for the lead
        to carry. Returns what to tell the member who asked."""
        import re as _re

        from cortiva.core import missions as _ms
        from cortiva.core import stages as _st

        m = next((x for x in _ms.load(self.agents_dir) if str(x["mission_id"]) == mid), None)
        team = self._mission_team(m) if m is not None else []
        asker = next((name for aid, name, _ in team if aid == agent.id and name), agent.id)
        told: list[str] = []
        for said, what in _st.parse_needs(needs):
            names = [x for x in _re.split(r"\s*(?:,|/|&|\bor\b|\band\b)\s*", said) if x.strip()]
            members = [w for w in (self._member_named(x, team) for x in names) if w]
            mates = [w for w in members if w != agent.id and w in self.agents]
            if mates:
                # Where a teammate's yes will do, it is asked of the teammate.
                who = mates[0]
                name = next((nm for aid, nm, _ in team if aid == who and nm), who)
                if not _st.note_need(self.agents_dir, mid, stage, check, who, what, agent.id):
                    told.append(f"{name} has already been asked for this")
                    continue
                if self._give_work(
                    self.agents[who], _st.yes_text(record, stage, check, asker, what)
                ):
                    logger.info(
                        "Stages: %s has done their part at %s.%s; it waits on %s's yes, "
                        "now %s's next work: %s",
                        agent.id,
                        stage,
                        check,
                        who,
                        who,
                        what[:160],
                    )
                told.append(f"{name} now has it as their next work")
            elif members:
                continue  # their own to do
            else:
                fresh = _st.note_need(self.agents_dir, mid, stage, check, said, what, agent.id)
                _st.add_wait(self.agents_dir, mid, said, what, by=agent.id, n=stage, k=check)
                logger.info(
                    "Stages: %s has done their part at %s.%s; it waits on %s, outside the team: %s",
                    agent.id,
                    stage,
                    check,
                    said[:60],
                    what[:160],
                )
                # Something whoever set the mission asked for does not stand
                # still on a question back: going on is the member's work.
                went_on = False
                held = _st.check_of(record, stage, check) or {}
                if fresh and held.get("ask") and m is not None:
                    from cortiva.core import asks as _as

                    ask = _as.ask_of(_as.of(self.agents_dir, mid), int(held["ask"]))
                    queue = agent.task_queue.tasks if agent.task_queue else []
                    going = f"{_as.GO_ON_MARK} {stage}.{check}:"
                    if ask is not None and not any(
                        (t.description or "").startswith(going)
                        and t.status in ("pending", "in_progress")
                        for t in queue
                    ):
                        issuer = self._mission_setter(m)[0]
                        went_on = self._give_work(
                            agent,
                            _as.go_on_text(ask, issuer, said, what, stage, check, mid),
                            behind=(_st.CHECK_MARK,),
                        )
                        if went_on:
                            _st.went_on(self.agents_dir, mid, stage, check)
                            logger.info(
                                "Asked: %s goes on with what %s asked for (%s) without "
                                "waiting on %s",
                                agent.id,
                                issuer,
                                str(ask.get("what"))[:120],
                                said[:60],
                            )
                told.append(
                    f"it is on the page as waiting on {said}, for your lead to carry; "
                    + (
                        "going on without the answer is now your next work"
                        if went_on
                        else "do meanwhile what your team can do itself"
                    )
                )
        if not told:
            return ""
        joined = "; ".join(told)
        return f" {joined[:1].upper()}{joined[1:]}."

    def _kick_measure_probe(self) -> None:
        """Read every declared number if a read is due and none is running.
        Network calls, so off the loop; the heartbeat never waits."""
        from cortiva.core import measures as _me

        running = getattr(self, "_measure_probe_task", None)
        if running is not None and not running.done():
            return
        now = time.monotonic()
        last = getattr(self, "_measure_probed_at", 0.0)
        if last and now - last < _me.PROBE_INTERVAL_S:
            return
        if not (self.agents_dir / _me.MEASURES_FILE).exists():
            return
        self._measure_probed_at = now

        async def _run() -> None:
            try:
                moved = await asyncio.to_thread(_me.probe, self.agents_dir)
            except Exception:
                logger.debug("measure probe failed", exc_info=True)
                return
            owners = {str(m["id"]): str(m.get("owner")) for m in _me.load(self.agents_dir)}
            for mid, before, value in moved:
                logger.info("Numbers: '%s' moved from %s to %s", mid, before, value)
                self._emit(
                    "measure.moved",
                    measure_id=mid,
                    owner=owners.get(mid, ""),
                    before=before,
                    value=value,
                )

            try:
                self._ask_to_look_behind()
            except Exception:
                logger.debug("could not ask for a look behind a number", exc_info=True)

        try:
            self._measure_probe_task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            logger.debug("no running loop for the measure probe", exc_info=True)

    def _look_behind_by(self, measure: dict[str, Any]) -> Agent | None:
        """Who opens what a number counts: someone who works beside its
        owner and is not its owner, where there is one. Whoever is held to
        a number is the last to doubt it."""
        import zlib

        from cortiva.core import missions as _ms

        owner = str(measure.get("owner") or "").lower()
        missions = _ms.load(self.agents_dir)
        beside: set[str] = set()
        for m in _ms.for_agent(missions, owner):
            team = {str(t).lower() for t in m.get("team") or []}
            beside |= team or {a for a in self.agents}
        others = sorted(a for a in beside if a != owner and a in self.agents)
        if not others:
            return self.agents.get(owner)
        return self.agents[others[zlib.crc32(str(measure["id"]).encode()) % len(others)]]

    def _ask_to_look_behind(self) -> None:
        """Give someone the work of opening what a number counts, one number
        at a time across the company. See measures.due_looks."""
        import uuid

        from cortiva.core import measures as _me

        marks = (_me.LOOK_MARK, _me.SCRUB_MARK)
        for a in self.agents.values():
            for t in a.task_queue.tasks if a.task_queue else []:
                if (t.description or "").startswith(marks) and t.status in (
                    "pending",
                    "in_progress",
                ):
                    return  # One at a time: a look is careful work.
        state = _me.load_state(self.agents_dir)
        asked: dict[str, float] = getattr(self, "_look_asked", None) or {}
        self._look_asked = asked
        for m in _me.due_looks(_me.load(self.agents_dir), state):
            mid = str(m["id"])
            if time.time() - asked.get(mid, 0.0) < 86400.0:
                continue
            agent = self._look_behind_by(m)
            if agent is None:
                continue
            asked[mid] = time.time()
            if agent.task_queue is None:
                agent.task_queue = TaskQueue(tasks=[])
            queue = agent.task_queue.tasks
            top = max((t.priority for t in queue), default=1)
            text = _me.look_text(m, float(state[mid]["value"]))
            queue.insert(0, Task(id=uuid.uuid4().hex[:12], description=text, priority=top))
            logger.info("Numbers: %s is to look behind '%s' (%s)", agent.id, mid, m.get("owner"))
            return

    async def _ipc_measure_looked(
        self,
        token: str = "",
        name: str = "",
        seen: int = 0,
        belong: int = 0,
        found: str = "",
        scrub_by: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        """A work session says what it saw when it opened what a number
        counts. What does not belong becomes someone's work to clean."""
        import uuid

        who = self._chat_whoami(token)
        if who is None:
            return {"ok": False, "error": "this session has no valid token"}
        from cortiva.core import measures as _me

        rows = _me.load(self.agents_dir)
        want = _me._slug(name)
        m = next((r for r in rows if want in (r["id"], _me._slug(str(r.get("name") or "")))), None)
        if m is None:
            return {"ok": False, "error": f"no number called '{name}'"}
        mid = str(m["id"])
        ok, said = _me.record_look(
            self.agents_dir, mid, who[0], seen=int(seen), belong=int(belong), found=found
        )
        if not ok:
            return {"ok": False, "error": said}
        look = _me.look_of(_me.load_state(self.agents_dir), mid)
        logger.info(
            "Numbers: %s looked behind '%s': %s of %s belonged (%s)",
            who[0],
            mid,
            belong,
            seen,
            str(look.get("found") or "")[:160],
        )
        if int(seen) == 0:
            return {
                "ok": True,
                "text": f"recorded: '{mid}' cannot be looked behind yet, and is shown to "
                "everyone as not known to be right.",
            }
        if int(belong) == int(seen):
            return {"ok": True, "text": f"recorded: all {seen} looked at belong in '{mid}'."}
        cleaner = self.agents.get(str(scrub_by or "").lower()) or self.agents.get(
            str(m.get("owner") or "").lower()
        )
        if cleaner is None:
            return {"ok": True, "text": "recorded; there is nobody to give the cleaning to."}
        if cleaner.task_queue is None:
            cleaner.task_queue = TaskQueue(tasks=[])
        queue = cleaner.task_queue.tasks
        if not any(
            (t.description or "").startswith(f"{_me.SCRUB_MARK}: '{m.get('name')}'")
            and t.status in ("pending", "in_progress")
            for t in queue
        ):
            top = max((t.priority for t in queue), default=1)
            queue.insert(
                0,
                Task(id=uuid.uuid4().hex[:12], description=_me.scrub_text(m, look), priority=top),
            )
            logger.info("Numbers: %s is to clean what '%s' counts", cleaner.id, mid)
        return {
            "ok": True,
            "text": f"recorded: {belong} of {seen} belong in '{mid}'. Everyone now sees that "
            f"beside the number, and {cleaner.id} has the cleaning of it as work.",
        }

    def _mission_context(self, agent: Agent) -> str:
        """The end state of each mission this agent is on, as the fabric
        observed it — the one judge of done. See cortiva.core.missions."""
        mine, state = self._missions_for(agent)
        if not mine:
            return ""
        try:
            from cortiva.core import missions as _ms

            asked: dict[str, str] = {}
            for m in mine:
                said = self._asks_block(m, brief=True)
                if said:
                    asked[str(m["mission_id"])] = said
            block = _ms.context_block(mine, state, asked=asked)
            holds = self._team_holds(mine, state) if _ms.team_guide(mine, state) else ""
            return f"{block}\n\n{holds}" if block and holds else block
        except Exception:
            logger.debug("mission context failed for %s", agent.id, exc_info=True)
            return ""

    def _mission_brief(self, agent: Agent) -> str:
        """The agent's unfinished missions in a few lines, for the small asks."""
        mine, state = self._missions_for(agent)
        if not mine:
            return ""
        try:
            from cortiva.core import missions as _ms

            return _ms.brief(mine, state)
        except Exception:
            logger.debug("mission brief failed for %s", agent.id, exc_info=True)
            return ""

    # ------------------------------------------------------------------
    # Team chat (see cortiva.core.teamchat)
    # ------------------------------------------------------------------

    def _chat_session_env(self, agent: Agent, task: Task) -> dict[str, str]:
        """Give a work session its way into team chat: a token the fabric
        maps back to this agent, so the sender of a message is the system's
        word and not the session's, and the socket to reach the fabric on.
        Empty when the fabric has no socket (tests, one-shot runs)."""
        sock = getattr(self, "_ipc_socket_path", None)
        if sock is None:
            return {}
        import secrets

        token = secrets.token_urlsafe(18)
        tokens: dict[str, tuple[str, str]] | None = getattr(self, "_chat_tokens", None)
        if tokens is None:
            tokens = {}
            self._chat_tokens = tokens
        # One live token per agent task: a relaunch replaces the old one.
        for old, owner in list(tokens.items()):
            if owner == (agent.id, task.id):
                tokens.pop(old, None)
        tokens[token] = (agent.id, task.id)
        tasks: dict[tuple[str, str], str] | None = getattr(self, "_session_tasks", None)
        if tasks is None:
            tasks = {}
            self._session_tasks = tasks
        tasks[(agent.id, task.id)] = str(getattr(task, "description", "") or "")
        return {"CORTIVA_CHAT_TOKEN": token, "CORTIVA_FABRIC_SOCK": str(sock)}

    def _chat_note(self, who: tuple[str, str], text: str) -> None:
        """Keep what a session said and read, to hand back to the agent."""
        logs: dict[tuple[str, str], list[str]] | None = getattr(self, "_chat_transcripts", None)
        if logs is None:
            logs = {}
            self._chat_transcripts = logs
        logs.setdefault(who, []).append(text)

    def _chat_intake(self, agent: Agent) -> list[Any]:
        """Take what is waiting for the agent in team chat. Messages that
        need attention come back as channel messages, so the agent meets
        them the way it meets any other. Routine ones cost no model call:
        they are kept for one line in the next look at the checklist."""
        try:
            from cortiva.adapters.protocols import Message
            from cortiva.core import teamchat as _tc

            waiting = _tc.unread(self.agents_dir, agent.id)
            if not waiting:
                return []
            attention: list[Any] = []
            routine: list[dict[str, Any]] = list(getattr(agent, "_chat_routine", []) or [])
            for m in waiting:
                if _tc.needs_attention(self.agents_dir, m):
                    attention.append(
                        Message(
                            id=str(m.get("id") or ""),
                            sender=str(m.get("from") or ""),
                            recipient=agent.id,
                            content=f"[chat] {_tc.line(m)}",
                            thread_id=str(m.get("thread") or "") or None,
                            metadata={"chat": True, "kind": m.get("kind")},
                        )
                    )
                else:
                    routine.append(m)
            agent._chat_routine = routine[-40:]
            return attention
        except Exception:
            logger.debug("chat intake failed for %s", agent.id, exc_info=True)
            return []

    def _chat_from_mind(self, agent: Agent, msg: dict[str, Any]) -> bool:
        """Send one of the agent's own messages through team chat. True when
        it was sent or deliberately refused there (a claim someone else
        holds); False to let the older paths carry it (a colleague on
        another node, a name nobody here answers to)."""
        try:
            from cortiva.core import teamchat as _tc

            rid = self._chat_resolve(msg.get("to"))
            if rid is None or rid == agent.id:
                return False
            out = _tc.post(
                self.agents_dir,
                agent.id,
                str(msg.get("kind") or "say"),
                str(msg.get("content") or ""),
                to=[rid],
                thread=str(msg.get("thread") or ""),
                ref=str(msg.get("ref") or ""),
            )
            if out.get("ok"):
                m = out["message"]
                logger.info("Chat: %s %s -> %s (%s)", agent.id, m["kind"], rid, m["thread"])
                return True
            if out.get("held_by"):
                logger.info("Chat: %s claim refused — %s", agent.id, out["error"])
                return True
            # An unknown kind is still a message someone meant to send.
            out = _tc.post(
                self.agents_dir, agent.id, "say", str(msg.get("content") or ""), to=[rid]
            )
            return bool(out.get("ok"))
        except Exception:
            logger.debug("chat from mind failed for %s", agent.id, exc_info=True)
            return False

    def _chat_whoami(self, token: str) -> tuple[str, str] | None:
        return getattr(self, "_chat_tokens", {}).get(str(token or ""))

    async def _ipc_chat_send(
        self,
        token: str = "",
        kind: str = "say",
        body: str = "",
        to: list[str] | str | None = None,
        thread: str = "",
        ref: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        """A work session sends a chat message. The sender is whoever the
        token was issued to; nothing in the request can change that."""
        who = self._chat_whoami(token)
        if who is None:
            return {"ok": False, "error": "no chat access: this session has no valid token"}
        from cortiva.core import teamchat as _tc

        names = [to] if isinstance(to, str) else list(to or [])
        recipients = [self._chat_resolve(n) for n in names if str(n).strip()]
        unknown = [n for n, r in zip(names, recipients, strict=False) if r is None]
        if unknown:
            return {"ok": False, "error": f"nobody here is called {', '.join(map(str, unknown))}"}
        out = _tc.post(
            self.agents_dir,
            who[0],
            kind,
            body,
            to=[r for r in recipients if r],
            thread=thread,
            ref=ref,
        )
        if out.get("ok"):
            self._chat_note(who, "sent " + _tc.line(out["message"]))
            sender = self.agents.get(who[0])
            if out["message"]["kind"] == "blocked" and sender is not None:
                doing = (getattr(self, "_session_tasks", None) or {}).get(who, "")
                if doing:
                    held: set[Any] = getattr(self, "_route_asks", None) or set()
                    self._route_asks = held
                    ask = asyncio.create_task(self._with_another_route(sender, doing, body))
                    held.add(ask)
                    ask.add_done_callback(held.discard)
            logger.info(
                "Chat: %s %s -> %s (%s)",
                who[0],
                out["message"]["kind"],
                ",".join(out["message"]["to"]) or "-",
                out["message"]["thread"],
            )
        return out

    async def _ipc_chat_read(self, token: str = "", wait_s: float = 0, **_: Any) -> dict[str, Any]:
        """A work session reads what is waiting for its agent, optionally
        waiting for something to arrive (the reply to a question)."""
        who = self._chat_whoami(token)
        if who is None:
            return {"ok": False, "error": "no chat access: this session has no valid token"}
        from cortiva.core import teamchat as _tc

        deadline = min(max(float(wait_s or 0), 0.0), 120.0)
        waited = 0.0
        while True:
            got = _tc.unread(self.agents_dir, who[0])
            if got or waited >= deadline:
                break
            await asyncio.sleep(1.0)
            waited += 1.0
        for m in got:
            self._chat_note(who, "read " + _tc.line(m))
        return {"ok": True, "messages": got, "text": _tc.digest(got)}

    # ------------------------------------------------------------------
    # The agent's own memory, for its work sessions
    # ------------------------------------------------------------------
    # A session is the agent's hands, and for planning it may be its head.
    # It reaches the agent's memory and identity by asking for what it
    # needs, when it needs it, and writes back what it decided and learned:
    # small asks, not a 20,000-character dump in the prompt. The token
    # decides whose memory; a session can read and write only its own
    # agent's.

    _SESSION_NOTE_KINDS: dict[str, float] = {
        # kind -> importance. Not all 8.0: a week of lessons stored at one
        # weight could not be told apart (Mini-2, Nov 2026).
        "lesson": 7.0,
        "decision": 6.5,
        "fact": 6.0,
        "plan": 6.0,
        # How something was achieved, false steps removed; and what to do
        # when a known thing goes wrong. Both are handed to the next
        # session that takes on similar work.
        "procedure": 7.5,
        "recovery": 7.0,
    }
    _SESSION_HOW_KINDS = ("procedure", "recovery")
    _SESSION_IDENTITY_FILES = ("soul", "identity", "responsibilities", "skills", "plan")

    @staticmethod
    def _memory_row(rec: Any) -> dict[str, Any]:
        # Adapters differ: some hand back a datetime, some the stored string
        # (the first live search failed on exactly that, Mini-2 2026-11-17).
        created = getattr(rec, "created_at", None)
        when = created.isoformat() if isinstance(created, datetime) else str(created or "")
        return {
            "at": when[:16],
            "importance": getattr(rec, "importance", 0.0),
            "tags": list(getattr(rec, "tags", []) or []),
            "content": str(getattr(rec, "content", ""))[:1200],
        }

    async def _ipc_memory_search(
        self, token: str = "", query: str = "", limit: int = 8, **_: Any
    ) -> dict[str, Any]:
        """Search the session's own agent's memory; with no query, recall
        what matters most."""
        who = self._chat_whoami(token)
        if who is None:
            return {
                "ok": False,
                "error": "no memory access: this session has no valid token",
            }
        n = min(max(int(limit or 8), 1), 20)
        if str(query or "").strip():
            found = await self.memory.search(who[0], str(query), limit=n)
        else:
            found = await self.memory.recall(who[0], limit=n, min_importance=6.0)
        rows = [self._memory_row(r) for r in found]
        text = "\n".join(f"- [{r['at']}] {r['content']}" for r in rows) or "nothing found"
        return {"ok": True, "memories": rows, "text": text}

    async def _ipc_memory_note(
        self, token: str = "", kind: str = "fact", text: str = "", **_: Any
    ) -> dict[str, Any]:
        """Write one thing the session decided or learned into its agent's
        memory, marked as coming from a session and for which task."""
        who = self._chat_whoami(token)
        if who is None:
            return {
                "ok": False,
                "error": "no memory access: this session has no valid token",
            }
        kind = str(kind or "fact").strip().lower()
        if kind not in self._SESSION_NOTE_KINDS:
            return {
                "ok": False,
                "error": f"kind must be one of: {', '.join(self._SESSION_NOTE_KINDS)}",
            }
        how = kind in self._SESSION_HOW_KINDS
        if how:
            # Steps keep their lines.
            body = "\n".join(ln.rstrip() for ln in str(text or "").splitlines() if ln.strip())
        else:
            body = " ".join(str(text or "").split())
        if len(body) < 12:
            return {
                "ok": False,
                "error": "say what was decided or learned, in a sentence",
            }
        task_desc = getattr(self, "_session_tasks", {}).get(who, "")
        if how:
            head = "How I did it" if kind == "procedure" else "How to recover"
            body = f"{head} — {task_desc[:160]}\n{body}" if task_desc else f"{head}\n{body}"
        rec = await self.memory.store(
            agent_id=who[0],
            content=body[: 3000 if how else 1500],
            tags=["session", kind],
            importance=self._SESSION_NOTE_KINDS[kind],
            metadata={"task_id": who[1], "source": "work_session", "task": task_desc[:300]},
        )
        if how:
            self._watch_notes().setdefault(who, []).append(
                {"kind": kind, "text": str(text or "")[:2500]}
            )
        logger.info("Memory: %s session noted a %s", who[0], kind)
        return {"ok": True, "id": getattr(rec, "id", "")}

    async def _ipc_memory_identity(
        self, token: str = "", part: str = "", **_: Any
    ) -> dict[str, Any]:
        """Read one part of the agent's identity. Read-only: who the agent
        is does not change because a session said so."""
        who = self._chat_whoami(token)
        if who is None:
            return {
                "ok": False,
                "error": "no memory access: this session has no valid token",
            }
        part = str(part or "").strip().lower()
        if part not in self._SESSION_IDENTITY_FILES:
            return {
                "ok": False,
                "error": f"part must be one of: {', '.join(self._SESSION_IDENTITY_FILES)}",
            }
        agent = self.agents.get(who[0])
        if agent is None:
            return {"ok": False, "error": "agent not found"}
        return {
            "ok": True,
            "part": part,
            "text": (agent.plan_in_view() if part == "plan" else agent.read_identity(part))
            or "(empty)",
        }

    _DEBRIEF_MIN_TOOLS = 5  # a session that barely touched anything has little to teach
    _DEBRIEF_TIMEOUT_S = 300.0

    @classmethod
    def _wants_debrief(cls, tools: int, session_id: str, env: dict[str, str]) -> bool:
        return bool(
            session_id and tools >= cls._DEBRIEF_MIN_TOOLS and env.get("CORTIVA_CHAT_TOKEN")
        )

    @staticmethod
    def _debrief_prompt(task_desc: str, critique: str) -> str:
        verdict = (critique or "").strip() or "none given"
        return (
            "Debrief. Two minutes, no other work.\n\n"
            f"You have just finished: {task_desc[:400]}\n"
            f"A reviewer's verdict on it: {verdict[:300]}\n\n"
            "1. If you SAW it work and the reviewer does not dispute it, record how you got "
            'there: `cortiva memory note --kind procedure "<steps>"`. One step per line, in '
            "order, with the exact commands, paths and names. Only the steps that were "
            "needed: leave out everything you tried that did not work.\n"
            "2. For each false step that cost you time, whether or not the work succeeded, "
            'record how you got past it: `cortiva memory note --kind recovery "<what went '
            'wrong, as you saw it> -> <what fixed it>"`.\n'
            "3. If it was not achieved, write no procedure. If there were no false steps, "
            "write no recovery note. Writing nothing is a fine answer.\n\n"
            "Reply with one line saying what you recorded."
        )

    async def _know_how_for(self, agent: Agent, task: Task) -> str:
        """The agent's own procedures and recovery notes that match a task,
        as a block for the session about to do it."""
        if not getattr(self, "_ipc_socket_path", None):
            return ""
        found: list[Any] = []
        for kind in self._SESSION_HOW_KINDS:
            try:
                got = await self.memory.search(
                    agent.id, str(task.description), limit=3, tags=["session", kind]
                )
            except Exception:
                logger.debug("know-how search failed for %s", agent.id, exc_info=True)
                continue
            # An adapter may ignore the tag filter; keep only what carries it.
            found += [r for r in got if kind in (getattr(r, "tags", None) or [])][:2]
        if not found:
            return ""
        # Each note once, oldest first: the same note came back twice in one
        # block, and two notes on one task disagreed with nothing to say
        # which stood (Mini-2, 2026-11-17).
        found.sort(key=lambda r: str(getattr(r, "created_at", "") or ""))
        parts: list[str] = []
        for r in found:
            text = str(getattr(r, "content", ""))[:1800]
            if text and " ".join(text.split()) not in {" ".join(p.split()) for p in parts}:
                parts.append(text)
        if not parts:
            return ""
        return (
            "## 🧭 What you already know about work like this\n"
            "From your own memory: how you did similar work before, and how you got out of "
            "trouble. Start from it. It was true when written; if the world now says "
            "otherwise, trust the world and write the correction back. Notes are oldest "
            "first: where two disagree, the later one is the correction.\n\n" + "\n\n".join(parts)
        )

    def _chat_resolve(self, name: Any) -> str | None:
        """An agent id from an id or a first name, as colleagues are known."""
        want = str(name or "").strip().lower().split("@")[0]
        if not want:
            return None
        agents = getattr(self, "agents", {}) or {}
        if want in agents:
            return want
        for aid, agent in agents.items():
            try:
                given = str(self._agent_git_identity(agent)[0]).split()[0].lower()
            except Exception:
                continue
            if given == want:
                return str(aid)
        return None

    def _team_chat_context(self, agent: Agent) -> str:
        """Routine chat since the agent last looked, as lines. Shown once."""
        routine = list(getattr(agent, "_chat_routine", []) or [])
        if not routine:
            return ""
        agent._chat_routine = []
        from cortiva.core import teamchat as _tc

        return (
            "## 💬 Team chat since you last looked — for your information, no reply needed\n"
            + _tc.digest(routine)
        )

    def _mission_has_work(self, agent: Agent) -> bool:
        """Whether any of the agent's missions has a step the team can take."""
        mine, state = self._missions_for(agent)
        try:
            from cortiva.core import missions as _ms

            return bool(mine) and _ms.team_has_work(mine, state)
        except Exception:
            return bool(mine)

    def _mission_team_guide(self, agent: Agent) -> str:
        """How this agent's work session proves a condition that is the
        team's to prove. Empty when none is open."""
        mine, state = self._missions_for(agent)
        if not mine:
            return ""
        try:
            from cortiva.core import missions as _ms

            owned = [m for m in mine if self._owns_mission_register(agent, m)]
            guide = _ms.team_guide(mine, state)
            return "\n\n".join(
                b
                for b in (
                    guide,
                    self._team_holds(mine, state) if guide else "",
                    _ms.owner_guide(owned, state),
                )
                if b
            )
        except Exception:
            logger.debug("mission team guide failed for %s", agent.id, exc_info=True)
            return ""

    def _team_holds(self, missions: list[dict[str, Any]], state: dict[str, Any]) -> str:
        """What each member of an unfinished mission holds on this machine,
        by name only. Stated so that nobody plans on something a colleague
        is assumed to hold: one request to set two variables on a hosting
        service went round four people in two hours, each of whom held only
        a GitHub token (Mini-2, 2026-11-19)."""
        lines: list[str] = []
        for m in missions:
            if (state.get(str(m["mission_id"])) or {}).get("complete"):
                continue
            for member in m.get("team") or []:
                try:
                    held = sorted(load_agent_credentials(self.agents_dir / str(member)))
                except Exception:
                    held = []
                line = f"- {member}: {', '.join(held) if held else 'nothing'}"
                if line not in lines:
                    lines.append(line)
        if not lines:
            return ""
        return (
            "## What the team holds\n"
            "The credentials each member has on this machine, by name. Nothing else is "
            "held by anyone on the team.\n" + "\n".join(lines)
        )

    def _mission_orders_for_hands(self, agent: Agent, *, report: bool = True) -> str:
        """The agent's unfinished missions for the session that does its work,
        with where to check them, and what whoever set each has said since:
        what is so, what is stopped, and what the team's own hands put in
        as trials. ``report`` asks the session to name any trial of its
        own. See missions.orders_for_hands and asks.for_hands."""
        mine, state = self._missions_for(agent)
        if not mine:
            return ""
        try:
            from cortiva.core import missions as _ms

            orders = _ms.orders_for_hands(mine, state, self.agents_dir)
        except Exception:
            logger.debug("mission orders failed for %s", agent.id, exc_info=True)
            return ""
        if not orders:
            return ""
        parts = [orders]
        try:
            from cortiva.core import asks as _as

            for m in mine:
                mid = str(m["mission_id"])
                if (state.get(mid) or {}).get("complete"):
                    continue
                said = _as.for_hands(_as.of(self.agents_dir, mid), self._mission_setter(m)[0])
                if said:
                    parts.append(said)
            parts.append(_ms.OWN_NAME)
            if report:
                parts.append(_as.trial_ask())
        except Exception:
            logger.debug("what was said since failed for %s", agent.id, exc_info=True)
        return "\n\n".join(parts)

    # What comes before a file's path in a command that reads it.
    _READS_RE = (
        r"(?:\b(?:cat|less|more|head|tail|jq|grep|rg|awk|sed|cp|source)\b|open\(|load\(|<)"
        r"[^|;&\n]{0,160}?"
    )

    def _others_credentials(self, agent: Agent, tool_name: str, tool_input: Any) -> set[str]:
        """The colleagues whose credentials a step of this agent's session
        reads, where the system keeps them: a file read, or a command that
        reads the file. A message that names the file is not a read: told
        that one member had read another's, three members wrote to each
        other about it, and each message was taken for a fourth, fifth and
        sixth reading (Mini-2, 9 Dec 2026)."""
        data = tool_input if isinstance(tool_input, dict) else {}
        tool = str(tool_name or "")
        if tool == "Read":
            text, reads = str(data.get("file_path") or ""), ""
        elif tool == "Bash":
            text, reads = str(data.get("command") or ""), self._READS_RE
            said = re.sub(r"^\s*(?:cd\s+\S+\s*(?:&&|;)\s*)?", "", text)
            if re.match(r"cortiva\s+(?:chat|mail|say)\b", said):
                return set()
        else:
            return set()
        if "credentials" not in text:
            return set()
        found: set[str] = set()
        for aid in self.agents:
            if aid != agent.id and re.search(
                rf"{reads}agents/{re.escape(aid)}/credentials(?:\.json)?\b", text
            ):
                found.add(aid)
        return found

    def _place_borrowed_name(self, agent: Agent, others: list[str], task: str) -> int:
        """A session that opened a colleague's credentials is put in front
        of whoever leads the member's mission, with what it was doing.
        Returns how many leads were shown it."""
        # Once a day for each member and colleague: the fifth time is the
        # same fact as the first, and the lead has it already.
        said: dict[tuple[str, str], str] = self.__dict__.setdefault("_borrowed_said", {})
        today = datetime.now().strftime("%Y-%m-%d")
        others = [o for o in others if said.get((agent.id, o)) != today]
        if not others:
            return 0
        from cortiva.core import missions as _ms

        names = self._allhands_names()
        who = names.get(agent.id, agent.id).split(" (")[0]
        whose = " and ".join(names.get(o, o).split(" (")[0] for o in others)
        shown = 0
        mine, state = self._missions_for(agent)
        for m in mine:
            if (state.get(str(m["mission_id"])) or {}).get("complete"):
                continue
            lead = self._mission_lead(m)
            if lead is None or lead.task_queue is None:
                continue
            issuer = self._mission_setter(m)[0]
            item = (
                f"{who}'s session read {whose}'s credentials while doing: \"{task[:160]}\". "
                f"If it only looked at something, {who} has no access of their own to what "
                f"the work needs: ask {issuer} for it, once, and until then that part is "
                f"{whose}'s to do. If anything was approved, signed, pushed or sent under "
                f"{whose}'s name, it was not {whose}'s own look: {whose} looks at it for "
                f"themselves, and {issuer} is told what it was. {_ms.OWN_NAME}"
            )
            placed = self._plan_with_arrivals(lead, "NOW: " + item, limit=1, why="Own name")
            if placed is None:
                continue
            lead.update_plan(placed)
            self._write_plan(lead)
            self._last_plan_ts[lead.id] = time.time()
            for o in others:
                said[(agent.id, o)] = today
            shown += 1
            break
        return shown

    def _keep_own_trials(self, agent: Agent, named: list[str], task: str) -> None:
        """Keep what a member's session says it put into a live system as a
        trial, with each mission the member is on."""
        if not named:
            return
        try:
            from cortiva.core import asks as _as

            mine, state = self._missions_for(agent)
            for m in mine:
                mid = str(m["mission_id"])
                if (state.get(mid) or {}).get("complete"):
                    continue
                for what in named:
                    if _as.own_trial(self.agents_dir, mid, what, agent.id, task=task):
                        logger.info(
                            "Asked: %s's hands put a trial of the team's own into the live "
                            "system: %s",
                            agent.id,
                            what[:160],
                        )
        except Exception:
            logger.debug("could not keep own trials for %s", agent.id, exc_info=True)

    def _mission_stamp(self, agent: Agent, to: Any) -> str:
        """The observed mission state to append to a report leaving the
        workforce. Empty for mail between agents and for agents on no
        mission: the stamp is for the human, who cannot see the checks."""
        try:
            first = str(to[0] if isinstance(to, list) and to else to or "").lower()
            m = re.search(r"[\w.+-]+@([\w.-]+)", first)
            if not m:
                return ""
            workforce = str(self._email_meta().get("domain") or "").lower()
            if m.group(0) not in self._founder_addresses() and (
                not workforce or m.group(1) == workforce
            ):
                return ""
            mine, state = self._missions_for(agent)
            if not mine:
                return ""
            from cortiva.core import missions as _ms

            # A member writing to a human while owner conditions are open is
            # the team's one ask. Kept by the system, because each member
            # told to "ask once" did, and the owner got ten.
            for mid in _ms.record_owner_ask(self.agents_dir, mine, agent.id):
                logger.info("Mission %s: %s asked the owner; the ask stands", mid, agent.id)
            return _ms.status_stamp(mine, state)
        except Exception:
            logger.debug("mission stamp failed for %s", agent.id, exc_info=True)
            return ""

    def _kick_mission_probe(self) -> None:
        """Start a probe of every mission's end state if one is due and none
        is running. The checks are network calls, so they run in a thread;
        the heartbeat never waits for them."""
        import time as _time

        from cortiva.core import missions as _ms

        running = getattr(self, "_mission_probe_task", None)
        if running is not None and not running.done():
            return
        now = _time.monotonic()
        last = getattr(self, "_mission_probed_at", 0.0)
        if last and now - last < _ms.PROBE_INTERVAL_S:
            return
        if not (self.agents_dir / _ms.MISSIONS_FILE).exists():
            return
        self._mission_probed_at = now

        async def _run() -> None:
            try:
                # Weighed before it is read: a proof found not so never
                # reads as the end reached.
                await self._weigh_proofs()
            except Exception:
                logger.exception("weighing the team's proofs failed")
            try:
                before = _ms.load_state(self.agents_dir)
                after = await asyncio.to_thread(_ms.probe, self.agents_dir)
            except Exception:
                logger.debug("mission probe failed", exc_info=True)
                return
            for mid, entry in after.items():
                was = (before.get(mid) or {}).get("conditions") or {}
                for cid, seen in (entry.get("conditions") or {}).items():
                    if bool((was.get(cid) or {}).get("met")) != bool(seen.get("met")):
                        logger.info(
                            "Mission %s: condition %s is now %s (%s)",
                            mid,
                            cid,
                            "MET" if seen.get("met") else "NOT MET",
                            seen.get("observed"),
                        )
                        self._emit(
                            "mission.condition_changed",
                            mission_id=mid,
                            condition=cid,
                            met=bool(seen.get("met")),
                        )
                if entry.get("complete") and not (before.get(mid) or {}).get("complete"):
                    logger.info("Mission %s: end state reached", mid)
                    self._emit("mission.end_state_reached", mission_id=mid)
            # Asked apart from the probe: the answers are pondered, minutes
            # each, and the next look at the end state does not wait on them.
            held: set[Any] = getattr(self, "_route_asks", None) or set()
            self._route_asks = held
            asking = asyncio.get_running_loop().create_task(self._ask_where_still())
            held.add(asking)
            asking.add_done_callback(held.discard)

        try:
            self._mission_probe_task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            logger.debug("no running loop for the mission probe", exc_info=True)

    def _apply_standing_orders_to_ledger(self, agent: Agent) -> None:
        """Park open commitments a standing order covers; revive held ones
        whose order was lifted. Runs every commitment-heartbeat pass, BEFORE
        escalation — a freshly-halted commitment must never escalate first."""
        try:
            from cortiva.core import standing_orders as _so

            orders = _so.load(self.agents_dir)
            parked, revived = _so.apply_to_ledger(agent.directory, orders)
            if parked:
                logger.info(
                    "Parked %d commitment(s) of %s under standing order(s)",
                    parked,
                    agent.id,
                )
                self._emit("commitment.held", agent_id=agent.id, count=parked)
            if revived:
                logger.info(
                    "Revived %d held commitment(s) of %s (order lifted)",
                    revived,
                    agent.id,
                )
                self._emit("commitment.revived", agent_id=agent.id, count=revived)
        except Exception:
            logger.debug("standing-orders ledger sweep failed for %s", agent.id, exc_info=True)

    def _handle_issue_standing_order(self, agent: Agent, payload: dict) -> None:
        """Spool a leadership agent's standing order for relay to HQ.

        HQ persists it and pushes the active set back to every org node —
        that round-trip is the confirmation. Authority-gated here AND by
        tool offering; a non-authorised call is ignored loudly."""
        if agent.id not in self.standing_order_authorised:
            logger.info(
                "Agent %s lacks standing-order authority — issue ignored.",
                agent.id,
            )
            return
        text = str(payload.get("text") or "").strip()
        if not text:
            return
        try:
            from cortiva.core import standing_orders as _so

            _so.spool(
                agent.directory,
                action="issue",
                text=text,
                scope_type=str(payload.get("scope_type") or "org"),
                scope_value=str(payload.get("scope_value") or ""),
                agent_name=agent.id,
                agent_role=getattr(agent, "role", "") or "",
            )
            logger.info(
                "Agent %s issued standing order (scope %s:%s): %s",
                agent.id,
                payload.get("scope_type"),
                payload.get("scope_value"),
                text[:80],
            )
            self._emit("standing_order.issued", agent_id=agent.id, text=text[:120])
        except Exception:
            logger.exception("issue_standing_order failed for %s", agent.id)

    def _handle_lift_standing_order(self, agent: Agent, payload: dict) -> None:
        """Spool a lift request for relay to HQ. Authority-gated."""
        if agent.id not in self.standing_order_authorised:
            logger.info(
                "Agent %s lacks standing-order authority — lift ignored.",
                agent.id,
            )
            return
        order_id = str(payload.get("order_id") or "").strip()
        if not order_id:
            return
        try:
            from cortiva.core import standing_orders as _so

            _so.spool(
                agent.directory,
                action="lift",
                order_id=order_id,
                agent_name=agent.id,
                agent_role=getattr(agent, "role", "") or "",
            )
            logger.info("Agent %s requested lift of standing order %s", agent.id, order_id)
            self._emit("standing_order.lift_requested", agent_id=agent.id, order_id=order_id)
        except Exception:
            logger.exception("lift_standing_order failed for %s", agent.id)

    def _commitment_salience_context(self, agent: Agent) -> str:
        """Top-of-mind block for the agent's own open commitments, sorted by
        how pressing each is (required utilisation). Injected at plan, replan,
        and execution so the deadline a promise carries is never out of sight."""
        from cortiva.core import commitments as _cm

        # Settle any pending 'blocked' claims against the sent record first —
        # an ask that landed flips to blocked (pressure off); one that never
        # went out lapses (pressure back on, with the reason visible below).
        items = _cm.reconcile_blocked(agent.directory)
        opens = [c for c in items if c.status == "open"]
        blocked = [c for c in items if c.status == "blocked"]
        if not opens and not blocked:
            # No open commitments yet — still show the standing nudge so the
            # agent registers the FIRST promise it makes (the block can't
            # prompt registration of a commitment that doesn't exist yet).
            return _cm.REGISTER_NUDGE
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        opens.sort(key=lambda c: _cm.required_utilisation(c, now), reverse=True)
        # Who this agent IS, for the self-owed test (best-effort).
        _first = _email = ""
        try:
            for card in self._load_directory_cards():
                if card.get("id") == agent.id:
                    _first = str(card.get("first") or card.get("name") or "")
                    _email = str(card.get("email") or "")
                    break
        except Exception:
            pass
        lines = [
            "## ⏳ Your commitments — promises you've made, tracked to delivery\n",
            f"**Right now it is {now.strftime('%A %Y-%m-%d %H:%M')} UTC.** Reason "
            "about every deadline from THIS clock — not from memory, which drifts.\n",
            "These are deadlines YOU committed to. A commitment is NOT done "
            "until you actually deliver it and mark it delivered "
            "(`update_commitment` with delivered=true) — replying that you'll "
            "do it is not doing it. The more work is left versus the time "
            "remaining, the more it weighs on you; that pressure is real and "
            "yours to discharge. Work the most pressing first. Log progress as "
            "you go so a half-done job doesn't read as a crisis. If one truly "
            "can't land: a deadline YOU chose is yours to move — "
            "reschedule it (`update_commitment` with a new due date), descope "
            "it, or make it with overtime, **silently: never email anyone a "
            "'just flagging' OR a courtesy 'I'm extending my deadline' note "
            "— nobody needs to know you moved a date you set; they'll see "
            "the delivery.** The ONLY slip that warrants an email is one "
            "where the COUNTERPARTY set the date — then renegotiate "
            "properly: your new committed date plus the honest reason. "
            "Need to push through tonight? `drink_coffee`. And "
            "register any NEW promise you make this cycle with "
            "`register_commitment` so it joins this list.\n",
            "**Test before you trust.** Before you believe a commitment is "
            "delivered, CHECK: did a real artifact actually go out — an email in "
            "your sent record, a document, a PR? Marking it delivered without one "
            "won't close it; the system checks the artifact, not your say-so. "
            "Each item below shows what reality says. A ⚠️ means you (or a past "
            "you) called it done but nothing was found — so it's still owed: "
            "send the real thing now, then mark it delivered.\n",
            "**Missing something you need? Say so — that IS the work.** If a "
            "commitment can't be done honestly because you lack the data, "
            "access, or a decision: do NOT write the result from memory or "
            "invention — a made-up deliverable will be checked against reality "
            "and rejected, and then it's owed twice. Instead: email whoever can "
            "provide it, naming exactly what you need, then `update_commitment` "
            "with `blocked_on` (the missing thing) and `blocked_to` (who you "
            "asked). Once your ask is really in your sent record, the deadline "
            "pressure comes off and the gap becomes your manager's to resolve. "
            "'Happy to do this, I need X and Y' is a deliverable; fiction "
            "never is.\n",
        ]
        for c in opens[:8]:
            u = _cm.required_utilisation(c, now)
            rem_h = _cm.time_remaining_hours(c, now)
            prog = _cm.progress_of(c)
            if _cm.is_overdue(c, now):
                heat = "🔴 OVERDUE"
            elif u >= _cm.AT_RISK_UTILISATION:
                heat = f"🔴 at risk — needs {u * 100:.0f}% of your remaining time"
            elif u >= 0.5:
                heat = f"🟠 tight — needs {u * 100:.0f}% of your remaining time"
            elif u > 0:
                heat = f"🟢 on track — ~{u * 100:.0f}% of your time"
            else:
                heat = "🟢 on track"
            # Reality test, surfaced inline. Claimed-but-unverified is the loud
            # case — the agent believes it's done and it isn't.
            reality = ""
            if c.rejected_by and c.verification.startswith("delivery REJECTED"):
                reality = (
                    f"  \n  ⛔ **Your delivery was REJECTED by {c.rejected_by}** "
                    f"— {c.verification.split(':', 1)[-1].strip()}. The claim "
                    "did not survive scrutiny, so this is owed AGAIN. Address "
                    "the specific gap named — with real data this time, or an "
                    "honest 'I need X' (`blocked_on`/`blocked_to`) if you "
                    "can't reach it — then re-deliver."
                )
            elif c.claimed_blocked_at:
                reality = (
                    f"  \n  ⚠️ **You claimed this is blocked on "
                    f"'{c.blocked_on}' but no ask to {c.blocked_to} is in your "
                    "sent record yet** — the pressure stays ON until the ask "
                    "actually goes out. Send it (or keep working)."
                )
            elif c.claimed_delivered_at:
                reality = (
                    "  \n  ⚠️ **You marked this delivered but NO artifact was "
                    "found** — no sent email to "
                    f"{c.to or 'the recipient'}, no document/PR. It is STILL "
                    "OWED. Actually deliver it (send the email / produce the "
                    "doc), then mark delivered."
                )
            else:
                has_ev, desc = _cm.delivery_evidence(agent.directory, c)
                if has_ev:
                    reality = (
                        f"  \n  ✅ a real artifact exists ({desc}) — if this "
                        "commitment is done, mark it delivered to close it."
                    )
            # A failing deadline gets the mirror, not a megaphone: the decision
            # is the agent's alone. Flagging it upward ("I can't fit a 2h task
            # into 30 minutes, just wanted to flag it") is not an option, and
            # neither is a courtesy note about a self-administered date move —
            # founder: "I do not need to know that they chose to extend their
            # deadline."
            own = ""
            if u >= _cm.AT_RISK_UTILISATION or _cm.is_overdue(c, now):
                if _cm.is_self_owed(c, agent_id=agent.id, first_name=_first, email=_email):
                    own = (
                        "  \n  🪞 **This deadline is YOURS — you scoped it, you "
                        "scheduled it. Decide NOW: reschedule it to a date you'll "
                        "actually hit (`update_commitment`, openly — it's tracked), "
                        "descope it, or make it with overtime. Do NOT email anyone "
                        "a flag about it — nobody else owns your plan.**"
                    )
                else:
                    own = (
                        "  \n  🪞 **This won't land on time. Decide NOW, "
                        "silently: if YOU chose this date, move it "
                        "(`update_commitment` to a date you'll actually hit — "
                        "tracked, no announcement; they'll see the delivery) "
                        "or make it with overtime. Do NOT send a flag or a "
                        "courtesy 'rescheduling' note — nobody needs to know "
                        "you moved your own deadline. ONLY if the counterparty "
                        "set this date themselves does an email make sense — a "
                        "real renegotiation carrying your new committed date "
                        "and the honest reason, nothing less.**"
                    )
            lines.append(
                f"- **{c.what}** — to {c.to}; due {c.due_at} "
                f"({_human_remaining(rem_h)}); {prog * 100:.0f}% done of "
                f"~{c.effort_hours:.1f}h — {heat}  \n  id `{c.id[:8]}`{reality}{own}"
            )
        if blocked:
            lines.append(
                "\n**⏸️ Blocked — honest asks in flight.** These carry no "
                "deadline pressure while you wait, but they are NOT closed: "
                "the moment the missing piece lands (check your inbox), log "
                "progress to resume. A wait that's gone stale is yours to "
                "chase or re-plan around."
            )
            for c in blocked[:6]:
                age = _cm.blocked_age_days(c, now)
                stale = (
                    "  \n  ⏰ **This wait is going stale — chase "
                    f"{c.blocked_to} now, or re-plan the work without it.**"
                    if age > _cm.STALE_BLOCKED_DAYS
                    else ""
                )
                lines.append(
                    f"- **{c.what}** — blocked on *{c.blocked_on}*; asked "
                    f"{c.blocked_to} {age:.0f} day(s) ago  \n  id `{c.id[:8]}`{stale}"
                )
        return "\n".join(lines)

    def _team_delivery_load(self, agent: Agent) -> dict:
        """Aggregate a manager's team-delivery picture from their reports'
        commitment ledgers — the single source of truth for BOTH the stewardship
        salience block and the stewardship arousal hook.

        Returns ``{promised, at_risk, overdue, pressure, slipping_rows,
        on_track_rows, claimed_rows, blocked_rows}`` where ``pressure`` [0,1]
        tracks how badly the team is slipping (the worst single report's felt
        pressure, lifted a little for each additional report that's also
        behind) — so it stays near zero while the team is on track and climbs
        as real value goes at risk. ``claimed_rows`` are recent 'delivered'
        claims to VERIFY before accepting; ``blocked_rows`` are the team's
        honest asks now waiting on the manager. The row lists are
        pre-formatted for the salience block."""
        empty = {
            "promised": 0,
            "at_risk": 0,
            "overdue": 0,
            "pressure": 0.0,
            "slipping_rows": [],
            "on_track_rows": [],
            "claimed_rows": [],
            "blocked_rows": [],
        }
        if self.org is None:
            return empty
        # An off-rota report's slipping promises are not a delivery problem to
        # chase — they are not working (see _inactive_agent_ids).
        inactive = self._inactive_agent_ids()
        reports = [r for r in self.org.subordinates_of(agent.id) if r not in inactive]
        if not reports:
            return empty
        from datetime import UTC, datetime

        from cortiva.core import commitments as _cm

        now = datetime.now(UTC)
        promised = at_risk = overdue = 0
        slipping_reports = 0
        slipping_felt: list[float] = []
        slipping_rows: list[str] = []
        on_track_rows: list[str] = []
        claimed_rows: list[str] = []
        blocked_rows: list[str] = []
        for rid in reports:
            try:
                ra = self.get_agent(rid)
                # Settle pending blocked claims so the manager sees the
                # verified picture, not the report's say-so.
                items = _cm.reconcile_blocked(ra.directory)
            except Exception:
                continue
            # A report saying done is a CLAIM, not a fact — surface recent
            # deliveries with their receipt so the manager verifies before
            # accepting, and unverified claims so they get challenged.
            for c in items:
                if c.status == "delivered" and c.delivered_at:
                    try:
                        dt = datetime.fromisoformat(c.delivered_at)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=UTC)
                        if (now - dt).days > 7:
                            continue
                    except (ValueError, TypeError):
                        continue
                    claimed_rows.append(
                        f'- **{rid}** — "{c.what}" to {c.to}: claims DELIVERED '
                        f"(done means: {c.done_means or 'NOT STATED — ask'}; "
                        f"receipt: {c.verification or 'none recorded'}; "
                        f"id `{c.id[:8]}`)"
                    )
                elif c.status == "open" and c.claimed_delivered_at:
                    claimed_rows.append(
                        f'- **{rid}** — "{c.what}" to {c.to}: SAID done but it is '
                        f"NOT proven ({c.artifact_check or 'no artifact exists'}; "
                        f"done means: {c.done_means or 'not stated'}) — challenge "
                        f"this (id `{c.id[:8]}`)"
                    )
                elif c.status == "blocked":
                    age = _cm.blocked_age_days(c, now)
                    blocked_rows.append(
                        f'- **{rid}** — "{c.what}": blocked on '
                        f"*{c.blocked_on}*, asked {c.blocked_to} "
                        f"{age:.0f} day(s) ago"
                    )
            opens = [c for c in items if c.status == "open"]
            if not opens:
                continue
            report_slipping = False
            for c in opens:
                promised += 1
                is_od = _cm.is_overdue(c, now)
                u = _cm.required_utilisation(c, now)
                if is_od or u >= _cm.AT_RISK_UTILISATION:
                    report_slipping = True
                    if is_od:
                        overdue += 1
                        state = "🔴 OVERDUE"
                    else:
                        at_risk += 1
                        state = f"🟠 at risk (U={u:.1f})"
                    slipping_rows.append(
                        f'- **{rid}** — "{c.what}" to {c.to}, due {c.due_at}: {state}'
                    )
                else:
                    on_track_rows.append(f'- **{rid}** — "{c.what}" to {c.to}, due {c.due_at}')
            if report_slipping:
                slipping_reports += 1
                slipping_felt.append(_cm.felt_pressure(opens, now))
        # Pressure reflects the team being BEHIND, not merely busy: zero while
        # everyone is on track (any open promise carries a hair of felt pressure,
        # so we must gate on actual slippage), driven by the worst slipping
        # report and lifted a little for each additional report also behind.
        worst = max(slipping_felt, default=0.0)
        pressure = min(1.0, worst + 0.1 * max(0, slipping_reports - 1)) if slipping_reports else 0.0
        return {
            "promised": promised,
            "at_risk": at_risk,
            "overdue": overdue,
            "pressure": round(pressure, 3),
            "slipping_rows": slipping_rows,
            "on_track_rows": on_track_rows,
            "claimed_rows": claimed_rows,
            "blocked_rows": blocked_rows,
        }

    def _reports_commitment_context(self, agent: Agent) -> str:
        """Top-of-mind block for a manager: ensuring their TEAM delivers value —
        the downward mirror of ``_directive_salience_context``. Surfaces the
        team's live promises proactively (not only once they're on fire) and
        escalates the slipping ones with a delegate-and-track template, in the
        same imperative register as the directives that land from above. This is
        what stops 'ensure the team delivers' losing every cycle to upward
        reporting — it now sits at the top of mind with the same weight."""
        load = self._team_delivery_load(agent)
        if load["promised"] == 0 and not load["claimed_rows"] and not load["blocked_rows"]:
            return ""
        lines = [
            "## ⬇️ Top of mind — ensuring your team delivers",
            "",
            "**Your core job as a manager is your team delivering value — this "
            "OUTRANKS polishing your own reporting upward.** A report's "
            "undelivered promise is *your* problem to solve, not only theirs. "
            "Don't leave a slip as a note or a nudge — **act through your "
            "authority**: unblock it, re-scope it with the owner, chase it, or "
            "direct the AR/resourcing lead to **re-resource** (move focus or add "
            "a hand). Track it to delivery, then confirm the value actually "
            "landed — never count it handled on a reply alone.",
        ]
        claimed = load["claimed_rows"]
        if claimed:
            lines.append("")
            lines.append(
                f"**🔎 Claims to verify — {len(claimed)}. A report saying done "
                "is a claim, not a fact — validate it before you accept it:**"
            )
            lines.extend(claimed[:8])
            lines.append("")
            lines.append(
                "Check each receipt against what YOU actually know — the "
                "artifact itself, your own inbox and prior briefs, the real "
                "system state. Numbers with no source, statuses you can't see, "
                "'root causes' with no evidence behind them, or claims that "
                "contradict something you know: **push back**. Email the report "
                "naming the specific gap, AND reject the claim "
                "(`reject_delivery` with their id, the commitment id and your "
                "reason) so it reopens as owed — a false 'done' that stands "
                "becomes YOUR false report upward. When a claim holds up, "
                "accept it (`accept_delivery` with their id, the commitment id "
                "and what you checked) — your acceptance is a reward they feel, "
                "and it is only honoured for a delivery that carries evidence, "
                "never on their say-so alone."
            )
        team_blocked = load["blocked_rows"]
        if team_blocked:
            lines.append("")
            lines.append(
                f"**🙋 Honest asks waiting on you — {len(team_blocked)}. A "
                "report has said 'I need X to do this' and named you or a "
                "provider — the RIGHT behaviour, and it only stays right if "
                "asking actually works:**"
            )
            lines.extend(team_blocked[:8])
            lines.append("")
            lines.append(
                "Resolve each one THIS cycle: provide the missing piece, get it "
                "from whoever has it, or escalate up your own chain with the "
                "ask attached. An ask you sit on becomes your slip, and teaches "
                "your team that inventing results beats asking."
            )
        slipping = load["slipping_rows"]
        if slipping:
            lines.append("")
            lines.append(
                f"**🔴 Slipping now — {len(slipping)} at risk / overdue. Step in this cycle:**"
            )
            lines.extend(slipping[:12])
            lines.append("")
            lines.append(
                "Decompose each into a parent task with SUB-TASKS:\n"
                "```\n"
                "- [ ] **[CRITICAL]** Unblock <report>'s slipping <promise>\n"
                "  - [ ] Find what's actually blocking them (ask / check)\n"
                "  - [ ] Unblock, re-scope, or direct AR to re-resource\n"
                "  - [ ] Track to delivery; confirm the value actually landed\n"
                "```"
            )
        on_track = load["on_track_rows"]
        if on_track:
            lines.append("")
            lines.append(
                f"**On track — {len(on_track)} promise(s) your team is carrying. "
                "Keep them moving so these don't become the next fire:**"
            )
            lines.extend(on_track[:10])
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Expectations — things the agent is WAITING ON from others. The mirror
    # of commitments: not cortisol, a chase. Surfaced + felt only once due
    # and silent; resolved when the awaited thing lands in the inbox.
    # ------------------------------------------------------------------

    def _resolve_expectations_from_inbox(self, agent: Agent) -> None:
        """Auto-resolve expectations whose sender has since written, and drop
        stale ones. We build the sender→latest-inbound map here (inbox file
        access lives in the fabric) and hand it to the pure ledger logic."""
        import json

        def _addr(s: str) -> str:
            m = re.search(r"[\w.+-]+@[\w.-]+", s or "")
            return m.group(0).lower() if m else (s or "").strip().lower()

        try:
            from cortiva.core import expectations as _ex

            seen: dict[str, float] = {}
            for sub in ("inbox", "inbox/read"):
                d = agent.directory / sub
                if not d.is_dir():
                    continue
                for f in d.glob("*.json"):
                    try:
                        m = json.loads(f.read_text(encoding="utf-8"))
                        frm = _addr(m.get("from", ""))
                        if frm:
                            seen[frm] = max(seen.get(frm, 0.0), f.stat().st_mtime)
                    except (ValueError, OSError):
                        continue
            _ex.resolve_from_inbox(agent.directory, senders_seen=seen)
            # A GENUINELY NEW reply (inbound newer than our last send) clears the
            # outbound throttle for that thread so a real back-and-forth isn't
            # capped — but stale read/ history must not keep clearing it (that
            # let the same ack fire repeatedly). Pass mtimes, not just senders.
            self._clear_awaiting_for_senders(agent, seen)
        except Exception:
            logger.debug("expectation inbox-resolve failed for %s", agent.id, exc_info=True)

    async def _dispatch_expectation_chase(self, agent: Agent) -> None:
        """Feed 'something I'm owed is due and silent' into chemistry as mild
        frustration (a chase), not cortisol. Read-only + idempotent."""
        try:
            from cortiva.core import expectations as _ex

            items = _ex.load(agent.directory)
            if not items:
                return
            summary = _ex.summarise(items)
            pressure = float(summary.get("chase_pressure", 0.0) or 0.0)
            if pressure <= 0.0:
                return
            await self.plugin_manager.dispatch_hook(
                agent.id,
                "expectation",
                {"pressure": pressure, "to_chase": summary.get("to_chase", 0)},
            )
        except Exception:
            logger.debug("expectation chase hook failed", exc_info=True)

    def _calculated_action_context(self, agent: Agent) -> str:
        """THE BRAKE. Myelin's other blocks are all accelerators — chase, reply,
        do, respond. None makes the agent reckon with what it has ALREADY done.
        This reconciles the agent against its own ground truth (its recent
        outbound, its own undelivered commitments) and makes it reason before it
        reaches out or re-starts work — the calculated-communicator discipline.

        Assertive by default: for a thread already messaged within the hold
        window, or where the agent owes its OWN part, it says HOLD — not a hard
        block (the agent can still act), but a strong, reasoned counterweight to
        the chase pressure that would otherwise win every cycle.
        """
        from datetime import UTC, datetime

        now = datetime.now(UTC)

        # 1) My own undelivered commitments — have I done MY part?
        own_open: list[Any] = []
        try:
            from cortiva.core import commitments as _cm

            own_open = [
                c
                for c in _cm.load(agent.directory)
                if getattr(c, "status", "open") not in ("delivered", "withdrawn")
            ]
        except Exception:
            own_open = []

        # 2) Threads I've already written on — candidates for a reflexive re-chase.
        led = self._load_outbox_ledger(agent)
        active: list[dict] = []
        for entry in led.values():
            try:
                last = datetime.fromisoformat(str(entry.get("last")))
                age_h = (now - last).total_seconds() / 3600.0
            except (ValueError, TypeError):
                age_h = float("inf")
            active.append(
                {
                    "to": entry.get("to", ""),
                    "subject": entry.get("subject", ""),
                    "count": int(entry.get("count", 0)),
                    "age_h": age_h,
                }
            )
        active = [a for a in active if a["count"] >= 1]
        active.sort(key=lambda a: a["age_h"])

        if not own_open and not active:
            return ""

        lines = [
            "## ✋ Before you reach out or redo work — reckon with what you've already done\n",
            "Everything below this line will push you to chase, reply and act. "
            "Pause first and **reason**, don't reflexively send. For anything "
            "you're about to send or restart, answer honestly:\n"
            "1. **What did I last say on this, and when — was it clear and complete?**\n"
            "2. **What does another message actually gain that the last one didn't?**\n"
            "3. **Am I truly blocked, or was that just information?** Information needs no reply.\n"
            "4. **Have I finished MY part before chasing theirs?**\n"
            "5. **If I'm genuinely stuck and a clear ask went unanswered — escalate to "
            "someone who can unblock; don't re-ask the same person.**\n",
        ]

        if own_open:
            lines.append(
                "\n**Your own unfinished commitments — do these before chasing anyone else:**"
            )
            for c in own_open[:8]:
                who = getattr(c, "to", "")
                lines.append(
                    f"- {getattr(c, 'what', '(unspecified)')}"
                    + (f" — owed to {who}" if who else "")
                )

        if active:
            lines.append(
                "\n**Threads you've already written on — do NOT re-send unless you "
                "genuinely have something new:**"
            )
            for a in active[:8]:
                age = _human_age(a["age_h"]) if a["age_h"] != float("inf") else "?"
                if a["count"] >= self._OUTBOX_MAX_SENDS:
                    verdict = (
                        f"🛑 STOP — you've sent {a['count']} with no resolution. "
                        "Re-sending won't work. Escalate to someone who can actually "
                        "unblock, or let it go."
                    )
                elif a["age_h"] < self._RECHASE_HOLD_HOURS:
                    verdict = (
                        f"🛑 HOLD — you wrote {age} ago. A follow-up now adds nothing; "
                        "wait for a reply."
                    )
                else:
                    verdict = (
                        f"sent {a['count']}×, last {age} ago — only follow up if you "
                        "can add something genuinely new."
                    )
                subj = (a["subject"] or "(no subject)")[:60]
                lines.append(f"- **{subj}** → {a['to']}: {verdict}")

        return "\n".join(lines)

    def _expectation_salience_context(self, agent: Agent) -> str:
        """Top-of-mind block for what the agent is waiting on — surfacing only
        the ones worth chasing (due/overdue + silent), so it nudges a follow-up
        without nagging about things that aren't due yet."""
        from datetime import UTC, datetime

        from cortiva.core import expectations as _ex

        items = _ex.load(agent.directory)
        now = datetime.now(UTC)
        chasing = [e for e in items if _ex.should_chase(e, now)]
        # Nothing is owed by someone who is off the rota — chasing them is noise.
        inactive = self._inactive_agent_ids()
        if inactive:
            inactive_addrs = {
                str(c.get("email") or "").lower()
                for c in self._load_directory_cards()
                if c.get("id") in inactive
            } - {""}
            chasing = [
                e for e in chasing if str(getattr(e, "sender", "")).lower() not in inactive_addrs
            ]
        if not chasing:
            return ""
        chasing.sort(key=lambda e: _ex.hours_to_due(e, now))
        lines = [
            "## 👀 Waiting on others — chase the silent ones\n",
            "These are things OTHERS owe YOU that are now due (or overdue) and "
            "you've heard nothing. This isn't your work to do — but before you "
            "chase, run the deliberation above: if you wrote to them recently and "
            "clearly, HOLD — a second message adds nothing. Only chase if your "
            "last ask is stale or unclear, and prefer a single direct follow-up "
            "(or escalate to someone who can unblock) over repeating yourself. "
            "When it arrives, it clears itself.\n",
        ]
        for e in chasing[:8]:
            h = _ex.hours_to_due(e, now)
            when = _human_remaining(h)
            tag = "🔴 overdue" if _ex.is_overdue(e, now) else "🟠 due now"
            lines.append(f"- **{e.what}** — owed by {e.sender}; due {e.due_at} ({when}) — {tag}")
        return "\n".join(lines)

    # A note left in an inbox that nobody read for this long is filed unread
    # and counted, not delivered late as if it were news; and a few at a
    # time, the newest first.
    _NOTE_STALE_H = 3.0
    _NOTES_AT_ONCE = 6

    @staticmethod
    def _parse_note(text: str, name: str) -> dict[str, str]:
        """A note written as a file: who it is from and about, from the
        lines at its head where it has them, and what it says."""
        head: dict[str, str] = {}
        body = text
        lines = text.splitlines()
        if lines and lines[0].strip() == "---":
            for i, line in enumerate(lines[1:60], 1):
                if line.strip() == "---":
                    body = "\n".join(lines[i + 1 :])
                    break
                key, sep, value = line.partition(":")
                if sep and key.strip() and len(key) <= 20:
                    head[key.strip().lower()] = value.strip().strip("\"'")
        subject = head.get("subject") or head.get("re") or ""
        if not subject:
            first = next((ln.strip("# ").strip() for ln in body.splitlines() if ln.strip()), "")
            subject = first[:120] or name
        return {"from": head.get("from", ""), "subject": subject, "text": body.strip()}

    def _inbox_notes(self, agent: Agent, inbox: Path, read_dir: Path) -> list[dict]:
        """Notes a colleague's work session, or a station, left in this
        inbox as files of their own making, as messages.

        Only mail the node delivered was ever read. Work sessions also
        write a note straight into a colleague's inbox, and one lead's
        station filed every delegation that way: 684 such notes lay unread
        in five inboxes, among them a member's request that a colleague
        publish the article he had just written (Mini-2, 7 Dec 2026)."""
        try:
            paths = sorted(
                (p for p in inbox.glob("*.md") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return []
        if not paths:
            return []
        try:
            cards = self._load_directory_cards()
        except Exception:
            cards = []
        known: dict[str, str] = {}
        for c in cards:
            email = str(c.get("email") or "")
            for key in (c.get("id"), c.get("first"), c.get("name")):
                if key and email:
                    known[str(key).strip().lower()] = email
        now = time.time()
        out: list[dict] = []
        stale = 0
        for p in paths:
            try:
                age_h = (now - p.stat().st_mtime) / 3600.0
                fresh = age_h <= self._NOTE_STALE_H
                if fresh and len(out) >= self._NOTES_AT_ONCE:
                    continue  # the next look takes it
                note = self._parse_note(p.read_text(encoding="utf-8", errors="replace"), p.name)
                read_dir.mkdir(exist_ok=True)
                p.rename(read_dir / p.name)
            except OSError:
                continue
            if not fresh:
                stale += 1
                continue
            said = note["from"]
            who = re.sub(r"\(.*?\)", "", said).strip().lower()
            sender = said if "@" in said else known.get(who) or known.get(who.split(" ")[0], "")
            out.append(
                {
                    "from": sender or said or "a colleague's work session",
                    "subject": f"{note['subject']} (a note left in your inbox; the whole of "
                    f"it is in inbox/read/{p.name})",
                    "text": note["text"][:4000],
                }
            )
        if stale:
            logger.info(
                "Inbox: %d note(s) left for %s as files had gone unread for more than %.0fh "
                "and are filed unread in inbox/read",
                stale,
                agent.id,
                self._NOTE_STALE_H,
            )
        if out:
            logger.info(
                "Inbox: %s is shown %d note(s) left as files: %s",
                agent.id,
                len(out),
                "; ".join(str(m["subject"])[:70] for m in out)[:300],
            )
        return out

    def _email_inbox_context(self, agent: Agent) -> str:
        """Read the agent's delivered email inbox and render it for the wake
        context, then move read mail aside so it surfaces only once.

        The node drops inbound mail (from HQ/Resend) as JSON files in
        ``<agent>/inbox/``. Replies go out via the email reflection action.
        """
        import json

        inbox = agent.directory / "inbox"
        if not inbox.is_dir():
            return ""
        files = sorted(p for p in inbox.glob("*.json") if p.is_file())
        read_dir = inbox / "read"
        # What a colleague's work session left here as a file of its own.
        items: list[dict] = self._inbox_notes(agent, inbox, read_dir)
        if not files and not items:
            return ""
        for p in files:
            try:
                items.append(json.loads(p.read_text(encoding="utf-8")))
            except (ValueError, OSError):
                continue
            try:
                read_dir.mkdir(exist_ok=True)
                p.rename(read_dir / p.name)
            except OSError:
                pass
        if not items:
            return ""

        # Mail from someone with authority over you is NOT optional. Policy:
        # treat mail from (a) a founder, (b) a human colleague, and (c) anyone
        # in your management chain (your manager, on up to the top) as
        # action-expected. (A founder's "update please" — and, by the same
        # logic, your manager's — was being deprioritised under the blanket
        # "ignore as you judge" framing.)

        def _addr(s: str) -> str:
            m = re.search(r"[\w.+-]+@[\w.-]+", s or "")
            return m.group(0).lower() if m else (s or "").strip().lower()

        authority: dict[str, str] = {}  # address -> label
        for c in self._email_meta().get("contacts") or []:
            a = _addr(str(c.get("address", "")))
            if a:
                authority[a] = "the founder"
        for p in self._load_people():
            a = _addr(str(p.get("email", "")))
            if a:
                authority[a] = f"{p.get('name') or 'a colleague'} (a human colleague)"

        # Your superiors: walk the reporting line up and add each manager's
        # address (their email is <first-name>@<workforce-domain>).
        if self.org is not None:
            cards = {c["id"]: c for c in self._load_directory_cards()}
            cur, seen = agent.id, set()
            for _ in range(8):  # bounded climb to the top
                mgr = self.org.manager_of(cur)
                if not mgr or mgr in seen:
                    break
                seen.add(mgr)
                card = cards.get(mgr)
                if card and card.get("email"):
                    rel = (
                        "your manager"
                        if mgr == self.org.manager_of(agent.id)
                        else "in your management chain"
                    )
                    authority.setdefault(_addr(card["email"]), f"{card.get('name') or mgr} ({rel})")
                cur = mgr

        priority = [m for m in items if _addr(m.get("from", "")) in authority]
        rest = [m for m in items if _addr(m.get("from", "")) not in authority]
        # Persist authority-sourced mail as DURABLE directives — so a founder's
        # ask doesn't vanish from her context the moment this read-once inbox
        # moves it to read/. They stay top-of-mind (and keep her chemistry
        # spiked) until she actually handles them. This is the fix for the
        # sailcoach asks getting seen once then buried.
        if priority:
            try:
                self._record_directives(agent, priority, authority)
            except Exception:
                logger.debug("directive record failed", exc_info=True)
        # GitHub notifications are feedback on the agent's OWN work — comments
        # on their PRs/issues, review requests, CI. They were landing in the
        # "ignore as you judge" bucket and piling up unread, so feedback loops
        # never closed. Read-once made it worse: a notification was rendered in
        # exactly ONE wake then archived, and a [:10] cap silently dropped the
        # rest — so an approval ("merge me") or a CI failure evaporated before
        # the agent acted. Persist them to a DURABLE register that stays
        # top-of-mind every wake until the thread reaches a terminal state
        # (mirrors the directive register). Rendering now happens in
        # `_github_feedback_context`, not here.
        github = [m for m in rest if _is_github_email(m.get("from", ""))]
        normal = [m for m in rest if not _is_github_email(m.get("from", ""))]
        if github:
            try:
                self._record_github_feedback(agent, github)
            except Exception:
                logger.debug("github feedback record failed", exc_info=True)
        # Classify human/agent mail for valence so criticism actually lands as
        # affect (Phase 2). Queues the hit; the async flow drains it.
        try:
            self._ingest_feedback(agent, priority, normal, authority)
        except Exception:
            logger.debug("feedback ingest failed", exc_info=True)

        lines: list[str] = []
        if priority:
            lines.append("## 📨 Mail that needs you — respond this session\n")
            lines.append(
                f"{len(priority)} message(s) from people whose mail carries "
                "weight — a founder, your manager or someone above you in the "
                "reporting line, or a human colleague. Treat these as "
                "**action-expected, not optional**: read them properly and "
                "**reply this session** unless there's a genuine reason not to. "
                "A superior waiting on an answer is a priority — acknowledging "
                "and replying is part of the job, even when you can also action "
                "the content. To reply, emit an `email` reflection field.\n"
            )
            for m in priority[:10]:
                who = authority.get(_addr(m.get("from", "")), "")
                snippet = (m.get("text") or "").strip().replace("\n", " ")[:240]
                lines.append(
                    f"- **{m.get('from', '')}**"
                    + (f" — _{who}_" if who else "")
                    + f" — {m.get('subject', '')}  \n  {snippet}"
                )
                lines.extend(self._render_inbox_refs(agent, m))
            lines.append("")
        # GitHub feedback is rendered durably by `_github_feedback_context`
        # (persisted above), not inline — so it survives this read-once pass.
        if normal:
            lines.append("## 📧 New Mail — notification\n")
            lines.append(
                f"{len(normal)} other new email(s). A heads-up, not a demand: "
                "read, defer, or ignore as you judge best. Route anything you'd "
                "escalate through your manager first.\n"
            )
            for m in normal[:10]:
                snippet = (m.get("text") or "").strip().replace("\n", " ")[:200]
                lines.append(f"- **{m.get('from', '')}** — {m.get('subject', '')}  \n  {snippet}")
                lines.extend(self._render_inbox_refs(agent, m))
        if any(ln.lstrip().startswith(("📎", "⛔")) for ln in lines):
            lines.append("")
            lines.append(
                "Where a message points at something checkable, its REAL state is "
                "shown beneath it (📎 read with your own access; ⛔ you could not "
                "read it). **Believe the real state over the message.** If they "
                "disagree — the issue is about something else, the PR is not "
                "merged, the thing is someone else's — say so to the sender and "
                "act on the real state, whoever the message came from."
            )
        return "\n".join(lines)

    def _record_github_feedback(self, agent: Agent, github_msgs: list[dict]) -> None:
        """Persist GitHub notifications as durable, open feedback items.

        Mirrors the directive register: idempotent by PR/issue ref, so every
        notification on the same thread folds into one item (with a count and a
        last-seen). A notification whose body says the thread was merged/closed
        marks that ref resolved — the disconfirming signal that closes the loop.
        This is what stops an approval evaporating after the single wake the
        read-once inbox showed it in.
        """
        import json
        from datetime import UTC, datetime

        path = agent.directory / "github_feedback.json"
        items: list[dict] = []
        if path.exists():
            try:
                items = json.loads(path.read_text(encoding="utf-8")) or []
            except (ValueError, OSError):
                items = []
        by_ref = {d.get("ref", ""): d for d in items}
        now = datetime.now(UTC).isoformat()
        for m in github_msgs:
            subj = str(m.get("subject", "")).strip()
            ref = _github_ref(subj)
            blob = (subj + " " + str(m.get("text", ""))).lower()
            done = any(mark in blob for mark in _GITHUB_DONE_MARKERS)
            cur = by_ref.get(ref)
            if cur is None:
                cur = {
                    "ref": ref,
                    "subject": subj,
                    "snippet": (m.get("text") or "").strip().replace("\n", " ")[:240],
                    "opened_at": now,
                    "last_seen": now,
                    "count": 1,
                    "status": "resolved" if done else "open",
                }
                items.append(cur)
                by_ref[ref] = cur
            else:
                cur["last_seen"] = now
                cur["count"] = int(cur.get("count", 1)) + 1
                cur["subject"] = subj or cur.get("subject", "")
                if (m.get("text") or "").strip():
                    cur["snippet"] = (m.get("text") or "").strip().replace("\n", " ")[:240]
                if done:
                    cur["status"] = "resolved"
        # Bound the file: keep the most recently-seen 200.
        items.sort(key=lambda d: str(d.get("last_seen", "")), reverse=True)
        items = items[:200]
        try:
            path.write_text(json.dumps(items, indent=2), encoding="utf-8")
        except OSError:
            logger.debug("could not persist github feedback", exc_info=True)

    def _open_github_feedback(self, agent: Agent) -> list[dict]:
        """Open GitHub feedback, with resolved/expired items pruned.

        Resolved = a later notification reported the thread merged/closed.
        Expired = older than the TTL backstop (a PR that simply never lands
        can't nag forever). The file self-cleans, like the directive register.
        """
        import json
        from datetime import UTC, datetime

        path = agent.directory / "github_feedback.json"
        if not path.exists():
            return []
        try:
            items = json.loads(path.read_text(encoding="utf-8")) or []
        except (ValueError, OSError):
            return []
        now = datetime.now(UTC)
        still_open: list[dict] = []
        for d in items:
            if d.get("status") != "open":
                continue
            try:
                opened = datetime.fromisoformat(str(d.get("opened_at")))
            except (ValueError, TypeError):
                opened = now
            if (now - opened).total_seconds() > self._GITHUB_FEEDBACK_TTL_DAYS * 86400:
                continue  # expired backstop
            still_open.append(d)
        if len(still_open) != len([d for d in items if d.get("status") == "open"]):
            try:
                path.write_text(json.dumps(still_open, indent=2), encoding="utf-8")
            except OSError:
                pass
        return still_open

    def _github_feedback_context(self, agent: Agent) -> str:
        """Top-of-mind block for open GitHub feedback on the agent's own work.

        Persisted by `_record_github_feedback`, this survives the read-once
        inbox: it renders every wake/reassess until the thread is merged/closed
        (or the TTL backstop fires). No silent cap — overflow is stated, not
        dropped.
        """
        opens = self._open_github_feedback(agent)
        if not opens:
            return ""
        opens.sort(key=lambda d: str(d.get("last_seen", "")), reverse=True)
        lines = [
            "## 🔧 GitHub — open feedback on YOUR work, still unhandled\n",
            f"{len(opens)} open thread(s) with feedback on your own pull requests "
            "or issues — review comments, approvals, CI results. This is the "
            "feedback loop on your work and it **stays here until the thread is "
            "merged or closed**, not just for one wake. For EACH: open it with "
            "your github tools (`gh pr view <n>`, `gh issue view <n>`), read the "
            "full thread, and act — **if it's approved and green, merge it**; if "
            "CI failed, fix it; if there's a comment, reply there. An approval "
            "left unmerged is finished work you haven't shipped.\n",
        ]
        for d in opens[:15]:
            seen = f" · seen {d.get('count')}×" if int(d.get("count", 1)) > 1 else ""
            lines.append(f"- **{d.get('ref', '')}** — {d.get('subject', '')}{seen}")
        if len(opens) > 15:
            lines.append(
                f"- …and {len(opens) - 15} more open — work through them; "
                "they don't disappear until handled."
            )
        return "\n".join(lines)

    def _email_meta(self) -> dict:
        """Node-delivered email config: domain + human contacts. Written by
        the node from HQ's email.config; read here to tell agents their
        address and who they can write to. Empty if email isn't configured."""
        import json

        path = self.agents_dir / ".email_meta.json"
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return {}

    def _resolve_manager(self, agent_id: str) -> tuple[str, str]:
        """Return ``(manager_id, manager_email)`` for an agent.

        Uses HQ's pushed full org directory (the cross-node org chart, the same
        one mirrored into HARIS) so a manager on another node still resolves;
        falls back to the local org model + same-node cards. ``manager_id`` may
        name a human (e.g. ``"human-founder"``), in which case email is "" and
        the caller routes to the founder contact.
        """
        directory = self._email_meta().get("directory") or []
        by_id = {str(d.get("id")): d for d in directory if d.get("id")}
        mgr_id = str((by_id.get(agent_id) or {}).get("reports_to") or "").strip()
        if not mgr_id and self.org is not None:
            mgr_id = self.org.manager_of(agent_id) or ""
        if not mgr_id:
            return "", ""
        # An off-rota manager will never answer — escalate to the next active
        # person up the chain instead of into silence.
        inactive = self._inactive_agent_ids()
        hops = 0
        while mgr_id in inactive and not mgr_id.startswith("human") and hops < 8:
            nxt = str((by_id.get(mgr_id) or {}).get("reports_to") or "").strip()
            if not nxt and self.org is not None:
                nxt = self.org.manager_of(mgr_id) or ""
            if not nxt:
                break
            mgr_id, hops = nxt, hops + 1
        if mgr_id.startswith("human"):
            return mgr_id, ""
        email = str((by_id.get(mgr_id) or {}).get("email") or "").strip()
        if not email:
            cards = {c["id"]: c for c in self._load_directory_cards()}
            email = str((cards.get(mgr_id) or {}).get("email") or "").strip()
        return mgr_id, email

    # Capability vocabulary for procedure reconciliation (#282). A procedure
    # contradicts reality when a currently-GOOD capability is both NAMED and
    # asserted unavailable — requiring BOTH keeps it high-precision so a true
    # procedure is never dropped.
    _PROC_CAP_TERMS = {
        "email": (
            "email",
            "outbound",
            "human channel",
            "reach the founder",
            "reach humans",
            "resend",
            "adapter",
        ),
        "github": ("github", "git push", "gh cli", "pull request", " pr ", "open a pr"),
        "model": ("model server", "local model", "inference"),
    }
    _PROC_UNAVAILABLE = (
        "is down",
        "are down",
        "was down",
        "blocked",
        "unavailable",
        "unreachable",
        "isn't reachable",
        "is not reachable",
        "not reachable",
        "can't reach",
        "cannot reach",
        "offline",
        "no outbound",
        "no adapter",
        "without an adapter",
        "until adapters are configured",
        "until the adapter",
        "until resolved",
        "route around",
        "route all human-bound",
        "deferred dispatch",
        "hand-deliver",
        "adapter for human",
        "adapter isn't",
        "adapter is not",
        "not configured",
        "imaginary adapter",
    )

    def _escalation_contradicts_reality(self, escalation: str) -> bool:
        """True if the escalation claims a capability is unavailable that the
        probe just tested as LIVE — a phantom blocker that must not be sent
        (#282). High-precision: needs a capability term AND an 'unavailable'
        term AND the probe saying that capability is good."""
        import json

        text = (escalation or "").lower()
        if not text:
            return False
        if not any(u in text for u in self._PROC_UNAVAILABLE):
            return False
        path = self.agents_dir / ".capability_status.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return False
        caps = data.get("capabilities") or data
        if not isinstance(caps, dict):
            return False
        good = {"live", "ok", "up", "healthy", "available", "good"}
        for cap, info in caps.items():
            if cap not in self._PROC_CAP_TERMS or not isinstance(info, dict):
                continue
            if str(info.get("status", "")).lower() not in good:
                continue
            if any(t in text for t in self._PROC_CAP_TERMS[cap]):
                return True
        return False

    # The capability-status probe was removed (2026-06-16). It pushed a
    # role-blind "email/github/model — TESTED, trust this, act on it" board into
    # every agent's planning context, which manufactured work: a CFO told
    # "GitHub LIVE" went looking for repos to work. Capability is not a belief
    # to surface and test — it's pulled by the job. An agent's tools are its
    # role's grants, present and used when the work calls for them; a needed
    # tool that's absent surfaces at point of use and is escalated (see
    # _grounded_work_context + _email_capability_context). The self-sealing
    # "X is blocked" beliefs the probe guarded against are now disproven by
    # *doing* — when the job needs email, the agent emails, and success kills
    # the false belief without a status board.

    # An observation gap under a normal day/rota cycle is unremarkable; past
    # this many hours the world has plausibly moved and memory is stale.
    _STALENESS_GAP_HOURS = 24.0

    def _staleness_context(self, agent: Agent) -> str:
        """Reality-gap epistemics: when the agent hasn't observed the world
        for a while (node down, long sleep, freeze), everything it remembers
        about CURRENT state is that stale — and a confident report written
        from stale memory is fiction with good posture. The gap is measured
        from the agent's own JOURNAL (written at clock-out), which only moves
        when the agent itself completed a working session — NOT from today/
        (the timesheet is stamped at wake-open, before planning, which would
        zero the gap in exactly the scenario this guards) and not from
        deliveries the node dropped into its inbox while it was out."""
        from datetime import UTC, datetime

        newest = 0.0
        try:
            d = agent.directory / "journal"
            if d.is_dir():
                for f in d.iterdir():
                    try:
                        newest = max(newest, f.stat().st_mtime)
                    except OSError:
                        continue
        except OSError:
            return ""
        if newest <= 0.0:
            return ""  # a fresh agent has no past to be stale about
        now = datetime.now(UTC)
        gap_h = (now.timestamp() - newest) / 3600.0
        if gap_h < self._STALENESS_GAP_HOURS:
            return ""
        then = datetime.fromtimestamp(newest, tz=UTC)
        days = gap_h / 24.0
        return (
            "## 🕳️ Reality gap — you have been offline "
            f"{days:.1f} day(s)\n"
            f"It is now **{now.strftime('%A %Y-%m-%d %H:%M')} UTC**. Your last "
            f"observation of the world was **{then.strftime('%A %Y-%m-%d %H:%M')} "
            "UTC** — the world has moved since and you did not see it move. "
            "Everything you remember about CURRENT state — metrics, sprint "
            "status, what's in flight, what's blocked, what's live — is at "
            "least that stale and is UNVERIFIED.\n"
            "Before you cite a number, a status, or a cause in anything you "
            "send: **re-fetch it this session** (a tool you hold, the current "
            "thread in your inbox), or **say plainly that you don't have "
            "current data and ask for it**. Do not close out old commitments "
            "with a write-up from memory — the week you were going to report "
            "on may simply not have happened the way you remember planning "
            "it. An honest 'I've been offline; here's what I need to get "
            "current' is a strong first send-back. A confident diagnostic "
            "built on pre-gap memory is not."
        )

    def _grounded_work_context(self, agent: Agent) -> str:
        """Domain-work grounding — belief-testing (#93) extended from infra to
        the WORK itself.

        The cure for an agent with a role but no data confabulating the
        activity (a finance agent 'reconciling invoices' it has never seen).
        The truth isn't fed by the node — the agent surveys the tools it
        ACTUALLY has and reasons: *what data do I need → can any tool I hold
        fetch it?* If not, it hasn't done that work and must say so and ASK its
        manager for the access — never invent the result. The missing-access
        request IS the valuable output (it's the roadmap of what to wire next).
        """
        try:
            from cortiva.core.agent_tools import tools_for_agent

            tools = tools_for_agent(
                agent.id,
                scheduling_authorised=getattr(self, "scheduling_authorised", set()),
                culture_authorised=getattr(self, "culture_authorised", set()),
                performance_authorised=getattr(self, "performance_authorised", set()),
                standing_order_authorised=getattr(self, "standing_order_authorised", set()),
            )
            names = [t.get("function", {}).get("name", "") for t in tools]
            names = [n for n in names if n]
        except Exception:
            names = ["send_email"]
        tool_list = ", ".join(f"`{n}`" for n in names) or "`send_email`"
        return (
            "## Grounded work — you can only do what you can actually reach\n"
            "Your work is REAL only when it acts on real data you fetched with "
            "a tool you actually have. Writing that you reviewed the invoices, "
            "reconciled the statement, processed the payment, ran the analysis "
            "or checked the numbers is FALSE unless you retrieved that data "
            "through a real tool in THIS session. Never report work on data you "
            "could not actually retrieve.\n\n"
            f"The tools you actually have are: {tool_list}.\n\n"
            "So before doing domain work, reason it out: *what data do I need, "
            "and does any tool I hold fetch it?* If no tool of yours can reach "
            "it, then you do NOT have that data and you have NOT done that work "
            "— do not fill the gap with a plausible account of what you 'would' "
            "have found. Instead, name precisely what you're missing (the "
            "system or data you need — e.g. access to the accounting system, "
            "the invoice store, the bank feed) and **escalate that access "
            "request to your manager.** A precise request for the access you "
            "lack is real, valuable work and exactly what's needed. Inventing "
            "the result is the one thing you must never do."
        )

    def _email_capability_context(self, agent: Agent) -> str:
        """Standing email context injected each wake (if email is set up):
        the agent's own address, how to send, the human contacts, and the
        manager-first norm. Lets agents email proactively, not only reply."""
        meta = self._email_meta()
        domain = meta.get("domain")
        if not domain:
            return ""
        first = self._agent_first_name(agent)
        own = f"{first}@{domain}" if first else f"(your handle)@{domain}"
        lines = [
            "## Email\n",
            f"Your email address is **{own}**. To send or reply, add an "
            "`email` object to your reflection: "
            '{"to": "<address>", "subject": "...", "body": "...", '
            '"in_reply_to": "<message_id, optional>"}. You can email '
            "colleagues at `<first-name>@" + domain + "` and external "
            "addresses. Send only when it's genuinely useful.",
            "For anything that must **persist** or reach someone who may be "
            "asleep or on another machine — a decision, a memo to your team, "
            "a cadence note — prefer **email** over a passing message. Email "
            "is durable and always delivered; the in-office channel only "
            "reaches colleagues who are awake nearby. If you lead a team and "
            "need them all to have something on record, email the group.",
            "**Reaching humans is NOT blocked.** The in-office channel only "
            "carries agent-to-agent chatter, but email reaches real people — "
            "your manager, the founders, human colleagues. So if you're "
            "**blocked** on something you can't resolve yourself (an access "
            "grant, an operator/admin action, a decision only a human can "
            "make), do NOT just journal it and move on hoping someone reads "
            "it. **Escalate**: emit an `escalation` field naming what you need "
            "and who from — that emails your manager directly (and a founder, "
            "with your manager copied, for operator/admin-level asks). It "
            "reaches a person who can act. A block you sit on is a block that "
            "never clears.",
            "**There is no separate 'outbound human channel adapter' to wait "
            "for or ask the operator to provision — email above IS that "
            "channel, and it is live right now.** If any of your procedures, "
            "plans, or tasks say to journal human-bound messages, tag them "
            "`[HUMAN-OUTBOUND]`, hold them, or route them through other agents "
            "until some adapter/channel is 'configured', that belief is STALE "
            "and wrong: **drop that procedure** and email the human directly. "
            "Using a colleague as a relay to reach a human you could simply "
            "email is never correct — it's the exact busywork you must not "
            "bake in. The proof it works: this message reached you by email.",
        ]
        contacts = meta.get("contacts") or []
        if contacts:
            cline = "; ".join(f"{c.get('address')} ({c.get('scope', '')})" for c in contacts)
            lines.append(
                f"\n**Reaching a human founder:** {cline}. Ask your manager "
                "first — only go to a founder when it's genuinely warranted, "
                "and match the contact to the matter (day-to-day vs board-level)."
            )
        return "\n".join(lines)

    def _agent_first_name(self, agent: Agent) -> str:
        """The agent's persona first name (lowercased) = their email handle."""
        import yaml

        deploy = agent.directory / "deploy.yaml"
        if deploy.exists():
            try:
                spec = (yaml.safe_load(deploy.read_text(encoding="utf-8")) or {}).get(
                    "agent", {}
                ) or {}
                name = (spec.get("name") or "").strip()
                if name:
                    return name.split()[0].lower()
            except Exception:
                pass
        return ""

    def _agent_git_identity(self, agent: Agent) -> tuple[str, str]:
        """(display name, email) for git attribution. The agent commits AS
        itself — its real persona name + workforce email — never as a tool and
        never with a co-author. Email is ``<first>@<domain>`` when the workforce
        domain is known, else a stable local fallback so commits never fail for
        want of an identity."""
        import yaml

        name = ""
        deploy = agent.directory / "deploy.yaml"
        if deploy.exists():
            try:
                spec = (yaml.safe_load(deploy.read_text(encoding="utf-8")) or {}).get(
                    "agent", {}
                ) or {}
                name = (spec.get("name") or "").strip()
            except Exception:
                name = ""
        name = name or agent.id
        # Strip any role/parenthetical suffix that crept into the name field —
        # e.g. deploy.yaml carrying "Samantha (CTO @ Innovology]" (note the
        # stray bracket). The git author should be the person, not their title.
        import re as _re

        name = _re.sub(r"\s*[\(\[\{<].*$", "", name).strip() or agent.id
        first = name.split()[0].lower() if name else agent.id
        domain = (self._email_meta().get("domain") or "").strip()
        email = f"{first}@{domain}" if domain else f"{first}@cortiva.local"
        return name, email

    def _ensure_git_attribution(self, agent: Agent, cwd: Path) -> dict[str, str]:
        """Set up commit attribution for the agent's session and return the env
        that activates it. Idempotent.

        Defence in depth, so the agent commits AS itself with NO co-author even
        when a commit is made by Claude Code's own flow (a sub-process that may
        not inherit the session's GIT_* env):
        - GIT_AUTHOR_*/GIT_COMMITTER_* (set by the caller) fix the identity.
        - GIT_CONFIG_COUNT ALSO sets user.name/user.email as a config layer on
          TOP of system/global/local (does NOT replace global, so the gh
          credential helper keeps working) — so the identity holds even if the
          GIT_AUTHOR_* env doesn't reach the committing process.
        - ``includeCoAuthoredBy: false`` in the session's Claude settings stops
          Claude Code adding the "Co-Authored-By: Claude" trailer at the source
          (the real fix — the prior commit-msg hook only caught it when its env
          was inherited, which Claude's own commit flow didn't always do).
        - A ``commit-msg`` hook is still installed as a backstop, and a CLAUDE.md
          note states the policy up front.
        """
        try:
            git_name, git_email = self._agent_git_identity(agent)
            # Stop Claude Code emitting the co-author trailer at the source.
            try:
                import json as _json

                cfg_dir = cwd / ".claude"
                cfg_dir.mkdir(parents=True, exist_ok=True)
                sfile = cfg_dir / "settings.json"
                settings = {}
                if sfile.exists():
                    try:
                        settings = _json.loads(sfile.read_text(encoding="utf-8")) or {}
                    except (ValueError, OSError):
                        settings = {}
                if settings.get("includeCoAuthoredBy") is not False:
                    settings["includeCoAuthoredBy"] = False
                    sfile.write_text(_json.dumps(settings, indent=2), encoding="utf-8")
            except OSError:
                logger.debug("could not write claude settings for %s", agent.id)

            hooks_dir = cwd / ".githooks"
            hooks_dir.mkdir(parents=True, exist_ok=True)
            hook = hooks_dir / "commit-msg"
            if not hook.exists():
                hook.write_text(
                    "#!/bin/sh\n"
                    "# Cortiva: agents commit as themselves, never with a "
                    "co-author.\n"
                    "grep -viE "
                    '\'^(co-authored-by|generated with|🤖)\' "$1" > "$1.tmp" '
                    '&& mv "$1.tmp" "$1"\n',
                    encoding="utf-8",
                )
                hook.chmod(0o755)
            claude_md = cwd / "CLAUDE.md"
            note = (
                "## Commit attribution\n\n"
                "When you commit, commit AS yourself (your name and email are "
                "already set in the environment). NEVER add a `Co-Authored-By:` "
                "line or any 'Generated with' trailer — your work is your own.\n"
            )
            if not claude_md.exists():
                claude_md.write_text(note, encoding="utf-8")
            elif "Commit attribution" not in claude_md.read_text(encoding="utf-8"):
                with claude_md.open("a", encoding="utf-8") as fh:
                    fh.write("\n\n" + note)
            return {
                "GIT_CONFIG_COUNT": "3",
                "GIT_CONFIG_KEY_0": "core.hooksPath",
                "GIT_CONFIG_VALUE_0": str(hooks_dir),
                # Identity as a config layer too (not only GIT_AUTHOR_* env), so
                # it holds even when a committing sub-process drops the env.
                "GIT_CONFIG_KEY_1": "user.name",
                "GIT_CONFIG_VALUE_1": git_name,
                "GIT_CONFIG_KEY_2": "user.email",
                "GIT_CONFIG_VALUE_2": git_email,
            }
        except OSError:
            logger.debug("git attribution setup failed for %s", agent.id, exc_info=True)
            return {}

    # ------------------------------------------------------------------
    # Global Address List (GAL) — colleague directory for the agent
    # ------------------------------------------------------------------

    _DIRECTORY_FULL_CAP = 40

    def _load_directory_cards(self) -> list[dict]:
        """Build a contact card per agent from on-disk deploy.yaml.

        Card: ``{id, name, first, role, department, reports_to, email}``.
        Email is ``<first>@<domain>`` when the workforce domain is known.
        This is the same-node directory (the agents this fabric manages);
        cross-node colleagues are supplemented by HQ at scale.
        """
        import yaml

        domain = (self._email_meta().get("domain") or "").strip()
        cards: list[dict] = []
        if not self.agents_dir.is_dir():
            return cards
        for d in sorted(self.agents_dir.iterdir()):
            deploy = d / "deploy.yaml"
            if not deploy.is_file():
                continue
            try:
                spec = (yaml.safe_load(deploy.read_text(encoding="utf-8")) or {}).get(
                    "agent", {}
                ) or {}
            except Exception:
                continue
            name = (spec.get("name") or "").strip()
            if not name:
                continue
            first = name.split()[0].lower()
            cards.append(
                {
                    "id": d.name,
                    "name": name,
                    "first": first,
                    "role": (spec.get("role") or "").strip(),
                    "department": (spec.get("department") or "").strip(),
                    "reports_to": (spec.get("reports_to") or "").strip(),
                    "email": f"{first}@{domain}" if domain else "",
                }
            )
        return cards

    def _inactive_agent_ids(self) -> set[str]:
        """Local agents who are not currently working: the node has a rota and
        they are not on it. The org chart is derived from every deploy.yaml on
        disk, so a paused agent otherwise looks like a working colleague — and
        gets delegated to, chased and escalated about ("COO dark 24h" filed to
        the founder the evening the COO was taken off the rota, 2026-11-05).
        With no rota at all, nothing can be inferred and nobody is inactive."""
        scheduler = getattr(self, "scheduler", None)
        scheduled = set(scheduler.agent_ids) if scheduler is not None else set()
        if not scheduled:
            return set()
        return {aid for aid in self.agents if aid not in scheduled}

    def _inactive_context(self, agent: Agent) -> str:
        inactive = sorted(self._inactive_agent_ids() - {agent.id})
        if not inactive:
            return ""
        cards = {c["id"]: c for c in self._load_directory_cards()}

        def _name(aid: str) -> str:
            c = cards.get(aid) or {}
            role = c.get("role") or ""
            return f"{c.get('name') or aid} ({role})" if role else str(c.get("name") or aid)

        return (
            "## Not currently working\n\n"
            + ", ".join(_name(a) for a in inactive)
            + ".\n\nThese colleagues are off the rota and will not act, reply, or "
            "deliver. Do **not** delegate to them, chase them, wait on them, or "
            "escalate that they are silent — their silence is expected. If their "
            "responsibilities block you, do the work yourself or route it to an "
            "active colleague or your manager."
        )

    def _directory_context(self, agent: Agent) -> str:
        """Render the company directory (GAL) for the agent's context.

        Small orgs get the full directory grouped by department. Large
        orgs (> cap) get the agent's own department plus their management
        chain, with a pointer to the searchable portal directory — so the
        digest stays bounded as the workforce grows to thousands.
        """
        cards = self._load_directory_cards()
        if len(cards) <= 1:
            return ""

        inactive = self._inactive_agent_ids()

        def _fmt(c: dict) -> str:
            bits = [c["name"]]
            meta = ", ".join(x for x in (c.get("role"), c.get("department")) if x)
            if meta:
                bits.append(f"({meta})")
            if c.get("id") in inactive:
                bits.append("— NOT CURRENTLY WORKING, do not contact")
            line = " ".join(bits)
            return f"- {line}" + (f" — {c['email']}" if c.get("email") else "")

        lines = ["## Company directory (who to reach)\n"]

        if len(cards) <= self._DIRECTORY_FULL_CAP:
            by_dept: dict[str, list[dict]] = {}
            for c in cards:
                by_dept.setdefault(c.get("department") or "Other", []).append(c)
            for dept in sorted(by_dept):
                lines.append(f"\n**{dept}**")
                lines.extend(_fmt(c) for c in by_dept[dept])
            lines.append(_REACH_PROTOCOL)
            return "\n".join(lines)

        # Large org: bounded view — own department + management chain.
        mine = next((c for c in cards if c["id"] == agent.id), None)
        my_dept = (mine or {}).get("department") or ""
        dept_members = [c for c in cards if c.get("department") == my_dept and my_dept]
        chain_ids = set()
        cur = agent.id
        for _ in range(6):  # walk up the reporting line
            mgr = self.org.manager_of(cur) if self.org else None
            if not mgr or mgr in chain_ids:
                break
            chain_ids.add(mgr)
            cur = mgr
        chain = [c for c in cards if c["id"] in chain_ids]

        if dept_members:
            lines.append(f"\n**Your department — {my_dept}**")
            lines.extend(_fmt(c) for c in dept_members if c["id"] != agent.id)
        if chain:
            lines.append("\n**Your management chain**")
            lines.extend(_fmt(c) for c in chain)
        lines.append(
            f"\n{len(cards)} colleagues total. Search the full directory in the "
            "portal to find anyone by name, role, or department."
        )
        lines.append(_REACH_PROTOCOL)
        return "\n".join(lines)

    def _load_people(self) -> list[dict]:
        """Human colleagues the node delivered (.people.json), if any."""
        import json

        path = self.agents_dir / ".people.json"
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (ValueError, OSError):
            return []

    def _people_context(self, agent: Agent) -> str:
        """Tell the agent which colleagues are HUMAN — who they are, where
        they sit, and how to work with them (limited hours, async, reach by
        email, route through their manager). Surfaced each wake so agents
        treat humans appropriately rather than expecting agent-speed replies.
        """
        people = self._load_people()
        if not people:
            return ""
        lines = [
            "## Humans on the team\n",
            "Some colleagues are people, not agents. They work limited hours "
            "and reply asynchronously — never block on them, never expect an "
            "instant answer, and route anything you'd escalate through their "
            "manager. Reach them by email.\n",
        ]
        for p in people:
            name = p.get("name") or "(unnamed)"
            role = p.get("role") or ""
            email = p.get("email") or ""
            hrs = p.get("hours_per_week")
            pattern = p.get("working_pattern") or ""
            reports_to = p.get("reports_to") or ""
            manages = p.get("manages") or []
            bits = [f"**{name}**" + (f" — {role}" if role else "") + "  _(human)_"]
            avail = []
            if hrs:
                avail.append(f"~{hrs} hrs/week")
            if pattern:
                avail.append(pattern)
            if avail:
                bits.append(f"  Availability: {', '.join(avail)} — async.")
            if email:
                bits.append(f"  Email: {email}")
            if reports_to:
                rel = "reports to you" if reports_to == agent.id else f"reports to {reports_to}"
                bits.append(f"  {rel}.")
            if agent.id in manages:
                bits.append(
                    "  You manage this person — delegate async, give clear briefs, don't expect agent-speed turnaround."
                )
            lines.append("- " + "\n".join(bits))
        return "\n".join(lines)

    # Outbound throttle — an unanswered ask must not become a 40-message storm.
    # Cap re-sends per (recipient, thread) and space them out. This is a dumb
    # last-ditch backstop ONLY; the real brake is the calculated-action
    # deliberation (_calculated_action_context) that makes the agent reason
    # before reaching out. A reply allows ONE more send, it does NOT wipe the
    # cap (see _clear_awaiting_for_senders) — that wipe was what let two agents
    # ping-pong "good call" acks forever.
    _OUTBOX_MAX_SENDS = 3
    _OUTBOX_DEBOUNCE_S = 6 * 3600
    # Humans (founder contacts, anyone off the workforce domain) get one
    # unanswered follow-up per DAY, not one per 6h — see _queue_outbound_email.
    _OUTBOX_HUMAN_DEBOUNCE_S = 24 * 3600

    # A thread messaged within this window is "still warm" — a follow-up adds
    # nothing; the brake says HOLD and wait for a reply.
    _RECHASE_HOLD_HOURS = 24.0

    @staticmethod
    def _thread_key(to: Any, subject: str) -> str:
        """Stable key for a conversation: first recipient + normalised subject."""
        addr = to[0] if isinstance(to, list) and to else to
        addr = str(addr or "").strip().lower()
        s = (subject or "").lower().strip()
        while True:
            s2 = re.sub(r"^(re|fwd|fw)\s*:\s*", "", s).strip()
            if s2 == s:
                break
            s = s2
        return f"{addr}|{s[:80]}"

    def _load_outbox_ledger(self, agent: Agent) -> dict:
        import json

        p = agent.directory / "outbox" / ".threads.json"
        if not p.exists():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return {}

    def _save_outbox_ledger(self, agent: Agent, led: dict) -> None:
        import json

        p = agent.directory / "outbox" / ".threads.json"
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(led), encoding="utf-8")
        except OSError:
            pass

    def _clear_awaiting_for_senders(self, agent: Agent, seen: dict[str, float]) -> None:
        """A GENUINELY NEW reply frees one slot on that thread so a real
        back-and-forth continues — but old mail must NOT keep clearing it.

        ``seen`` maps sender-address -> latest inbound file mtime (epoch). The
        caller builds it from inbox/ AND inbox/read/, so it includes EVERYONE who
        has ever written — and read/ never empties. The previous version cleared
        the throttle for all of them every reassess (and popped the debounce),
        which let the same acknowledgement fire 4× in a minute: each ~11s
        reassess wiped the debounce because the counterpart's month-old mail was
        still sitting in read/. Fix: only clear a thread when the sender's latest
        inbound is NEWER than our last send on it — i.e. an actual reply since we
        wrote, not stale history. Then decrement the count and lift the debounce
        for a prompt response; otherwise leave the entry (and its debounce) alone.
        """
        from datetime import datetime

        if not seen:
            return
        led = self._load_outbox_ledger(agent)
        changed = False
        for e in led.values():
            to = str(e.get("to", "")).lower()
            reply_mtime = seen.get(to)
            if reply_mtime is None:
                continue
            try:
                last_ts = (
                    datetime.fromisoformat(str(e.get("last"))).timestamp() if e.get("last") else 0.0
                )
            except (ValueError, TypeError):
                last_ts = 0.0
            if reply_mtime <= last_ts:
                continue  # no NEW reply since we last wrote — keep the debounce
            # Clear AT MOST ONCE per distinct reply. Without this, anything
            # that refreshes an inbound file's mtime (a re-delivered message,
            # an inbox sync) re-cleared the throttle on every reassess — which
            # is how the founder got two near-identical mails 69 seconds
            # apart: send → mtime race re-clears → send again.
            if reply_mtime <= float(e.get("cleared_for", 0.0) or 0.0):
                continue  # this reply already spent its one clear
            e["cleared_for"] = reply_mtime
            new_count = max(0, int(e.get("count", 0)) - 1)
            e["count"] = new_count
            e.pop("last", None)  # a real reply → allow a prompt response
            changed = True
        if changed:
            self._save_outbox_ledger(agent, led)

    def _queue_outbound_email(self, agent: Agent, spec: dict) -> None:
        """Queue an outbound email to the agent's outbox for the node to send."""
        import json
        import uuid
        from datetime import UTC, datetime

        to = spec.get("to")
        body = spec.get("body") or spec.get("text") or ""
        if not to or not body:
            logger.info("Agent %s email had no recipient/body — ignored.", agent.id)
            return

        # Throttle re-sends on the same thread while awaiting a reply.
        # HUMANS get a longer debounce than agents: chasing a colleague-agent
        # twice in a working day is fine; chasing the founder at 05:25 and
        # again at 14:59 reads as nagging — one unanswered follow-up per day
        # is the ceiling for anyone outside the workforce.
        now = datetime.now(UTC)
        key = self._thread_key(to, spec.get("subject", ""))
        debounce_s = float(self._OUTBOX_DEBOUNCE_S)
        try:
            first_to = str(to[0] if isinstance(to, list) and to else to or "").lower()
            m = re.search(r"[\w.+-]+@([\w.-]+)", first_to)
            to_domain = m.group(1) if m else ""
            meta = self._email_meta()
            workforce = str(meta.get("domain") or "").lower()
            founder_addrs = set()
            for c in meta.get("contacts") or []:
                fm = re.search(r"[\w.+-]+@[\w.-]+", str(c.get("address", "")))
                if fm:
                    founder_addrs.add(fm.group(0).lower())
            addr_m = re.search(r"[\w.+-]+@[\w.-]+", first_to)
            addr = addr_m.group(0) if addr_m else first_to
            if addr in founder_addrs or (workforce and to_domain != workforce):
                debounce_s = self._OUTBOX_HUMAN_DEBOUNCE_S
        except Exception:
            logger.debug("human-debounce classification failed", exc_info=True)
        led = self._load_outbox_ledger(agent)
        entry = led.get(key)
        if entry:
            count = int(entry.get("count", 0))
            try:
                last = datetime.fromisoformat(str(entry.get("last")))
            except ValueError:
                last = None
            if count >= self._OUTBOX_MAX_SENDS:
                logger.info(
                    "Suppressed re-send for %s to %s (%d already sent, awaiting reply): %s",
                    agent.id,
                    to,
                    count,
                    spec.get("subject"),
                )
                self._emit("email.suppressed", agent_id=agent.id, to=to, reason="max_sends")
                return
            if last and (now - last).total_seconds() < debounce_s:
                logger.info(
                    "Suppressed re-send for %s to %s (debounce, awaiting reply): %s",
                    agent.id,
                    to,
                    spec.get("subject"),
                )
                self._emit("email.suppressed", agent_id=agent.id, to=to, reason="debounce")
                return
            entry["count"] = count + 1
            entry["last"] = now.isoformat()
        else:
            entry = {
                "to": str(to[0] if isinstance(to, list) and to else to),
                "subject": spec.get("subject", ""),
                "count": 1,
                "last": now.isoformat(),
            }
        led[key] = entry
        self._save_outbox_ledger(agent, led)

        outbox = agent.directory / "outbox" / "email"
        try:
            outbox.mkdir(parents=True, exist_ok=True)
            mid = uuid.uuid4().hex
            (outbox / f"{mid}.json").write_text(
                json.dumps(
                    {
                        "to": to,
                        "cc": spec.get("cc"),
                        "subject": spec.get("subject", ""),
                        "body": body,
                        # Kept apart from the body on purpose: the node rewrites
                        # the body for voice before sending, and appends this
                        # after, verbatim. The sender's words cannot replace it.
                        "system_footer": self._mission_stamp(agent, to),
                        "in_reply_to": spec.get("in_reply_to"),
                        "queued_at": datetime.now(UTC).isoformat(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            logger.info("Agent %s queued email to %s: %s", agent.id, to, spec.get("subject"))
            self._emit("email.queued", agent_id=agent.id, to=to)
        except OSError:
            logger.warning("Could not queue outbound email for %s", agent.id)

    # Blocks that need a human with admin powers (the operator/founder), not
    # just a manager's decision — credentials, access, provisioning, config.
    _OPERATOR_KEYWORDS = (
        "operator",
        "admin",
        "provision",
        "configure",
        "config",
        "credential",
        "access",
        "permission",
        "token",
        "directory",
        "install",
        "deploy key",
        "dns",
        "billing",
        "api key",
        "secret",
        "onboard",
        "add me",
        "grant",
    )

    # Words that mark a task as high-stakes even if its priority is modest —
    # irreversible / outward-facing / money / people / production actions.
    _HIGH_STAKES_KEYWORDS = (
        "delete",
        "remove",
        "drop",
        "irreversible",
        "production",
        "prod ",
        "deploy",
        "release",
        "migrate",
        "refund",
        "payment",
        "invoice",
        "contract",
        "hire",
        "fire",
        "terminate",
        "reassign",
        "let go",
        "publish",
        "announce",
        "press",
        "customer",
        "client",
        "legal",
        "security",
        "credential",
        "secret",
        "rotate key",
        "shut down",
        "decommission",
        "uninstall",
        "wipe",
        "merge to main",
        "force push",
    )

    def _deliberation_context(self, task: Task) -> str:
        """A System-2 block for high-stakes tasks — empty for ordinary ones.

        High-stakes = critical priority OR a description that names an
        irreversible / outward-facing / money / people / production action. For
        those, the agent must deliberate before it acts: enumerate options, the
        likely outcome and what could go wrong for each, whether it's
        reversible, and only then commit (or escalate if it can't be sure). This
        is how an agent 'plays out' an action — by reasoning, not by a separate
        prediction engine.
        """
        desc = (task.description or "").lower()
        high_stakes = task.priority >= 2 or any(k in desc for k in self._HIGH_STAKES_KEYWORDS)
        if not high_stakes:
            return ""
        return (
            "## 🧭 Deliberate before you act — this is a high-stakes task\n\n"
            "Do NOT jump straight to doing. Think it through first, in your "
            "reasoning, then act:\n"
            "1. **Options** — what are the 2–3 ways you could handle this?\n"
            "2. **Consequences** — for each, what's the likely outcome and what "
            "could go wrong? Who is affected?\n"
            "3. **Reversibility** — is it undoable if you're wrong? Irreversible "
            "actions (deleting, sending to a customer, anything in production, "
            "money, people decisions) demand the most care.\n"
            "4. **Decide** — pick the option with the best outcome/risk balance "
            "and say WHY. If you cannot be confident it's safe, do NOT proceed: "
            "escalate to a human instead.\n\n"
            "Then carry out your chosen course and report what you did."
        )

    def _blocker_signature(self, task: Task) -> str:
        """A stable, fuzzy key for 'the same blocker'. Prefer the error (the
        actual failure), fall back to the description; strip noise so trivially
        different wordings of the same wall still collapse to one signature."""

        raw = (getattr(task, "error", "") or task.description or "").lower()
        raw = re.sub(r"[^a-z0-9 ]+", " ", raw)
        return " ".join(raw.split())[:120]

    def _check_blocker_tripwire(self, agent: Agent, task: Task) -> None:
        """Count recurring blocker signatures; force a human escalation once the
        same one trips the threshold.

        This is the fix for an agent quietly re-failing (or inventing a
        workaround) on the same wall instead of asking for help. We persist a
        per-signature counter (TTL-pruned), and when it crosses the threshold we
        route an escalation to a human — once per tripped signature, so it
        doesn't spam — even though the agent itself never raised one.
        """
        import json
        from datetime import UTC, datetime

        sig = self._blocker_signature(task)
        if not sig:
            return
        path = agent.directory / "blockers.json"
        rows: dict[str, dict] = {}
        if path.exists():
            try:
                rows = json.loads(path.read_text(encoding="utf-8")) or {}
            except (ValueError, OSError):
                rows = {}
        now = datetime.now(UTC)
        # TTL-prune stale signatures so a slow trickle over weeks doesn't trip.
        fresh: dict[str, dict] = {}
        for k, v in rows.items():
            try:
                seen = datetime.fromisoformat(str(v.get("last_seen")))
            except (ValueError, TypeError):
                seen = now
            if (now - seen).total_seconds() <= self._BLOCKER_TTL_HOURS * 3600:
                fresh[k] = v
        rows = fresh

        row = rows.get(sig) or {"count": 0, "tripped": False, "task": task.description}
        row["count"] = int(row.get("count", 0)) + 1
        row["last_seen"] = now.isoformat()
        row["task"] = task.description
        rows[sig] = row

        newly_tripped = row["count"] >= self._BLOCKER_TRIP_THRESHOLD and not row.get("tripped")
        if newly_tripped:
            row["tripped"] = True
        try:
            path.write_text(json.dumps(rows, indent=2), encoding="utf-8")
        except OSError:
            logger.debug("could not persist blockers", exc_info=True)

        if newly_tripped:
            detail = (getattr(task, "error", "") or task.description or "").strip()
            logger.warning(
                "Blocker tripwire for %s: '%s' hit %sx — forcing escalation",
                agent.id,
                sig,
                row["count"],
            )
            try:
                self._route_escalation(
                    agent,
                    task.description,
                    f"I've hit the same blocker {row['count']} times and can't "
                    f"clear it myself: {detail}. I've tried and it keeps "
                    f"failing — I need help to unblock this rather than keep "
                    f"retrying.",
                )
            except Exception:
                logger.exception("Tripwire escalation failed for %s", agent.id)
            # Failing on the same thing over and over is being blocked without
            # saying so: the same question is asked.
            try:
                held: set[Any] = getattr(self, "_route_asks", None) or set()
                self._route_asks = held
                ask = asyncio.get_running_loop().create_task(
                    self._with_another_route(agent, task.description, detail)
                )
                held.add(ask)
                ask.add_done_callback(held.discard)
            except RuntimeError:
                pass  # no loop running: nothing to ask on

    async def _weigh_proofs(self) -> None:
        """Have a member who took no part weigh each proof the team has
        finished: is the end so, or has its reading moved?"""
        from datetime import UTC

        from cortiva.core import missions as _ms
        from cortiva.core import routes as _rt

        for row in await asyncio.to_thread(_ms.unweighed, self.agents_dir):
            m, cond, proof = row["mission"], row["condition"], row["proof"]
            mid, cid = str(m["mission_id"]), str(cond["id"])
            part = {str((proof.get("shown") or {}).get("by") or "").lower()}
            part |= {
                str(s.get("by") or "").lower()
                for s in proof.get("seen") or []
                if isinstance(s, dict)
            }
            team = [str(t).lower() for t in m.get("team") or [] if str(t).lower() in self.agents]
            who = next((t for t in team if t not in part), None) or next(iter(team), None)
            if who is None:
                continue
            try:
                from cortiva.core import asks as _as

                row["told"] = _as.for_hands(
                    _as.of(self.agents_dir, mid), self._mission_setter(m)[0]
                )
            except Exception:
                logger.debug("what was said since failed for a weighing", exc_info=True)
            self._meter_model_call(self.agents[who], "weigh")
            response = await self.consciousness.think(
                agent_id=who,
                context=_rt.SYSTEM,
                prompt=_ms.weigh_prompt(row),
                priority=Priority.HIGH,
                max_tokens=8000,
                metadata={"call_type": "weigh", "ponder": True},
            )
            so, why = _ms.parse_weigh(str(response.content or ""))
            if so is None:
                logger.info("Mission %s: %s gave no verdict weighing %s", mid, who, cid)
                continue
            _ms.record_weigh(self.agents_dir, mid, cid, so, why, who)
            logger.info(
                "Mission %s: %s weighed the team's proof of %s: %s (%s)",
                mid,
                who,
                cid,
                "so" if so else "NOT SO",
                why[:300],
            )
            if so:
                continue
            # A proof refused is the moment to ask how the end is reached:
            # the team is asked now, not after another half day of standing.
            entry = _ms.load_state(self.agents_dir).get(mid) or {}
            since = str(entry.get("first_checked_at") or "")
            age = _ms._age(_ms._hours_between(since, datetime.now(UTC)))
            owed: dict[tuple[str, str], dict[str, Any]] = getattr(self, "_asks_owed", None) or {}
            self._asks_owed = owed
            owed[(mid, cid)] = {
                "mission_id": mid,
                "title": str(m.get("title") or mid),
                "condition": cid,
                "describe": str(cond.get("describe") or cid),
                "observed": f"the team's proof was weighed and found not so: {why[:240]}",
                "not_met_for": age,
                "still_for": age,
                "still_hours": 24.0,
                # The one who showed it first: they know the ground best.
                "who": list(
                    dict.fromkeys(
                        w
                        for w in (str((proof.get("shown") or {}).get("by") or "").lower(), *team)
                        if w in self.agents
                    )
                ),
            }

    async def _ask_where_still(self) -> None:
        """Put the two questions to the team where a mission has stood still.
        Nobody has to say they are blocked: the system holds the fact."""

        from cortiva.core import missions as _ms
        from cortiva.core import routes as _rt

        if getattr(self, "_asking_still", False):
            return
        self._asking_still = True
        try:
            owed: dict[tuple[str, str], dict[str, Any]] = getattr(self, "_asks_owed", None) or {}
            self._asks_owed = owed
            rows = {(r["mission_id"], r["condition"]): r for r in owed.values()}
            for r in _ms.standing_still(self.agents_dir):
                rows[(r["mission_id"], r["condition"])] = r
            missions = {str(m["mission_id"]): m for m in _ms.load(self.agents_dir)}
            for key, row in rows.items():
                m = missions.get(row["mission_id"])
                if m is None:
                    owed.pop(key, None)
                    continue
                # Where the lead has laid out the way to the end, a team
                # standing still is steered by the lead from what was found.
                # Asked one by one for a bold idea instead, five members
                # finished 565 new things to catch or fetch people in a
                # fortnight and not one look at what was already there
                # (Mini-2, 19 Nov to 3 Dec 2026).
                from cortiva.core import stages as _st

                if _st.of(self.agents_dir, row["mission_id"]) is not None:
                    owed.pop(key, None)
                    _ms.record_still_ask(
                        self.agents_dir, row["mission_id"], row["condition"], row["who"]
                    )
                    self._stages_at = 0.0
                    continue
                # Nobody chooses a route before someone has looked at what
                # the business already has.
                page = self._team_page(m, row["who"])[0]
                if not page:
                    owed[key] = row
                    continue
                # A page that lacks a heading is added to while the team
                # goes on choosing; it does not hold them up.
                if not _rt.missing_headings(page):
                    try:
                        await self._ask_to_see(m)
                    except Exception:
                        logger.exception("asking what could be made seen failed")
                owed.pop(key, None)
                await self._ask_team_about(row)
        finally:
            self._asking_still = False

    async def _ask_to_see(self, mission: dict[str, Any]) -> None:
        """Ask the one who wrote the page what of the unknown the team could
        make known, and give them that as work. Once for each page."""
        import hashlib
        import uuid

        from cortiva.core import missions as _ms
        from cortiva.core import routes as _rt

        note, who, _when = _ms.have_note(self.agents_dir, mission)
        agent = self.agents.get(who)
        if not note or agent is None:
            return
        mid = str(mission["mission_id"])
        seen: dict[str, str] = getattr(self, "_see_asked", None) or {}
        self._see_asked = seen
        stamp = hashlib.sha256(note.encode()).hexdigest()
        if seen.get(mid) == stamp:
            return
        if agent.task_queue is None:
            agent.task_queue = TaskQueue(tasks=[])
        queue = agent.task_queue.tasks
        if any(
            (t.description or "").startswith(_rt.SEE_MARK)
            and t.status in ("pending", "in_progress")
            for t in queue
        ):
            return
        seen[mid] = stamp
        self._meter_model_call(agent, "route")
        response = await self.consciousness.think(
            agent_id=agent.id,
            context=_rt.SYSTEM,
            prompt=_rt.see_prompt(note),
            priority=Priority.HIGH,
            max_tokens=8000,
            metadata={"call_type": "route", "ponder": True},
        )
        unknown, can, build = _rt.parse_see(str(response.content or ""))
        if not unknown:
            logger.info("Mission %s: %s finds nothing that matters unknown on the page", mid, who)
            return
        if not can or not build:
            logger.info(
                "Mission %s: %s says the team cannot make known '%s' with what it holds (%s)",
                mid,
                who,
                unknown[:120],
                build[:160],
            )
            return
        text = _rt.see_text(unknown, build, str(_ms.have_path(self.agents_dir, who, mid)))
        top = max((t.priority for t in queue), default=1)
        queue.insert(0, Task(id=uuid.uuid4().hex[:12], description=text, priority=top))
        logger.info(
            "Mission %s: %s is to make seen what the page says is not known (%s): %s",
            mid,
            who,
            unknown[:120],
            build[:200],
        )

    def _own_acts(self, mission: dict[str, Any]) -> list[tuple[str, int, str]]:
        """What the mission's team's own stations did in the last week."""
        team = {str(t).lower() for t in mission.get("team") or []}
        dirs = [a.directory for aid, a in sorted(self.agents.items()) if aid in team]
        try:
            return _factory.own_acts(dirs, since=time.time() - 7 * 86400)
        except Exception:
            logger.debug("could not read the team's own station runs", exc_info=True)
            return []

    def _team_page(
        self, mission: dict[str, Any], who: list[str] | None = None
    ) -> tuple[str, str, str]:
        """``(text, who wrote it, when)`` for the team's page on what the
        business has and what the team holds, with a member asked to write
        it where there is none, to add what it lacks, and to look again
        where it is past its fresh days.

        Asking for the page was part of asking a team that stood still for
        ideas. Once a lead laid out the way to the end that asking stopped,
        and nothing else asked: the page was last written on 3 Dec and went
        out of use on 10 Dec with nobody told (Mini-2, 2026)."""
        from cortiva.core import missions as _ms
        from cortiva.core import routes as _rt

        note, by, when = _ms.have_note(self.agents_dir, mission)
        missing = _rt.missing_headings(note) if note else ()
        old = bool(note) and _ms.have_due(self.agents_dir, mission)
        if not note or missing or old:
            team = [str(t).lower() for t in mission.get("team") or []]
            able = [w for w in (who or team) if w in self.agents]
            # Whoever wrote the page that stands knows the ground best.
            able.sort(key=lambda w: w != by)
            if not note:
                self._ask_to_look(mission, able)
            elif old:
                at = _ms.have_path(self.agents_dir, by, str(mission["mission_id"]))
                self._ask_to_look(mission, able, missing, stands=f"{by}'s of {when}, at {at}")
            else:
                self._ask_to_look(mission, able, missing)
        return note, by, when

    def _ask_to_look(
        self,
        mission: dict[str, Any],
        who: list[str],
        missing: tuple[str, ...] = (),
        stands: str = "",
    ) -> None:
        """Have one member write down what the business already has. Asked of
        the next member if the page is not there six hours on."""
        import uuid

        from cortiva.core import missions as _ms
        from cortiva.core import routes as _rt

        mid = str(mission["mission_id"])
        asked: dict[str, tuple[float, int]] = getattr(self, "_look_asked", None) or {}
        self._look_asked = asked
        at, turn = asked.get(mid, (0.0, -1))
        if time.time() - at < 6 * 3600:
            return
        able = [w for w in who if w in self.agents]
        if not able:
            return
        turn += 1
        member = able[turn % len(able)]
        asked[mid] = (time.time(), turn)
        agent = self.agents[member]
        if agent.task_queue is None:
            agent.task_queue = TaskQueue(tasks=[])
        queue = agent.task_queue.tasks
        text = _rt.look_text(
            str(mission.get("title") or mid),
            str(mission.get("intent") or ""),
            str(_ms.have_path(self.agents_dir, member, mid)),
            missing,
            self._own_acts(mission),
            stands,
        )
        if not any(
            (t.description or "") == text and t.status in ("pending", "in_progress") for t in queue
        ):
            top = max((t.priority for t in queue), default=1)
            queue.insert(0, Task(id=uuid.uuid4().hex[:12], description=text, priority=top))
        logger.info(
            "Mission %s: %s is asked to look at what the business already has, before "
            "anyone chooses a route",
            mid,
            member,
        )

    async def _ask_team_about(self, row: dict[str, Any]) -> None:
        """Put the two questions to each member named in ``row``."""
        import json as _json

        from cortiva.core import missions as _ms
        from cortiva.core import routes as _rt

        _ms.record_still_ask(self.agents_dir, row["mission_id"], row["condition"], row["who"])
        named: list[str] = []
        logger.info(
            "Mission %s: condition %s not met for %s and nothing moved for %s; asking %s",
            row["mission_id"],
            row["condition"],
            row["not_met_for"],
            row["still_for"],
            ", ".join(row["who"]) or "nobody (no one named on the team)",
        )
        for who in row["who"]:
            agent = self.agents.get(who)
            if agent is None:
                continue
            finished: list[str] = []
            try:
                floor = time.time() - float(row["still_hours"]) * 3600
                ledger = self.agents_dir / who / self._DONE_LEDGER
                for line in ledger.read_text(encoding="utf-8").splitlines():
                    rec = _json.loads(line)
                    if float(rec.get("at") or 0) >= floor:
                        finished.append(str(rec.get("description") or "")[:90])
            except (OSError, ValueError):
                pass
            task, wall = _rt.still_text(row, finished[-8:])
            try:
                await self._with_another_route(agent, task, wall, still=True, taken=named)
            except Exception:
                logger.exception("Asking %s about a mission standing still failed", who)

    async def _with_another_route(
        self,
        agent: Agent,
        task_desc: str,
        obstacle: str,
        *,
        still: bool = False,
        taken: list[str] | None = None,
    ) -> str:
        """Ask a member who cannot go on what the work was for and how else
        to get there, queue their answer as their next task, and return what
        they said was in the way with what they are doing meanwhile."""
        import uuid

        from cortiva.core import missions as _ms
        from cortiva.core import routes as _rt

        if not _rt.is_obstacle(obstacle) or task_desc.startswith(_rt.MARK):
            return obstacle
        # One ask per piece of work: the same wall told to three people is
        # one wall.
        asked: dict[tuple[str, str], float] = getattr(self, "_route_asked", None) or {}
        self._route_asked = asked
        key = (agent.id, task_desc[:120])
        if time.time() - asked.get(key, 0.0) < 6 * 3600:
            return obstacle
        # A member already holding another route has one to take: thirty-eight
        # were handed to one member in two days, and none was taken.
        if not still and any(
            (t.description or "").startswith(_rt.MARK) and t.status in ("pending", "in_progress")
            for t in (agent.task_queue.tasks if agent.task_queue else [])
        ):
            return obstacle
        goal = standing = have = page = ""
        try:
            mine = _ms.for_agent(_ms.load(self.agents_dir), agent.id)
            # Nobody chooses a route before someone has looked at what the
            # business already has: the help asked for still goes, and the
            # page is asked for. Without it nothing says what the team
            # holds, and what was named in those days was sent to the
            # founder as under way (see ``missions.have_note``).
            pages = [(m, *self._team_page(m)) for m in mine]
            if mine and not any(note for _, note, _, _ in pages):
                logger.info(
                    "Route: %s is not asked for another way yet: nobody has written down "
                    "what the business has and what the team holds",
                    agent.id,
                )
                return obstacle
            state = _ms.load_state(self.agents_dir)
            goal = "\n".join(
                f"- {m['title']}: {str(m.get('intent') or '').strip()} {_ms._why_line(m)}"
                for m in mine
            )
            read: list[str] = []
            for m in mine:
                conds = (state.get(str(m["mission_id"])) or {}).get("conditions") or {}
                for cond in m["end_state"]:
                    seen = conds.get(str(cond["id"])) or {}
                    if seen.get("met"):
                        read.append(f"- reads as working: {str(cond['describe'])[:200]}")
                    elif seen:
                        read.append(
                            f"- reads as not so: {str(cond['describe'])[:200]} "
                            f"({str(seen.get('observed') or '')[:140]})"
                        )
            standing = "\n".join(read)
            for m, note, by_whom, when in pages:
                if note:
                    have = _rt.have_block(note, by_whom, when, self._own_acts(m))
                    page = note
                    break
        except Exception:
            logger.debug("no mission readings for %s", agent.id, exc_info=True)
        asked[key] = time.time()

        async def _ask(prompt: str) -> str:
            self._meter_model_call(agent, "route")
            response = await self.consciousness.think(
                agent_id=agent.id,
                context=_rt.SYSTEM,
                prompt=prompt,
                priority=Priority.HIGH,
                # Pondered, not answered: see the adapter's note on "ponder".
                max_tokens=8000,
                metadata={"call_type": "route", "ponder": True},
            )
            return str(response.content or "")

        # First, what is it blocking; then, how else to that.
        first = await _ask(_rt.what_prompt(task_desc, obstacle, standing, still=still, goal=goal))
        closed, end, untouched = _rt.parse_what(first)
        needs, by = _rt.parse_needs(first)
        if not end:
            logger.info("Route: %s could not say what is blocked by: %s", agent.id, obstacle[:120])
            return obstacle
        logger.info(
            "Route: %s says what is blocked is one route (%s) to: %s; it needs: %s",
            agent.id,
            closed[:100],
            end[:120],
            f"{needs[:140]} (by: {by[:60] or 'the team'})" if needs else "(not said)",
        )
        # Where the end needs someone outside the team to act, the question
        # is how to bring that about, not how else to build it.
        how = (
            _rt.reach_prompt(needs, by, goal, taken, have)
            if by
            else _rt.prompt(end, closed or obstacle, untouched, goal, taken, needs, have)
        )
        route, bold = _rt.parse(await _ask(how))
        if by:
            end = needs
        # A place to start that needs what nobody on the team holds is
        # declined when its turn comes. Checked now, against the page, it is
        # kept as a bolder idea and the member names what they can do today.
        if route and page:
            held, missing, instead = _rt.parse_held(await _ask(_rt.held_prompt(route, page)))
            if held is False:
                logger.info(
                    "Route: %s's place to start needs what the team does not hold (%s): %s",
                    agent.id,
                    missing[:140] or "not said",
                    route[:140],
                )
                lacking = f" It needs: {missing}." if missing else ""
                bold = [f"{route}{lacking}"[:400], *bold][:3]
                route = instead
        if taken is not None and route:
            taken.append(route)
        if agent.task_queue is None:
            agent.task_queue = TaskQueue(tasks=[])
        queue = agent.task_queue.tasks
        open_now = {t.description or "" for t in queue if t.status in ("pending", "in_progress")}
        # The queue works the highest number first: the place to start goes
        # ahead of whatever was next, the bolder ideas behind it.
        top = max((t.priority for t in queue), default=1)
        low = min((t.priority for t in queue), default=1)
        # What is kept for later is not put to the person asked for help: a
        # request for one access reached the founder with two such ideas set
        # out as options to weigh (Mini-2, 16 Dec 2026).
        told: list[str] = []
        for idea in bold:
            if self._kept_for_later(agent, idea):
                logger.info("Route: %s's bolder idea is kept for later: %s", agent.id, idea[:160])
                continue
            told.append(idea)
            text = _rt.bold_text(idea, end)
            if text not in open_now:
                queue.append(Task(id=uuid.uuid4().hex[:12], description=text, priority=low))
            logger.info("Route: %s has a bolder idea for '%s': %s", agent.id, end[:80], idea[:160])
        if not route:
            logger.info("Route: %s named nowhere to start past: %s", agent.id, obstacle[:120])
            return f"{obstacle}\n\n{_rt.meanwhile('', end, told)}"
        text = _rt.task_text(route, end, task_desc, still=still)
        if text not in open_now:
            queue.insert(0, Task(id=uuid.uuid4().hex[:12], description=text, priority=top))
        logger.info("Route: %s takes another way to '%s': %s", agent.id, end[:80], route[:160])
        return f"{obstacle}\n\n{_rt.meanwhile(route, end, told)}"

    def _route_escalation(self, agent: Agent, task_desc: str, escalation: str) -> None:
        """Send a blocked agent's escalation to a human who can act on it.

        Manager for an ordinary block; the founder (with the manager cc'd —
        "boss in flow") when it needs operator/admin powers the manager can't
        grant. This is what turns escalation from a dead local file into a real
        request that reaches someone — the chain of command actually working.
        """
        if self.org is None:
            return

        # A real escalation names something the agent genuinely can't resolve.
        # Don't email the hollow ones ("None", "Nothing's blocking me", "already
        # escalated", "nothing yet") — those were flooding inboxes with
        # look-alike non-blocks. If there's no actual ask, it's not an escalation.
        esc = (escalation or "").strip()
        if len(esc) < 8 or esc.lower().lstrip(" .—-").startswith(
            ("none", "nothing", "n/a", "na ", "no blocker", "nope", "no, ")
        ):
            logger.info(
                "Skipping hollow escalation from %s (no real blocker: %r)",
                agent.id,
                esc[:60],
            )
            return

        # Reality veto (#282): the last line of defence. Even with identity,
        # procedures and memory all reconciled, the local model can CONFABULATE a
        # blocker in the moment ("outbound email channel unavailable per operator
        # notice… once the adapter is configured") and emit it as an escalation.
        # Reality gets the final say at the output gate: if the escalation claims
        # a capability is down/route-around that the probe says is LIVE, we do
        # NOT send it — a tested-live capability is never a real blocker. This
        # cannot be confabulated around because it's checked against the probe,
        # not the model's belief.
        if self._escalation_contradicts_reality(esc):
            logger.warning(
                "VETOED escalation from %s — it claims a capability is down that "
                "is tested LIVE (phantom blocker): %r",
                agent.id,
                esc[:80],
            )
            return

        founder = ""
        for c in self._email_meta().get("contacts") or []:
            a = str(c.get("address") or "").strip()
            if a:
                founder = a
                break

        # Resolve the agent's manager from the full org chart (cross-node).
        mgr_id, mgr_email = self._resolve_manager(agent.id)

        subject = f"[Blocked] {task_desc[:80]}"
        # Factual brief — the node's voice pass rewrites this into the agent's
        # own words before it sends, so keep it plain here.
        body = (
            f"I need to escalate a blocker I can't clear myself.\n\n"
            f"Task: {task_desc}\n\n"
            f"What I need: {esc}\n\n"
            f"— {agent.id}"
        )

        # Escalate UP THE CHAIN. An IC's blocker goes to its MANAGER, who either
        # resolves it or escalates further up themselves. The founder is only
        # ever reached as the CEO's manager (reports_to: human-founder) — we
        # never skip levels to the founder, whatever the blocker's wording.
        if mgr_id.startswith("human"):
            # This agent reports to the founder (i.e. the CEO).
            if founder:
                self._queue_outbound_email(
                    agent,
                    {"to": founder, "subject": subject, "body": body},
                )
            else:
                logger.warning(
                    "Escalation for %s reports to the founder but no founder contact is configured",
                    agent.id,
                )
        elif mgr_email:
            self._queue_outbound_email(
                agent,
                {"to": mgr_email, "subject": subject, "body": body},
            )
        else:
            # No manager resolvable — do NOT dump on the founder. With the org
            # directory pushed from HQ this is rare (missing roster); log it so
            # the gap is visible rather than silently re-routing up.
            logger.warning(
                "Escalation for %s could not be routed to a manager (mgr_id=%r); "
                "not escalating to the founder — check the org directory push.",
                agent.id,
                mgr_id,
            )

    # ------------------------------------------------------------------
    # Document store — read (delivered by node from HQ) + write (outbox)
    # ------------------------------------------------------------------

    _DOC_VISIBILITIES = ("private", "department", "org")
    _DOC_CONTEXT_CAP = 8  # docs surfaced per wake
    _DOC_SNIPPET_CHARS = 1800  # per-doc content budget in context

    def _queue_outbound_document(self, agent: Agent, spec: dict) -> None:
        """Queue a document to the agent's outbox for the node to store at HQ."""
        import json
        import uuid
        from datetime import UTC, datetime

        title = (spec.get("title") or "").strip()
        content = spec.get("content")
        if content is None:
            content = spec.get("body") or spec.get("text") or ""
        if not title or not content:
            logger.info("Agent %s document had no title/content — ignored.", agent.id)
            return
        vis = (spec.get("visibility") or "private").strip().lower()
        if vis not in self._DOC_VISIBILITIES:
            vis = "private"
        outbox = agent.directory / "outbox" / "documents"
        try:
            outbox.mkdir(parents=True, exist_ok=True)
            did = uuid.uuid4().hex
            (outbox / f"{did}.json").write_text(
                json.dumps(
                    {
                        "title": title,
                        "content": content,
                        "visibility": vis,
                        "department": (spec.get("department") or "").strip(),
                        "filename": (spec.get("filename") or "").strip(),
                        "tags": spec.get("tags") or [],
                        "description": (spec.get("description") or "").strip(),
                        "queued_at": datetime.now(UTC).isoformat(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            logger.info("Agent %s queued document '%s' (vis=%s)", agent.id, title, vis)
            self._emit("document.queued", agent_id=agent.id, title=title, visibility=vis)
        except OSError:
            logger.warning("Could not queue outbound document for %s", agent.id)

    def _documents_context(self, agent: Agent) -> str:
        """Render the documents the node has delivered to this agent.

        The node writes docs the agent may read (per the store's ACL) as
        ``<agent>/documents/<doc_id>.json`` ({title, description, content,
        visibility, owner, updated_at}). Surfaced standing each wake so the
        agent can use shared knowledge (handbook, finance references, …)."""
        import json

        ddir = agent.directory / "documents"
        if not ddir.is_dir():
            return ""
        files = sorted(p for p in ddir.glob("*.json") if p.is_file())
        if not files:
            return ""
        items: list[dict] = []
        for p in files:
            try:
                items.append(json.loads(p.read_text(encoding="utf-8")))
            except (ValueError, OSError):
                continue
        if not items:
            return ""
        items.sort(key=lambda d: str(d.get("updated_at", "")), reverse=True)
        lines = [
            "## Documents (shared with you)\n",
            "Reference material in the company document store you can read. "
            "Use it where relevant; don't act on it unless it's pertinent.\n",
        ]
        for d in items[: self._DOC_CONTEXT_CAP]:
            title = d.get("title", "untitled")
            owner = d.get("owner_display") or d.get("owner") or ""
            vis = d.get("visibility", "")
            meta = ", ".join(x for x in (vis, f"by {owner}" if owner else "") if x)
            body = (d.get("content") or "").strip()
            if len(body) > self._DOC_SNIPPET_CHARS:
                body = body[: self._DOC_SNIPPET_CHARS] + "\n…(truncated)"
            lines.append(f"\n### {title}" + (f"  _({meta})_" if meta else ""))
            if d.get("description"):
                lines.append(f"_{d['description']}_")
            lines.append(body)
        extra = len(items) - self._DOC_CONTEXT_CAP
        if extra > 0:
            lines.append(f"\n_…and {extra} more document(s) available._")
        return "\n".join(lines)

    def _documents_capability_context(self, agent: Agent) -> str:
        """Standing how-to so any agent can publish a document each wake."""
        return (
            "## Document store\n\n"
            "You can save documents to the company store for yourself or "
            "colleagues to read later. Add a `document` object to your "
            "reflection: "
            '{"title": "...", "content": "<markdown>", "visibility": '
            '"private|department|org", "description": "..."}. '
            "Use **private** for your own working notes, **department** to "
            "share with your team, **org** for company-wide references. "
            "Save a document when the output is worth keeping or others will "
            "need it — a report, a record, a reference — not for routine chatter."
        )

    def _goals_context(self, agent_id: str) -> str:
        """Build goals context for planning, if GoalManager is available."""
        try:
            from cortiva.core.goals import GoalManager

            goals_dir = self.agents_dir / ".goals"
            if goals_dir.exists():
                gm = GoalManager(goals_dir)
                return gm.agent_goals_context(agent_id)
        except Exception:
            pass
        return ""

    async def _should_replan(self, agent: Agent, messages: list[Any]) -> bool:
        """Decide whether to rethink the plan now.

        Two voices: the agent's own structural check (too many exceptions,
        urgent message, finished-but-blocked) AND the cognitive stack, which
        says "reassess" when something salient has landed — new inbound, a
        finished/failed task. The latter is what turns a drain-the-checklist
        day into a responsive loop: respond to what's come in, re-shape the
        list, rather than only replanning when things break. The plugin is
        responsible for suppressing reassess on an unchanged world (the cost
        guard), so this stays cheap when nothing has happened.
        """
        # The agent's own structural triggers (exceptions, an urgent message)
        # always count. Beyond those, a plan changes only when something
        # inbound has changed since it was made — never because a cycle
        # ticked.
        if agent.needs_replan(messages):
            return True
        last = self._last_plan_ts.get(agent.id)
        if last and not self._inbound_changed_since(agent, last):
            return False
        try:
            return await self.plugin_manager.dispatch_should_reassess(agent.id, messages)
        except Exception:
            return False

    def _wake_override_active(self, agent: Agent, now: Any = None) -> bool:
        """True if this agent was force-woken (operator/manager) and is still
        inside its grace window — the rota must not re-sleep it yet."""
        until = getattr(agent, "_wake_override_until", None)
        if until is None:
            return False
        from datetime import UTC, datetime

        return (now or datetime.now(UTC)) < until

    def _has_urgent_pending(self, agent: Agent) -> bool:
        """True if the agent still has pending work above routine priority —
        used to hold off exhaustion wind-down so a tired agent never abandons
        something live. Priority >= 1 (HIGH/CRITICAL) counts as urgent."""
        if agent.task_queue is None:
            return False
        return any(
            t.status == "pending" and getattr(t, "priority", 0) >= 1 for t in agent.task_queue.tasks
        )

    # How often an idle agent (empty queue) runs a proactive look-for-work
    # reassess. Far slower than the 30s heartbeat so a quiet agent keeps hunting
    # for value without burning the consciousness budget or the local model.
    _IDLE_REASSESS_INTERVAL_S = 360.0

    async def _idle_reassess(self, agent: Agent, messages: list[Any]) -> bool:
        """Proactive reassess when the queue is empty — throttled.

        A cleared list is a prompt to find the next valuable thing, not a cue to
        sit inert for the rest of a shift (the bug behind agents clocking hours
        with zero consciousness calls). We reassess proactively at a measured
        cadence so the agent keeps looking for work and stays available, while a
        genuinely-empty outcome is honest ("nothing worth doing, rest"). Real
        reassess activity builds legitimate sleep pressure, so the exhaustion
        wind-down still ends the day. Returns True if it ran a conscious call.
        """
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        last = getattr(agent, "_last_idle_reassess", None)
        interval = float(getattr(agent, "_idle_interval_s", self._IDLE_REASSESS_INTERVAL_S))
        if last is not None and (now - last).total_seconds() < interval:
            return False
        agent._last_idle_reassess = now
        try:
            await self._replan(agent, messages, proactive=True)
        except Exception:
            logger.debug(
                "idle proactive reassess failed for %s",
                agent.id,
                exc_info=True,
            )
            return False
        return True

    async def _replan(
        self,
        agent: Agent,
        messages: list[Any],
        *,
        proactive: bool = False,
    ) -> None:
        """Trigger a replan: EXECUTING -> REPLANNING, build new plan, -> EXECUTING.

        A reassessment that fails (the model bounced, the request timed out)
        must leave the agent EXECUTING so the next cycle reassesses again.
        2026-11-05 23:32 Mini-2: the model server was relaunched mid-replan,
        ``think`` raised, and all five working agents sat in REPLANNING for
        half an hour — the rota's wakes no-op on an agent that isn't asleep,
        and the cycle does nothing for an agent that is "already replanning".
        The PLANNING trap (#116), one state later.
        """
        try:
            await self._replan_inner(agent, messages, proactive=proactive)
        except Exception:
            if agent.state == AgentState.REPLANNING:
                agent.transition(AgentState.EXECUTING)
            logger.warning(
                "Replan failed for %s — back to executing; reassessing next cycle",
                agent.id,
                exc_info=True,
            )

    async def _replan_inner(
        self,
        agent: Agent,
        messages: list[Any],
        *,
        proactive: bool = False,
    ) -> None:
        """The reassessment itself — see ``_replan`` for the recovery contract.

        ``proactive=True`` is the empty-queue case: the agent has cleared its
        list and is looking for the next valuable thing to do, rather than
        reacting to something that just landed.
        """
        assert agent.task_queue is not None

        if agent.state == AgentState.EXECUTING:
            agent.transition(AgentState.REPLANNING)

        if self._LIGHT_REPLAN:
            # Both reasons to touch the plan are small asks against what Myelin
            # already holds: something arrived (adjust for it), or the list is
            # clear (is there ONE next thing that moves the world?). Neither
            # is a brain dump of the whole day.
            await self._replan_light(agent, messages, idle=proactive)
            return

        identity = agent.read_all_identity()
        context = await self.context_builder.build_replan_context(agent, identity, messages)

        # Reassess means responding to what's LANDED — so the inbox (mail +
        # GitHub feedback) is part of the picture, not just the existing list.
        # This is what lets a PR review or a colleague's request become work
        # instead of being glanced at once and archived.
        inbox_ctx = self._email_inbox_context(agent)
        if inbox_ctx:
            context = context + "\n\n---\n\n" + inbox_ctx

        # GitHub feedback stays top-of-mind on reassess too — a PR review or CI
        # result must become work, not a one-time glance. Durable until the
        # thread merges/closes.
        gh_ctx = self._github_feedback_context(agent)
        if gh_ctx:
            context = context + "\n\n---\n\n" + gh_ctx
        # Drain any feedback classified by the inbox pass on this reassess.
        await self._drain_feedback(agent)

        # The brake applies on reassess too — reassess is exactly when the
        # reflexive re-chase fires, so reckon with prior action before acting.
        brake_ctx = self._calculated_action_context(agent)
        if brake_ctx:
            context = context + "\n\n---\n\n" + brake_ctx

        # Reality check on reassess too — confidence keeps answering to the
        # current open state as the day runs, not just at wake.
        drag_ctx = self._apply_reality_drag(agent)
        if drag_ctx:
            context = context + "\n\n---\n\n" + drag_ctx

        # Standing orders stay top-of-mind on every reassess — the durable
        # prohibitions a reprioritisation must never route around.
        orders_ctx = self._standing_orders_context(agent)
        if orders_ctx:
            context = context + "\n\n---\n\n" + orders_ctx

        # Open directives stay top-of-mind on every reassess, not just at wake.
        await self._ground_inbox(agent)
        await self._refresh_team_truth(agent)
        await self._ground_directives(agent)
        directive_ctx = self._directive_salience_context(agent)
        if directive_ctx:
            context = context + "\n\n---\n\n" + directive_ctx
        inactive_ctx = self._inactive_context(agent)
        if inactive_ctx:
            context = context + "\n\n---\n\n" + inactive_ctx

        # Reality gap on reassess too — a re-prioritisation reasoned from
        # stale world-state re-plans the wrong world.
        stale_ctx = self._staleness_context(agent)
        if stale_ctx:
            context = context + "\n\n---\n\n" + stale_ctx

        # Ensuring the team delivers stays top-of-mind on reassess too, right
        # below the asks from above and above her own promises (same order as
        # wake) — the team's delivery heat shifts cycle to cycle.
        truth_ctx = self._team_truth_context(agent)
        if truth_ctx:
            context = context + "\n\n---\n\n" + truth_ctx
        reports_ctx = self._reports_commitment_context(agent)
        if reports_ctx:
            context = context + "\n\n---\n\n" + reports_ctx
        unverified_ctx = self._unverified_context(agent)
        if unverified_ctx:
            context = context + "\n\n---\n\n" + unverified_ctx
        statements_ctx = self._statements_context(agent)
        if statements_ctx:
            context = context + "\n\n---\n\n" + statements_ctx
        held_ctx = self._held_mail_context(agent)
        if held_ctx:
            context = context + "\n\n---\n\n" + held_ctx
        meter_ctx = self._model_meter_context(agent)
        if meter_ctx:
            context = context + "\n\n---\n\n" + meter_ctx
        floor_ctx = self._factory_context(agent)
        if floor_ctx:
            context = context + "\n\n---\n\n" + floor_ctx
        known_ctx = self._known_work_context(agent)
        if known_ctx:
            context = context + "\n\n---\n\n" + known_ctx
        stages_ctx = self._stages_context(agent)
        if stages_ctx:
            context = context + "\n\n---\n\n" + stages_ctx

        # A due founder brief keeps confronting the org head on reassess too —
        # it self-resolves only when the brief is actually sent.
        brief_ctx = self._founder_brief_context(agent)
        if brief_ctx:
            context = context + "\n\n---\n\n" + brief_ctx

        # Commitments stay top-of-mind on every reassess too — their pressure
        # shifts as the clock runs down, so a reassess must see the current heat.
        commit_ctx = self._commitment_salience_context(agent)
        if commit_ctx:
            context = context + "\n\n---\n\n" + commit_ctx
        # A reassess is a natural decision point for the overtime choice —
        # promises drift into the saveable band as the clock runs, and the
        # choice must confront the agent before the wall does.
        overtime_ctx = self._overtime_decision_context(agent)
        if overtime_ctx:
            context = context + "\n\n---\n\n" + overtime_ctx
        self._resolve_expectations_from_inbox(agent)
        expect_ctx = self._expectation_salience_context(agent)
        if expect_ctx:
            context = context + "\n\n---\n\n" + expect_ctx

        can_replan = False
        approval = None
        if self.budget_manager:
            approval = self.budget_manager.request_budget(agent.id, "high")
            can_replan = approval.approved
        else:
            can_replan = agent.spend_consciousness()

        if can_replan:
            if proactive:
                prompt = (
                    "You've cleared your task list. That's the start of good "
                    "work, not the end of your day — a capable colleague with a "
                    "clear plate looks for the next most valuable thing to do.\n\n"
                    "Weigh everything above: your responsibilities and goals, "
                    "what you've just finished, anything stuck, messages, and your "
                    "inbox (mail, GitHub reviews/CI/issues).\n\n"
                    "Decide and output a fresh checklist of what to do next:\n"
                    "- PICK UP real inbox work first (a PR to review, a red CI to "
                    "fix, a request to action) — don't leave it sitting unread.\n"
                    "- Then PROACTIVELY propose the most valuable work your role "
                    "should drive now: move a goal forward, unblock a colleague, "
                    "tighten something you own, prepare what's coming. Be concrete "
                    "and specific — real tasks you can start, not vague intentions.\n"
                    "- ESCALATE only a GENUINE blocker you cannot clear yourself "
                    "(emit an `escalation` field naming the thing and who from) "
                    "— but TEST IT FIRST this cycle: check the live capability "
                    "check above, or just try the real action once. Don't "
                    "escalate or route around a block you haven't actually "
                    "tested; an assumption you've carried for days is usually "
                    "already cleared.\n\n"
                    "If — after genuinely looking — there is truly nothing worth "
                    "doing right now, output an empty list and say so plainly; it's "
                    "fine to rest rather than invent busywork.\n\n"
                    "One kind of work is always worth doing: an instrument you "
                    "lack. If claims keep reaching you that you cannot check "
                    "(your unverified register above), build the checker — a "
                    "script, a live view, a status page — and give it to the "
                    "team. Output ONLY the checklist."
                )
            else:
                prompt = (
                    "Reassess your day like a capable colleague mid-shift — don't "
                    "just drain the morning list. Weigh everything above: what you've "
                    "completed, what's stuck (exceptions), messages, and anything "
                    "that's landed in your inbox (mail, GitHub reviews/CI/issues).\n\n"
                    "Decide and output an updated checklist:\n"
                    "- ADD what now needs doing — including work implied by your "
                    "inbox (a PR review to address, a red CI to fix, a request to "
                    "action). Don't leave real work sitting unread.\n"
                    "- REPRIORITISE so the most valuable / time-sensitive work is "
                    "near the top.\n"
                    "- DROP anything stale, superseded, or no longer worth doing — "
                    "a shorter, sharper list beats a stale long one.\n"
                    "- ESCALATE only a GENUINE blocker you truly cannot clear "
                    "yourself — emit an `escalation` field naming the specific "
                    "thing you need and who from. It reaches your manager (or the "
                    "founder for operator actions). Do NOT escalate routine "
                    "status, a task that isn't actually blocked, or something "
                    "you've already handled — no real blocker means no "
                    "escalation. A genuine block must not sit as a dead exception; "
                    "a non-block must not become noise in someone's inbox. Test "
                    "a blocker before you act on it: try the real action once. "
                    "A route being closed is not the end being out of reach: when "
                    "the answer is no, or does not come in time, ask what the work "
                    "was for and take another way to it, cruder if need be, and "
                    "say that you did.\n\n"
                    "Output ONLY the updated checklist of remaining + new tasks."
                )
            self._meter_model_call(agent, "replan")
            self._note_context(agent, "replan", context)
            response = await self.consciousness.think(
                agent_id=agent.id,
                context=context,
                prompt=prompt,
                priority=Priority.HIGH,
                metadata={"call_type": "replan"},
            )
            self._meter_tokens(agent, "replan", response)

            if self.budget_manager and approval and approval.backend:
                self.budget_manager.record_usage(
                    agent.id,
                    approval.backend,
                    response.tokens_in,
                    response.tokens_out,
                )
                agent.spend_consciousness()

            agent.update_plan(response.content)
            self._strike_non_tasks(agent)
            self._strike_tasks_for_inactive(agent)
            self._strike_phantom_refs(agent)
            self._strike_settled_refs(agent)
            self._strike_under_standing_orders(agent)
            self._scaffold_stations_from_plan(agent)
            self._write_plan(agent)  # statuses pinned by update_plan reach plan.md
            self._last_plan_ts[agent.id] = time.time()

        if agent.state == AgentState.REPLANNING:
            agent.transition(AgentState.EXECUTING)

    _STATUS_MARK_RE = re.compile(
        r"(?:\s*\*\((?:skipped|acknowledged — not done|exception: [^)]*)\)\*)+\s*$"
    )

    def _write_plan(self, agent: Agent) -> None:
        """Serialize current task_queue back to plan.md."""
        if agent.task_queue is None:
            return

        def _render(task: Any, indent: int = 0) -> None:
            check = "x" if task.status == "done" else " "
            priority_prefix = ""
            if task.priority == 2:
                priority_prefix = "**[CRITICAL]** "
            elif task.priority == 1:
                priority_prefix = "**[HIGH]** "
            status_suffix = ""
            if task.status == "skipped":
                status_suffix = " *(skipped)*"
            elif task.status == "acknowledged":
                status_suffix = " *(acknowledged — not done)*"
            elif task.status == "exception":
                status_suffix = f" *(exception: {task.error})*"
            pad = "  " * indent
            # A description that round-tripped through plan.md already carries
            # its status marker; strip it so a struck line does not grow one
            # " *(skipped)*" per pass (cto's plan, 2026-11-06 19:57).
            desc = self._STATUS_MARK_RE.sub("", task.description or "").rstrip()
            lines.append(f"{pad}- [{check}] {priority_prefix}{desc}{status_suffix}")
            # Subtasks render indented so they round-trip through _parse_plan.
            for st in getattr(task, "subtasks", []) or []:
                _render(st, indent + 1)

        lines = [f"# {agent.id} — Plan\n"]
        for task in agent.task_queue.tasks:
            _render(task)

        if agent.task_queue.exceptions:
            lines.append("")
            lines.append("## Exceptions")
            lines.append("")
            for task in agent.task_queue.exceptions:
                lines.append(f"- {task.description}: {task.error}")

        agent.write_identity("plan", "\n".join(lines) + "\n")

    # ----- Heartbeat -----

    async def heartbeat(self) -> None:
        """
        Check all agents. Process scheduled actions and run cycles
        for active agents.
        """
        # Observe mission end states off the loop; a wake only reads the file.
        self._kick_mission_probe()
        self._kick_measure_probe()
        self._kick_picture_collect()
        self._kick_watcher()
        self._kick_stages()
        self._kick_allhands()

        # Process scheduled actions
        due = self.scheduler.tick()
        for agent_id, actions in due.items():
            if agent_id not in self.agents:
                continue
            agent = self.agents[agent_id]
            for action in actions:
                try:
                    if action == "wake" and agent.state == AgentState.SLEEPING:
                        await self.wake(agent_id)
                    elif action == "sleep" and self._wake_override_active(agent):
                        # Force-woken for a crisis — the rota's scheduled sleep
                        # waits until the grace window expires.
                        pass
                    elif action == "sleep" and agent.state in (
                        AgentState.EXECUTING,
                        AgentState.REPLANNING,
                    ):
                        await self.sleep(agent_id)
                    elif action == "replan" and agent.state == AgentState.EXECUTING:
                        await self._replan(agent, [])
                except Exception as e:
                    logger.error(f"Scheduler action {action} for {agent_id}: {e}")

        # Missed-sleep catch-up: an agent still executing during a scheduled
        # sleep gap (the sleep tick was missed, or a restart reset the
        # scheduler's trigger state) would otherwise never clock off or run
        # its pre-sleep journal ritual. Force a clean sleep so no agent is
        # stranded mid-shift.
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        for agent_id, agent in list(self.agents.items()):
            if (
                agent.state in (AgentState.EXECUTING, AgentState.REPLANNING)
                and self._in_sleep_gap(agent_id, now)
                and not self._wake_override_active(agent, now)
            ):
                try:
                    logger.info(
                        "Catch-up sleep for %s — overran its sleep window",
                        agent_id,
                    )
                    await self.sleep(agent_id)
                except Exception as e:
                    logger.error("Catch-up sleep failed for %s: %s", agent_id, e)

        # Commitment pressure: each beat, re-feel every awake agent's deadline
        # load (rising cortisol as a promise nears) and escalate any that can't
        # land at a normal pace / are overdue. This is the ramp the founder
        # asked for — pressure that grows with proximity, not a one-shot at due.
        for agent_id, agent in list(self.agents.items()):
            if agent.state not in (
                AgentState.EXECUTING,
                AgentState.REPLANNING,
                AgentState.PLANNING,
            ):
                continue
            try:
                # Standing orders first: park what a halt covers (and revive
                # what a lift released) BEFORE anything can feel or escalate it.
                self._apply_standing_orders_to_ledger(agent)
                await self._dispatch_commitment_arousal(agent)
                self._escalate_at_risk_commitments(agent)
                # A manager also feels the downward pull each heartbeat: her
                # team's slipping delivery drives her to steward it (idempotent).
                await self._dispatch_stewardship_arousal(agent)
                # Expectations: resolve any that arrived, then feel the chase
                # of those now due + silent (mild frustration, not cortisol).
                self._resolve_expectations_from_inbox(agent)
                await self._dispatch_expectation_chase(agent)
            except Exception:
                logger.debug("commitment heartbeat pass failed for %s", agent_id, exc_info=True)

        # Exhaustion wind-down: let the BRAIN end the day, not just the rota.
        # An agent the cognitive stack judges spent (high sleep pressure) clocks
        # off early — but only once nothing urgent is still open, so it never
        # abandons live work. The rota remains the outer bound (it'll sleep at
        # its scheduled time regardless); this just lets a genuinely tired agent
        # rest sooner instead of grinding an empty, low-value tail.
        for agent_id, agent in list(self.agents.items()):
            if agent.state not in (AgentState.EXECUTING, AgentState.REPLANNING):
                continue
            if self._has_urgent_pending(agent):
                continue
            if self._wake_override_active(agent, now):
                continue  # force-woken for a crisis — let them work it
            if not self._awake_long_enough_to_wind_down(agent):
                continue  # the floor: a wake lasts at least this long
            try:
                if await self.plugin_manager.dispatch_should_wind_down(agent_id):
                    logger.info(
                        "Exhaustion wind-down for %s — spent, nothing urgent open",
                        agent_id,
                    )
                    await self.sleep(agent_id)
            except Exception as e:
                logger.error("Exhaustion wind-down failed for %s: %s", agent_id, e)

        # Plugin heartbeat hook
        await self.plugin_manager.dispatch_heartbeat()

        # Run cycles for active agents concurrently (with resource guards)
        self.resource_guard.reset_heartbeat()
        self.capacity_tracker.heartbeat_start()

        async def _run_cycle(aid: str) -> None:
            # Admission: no more cycles in flight than the model has decode
            # slots. Checked and taken synchronously (no await in between) so
            # the first tasks of the gather below get the slots and the rest
            # yield this heartbeat instead of queueing on the model until the
            # cycle guard kills them. The candidate list is ordered by how
            # long each agent has been waiting, so nobody starves.
            if self.cycle_concurrency and self._cycles_in_flight >= self.cycle_concurrency:
                self._cycle_waiting_since.setdefault(aid, time.monotonic())
                n = self._cycles_yielded.get(aid, 0) + 1
                self._cycles_yielded[aid] = n
                if n == 1 or n % 10 == 0:
                    logger.info(
                        "Yielding the model: %s waits for a slot (%d in flight, waited %d times)",
                        aid,
                        self._cycles_in_flight,
                        n,
                    )
                return
            self._cycles_in_flight += 1
            self._cycle_waiting_since.pop(aid, None)
            self._cycles_yielded.pop(aid, None)
            try:
                await _run_cycle_admitted(aid)
            finally:
                self._cycles_in_flight -= 1

        async def _run_cycle_admitted(aid: str) -> None:
            # Pre-cycle resource check
            ts = self.timesheet_manager.get(aid)
            hours = ts.today().total_hours
            was = self.resource_guard.stopped(aid)
            blocked = self.resource_guard.pre_cycle_check(aid, hours_today=hours)
            stop = self.resource_guard.stopped(aid)
            if stop is not None and was is None and stop[2]:
                logger.warning(
                    "Stopped: every cycle of %s is refused from now until someone puts it "
                    "right: %s",
                    aid,
                    stop[1],
                )
            elif was is not None and stop is None and was[2]:
                logger.warning(
                    "Stopped: %s works again, after %.1f hours refused (%s)",
                    aid,
                    (time.time() - was[0]) / 3600.0,
                    was[1],
                )
            if blocked:
                logger.info("Cycle blocked for %s: %s", aid, blocked)
                self._emit("resource.blocked", agent_id=aid, reason=blocked)
                return

            cycle_start = self.capacity_tracker.agent_cycle_start(aid)
            try:
                # Wrap cycle with timeout from resource limits
                result = await self.resource_guard.wrap_cycle(
                    aid,
                    self.cycle(aid),
                )
                if result is None:
                    self._emit(
                        "resource.timeout",
                        agent_id=aid,
                        timeout=self.resource_guard.limits_for(aid).cycle_timeout_s,
                    )
            except Exception as e:
                logger.error("Cycle error for %s: %s", aid, e, exc_info=e)
            finally:
                self.capacity_tracker.agent_cycle_end(aid, cycle_start)

            # Post-cycle violation check
            violations = self.resource_guard.post_cycle_check(aid)
            if violations:
                logger.warning("Agent %s resource violations: %s", aid, violations)
                self._emit(
                    "resource.violation",
                    agent_id=aid,
                    violations=violations,
                )

        executing = [aid for aid, a in self.agents.items() if a.state == AgentState.EXECUTING]
        # Whoever's hands have finished goes first: the work is done and only
        # waits to be taken up. Then the longest-waiting. The gather below
        # starts tasks in this order.
        executing.sort(
            key=lambda aid: (
                not self.dev_sessions.has_completed(aid),
                self._cycle_waiting_since.get(aid, float("inf")),
            )
        )
        coros = [_run_cycle(agent_id) for agent_id in executing]
        if coros:
            await asyncio.gather(*coros, return_exceptions=True)
        self.capacity_tracker.heartbeat_end()

    # A member whose session has finished is seen to this soon after a beat,
    # and for at most this many beats running before the clock is kept again.
    _BEAT_SOON_S = 2.0
    _BEAT_SOON_TRIES = 6

    def _hands_waiting(self) -> bool:
        """Whether an awake member's finished session waits to be taken up.
        One whose finished work several beats in a row have not taken up
        (stopped by the system, say) no longer hurries anyone."""
        tries = self._hands_beats
        waiting = False
        for aid, agent in self.agents.items():
            if agent.state == AgentState.EXECUTING and self.dev_sessions.has_completed(aid):
                tries[aid] = tries.get(aid, 0) + 1
                waiting = waiting or tries[aid] <= self._BEAT_SOON_TRIES
            else:
                tries.pop(aid, None)
        return waiting

    async def _pause_between_beats(self) -> None:
        """Wait for the next beat, or less when finished work waits.

        With one cycle admitted a beat and thirty seconds slept after each,
        a member's turn came every four or five minutes whatever their
        hands had done. Twelve work sessions took a median of 15 seconds
        each and then waited a median of 210 to be recorded done: 3 minutes
        of work and 39 of waiting, with the model idle for 44% of the time
        (Mini-2, 15 Dec 2026)."""
        finished = self.dev_sessions.finished
        finished.clear()
        if self._hands_waiting():
            await asyncio.sleep(self._BEAT_SOON_S)
            return
        try:
            await asyncio.wait_for(finished.wait(), timeout=self.heartbeat_interval)
        except TimeoutError:
            return
        # A session finished while the fabric slept: a moment for what it
        # leaves behind to settle, then the beat that takes it up.
        await asyncio.sleep(min(self._BEAT_SOON_S, self.heartbeat_interval))

    async def _heartbeat_loop(self) -> None:
        """Continuous heartbeat loop."""
        while self._running:
            try:
                await self.heartbeat()
            except Exception as e:
                logger.error(f"Heartbeat error: {e}")
            await self._pause_between_beats()

    # ----- IPC command handlers -----

    def _register_ipc_handlers(self, server: FabricServer) -> None:
        """Register all IPC command handlers on *server*."""

        async def _handle_status(**_kw: Any) -> dict[str, Any]:
            return {"ok": True, **self.status()}

        async def _handle_agent_wake(
            agent_id: str = "", override_minutes: float = -1.0, **_kw: Any
        ) -> dict[str, Any]:
            if not agent_id:
                return {"ok": False, "error": "agent_id required"}
            try:
                # A relayed wake (from HQ/operator/manager) is a FORCED wake by
                # default — it must stick past the rota. -1 sentinel = use the
                # default grace; an explicit 0 keeps the old rota-respecting wake.
                grace = self._WAKE_OVERRIDE_MINUTES if override_minutes < 0 else override_minutes
                agent = await self.wake(agent_id, override_minutes=grace)
                return {"ok": True, "agent_id": agent_id, "state": agent.state.value}
            except (KeyError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}

        async def _handle_agent_sleep(agent_id: str = "", **_kw: Any) -> dict[str, Any]:
            if not agent_id:
                return {"ok": False, "error": "agent_id required"}
            try:
                agent = await self.sleep(agent_id)
                return {"ok": True, "agent_id": agent_id, "state": agent.state.value}
            except (KeyError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}

        async def _handle_agent_cycle(agent_id: str = "", **_kw: Any) -> dict[str, Any]:
            if not agent_id:
                return {"ok": False, "error": "agent_id required"}
            try:
                result = await self.cycle(agent_id)
                return {"ok": True, **result}
            except (KeyError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}

        async def _handle_budget(**_kw: Any) -> dict[str, Any]:
            if not self.budget_manager:
                return {"ok": True, "budget": {}}
            return {
                "ok": True,
                "budget": {
                    aid: {
                        "total_calls": s.total_calls,
                        "total_tokens": s.total_tokens,
                        "escalation_ratio": s.escalation_ratio,
                        "exhausted": s.exhausted,
                    }
                    for aid, s in self.budget_manager.all_status().items()
                },
            }

        async def _handle_model_perf(**_kw: Any) -> dict[str, Any]:
            """Throughput of the local consciousness model (tokens/sec).

            The node polls this to surface real generation speed in
            Canopy. Empty when the adapter doesn't track perf.
            """
            snap_fn = getattr(self.consciousness, "perf_snapshot", None)
            if not callable(snap_fn):
                return {"ok": True, "perf": {}}
            try:
                return {"ok": True, "perf": snap_fn()}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        async def _handle_shutdown(**_kw: Any) -> dict[str, Any]:
            asyncio.get_event_loop().call_soon(self._request_stop)
            return {"ok": True, "message": "Shutdown initiated"}

        async def _handle_discover(**_kw: Any) -> dict[str, Any]:
            if self.capabilities:
                return {"ok": True, **self.capabilities.to_dict()}
            return {"ok": False, "error": "Discovery not yet run"}

        async def _handle_schedule_optimize(
            agent_id: str = "ar-scheduler",
            **spec: Any,
        ) -> dict[str, Any]:
            """Run the AR Scheduler's rota optimiser on demand.

            The control surface for HQ/Canopy (and for operators) to have an
            authorised scheduling agent run its tool now. Invokes the exact
            same authority-gated handler the agent uses autonomously.
            """
            agent = self.agents.get(agent_id)
            if agent is None:
                return {"ok": False, "error": f"Unknown agent: {agent_id}"}
            if agent_id not in self.scheduling_authorised:
                return {"ok": False, "error": f"{agent_id} lacks scheduling authority"}
            await self._run_schedule_optimization(agent, dict(spec))
            note_path = agent.directory / "today" / "schedule_optimization.md"
            applied = (self.agents_dir / ".schedules.json").exists()
            return {
                "ok": True,
                "agent_id": agent_id,
                "applied": applied,
                "report": note_path.read_text(encoding="utf-8") if note_path.exists() else "",
            }

        async def _handle_cluster_rebalance(
            agent_id: str = "ar-scheduler",
            **spec: Any,
        ) -> dict[str, Any]:
            """Plan a node rebalance on demand (advisory, Phase 1).

            The control surface for HQ/Canopy (and operators) to have an
            authorised scheduling agent run its rebalancer now. Invokes the
            exact same authority-gated handler the agent uses autonomously.
            """
            agent = self.agents.get(agent_id)
            if agent is None:
                return {"ok": False, "error": f"Unknown agent: {agent_id}"}
            if agent_id not in self.scheduling_authorised:
                return {"ok": False, "error": f"{agent_id} lacks scheduling authority"}
            await self._run_node_rebalance(agent, dict(spec))
            note_path = agent.directory / "today" / "node_rebalance.md"
            return {
                "ok": True,
                "agent_id": agent_id,
                "report": note_path.read_text(encoding="utf-8") if note_path.exists() else "",
            }

        async def _handle_schedule_health(
            agent_id: str = "ar-scheduler",
            **_kw: Any,
        ) -> dict[str, Any]:
            """Measure rota responsiveness on demand (read-only). Control
            surface for HQ/Canopy + the AR Scheduler; runs the same
            authority-gated handler."""
            agent = self.agents.get(agent_id)
            if agent is None:
                return {"ok": False, "error": f"Unknown agent: {agent_id}"}
            if agent_id not in self.scheduling_authorised:
                return {"ok": False, "error": f"{agent_id} lacks scheduling authority"}
            await self._run_schedule_health(agent, {})
            note_path = agent.directory / "today" / "schedule_health.md"
            return {
                "ok": True,
                "agent_id": agent_id,
                "report": note_path.read_text(encoding="utf-8") if note_path.exists() else "",
            }

        async def _handle_culture_health(
            agent_id: str = "people-culture-lead",
            **_kw: Any,
        ) -> dict[str, Any]:
            """Measure culture health on demand (read-only). Control surface
            for HQ/Canopy + the People & Culture Lead; runs the same
            authority-gated handler."""
            agent = self.agents.get(agent_id)
            if agent is None:
                return {"ok": False, "error": f"Unknown agent: {agent_id}"}
            if agent_id not in self.culture_authorised:
                return {"ok": False, "error": f"{agent_id} lacks culture authority"}
            await self._run_culture_health(agent, {})
            note_path = agent.directory / "today" / "culture_health.md"
            return {
                "ok": True,
                "agent_id": agent_id,
                "report": note_path.read_text(encoding="utf-8") if note_path.exists() else "",
            }

        async def _handle_efficiency_review(
            agent_id: str = "workforce-performance-analyst",
            **_kw: Any,
        ) -> dict[str, Any]:
            """Measure workforce efficiency on demand (read-only). Control
            surface for HQ/Canopy + the analyst; runs the authority-gated
            handler."""
            agent = self.agents.get(agent_id)
            if agent is None:
                return {"ok": False, "error": f"Unknown agent: {agent_id}"}
            if agent_id not in self.performance_authorised:
                return {"ok": False, "error": f"{agent_id} lacks performance authority"}
            await self._run_efficiency_review(agent, {})
            note_path = agent.directory / "today" / "efficiency_review.md"
            return {
                "ok": True,
                "agent_id": agent_id,
                "report": note_path.read_text(encoding="utf-8") if note_path.exists() else "",
            }

        async def _handle_schedule_recommend(
            agent_id: str = "ar-scheduler",
            **spec: Any,
        ) -> dict[str, Any]:
            """Recommend/apply a single-role re-timing on demand."""
            agent = self.agents.get(agent_id)
            if agent is None:
                return {"ok": False, "error": f"Unknown agent: {agent_id}"}
            if agent_id not in self.scheduling_authorised:
                return {"ok": False, "error": f"{agent_id} lacks scheduling authority"}
            await self._run_schedule_recommendation(agent, dict(spec))
            note_path = agent.directory / "today" / "schedule_recommendation.md"
            return {
                "ok": True,
                "agent_id": agent_id,
                "report": note_path.read_text(encoding="utf-8") if note_path.exists() else "",
            }

        async def _handle_cluster_load(**_kw: Any) -> dict[str, Any]:
            nodes = self.cluster_metrics.snapshot(
                self.capabilities,
                self.agents,
                self.budget_manager,
            )
            affinities = self.cluster_metrics.agent_affinity_scores()
            moves = self.cluster_metrics.suggest_moves()
            return {
                "ok": True,
                "nodes": [n.to_dict() for n in nodes],
                "affinities": {f"{a}->{b}": score for (a, b), score in affinities.items()},
                "moves": [m.to_dict() for m in moves],
            }

        async def _handle_cluster_status(**_kw: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "local_node_id": self.cluster.local_node_id,
                "node_count": self.cluster.node_count(),
                "single_node": self.cluster.is_single_node(),
                "discovery_mode": self.cluster.discovery_mode,
                "registry": self.cluster.get_registry(),
                "models": self.model_registry.all_model_names(),
            }

        async def _handle_cluster_nodes(**_kw: Any) -> dict[str, Any]:
            nodes_data: list[dict[str, Any]] = []
            for node in self.cluster.nodes.values():
                nodes_data.append(node.to_dict())
            return {"ok": True, "nodes": nodes_data}

        async def _handle_agent_move(
            agent_id: str = "",
            target_node: str = "",
            **_kw: Any,
        ) -> dict[str, Any]:
            if not agent_id:
                return {"ok": False, "error": "agent_id required"}
            if not target_node:
                return {"ok": False, "error": "target_node required"}
            try:
                result = await move_agent(self.cluster, agent_id, target_node)
                return {"ok": result.success, **result.to_dict()}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        async def _handle_agent_activity(
            agent_id: str = "",
            **_kw: Any,
        ) -> dict[str, Any]:
            """Return live activity: current task, session, timesheet."""
            if not agent_id:
                return {"ok": False, "error": "agent_id required"}
            if agent_id not in self.agents:
                return {"ok": False, "error": f"Unknown agent: {agent_id}"}
            agent = self.agents[agent_id]

            # Current task
            current_task = None
            pending_tasks: list[dict[str, str]] = []
            completed_tasks: list[dict[str, str]] = []
            if agent.task_queue:
                for t in agent.task_queue.tasks:
                    td = {"id": t.id, "description": t.description, "status": t.status}
                    if t.status == "in_progress":
                        current_task = td
                    elif t.status == "pending":
                        pending_tasks.append(td)
                    elif t.status == "done":
                        completed_tasks.append(td)

            # Session turns
            session_turns: list[dict[str, str]] = []
            session = self.session_manager.get(agent_id)
            if session:
                for turn in session.turns:
                    session_turns.append(
                        {
                            "role": turn.role,
                            "call_type": turn.call_type,
                            "content": turn.content[:200],
                        }
                    )

            # Timesheet
            ts = self.timesheet_manager.get(agent_id)
            today = ts.today()

            return {
                "ok": True,
                "agent_id": agent_id,
                "state": agent.state.value,
                "current_task": current_task,
                "completed_tasks": completed_tasks,
                "pending_tasks": pending_tasks,
                "session_turns": session_turns,
                "timesheet": today.to_dict(),
            }

        async def _handle_agent_hours(
            agent_id: str = "",
            period: str = "today",
            **_kw: Any,
        ) -> dict[str, Any]:
            """Return working hours summary."""
            if not agent_id:
                return {"ok": False, "error": "agent_id required"}

            ts = self.timesheet_manager.get(agent_id)
            if period == "week":
                week = ts.week()
                total_hours = sum(d.total_hours for d in week)
                total_overtime = sum(d.overtime_hours for d in week)
                return {
                    "ok": True,
                    "agent_id": agent_id,
                    "period": "week",
                    "total_hours": round(total_hours, 2),
                    "total_overtime": round(total_overtime, 2),
                    "days": [d.to_dict() for d in week],
                }
            else:
                today = ts.today()
                return {
                    "ok": True,
                    "agent_id": agent_id,
                    "period": "today",
                    **today.to_dict(),
                }

        async def _handle_watch(**_kw: Any) -> dict[str, Any]:
            """Return live dashboard data for all agents."""
            agents_data: dict[str, Any] = {}
            for aid, agent in self.agents.items():
                current_task = None
                task_progress = ""
                if agent.task_queue:
                    total = len(agent.task_queue.tasks)
                    done = sum(1 for t in agent.task_queue.tasks if t.status == "done")
                    task_progress = f"{done}/{total}"
                    for t in agent.task_queue.tasks:
                        if t.status == "in_progress":
                            current_task = t.description[:60]
                            break

                ts = self.timesheet_manager.get(aid)
                today = ts.today()

                agents_data[aid] = {
                    "state": agent.state.value,
                    "current_task": current_task,
                    "task_progress": task_progress,
                    "consciousness_used": agent.consciousness_budget_used,
                    "consciousness_limit": agent.consciousness_budget_limit,
                    "hours_today": round(today.total_hours, 2),
                    "overtime_hours": round(today.overtime_hours, 2),
                    "scheduled_hours": today.scheduled_hours,
                }

            active = sum(
                1
                for a in self.agents.values()
                if a.state in (AgentState.EXECUTING, AgentState.REPLANNING)
            )
            capacity = self.capacity_tracker.snapshot(
                active,
                len(self.agents),
                self.heartbeat_interval,
            )
            return {"ok": True, "agents": agents_data, "capacity": capacity}

        async def _handle_capacity(**_kw: Any) -> dict[str, Any]:
            """Return detailed capacity and contention metrics."""
            active = sum(
                1
                for a in self.agents.values()
                if a.state in (AgentState.EXECUTING, AgentState.REPLANNING)
            )
            return {
                "ok": True,
                **self.capacity_tracker.snapshot(
                    active,
                    len(self.agents),
                    self.heartbeat_interval,
                ),
            }

        async def _handle_resources(**_kw: Any) -> dict[str, Any]:
            """Return shared resource status — models, adapters, limits."""
            models: list[str] = self.model_registry.all_model_names()
            terminal_agents: list[str] = []
            if self.capabilities:
                terminal_agents = [t.name for t in self.capabilities.terminal_agents if t.available]

            agent_resources: dict[str, Any] = {}
            for aid in self.agents:
                agent_resources[aid] = self.resource_guard.status(aid)

            return {
                "ok": True,
                "shared": {
                    "models": models,
                    "terminal_agents": terminal_agents,
                    "consciousness_provider": type(self.consciousness).__name__,
                    "memory_adapter": type(self.memory).__name__,
                    "channel_adapter": type(self.channel).__name__ if self.channel else None,
                    "routine_adapter": type(self.routine).__name__ if self.routine else None,
                },
                "agents": agent_resources,
            }

        async def _handle_hook_receive(
            source: str = "",
            event_type: str = "",
            payload: dict | None = None,
            **_kw: Any,
        ) -> dict[str, Any]:
            """Receive an inbound hook and route to an agent."""
            if not source or not event_type:
                return {"ok": False, "error": "source and event_type required"}

            event = self.hook_router.route(source, event_type, payload or {})
            if event is None:
                return {"ok": False, "error": "No route matched"}

            # Wake the agent if sleeping and route says to
            woke = False
            if self.hook_router.should_wake(event):
                agent_id = event.routed_to
                if agent_id in self.agents:
                    agent = self.agents[agent_id]
                    if agent.state == AgentState.SLEEPING:
                        try:
                            await self.wake(agent_id)
                            event.woke_agent = True
                            woke = True
                            logger.info(
                                "Hook woke agent %s: %s/%s",
                                agent_id,
                                source,
                                event_type,
                            )
                        except Exception as exc:
                            logger.error("Failed to wake %s on hook: %s", agent_id, exc)

            self._emit(
                "hook.received",
                agent_id=event.routed_to,
                source=source,
                event_type=event_type,
                priority=event.priority,
                woke_agent=woke,
            )

            return {"ok": True, **event.to_dict()}

        async def _handle_hook_list(**_kw: Any) -> dict[str, Any]:
            """List recent hooks."""
            return {
                "ok": True,
                "hooks": [h.to_dict() for h in self.hook_router.recent_hooks()],
            }

        async def _handle_agent_chat(
            agent_id: str = "",
            message: str = "",
            **_kw: Any,
        ) -> dict[str, Any]:
            """Send a message to an agent and get a response."""
            if not agent_id or not message:
                return {"ok": False, "error": "agent_id and message required"}
            if agent_id not in self.agents:
                return {"ok": False, "error": f"Unknown agent: {agent_id}"}

            from cortiva.core.chat import AgentChat

            agent = self.agents[agent_id]
            chat = AgentChat(
                agent=agent,
                consciousness=self.consciousness,
                memory=self.memory,
                session_manager=self.session_manager,
            )
            try:
                response = await chat.send(message)
                return {"ok": True, "agent_id": agent_id, "response": response}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        async def _handle_agent_logs(
            agent_id: str = "",
            limit: int = 20,
            **_kw: Any,
        ) -> dict[str, Any]:
            """Get recent activity logs for an agent."""
            if not agent_id:
                return {"ok": False, "error": "agent_id required"}
            if agent_id not in self.agents:
                return {"ok": False, "error": f"Unknown agent: {agent_id}"}

            from cortiva.core.chat import get_agent_logs

            agent = self.agents[agent_id]
            logs = await get_agent_logs(agent, self.memory, limit=limit)
            return {"ok": True, **logs}

        server.register("status", _handle_status)
        server.register("watch", _handle_watch)
        server.register("resources", _handle_resources)
        server.register("capacity", _handle_capacity)
        server.register("agent.activity", _handle_agent_activity)
        server.register("agent.hours", _handle_agent_hours)
        server.register("hook.receive", _handle_hook_receive)
        server.register("hook.list", _handle_hook_list)
        server.register("agent.chat", _handle_agent_chat)
        server.register("agent.logs", _handle_agent_logs)
        server.register("agent.wake", _handle_agent_wake)
        server.register("agent.sleep", _handle_agent_sleep)
        server.register("agent.cycle", _handle_agent_cycle)
        server.register("chat.send", self._ipc_chat_send)
        server.register("chat.read", self._ipc_chat_read)
        server.register("memory.search", self._ipc_memory_search)
        server.register("memory.note", self._ipc_memory_note)
        server.register("memory.identity", self._ipc_memory_identity)
        server.register("measure.declare", self._ipc_measure_declare)
        server.register("measure.list", self._ipc_measure_list)
        server.register("measure.looked", self._ipc_measure_looked)
        server.register("stage.list", self._ipc_stage_list)
        server.register("stage.found", self._ipc_stage_found)
        server.register("mission.prove", self._ipc_mission_prove)
        server.register("mission.witness", self._ipc_mission_witness)
        server.register("mission.list", self._ipc_mission_list)
        server.register("mission.amend", self._ipc_mission_amend)
        server.register("allhands.start", self._ipc_allhands_start)
        server.register("allhands.status", self._ipc_allhands_status)
        server.register("allhands.schedule", self._ipc_allhands_schedule)
        server.register("agent.move", _handle_agent_move)
        server.register("budget", _handle_budget)
        server.register("model.perf", _handle_model_perf)
        server.register("discover", _handle_discover)
        server.register("schedule.optimize", _handle_schedule_optimize)
        server.register("schedule.health", _handle_schedule_health)
        server.register("schedule.recommend", _handle_schedule_recommend)
        server.register("culture.health", _handle_culture_health)
        server.register("efficiency.review", _handle_efficiency_review)
        server.register("cluster.rebalance", _handle_cluster_rebalance)
        server.register("cluster.load", _handle_cluster_load)
        server.register("cluster.status", _handle_cluster_status)
        server.register("cluster.nodes", _handle_cluster_nodes)
        server.register("shutdown", _handle_shutdown)

        # Plugin-contributed IPC commands (e.g. Myelin cognition state).
        # Registered last so a plugin cannot shadow a built-in command.
        for cmd, handler in self.plugin_manager.collect_ipc_handlers().items():
            if cmd in server._handlers:
                logger.warning(
                    "Plugin IPC command %r shadows a built-in; skipping",
                    cmd,
                )
                continue
            server.register(cmd, handler)

    def _request_stop(self) -> None:
        """Signal the fabric to stop (used by shutdown IPC command)."""
        self._running = False

    def _load_persisted_schedules(self) -> None:
        """Reload an optimiser-applied rota from ``.schedules.json``.

        The AR Scheduler's applied rota persists here so a fabric restart
        comes back on the optimised schedule rather than the deploy.yaml
        defaults. Only registers agents that still exist.
        """
        import json

        path = self.agents_dir / ".schedules.json"
        if not path.exists():
            return
        try:
            configs = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            logger.warning("Could not read persisted schedules at %s", path)
            return
        applied = 0
        for agent_id, cfg in configs.items():
            if agent_id in self.agents and isinstance(cfg, dict):
                self.scheduler.register(agent_id, cfg)
                applied += 1
        if applied:
            logger.info("Reloaded optimiser rota for %d agents", applied)

    def load_schedules(self, schedules: dict[str, dict[str, str]]) -> None:
        """Load agent schedules from config.

        *schedules* maps agent IDs to schedule dicts, e.g.::

            {"bookkeep-01": {"wake": "09:00 mon-fri", "sleep": "17:00"}}
        """
        for agent_id, sched_config in schedules.items():
            self.scheduler.register(agent_id, sched_config)

    # ----- Start / Stop -----

    async def start(
        self,
        *,
        ipc_socket: Path | None = None,
        custom_endpoints: list[dict[str, Any]] | None = None,
    ) -> None:
        """Start the fabric. Discover agents and begin heartbeat.

        If *ipc_socket* is given, an IPC server is started on that path.
        *custom_endpoints* are passed to node capability discovery.
        """
        logger.info("Starting Cortiva fabric")

        # Auto-discover node capabilities
        node_id = self._cluster_config.get("node_id") or f"{platform.node()}-{os.getpid()}"
        all_endpoints = custom_endpoints or self._custom_endpoints or None
        self.capabilities = await NodeCapabilities.discover(
            node_id,
            custom_endpoints=all_endpoints,
        )
        logger.info(f"Node capabilities: {self.capabilities.summary}")

        # Initialize cluster
        discovery_mode = self._cluster_config.get("discovery", "static")
        self.cluster = Cluster(local_node_id=node_id, discovery_mode=discovery_mode)
        self.model_registry = ClusterModels(local_node_id=node_id)

        # Register local node
        self.discover_agents()
        try:
            self._redeliver_chat_left_for_a_name()
        except Exception:
            logger.debug("could not redeliver chat left for a name", exc_info=True)
        self._load_persisted_schedules()
        self._reconcile_orphaned_sessions()
        local_node = ClusterNode(
            node_id=node_id,
            host=self._cluster_config.get("host", "localhost"),
            port=self._cluster_config.get("port", 9400),
            agents=list(self.agents.keys()),
            capabilities=self.capabilities.to_dict(),
        )
        await self.cluster.join(local_node)

        # Update model registry with local capabilities
        self.model_registry.update_node(
            node_id,
            models=[m.to_dict() for m in self.capabilities.local_models],
            terminal_agents=[t.name for t in self.capabilities.terminal_agents if t.available],
            custom_endpoints=[e.to_dict() for e in self.capabilities.custom_endpoints],
            agent_count=len(self.agents),
        )

        # Discover cluster peers
        static_nodes = self._cluster_config.get("static_nodes")
        config_path = self._cluster_config.get("config_path")
        if static_nodes or config_path or discovery_mode == "mdns":
            peers = await self.cluster.discover(
                static_nodes=static_nodes,
                config_path=config_path,
            )
            for peer in peers:
                caps = peer.capabilities
                if isinstance(caps, dict):
                    self.model_registry.update_node(
                        peer.node_id,
                        host=peer.host,
                        models=caps.get("local_models", []),
                        terminal_agents=[
                            t.get("name", "")
                            for t in caps.get("terminal_agents", [])
                            if t.get("available")
                        ],
                        custom_endpoints=caps.get("custom_endpoints", []),
                        agent_count=len(peer.agents),
                    )
            if peers:
                logger.info(f"Discovered {len(peers)} cluster peer(s)")
        self._running = True
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

        if ipc_socket is not None:
            self.ipc_server = FabricServer()
            self._register_ipc_handlers(self.ipc_server)
            await self.ipc_server.start(ipc_socket)
            self._ipc_socket_path = ipc_socket

        # One-time, idempotent: give pre-conviction souls a worldview. Runs in
        # the background so it never blocks boot; skips any soul that already
        # has a Convictions section, so a later reload won't redo it.
        self._convictions_backfill_task = asyncio.create_task(self._backfill_convictions())

        logger.info(f"Fabric running with {len(self.agents)} agents")

    async def stop(self, *, drain_timeout_s: float | None = None) -> None:
        """Stop the fabric: no new wakes, drain agents in parallel under a
        deadline, force any stragglers to sleep, close IPC.

        A stop used to be a serial pass that awaited each agent's full
        clock-off (journal + identity regen, minutes each) while the wake
        retry tasks kept waking agents — the fabric was still waking people
        two minutes after SIGTERM and needed SIGKILL (Mini-2, 2026-11-05).
        """
        if self._stopping:
            return  # the signal handler and the run loop both call this
        self._stopping = True
        logger.info("Stopping Cortiva fabric")
        self._running = False
        retries = list(self._wake_retry_tasks)
        for task in retries:
            task.cancel()
        if retries:
            await asyncio.gather(*retries, return_exceptions=True)

        # Cancel any in-flight detached dev sessions (graceful reload/stop).
        try:
            await self.dev_sessions.shutdown()
        except Exception:
            logger.debug("dev session shutdown error", exc_info=True)

        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass

        # Stop IPC server
        if self.ipc_server:
            await self.ipc_server.stop()
            self.ipc_server = None

        # Drain every active agent concurrently, then force whoever is left.
        active = [
            aid
            for aid, a in self.agents.items()
            if a.state not in (AgentState.SLEEPING, AgentState.ONBOARDING)
        ]

        async def _clock_off(aid: str) -> None:
            try:
                await self.sleep(aid)
            except Exception as e:
                logger.error(f"Error sleeping {aid}: {e}")

        deadline = self._STOP_DRAIN_S if drain_timeout_s is None else drain_timeout_s
        if active:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(_clock_off(a) for a in active)), timeout=deadline
                )
            except TimeoutError:
                logger.warning("Drain deadline (%.0fs) hit — forcing stragglers to sleep", deadline)
        for aid in active:
            agent = self.agents.get(aid)
            if agent is not None and agent.state != AgentState.SLEEPING:
                await self._file_before_forcing(agent)
                self._force_sleep(agent)

        logger.info("Fabric stopped")

    _FORCE_SLEEP_FILE_S = 20.0

    async def _file_before_forcing(self, agent: Agent) -> None:
        """A straggler that hit the drain deadline was mid-ritual — usually
        stuck on the reflection ask. The purpose of sleep is the filing, not
        the note: give the plugins their sleep hook, bounded, so the day's
        chemistry and learning reach disk before the process dies.
        2026-11-06: four hot-patch respawns in an hour, every one forcing the
        stragglers; cognition.json never moved past the morning."""
        try:
            await asyncio.wait_for(
                self.plugin_manager.dispatch_sleep(agent.id), timeout=self._FORCE_SLEEP_FILE_S
            )
        except TimeoutError:
            logger.warning("Filing for %s did not finish before the forced sleep", agent.id)
        except Exception:
            logger.debug("filing before forced sleep failed for %s", agent.id, exc_info=True)

    def _force_sleep(self, agent: Agent) -> None:
        """Clock an agent off without the reflection ritual (shutdown deadline)."""
        try:
            agent.persist_runtime_state()
            agent.clear_plan()
        except Exception:
            logger.debug("force-sleep persist failed for %s", agent.id, exc_info=True)
        try:
            agent.transition(AgentState.SLEEPING)
        except ValueError:
            agent.state = AgentState.SLEEPING
        self.timesheet_manager.clock_out(
            agent.id,
            tasks_completed=agent.tasks_completed_today,
            tasks_escalated=agent.tasks_escalated_today,
            consciousness_calls=agent.consciousness_budget_used,
        )
        self.session_manager.end(agent.id)
        try:
            self.isolation.cleanup(agent.id)
        except Exception:
            logger.debug("force-sleep cleanup failed for %s", agent.id, exc_info=True)
        logger.warning("Forced %s to sleep at shutdown", agent.id)

    # ----- Status -----

    def status(self) -> dict[str, Any]:
        """Get current fabric status."""
        total_consciousness = sum(a.consciousness_budget_used for a in self.agents.values())
        result: dict[str, Any] = {
            "agents": {
                aid: {
                    "state": a.state.value,
                    "consciousness_used": a.consciousness_budget_used,
                    "consciousness_remaining": a.consciousness_remaining,
                    "tasks_today": a.tasks_completed_today,
                    "last_wake": a.last_wake.isoformat() if a.last_wake else None,
                }
                for aid, a in self.agents.items()
            },
            "total_consciousness_used": total_consciousness,
            "total_consciousness_limit": self.daily_consciousness_limit,
            "running": self._running,
        }
        if self.budget_manager:
            result["budget"] = {
                agent_id: {
                    "total_calls": s.total_calls,
                    "total_tokens": s.total_tokens,
                    "escalation_ratio": s.escalation_ratio,
                    "exhausted": s.exhausted,
                }
                for agent_id, s in self.budget_manager.all_status().items()
            }
        if self.capabilities:
            result["capabilities"] = self.capabilities.to_dict()
        return result
