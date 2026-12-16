"""Tests for agent resource guards."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from cortiva.core import resource_guard as rg
from cortiva.core.resource_guard import ResourceGuard, ResourceLimits


class TestResourceLimits:
    def test_defaults(self) -> None:
        lim = ResourceLimits()
        assert lim.cycle_timeout_s == 120.0
        assert lim.max_consciousness_calls_per_cycle == 5
        assert lim.max_disk_mb == 500.0
        assert lim.max_hours_per_day == 12.0

    def test_from_dict(self) -> None:
        lim = ResourceLimits.from_dict(
            {
                "cycle_timeout_s": 60,
                "max_disk_mb": 100,
            }
        )
        assert lim.cycle_timeout_s == 60
        assert lim.max_disk_mb == 100
        # Defaults for unspecified
        assert lim.max_consciousness_calls_per_cycle == 5


class TestResourceGuard:
    def test_pre_cycle_allows(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        (tmp_path / "agent-1").mkdir()
        result = guard.pre_cycle_check("agent-1")
        assert result is None  # allowed

    def test_pre_cycle_blocks_max_hours(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        guard.load({"defaults": {"max_hours_per_day": 8.0}})
        result = guard.pre_cycle_check("agent-1", hours_today=9.0)
        assert result is not None
        assert "hours" in result.lower()

    def test_pre_cycle_blocks_disk_quota(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        guard.load({"defaults": {"max_disk_mb": 0.001}})  # tiny limit
        agent_dir = tmp_path / "agent-1"
        agent_dir.mkdir()
        # Write some data
        (agent_dir / "big.txt").write_text("x" * 10000)
        result = guard.pre_cycle_check("agent-1")
        assert result is not None
        assert "disk" in result.lower()

    def test_pre_cycle_blocks_cycles_per_heartbeat(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        guard.load({"defaults": {"max_cycles_per_heartbeat": 1}})
        state = guard._state_for("agent-1")
        state.cycles_this_heartbeat = 1
        result = guard.pre_cycle_check("agent-1")
        assert result is not None
        assert "cycles" in result.lower()

    def test_pre_cycle_blocks_suspended(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        guard.suspend("agent-1")
        result = guard.pre_cycle_check("agent-1")
        assert result is not None
        assert "suspended" in result.lower()

    @pytest.mark.asyncio
    async def test_wrap_cycle_success(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)

        async def fake_cycle() -> dict:
            return {"action": "executed"}

        result = await guard.wrap_cycle("agent-1", fake_cycle())
        assert result == {"action": "executed"}

    @pytest.mark.asyncio
    async def test_wrap_cycle_timeout(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        guard.load({"defaults": {"cycle_timeout_s": 0.1}})

        async def slow_cycle() -> dict:
            await asyncio.sleep(5)
            return {"action": "executed"}

        result = await guard.wrap_cycle("agent-1", slow_cycle())
        assert result is None  # timed out

    def test_consciousness_call_gate(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        guard.load({"defaults": {"max_consciousness_calls_per_cycle": 2}})

        assert guard.allow_consciousness_call("agent-1") is True
        assert guard.allow_consciousness_call("agent-1") is True
        assert guard.allow_consciousness_call("agent-1") is False  # limit hit

    def test_suspend_unsuspend(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        assert guard.is_suspended("agent-1") is False
        guard.suspend("agent-1")
        assert guard.is_suspended("agent-1") is True
        guard.unsuspend("agent-1")
        assert guard.is_suspended("agent-1") is False

    def test_reset_heartbeat(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        state = guard._state_for("agent-1")
        state.cycles_this_heartbeat = 5
        guard.reset_heartbeat()
        assert state.cycles_this_heartbeat == 0

    def test_per_agent_overrides(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        guard.load(
            {
                "defaults": {"cycle_timeout_s": 120},
                "dev-cortiva": {"cycle_timeout_s": 300},
            }
        )
        assert guard.limits_for("dev-cortiva").cycle_timeout_s == 300
        assert guard.limits_for("qa-cortiva").cycle_timeout_s == 120

    def test_status(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        (tmp_path / "agent-1").mkdir()
        guard._state_for("agent-1")  # init state
        s = guard.status("agent-1")
        assert s["agent_id"] == "agent-1"
        assert "limits" in s
        assert "usage" in s
        assert s["suspended"] is False

    def test_post_cycle_check(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        state = guard._state_for("agent-1")
        state.violations.append("disk:600MB>500MB")
        violations = guard.post_cycle_check("agent-1")
        assert len(violations) == 1
        # Violations are cleared after check
        assert len(guard.post_cycle_check("agent-1")) == 0


def test_raise_cycle_timeout_floor_outlasts_terminal():
    """The guard must not kill cycles below the terminal's own timeout,
    or long claude runs get hard-killed and retried forever (Astrid's
    120s-timeout loop, 2026-06-07)."""
    from pathlib import Path

    from cortiva.core.resource_guard import ResourceGuard

    g = ResourceGuard(Path("/tmp"))
    assert g.limits_for("x").cycle_timeout_s == 120.0  # default
    g.raise_cycle_timeout_floor(360.0)
    assert g.limits_for("x").cycle_timeout_s == 360.0
    # Never lowers an already-higher ceiling
    g.raise_cycle_timeout_floor(200.0)
    assert g.limits_for("x").cycle_timeout_s == 360.0


def test_fabric_with_terminal_raises_cycle_timeout():
    """Fabric wires the floor from the terminal's timeout automatically."""
    import tempfile
    from pathlib import Path
    from unittest.mock import AsyncMock

    from cortiva.adapters.memory.inmemory import InMemoryAdapter
    from cortiva.core.fabric import Fabric

    terminal = AsyncMock()
    terminal._timeout = 300.0
    with tempfile.TemporaryDirectory() as d:
        fab = Fabric(
            agents_dir=Path(d) / "agents",
            memory=InMemoryAdapter(),
            consciousness=AsyncMock(),
            terminal=terminal,
        )
        # 300 (terminal) + 60 headroom = 360, above the 120 default
        assert fab.resource_guard.limits_for("a").cycle_timeout_s == 360.0


class TestDiskMeasurement:
    def test_managed_repo_clones_not_counted(self, tmp_path: Path) -> None:
        # cto's 865MB of node-provisioned clones refused every cycle (2026-11-05).
        guard = ResourceGuard(tmp_path)
        guard.load({"defaults": {"max_disk_mb": 0.005}})
        repos = tmp_path / "agent-1" / "workspace" / "repos" / "innovology.io"
        repos.mkdir(parents=True)
        (repos / "pack.bin").write_bytes(b"x" * 100_000)
        (tmp_path / "agent-1" / "notes.md").write_text("small")

        assert guard.pre_cycle_check("agent-1") is None

    def test_other_workspace_files_still_counted(self, tmp_path: Path) -> None:
        guard = ResourceGuard(tmp_path)
        guard.load({"defaults": {"max_disk_mb": 0.005}})
        scratch = tmp_path / "agent-1" / "workspace" / "scratch"
        scratch.mkdir(parents=True)
        (scratch / "dump.bin").write_bytes(b"x" * 100_000)

        result = guard.pre_cycle_check("agent-1")
        assert result is not None
        assert "disk" in result.lower()

    def test_measurement_cached_within_ttl(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guard = ResourceGuard(tmp_path)
        agent_dir = tmp_path / "agent-1"
        agent_dir.mkdir()
        assert guard._agent_disk_mb("agent-1") == 0.0

        (agent_dir / "big.bin").write_bytes(b"x" * 1_048_576)
        assert guard._agent_disk_mb("agent-1") == 0.0  # cached

        monkeypatch.setattr(rg, "_DISK_CACHE_TTL_S", 0.0)
        assert guard._agent_disk_mb("agent-1") == pytest.approx(1.0)

    def test_the_record_a_session_keeps_is_not_counted(self, tmp_path: Path) -> None:
        # One conversation resumed for every task: 443MB after a month, and
        # every cycle of the team's two busiest members refused (2026-12-09).
        guard = ResourceGuard(tmp_path)
        guard.load({"defaults": {"max_disk_mb": 0.005}})
        kept = tmp_path / "agent-1" / "workspace" / ".claude" / "projects" / "p"
        kept.mkdir(parents=True)
        (kept / "session.jsonl").write_bytes(b"x" * 100_000)

        assert guard.pre_cycle_check("agent-1") is None
        assert guard.stopped("agent-1") is None


class TestStopped:
    def test_a_refusal_that_lasts_is_known_with_its_reason_until_it_is_put_right(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(rg, "_DISK_CACHE_TTL_S", 0.0)
        guard = ResourceGuard(tmp_path)
        guard.load({"defaults": {"max_disk_mb": 1}})
        big = tmp_path / "agent-1" / "dump.bin"
        big.parent.mkdir(parents=True)
        big.write_bytes(b"x" * 2 * 1_048_576)

        assert guard.stopped("agent-1") is None
        assert "disk quota" in (guard.pre_cycle_check("agent-1") or "")
        since, why, lasting = guard.stopped("agent-1") or (0.0, "", False)
        assert lasting and why == "its folder holds 2MB and the system allows 1MB"
        assert guard.status("agent-1")["stopped"]["why"] == why
        # Refused again, it has been stopped since the first time.
        guard.reset_heartbeat()
        assert guard.pre_cycle_check("agent-1") is not None
        assert (guard.stopped("agent-1") or (0.0,))[0] == since
        # Put right, it works, and nothing says otherwise.
        big.unlink()
        assert guard.pre_cycle_check("agent-1") is None
        assert guard.stopped("agent-1") is None and guard.status("agent-1")["stopped"] is None

    def test_a_days_hours_worked_passes_by_itself_and_pacing_says_nothing(
        self, tmp_path: Path
    ) -> None:
        guard = ResourceGuard(tmp_path)
        assert guard.pre_cycle_check("agent-1", hours_today=12.5) is not None
        _since, why, lasting = guard.stopped("agent-1") or (0.0, "", True)
        assert not lasting and why == "it has worked its hours for today (12.5 of 12)"
        assert guard.pre_cycle_check("agent-1") is None and guard.stopped("agent-1") is None
        # A second cycle in one heartbeat is held to the next: the agent works.
        guard._state_for("agent-1").cycles_this_heartbeat = 1
        assert "max cycles per heartbeat" in (guard.pre_cycle_check("agent-1") or "")
        assert guard.stopped("agent-1") is None


def test_a_member_the_system_stops_is_shown_to_the_lead_and_handed_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from cortiva.adapters.memory.inmemory import InMemoryAdapter
    from cortiva.core import stages as st
    from cortiva.core.agent import TaskQueue
    from cortiva.core.fabric import Fabric

    monkeypatch.setattr(rg, "_DISK_CACHE_TTL_S", 0.0)
    f = Fabric(agents_dir=tmp_path / "agents", memory=InMemoryAdapter(), consciousness=AsyncMock())
    for name in ("lead", "ana", "ben"):
        f.register_agent(name).task_queue = TaskQueue(tasks=[])
    f._load_directory_cards = lambda: [
        {"id": "lead", "first": "Lena", "role": "Lead"},
        {"id": "ana", "first": "Ana", "role": "Bookkeeper"},
        {"id": "ben", "first": "Ben", "role": "Clerk"},
    ]
    mission = {
        "mission_id": "m-1",
        "title": "Books closed each month",
        "intent": "The owner can rely on the month's accounts.",
        "issued_by": {"name": "Olu", "role": "owner"},
        "team": ["lead", "ana", "ben"],
        "owner": "lead",
    }
    lead = f.agents["lead"]
    team = f._mission_team(mission)
    held_by_someone_else = {"who": "zed"}

    # All working: the team's order, and whoever holds fewest before that.
    assert f._other_hands(team, held_by_someone_else, lead="lead").id == "ana"
    holds = {"ana": 2, "ben": 1}
    assert f._other_hands(team, held_by_someone_else, lead="lead", holds=holds).id == "ben"
    assert f._place_who_is_stopped(lead, mission) == 0

    # Ana's folder goes over what the system allows: every cycle of hers is refused.
    f.resource_guard.load({"defaults": {"max_disk_mb": 1}})
    big = f.agents["ana"].directory / "dump.bin"
    big.write_bytes(b"x" * 2 * 1_048_576)
    assert f.resource_guard.pre_cycle_check("ana") is not None
    stopped = f._stopped_in_team(team)
    assert list(stopped) == ["ana"]
    assert stopped["ana"].startswith("stopped by the system since at least ")
    assert stopped["ana"].endswith("cannot work: its folder holds 2MB and the system allows 1MB")
    # Nothing is handed to her, though she holds least.
    assert f._other_hands(team, held_by_someone_else, lead="lead", holds={"ben": 3}).id == "ben"
    # The lead is shown it once, with the reason and who to tell.
    assert f._place_who_is_stopped(lead, mission) == 1
    item = next(
        t.description for t in lead.task_queue.tasks if "stopped by the system" in t.description
    )
    assert item.startswith("Ana is stopped by the system since at least ")
    assert "its folder holds 2MB and the system allows 1MB" in item
    assert "It is not Ana's doing" in item and "tell Olu today, once" in item
    assert f._place_who_is_stopped(lead, mission) == 0
    # And reads it where she steers, beside what Ana finished.
    record = st.lay_out(
        mission,
        "lead",
        "The owner reads accounts she can rely on",
        [("Each is entered and coded", True, "share", "NOT KNOWN", ["codes match"], [])],
    )
    steer = st.review_prompt(mission, record, team, {}, stopped=stopped)
    assert "- ana: nothing. ana is stopped by the system since at least " in steer
    assert "Nothing new is turned to ana while it lasts" in steer
    assert "- ben: nothing" in steer and "ben is stopped" not in steer

    # Put right, she works again and is first in the team's order as before.
    big.unlink()
    f.resource_guard.reset_heartbeat()
    assert f.resource_guard.pre_cycle_check("ana") is None
    assert f._stopped_in_team(team) == {}
    assert f._other_hands(team, held_by_someone_else, lead="lead").id == "ana"
    assert f._place_who_is_stopped(lead, mission) == 0 and "ana" not in f._stopped_said
