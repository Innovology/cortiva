"""The way to a mission's end: laid out by its lead, checked by the team,
steered from what was found."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from cortiva.core import stages as st
from cortiva.core.resource_guard import ResourceGuard

MISSION = {
    "mission_id": "m-1",
    "title": "Books closed each month",
    "intent": "The owner can rely on the month's accounts by the fifth working day.",
    "why": "The owner decides what to spend from them.",
    "team": ["lead", "ana", "ben"],
}
T0 = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


def _record() -> dict:
    return st.lay_out(
        MISSION,
        "lead",
        "The owner reads accounts she can rely on",
        [
            ("Documents reach the business", False, "count", "NOT KNOWN", ["all arrive"], []),
            (
                "Each is entered and coded",
                True,
                "share coded right",
                "NOT KNOWN",
                ["codes match the chart", "nothing entered twice"],
                ["write the coding rules down for the three commonest suppliers"],
            ),
            ("The bank agrees with the ledger", True, "unmatched", "14 lines", ["rec"], []),
        ],
        now=T0,
    )


def test_the_lead_is_asked_to_walk_backwards_from_the_end() -> None:
    prompt = st.stages_prompt(MISSION, "We keep books for six shops.")
    assert "Start at the end and walk backwards" in prompt
    assert "not a task for your team" in prompt
    assert "We keep books for six shops." in prompt

    end, stages = st.parse_stages(
        "END: The owner reads accounts she can rely on\n"
        "STAGE: 1. Documents reach the business\n"
        "**STAGE:** Each is entered and coded\n"
        "- STAGE: The bank agrees with the ledger\n"
        "STAGE: The bank agrees with the ledger\n"
        "STAGE: The month is reviewed and closed\n"
    )
    assert end == "The owner reads accounts she can rely on"
    assert stages == [
        "Documents reach the business",
        "Each is entered and coded",
        "The bank agrees with the ledger",
        "The month is reviewed and closed",
    ]
    # Two stages is not a way anywhere.
    assert st.parse_stages("END: x\nSTAGE: only this one\nSTAGE: and this one")[1] == []


def test_each_stage_is_thought_about_alone_and_what_is_not_known_is_said() -> None:
    prompt = st.stage_prompt(MISSION, ["a stage one", "a stage two", "a stage three"], 2)
    assert "The stage to think about now is stage 2: a stage two" in prompt
    assert "write NOT KNOWN and do not guess" in prompt
    assert "It builds nothing new and enters nothing" in prompt

    assert "OWN: <something your team could do itself" in prompt
    ours, read, known, checks, own = st.parse_stage(
        "OURS: YES, the ledger is ours\n"
        "READ: share of entries coded to the right account, from the ledger\n"
        "KNOWN: NOT KNOWN\n"
        "CHECK: codes match the chart of accounts\n"
        "CHECK: nothing is entered twice\n"
        "CHECK: nothing is entered twice\n"
        "OWN: write the coding rules down for the three commonest suppliers\n"
        "OWN: NONE\n"
    )
    assert ours is True and known == "NOT KNOWN"
    assert read.startswith("share of entries coded")
    assert checks == ["codes match the chart of accounts", "nothing is entered twice"]
    # What the team can do itself, waiting on nobody, is asked for with the checks.
    assert own == ["write the coding rules down for the three commonest suppliers"]


def test_checks_are_given_to_members_and_each_becomes_work() -> None:
    record = _record()
    team = [("lead", "Lena", "Lead"), ("ana", "Ana", "Bookkeeper"), ("ben", "Ben", "Clerk")]
    prompt = st.give_prompt(MISSION, record["stages"][1], team, {"lead": 0, "ana": 0, "ben": 1})
    assert "Stage 2: Each is entered and coded" in prompt
    assert "2. nothing entered twice" in prompt
    assert "Checks already given at the stages before this one: lead 0, ana 0, ben 1." in prompt
    assert "nobody stands idle while another holds a pile" in prompt

    given = st.parse_give("GIVE: 1 | ben\nGIVE: 2.2 | Ana (Bookkeeper)\nGIVE: check 3 | ana\n")
    assert given == [(1, "ben"), (2, "Ana"), (3, "ana")]
    assert st.give(record, 2, 1, "ana") and not st.give(record, 9, 1, "ana")

    task = st.check_text(record, 2, 1, "Lena")
    assert task.startswith("Check what is already there 2.1: codes match the chart.")
    assert "stage 2 (Each is entered and coded)" in task and "Lena asks this of you" in task
    # Two checks at one stage are two pieces of work from their first words.
    assert task[:60] != st.check_text(record, 2, 2, "Lena")[:60]
    assert "cortiva stage found --mission m-1 --stage 2 --check 1" in task
    assert "Change nothing and enter nothing" in task
    # What is named to put right is the member's own work, to be done now.
    assert "what you will now put right yourself" in task
    assert "not what someone else must do, and not what can only be done once they have" in task


def test_what_a_member_found_is_recorded_and_faults_become_their_work(tmp_path: Path) -> None:
    record = _record()
    st.give(record, 2, 1, "ana")
    st.save(tmp_path, {"m-1": record})

    ok, said, fixes = st.record_found(
        tmp_path,
        "m-1",
        2,
        1,
        "ana",
        order="not-in-order",
        found="41 of 300 entries in November sit in Sundry; 12 supplier names differ by spelling",
        fix="recode the 41 Sundry entries; merge the 12 duplicate suppliers.",
        now=T0 + timedelta(hours=1),
    )
    assert ok and said == "not in order"
    assert fixes == ["recode the 41 Sundry entries", "merge the 12 duplicate suppliers"]

    kept = st.of(tmp_path, "m-1")
    assert kept is not None
    shown = st.page(kept, for_member="ana")
    assert "ana looked" in shown and "NOT IN ORDER" in shown
    assert "41 of 300 entries" in shown and "← yours" in shown
    assert "lead believed, before anyone looked: 14 lines" in shown
    assert st.counts(kept) == (4, 1, 1)
    assert st.fix_text(kept, 2, 1, fixes[1]).startswith(
        "Put in order 2.1: merge the 12 duplicate suppliers."
    )
    # The harm is shown before anything is changed, and what works is not taken away.
    mend = st.fix_text(kept, 2, 1, fixes[1])
    assert "Before you change anything, show the fault doing harm" in mend
    assert "If nobody is, record that and change nothing" in mend
    assert mend.index("show the fault doing harm") < mend.index("put it right on the real thing")

    # What was seen has to be said; a verdict alone is not a finding.
    assert not st.record_found(tmp_path, "m-1", 2, 1, "ana", order="in-order", found="fine")[0]
    assert not st.record_found(tmp_path, "m-1", 2, 9, "ana", order="in-order", found="x" * 40)[0]
    assert not st.record_found(tmp_path, "m-1", 2, 1, "ana", order="great", found="x" * 40)[0]

    # Looked at again after it was put right: in order, and nothing left to fix.
    ok, said, fixes = st.record_found(
        tmp_path,
        "m-1",
        2,
        1,
        "ana",
        order="in order",
        found="0 entries in Sundry for November; every supplier appears once",
        fix="left over",
    )
    assert ok and said == "in order" and fixes == []


def test_the_lead_looks_again_when_something_new_was_found_or_a_day_has_passed() -> None:
    record = _record()
    assert not st.review_due(record, now=T0 + timedelta(hours=5))
    assert st.review_due(record, now=T0 + timedelta(hours=25))

    record["found_at"] = (T0 + timedelta(hours=1)).isoformat()
    assert not st.review_due(record, now=T0 + timedelta(hours=1, minutes=30))
    assert st.review_due(record, now=T0 + timedelta(hours=3))

    record["reviewed_at"] = (T0 + timedelta(hours=3)).isoformat()
    assert not st.review_due(record, now=T0 + timedelta(hours=8))


def test_the_lead_steers_from_what_was_found(tmp_path: Path) -> None:
    record = _record()
    st.save(tmp_path, {"m-1": record})
    st.record_found(
        tmp_path, "m-1", 3, 1, "ben", order="not-in-order", found="14 bank lines unmatched " * 2
    )
    kept = st.of(tmp_path, "m-1")
    assert kept is not None
    team = [("lead", "Lena", "Lead"), ("ana", "Ana", "Bookkeeper"), ("ben", "Ben", "Clerk")]
    prompt = st.review_prompt(MISSION, kept, team, {"ana": ["Chased a supplier for invoices"]})
    assert "14 bank lines unmatched" in prompt
    assert '- ana: "Chased a supplier for invoices"' in prompt and "- ben: nothing" in prompt
    assert "counts for nothing against what someone found" in prompt

    assert "Whatever waits on someone outside the team is paired" in prompt
    assert "a team with nothing to do but wait has not looked hard enough" in prompt
    review = st.parse_review(
        "READY: NO\n"
        "FOCUS: stage 3\n"
        "WHY: 14 bank lines are unmatched, so nothing entered before it can be relied on.\n"
        "TELL: ana | Stop chasing invoices and match the 14 bank lines with Ben first.\n"
        "CHECK: ben | 2 | every bank line has a ledger entry on the same date\n"
        "WAITS: the bank | a statement for the closed savings account\n"
        "OWN: 3 | match the 14 lines from the transactions the ledger already holds\n"
        "SAY: The books cannot be relied on yet: 14 bank lines are unmatched. We are on it.\n"
    )
    assert review["waits"] == [("the bank", "a statement for the closed savings account")]
    assert review["own"] == [
        (3, "match the 14 lines from the transactions the ledger already holds")
    ]
    assert review["ready"] is False and review["focus"] == 3
    assert review["tell"] == [
        ("ana", "Stop chasing invoices and match the 14 bank lines with Ben first.")
    ]
    assert review["check"] == [("ben", 2, "every bank line has a ledger entry on the same date")]

    after = st.record_review(tmp_path, "m-1", review, now=T0 + timedelta(hours=4))
    assert after is not None and after["focus"] == 3 and after["ready"] is False
    shown = st.context_block(after, "lead")
    assert "The work goes first to stage 3, The bank agrees with the ledger." in shown
    # What waits on someone outside is on the page beside what does not.
    assert "- the bank: a statement for the closed savings account" in shown
    assert "The team could itself, waiting on nobody: match the 14 lines" in shown
    assert "Say nothing to anyone about this mission that goes beyond" in shown
    assert "Say nothing to anyone" not in st.context_block(after, "ana")

    told = st.steer_text(after, "Lena", review["tell"][0][1])
    assert told.startswith("Steering from Lena: Stop chasing invoices and match the 14 bank")

    added = st.add_check(after, 2, review["check"][0][2], "ben")
    assert added is not None and added["k"] == 3 and added["who"] == "ben"


def test_ideas_for_bringing_more_in_wait_until_what_is_there_is_in_order(tmp_path: Path) -> None:
    assert st.keep_for_later(tmp_path, "m-1", "Advertise for new clients") is False
    st.save(tmp_path, {"m-1": _record()})
    assert st.keep_for_later(tmp_path, "m-1", "Advertise for new clients") is True
    kept = st.of(tmp_path, "m-1")
    assert kept is not None and "Advertise for new clients" in st.page(kept)

    st.record_review(tmp_path, "m-1", {"ready": True, "focus": 1})
    assert st.keep_for_later(tmp_path, "m-1", "Sponsor the trade fair") is False


# ----------------------------------------------------------------------
# In the fabric: asked of the lead, given to the team, steered from findings
# ----------------------------------------------------------------------


def _fabric(tmp_path: Path, monkeypatch, answers: dict[str, str]):
    from types import SimpleNamespace

    from cortiva.core import missions as ms
    from cortiva.core.agent import TaskQueue
    from cortiva.core.fabric import Fabric

    fab = Fabric.__new__(Fabric)
    fab.agents_dir = tmp_path
    fab.resource_guard = ResourceGuard(tmp_path)
    fab.agents = {
        n: SimpleNamespace(id=n, directory=tmp_path / n, task_queue=TaskQueue(tasks=[]))
        for n in ("lead", "ana", "ben")
    }
    mission = {**MISSION, "owner": "lead", "end_state": []}
    monkeypatch.setattr(ms, "load", lambda agents_dir: [mission])
    fab._load_directory_cards = lambda: [
        {"id": "lead", "first": "Lena", "role": "Lead"},
        {"id": "ana", "first": "Ana", "role": "Bookkeeper"},
        {"id": "ben", "first": "Ben", "role": "Clerk"},
    ]
    asked: list[str] = []

    async def ponder(agent, prompt: str, system: str, *, quick: bool = False) -> str:
        asked.append(prompt)
        for needle, answer in answers.items():
            if needle in prompt:
                return answer
        return ""

    fab._ponder_as = ponder
    return fab, mission, asked


LAID = {
    "walk backwards": (
        "END: The owner reads accounts she can rely on\n"
        "STAGE: Documents reach the business\n"
        "STAGE: Each is entered and coded\n"
        "STAGE: The bank agrees with the ledger\n"
    ),
    "is stage 1:": "OURS: NO\nREAD: count received\nKNOWN: NOT KNOWN\nCHECK: every supplier sends one\n",
    "is stage 2:": (
        "OURS: YES\nREAD: share coded right\nKNOWN: NOT KNOWN\n"
        "CHECK: codes match the chart of accounts\nCHECK: nothing is entered twice\n"
        "CHECK: every entry has its document\n"
    ),
    "is stage 3:": "OURS: YES\nREAD: unmatched lines\nKNOWN: 14 lines\nCHECK: every bank line matched\n",
    "Stage 1: Documents reach": "",
    "Stage 2: Each is entered": "GIVE: 1 | Ana\nGIVE: 2 | ana\nGIVE: 3 | Ana (Bookkeeper)\n",
    "Stage 3: The bank agrees": "GIVE: 1 | Ben\n",
}


def _tasks(fab, who: str) -> list[str]:
    return [t.description for t in fab.agents[who].task_queue.tasks]


def test_the_lead_lays_out_the_way_and_the_team_is_given_its_checks(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    fab, mission, asked = _fabric(tmp_path, monkeypatch, LAID)
    assert fab._mission_lead(mission) is fab.agents["lead"]

    asyncio.run(fab._lay_out_stages(fab.agents["lead"], mission))

    # One question for the stages, then for each stage: what it is, and who checks it.
    assert len(asked) == 7
    record = st.of(tmp_path, "m-1")
    assert record is not None and [s["name"] for s in record["stages"]] == [
        "Documents reach the business",
        "Each is entered and coded",
        "The bank agrees with the ledger",
    ]
    whose = {(s["n"], c["k"]): c["who"] for s in record["stages"] for c in s["checks"]}
    # The one the lead gave to nobody went to whoever held fewest, not back to the lead.
    assert whose == {(1, 1): "ben", (2, 1): "ana", (2, 2): "ana", (2, 3): "ana", (3, 1): "ben"}
    # A couple at a time; the lead, who steers, holds none.
    assert len(_tasks(fab, "ana")) == 2 and len(_tasks(fab, "ben")) == 2
    assert _tasks(fab, "lead") == []
    assert all(t.startswith(st.CHECK_MARK) for t in _tasks(fab, "ana") + _tasks(fab, "ben"))
    assert "Lena asks this of you" in _tasks(fab, "ben")[0]
    # Every member sees the way, with what is theirs marked.
    assert "← yours" in fab._stages_context(fab.agents["ben"])
    # Asked again, nothing is given twice.
    assert fab._place_checks(mission, record) == 0


def test_a_finding_is_recorded_its_faults_become_work_and_the_next_check_follows(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    fab, mission, _ = _fabric(tmp_path, monkeypatch, LAID)
    asyncio.run(fab._lay_out_stages(fab.agents["lead"], mission))
    fab._chat_whoami = lambda token: ("ana", "s")
    first = fab.agents["ana"].task_queue.tasks[0]
    assert first.description.startswith("Check what is already there 2.1:")
    first.status = "done"

    said = asyncio.run(
        fab._ipc_stage_found(
            token="t",
            stage=2,
            check=1,
            order="not-in-order",
            found="41 of 300 November entries sit in Sundry; 12 suppliers appear twice",
            fix="recode the 41 Sundry entries; merge the 12 duplicate suppliers",
        )
    )

    assert said["ok"] and "2 fault(s) you named are now your work" in said["text"]
    mine = [t.description for t in fab.agents["ana"].task_queue.tasks if t.status == "pending"]
    # Looking comes before mending: the checks still to make, a further one
    # handed on, then the faults, the costliest first.
    assert [m[:32] for m in mine] == [
        "Check what is already there 2.2:",
        "Check what is already there 2.3:",
        "Put in order 2.1: recode the 41 ",
        "Put in order 2.1: merge the 12 d",
    ]
    kept = st.of(tmp_path, "m-1")
    assert kept is not None and st.counts(kept) == (5, 1, 1)

    # A check already recorded is not made again, whatever the queue still holds;
    # one not yet made, or asked for again by the lead, is.
    made, not_made = first, fab.agents["ana"].task_queue.tasks[1]
    assert fab._check_already_recorded(fab.agents["ana"], made) is True
    assert fab._check_already_recorded(fab.agents["ana"], not_made) is False
    records = st.load(tmp_path)
    st.add_check(records["m-1"], 2, "codes match the chart of accounts", "ana")
    st.save(tmp_path, records)
    assert fab._check_already_recorded(fab.agents["ana"], made) is False

    bad = asyncio.run(
        fab._ipc_stage_found(token="t", stage=2, check=1, order="in-order", found="ok")
    )
    assert not bad["ok"] and "say what you saw" in bad["error"]


def test_the_lead_turns_members_to_what_comes_first(tmp_path: Path, monkeypatch) -> None:
    import asyncio

    answers = {
        **LAID,
        "You steer.": (
            "READY: NO\nFOCUS: 3\nWHY: 14 bank lines are unmatched.\n"
            "TELL: Ana | Leave the coding and match the 14 bank lines with Ben first.\n"
            "TELL: Lena | Keep steering.\n"
            "CHECK: Ben | 3 | the opening balance agrees with last month's close\n"
            "SAY: 14 bank lines are unmatched, so November cannot be relied on yet.\n"
        ),
    }
    fab, mission, asked = _fabric(tmp_path, monkeypatch, answers)
    lead = fab.agents["lead"]
    asyncio.run(fab._lay_out_stages(lead, mission))

    asyncio.run(fab._steer_stages(lead, mission))

    steering = next(q for q in asked if "You steer." in q)
    assert "What each member finished since you last looked" in steering
    # Each member told to do something is asked whether it can be done.
    assert any("Lena asks you to do this next: Leave the coding" in q for q in asked)
    assert _tasks(fab, "ana")[0].startswith(
        "Steering from Lena: Leave the coding and match the 14 bank lines with Ben first."
    )
    # The lead is not set work by their own steer.
    assert _tasks(fab, "lead") == []
    record = st.of(tmp_path, "m-1")
    assert record is not None and record["focus"] == 3 and record["ready"] is False
    added = st.check_of(record, 3, 2)
    assert added is not None and added["who"] == "ben"
    assert "14 bank lines are unmatched" in fab._stages_context(lead)
    # Having looked, the lead is not asked again until something new is found.
    assert not st.review_due(record)


def test_a_team_standing_still_is_steered_by_its_lead_not_asked_for_ideas(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    from cortiva.core import missions as ms

    fab, mission, _ = _fabric(tmp_path, monkeypatch, LAID)
    row = {
        "mission_id": "m-1",
        "condition": "closed",
        "who": ["ana", "ben"],
        "title": "Books",
        "describe": "closed",
        "not_met_for": "3 days",
        "still_for": "14 hours",
        "still_hours": 14,
        "observed": "not closed",
    }
    monkeypatch.setattr(ms, "standing_still", lambda agents_dir: [row])
    asked_for_ideas: list[dict] = []

    async def ideas(r) -> None:
        asked_for_ideas.append(r)

    fab._ask_team_about = ideas
    looked: list[str] = []
    fab._ask_to_look = lambda m, who, missing=(): looked.append("look")

    # No way laid out yet: the old asking stands.
    asyncio.run(fab._ask_where_still())
    assert looked == ["look"]

    asyncio.run(fab._lay_out_stages(fab.agents["lead"], mission))
    fab._stages_at = 123.0
    asyncio.run(fab._ask_where_still())
    assert asked_for_ideas == [] and looked == ["look"]
    # The lead's next look is brought forward.
    assert fab._stages_at == 0.0

    # And a bolder idea for bringing more in waits on the page.
    assert fab._kept_for_later(fab.agents["ana"], "Advertise in the trade paper") is True
    assert "Advertise in the trade paper" in fab._stages_context(fab.agents["ben"])


def test_the_lead_steers_with_what_the_team_holds_in_front_of_them() -> None:
    record = _record()
    team = [("lead", "Lena", "Lead"), ("ana", "Ana", "Bookkeeper")]
    holds = "- ana: BANK_READ_TOKEN\n- lead: nothing\nWhat we cannot use today: the tax portal"
    prompt = st.review_prompt(MISSION, record, team, {}, holds=holds)
    assert "What your team holds today, and what it does not:\n- ana: BANK_READ_TOKEN" in prompt
    assert "What this does not say your team holds, it does not hold." in prompt
    # A thing only someone else can do is waited on and asked for, not promised or faked.
    assert "goes under WAITS, with who holds it" in prompt
    assert "enter, submit or sign in place of the people the mission depends on" in prompt
    assert "The faults found come before anything new" in prompt
    # Nobody can tell a stage is better who has not counted what reaches it.
    assert "A stage whose reading nobody has yet taken gets a CHECK that takes it" in prompt
    asked = st.stage_prompt(MISSION, ["Documents reach the business", "Each is entered"], 1)
    assert "The first CHECK of a stage takes the reading named under READ" in asked


def test_the_member_told_says_whether_it_can_be_done_with_what_the_team_holds(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    prompt = st.can_prompt("Set the mail key on the host.", "Lena", "- ben: GH_TOKEN")
    assert "Walk through what you are asked as if you were doing it this hour" in prompt
    assert st.parse_can("USES: host login\nHELD: NO\nMISSING: host login\nHOLDER: the owner\n") == (
        False,
        "host login",
        "the owner",
        "",
    )
    assert st.parse_can("HELD: YES\nMISSING: none\n")[0] is True

    answers = {
        **LAID,
        "You steer.": (
            "READY: NO\nFOCUS: 3\nWHY: the bank feed is off.\n"
            "TELL: Ben | Turn the bank feed back on in the bank's portal.\n"
            "TELL: Ana | Match the 14 lines from the ledger.\n"
            "WAITS: Lena | the portal login\n"
            "WAITS: the bank | a new feed token\n"
        ),
        "asks you to do this next: Turn the bank feed": (
            "USES: the bank's portal login\nHELD: NO\nMISSING: the bank's portal login\n"
            "HOLDER: the owner\nINSTEAD: Export last month's lines by hand from the statement PDF\n"
        ),
        "asks you to do this next: Match the 14": "USES: the ledger\nHELD: YES\n",
        "You named yourself as the one your team waits on for this: the portal login": (
            "USES: the portal login\nHELD: NO\nMISSING: the portal login\nHOLDER: the bank\n"
        ),
    }
    fab, mission, asked = _fabric(tmp_path, monkeypatch, answers)
    fab._what_is_held = lambda agent: "- ana: LEDGER_TOKEN\n- ben: nothing"
    lead = fab.agents["lead"]
    asyncio.run(fab._lay_out_stages(lead, mission))
    asyncio.run(fab._steer_stages(lead, mission))

    # What cannot be done is not handed over as work; what can be done instead is.
    ben = _tasks(fab, "ben")[0]
    assert ben.startswith("Steering from Lena: Export last month's lines by hand")
    assert "That takes what the team does not hold: the bank's portal login" in ben
    assert _tasks(fab, "ana")[0].startswith("Steering from Lena: Match the 14 lines")
    # It is waited on, from whoever holds it. A member of the team is not someone
    # outside it: the lead, who named herself, is asked whether she holds it, and
    # what she does not hold is waited on from whoever does.
    record = st.of(tmp_path, "m-1")
    assert record is not None
    assert [(w["who"], w["what"], w.get("by", "")) for w in record["waits"]] == [
        ("the bank", "a new feed token", ""),
        ("the owner", "the bank's portal login", "ben"),
        ("the bank", "the portal login", "lead"),
    ]
    assert _tasks(fab, "lead") == []
    # The lead's next steer does not wipe what a member said the team waits on.
    kept = st.record_review(tmp_path, "m-1", st.parse_review("READY: NO\nFOCUS: 3\n"))
    assert kept is not None and [w["who"] for w in kept["waits"]] == ["the owner", "the bank"]


def test_a_fault_found_again_is_not_made_into_work_again(tmp_path: Path, monkeypatch) -> None:
    import asyncio

    fab, mission, _ = _fabric(tmp_path, monkeypatch, LAID)
    asyncio.run(fab._lay_out_stages(fab.agents["lead"], mission))
    fab._chat_whoami = lambda token: ("ben", "s")
    found = "14 of 60 bank lines for November have no ledger entry against them"

    first = asyncio.run(
        fab._ipc_stage_found(
            token="t", stage=3, check=1, order="not-in-order", found=found, fix="match the 14"
        )
    )
    assert "1 fault(s) you named are now your work" in first["text"]
    held = len(_tasks(fab, "ben"))

    again = asyncio.run(
        fab._ipc_stage_found(
            token="t",
            stage=3,
            check=1,
            order="not-in-order",
            found=found + "; asked Ana to approve",
            fix="asked Ana to approve; waiting",
        )
    )
    assert again["ok"] and "still not in order" in again["text"]
    assert len(_tasks(fab, "ben")) == held

    # Put right and looked at again, it is recorded as in order.
    done = asyncio.run(
        fab._ipc_stage_found(
            token="t",
            stage=3,
            check=1,
            order="in-order",
            found="all 60 November bank lines now have a ledger entry against them",
        )
    )
    assert "is in order" in done["text"]


def test_what_waits_on_a_teammates_yes_becomes_their_next_work(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    from datetime import UTC, datetime, timedelta

    assert st.parse_needs(
        "Ana: approve journal 1182 at https://ledger.example/review/1182; "
        "approve it at https://ledger.example: nobody named; the owner: sign mandate form 77"
    ) == [
        (
            "Ana",
            "approve journal 1182 at https://ledger.example/review/1182; "
            "approve it at https://ledger.example: nobody named",
        ),
        ("the owner", "sign mandate form 77"),
    ]

    fab, mission, _ = _fabric(tmp_path, monkeypatch, LAID)
    asyncio.run(fab._lay_out_stages(fab.agents["lead"], mission))
    fab._chat_whoami = lambda token: ("ben", "s")
    found = "14 of 60 bank lines for November have no ledger entry against them"
    asyncio.run(
        fab._ipc_stage_found(
            token="t", stage=3, check=1, order="not-in-order", found=found, fix="match the 14"
        )
    )
    ana_before, ben_before = _tasks(fab, "ana"), _tasks(fab, "ben")

    # Ben has done his part; it cannot reach the ledger without Ana's yes, and
    # the bank mandate is the owner's to sign.
    said = asyncio.run(
        fab._ipc_stage_found(
            token="t",
            stage=3,
            check=1,
            order="not-in-order",
            found=found + "; journal 1182 drafted to match them",
            needs="the owner or Ana: approve journal 1182 in the review list; "
            "the owner: sign bank mandate form 77; Ben: post it afterwards",
        )
    )

    assert said["ok"] and "Ana now has it as their next work" in said["text"]
    assert "waiting on the owner, for your lead to carry" in said["text"]
    assert said["text"].endswith(
        " Ana now has it as their next work; it is on the page as waiting on the owner, "
        "for your lead to carry; do meanwhile what your team can do itself."
    )
    # It is Ana's work, ahead of what she had; it is not made Ben's again.
    ana = _tasks(fab, "ana")
    assert ana[0].startswith("Waits on your yes 3.1: approve journal 1182 in the review list.")
    assert "Ben has done their part" in ana[0] and ana[1:] == ana_before
    assert _tasks(fab, "ben") == ben_before
    # Everyone sees it; the one whose yes it is sees that it is theirs.
    assert "waiting on a yes from ana" in fab._stages_context(fab.agents["lead"])
    assert "← waits on you" in fab._stages_context(fab.agents["ana"])
    record = st.of(tmp_path, "m-1")
    assert record is not None
    assert [(w["who"], w["what"], w["by"], w["n"], w["k"]) for w in record["waits"]] == [
        ("the owner", "sign bank mandate form 77", "ben", 3, 1)
    ]
    assert "- the owner: sign bank mandate form 77" in st.page(record)

    # Said again in other words while Ana still has it, it is not given twice.
    again = asyncio.run(
        fab._ipc_stage_found(
            token="t",
            stage=3,
            check=1,
            order="not-in-order",
            found=found + "; journal 1182 still waits",
            needs="Ana: please approve journal #1182",
        )
    )
    assert "Ana has already been asked for this" in again["text"]
    assert _tasks(fab, "ana") == ana
    # Some hours on, still waiting, it is put to her again.
    later = datetime.now(UTC) + timedelta(hours=st.ASK_AGAIN_H + 1)
    assert st.note_need(tmp_path, "m-1", 3, 1, "ana", "approve journal 1182", "ben", now=later)

    # In order at last: nothing waits on anyone for it.
    asyncio.run(
        fab._ipc_stage_found(
            token="t",
            stage=3,
            check=1,
            order="in-order",
            found="all 60 November bank lines now have a ledger entry against them",
        )
    )
    record = st.of(tmp_path, "m-1")
    assert record is not None and record["waits"] == []
    assert "waiting on a yes" not in st.page(record)


def test_what_the_team_can_do_itself_is_done_by_whoever_is_named(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    answers = {
        **LAID,
        "You steer.": (
            "READY: NO\nFOCUS: 3\nWHY: the bank feed is off.\n"
            "WAITS: the bank | a new feed token\n"
            "OWN: 3 | Ben | Export November's lines by hand from the statement\n"
            "OWN: 2 | Lena | Write to the owner asking for the signed mandate\n"
            "OWN: 2 | recode the Sundry entries\n"
        ),
    }
    fab, mission, asked = _fabric(tmp_path, monkeypatch, answers)
    lead = fab.agents["lead"]
    asyncio.run(fab._lay_out_stages(lead, mission))
    asyncio.run(fab._steer_stages(lead, mission))

    steering = next(q for q in asked if "You steer." in q)
    assert "OWN: <stage number> | <the member who does it> |" in steering
    assert "yet to say yes to is nearer the end" in steering
    # Named, it is that member's work; the lead's own name makes it the lead's.
    assert _tasks(fab, "ben")[0].startswith(
        "Steering from Lena: Export November's lines by hand from the statement"
    )
    assert _tasks(fab, "lead")[0].startswith(
        "Steering of your own: Write to the owner asking for the signed mandate"
    )
    # All three are on the page; the one with no name on it is nobody's work.
    record = st.of(tmp_path, "m-1")
    assert record is not None
    assert st.stage_of(record, 2)["own"] == [
        "Write to the owner asking for the signed mandate",
        "recode the Sundry entries",
    ]
    assert not any("recode the Sundry" in t for w in ("ana", "ben", "lead") for t in _tasks(fab, w))


def _long_way(tmp_path: Path) -> dict:
    """Three stages open at once, each walked many times by three members."""
    record = _record()
    for n in (1, 2, 3):
        for i in range(14):
            st.add_check(record, n, f"stage {n}: a further look, number {i}", ("ana", "ben")[i % 2])
    record["focus"] = 2
    st.save(tmp_path, {"m-1": record})
    minute = 0
    for n in (1, 2, 3):
        for c in list(st.stage_of(record, n)["checks"]):
            minute += 1
            k = int(c["k"])
            st.record_found(
                tmp_path,
                "m-1",
                n,
                k,
                str(c.get("who") or "ben"),
                order="in-order" if k <= 2 else "not-in-order",
                found=f"finding {n}.{k}: " + "the same thing seen again " * 30,
                now=T0 + timedelta(minutes=minute),
            )
            # Each waits on someone's yes, named the way sessions name people.
            who = ("Ana (Bookkeeper)", "ben-books or ana-books", "the owner")[k % 3]
            st.note_need(tmp_path, "m-1", n, k, who, f"approve change {n}{k:02d}", "lead", now=T0)
    kept = st.of(tmp_path, "m-1")
    assert kept is not None
    return kept


def test_a_members_page_is_held_short_the_whole_way_through(tmp_path: Path) -> None:
    kept = _long_way(tmp_path)
    whole = st.page(kept, full=True)
    theirs = st.page(kept, for_member="ana")
    # Three stages open at once: bounded for each stage, the page was three times as long.
    assert len(whole) > 40_000 and len(theirs) < 9000
    told = [ln for ln in theirs.splitlines() if ln.startswith("   - ")]
    assert len(told) == st.PAGE_MEMBER_CHECKS
    # What is told is theirs: the latest that touched them, wherever on the way it is.
    assert all("ana" in ln or "← yours" in ln for ln in told)
    last_stage = int(kept["stages"][-1]["n"])
    assert sum(1 for ln in told if ln.startswith(f"   - {last_stage}.")) >= 1
    # The rest is named by its number, with where each can be read whole.
    assert "Not in order when last looked at (`cortiva stage list --check <number>`" in theirs
    assert "Waiting on your yes as well" in theirs
    assert "In order: 2." in theirs and "In order, or set aside:" not in theirs
    # The lead, steering, still has the latest of every stage in front of them.
    held = st.page(kept)
    assert held.count("NOT IN ORDER") == 3 * st.PAGE_FAULTS
    assert "Not in order when last looked at, further back" in held


def test_a_yes_waited_for_is_theirs_however_they_are_named(tmp_path: Path) -> None:
    kept = _long_way(tmp_path)
    assert st._waits_on({"who": "Ana (Bookkeeper)"}, "ana")
    assert st._waits_on({"who": "ben-books or ana-books"}, "ana")
    assert st._waits_on({"who": "ceo (Maren) or the owner"}, "ceo")
    assert not st._waits_on({"who": "Anabel in accounts"}, "ana")
    assert not st._waits_on({"who": "the owner"}, "ana") and not st._waits_on({"who": "ana"}, "")
    theirs = st.page(kept, for_member="ana")
    waits = [ln for ln in theirs.splitlines() if "← waits on you" in ln]
    assert waits and all("Ana (Bookkeeper)" in ln or "ana-books" in ln for ln in waits)
    # Nobody is told that what waits on the owner waits on them.
    assert not any("the owner since" in ln for ln in waits)


def test_one_check_is_read_whole_by_its_number(tmp_path: Path, monkeypatch) -> None:
    import asyncio

    kept = _long_way(tmp_path)
    one = st.one(kept, 2, 7)
    assert ("finding 2.7: " + "the same thing seen again " * 30).strip() in one
    assert "finding 2.8:" not in one and "approve change 207" in one
    assert "2. **Each is entered and coded**" in one and "1. **Documents" not in one
    assert len(st.one(kept, 2)) > len(one) and "finding 2.8:" in st.one(kept, 2)
    assert st.one(kept, 2, 99) == "" and st.one(kept, 9) == ""

    fab, _mission, _ = _fabric(tmp_path, monkeypatch, {})
    fab._chat_whoami = lambda token: ("ana", "s")
    said = asyncio.run(fab._ipc_stage_list(token="t", check="2.7"))
    assert said["ok"] and said["text"] == one
    assert "finding 2.8:" in asyncio.run(fab._ipc_stage_list(token="t", check="2"))["text"]
    assert (
        "Nothing on the way is numbered 2.99"
        in (asyncio.run(fab._ipc_stage_list(token="t", check="2.99"))["text"])
    )
    assert (
        "Nothing on the way is numbered seven"
        in (asyncio.run(fab._ipc_stage_list(token="t", check="seven"))["text"])
    )
    # Asked for nothing in particular, a session has its own page as before.
    assert asyncio.run(fab._ipc_stage_list(token="t"))["text"].startswith(
        "## 🧭 The way to the end"
    )


def test_the_lead_steers_from_what_was_put_to_her_not_from_her_last_reason(
    tmp_path: Path,
) -> None:
    """Mini-2, 12 to 15 December 2026: for three days a lead steered, and told
    the mission's setter, that the form took no submissions, against four
    findings and two of her team telling her otherwise."""
    record = _record()
    st.save(tmp_path, {"m-1": record})
    found = (
        "3 Dec 09:10, read from the ledger's own export and from the bank's; nothing entered. "
        + "The keys are still not set. " * 6
        + "With no key the form takes every post: 86 arrived this week and none failed."
    )
    st.record_found(tmp_path, "m-1", 2, 1, "ana", order="not-in-order", found=found, now=T0)
    for k, who in ((1, "lead (Lena) or the owner"), (2, "Lead")):
        st.note_need(tmp_path, "m-1", 2, k, who, "set the three keys in the host", "ana", now=T0)
    st.note_need(
        tmp_path,
        "m-1",
        2,
        1,
        "lead (Lena)",
        "the steer that the form takes nothing does not match what it shows",
        "ben",
        now=T0 + timedelta(hours=1),
    )
    st.note_need(tmp_path, "m-1", 3, 1, "the owner", "sign the mandate", "ben", now=T0)
    st.record_review(
        tmp_path,
        "m-1",
        {"ready": False, "focus": 2, "why": "The form is dropping every post.", "say": ""},
        now=T0 + timedelta(hours=2),
    )
    kept = st.of(tmp_path, "m-1")
    assert kept is not None

    held, steering = st.page(kept), st.page(kept, steering=True)
    # What a session found is read past where it says when and where it looked.
    assert "takes every post" in steering and "takes every post" not in held
    # Where she last sent the work is there; the reason she gave for it is not.
    assert "The work goes first to stage 2" in steering
    assert "dropping every post" in held and "dropping every post" not in steering

    put = st.put_to(kept, "lead")
    lines = put.splitlines()
    assert lines[0].startswith("Put to you by your team, and waiting on your answer")
    # The newest first; one ask made on two checks is told once, with how often.
    assert lines[1].startswith("- ben, 3 Dec 10:00, at 2.1: the steer that the form takes nothing")
    assert lines[2].startswith("- ana, 3 Dec 09:00, at 2.") and "put 2 times since" in lines[2]
    assert len(lines) == 3 and "mandate" not in put
    assert st.put_to(kept, "ben") == ""

    prompt = st.review_prompt(MISSION, kept, [("lead", "Lena", "Lead")], {})
    assert put in prompt and prompt.index(put) < prompt.index("You steer.")
    assert "takes every post" in prompt and "dropping every post" not in prompt


def test_a_steer_is_asked_of_the_frontier_model_where_the_operator_says_so(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    from types import SimpleNamespace

    from cortiva.skills.claude_code_deep_think import wrapper

    fab, _mission, asked = _fabric(tmp_path, monkeypatch, {"You steer": "READY: NO\nFOCUS: 3\n"})
    lead = fab.agents["lead"]
    calls: list[tuple[str, list[str]]] = []

    def frontier(text: str):
        def _think(prompt: str, *, timeout_s: float = 0.0, extra_args=None):
            calls.append((prompt, list(extra_args or [])))
            if isinstance(text, Exception):
                raise text
            return SimpleNamespace(text=text, duration_s=10.0)

        return _think

    # Not said by the operator: her own mind, and nothing is launched.
    monkeypatch.setattr(wrapper, "deep_think", frontier("READY: NO\nFOCUS: 2\n"))
    assert asyncio.run(fab._steer_as(lead, "You steer.", "sys")) == ("READY: NO\nFOCUS: 3\n", False)
    assert calls == [] and len(asked) == 1

    # Said: the frontier model is asked, told to use no tools, and its steer is taken.
    fab.steer_with_frontier = True
    assert asyncio.run(fab._steer_as(lead, "You steer.", "sys")) == ("READY: NO\nFOCUS: 2\n", True)
    assert len(calls) == 1 and len(asked) == 1
    assert calls[0][0].startswith("sys\n\nYou steer.") and "Use no tools" in calls[0][0]
    assert "--max-turns" in calls[0][1]

    # It answers in another form (the week's allowance has run out): her own mind.
    monkeypatch.setattr(wrapper, "deep_think", frontier("You've hit your weekly limit"))
    assert asyncio.run(fab._steer_as(lead, "You steer.", "sys")) == ("READY: NO\nFOCUS: 3\n", False)
    assert len(asked) == 2

    # It cannot be reached at all: her own mind.
    monkeypatch.setattr(wrapper, "deep_think", frontier(wrapper.DeepThinkError("no binary")))
    assert asyncio.run(fab._steer_as(lead, "You steer.", "sys")) == ("READY: NO\nFOCUS: 3\n", False)
    assert len(asked) == 3


def test_an_ask_is_kept_whole() -> None:
    # A semicolon inside an ask, and a time of day, do not part it or name anybody.
    assert st.parse_needs(
        "Lena: restate the steer as 'no entry is missing; the feed takes every line', "
        "any time, deadline 17:00 on Friday; the owner: sign mandate form 77"
    ) == [
        (
            "Lena",
            "restate the steer as 'no entry is missing; the feed takes every line', "
            "any time, deadline 17:00 on Friday",
        ),
        ("the owner", "sign mandate form 77"),
    ]
    # Its last clause is kept, not only its first 300 characters.
    long = (
        "set the two mail variables on the host so that a statement, once one arrives, is "
        "sent on to the owner. This is a separate gap from the bank feed and was found on "
        "this run. The feed token is still worth renewing for the day the bank changes "
        "its format, but it is not what keeps November from agreeing: the 14 lines are"
    )
    assert len(long) > 300
    [(who, what)] = st.parse_needs(f"the owner: {long}")
    assert who == "the owner" and what.endswith("the 14 lines are")
    # Nothing before it to belong to: it is nobody's ask.
    assert st.parse_needs("see https://ledger.example/review: nobody named") == []


def test_a_steer_the_frontier_model_gave_reaches_the_members_as_she_gave_it(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    from types import SimpleNamespace

    from cortiva.skills.claude_code_deep_think import wrapper

    steer = (
        "READY: NO\nFOCUS: 3\nWHY: the bank feed is off.\n"
        "TELL: Ben | Turn the bank feed back on in the bank's portal.\n"
        "TELL: Ana | Match the 14 lines from the ledger.\n"
        "WAITS: the bank | a new feed token\n"
    )
    # Their own minds, asked, would say it cannot be done and put other words in its place.
    answers = {
        **LAID,
        "asks you to do this next: Turn the bank feed": (
            "USES: deployment runner access\nHELD: NO\nMISSING: deployment runner access\n"
            "HOLDER: the platform team\nINSTEAD: I will commit it to the feed repository\n"
        ),
        "asks you to do this next: Match the 14": "USES: the ledger\nHELD: YES\n",
    }
    fab, mission, asked = _fabric(tmp_path, monkeypatch, answers)
    fab._what_is_held = lambda agent: "- ana: LEDGER_TOKEN\n- ben: nothing"
    fab.steer_with_frontier = True
    monkeypatch.setattr(
        wrapper,
        "deep_think",
        lambda prompt, *, timeout_s=0.0, extra_args=None: SimpleNamespace(
            text=steer, duration_s=10.0
        ),
    )
    lead = fab.agents["lead"]
    asyncio.run(fab._lay_out_stages(lead, mission))
    before = len(asked)
    asyncio.run(fab._steer_stages(lead, mission))

    # She had what the team holds in front of her: her lines are not judged again.
    assert not [q for q in asked[before:] if "asks you to do this next" in q]
    ben = _tasks(fab, "ben")[0]
    assert ben.startswith("Steering from Lena: Turn the bank feed back on in the bank's portal.")
    assert "feed repository" not in ben and "does not hold" not in ben
    assert _tasks(fab, "ana")[0].startswith("Steering from Lena: Match the 14 lines")
    record = st.of(tmp_path, "m-1")
    assert record is not None
    assert [(w["who"], w["what"]) for w in record["waits"]] == [("the bank", "a new feed token")]

    # Her own mind's steer is still put to the one told to do it.
    (tmp_path / "own").mkdir()
    fab2, mission2, asked2 = _fabric(
        tmp_path / "own", monkeypatch, {**answers, "You steer.": steer}
    )
    fab2._what_is_held = lambda agent: "- ana: LEDGER_TOKEN\n- ben: nothing"
    asyncio.run(fab2._lay_out_stages(fab2.agents["lead"], mission2))
    asyncio.run(fab2._steer_stages(fab2.agents["lead"], mission2))
    assert [q for q in asked2 if "asks you to do this next: Turn the bank feed" in q]
    assert _tasks(fab2, "ben")[0].startswith("Steering from Lena: I will commit it to the feed")
