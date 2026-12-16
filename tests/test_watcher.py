"""The watcher beside a member: it notices a procedure forming, keeps one
procedure per kind of work, and counts success from what happened after."""

from __future__ import annotations

from pathlib import Path

import pytest

from cortiva.core import watcher as wa


class Small:
    """A small model that answers from a script, and remembers what it was asked."""

    def __init__(self, **answers: str) -> None:
        self.answers = answers
        self.asked: list[str] = []

    async def __call__(self, prompt: str) -> str:
        self.asked.append(prompt)
        if "Is what they just did one of those kinds" in prompt:
            return self.answers.get("same", "NONE")
        if "will have to do again" in prompt:
            return self.answers.get("kind", "ONCE")
        if "Write the procedure as it should now read" in prompt:
            return self.answers.get("steps", "1. gh pr view <n>\n2. git rebase origin/main")
        if "lost time to a false step" in prompt:
            return self.answers.get("trap", "rerun replays the old PR body -> push a commit")
        if "why did the way it was done not hold" in prompt:
            return self.answers.get("why", "the checks were never re-run on the new commit")
        if "Is it one of those kinds" in prompt:
            return self.answers.get("match", "NONE")
        return ""


def _did(agent: Path, key: str, **more: object) -> None:
    wa.saw(
        agent,
        "did",
        task_key=key,
        desc=f"Bring PR {key} up to date with main and push",
        said="Rebased and pushed; CI green.",
        trail=["Bash: gh pr view 12", "Bash: git rebase origin/main"],
        **more,
    )


@pytest.mark.asyncio
async def test_work_likely_to_come_again_becomes_a_procedure(tmp_path: Path) -> None:
    small = Small(kind="Rebase a pull request that conflicts with main")
    _did(tmp_path, "pr 12", notes=[{"kind": "recovery", "text": "gh run rerun failed again"}])

    changed = await wa.think(tmp_path, small, now=1000.0)

    assert [c["what"] for c in changed] == ["new"]
    (proc,) = wa.load(tmp_path)
    assert proc["kind"] == "Rebase a pull request that conflicts with main"
    assert "git rebase origin/main" in proc["steps"]
    assert proc["tried"] == 1 and proc["held"] == 0
    assert proc["traps"] == ["rerun replays the old PR body -> push a commit"]
    # The small model was shown the steps the session took, as it took them.
    assert "Bash: git rebase origin/main" in small.asked[0]
    assert wa.waiting(tmp_path) == 0


@pytest.mark.asyncio
async def test_a_one_off_is_left_out_of_the_book(tmp_path: Path) -> None:
    _did(tmp_path, "pr 12")
    changed = await wa.think(tmp_path, Small(kind="ONCE"), now=1000.0)
    assert [c["what"] for c in changed] == ["once"]
    assert wa.load(tmp_path) == []


@pytest.mark.asyncio
async def test_the_same_kind_again_grows_one_procedure(tmp_path: Path) -> None:
    _did(tmp_path, "pr 12")
    await wa.think(tmp_path, Small(kind="Rebase a pull request that conflicts"), now=1000.0)
    _did(tmp_path, "pr 31", notes=[{"kind": "procedure", "text": "1. fetch\n2. rebase\n3. push"}])
    again = Small(same="1", steps="1. git fetch\n2. git rebase origin/main\n3. git push")

    changed = await wa.think(tmp_path, again, now=2000.0)

    assert [c["what"] for c in changed] == ["again"]
    (proc,) = wa.load(tmp_path)
    assert proc["tried"] == 2
    assert proc["steps"].endswith("3. git push")
    assert proc["tasks"] == ["pr 12", "pr 31"]


@pytest.mark.asyncio
async def test_success_is_what_stayed_done_not_what_was_reported(tmp_path: Path) -> None:
    _did(tmp_path, "pr 12")
    await wa.think(tmp_path, Small(kind="Rebase a pull request that conflicts"), now=1000.0)

    assert wa.settle(tmp_path, now=1000.0 + 3600) == []
    assert "1 too recent to say" in wa.block(wa.load(tmp_path)[0])

    held = wa.settle(tmp_path, now=1000.0 + wa.HELD_AFTER_S + 1)
    assert [h["what"] for h in held] == ["held"]
    (proc,) = wa.load(tmp_path)
    assert proc["held"] == 1 and proc["open"] == []
    assert "1 stayed done" in wa.block(proc)


@pytest.mark.asyncio
async def test_work_that_comes_back_counts_against_the_way_it_was_done(tmp_path: Path) -> None:
    _did(tmp_path, "pr 12")
    small = Small(kind="Fix failing checks on a pull request")
    await wa.think(tmp_path, small, now=1000.0)

    # Reported done, and the same piece of work is done again. Twice.
    _did(tmp_path, "pr 12")
    await wa.think(tmp_path, small, now=2000.0)
    _did(tmp_path, "pr 12")
    changed = await wa.think(tmp_path, small, now=3000.0)

    assert [c["what"] for c in changed] == ["back", "again"]
    (proc,) = wa.load(tmp_path)
    assert proc["tried"] == 3 and proc["came_back"] == 2 and proc["held"] == 0
    shown = wa.block(proc, "pr 12")
    assert "has come back to you 2 times after being reported done" in shown
    assert "the checks were never re-run on the new commit" in shown
    # The mind that plans the work is told too.
    mind = wa.mind_block(tmp_path)
    assert "Reported done and back with you more than once" in mind
    assert "2 times: Bring PR pr 12 up to date" in mind


@pytest.mark.asyncio
async def test_the_world_reopening_work_is_a_return_with_its_reason(tmp_path: Path) -> None:
    _did(tmp_path, "pr 12")
    small = Small(kind="Fix failing checks on a pull request", why="CI was still red")
    await wa.think(tmp_path, small, now=1000.0)
    wa.saw(tmp_path, "back", task_key="pr 12", why="ticked done and GitHub still shows it owed")

    changed = await wa.think(tmp_path, small, now=2000.0)

    assert changed == [
        {
            "what": "back",
            "kind": "Fix failing checks on a pull request",
            "why": "CI was still red",
            "id": wa.load(tmp_path)[0]["id"],
        }
    ]
    assert "GitHub still shows it owed" in small.asked[-1]
    # It is not counted as held later: the trial is closed.
    assert wa.settle(tmp_path, now=1000.0 + wa.HELD_AFTER_S + 1) == []


@pytest.mark.asyncio
async def test_new_work_of_a_known_kind_starts_from_the_procedure(tmp_path: Path) -> None:
    _did(tmp_path, "pr 12")
    await wa.think(tmp_path, Small(kind="Rebase a pull request that conflicts"), now=1000.0)

    hit = await wa.match(tmp_path, "PR 77 conflicts with main", "pr 77", Small(match="SAME 1"))
    miss = await wa.match(tmp_path, "Write the monthly report", "report", Small(match="NONE"))
    # The same piece of work is known without asking anyone.
    silent = Small()
    same = await wa.match(tmp_path, "whatever", "pr 12", silent)

    assert hit is not None and "git rebase origin/main" in wa.block(hit)
    assert miss is None
    assert same is not None and silent.asked == []


@pytest.mark.asyncio
async def test_the_procedures_file_gains_a_section_and_keeps_the_rest(tmp_path: Path) -> None:
    (tmp_path / "identity").mkdir()
    path = tmp_path / "identity" / "procedures.md"
    path.write_text("# amara — Procedures\n\nHand-written note.\n")
    _did(tmp_path, "pr 12")
    await wa.think(tmp_path, Small(kind="Rebase a pull request that conflicts"), now=1000.0)

    assert wa.write_markdown(tmp_path) is True
    assert wa.write_markdown(tmp_path) is False  # nothing new to write
    text = path.read_text()
    assert text.startswith("# amara — Procedures\n\nHand-written note.")
    assert "### Rebase a pull request that conflicts" in text
    assert text.count(wa.MD_START) == 1


def test_a_step_is_a_line_the_small_model_can_read() -> None:
    line = wa.step_line("Bash", {"command": "gh pr view 12\n  --json title"})
    assert line == "Bash: gh pr view 12 --json title"
    assert wa.step_line("Edit", {"file_path": "/a/b.py"}) == "Edit: /a/b.py"


@pytest.mark.asyncio
async def test_a_regular_round_done_again_is_not_work_coming_back(tmp_path: Path) -> None:
    small = Small(kind="Check the sent log for unanswered mail", why="routine")
    _did(tmp_path, "check sent log")
    await wa.think(tmp_path, small, now=1000.0)
    _did(tmp_path, "check sent log")

    changed = await wa.think(tmp_path, small, now=2000.0)

    assert [c["what"] for c in changed] == ["again"]
    (proc,) = wa.load(tmp_path)
    assert proc["came_back"] == 0 and proc["held"] == 1 and proc["tried"] == 2
    assert "come back to you" not in wa.block(proc, "check sent log")


@pytest.mark.asyncio
async def test_no_steps_are_written_when_how_it_was_done_is_not_on_record(tmp_path: Path) -> None:
    small = Small(kind="Diagnose a drop in form submissions")
    wa.saw(
        tmp_path,
        "did",
        task_key="drop",
        desc="Diagnose the contact page drop",
        said="Found it.",
        notes=[{"kind": "recovery", "text": "assumed conversions without visits"}],
    )
    await wa.think(tmp_path, small, now=1000.0)

    (proc,) = wa.load(tmp_path)
    assert proc["steps"] == "" and proc["traps"]
    assert not any("Write the procedure" in q for q in small.asked)
    assert "How you do it" not in wa.block(proc)


@pytest.mark.asyncio
async def test_steps_naming_somewhere_the_record_does_not_are_thrown_away(tmp_path: Path) -> None:
    made_up = "1. Log in to https://analytics.corp.com/dashboard\n2. Click Report"
    _did(tmp_path, "pr 12")
    await wa.think(tmp_path, Small(kind="Rebase a pull request", steps=made_up), now=1000.0)
    assert wa.load(tmp_path)[0]["steps"] == ""


@pytest.mark.asyncio
async def test_the_same_work_under_new_words_is_known_as_already_reported_done(
    tmp_path: Path,
) -> None:
    class Sees(Small):
        async def __call__(self, prompt: str) -> str:
            if "the very same piece of work" in prompt:
                self.asked.append(prompt)
                return self.answers.get("piece", "NONE")
            return await super().__call__(prompt)

    small = Sees(kind="Review a pull request", same="1", piece="1")
    _did(tmp_path, "review pr 425 per yuki")
    await wa.think(tmp_path, small, now=1000.0)
    (proc,) = wa.load(tmp_path)

    # Before the work starts: the session is told it already reported this done.
    earlier = await wa.reported_done(
        small, proc, "Review PR #425 for alignment", "review pr 425 for"
    )
    assert earlier is not None
    shown = wa.block(proc, "review pr 425 for", earlier=earlier, now=1000.0 + 20 * 60)
    assert "You reported this same piece of work done 20 minutes ago" in shown
    assert "do not do it over" in shown

    # After it is done again anyway: it counts as having come back.
    wa.saw(
        tmp_path,
        "did",
        task_key="review pr 425 for",
        desc="Review PR #425 for alignment",
        said="Done.",
    )
    changed = await wa.think(tmp_path, small, now=2200.0)
    assert [c["what"] for c in changed] == ["back", "again"]
    assert wa.load(tmp_path)[0]["came_back"] == 1

    # Work of the same kind on a different thing is not the same piece.
    other = Sees(piece="NONE")
    assert (
        await wa.reported_done(other, wa.load(tmp_path)[0], "Review PR #9", "review pr 9") is None
    )


def test_the_command_that_brings_the_small_model_back_is_read_from_beside_its_address(
    tmp_path: Path,
) -> None:
    import json

    assert wa.restart_command(tmp_path) == []
    (tmp_path / wa.CONFIG_FILE).write_text(json.dumps({"url": "http://127.0.0.1:9101/v1"}))
    assert wa.restart_command(tmp_path) == []
    (tmp_path / wa.CONFIG_FILE).write_text(
        json.dumps({"url": "http://127.0.0.1:9101/v1", "restart": ["svc", "restart", "small"]})
    )
    assert wa.restart_command(tmp_path) == ["svc", "restart", "small"]
    # A command is a list of words; anything else is not run.
    (tmp_path / wa.CONFIG_FILE).write_text(json.dumps({"url": "http://x", "restart": "rm -rf /"}))
    assert wa.restart_command(tmp_path) == []


async def test_a_small_model_that_stops_answering_is_brought_back_once_in_a_while(
    monkeypatch,
) -> None:
    import subprocess
    from types import SimpleNamespace

    from cortiva.core.fabric import Fabric

    ran: list[list[str]] = []
    monkeypatch.setattr(wa, "config", lambda home=None: {"url": "http://127.0.0.1:9101/v1"})
    monkeypatch.setattr(wa, "restart_command", lambda home=None: ["svc", "restart", "small"])
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **kw: ran.append(list(cmd)) or SimpleNamespace(returncode=0)
    )
    fab = Fabric.__new__(Fabric)
    fab._watcher_failed = 7

    assert await fab._restart_small_model() is True
    assert ran == [["svc", "restart", "small"]] and fab._watcher_failed == 0
    # Not again straight away, however many more go unanswered.
    fab._watcher_failed = 9
    assert await fab._restart_small_model() is False and len(ran) == 1
    # Where no command is written down, nothing is run.
    monkeypatch.setattr(wa, "restart_command", lambda home=None: [])
    fab._watcher_restarted_at = -1e9
    assert await fab._restart_small_model() is False and len(ran) == 1
