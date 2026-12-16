"""What the one who set a mission has asked for since: read from what they
write to the team, kept until it can be seen, and put in front of the lead."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from cortiva.core import asks
from cortiva.core import missions as ms
from cortiva.core import stages as st
from cortiva.core.agent import TaskQueue, plan_in_view
from cortiva.core.resource_guard import ResourceGuard

OWNER = "olu@shops.example"
MISSION = {
    "mission_id": "m-1",
    "title": "Books closed each month",
    "intent": "The owner can rely on the month's accounts by the fifth working day.",
    "why": "The owner decides what to spend from them.",
    "issued_by": {"name": "Olu", "role": "owner"},
    "issued_at": "2026-11-01T09:00:00+00:00",
    "team": ["lead", "ana", "ben"],
    "owner": "lead",
    "status": "active",
    "end_state": [
        {
            "id": "summary",
            "describe": "The owner is sent a summary of the books by email every week",
            "check": {"type": "team"},
        }
    ],
}
T0 = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


def _mail(root: Path, member: str, name: str, at: str, subject: str, text: str, frm: str = OWNER):
    box = root / member / "inbox" / "read"
    box.mkdir(parents=True, exist_ok=True)
    (box / f"{name}.json").write_text(
        json.dumps({"from": f"Olu <{frm}>", "received_at": at, "subject": subject, "text": text})
    )


def test_only_what_they_wrote_this_time_is_read() -> None:
    text = (
        "Ana,\n\nI would have thought the supplier statements came first.\n\nOlu\n\n"
        "Olu Adeyemi\nTel: +44 7700 900123\n\n"
        "On Mon, Dec 7, 2026 at 8:29 AM <ana@books.example>\nwrote:\n"
        "> We propose a new dashboard for the owner.\n> It would take a week.\n"
    )
    words = asks.own_words(text)
    assert words.startswith("Ana,") and "supplier statements came first" in words
    # The thread quoted below is the team's, and how to reach them is nobody's to pass on.
    assert "dashboard" not in words and "7700" not in words and "Adeyemi" not in words
    assert asks.own_words("> only a quote") == ""


def test_what_the_setter_wrote_is_gathered_once_from_everyone_they_wrote_to(
    tmp_path: Path,
) -> None:
    said = "I would have thought the supplier statements came first."
    _mail(tmp_path, "ana", "a1", "2026-11-20T08:00:00+00:00", "Re: Month end", said)
    _mail(tmp_path, "lead", "l1", "2026-11-20T08:00:05+00:00", "Re: Month end", said)
    _mail(tmp_path, "ben", "b1", "2026-11-21T08:00:00+00:00", "Re: Weekly summary", "Drop it.....")
    _mail(tmp_path, "ben", "b0", "2026-10-01T08:00:00+00:00", "Re: Hello", "Before the mission.")
    _mail(
        tmp_path, "ben", "b2", "2026-11-22T08:00:00+00:00", "Re: Hi", "From a colleague.", "x@y.z"
    )

    mail = asks.messages(tmp_path, ["lead", "ana", "ben"], {OWNER}, since=str(MISSION["issued_at"]))

    assert [m["subject"] for m in mail] == ["Re: Month end", "Re: Weekly summary"]
    assert sorted(mail[0]["to"]) == ["ana", "lead"]
    assert asks.messages(tmp_path, ["lead", "ana", "ben"], set()) == []


def test_each_message_is_read_alone_and_a_repeat_is_counted_not_listed_twice(
    tmp_path: Path,
) -> None:
    put: list[str] = []

    async def ask(prompt: str) -> str:
        put.append(prompt)
        if "Is that one of the things in the list" in prompt:
            return "SAME 1" if "statements" in prompt.split("Now Olu has asked for:")[1] else "NEW"
        wrote = prompt.split('"""')[1]
        if "came first" in wrote:
            return "WANTS: every supplier statement on file before anything else is done\n"
        if "still waiting" in wrote:
            return "- **WANTS:** the supplier statements, which are still missing\n"
        if "Drop it" in wrote:
            return "STOP: sending the owner the weekly summary by email\nWANTS: none\n"
        return "NOTHING: YES\n"

    def read(n: int, at: str, subject: str, words: str) -> list[dict]:
        message = {"key": f"k{n}", "at": at, "to": ["ana"], "subject": subject, "words": words}
        items = asyncio.run(asks.read(ask, "Olu", message, asks.of(tmp_path, "m-1"), "Books"))
        return asks.record_read(tmp_path, "m-1", message, items, now=T0)

    first = read(
        1, "2026-11-20T08:00:00+00:00", "Re: Month end", "I thought statements came first."
    )
    assert [(a["n"], a["kind"], a["state"]) for a in first] == [(1, asks.WANTS, asks.OPEN)]
    # Read on its own: what had been asked before is not in the first question.
    assert "has asked a team for these things" not in put[0]
    assert read(2, "2026-11-21T08:00:00+00:00", "Re: Thanks", "Thanks, that works.") == []
    stop = read(3, "2026-11-22T08:00:00+00:00", "Re: Weekly summary", "No need. Drop it.")
    assert [(a["n"], a["kind"]) for a in stop] == [(2, asks.STOP)]

    # The team says it is there; the setter asks again, so it is not.
    asks.answer(tmp_path, "m-1", 1, asks.SEEN, "the statements folder", now=T0)
    again = read(4, "2026-11-25T08:00:00+00:00", "Re: Month end", "I am still waiting for them.")
    record = asks.of(tmp_path, "m-1")
    assert [a["n"] for a in again] == [1] and len(record["asks"]) == 2
    one = asks.ask_of(record, 1)
    assert one is not None and one["state"] == asks.OPEN and len(one["again"]) == 1
    assert len(record["read"]) == 4 and record["asked_at"]

    shown = asks.block(record, "Olu", on={1: "ana is to see to it (check 1.2, not looked at yet)"})
    assert "What Olu, who set this mission, has asked for since" in shown
    assert "asked 2 times" in shown and "ana is to see to it (check 1.2" in shown
    # What they said to stop is told apart from what they want, and stays in force.
    assert "Olu has said to stop these. Nothing is done, checked or waited for" in shown
    assert "2. STOP (22 Nov): sending the owner the weekly summary by email" in shown
    assert shown.index("1. WANTS") < shown.index("2. STOP")
    # What nobody is on comes ahead of what someone is seeing to, however often asked.
    more = {"asks": [*record["asks"], {**record["asks"][0], "n": 3, "what": "x", "again": []}]}
    ahead = asks.block(more, "Olu", on={1: "ana is to see to it"})
    assert ahead.index("3. WANTS") < ahead.index("1. WANTS") and "nobody is on it" in ahead
    # Nothing still asked for is out of sight, however many there are.
    many = {
        "asks": [
            {
                "n": i,
                "kind": asks.WANTS,
                "what": f"thing {i}",
                "said": "x",
                "at": f"2026-11-{i:02d}T08:00:00+00:00",
                "again": [],
                "state": asks.OPEN,
            }
            for i in range(1, 21)
        ]
    }
    crowded = asks.block(many, "Olu", limit=4)
    assert "20. WANTS" in crowded and "17. WANTS" in crowded and "16. WANTS" not in crowded
    assert (
        "Also asked for and still standing: 16. thing 16 (16 Nov; nobody is on it); 15. thing 15"
        in crowded
    )
    assert "1. thing 1 (1 Nov; nobody is on it)" in crowded
    assert "A reply is not the thing asked for" in shown
    # A stop goes on holding once it has been applied; a member is shown what still stands.
    asks.mark_weighed(tmp_path, "m-1", 2, ["3.1", "3.2"], ["3.1"], now=T0)
    kept = asks.of(tmp_path, "m-1")
    assert asks.ask_of(kept, 2)["state"] == asks.STOPPED and asks.ask_of(kept, 2)["where"] == "3.1"
    assert [a["n"] for a in asks.stops(kept)] == [2]
    assert asks.unweighed(asks.ask_of(kept, 2), ["3.1", "3.2", "3.3"]) == ["3.3"]
    asks.answer(tmp_path, "m-1", 1, asks.SEEN, "the statements folder", now=T0)
    whole = asks.block(asks.of(tmp_path, "m-1"), "Olu")
    assert "2. STOP (22 Nov)" in whole and "Answered:" in whole
    assert "your team says it can be seen" in whole
    brief = asks.block(asks.of(tmp_path, "m-1"), "Olu", brief=True)
    assert "2. STOP (22 Nov): sending the owner" in brief and "Answered:" not in brief


def test_what_was_said_to_stop_is_weighed_against_the_way_and_the_conditions() -> None:
    stop = {
        "n": 2,
        "kind": asks.STOP,
        "what": "sending the owner the weekly summary",
        "said": "There is no need to send it to me. Drop it.",
        "at": "2026-11-22T08:00:00+00:00",
        "state": asks.OPEN,
    }
    prompt = asks.aside_prompt("Olu", stop, ["3.1 summary sent", "2.1 codes match"], "The mission")
    assert 'wrote on 22 Nov: "There is no need to send it to me. Drop it."' in prompt
    assert "Your team took that as: stop sending the owner the weekly summary." in prompt
    assert "3.1 summary sent" in prompt and "one line for every check" in prompt
    got = asks.parse_aside("3.1 | YES\n- **3.2** | **YES**\n2.1 | NO\n3.1 | yes\n4 | YES\nNONE")
    assert got == [(3, 1), (3, 2)]
    assert asks.parse_aside("NONE") == []

    was = "The owner is sent a summary of the books by email every week, and can read the ledger"
    asked = asks.condition_prompt("Olu", stop, was, "Books closed each month")
    assert f'"{was}"' in asked and "KEEP" in asked and "REWORD:" in asked
    assert "with that part taken out and everything else kept" in asked
    assert asks.parse_condition("KEEP", was) == ""
    # The same words again are not a rewording, and nothing is added by one.
    assert asks.parse_condition(f"REWORD: {was}.", was) == ""
    assert asks.parse_condition(f"REWORD: {was}, and is phoned every morning too", was) == ""
    new = asks.parse_condition("REWORD: The owner can read the ledger.", was)
    assert new == "The owner can read the ledger."
    assert asks.conditions_unweighed({"conditions": ["summary"]}, ["summary", "ledger"]) == [
        "ledger"
    ]


def test_how_a_lead_answers_what_was_asked_for() -> None:
    got = asks.parse_answers(
        ["1 | Ana (Bookkeeper) | 2", "2 | STOPPED | checks 3.1 and 3.4", "3 | SEEN | /statements"]
    )
    assert got == [
        (1, "Ana", "2"),
        (2, "STOPPED", "checks 3.1 and 3.4"),
        (3, "SEEN", "/statements"),
    ]
    assert asks.refs("checks 3.1 and 3.14, not 12") == [(3, 1), (3, 14)]
    wording = asks.check_wording(
        {"what": "statements first", "said": "I thought they came first.", "at": "2026-11-20"},
        "Olu",
    )
    assert wording.startswith("Olu asked for this (20 Nov): statements first.")
    assert "Is it there to be seen on the real thing" in wording


def _record() -> dict:
    return st.lay_out(
        MISSION,
        "lead",
        "The owner reads accounts she can rely on",
        [
            ("Documents reach the business", False, "count", "NOT KNOWN", ["all arrive"], []),
            ("Each is entered and coded", True, "share", "NOT KNOWN", ["codes match"], []),
            ("The owner is told", True, "sent", "NOT KNOWN", ["summary sent", "summary read"], []),
        ],
        now=T0,
    )


def test_an_ask_is_steered_on_at_once_and_seen_to_as_a_check_on_the_way(tmp_path: Path) -> None:
    record = _record()
    record["reviewed_at"] = T0.isoformat()
    assert not st.review_due(record, now=T0)
    assert st.review_due(record, now=T0, asked_at="2026-12-03T09:05:00+00:00")
    assert not st.review_due(record, now=T0, asked_at="2026-12-02T09:05:00+00:00")

    team = [("lead", "Lena", "Lead"), ("ana", "Ana", "Bookkeeper")]
    plain = st.review_prompt(MISSION, record, team, {})
    assert "ASKED:" not in plain
    asked = st.review_prompt(
        MISSION,
        record,
        team,
        {},
        asked="## 📣 What Olu, who set this mission, has asked for since\n1. WANTS ...",
        issuer="Olu",
    )
    assert "What Olu, who set this mission, has asked for since" in asked
    assert "ASKED: <the number of something Olu wants> | <the member who sees to it>" in asked
    assert "ASKED: <number> | SEEN | <where Olu can already see it done>" in asked
    assert "STOPPED" not in asked and "AMEND" not in asked
    assert "is not kept for later" in asked and "named in the line of the rest" in asked
    assert "a stage whose faults all wait on someone outside the team is not it" in asked

    review = st.parse_review(
        "READY: NO\nFOCUS: 2\nASKED: 1 | Ana | 2\nASKED: 3 | SEEN | the statements folder\n"
    )
    assert review["asked"] == ["1 | Ana | 2", "3 | SEEN | the statements folder"]

    # One check stands for one ask, however often the lead names it.
    made = st.add_check(
        record, 2, "Olu asked for this: statements first. Is it there?", "ana", ask=1
    )
    same = st.add_check(record, 3, "Olu asked for this, worded otherwise", "lead", ask=1)
    assert made is same and made["ask"] == 1 and made["who"] == "lead"
    assert st.ask_checks(record) == {1: "lead is to see to it (check 2.2, not looked at yet)"}
    assert "Whoever set the mission asked for this themselves" in st.check_text(record, 2, 2)
    assert "asked for this themselves" not in st.check_text(record, 2, 1)

    st.save(tmp_path, {"m-1": record})
    st.record_found(tmp_path, "m-1", 3, 1, "ana", order="not-in-order", found="x" * 40, now=T0)
    st.add_wait(tmp_path, "m-1", "the owner", "the mail key", by="ana", n=3, k=1, now=T0)
    st.add_wait(tmp_path, "m-1", "someone outside", "a key nobody holds", by="ben", now=T0)
    done = st.set_aside(tmp_path, "m-1", [(3, 1), (3, 2), (9, 9)], "Olu said to stop it", now=T0)
    assert done == [(3, 1), (3, 2)]
    kept = st.of(tmp_path, "m-1")
    assert kept is not None and st.counts(kept)[2] == 0 and kept["waits"] == []
    assert "In order, or set aside: 3.1 (set aside), 3.2 (set aside)" in st.page(kept)
    assert "set aside, no more work goes to it: Olu said to stop it" in st.page(kept, full=True)
    # What is set aside is not looked at again, and is not weighed against a stop again.
    ok, why, _ = st.record_found(
        tmp_path, "m-1", 3, 1, "ana", order="not-in-order", found="y" * 40, now=T0
    )
    assert not ok and "is set aside and gets no more work: Olu said to stop it" in why
    assert [k for k, _ in st.open_checks(kept)] == ["1.1", "2.1"]


def test_every_member_is_shown_what_was_asked_for_with_the_mission() -> None:
    state = {"m-1": {"met": 0, "checked_at": T0.isoformat(), "conditions": {}}}
    plain = ms.context_block([MISSION], state, now=T0)
    assert "Work that moves no condition is not work on this mission." in plain
    shown = ms.context_block(
        [MISSION], state, now=T0, asked={"m-1": "## 📣 What Olu has asked for\n1. WANTS x"}
    )
    assert "1. WANTS x" in shown
    assert "what Olu has asked for above and nobody is on, or whatever moves the first ❌" in shown
    assert "Work that moves no condition" not in shown


def _descriptions(fab, who: str) -> list[str]:
    return [t.description for t in fab.agents[who].task_queue.tasks]


def _fabric(tmp_path: Path, answers: dict[str, str], reads: dict[str, str]):
    from cortiva.core.fabric import Fabric

    fab = Fabric.__new__(Fabric)
    fab.agents_dir = tmp_path
    fab.agents = {
        n: SimpleNamespace(id=n, directory=tmp_path / n, task_queue=TaskQueue(tasks=[]))
        for n in ("lead", "ana", "ben")
    }
    (tmp_path / ".missions.json").write_text(json.dumps([MISSION]))
    (tmp_path / ".email_meta.json").write_text(json.dumps({"contacts": [{"address": OWNER}]}))
    fab._load_directory_cards = lambda: [
        {"id": "lead", "first": "Lena", "role": "Lead"},
        {"id": "ana", "first": "Ana", "role": "Bookkeeper"},
        {"id": "ben", "first": "Ben", "role": "Clerk"},
    ]
    fab._emit = lambda *a, **k: None
    fab.resource_guard = ResourceGuard(tmp_path)
    asked: list[str] = []

    async def ponder(agent, prompt: str, system: str, *, quick: bool = False) -> str:
        asked.append(prompt)
        return next((a for needle, a in answers.items() if needle in prompt), "")

    async def reader(prompt: str) -> str:
        if "Is that one of the things in the list" in prompt:
            return "NEW"
        wrote = prompt.split('"""')[1]
        return next((a for needle, a in reads.items() if needle in wrote), "NOTHING: YES")

    fab._ponder_as = ponder
    fab._asks_reader = lambda lead: reader
    return fab, asked


def test_what_the_setter_asks_for_becomes_a_members_work_and_what_they_stop_is_stopped(
    tmp_path: Path,
) -> None:
    steer = (
        "READY: NO\nFOCUS: 2\nWHY: Statements are missing.\n"
        "ASKED: 1 | Ana | 1\n"
        "SAY: Statements are being gathered; the weekly summary is stopped.\n"
    )
    answers = {
        "You steer.": steer,
        "These checks on your team's way are not in order": (
            "1.1 | NO\n2.1 | NO\n3.1 | YES\n3.2 | YES\n9.9 | YES\n"
        ),
        "One of the mission's conditions": (
            "REWORD: The owner can read the month's figures herself whenever she looks."
        ),
    }
    fab, asked = _fabric(
        tmp_path,
        answers,
        {
            "came first": "WANTS: every supplier statement on file before anything else",
            "Drop it": "STOP: sending the owner the weekly summary by email",
        },
    )
    lead = fab.agents["lead"]
    mission = ms.load(tmp_path)[0]
    record = _record()
    record["reviewed_at"] = datetime.now(UTC).isoformat()
    st.save(tmp_path, {"m-1": record})
    _mail(
        tmp_path,
        "ana",
        "a1",
        "2026-11-20T08:00:00+00:00",
        "Re: Month end",
        "I would have thought the supplier statements came first.",
    )
    _mail(tmp_path, "ben", "b1", "2026-11-22T08:00:00+00:00", "Re: Weekly summary", "Drop it.....")
    _mail(tmp_path, "ben", "b2", "2026-11-23T08:00:00+00:00", "Re: Thanks", "Thank you, Ben.")

    assert asyncio.run(fab._read_asks(lead, mission)) == 0
    ledger = asks.of(tmp_path, "m-1")
    assert [(a["n"], a["kind"]) for a in ledger["asks"]] == [(1, asks.WANTS), (2, asks.STOP)]
    # A reader that does not answer holds nothing up: the lead steers on what was read.
    _mail(tmp_path, "ana", "a9", "2026-11-24T08:00:00+00:00", "Re: Later", "One more thing....")

    async def silent(prompt: str) -> str:
        raise TimeoutError("no answer")

    answering = fab._asks_reader
    fab._asks_reader = lambda lead: silent
    assert asyncio.run(fab._read_asks(lead, mission)) == 0
    assert len(asks.of(tmp_path, "m-1")["read"]) == 3
    fab._asks_reader = answering
    assert asyncio.run(fab._read_asks(lead, mission)) == 0
    ledger = asks.of(tmp_path, "m-1")
    assert len(ledger["read"]) == 4 and len(ledger["asks"]) == 2
    # Read once: a second pass asks nothing of the reader.
    assert asyncio.run(fab._read_asks(lead, mission)) == 0 and len(ledger["read"]) == 4
    live = st.of(tmp_path, "m-1")
    assert live is not None and st.review_due(live, asked_at=ledger["asked_at"])
    # Every member has it in front of them with the mission, in few words.
    assert "1. WANTS" in fab._asks_block(mission, brief=True)

    before_steer = datetime.now(UTC).isoformat()
    asyncio.run(fab._steer_stages(lead, mission))

    steering = next(q for q in asked if "You steer." in q)
    assert "What Olu, who set this mission, has asked for since" in steering
    assert "I would have thought the supplier statements came first." in steering
    # What Olu said to stop was taken off the way before she was asked where the work goes.
    weighing = next(q for q in asked if "These checks on your team's way" in q)
    assert asked.index(weighing) < asked.index(steering)
    assert "3.1 summary sent" in weighing
    assert "took that as: stop sending the owner the weekly summary by email" in weighing
    assert "In order, or set aside: 3.1 (set aside), 3.2 (set aside)" in steering
    assert "2. STOP (22 Nov): sending the owner the weekly summary by email" in steering
    live = st.of(tmp_path, "m-1")
    assert live is not None
    # What Olu wants is Ana's to see to, as a check on the way.
    seeing = st.check_of(live, 1, 2)
    assert seeing is not None and seeing["ask"] == 1 and seeing["who"] == "ana"
    assert "Olu asked for this (20 Nov)" in seeing["check"]
    assert fab._place_checks(mission, live) >= 1
    mine = [t.description for t in fab.agents["ana"].task_queue.tasks]
    assert any(m.startswith("Check what is already there 1.2: Olu asked for this") for m in mine)
    # What Olu said to stop gets no more work, and the condition that asked for it is reworded.
    assert [c["order"] for c in live["stages"][2]["checks"]] == ["set aside", "set aside"]
    ledger = asks.of(tmp_path, "m-1")
    assert asks.ask_of(ledger, 2)["state"] == asks.STOPPED
    assert asks.ask_of(ledger, 2)["where"] == "3.1, 3.2"
    # What she said of the way before the stop changed it is not said again as it was:
    # it was said afresh in the steer that followed.
    assert live["why"] == "Statements are missing."
    # Only the checks she said yes to are set aside.
    assert live["stages"][1]["checks"][0].get("order") != "set aside"
    cond = ms.load(tmp_path)[0]["end_state"][0]
    assert cond["describe"].startswith("The owner can read the month's figures herself")
    assert cond["amended"][0]["by"] == "lead" and "sent a summary" in cond["amended"][0]["was"]
    assert "ana is to see to it (check 1.2" in fab._asks_block(mission)
    # Setting them aside changed the way: that is stamped, so that a lead
    # who steered before it happened is due to look again.
    assert str(asks.of(tmp_path, "m-1")["asked_at"]) > before_steer
    # Weighed once: the next steer asks about no check or condition again,
    # until a check is made that the stop has not been weighed against.
    put = len(asked)
    asyncio.run(fab._apply_stops(lead, mission))
    assert len(asked) == put
    records = st.load(tmp_path)
    st.add_check(records["m-1"], 3, "the summary reached the owner's inbox", "ben")
    st.save(tmp_path, records)
    asyncio.run(fab._apply_stops(lead, mission))
    assert len(asked) == put + 1 and "3.3 the summary reached" in asked[-1]
    assert "3.1 summary sent" not in asked[-1]
    # Told to do the stopped thing, a member does not take it up, and the lead is shown why.
    answers["You steer."] = (
        "READY: NO\nFOCUS: 2\nWHY: Statements are missing.\n"
        "ASKED: 1 | Ben | 3\n"
        "TELL: Ben | Send Olu the weekly summary by email today.\n"
        "TELL: Ana | Match the fourteen unmatched bank lines.\n"
        "SAY: Statements are being gathered.\n"
    )
    answers["asks you to do this next: Send Olu the weekly summary"] = "STOPPED: S2\n"
    answers["asks you to do this next: Match the fourteen"] = "CLEAR\n"
    asyncio.run(fab._steer_stages(lead, mission))
    assert not any("weekly summary by email today" in t for t in _descriptions(fab, "ben"))
    assert any("Match the fourteen unmatched bank lines" in t for t in _descriptions(fab, "ana"))
    after = st.of(tmp_path, "m-1")
    assert after is not None and after["not_taken_up"][-1]["who"] == "ben"
    assert (
        'Told by lead and not taken up:\n- ben: "Send Olu the weekly summary by email today."'
        in (st.page(after))
    )
    assert "Olu said to stop this" in st.page(after)
    # Named again by the lead, what Ana is already seeing to stays hers.
    assert st.check_of(after, 1, 2)["who"] == "ana"

    # What the team says it waits on for the stopped thing is kept and says so,
    # in Olu's words; that alone does not bring the lead back to steer.
    st.add_wait(tmp_path, "m-1", "the owner", "the mail key the weekly summary is sent with")
    st.add_wait(tmp_path, "m-1", "the bank", "the mandate form for the new account")
    answers["Your team says it is waiting on these"] = "1 | S2\n2 | NONE\n3 | S9\n"
    stamped = asks.of(tmp_path, "m-1")["asked_at"]
    asyncio.run(fab._apply_stops(lead, mission))
    assert "1. waits on the owner: the mail key" in asked[-1]
    assert (
        'S2. sending the owner the weekly summary by email — wrote on 22 Nov: "Drop it' in asked[-1]
    )
    left = st.of(tmp_path, "m-1")
    assert left is not None and [w["who"] for w in left["waits"]] == ["the owner", "the bank"]
    assert left["waits"][0]["stopped"].startswith(
        'Olu said to stop what this is for (22 Nov: "Drop it'
    )
    assert "stopped" not in left["waits"][1]
    assert "the mail key the weekly summary is sent with — Olu said to stop what" in st.page(left)
    assert asks.of(tmp_path, "m-1")["asked_at"] == stamped
    put = len(asked)
    asyncio.run(fab._apply_stops(lead, mission))
    assert len(asked) == put
    assert asks.parse_waits("**6** | **S22**\n- 7. | NONE\n6 | S23\n8 | s 9") == [(6, 22), (8, 9)]
    # Nobody records on what was set aside.
    fab._chat_whoami = lambda token: ("ben", "s")
    refused = asyncio.run(
        fab._ipc_stage_found(
            token="t", stage=3, check=1, order="not-in-order", found="the summary is not sent " * 3
        )
    )
    assert not refused["ok"] and "set aside" in refused["error"]

    # A question back to the one who asked does not hold the work: going on is hers.
    fab._chat_whoami = lambda token: ("ana", "s")
    back = asyncio.run(
        fab._ipc_stage_found(
            token="t",
            stage=1,
            check=2,
            order="not-in-order",
            found="Statements for 31 of 40 suppliers are on file; nine have sent none this year",
            needs="Olu: say whether to file them by supplier or by month",
        )
    )
    assert back["ok"] and "going on without the answer is now your next work" in back["text"]
    going = [
        t.description
        for t in fab.agents["ana"].task_queue.tasks
        if t.description.startswith("Go on without the answer 1.2:")
    ]
    assert len(going) == 1 and "Olu asked for this themselves (20 Nov)" in going[0]
    assert 'You now wait on Olu for: "say whether to file them by supplier or by month"' in going[0]
    assert "not a plan or a proposal for it" in going[0]
    # Asked again in other words while that work is open, it is not given twice.
    asyncio.run(
        fab._ipc_stage_found(
            token="t",
            stage=1,
            check=2,
            order="not-in-order",
            found="Still 31 of 40 on file; I have written to Olu about the filing order again",
            needs="Olu: choose a filing order for the statements",
        )
    )
    assert (
        sum(
            t.description.startswith("Go on without the answer 1.2:")
            for t in fab.agents["ana"].task_queue.tasks
        )
        == 1
    )

    # While she holds that work, or was given it lately, it is not given again.
    live = st.of(tmp_path, "m-1")
    assert live is not None and fab._keep_asks_moving(mission, live) == 0
    for t in fab.agents["ana"].task_queue.tasks:
        t.status = "done"
    assert fab._keep_asks_moving(mission, live) == 0
    # Hours on, still not there and nothing of it in her hands: it is put back in them.
    records = st.load(tmp_path)
    st.check_of(records["m-1"], 1, 2)["went_on_at"] = "2026-12-01T00:00:00+00:00"
    st.save(tmp_path, records)
    assert fab._keep_asks_moving(mission, st.of(tmp_path, "m-1") or {}) == 1
    latest = fab.agents["ana"].task_queue.tasks[0].description
    assert latest.startswith("Go on without the answer 1.2:")
    assert 'You now wait on Olu for: "choose a filing order for the statements"' in latest

    # Ana looks, puts it right, and says it is there: the ask is answered by that, not a reply.
    fab._chat_whoami = lambda token: ("ana", "s")
    said = asyncio.run(
        fab._ipc_stage_found(
            token="t",
            stage=1,
            check=2,
            order="in-order",
            found="All 31 supplier statements for November are in /statements, listed by supplier",
        )
    )
    assert said["ok"] and "A colleague will now weigh this" in said["text"]
    # It is not seen on Ana's say: the lead, who did not do it, weighs it against Olu's words.
    one = asks.ask_of(asks.of(tmp_path, "m-1"), 1)
    assert one["state"] == asks.OPEN and one["claim"]["by"] == "ana"
    answers["Weigh it as Olu would"] = (
        "SO: NO\nWHY: Only November's statements are there, and Olu asked for every supplier's.\n"
        "MISSING: the statements of the nine suppliers that have sent none\n"
    )
    asyncio.run(fab._weigh_claims(lead, mission))
    weighing = asked[-1]
    assert '- 20 Nov: "I would have thought the supplier statements came first."' in weighing
    assert "Ana now says it is there to be seen" in weighing and "All 31 supplier" in weighing
    one = asks.ask_of(asks.of(tmp_path, "m-1"), 1)
    assert one["state"] == asks.OPEN and "claim" not in one and one["weighed_no"]["by"] == "lead"
    back = st.check_of(st.of(tmp_path, "m-1") or {}, 1, 2)
    assert back is not None and back["order"] == "not in order"
    assert "it is not yet what was asked for: Only November's statements" in back["found"]
    mine = [t.description for t in fab.agents["ana"].task_queue.tasks if t.status == "pending"]
    assert any(m.startswith("Put in order 1.2: the statements of the nine suppliers") for m in mine)

    # Ana gets the rest, says so again, and this time it is what was asked for.
    asyncio.run(
        fab._ipc_stage_found(
            token="t",
            stage=1,
            check=2,
            order="in-order",
            found="Statements from all 40 suppliers are now in /statements, the nine chased today",
        )
    )
    answers["Weigh it as Olu would"] = "**SO:** YES\nWHY: Every supplier's statement is on file.\n"
    asyncio.run(fab._weigh_claims(lead, mission))
    one = asks.ask_of(asks.of(tmp_path, "m-1"), 1)
    assert one["state"] == asks.SEEN and "all 40 suppliers" in one["where"]
    assert "weighed by lead: Every supplier's statement is on file." in one["where"]
    # Nothing left to weigh: nobody is asked again.
    put = len(asked)
    asyncio.run(fab._weigh_claims(lead, mission))
    assert len(asked) == put


def test_what_the_setter_has_since_said_is_settled_is_closed_on_their_word(
    tmp_path: Path,
) -> None:
    answers = {"Does anything Olu wrote later say": "SETTLED: 2\n"}
    fab, asked = _fabric(
        tmp_path, answers, {"do not work": "WANTS: a way to sign in to the ledger"}
    )
    lead = fab.agents["lead"]
    mission = ms.load(tmp_path)[0]
    record = _record()
    st.add_check(record, 2, "Olu asked for this: a way to sign in. Is it there?", "ana", ask=1)
    record["reviewed_at"] = datetime.now(UTC).isoformat()
    st.save(tmp_path, {"m-1": record})
    _mail(
        tmp_path, "ana", "a1", "2026-11-13T08:00:00+00:00", "Re: Sign in", "My details do not work"
    )
    _mail(tmp_path, "ben", "b1", "2026-11-15T08:00:00+00:00", "Re: Coding", "Use the new chart.")
    _mail(tmp_path, "ben", "b2", "2026-11-17T08:00:00+00:00", "Re: Sign in", "I got in yesterday.")
    assert asyncio.run(fab._read_asks(lead, mission)) == 0
    assert asks.ask_of(asks.of(tmp_path, "m-1"), 1)["state"] == asks.OPEN

    asyncio.run(fab._settle_asks(lead, mission))

    put = asked[-1]
    assert '- 13 Nov: "My details do not work"' in put
    assert '1. (15 Nov, to ben) "Use the new chart."' in put
    assert (
        '2. (17 Nov, to ben) "I got in yesterday."' in put
        and "My details" not in put.split("Since then")[1]
    )
    one = asks.ask_of(asks.of(tmp_path, "m-1"), 1)
    assert one["state"] == asks.SEEN
    assert one["where"] == 'Olu wrote on 17 Nov: "I got in yesterday."'
    # Its check gets no more work, and nobody is asked about it again.
    live = st.of(tmp_path, "m-1")
    assert live is not None and st.check_of(live, 2, 2)["order"] == "set aside"
    assert fab._keep_asks_moving(mission, live) == 0
    count = len(asked)
    asyncio.run(fab._settle_asks(lead, mission))
    assert len(asked) == count
    # Named once and then named otherwise, it is not closed: the same message twice, or it stands.
    asks.record_read(
        tmp_path,
        "m-1",
        {
            "key": "k8",
            "at": "2026-11-14T09:00:00+00:00",
            "to": ["ana"],
            "subject": "s",
            "words": "w",
        },
        [(asks.WANTS, "the month's ledger printed", 0)],
    )
    said = iter(["SETTLED: 1\n", "SETTLED: 2\n"])

    async def wavering(agent, prompt: str, system: str, *, quick: bool = False) -> str:
        asked.append(prompt)
        return next(said)

    steady = fab._ponder_as
    fab._ponder_as = wavering
    asyncio.run(fab._settle_asks(lead, mission))
    fab._ponder_as = steady
    assert len(asked) == count + 2
    assert asks.ask_of(asks.of(tmp_path, "m-1"), 2)["state"] == asks.OPEN
    count = len(asked)
    # What stands is held against what is written later, once, and not again until more is.
    answers["Does anything Olu wrote later say"] = "STANDS\n"
    asks.record_read(
        tmp_path,
        "m-1",
        {
            "key": "k9",
            "at": "2026-11-14T08:00:00+00:00",
            "to": ["ana"],
            "subject": "s",
            "words": "w",
        },
        [(asks.WANTS, "the bank statements each Monday", 0)],
    )
    asyncio.run(fab._settle_asks(lead, mission))
    assert len(asked) == count + 1
    two = asks.ask_of(asks.of(tmp_path, "m-1"), 3)
    assert two["state"] == asks.OPEN and two["settle_seen"] == "2026-11-17T08:00:00+00:00"
    asyncio.run(fab._settle_asks(lead, mission))
    assert len(asked) == count + 1
    assert asks.parse_settle("**SETTLED:** 3", 2) == 0 and asks.parse_settle("- SETTLED: 2", 2) == 2


def test_a_claim_nobody_can_be_got_to_weigh_is_taken_as_said_after_a_few_tries(
    tmp_path: Path,
) -> None:
    message = {"key": "k1", "at": "2026-11-20T08:00:00+00:00", "to": ["ana"], "subject": "s"}
    asks.record_read(tmp_path, "m-1", {**message, "words": "w"}, [(asks.WANTS, "statements", 0)])
    assert asks.claims(asks.of(tmp_path, "m-1")) == []
    asks.claim(tmp_path, "m-1", 1, by="ana", found="they are all there now", stage=1, check=2)
    assert [a["n"] for a in asks.claims(asks.of(tmp_path, "m-1"))] == [1]
    assert asks.parse_weigh("no idea") == (None, "", "")
    assert asks.parse_weigh("SO: NO.\nWHY: a part only\nMISSING: N/A") == (False, "a part only", "")
    for _ in range(asks.WEIGH_TRIES - 1):
        asks.weighed(tmp_path, "m-1", 1, None, "lead", "")
        assert asks.ask_of(asks.of(tmp_path, "m-1"), 1)["state"] == asks.OPEN
    asks.weighed(tmp_path, "m-1", 1, None, "lead", "")
    one = asks.ask_of(asks.of(tmp_path, "m-1"), 1)
    assert one["state"] == asks.SEEN and "nobody could be got to weigh it" in one["where"]


def test_a_mind_is_shown_what_is_open_on_its_list_not_everything_it_ever_finished(
    tmp_path: Path,
) -> None:
    done = [
        f"- [x] Finished piece of work number {i} " + "and how it went " * 20 for i in range(400)
    ]
    plan = "\n".join(
        [
            "# ana — Plan",
            "",
            *done[:200],
            "- [ ] **[CRITICAL]** Check what is already there 2.1: codes match " + "x" * 900,
            "  - [x] the first half",
            "  - [ ] the second half",
            "- [ ] Reply to the owner *(skipped)*",
            *done[200:],
            "- [ ] Match the 14 bank lines",
            "",
            "## Exceptions",
            "",
            "- something: went wrong",
        ]
    )
    assert len(plan) > 100_000

    view = plan_in_view(plan)

    assert len(view) < 2500
    assert view.startswith("# ana — Plan")
    assert "Check what is already there 2.1: codes match" in view
    assert "x" * 300 in view and "x" * 500 not in view
    assert "  - [ ] the second half" in view and "the first half" not in view
    assert "- [ ] Match the 14 bank lines" in view
    assert "Last closed (396 earlier ones are in your record of work done):" in view
    assert "Finished piece of work number 399" in view and "number 12 " not in view
    assert "## Exceptions" in view and "something: went wrong" in view
    assert plan_in_view("# ben — Plan\n\n- [x] one\n").count("(nothing open)") == 1
    # Not a checklist: nothing to tell open from closed by, so it is only kept short.
    prose = "Today I will reconcile the bank.\n" * 400
    assert len(plan_in_view(prose)) < 6100

    from cortiva.core.agent import Agent

    agent = Agent(id="ana", directory=tmp_path / "ana")
    agent.ensure_workspace()
    agent.write_identity("plan", plan)
    # The whole file is still what the queue is kept in; the mind gets the view.
    assert agent.read_identity("plan").strip() == plan.strip()
    assert agent.read_all_identity()["plan"] == view == agent.plan_in_view()


def test_the_page_stays_short_however_long_the_way_has_been_walked(tmp_path: Path) -> None:
    record = _record()
    for i in range(40):
        st.add_check(record, 2, f"a further look at the coding, number {i}", "ana")
    st.save(tmp_path, {"m-1": record})
    for k in range(1, 42):
        st.record_found(
            tmp_path,
            "m-1",
            2,
            k,
            "ana" if k % 2 else "ben",
            order="not-in-order" if k > 3 else "in-order",
            found=f"finding {k}: " + "the same thing seen again " * 30,
            now=datetime(2026, 12, 3, 9, k, tzinfo=UTC),
        )
        st.note_need(tmp_path, "m-1", 2, k, "ben", f"approve change {1000 + k}", "ana", now=T0)
    kept = st.of(tmp_path, "m-1")
    assert kept is not None

    whole, held = st.page(kept, full=True), st.page(kept)
    theirs = st.page(kept, for_member="ana")

    assert len(whole) > 30_000 and len(held) < 6000 and len(theirs) < 9000
    assert "In order, or set aside: 2.1, 2.2, 2.3" in held
    assert "Not in order when last looked at, further back" in held and "2.4, 2.5" in held
    # The latest faults are told in a line each; a member's own are theirs to read.
    assert "finding 41:" in held and "finding 20:" not in held
    assert theirs.count("NOT IN ORDER") > held.count("NOT IN ORDER")
    assert ("finding 41: " + "the same thing seen again " * 30).strip() in whole


def test_a_station_does_not_take_a_yes_someone_waits_on_or_going_on_with_an_ask(
    tmp_path: Path,
) -> None:
    from cortiva.core.agent import Task
    from cortiva.core.fabric import Fabric

    fab = Fabric.__new__(Fabric)
    agent = SimpleNamespace(id="yuki", directory=tmp_path / "yuki")
    for said in (
        f"{st.YES_MARK} 2.13: approve and merge PR 467. Amara has done their part",
        f"{asks.GO_ON_MARK} 2.15: Olu asked for this themselves (23 Nov): more articles",
        f"{st.CHECK_MARK} 2.1: codes match",
        f"{st.FIX_MARK} 2.1: recode the 41 entries",
        f"{st.STEER_MARK} of your own: merge the four",
    ):
        # Refused before any station is looked for: these are done by hand, on the real thing.
        assert asyncio.run(fab._run_through_station(agent, Task(id="t", description=said))) is False


def test_what_the_setter_tells_the_team_is_so_is_kept_and_stands(tmp_path: Path) -> None:
    message = {
        "key": "k1",
        "at": "2026-12-08T13:04:00+00:00",
        "to": ["ben"],
        "subject": "Re: New customer — Harbour Lane Ltd",
        "words": "That one is a test entry Ben put in.",
    }
    put = asks.says_prompt("Olu", message, "Books closed each month")
    assert '"""\nThat one is a test entry Ben put in.\n"""' in put
    assert 'under the subject "Re: New customer — Harbour Lane Ltd"' in put
    assert "what Olu is unsure of is not something Olu says is so" in put
    assert asks.parse_says("NOTHING") == "" and asks.parse_says("SAYS: none") == ""
    assert asks.parse_says("- **SAYS:** The entry is a test put in by Ben.") == (
        "The entry is a test put in by Ben"
    )

    async def none(prompt: str) -> str:
        return ""

    async def nothing(prompt: str) -> str:
        return "NOTHING"

    # No answer at all is not the same as an answer of nothing: it is read again.
    assert asyncio.run(asks.read_says(none, "Olu", message, {}, "t")) is None
    assert asyncio.run(asks.read_says(nothing, "Olu", message, {}, "t")) == []
    assert asks.says_tried(tmp_path, "m-1", "k1") == 1
    assert asks.says_tried(tmp_path, "m-1", "k1") == 2

    kept = asks.record_read(
        tmp_path,
        "m-1",
        message,
        [(asks.SAYS, "The Harbour Lane customer is a test entry put in by Ben", 0)],
        mark="read_says",
        now=T0,
    )
    assert [(a["n"], a["kind"], a["state"]) for a in kept] == [(1, asks.SAYS, asks.STANDS)]
    record = asks.of(tmp_path, "m-1")
    # It is not something asked for, answered, stopped or weighed.
    assert asks.standing(record) == [] and asks.stops(record) == [] and asks.claims(record) == []
    assert "k1" in record["read_says"] and "read" not in record
    for brief in (True, False):
        shown = asks.block(record, "Olu", brief=brief)
        assert "Olu has told the team these are so. They are so:" in shown
        assert "whatever the team's own checks and rules say" in shown
        assert (
            '1. SAYS (8 Dec, answering "New customer — Harbour Lane Ltd"): The Harbour Lane '
            "customer is a test entry put in by Ben — in Olu's words: \"That one is a test "
            'entry Ben put in."'
        ) in shown
    # Said again, it is counted, not listed twice.
    again = {**message, "key": "k2", "at": "2026-12-09T08:00:00+00:00", "words": "As I said."}
    asks.record_read(tmp_path, "m-1", again, [(asks.SAYS, "the same", 1)], mark="read_says")
    record = asks.of(tmp_path, "m-1")
    assert len(asks.said_so(record)) == 1 and len(record["asks"][0]["again"]) == 1
    assert "SAYS (8 Dec, and again 9 Dec" in asks.block(record, "Olu")

    # Told under another subject, it is another thing: "a test" of one customer is not
    # "a test" of the next, however alike the two are worded.
    other = {
        "key": "k5",
        "at": "2026-12-09T11:25:00+00:00",
        "to": ["ana"],
        "subject": "Re: New customer — Whitfield & Co",
        "words": "This is another test entry!!",
    }

    async def same(prompt: str) -> str:
        return (
            "SAME 1" if "Is that one of the things in the list" in prompt else "SAYS: it is a test"
        )

    assert asyncio.run(asks.read_says(same, "Olu", other, record, "t")) == [
        (asks.SAYS, "it is a test", 0)
    ]
    assert asyncio.run(asks.read_says(same, "Olu", again, record, "t")) == [
        (asks.SAYS, "it is a test", 1)
    ]
    asks.record_read(tmp_path, "m-1", other, [(asks.SAYS, "it is a test", 1)], mark="read_says")
    record = asks.of(tmp_path, "m-1")
    assert [(a["n"], a["subject"][4:16]) for a in asks.said_so(record)] == [
        (1, "New customer"),
        (2, "New customer"),
    ]
    assert len(record["asks"][0]["again"]) == 1 and "Whitfield" in record["asks"][1]["subject"]
    # A record that folded one into the other before is put right from the mail itself.
    folded = json.loads(json.dumps(record))
    folded["asks"] = folded["asks"][:1]
    folded["asks"][0]["again"].append({"at": other["at"], "said": other["words"]})
    asks.save(tmp_path, {"m-9": folded})
    assert asks.unfold_said(tmp_path, "m-9", [message, again, other]) == 1
    put_right = asks.of(tmp_path, "m-9")
    assert len(put_right["asks"][0]["again"]) == 1
    assert (put_right["asks"][1]["n"], put_right["asks"][1]["what"]) == (
        2,
        "This is another test entry!!",
    )
    assert put_right["asks"][1]["state"] == asks.STANDS
    assert asks.unfold_said(tmp_path, "m-9", [message, again, other]) == 0

    # The latest is read first, and only what is recent is read again for it.
    mail = [
        {"key": "old", "at": "2026-11-01T08:00:00+00:00"},
        {"key": "k1", "at": "2026-12-08T13:04:00+00:00"},
        {"key": "k3", "at": "2026-12-05T08:00:00+00:00"},
        {"key": "k4", "at": "2026-12-09T09:00:00+00:00"},
    ]
    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    assert [m["key"] for m in asks.says_unread(record, mail, now=now)] == ["k4", "k3"]


def test_a_session_is_told_what_was_said_and_says_what_it_put_in_as_a_trial(
    tmp_path: Path,
) -> None:
    fab, asked = _fabric(
        tmp_path,
        {
            "That one is a test entry": (
                "SAYS: The Harbour Lane customer is a test entry put in by Ben"
            ),
            "tell the team that something is so": "NOTHING",
        },
        {"Drop it": "STOP: sending the owner the weekly summary by email"},
    )
    lead, ben = fab.agents["lead"], fab.agents["ben"]
    mission = ms.load(tmp_path)[0]
    now = datetime.now(UTC)
    _mail(tmp_path, "ben", "b1", now.isoformat(), "Re: Weekly summary", "Drop it.....")
    _mail(
        tmp_path,
        "ben",
        "b2",
        now.isoformat(),
        "Re: New customer — Harbour Lane Ltd",
        "That one is a test entry Ben put in.",
    )
    assert asyncio.run(fab._read_asks(lead, mission)) == 0
    # Read with time to think, apart from what is asked for; once.
    assert asyncio.run(fab._read_says(lead, mission)) == 1
    count = len(asked)
    assert asyncio.run(fab._read_says(lead, mission)) == 0 and len(asked) == count
    ledger = asks.of(tmp_path, "m-1")
    assert [(a["kind"], a["state"]) for a in ledger["asks"]] == [
        (asks.STOP, asks.OPEN),
        (asks.SAYS, asks.STANDS),
    ]
    assert len(ledger["read_says"]) == 2

    # The session that does a member's work has all of it with its orders.
    orders = fab._mission_orders_for_hands(ben)
    assert "Mission orders" in orders and "What Olu has said since" in orders
    assert "Olu has told the team these are so" in orders
    assert "The Harbour Lane customer is a test entry put in by Ben" in orders
    assert "1. STOP (" in orders and "is not asked for anything they would need" in orders
    assert orders.rstrip().endswith("for something come in from outside.")
    assert "`TRIAL: <the name or reference it will be seen under there>`" in orders
    # The colleague session that questions the work sees what was said, and is not asked.
    seen = fab._mission_orders_for_hands(ben, report=False)
    assert "Olu has told the team these are so" in seen and "TRIAL:" not in seen

    # What a session says it made up is kept, once, and every member is shown it.
    report = (
        "Submitted the form and saw the row arrive.\n\n"
        "TRIAL: James Whitfield, Whitfield Capital Partners\n"
        "- TRIAL: `order 9912`\n"
        "TRIAL: none\n"
    )
    named = asks.parse_trials(report)
    assert named == ["James Whitfield, Whitfield Capital Partners", "order 9912"]
    assert asks.parse_trials("No trial was needed. TRIAL runs are for later.") == []
    fab._keep_own_trials(ben, named, "Check the form end to end")
    fab._keep_own_trials(ben, named[:1], "Check the form again")
    ledger = asks.of(tmp_path, "m-1")
    assert [(t["what"], t["by"]) for t in ledger["trials"]] == [
        ("James Whitfield, Whitfield Capital Partners", "ben"),
        ("order 9912", "ben"),
    ]
    shown = fab._asks_block(mission, brief=True)
    assert "Put into the live system by this team's own hands as trials" in shown
    assert "nobody counts one or reports one to Olu as if it had" in shown
    assert "James Whitfield, Whitfield Capital Partners (ben, " in shown
    assert "James Whitfield" in fab._mission_orders_for_hands(ben)
    assert "is never made by the team to stand for one, however a task words it" in orders
    # Every member has it with the mission, and so has whoever weighs a proof of a condition.
    minds = fab._mission_context(ben)
    assert "only that arriving meets it. What the team enters itself is a trial" in minds
    row = {
        "mission": mission,
        "condition": mission["end_state"][0],
        "proof": {"shown": {"by": "ben"}, "seen": [{"by": "ana", "saw": "the row is there"}]},
        "observed": "the page reads 1",
        "told": asks.for_hands(asks.of(tmp_path, "m-1"), "Olu"),
    }
    weighing = ms.weigh_prompt(row)
    assert "James Whitfield, Whitfield Capital Partners (ben, " in weighing
    assert weighing.index("James Whitfield") < weighing.index("Weigh it as someone outside")
    assert "What Olu has said since" not in ms.weigh_prompt({**row, "told": ""})
    # A team with trials and nothing asked for is still shown them.
    asks.own_trial(tmp_path, "m-2", "Test Co", "ana")
    assert "Test Co (ana, " in asks.block(asks.of(tmp_path, "m-2"), "Olu", brief=True)
    assert asks.for_hands({}, "Olu") == ""


def test_what_a_lead_says_can_be_seen_is_weighed_by_a_colleague(tmp_path: Path) -> None:
    steer = (
        "READY: NO\nFOCUS: 2\nWHY: Coding is behind.\n"
        "ASKED: 1 | SEEN | the ledger shows 166 entries this month\n"
        "SAY: Coding goes on.\n"
    )
    answers = {
        "You steer.": steer,
        "Weigh it as Olu would": (
            "SO: NO\nWHY: A count of entries is not the statements Olu asked for.\n"
            "MISSING: every supplier statement on file\n"
        ),
    }
    fab, asked = _fabric(
        tmp_path, answers, {"came first": "WANTS: every supplier statement on file first"}
    )
    lead = fab.agents["lead"]
    mission = ms.load(tmp_path)[0]
    record = _record()
    record["reviewed_at"] = datetime.now(UTC).isoformat()
    st.save(tmp_path, {"m-1": record})
    _mail(
        tmp_path,
        "ana",
        "a1",
        "2026-11-20T08:00:00+00:00",
        "Re: Month end",
        "I would have thought the supplier statements came first.",
    )
    assert asyncio.run(fab._read_asks(lead, mission)) == 0
    asyncio.run(fab._steer_stages(lead, mission))
    one = asks.ask_of(asks.of(tmp_path, "m-1"), 1)
    # Her word does not close it: it is a claim like any member's.
    assert one["state"] == asks.OPEN
    assert one["claim"]["by"] == "lead" and "166 entries" in one["claim"]["found"]

    asyncio.run(fab._weigh_claims(lead, mission))
    weighing = next(q for q in asked if "Weigh it as Olu would" in q)
    assert "Lena now says it is there to be seen" in weighing
    assert "Weigh this one thing only" in weighing
    assert "are other work and are not held against Lena here" in weighing
    one = asks.ask_of(asks.of(tmp_path, "m-1"), 1)
    # Weighed by someone who is not her, and found not yet there.
    assert one["state"] == asks.OPEN and "claim" not in one
    assert one["weighed_no"]["by"] == "ana"
    shown = asks.block(asks.of(tmp_path, "m-1"), "Olu")
    assert "nobody is on it; ana weighed it (" in shown
    assert "A count of entries is not the statements Olu asked for." in shown


def test_what_stood_still_in_one_members_hands_goes_to_a_colleagues(tmp_path: Path) -> None:
    answers = {"Is it coming nearer in Ana's hands": "NEARER"}
    fab, asked = _fabric(tmp_path, answers, {})
    lead = fab.agents["lead"]
    mission = ms.load(tmp_path)[0]
    record = _record()
    st.add_check(record, 2, "Olu asked for this: buttons on the page. Is it there?", "ana", ask=1)
    record["reviewed_at"] = datetime.now(UTC).isoformat()
    st.save(tmp_path, {"m-1": record})
    asks.record_read(
        tmp_path,
        "m-1",
        {
            "key": "k1",
            "at": "2026-11-17T08:00:00+00:00",
            "to": ["ana"],
            "subject": "s",
            "words": "w",
        },
        [(asks.WANTS, "buttons on the page that look like buttons", 0)],
    )

    def found(text: str) -> None:
        ok, _said, _fixes = st.record_found(
            tmp_path, "m-1", 2, 2, "ana", order="not-in-order", found=text, fix="get it on the page"
        )
        assert ok

    found("My change is approved by two colleagues and waits on a pass only I could give.")
    ana, ben = fab.agents["ana"], fab.agents["ben"]
    (tmp_path / "ana").mkdir(exist_ok=True)

    def go() -> None:
        """Ana finishes going on with it, and enough time passes for another go."""
        live = st.of(tmp_path, "m-1")
        st.check_of(live, 2, 2).pop("went_on_at", None)
        st.save(tmp_path, {"m-1": live})
        for t in ana.task_queue.tasks:
            if t.description.startswith(asks.GO_ON_MARK) and t.status != "done":
                t.status = "done"
                fab._record_done(ana, t)

    def hand_on() -> int:
        return asyncio.run(fab._hand_on_what_stands_still(lead, mission))

    # Her text says how a thing that waits only because it is hers gets through.
    assert fab._keep_asks_moving(mission, st.of(tmp_path, "m-1")) == 1
    first = _descriptions(fab, "ana")[-1]
    assert first.startswith("Go on without the answer 2.2:")
    assert "If it waits only because it is yours" in first and "keep the passing" in first
    # Gone on with twice, nobody is asked anything: it is hers.
    go()
    assert fab._keep_asks_moving(mission, st.of(tmp_path, "m-1")) == 1
    go()
    assert hand_on() == 0 and not asked
    assert fab._keep_asks_moving(mission, st.of(tmp_path, "m-1")) == 1
    go()
    # Three times: the lead is asked whether it is moving, from what each go found.
    check = st.check_of(st.of(tmp_path, "m-1"), 2, 2)
    assert fab._goes_on(ana, 2, 2, check) == asks.GO_ON_PASS
    assert hand_on() == 0
    put = asked[-1]
    assert "Ana has it, has gone on with it 3 times, and it is not there yet." in put
    assert '- now: "My change is approved by two colleagues and waits on a pass' in put
    assert put.rstrip().endswith("NEARER or WHERE IT WAS")
    # Nearer, it stays hers, and the lead is not asked again until something new is found.
    assert st.check_of(st.of(tmp_path, "m-1"), 2, 2)["who"] == "ana"
    count = len(asked)
    assert hand_on() == 0 and len(asked) == count
    # Found again where it was, she is asked again, and now it changes hands:
    # to a member who does the work, before the lead who steers it.
    found("Nothing has changed: it still waits on the pass that only I could give to it.")
    said = iter(["WHERE IT WAS", "NEARER"])

    async def wavering(agent, prompt: str, system: str, *, quick: bool = False) -> str:
        asked.append(prompt)
        return next(said)

    steady = fab._ponder_as
    fab._ponder_as = wavering
    # Said to be where it was once and nearer once, it stays.
    assert hand_on() == 0 and len(asked) == count + 2
    fab._ponder_as = steady
    assert st.check_of(st.of(tmp_path, "m-1"), 2, 2)["who"] == "ana"
    # A colleague's weighing of what she put there is not her standing still.
    ok, _said, _fixes = st.record_found(
        tmp_path,
        "m-1",
        2,
        2,
        "lead",
        order="not-in-order",
        found="lead weighed what ana said was there, and it is not yet what was asked for.",
        fix="make the buttons filled",
    )
    assert ok and hand_on() == 0 and len(asked) == count + 2
    found("Still nothing new: it waits, as before, on the pass that only I could give it.")
    answers["Is it coming nearer in Ana's hands"] = "**WHERE IT WAS**"
    count = len(asked)
    assert hand_on() == 1 and len(asked) == count + 2
    assert "waits on a pass only I could give" in asked[-1]  # what an earlier go found
    check = st.check_of(st.of(tmp_path, "m-1"), 2, 2)
    assert check["who"] == "ben" and check["passed"][0]["from"] == "ana"
    handed = _descriptions(fab, "ben")[-1]
    assert handed.startswith("Go on without the answer 2.2:")
    assert "It stood still in Ana's hands through 3 goes, and is yours now." in handed
    assert "it waits, as before, on the pass that only I could give it" in handed
    assert "a yes that Ana cannot give to Ana's own work, Ana can give to yours" in handed
    # In its new hands the count starts again, and it does not go back to who had it.
    assert fab._goes_on(ben, 2, 2, check) == 0 and hand_on() == 0
    team = fab._mission_team(mission)
    assert fab._other_hands(team, check, lead="lead").id == "lead"
    check["passed"].append({"from": "ben"})
    check["who"] = "lead"
    assert fab._other_hands(team, check, lead="lead") is None
    assert asks.parse_still("no idea") is None and asks.parse_still("Nearer.") is False


def test_a_mind_at_work_is_shown_the_head_of_its_list_and_how_much_more_there_is(
    tmp_path: Path,
) -> None:
    """Mini-2, 15 December 2026: 231 open items, each cut to 420 characters,
    were 27,000 of the 109,000 characters a member read to do one piece of work."""
    from cortiva.core.agent import PLAN_VIEW_AT_WORK, Agent, plan_in_view

    lines = ["# ana — Plan", ""]
    for i in range(1, 61):
        lines.append(f"- [ ] Open piece of work number {i} " + "with its wording " * 12)
        if i == 3:
            lines.append("  - [ ] a step under number 3 still to do")
            lines.append("  - [x] a step under number 3 already done")
        if i == 40:
            lines.append("  - [ ] a step under number 40 still to do")
        if i % 10 == 0:
            lines.append(f"- [x] Finished piece of work beside number {i}")
    plan = "\n".join(lines) + "\n"

    whole = plan_in_view(plan)
    head = plan_in_view(plan, open_limit=PLAN_VIEW_AT_WORK)
    assert len(whole) > 2 * len(head) and len(head) < 6000
    # The head of the list in its order, with what is open under each.
    assert "number 1 " in head and f"number {PLAN_VIEW_AT_WORK} " in head
    assert "a step under number 3 still to do" in head and "already done" not in head
    # Further down: counted, with nothing of it or under it shown.
    assert f"Open piece of work number {PLAN_VIEW_AT_WORK + 1} " not in head
    assert "Open piece of work number 40 " not in head and "a step under number 40" not in head
    assert f"… and {60 - PLAN_VIEW_AT_WORK} more open, further down your list" in head
    assert "Last closed (1 earlier ones are in your record of work done):" in head
    # A short list is shown whole, and nothing is said of more.
    short = "# ana — Plan\n\n- [ ] one\n- [ ] two\n"
    assert plan_in_view(short, open_limit=PLAN_VIEW_AT_WORK) == plan_in_view(short)
    # Asked to write the list again, a mind still has all of it: what it leaves out is dropped.
    assert "number 60 " in whole and "more open, further down" not in whole

    agent = Agent(id="ana", directory=tmp_path / "ana")
    agent.ensure_workspace()
    agent.write_identity("plan", plan)
    assert agent.plan_in_view(open_limit=PLAN_VIEW_AT_WORK) == head
    assert agent.read_all_identity()["plan"] == whole
