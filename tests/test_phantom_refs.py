"""Challenge the source at plan time: a task that promises to land, merge or
close a PR/issue that is not hers — or that exists nowhere she can see — is
struck before it buys a session. innovology.io#48 (a dependabot bump) rode
the CTO's plan for a day as 'Land PR #48'."""

from __future__ import annotations

from pathlib import Path

from cortiva.adapters.memory.inmemory import InMemoryAdapter
from cortiva.adapters.protocols import ConsciousResponse
from cortiva.core import grounding
from cortiva.core.agent import Task, TaskQueue
from cortiva.core.fabric import Fabric


class _Model:
    async def think(self, agent_id, context, prompt, **kwargs):
        return ConsciousResponse(content="ok", tokens_in=1, tokens_out=1, model="m")

    async def reflect(self, agent_id, context, day_summary):
        return ConsciousResponse(content="ok", tokens_in=1, tokens_out=1, model="m")


def _rig(tmp_path: Path, monkeypatch):
    fabric = Fabric(
        agents_dir=tmp_path / "agents", memory=InMemoryAdapter(), consciousness=_Model()
    )
    agent = fabric.register_agent("cto")
    (agent.directory / "credentials.json").write_text('{"GH_TOKEN": "t"}')
    monkeypatch.setattr(grounding, "github_login", lambda token, timeout=8.0: "samantha-innovology")
    known = {
        ("Innovology/innovology.io", "48"): {"author": "dependabot[bot]", "title": "Bump rouge"},
        ("Innovology/cortiva", "301"): {
            "author": "samantha-innovology",
            "title": "feat: ai-native",
        },
    }
    reads: list[str] = []

    def _read(ref, token, timeout=8.0):
        key = (f"{ref['owner']}/{ref['repo']}", str(ref["number"]))
        reads.append(f"{key[0]}#{key[1]}")
        hit = known.get(key)
        if not hit:
            return {**ref, "status": "unreadable", "reason": "404"}
        return {**ref, "status": "read", "kind": "pull request", "state": "open", **hit}

    monkeypatch.setattr(grounding, "read_github_ref", _read)
    monkeypatch.setattr(
        grounding,
        "_github_get",
        lambda url, token, timeout: [
            {"full_name": "Innovology/innovology.io"},
            {"full_name": "Innovology/cortiva"},
        ],
    )
    return fabric, agent, reads


def test_a_task_naming_someone_elses_or_a_nonexistent_pr_is_struck(tmp_path, monkeypatch) -> None:
    fabric, agent, reads = _rig(tmp_path, monkeypatch)
    agent.task_queue = TaskQueue(
        tasks=[
            Task(id="a", description="Land PR #48 (feat/ai-native: mandatory AI delegation field)"),
            Task(id="b", description="Land PR #301 after review"),
            Task(id="c", description="Close issue #777 once the fix is in"),
            Task(id="d", description="Review the notes on PR #48 for context"),  # no landing verb
            Task(id="e", description="Merge Innovology/cortiva#301 and tag"),
        ]
    )
    assert fabric._strike_phantom_refs(agent) == 2
    by_id = {t.id: t for t in agent.task_queue.tasks}
    assert by_id["a"].status == "skipped"
    assert "no PR/issue #48 of yours in any repo you can see" in by_id["a"].description
    assert "Innovology/innovology.io#48 is dependabot[bot]'s" in by_id["a"].description
    assert by_id["b"].status == "pending"  # hers
    assert (
        by_id["c"].status == "skipped"
        and "no PR/issue #777 in any repo you can see" in by_id["c"].description
    )
    assert by_id["d"].status == "pending"  # about it, not landing it
    assert by_id["e"].status == "pending"  # explicit repo, hers


def test_a_task_about_pull_requests_already_merged_or_closed_is_struck(
    tmp_path, monkeypatch
) -> None:
    fabric, agent, _ = _rig(tmp_path, monkeypatch)
    site = "Innovology/innovology.io"
    merged = {"state": "closed", "merged": True, "author": "samantha-innovology", "title": "t"}
    known = {
        (site, "490"): {**merged, "closed_at": "2026-12-08T14:54:00Z"},
        (site, "481"): {**merged, "closed_at": "2026-12-09T22:18:00Z"},
        (site, "580"): {**merged, "closed_at": "2026-12-12T10:00:00Z"},
        (site, "472"): {**merged, "merged": False, "closed_at": "2026-12-10T07:32:00Z"},
        (site, "584"): {**merged, "merged": False, "closed_at": "2026-12-12T19:12:00Z"},
        (site, "575"): {**merged, "state": "open", "merged": False, "closed_at": ""},
    }

    def _read(ref, token, timeout=8.0):
        hit = known.get((f"{ref['owner']}/{ref['repo']}", str(ref["number"])))
        if not hit:
            return {**ref, "status": "unreadable", "reason": "404"}
        return {**ref, "status": "read", "kind": "pull request", **hit}

    monkeypatch.setattr(grounding, "read_github_ref", _read)
    lines = [
        "Repair failing CI checks on PR #490 (ADR Lint, AC Lint)",
        "Approve PM sign-off for PRs #472 and #481 by 17:00 UTC",
        f"{site}#490 is yours and cannot land while its checks fail on GitHub",
        "Review PR #575 and PR #490 before the stand-up",
        "Review PR #490, then look at #575",
        "Decide whether to reopen PR #584 and request an approval",
        "Review the revenue reading now that PR #580 is merged",
        "Review PR #999 for the new hero",
        "Write the weekly article on AI governance",
        "Send the outreach, but only after PR #490 merges",
        'Another route to the same end: write to 50 founders. (The first way, "Review and '
        'merge PR #490 to fix the form", is waiting on someone else; this does not wait.)',
    ]
    agent.task_queue = TaskQueue(
        tasks=[Task(id=f"t{i}", description=d, status="pending") for i, d in enumerate(lines)]
    )

    # What GitHub says is read behind the loop: nothing is struck on what is not known yet.
    assert fabric._strike_settled_refs(agent) == 0
    fabric._ref_reader.join(10)
    # Then where she can look is known, then what is there: each pass strikes what it can.
    struck = fabric._strike_settled_refs(agent)
    fabric._ref_reader.join(10)
    struck += fabric._strike_settled_refs(agent)
    assert struck == 3
    tasks = agent.task_queue.tasks
    assert [t.status for t in tasks] == ["skipped"] * 3 + ["pending"] * 8
    # What ended, and when, is said where the mind will read it.
    assert f"*(struck: {site}#490 was merged on 8 Dec: nothing is left to do there)*" in (
        tasks[0].description
    )
    assert f"{site}#472 was closed without merging on 10 Dec; {site}#481 was merged on 9 Dec" in (
        tasks[1].description
    )
    # One still open, a number it could not place, a task that starts from the merge
    # or would undo the close, one it cannot read, one that names none, and one that
    # only quotes another task: all stand.
    assert all("struck" not in t.description for t in tasks[3:])
    # Struck once: the pass does not go over its own work.
    assert fabric._strike_settled_refs(agent) == 0


def test_github_is_asked_again_at_the_moment_a_session_would_be_bought(
    tmp_path, monkeypatch
) -> None:
    """A team that merges inside the hour outruns a pass made when the plan
    is: in one day 68 of 506 sessions began on pull requests already merged
    or closed, 32 of them settled less than an hour before (Mini-2, 15 to
    16 Dec 2026)."""
    import asyncio

    fabric, agent, _ = _rig(tmp_path, monkeypatch)
    site = "Innovology/innovology.io"
    state = {"597": "open", "575": "open"}
    reads: list[str] = []

    def _read(ref, token, timeout=8.0):
        num = str(ref["number"])
        reads.append(f"{ref['owner']}/{ref['repo']}#{num}")
        if f"{ref['owner']}/{ref['repo']}" != site or num not in state:
            return {**ref, "status": "unreadable", "reason": "404"}
        closed = state[num] == "closed"
        return {
            **ref,
            "status": "read",
            "kind": "pull request",
            "state": state[num],
            "merged": closed,
            "closed_at": "2026-12-15T20:32:00Z" if closed else "",
            "author": "amara-innovology",
            "title": "t",
        }

    monkeypatch.setattr(grounding, "read_github_ref", _read)
    launched: list[str] = []
    fabric._dev_sessions_enabled = True
    fabric._dispatch_dev_session = lambda a, t: launched.append(t.id) or True

    class _Terminal:
        async def is_available(self):
            return True

    fabric.terminal = _Terminal()
    review = Task(id="r", description="Review PR #597 for final approval and merge")
    after = Task(id="a", description="Read the lead figures now that PR #597 is merged")
    both = Task(id="b", description="Review PR #597 and PR #575 before the stand-up")
    agent.task_queue = TaskQueue(tasks=[review, after, both])

    # Open when the task comes up: the session is launched, as before.
    assert asyncio.run(fabric._execute_via_terminal(agent, review)) is True
    assert launched == ["r"] and review.status == "pending"

    # Merged since. Kept as open a minute ago, it is asked about again.
    state["597"] = "closed"
    before = len(reads)
    assert asyncio.run(fabric._execute_via_terminal(agent, review)) is True
    assert launched == ["r"] and review.status == "skipped"
    assert f"*(struck: {site}#597 was merged on 15 Dec: nothing is left to do there)*" in (
        review.description
    )
    assert len(reads) > before
    # Work that starts from the merge, and work with one still open, go ahead.
    assert asyncio.run(fabric._execute_via_terminal(agent, after)) is True
    assert asyncio.run(fabric._execute_via_terminal(agent, both)) is True
    assert launched == ["r", "a", "b"] and after.status == both.status == "pending"
    # Closed is kept: the next task about it costs GitHub nothing.
    again = Task(id="g", description=f"Fix the failing checks on {site}#597")
    agent.task_queue.tasks.append(again)
    before = len(reads)
    assert asyncio.run(fabric._execute_via_terminal(agent, again)) is True
    assert again.status == "skipped" and len(reads) == before


def test_github_away_or_a_session_already_at_work_leaves_the_task_alone(
    tmp_path, monkeypatch
) -> None:
    import asyncio

    fabric, agent, _ = _rig(tmp_path, monkeypatch)

    def _down(ref, token, timeout=8.0):
        raise OSError("no route to host")

    monkeypatch.setattr(grounding, "read_github_ref", _down)
    task = Task(id="r", description="Review PR #597 for final approval and merge")
    agent.task_queue = TaskQueue(tasks=[task])
    assert asyncio.run(fabric._settled_before_session(agent, task)) is False
    assert task.status == "pending" and "struck" not in task.description

    merged = {"state": "closed", "merged": True, "closed_at": "2026-12-15T20:32:00Z"}
    monkeypatch.setattr(
        grounding,
        "read_github_ref",
        lambda ref, token, timeout=8.0: {**ref, "status": "read", "author": "a", **merged},
    )
    # A session that already owns the task is not undone from under it.
    fabric.dev_sessions.is_in_flight = lambda agent_id, key: True
    assert asyncio.run(fabric._settled_before_session(agent, task)) is False
    assert task.status == "pending"


def test_the_settled_pass_reads_behind_the_loop_and_once(tmp_path, monkeypatch) -> None:
    fabric, agent, _ = _rig(tmp_path, monkeypatch)
    site = "Innovology/innovology.io"
    reads: list[str] = []

    def _read(ref, token, timeout=8.0):
        reads.append(f"{ref['owner']}/{ref['repo']}#{ref['number']}")
        return {
            **ref,
            "status": "read",
            "kind": "pull request",
            "state": "closed",
            "merged": True,
            "author": "samantha-innovology",
            "title": "t",
            "closed_at": "2026-12-09T10:00:00Z",
        }

    monkeypatch.setattr(grounding, "read_github_ref", _read)
    agent.task_queue = TaskQueue(
        tasks=[
            Task(id=f"t{n}", description=f"Merge {site}#{n} on GitHub", status="pending")
            for n in range(500, 510)
        ]
    )
    # The pass itself reads nothing: it asks for the reading and goes on.
    assert fabric._strike_settled_refs(agent) == 0 and all(
        t.status == "pending" for t in agent.task_queue.tasks
    )
    fabric._ref_reader.join(10)
    assert len(reads) == 10
    # The next pass strikes from what was read, and asks again of nothing.
    assert fabric._strike_settled_refs(agent) == 10
    assert fabric._strike_settled_refs(agent) == 0 and len(reads) == 10


def test_a_bare_number_in_two_places_is_read_where_her_plan_is_at_work(
    tmp_path, monkeypatch
) -> None:
    fabric, agent, _ = _rig(tmp_path, monkeypatch)
    site, other = "Innovology/innovology.io", "Innovology/cortiva"
    done = {"state": "closed", "merged": True, "author": "yuki-innovology", "title": "t"}
    known = {
        (site, "472"): {**done, "closed_at": "2026-12-10T07:32:00Z"},
        (other, "472"): {**done, "state": "open", "merged": False, "closed_at": ""},
        (site, "301"): {**done, "closed_at": "2026-12-01T07:00:00Z"},
        (other, "301"): {**done, "state": "open", "merged": False, "closed_at": ""},
    }

    def _read(ref, token, timeout=8.0):
        hit = known.get((f"{ref['owner']}/{ref['repo']}", str(ref["number"])))
        if not hit:
            return {**ref, "status": "unreadable", "reason": "404"}
        return {**ref, "status": "read", "kind": "pull request", **hit}

    monkeypatch.setattr(grounding, "read_github_ref", _read)

    def _passes(lines: list[str]) -> list[str]:
        agent.task_queue = TaskQueue(
            tasks=[Task(id=f"t{i}", description=d, status="pending") for i, d in enumerate(lines)]
        )
        for _ in range(3):
            fabric._strike_settled_refs(agent)
            fabric._ref_reader.join(10)
        return [t.status for t in agent.task_queue.tasks]

    # Somebody else opened both #472s. Her plan is at work in one repository: it is that one.
    assert _passes(["Approve PR #472 for sign-off", f"{site}#999 waits on your review"]) == [
        "skipped",
        "pending",
    ]
    # Nothing in her plan says where: it cannot be placed, and it stands.
    assert _passes(["Approve PR #301 for sign-off"]) == ["pending"]


def test_references_are_read_once_an_hour(tmp_path, monkeypatch) -> None:
    fabric, agent, reads = _rig(tmp_path, monkeypatch)
    agent.task_queue = TaskQueue(tasks=[Task(id="a", description="Land PR #48")])
    fabric._strike_phantom_refs(agent)
    n = len(reads)
    agent.task_queue = TaskQueue(tasks=[Task(id="b", description="Merge PR #48 today")])
    fabric._strike_phantom_refs(agent)
    assert len(reads) == n  # cached: no second read for the same reference


def test_no_token_means_no_verdict(tmp_path, monkeypatch) -> None:
    fabric, agent, _ = _rig(tmp_path, monkeypatch)
    (agent.directory / "credentials.json").unlink()
    agent.task_queue = TaskQueue(tasks=[Task(id="a", description="Land PR #48")])
    assert fabric._strike_phantom_refs(agent) == 0
    assert agent.task_queue.tasks[0].status == "pending"


def test_a_bare_number_that_is_hers_in_another_repo_is_not_struck(tmp_path, monkeypatch) -> None:
    """#301 exists in innovology.io as someone else's AND in cortiva as hers:
    the bare number means hers — keep the task."""
    fabric, agent, _ = _rig(tmp_path, monkeypatch)
    orig = grounding.read_github_ref

    def _read(ref, token, timeout=8.0):
        if (
            f"{ref['owner']}/{ref['repo']}" == "Innovology/innovology.io"
            and str(ref["number"]) == "301"
        ):
            return {
                **ref,
                "status": "read",
                "kind": "pull request",
                "author": "someone-else",
                "title": "x",
            }
        return orig(ref, token, timeout)

    monkeypatch.setattr(grounding, "read_github_ref", _read)
    agent.task_queue = TaskQueue(tasks=[Task(id="a", description="Land PR #301")])
    assert fabric._strike_phantom_refs(agent) == 0


# ---------------------------------------------------------------------------
# Standing orders strike at plan time; a build_station plan line is the verb
# ---------------------------------------------------------------------------


def _order(text: str, scope_type: str, value: str) -> dict:
    return {
        "order_id": "o1",
        "text": text,
        "kind": "prohibition",
        "scope": {"type": scope_type, "value": value},
        "issued_by": {"name": "Alex Browne", "role": "founder"},
        "issued_at": "2026-11-06T18:40:00+00:00",
        "status": "active",
    }


def test_topic_scope_matches_the_class_of_work_not_a_product() -> None:
    from cortiva.core import standing_orders as so

    orders = [
        _order(
            "Stop building red tape — no process artefacts about how we work.",
            "topic",
            "pr template|prompt block|playbook|protocol|decision record|decision-log|governance|dependency matrix|adoption dashboard",
        )
    ]
    assert (
        so.matching_order(orders, "Roll out PR template + agent prompt block to repos") is not None
    )
    assert (
        so.matching_order(orders, "Publish hardened incident post-mortem agent playbook")
        is not None
    )
    assert so.matching_order(orders, "Hand off decision-log PR scope to Willow") is not None
    assert so.matching_order(orders, "Fix the lead form 500 on innovology.io") is None
    assert "any work that is pr template, prompt block" in so.context_block(orders)


def test_a_plan_item_covered_by_a_standing_order_is_struck(tmp_path, monkeypatch) -> None:
    import json

    fabric = Fabric(
        agents_dir=tmp_path / "agents", memory=InMemoryAdapter(), consciousness=_Model()
    )
    agent = fabric.register_agent("cto")
    (fabric.agents_dir / ".standing_orders.json").write_text(
        json.dumps(
            [_order("Stop building red tape.", "topic", "pr template|playbook|decision record")]
        )
    )
    agent.task_queue = TaskQueue(
        tasks=[
            Task(id="a", description="Roll out PR template + agent prompt block via GitHub API"),
            Task(id="b", description="Fix the lead form 500 on innovology.io"),
        ]
    )
    assert fabric._strike_under_standing_orders(agent) == 1
    by_id = {t.id: t for t in agent.task_queue.tasks}
    assert (
        by_id["a"].status == "skipped"
        and "standing order from Alex Browne" in by_id["a"].description
    )
    assert "Stop building red tape" in by_id["a"].description
    assert by_id["b"].status == "pending"


def test_a_build_station_plan_line_is_the_verb(tmp_path) -> None:
    fabric = Fabric(
        agents_dir=tmp_path / "agents", memory=InMemoryAdapter(), consciousness=_Model()
    )
    agent = fabric.register_agent("yuki")
    agent.task_queue = TaskQueue(
        tasks=[
            Task(
                id="a",
                description="build_station: github_feedback_sweep — codify the PR review/CI-verify/merge/close loop into a repeatable station",
            ),
            Task(id="b", description="Triage 11 open GitHub feedback threads"),
        ]
    )
    assert fabric._scaffold_stations_from_plan(agent) == 1
    d = agent.directory / "factory" / "github-feedback-sweep"
    assert (d / "STATION.md").is_file() and "codify the PR review" in (d / "STATION.md").read_text()
    by_id = {t.id: t for t in agent.task_queue.tasks}
    assert by_id["a"].status == "done" and "scaffolded" in by_id["a"].outcome
    assert any("station 'github-feedback-sweep'" in t.description for t in agent.task_queue.tasks)
    assert fabric._scaffold_stations_from_plan(agent) == 0  # idempotent
    # The same line re-emitted on a later pass is marked done, not left pending.
    agent.task_queue.tasks.append(
        Task(
            id="c",
            description="build_station: github_feedback_sweep — codify the loop again",
            status="in_progress",  # mid-session when a restart hit
        )
    )
    assert fabric._scaffold_stations_from_plan(agent) == 0
    c = next(x for x in agent.task_queue.tasks if x.id == "c")
    assert c.status == "done" and "already on the floor" in c.outcome


def test_a_single_word_station_name_is_not_a_match_phrase(tmp_path) -> None:
    """'build_station: Founder Steer: Live CI Dashboard — automate delegation
    tracking' (Maren, 20:42) named the station 'founder'; that word must not
    become a match phrase or every founder task routes through it once ready."""
    import yaml

    fabric = Fabric(
        agents_dir=tmp_path / "agents", memory=InMemoryAdapter(), consciousness=_Model()
    )
    agent = fabric.register_agent("ceo")
    agent.task_queue = TaskQueue(
        tasks=[
            Task(
                id="a",
                description="build_station: Founder Steer: Live CI Dashboard — Automate delegation, tracking, and outcome reporting",
            )
        ]
    )
    assert fabric._scaffold_stations_from_plan(agent) == 1
    m = yaml.safe_load((agent.directory / "factory" / "founder" / "station.yaml").read_text())
    assert "founder" not in m["matches"]
    assert m["matches"] and all(len(x.split()) >= 2 for x in m["matches"])


def test_lines_that_are_not_tasks_are_struck(tmp_path) -> None:
    """A directory card echoed from context, a placeholder, a stub — none of
    these should buy an ask or a session."""
    fabric = Fabric(
        agents_dir=tmp_path / "agents", memory=InMemoryAdapter(), consciousness=_Model()
    )
    agent = fabric.register_agent("amara")
    agent.task_queue = TaskQueue(
        tasks=[
            Task(id="a", description="**ar-scheduler**  (AR Scheduler)"),
            Task(id="b", description="**ceo**  (Chief Executive Officer)"),
            Task(
                id="c", description="[Manager Delegation] None currently assigned by Samantha (CTO)"
            ),
            Task(id="d", description="Review"),
            Task(
                id="e",
                description="Fix the lead form 500 on innovology.io and verify the pipeline screen",
            ),
            Task(id="f", description="**[HIGH]** Land PR #301 after review"),
            Task(id="g", description="<their ask>"),
        ]
    )
    assert fabric._strike_non_tasks(agent) == 4
    assert "blank from the instructions" in agent.task_queue.tasks[-1].description
    by = {t.id: t for t in agent.task_queue.tasks}
    assert by["a"].status == by["b"].status == by["c"].status == "skipped"
    assert "directory entry" in by["a"].description and "placeholder" in by["c"].description
    assert by["d"].status == "pending"  # short, but a task
    assert by["e"].status == "pending" and by["f"].status == "pending"


def test_a_struck_line_the_model_echoes_back_stays_struck(tmp_path, monkeypatch) -> None:
    """amara's plan, 2026-11-06 23:25→23:56: a directory card for Jessica was
    struck under the MarketMesh order, echoed back by the model's replan as
    '- [ ] … *(struck: …)* *(skipped)*', parsed as pending, struck again and
    logged again — six markers by midnight. A marked line is settled."""
    import json

    from cortiva.core.agent import _parse_plan, _task_key

    fabric = Fabric(
        agents_dir=tmp_path / "agents", memory=InMemoryAdapter(), consciousness=_Model()
    )
    agent = fabric.register_agent("amara")
    (fabric.agents_dir / ".standing_orders.json").write_text(
        json.dumps([_order("All work on MarketMesh is halted.", "topic", "marketmesh")])
    )
    agent.task_queue = TaskQueue(
        tasks=[Task(id="a", description="**jessica**  (Product Owner — MarketMesh)")]
    )
    assert fabric._strike_under_standing_orders(agent) == 1
    fabric._write_plan(agent)
    rendered = agent.read_identity("plan")
    assert rendered.count("*(struck:") == 1 and "*(skipped)*" in rendered
    # The model echoes the rendered plan back verbatim.
    agent.update_plan(rendered)
    (t,) = agent.task_queue.tasks
    assert t.status == "skipped"
    assert t.description.count("*(struck:") == 1 and "*(skipped)*" not in t.description
    # Every strike helper leaves it alone and counts nothing.
    assert fabric._strike_under_standing_orders(agent) == 0
    assert fabric._strike_non_tasks(agent) == 0
    assert t.description.count("*(struck:") == 1
    fabric._write_plan(agent)
    assert agent.read_identity("plan").count("*(struck:") == 1
    # A task's identity ignores the markers.
    assert _task_key("Fix the form *(struck: x)* *(skipped)*") == _task_key("Fix the form")
    # The bare parser, which update_plan uses, reads a marked line as skipped.
    q = _parse_plan("- [ ] Ship it *(skipped)*\n- [ ] Do it\n")
    assert [x.status for x in q.tasks] == ["skipped", "pending"]
    assert q.tasks[0].description == "Ship it"


def test_a_reply_prefix_or_tag_is_not_a_station_name(tmp_path) -> None:
    """ceo, 2026-11-07 10:00: 'build_station: Re: [Blocked] CI Gate Routing — …'
    became a station called 're'. A prefix or tag yields to a slug of the
    purpose's content words."""
    import yaml

    fabric = Fabric(
        agents_dir=tmp_path / "agents", memory=InMemoryAdapter(), consciousness=_Model()
    )
    agent = fabric.register_agent("ceo")
    agent.task_queue = TaskQueue(
        tasks=[
            Task(
                id="a",
                description="build_station: Re: [Blocked] CI Gate Routing — Automate checking live CI status for innovology.io, route green/red, and report to founder.",
            ),
        ]
    )
    assert fabric._scaffold_stations_from_plan(agent) == 1
    floor = agent.directory / "factory"
    assert not (floor / "re").exists()
    d = floor / "ci-gate-routing"
    assert d.is_dir()
    manifest = yaml.safe_load((d / "station.yaml").read_text())
    assert manifest["name"] == "ci-gate-routing"
    assert "ci gate routing" in manifest["matches"]
    assert (
        manifest["purpose"].startswith("Blocked] CI Gate Routing")
        or "CI Gate Routing" in manifest["purpose"]
    )
