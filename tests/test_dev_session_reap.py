"""Fabric reaping of detached dev sessions onto the task queue."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cortiva.adapters.memory.inmemory import InMemoryAdapter
from cortiva.core.agent import Task, TaskQueue
from cortiva.core.dev_sessions import SessionResult
from cortiva.core.fabric import Fabric


def _fabric(tmp_path: Path) -> Fabric:
    f = Fabric(agents_dir=tmp_path / "agents", memory=InMemoryAdapter(), consciousness=MagicMock())
    f._dev_sessions_enabled = True
    return f


def _agent(*tasks: Task):
    return SimpleNamespace(
        id="a1",
        task_queue=TaskQueue(tasks=list(tasks)),
        tasks_completed_today=0,
        tasks_escalated_today=0,
    )


@pytest.mark.asyncio
async def test_reap_marks_success_done(tmp_path: Path):
    f = _fabric(tmp_path)
    t = Task(id="t1", description="fix CI", status="in_progress")
    agent = _agent(t)
    f.dev_sessions._completed["a1"].append(
        SessionResult(
            agent_id="a1", task_id="t1", ok=True, outcome="fixed it", critique="LGTM", tools_used=3
        )
    )
    await f._reap_dev_sessions(agent)
    assert t.status == "done" and t.outcome == "fixed it"
    assert agent.tasks_completed_today == 1
    assert f.dev_sessions.drain_completed("a1") == []  # consumed


@pytest.mark.asyncio
async def test_reap_marks_failure_exception(tmp_path: Path):
    f = _fabric(tmp_path)
    t = Task(id="t1", description="fix CI", status="in_progress")
    agent = _agent(t)
    f.dev_sessions._completed["a1"].append(
        SessionResult(agent_id="a1", task_id="t1", ok=False, error="claude timed out")
    )
    await f._reap_dev_sessions(agent)
    assert t.status == "exception" and "timed out" in t.error
    assert t in agent.task_queue.exceptions
    assert agent.tasks_escalated_today == 1


@pytest.mark.asyncio
async def test_reap_noop_when_nothing_completed(tmp_path: Path):
    f = _fabric(tmp_path)
    t = Task(id="t1", description="x", status="in_progress")
    agent = _agent(t)
    await f._reap_dev_sessions(agent)
    assert t.status == "in_progress"  # untouched


@pytest.mark.asyncio
async def test_a_session_that_used_no_tools_is_not_done_and_gets_no_second_session(tmp_path: Path):
    """2026-11-06: 41 of 280 reaped sessions used no tools — Claude answered in
    prose ('Route CI status request to CTO', 'Delegate to CTO') — and each was
    marked done and remembered as done. Not a delivery: back to pending, and
    the next attempt runs on the local model, not another session."""
    f = _fabric(tmp_path)
    t = Task(id="t1", description="Route CI status request to CTO", status="in_progress")
    agent = _agent(t)
    f.dev_sessions._completed["a1"].append(
        SessionResult(
            agent_id="a1", task_id="t1", ok=True, outcome="I would suggest…", tools_used=0
        )
    )
    await f._reap_dev_sessions(agent)
    assert t.status == "pending" and t.outcome == ""
    assert agent.tasks_completed_today == 0
    # The terminal path now declines it, so consciousness executes it.

    async def _available() -> bool:
        return True

    f.terminal = SimpleNamespace(is_available=_available)
    assert await f._execute_via_terminal(agent, t) is None
    # A session that did use its hands is still a completion.
    t2 = Task(id="t2", description="Fix the lead form 500", status="in_progress")
    agent2 = _agent(t2)
    f.dev_sessions._completed["a1"].append(
        SessionResult(agent_id="a1", task_id="t2", ok=True, outcome="fixed", tools_used=7)
    )
    await f._reap_dev_sessions(agent2)
    assert t2.status == "done" and agent2.tasks_completed_today == 1


def _result(desc: str, **kw) -> SessionResult:
    from cortiva.core.agent import _task_key

    meta = {"task_key": _task_key(desc), "description": desc, "priority": 0}
    return SessionResult(agent_id="a1", task_id="task-4", ok=True, tools_used=6, meta=meta, **kw)


@pytest.mark.asyncio
async def test_a_result_finds_its_task_after_the_plan_was_rewritten(tmp_path: Path):
    """``task-4`` is a line number. The plan gained a line while the session
    worked, so the fourth line is now somebody else's task."""
    f = _fabric(tmp_path)
    other = Task(id="task-4", description="Reply to the founder")
    mine = Task(id="task-5", description="Fix asset routing on admin")
    agent = _agent(other, mine)
    f.dev_sessions._completed["a1"].append(_result("Fix asset routing on admin", outcome="fixed"))
    await f._reap_dev_sessions(agent)
    assert mine.status == "done" and mine.outcome == "fixed"
    assert other.status == "pending"


@pytest.mark.asyncio
async def test_a_result_for_a_subtask_is_applied(tmp_path: Path):
    f = _fabric(tmp_path)
    leaf = Task(id="task-2", description="Send the reply")
    agent = _agent(Task(id="task-1", description="Handle the directive", subtasks=[leaf]))
    f.dev_sessions._completed["a1"].append(_result("Send the reply", outcome="sent"))
    await f._reap_dev_sessions(agent)
    assert leaf.status == "done"


@pytest.mark.asyncio
async def test_work_done_for_a_task_the_plan_dropped_is_still_recorded(tmp_path: Path):
    f = _fabric(tmp_path)
    agent = _agent(Task(id="task-1", description="Something else"))
    agent.directory = tmp_path
    f.dev_sessions._completed["a1"].append(_result("Track the PR to merge", outcome="merged"))
    await f._reap_dev_sessions(agent)
    assert agent.tasks_completed_today == 1
    assert "track the pr to merge" in (tmp_path / "done.jsonl").read_text()
    remembered = await f.memory.search("a1", "Track the PR to merge")
    assert any("merged" in r.content for r in remembered)
    assert agent.task_queue.tasks[0].status == "pending"


def test_a_running_session_is_known_by_its_task_not_its_line(tmp_path: Path):
    f = _fabric(tmp_path)
    f._terminal_context_for_session = MagicMock(side_effect=AssertionError("relaunched"))
    f.dev_sessions._in_flight_tasks["a1"].add("fix asset routing on admin")
    moved = Task(id="task-9", description="Fix asset routing on admin")
    assert f._dispatch_dev_session(SimpleNamespace(id="a1"), moved) is True
    assert moved.status == "in_progress"


@pytest.mark.asyncio
async def test_a_finished_session_is_told_to_the_members_watcher(tmp_path: Path):
    from cortiva.core import watcher as wa

    f = _fabric(tmp_path)
    t = Task(id="t1", description="Fix CI on PR 12", status="in_progress")
    agent = _agent(t)
    agent.directory = tmp_path / "agents" / "a1"
    f._watch_notes()[("a1", "t1")] = [{"kind": "recovery", "text": "rerun replays the old body"}]
    f.dev_sessions._completed["a1"].append(
        SessionResult(
            agent_id="a1",
            task_id="t1",
            ok=True,
            outcome="fixed it",
            tools_used=3,
            meta={"trail": ["Bash: gh pr checks 12", "Bash: git push"]},
        )
    )
    await f._reap_dev_sessions(agent)

    (seen,), _ = wa._unread(agent.directory)
    assert seen["kind"] == "did" and seen["task_key"] == "fix ci on pr 12"
    assert seen["said"] == "fixed it"
    assert seen["trail"] == ["Bash: gh pr checks 12", "Bash: git push"]
    assert seen["notes"] == [{"kind": "recovery", "text": "rerun replays the old body"}]
    assert f._watch_notes() == {}


def test_the_reviewer_reads_the_report_against_what_the_session_ran(monkeypatch) -> None:
    """Mini-2, 8 to 12 December 2026: left to find out for itself, the reviewer
    ran 5,477 commands across 1,825 reviews and never once said the work was sound."""
    import asyncio
    from types import SimpleNamespace

    from cortiva.core.fabric import Fabric
    from cortiva.skills.claude_code_deep_think import wrapper

    asked: list[tuple[str, list[str]]] = []

    def _review(prompt: str, *, timeout_s: float = 0.0, extra_args=None):
        asked.append((prompt, list(extra_args or [])))
        return SimpleNamespace(text="  LGTM \n")

    monkeypatch.setattr(wrapper, "deep_think", _review)
    fab = Fabric.__new__(Fabric)
    steps = ["Bash: gh pr view 590 --json state,headRefOid", "Bash: gh pr checks 590"]
    said = asyncio.run(
        fab._slot_b_critique(
            "Review PR #590", "Merged already; nothing to do.", None, "ORDERS", steps=steps
        )
    )
    assert said == "LGTM"
    prompt, args = asked[0]
    # What was run is in front of it, in order, with the report and the task.
    assert "Review PR #590" in prompt and "Merged already; nothing to do." in prompt
    assert prompt.index("gh pr view 590") < prompt.index("gh pr checks 590")
    # One turn, no tools of its own, and it may pass what is supported.
    assert args == ["--max-turns", "1"] and "Use no tools" in prompt and "'LGTM'" in prompt
    assert "nothing had changed and leaving it alone is sound" in prompt
    assert prompt.rstrip().endswith("ORDERS")

    # On the session's own model where that is known; and a session that ran nothing is told so.
    asyncio.run(fab._slot_b_critique("Do it", "Done.", "opus", steps=[]))
    prompt, args = asked[1]
    assert args == ["--model", "opus", "--max-turns", "1"]
    assert "Their session ran nothing" in prompt

    # No reviewer to be had: no verdict, and the session's result stands.
    def _down(*_a, **_k):
        raise wrapper.DeepThinkError("no binary")

    monkeypatch.setattr(wrapper, "deep_think", _down)
    assert asyncio.run(fab._slot_b_critique("Do it", "Done.", None, steps=steps)) == ""
