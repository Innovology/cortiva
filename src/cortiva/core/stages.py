"""The way to a mission's end, stage by stage, held by whoever leads it.

A mission names an end. The end does not come about in one step: a ledger
closes because documents arrived, were entered and were reconciled; a
stranger becomes a customer because they found the business, read
something that was for them, saw what to do next and did it. Whatever is
brought to a stage that is not in order is lost there, so what a business
already has is put in order before more is brought to it.

Nothing asked a lead to think that through. A lead was asked once, as a
line on a checklist, to declare the number they were judged by and what
drives it. One answered that the leads a website captures are driven by
how punctually the executives keep their commitments, and was never asked
again. When the mission then stood still, every member was asked,
separately, for a first step, a bold idea and a wild one for reaching
people, and told that what already answered needed no more testing. In
the fortnight that followed the team finished 3,320 pieces of work: about
870 on the plumbing behind the form, 565 on new things to catch or fetch
people, and 8 that so much as mention how the site is found, how a page
meets a visitor or whether what is published suits who reads it; none of
the 8 looked at what was there. All that while every page but one carried
the same title and the same description, the front page described a
different business from the rest, a browser a year old was refused at the
door, and a visit ran to one page (Mini-2, 19 Nov to 3 Dec 2026).

So the one who leads a mission is asked to lay out the way to its end:

1. walking backwards from the end, the stages something passes through to
   get there, as things that happen in the world and not tasks for a team;
2. for each stage, whether it is the business's own to change, how anyone
   could tell how well it does, what is known of it today, and the plain
   checks a seasoned person would make of what already exists there;
3. who on the team makes each check.

Members look at the real thing and record what they found. What a lead
believed about a stage stays marked as belief until someone has looked.
The lead then steers from what was found: where the work goes first, who
is turned to it, what is checked next, and what can truthfully be said to
whoever set the mission. A team standing still is steered by its lead
before anyone is asked for new ideas.

A fault mended by one member often cannot reach the real thing until
another has said yes to it. The first day a team worked this way it made
21 checks, found nine faults and had thirteen mended and waiting within
five hours, and one of the thirteen reached the real thing. The one
member whose yes every change needed spent those hours on their own
checks and their own mending, while "Yuki to approve PR #429" sat in the
queue of the member who had asked, as that member's work (Mini-2, 3 Dec
2026). So what waits on a yes is recorded as that: a teammate has it as
their next work, ahead of what they would start, and someone outside the
team is kept on the page for the lead to carry.

Nothing here knows what any stage is. The stages, the checks and the
verdicts are the team's own; this module holds the questions, keeps the
answers and shows them back.

File, beside the agent directories: ``.mission_stages.json``.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

STAGES_FILE = ".mission_stages.json"

CHECK_MARK = "Check what is already there"
FIX_MARK = "Put in order"
STEER_MARK = "Steering"
YES_MARK = "Waits on your yes"

MIN_STAGES = 3
MAX_STAGES = 7
MAX_CHECKS = 5
MAX_FIXES = 3
MAX_OWN = 3
MAX_NEEDS = 3
# An ask is kept whole: its last clause is as likely to be the point as its first.
NEED_KEPT = 600
# The same yes is asked of the same person again no sooner than this.
ASK_AGAIN_H = 3.0
# Something a member said waits on someone outside the team stays on the
# page this long after it was last said.
WAIT_KEPT_H = 48.0
# The lead looks again this long after the last look, sooner when the
# team has found something new.
REVIEW_EVERY_H = 24.0
REVIEW_AFTER_FOUND_H = 2.0

ORDERS = {
    "in-order": "in order",
    "not-in-order": "not in order",
    "could-not-tell": "could not tell",
}

PAIRED = (
    "Whatever waits on someone outside the team is paired with something that does not: "
    "for each thing only they can do, there is something toward the same end the team "
    "can do itself, with what it holds. More of what already works, or a better version "
    "of what is there, counts."
)

PRINCIPLE = (
    "What is already there is put in order before more is brought to it: whatever "
    "arrives at a stage that is not in order is lost there."
)

# A lead wrote down, for the stage where people find the business, exactly
# where arrivals could be counted, and believed the count NOT KNOWN. None of
# the twenty checks she then named took the count; a day of checks and
# mending went by without anyone reading who had come (Mini-2, 3 Dec 2026).
READING = (
    "The first CHECK of a stage takes the reading named under READ: how much reaches "
    "this stage today, of what kind and from where. What nobody has counted, nobody "
    "can tell is better."
)

FINISH = (
    "What one of you has finished and another has yet to say yes to is nearer the end "
    "than anything not yet started: it comes first."
)

SYSTEM = "You lead a working team. Answer in the form asked for and nothing else."


# ----------------------------------------------------------------------
# Kept
# ----------------------------------------------------------------------


def load(agents_dir: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads((Path(agents_dir) / STAGES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict) and v.get("stages")}


def save(agents_dir: Path, records: dict[str, dict[str, Any]]) -> None:
    path = Path(agents_dir) / STAGES_FILE
    try:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(records, indent=1), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def of(agents_dir: Path, mission_id: str) -> dict[str, Any] | None:
    return load(agents_dir).get(str(mission_id))


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def _lines(answer: str) -> list[tuple[str, str]]:
    """(KEY, what was said) for each line of an answer written on lines."""
    out: list[tuple[str, str]] = []
    for raw in (answer or "").splitlines():
        line = raw.strip().lstrip("*-• ").strip()
        head, sep, rest = line.partition(":")
        key = head.strip().strip("*").upper()
        said = rest.strip().strip("*").strip()
        if sep and key and said and len(key) <= 12:
            out.append((key, said))
    return out


def _mission_line(mission: dict[str, Any]) -> str:
    why = str(mission.get("why") or "").strip()
    return (
        f"The mission: {str(mission.get('title') or '').strip()}. "
        f"{str(mission.get('intent') or '').strip()}" + (f"\nWhy it matters: {why}" if why else "")
    )


# ----------------------------------------------------------------------
# 1. The stages
# ----------------------------------------------------------------------


def stages_prompt(mission: dict[str, Any], have: str = "") -> str:
    """First ask of the lead: the stages, walked backwards from the end."""
    parts = [_mission_line(mission)]
    if have.strip():
        parts.append(f"What your business already has:\n{have.strip()}")
    parts.append(
        "The end does not come about in one step. Something has to happen at the end, and "
        "for it to happen other things have to have happened first, each needing the one "
        "before it. Start at the end and walk backwards. What happens last, and who or "
        "what does it? What has to have happened just before that? And before that? Go on "
        "until you reach the very first thing: the first moment the people or things this "
        "depends on meet your business at all.\n"
        "Then write the stages forwards, the first one first and the end last. Each stage "
        "is something that happens out in the world, to or by the people or things the "
        "mission depends on. It is not a task for your team and it names no tool. Between "
        "four and seven stages, with no gap that someone could fall through.\n"
        "The end is the mission's own: what it asks for and no further. What follows "
        "once the mission is reached belongs to whoever set it.\n"
        "Answer on these lines and nothing else:\n"
        "END: <what happens at the end the mission asks for, and who or what does it>\n"
        "STAGE: <the first stage, in a few words>\n"
        "STAGE: <the next stage>\n"
        "and so on, one STAGE line for each."
    )
    return "\n\n".join(parts)


def parse_stages(answer: str) -> tuple[str, list[str]]:
    """(the end, the stages in order). No stages when too few were named."""
    end = ""
    stages: list[str] = []
    for key, said in _lines(answer):
        if key == "END" and not end:
            end = said[:300]
        elif key.startswith("STAGE") and len(said) >= 6:
            name = re.sub(r"^\d+[.)]\s*", "", said)[:160]
            if name.lower() not in {s.lower() for s in stages}:
                stages.append(name)
    if len(stages) < MIN_STAGES:
        return end, []
    return end, stages[:MAX_STAGES]


# ----------------------------------------------------------------------
# 2. Each stage
# ----------------------------------------------------------------------


def stage_prompt(
    mission: dict[str, Any], stages: list[str], n: int, have: str = "", numbers: str = ""
) -> str:
    """Second ask, once for each stage: one stage thought about by itself."""
    listed = "\n".join(f"{i}. {s}" for i, s in enumerate(stages, 1))
    parts = [
        _mission_line(mission),
        f"The stages on the way to the end, in order:\n{listed}",
        f"The stage to think about now is stage {n}: {stages[n - 1]}",
    ]
    if have.strip():
        parts.append(f"What your business already has:\n{have.strip()}")
    if numbers.strip():
        parts.append(f"What the system reads today:\n{numbers.strip()}")
    parts.append(
        "Think about this one stage and no other.\n"
        "Answer on these lines and nothing else:\n"
        "OURS: <YES if this stage happens on something your business owns, that your team "
        "can change with its own hands; NO if it happens somewhere your team cannot change>\n"
        "READ: <how anyone could tell how well this stage is doing today: what would be "
        "counted or looked at, and where>\n"
        "KNOWN: <what is known of it today, with the figure and where the figure is from; "
        "if nothing above says, write NOT KNOWN and do not guess>\n"
        "CHECK: <one ordinary thing a seasoned person in this kind of work would check is "
        "in order at this stage>\n"
        "CHECK: <another>\n"
        "OWN: <something your team could do itself, with what it holds and waiting on "
        "nobody, that would make this stage do better: more of what already works there, "
        "or a better version of what is there>\n"
        f"Give up to {MAX_OWN} OWN lines, and up to {MAX_CHECKS} CHECK lines, the plain and dull ones first: the things "
        f"anyone experienced looks at before doing anything clever. {READING} A check looks at what "
        "already exists, the way the people it is for meet it. It builds nothing new and "
        "enters nothing: no trial entry, and nothing made by the team to stand in for the "
        "people the stage is about. Name only checks a member of your team could make "
        "today with what the team holds."
    )
    return "\n\n".join(parts)


def parse_stage(answer: str) -> tuple[bool | None, str, str, list[str], list[str]]:
    """(ours, how it is read, what is known, the checks, what the team could
    itself do to make the stage do better)."""
    ours: bool | None = None
    read = known = ""
    checks: list[str] = []
    own: list[str] = []
    for key, said in _lines(answer):
        if key == "OURS" and ours is None:
            word = (said.upper().lstrip("<").split() or [""])[0].strip(".,;:")
            ours = True if word == "YES" else False if word == "NO" else None
        elif key == "READ" and not read:
            read = said[:300]
        elif key == "KNOWN" and not known:
            known = said[:300]
        elif key.startswith("CHECK") and len(said) >= 8:
            check = re.sub(r"^\d+[.)]\s*", "", said)[:240]
            if check.lower() not in {c.lower() for c in checks}:
                checks.append(check)
        elif key == "OWN" and len(said) >= 8 and not said.upper().startswith("NONE"):
            if said[:240].lower() not in {o.lower() for o in own}:
                own.append(said[:240])
    return ours, read, known, checks[:MAX_CHECKS], own[:MAX_OWN]


# ----------------------------------------------------------------------
# 3. Who makes each check
# ----------------------------------------------------------------------


def _team_listed(team: list[tuple[str, str, str]]) -> str:
    return "\n".join(
        f"- {aid}" + (f" ({', '.join(x for x in (name, role) if x)})" if name or role else "")
        for aid, name, role in team
    )


def give_prompt(
    mission: dict[str, Any],
    stage: dict[str, Any],
    team: list[tuple[str, str, str]],
    holding: dict[str, int] | None = None,
) -> str:
    """Third ask, once for each stage: each of its checks given to a member.

    Asked for every stage at once, and told that nobody was to hold more
    than three of twenty checks among four members, a lead answered nothing
    at all (Mini-2, 3 Dec 2026). ``holding`` is how many each member has
    been given at the stages before."""
    checks = "\n".join(f"{c['k']}. {c['check']}" for c in stage.get("checks") or [])
    parts = [
        _mission_line(mission),
        f"Your team:\n{_team_listed(team)}",
        f"Stage {stage['n']}: {stage['name']}\nThe checks to be made at it:\n{checks}",
    ]
    if holding and any(holding.values()):
        tally = ", ".join(f"{aid} {holding.get(aid, 0)}" for aid, _n, _r in team)
        parts.append(f"Checks already given at the stages before this one: {tally}.")
    parts.append(
        f"{PRINCIPLE} These checks look at what already exists and change nothing, so "
        "they can all be made at once. Give each to one member: to whoever's craft is "
        "nearest it. Spread the work, so that nobody stands idle while another holds a "
        "pile. You steer; give yourself one only if it is yours alone to make.\n"
        "Answer one line for each check and nothing else:\n"
        "GIVE: <the check's number> | <the member>"
    )
    return "\n\n".join(parts)


def parse_give(answer: str) -> list[tuple[int, str]]:
    """(check, the member as named) for each check given."""
    out: list[tuple[int, str]] = []
    for key, said in _lines(answer):
        if key != "GIVE":
            continue
        ref, _, who = said.partition("|")
        found = re.findall(r"\d+", ref)
        who = who.strip().strip("<>").split("(")[0].strip()
        if found and who:
            # "2.1" and "1" both name the check: the last number is it.
            out.append((int(found[-1]), who))
    return out


def lay_out(
    mission: dict[str, Any],
    lead: str,
    end: str,
    stages: list[tuple[str, bool | None, str, str, list[str], list[str]]],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The record, from the lead's answers: (name, ours, read, known, checks,
    what the team could itself do) for each stage in order."""
    return {
        "mission_id": str(mission["mission_id"]),
        "title": str(mission.get("title") or ""),
        "lead": lead,
        "at": _now(now).isoformat(),
        "end": end,
        "stages": [
            {
                "n": n,
                "name": name,
                "ours": ours,
                "read": read,
                "known": known,
                "own": list(own),
                "checks": [
                    {"k": k, "check": check, "who": "", "order": "", "found": "", "fixes": []}
                    for k, check in enumerate(checks, 1)
                ],
            }
            for n, (name, ours, read, known, checks, own) in enumerate(stages, 1)
        ],
        "waits": [],
        "ready": False,
        "focus": 0,
        "why": "",
        "say": "",
        "reviewed_at": "",
        "found_at": "",
        "later": [],
    }


def stage_of(record: dict[str, Any], n: int) -> dict[str, Any] | None:
    return next((s for s in record.get("stages") or [] if int(s.get("n") or 0) == int(n)), None)


def check_of(record: dict[str, Any], n: int, k: int) -> dict[str, Any] | None:
    stage = stage_of(record, n)
    if stage is None:
        return None
    return next((c for c in stage.get("checks") or [] if int(c.get("k") or 0) == int(k)), None)


def give(record: dict[str, Any], n: int, k: int, who: str) -> bool:
    check = check_of(record, n, k)
    if check is None or not who:
        return False
    check["who"] = who
    return True


def add_check(
    record: dict[str, Any], n: int, text: str, who: str, *, ask: int = 0
) -> dict[str, Any] | None:
    """A check the lead asks for later, or asks to be made again. ``ask``
    is the number of something the mission's setter asked for, when the
    check is whether that is there to be seen: one check for each."""
    stage = stage_of(record, n)
    text = " ".join(str(text or "").split())[: 520 if ask else 240]
    if stage is None or len(text) < 8:
        return None
    if ask:
        held = next(
            (
                c
                for st in record.get("stages") or []
                for c in st.get("checks") or []
                if int(c.get("ask") or 0) == int(ask)
            ),
            None,
        )
        if held is not None:
            if held.get("order") != "in order":
                held["who"] = who
            return held
    checks: list[dict[str, Any]] = stage.setdefault("checks", [])
    same = next((c for c in checks if str(c.get("check")).lower() == text.lower()), None)
    if same is not None:
        same.update({"who": who, "order": "", "again": True})
        return same
    new = {
        "k": max((int(c.get("k") or 0) for c in checks), default=0) + 1,
        "check": text,
        "who": who,
        "order": "",
        "found": "",
        "fixes": [],
    }
    if ask:
        new["ask"] = int(ask)
    checks.append(new)
    return new


def _wait_key(row: dict[str, Any]) -> str:
    said = f"{_norm(str(row.get('who')))}|{re.sub(r'[^a-z0-9]+', '', str(row.get('what')).lower())}"
    return "w" + hashlib.sha1(said.encode("utf-8")).hexdigest()[:10]  # noqa: S324 - a name


def standing_waits(record: dict[str, Any]) -> list[tuple[str, str]]:
    """(a name for it, a line about it) for each thing the team says it
    waits on from someone outside it."""
    out: list[tuple[str, str]] = []
    for w in _waits_standing(record):
        if isinstance(w, dict) and str(w.get("what") or "").strip():
            out.append(
                (_wait_key(w), f"waits on {_short(w.get('who'), 60)}: {_short(w.get('what'), 220)}")
            )
    return out


def note_waits(agents_dir: Path, mission_id: str, notes: dict[str, str]) -> int:
    """Write beside each of these waits why it is not to be asked for
    again. The wait is kept: whoever reads the page sees both what the team
    said it waited on and what was said about it. Returns how many."""
    records = load(agents_dir)
    record = records.get(str(mission_id))
    if record is None or not notes:
        return 0
    done = 0
    for w in record.get("waits") or []:
        if isinstance(w, dict) and _wait_key(w) in notes and not w.get("stopped"):
            w["stopped"] = notes[_wait_key(w)][:300]
            done += 1
    if done:
        save(agents_dir, records)
    return done


def not_taken_up(
    agents_dir: Path, mission_id: str, who: str, told: str, why: str, *, now: datetime | None = None
) -> None:
    """Keep, for the lead's next look, what a member did not take up and
    why: the last few."""
    records = load(agents_dir)
    record = records.get(str(mission_id))
    if record is None:
        return
    rows: list[dict[str, str]] = record.setdefault("not_taken_up", [])
    rows.append(
        {
            "who": who,
            "told": _short(told, 200),
            "why": _short(why, 260),
            "at": _now(now).isoformat(),
        }
    )
    del rows[:-4]
    save(agents_dir, records)


def forget_steer(agents_dir: Path, mission_id: str) -> None:
    """The way is not what it was when the lead last said where it stood:
    what she said then is not said again as it was."""
    records = load(agents_dir)
    record = records.get(str(mission_id))
    if record is not None and (record.get("why") or record.get("say")):
        record["why"] = ""
        record["say"] = ""
        save(agents_dir, records)


def went_on(
    agents_dir: Path, mission_id: str, n: int, k: int, *, now: datetime | None = None
) -> None:
    """Going on with a check was put in its member's hands just now. What
    it was found to be before this go is kept, a few goes back: whether it
    is moving shows in how that changes."""
    records = load(agents_dir)
    check = check_of(records.get(str(mission_id)) or {}, n, k)
    if check is not None:
        stamp = _now(now).isoformat()
        check["went_on_at"] = stamp
        gone: list[dict[str, str]] = check.setdefault("gone", [])
        found = _short(check.get("found"), 260)
        if found and (not gone or gone[-1].get("found") != found):
            gone.append({"at": str(check.get("at") or stamp), "found": found})
            del gone[:-4]
        save(agents_dir, records)


def still_asked(agents_dir: Path, mission_id: str, n: int, k: int, *, mark: bool = False) -> bool:
    """Whether a check has been held up for being where it was since it was
    last found. ``mark`` records that it now has."""
    records = load(agents_dir)
    check = check_of(records.get(str(mission_id)) or {}, n, k)
    if check is None:
        return True
    seen = f"{check.get('who')}|{check.get('at')}"
    if check.get("still_asked") == seen:
        return True
    if mark:
        check["still_asked"] = seen
        save(agents_dir, records)
    return False


def pass_on(
    agents_dir: Path, mission_id: str, n: int, k: int, to: str, *, now: datetime | None = None
) -> dict[str, Any] | None:
    """A check that stands for something asked for changes hands: it has
    stood still in one member's, and a colleague takes it up. Returns the
    check, with who had it and what they last found kept on it."""
    records = load(agents_dir)
    check = check_of(records.get(str(mission_id)) or {}, n, k)
    if (
        check is None
        or not to
        or check.get("who") == to
        or check.get("order") in ("in order", "set aside")
    ):
        return None
    stamp = _now(now).isoformat()
    check.setdefault("passed", []).append(
        {"from": str(check.get("who") or ""), "at": stamp, "found": _short(check.get("found"), 320)}
    )
    check["who"] = to
    check.pop("gone", None)
    save(agents_dir, records)
    return check


def standing_still(
    record: dict[str, Any], every_h: float, *, now: datetime | None = None
) -> list[tuple[int, int, dict[str, Any]]]:
    """(stage, check number, the check) for each check that stands for
    something asked for, is not in order, and was not put back in its
    member's hands in the last ``every_h`` hours."""
    moment = _now(now)
    out: list[tuple[int, int, dict[str, Any]]] = []
    for st in record.get("stages") or []:
        for c in st.get("checks") or []:
            if not c.get("ask") or c.get("order") not in ("not in order", "could not tell"):
                continue
            since = _hours_since(str(c.get("went_on_at") or ""), moment)
            if since is not None and since < every_h:
                continue
            out.append((int(st["n"]), int(c["k"]), c))
    return out


def open_checks(record: dict[str, Any]) -> list[tuple[str, str]]:
    """('4.7', a line about it) for each check that is not in order or not
    yet looked at, and does not itself stand for something asked for: what
    a stop may have to be weighed against."""
    out: list[tuple[str, str]] = []
    for st in record.get("stages") or []:
        for c in st.get("checks") or []:
            if c.get("ask") or c.get("order") in ("in order", "set aside"):
                continue
            key = f"{st['n']}.{c['k']}"
            found = f" — last found: {_short(c.get('found'), 150)}" if c.get("found") else ""
            out.append((key, f"{key} {_short(c.get('check'), 170)}{found}"))
    return out


def ask_checks(record: dict[str, Any]) -> dict[int, str]:
    """Who is seeing to each thing the setter asked for, by its number."""
    out: dict[int, str] = {}
    for st in record.get("stages") or []:
        for c in st.get("checks") or []:
            n = int(c.get("ask") or 0)
            if not n:
                continue
            where = f"check {st['n']}.{c['k']}"
            if not c.get("order"):
                out[n] = f"{c.get('who')} is to see to it ({where}, not looked at yet)"
            else:
                out[n] = (
                    f"{c.get('by') or c.get('who')} looked {_when(str(c.get('at') or ''))} "
                    f"({where}): {str(c['order']).upper()}. {str(c.get('found'))[:200]}"
                )
    return out


def set_aside(
    agents_dir: Path,
    mission_id: str,
    pairs: list[tuple[int, int]],
    why: str,
    *,
    now: datetime | None = None,
) -> list[tuple[int, int]]:
    """Checks that get no more work because whoever set the mission said to
    stop what they are about. What was waited on for them is waited on no
    longer, and nor is anything a member said they could not do without:
    that is said again if it is still so."""
    records = load(agents_dir)
    record = records.get(str(mission_id))
    if record is None:
        return []
    done: list[tuple[int, int]] = []
    for n, k in pairs:
        check = check_of(record, n, k)
        if check is None or check.get("order") in ("in order", "set aside"):
            continue
        check.update(
            {
                "order": "set aside",
                "aside": " ".join(str(why or "").split())[:200],
                "fixes": [],
                "at": _now(now).isoformat(),
            }
        )
        check.pop("needs", None)
        check.pop("again", None)
        done.append((int(n), int(k)))
    if done:
        record["waits"] = [
            w
            for w in record.get("waits") or []
            if isinstance(w, dict)
            and not w.get("by")
            or (isinstance(w, dict) and w.get("n") and (w.get("n"), w.get("k")) not in done)
        ]
        save(agents_dir, records)
    return done


def check_text(record: dict[str, Any], n: int, k: int, lead_name: str = "") -> str:
    """The task that has a member make one check.

    What goes under --fix is the member's own work, to be done now. Asked
    for "what should be put right", a CTO's hands listed what only the
    mission's setter could do and what could only follow it ("set the two
    keys", "once the keys are set, re-read"), and each line was made into a
    session of its own that looked and left: 11 of her 14 such sessions in
    an afternoon used two tools or fewer. Put the same check and the same
    readings, the frontier model named something to do "after the
    redeploy" twice in three as the task was worded, and not once in three
    as it is worded now (Mini-2, 15 Dec 2026)."""
    stage = stage_of(record, n) or {}
    check = check_of(record, n, k) or {}
    asks = f" {lead_name} asks this of you." if lead_name else ""
    if check.get("ask"):
        asks += (
            " Whoever set the mission asked for this themselves: it is in order only when "
            "they would see it done, and a reply to them is not that. Where it is not "
            "there, name under --fix what you will make or change so that it is."
        )
    # What it is comes first: a piece of work is known by its first words.
    return (
        f"{CHECK_MARK} {n}.{k}: {check.get('check')}. This is stage {n} "
        f"({stage.get('name')}) on the way to the end of '{record.get('title')}'.{asks} "
        "Look at the real thing as it is today, the way the "
        "people it is for meet it, and at what it records about them. Change nothing and "
        "enter nothing: an entry of your own is not one of theirs. "
        "Then record what you saw: "
        f"`cortiva stage found --mission {record.get('mission_id')} --stage {n} --check {k} "
        '--order <in-order|not-in-order|could-not-tell> --found "<what you saw, with '
        'figures, and where each is from>" --fix "<what you will now put right yourself, the '
        'costliest fault first; a semicolon between each>"`. Write only what you saw. Leave '
        "out --fix where there is nothing you can put right today. Each thing under --fix "
        "becomes a piece of your own work at once, so it is something you can do now with "
        "what your team holds: not what someone else must do, and not what can only be done "
        "once they have. What only someone else can do "
        'or say yes to goes under `--needs "<who>: <what, and where it is>"`, with one '
        "thing beside it under --fix that the team can do itself toward the same end: more "
        "of what already works for the people the mission depends on, or a better version "
        "of what is there."
    )


def fix_text(record: dict[str, Any], n: int, k: int, fix: str) -> str:
    """The task that has the member who found a fault put it right.

    The harm is shown before anything is changed. A site took every post
    with no spam check configured and told real ones from tests by what
    they said. Its team held the unconfigured check as a fault on four
    checks, asked the mission's setter for the keys more than a dozen
    times, and its lead told him no real lead could be told apart until he
    set them. Told to put the fault right, a member's hands wrote a change
    that put "this form is temporarily unavailable" on all three live
    forms. A colleague approved it and the product owner wrote that
    visitors' payloads were being dropped. Given the same task read-only,
    the frontier model designed that change twice in two as the task was
    worded. With these sentences it followed a post through the code three
    times in three, recorded that no visitor was blocked, changed nothing
    and put the choice to the setter (Mini-2, 15 Dec 2026)."""
    stage = stage_of(record, n) or {}
    check = check_of(record, n, k) or {}
    return (
        f"{FIX_MARK} {n}.{k}: {fix}. You found this at stage {n} ({stage.get('name')}) of "
        f"'{record.get('title')}' when you checked \"{str(check.get('check'))[:160]}\". "
        "Before you change anything, show the fault doing harm: follow one real case "
        "through the thing as it runs today and say who is left worse off and where, from "
        "what you see and not from what the check is called. If nobody is, record that and "
        "change nothing: something that works for the people this mission depends on is "
        "not taken away to make a fault show. Whether to take it away is for whoever set "
        "the mission, with `--needs`. Otherwise put it right on the real thing. When your "
        "part is done, look again the way you "
        "looked before and record what now reads differently: `cortiva stage found "
        f"--mission {record.get('mission_id')} --stage {n} --check {k} --order <in-order|"
        'not-in-order> --found "<what you see now>"`. If your part is done and it cannot '
        "reach the real thing without someone else's yes (a review, an approval, a "
        'signature, a setting only they can change), add `--needs "<who>: <what they say '
        'yes to, and where it is>"`: a teammate then has it as their next work, and '
        "someone outside the team is asked by your lead. It waits on them and you do not: "
        "do meanwhile what your team can do itself toward the same end."
    )


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())[:60]


def _refs(text: str) -> frozenset[str]:
    """What an ask points at: the numbers in it. Two asks of one person
    about the same numbered things are one ask, however each is worded."""
    return frozenset(re.findall(r"\d{2,}", str(text or "")))


def parse_needs(text: str) -> list[tuple[str, str]]:
    """(who, what they must say yes to) for each ask of ``--needs``.

    Asks are parted by semicolons, each "who: what". What follows a
    semicolon and names nobody is the rest of the ask before it: it is kept
    with it, not dropped and not made into an ask of its own, and a time of
    day is not a person.

    Two members told their lead that what she was telling the mission's
    setter did not match what they had found. Each reached her cut off in
    mid-sentence, one at a semicolon ("restate the wording as 'zero real
    leads") and one at 300 characters ("...but are not"), and a deadline of
    17:00 was kept as somebody the team waited on. She went on saying it,
    and so did a stronger model put in her seat (Mini-2, 12 to 15 Dec 2026)."""
    out: list[list[str]] = []
    for part in str(text or "").split(";"):
        who, sep, what = part.partition(":")
        who = " ".join(who.split()).strip(" .,-")
        said = " ".join(what.split()).rstrip(".")
        clock = who[-1:].isdigit() and what[:1].isdigit()
        named = bool(sep and who and not clock) and "http" not in who.lower()
        if named and len(who.split()) <= 6 and len(said) >= 8:
            out.append([who[:60], said])
        elif out and part.strip():
            out[-1][1] = f"{out[-1][1]}; {' '.join(part.split()).rstrip('.')}"
    return [(who, what[:NEED_KEPT]) for who, what in out[:MAX_NEEDS]]


def note_need(
    agents_dir: Path,
    mission_id: str,
    n: int,
    k: int,
    who: str,
    what: str,
    by: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Keep on a check whose yes it waits on. True when this is to be put
    to them now: it is new, or it was last put to them a while ago."""
    records = load(agents_dir)
    record = records.get(str(mission_id))
    check = check_of(record, n, k) if record is not None else None
    if check is None or not who.strip() or not what.strip():
        return False
    moment = _now(now)
    needs: list[dict[str, str]] = check.setdefault("needs", [])
    refs, plain = _refs(what), _norm(what)
    for row in needs:
        if str(row.get("who") or "").lower() != who.lower():
            continue
        was = str(row.get("what") or "")
        if (refs and _refs(was) == refs) or (not refs and _norm(was) == plain):
            since = _hours_since(str(row.get("at") or ""), moment)
            if since is not None and since < ASK_AGAIN_H:
                return False
            row.update({"what": what[:NEED_KEPT], "by": by, "at": moment.isoformat()})
            save(agents_dir, records)
            return True
    needs.append({"who": who, "what": what[:NEED_KEPT], "by": by, "at": moment.isoformat()})
    del needs[:-12]
    save(agents_dir, records)
    return True


def yes_text(record: dict[str, Any], n: int, k: int, asker: str, what: str) -> str:
    """The task that puts a colleague's finished work in front of the one
    whose yes it waits on."""
    stage = stage_of(record, n) or {}
    return (
        f"{YES_MARK} {n}.{k}: {what}. {asker} has done their part of putting stage {n} "
        f"({stage.get('name')}) of '{record.get('title')}' in order, and it cannot reach "
        f"the real thing without you. {FINISH} Look at it now, ahead of anything you "
        f"would start. Say yes where it is asked for, or say exactly what has to change "
        f"and tell {asker} in the team's chat. If the yes is not yours to give, tell "
        f"{asker} and your lead whose it is."
    )


def record_found(
    agents_dir: Path,
    mission_id: str,
    n: int,
    k: int,
    by: str,
    *,
    order: str,
    found: str,
    fix: str = "",
    now: datetime | None = None,
) -> tuple[bool, str, list[str]]:
    """Record what a member saw when they made a check. Returns the faults
    to put right, the costliest first."""
    records = load(agents_dir)
    record = records.get(str(mission_id))
    if record is None:
        return False, f"no way to the end is laid out for mission '{mission_id}'", []
    check = check_of(record, n, k)
    if check is None:
        return False, f"there is no check {n}.{k} (see `cortiva stage list`)", []
    verdict = ORDERS.get(str(order or "").strip().lower().replace(" ", "-").replace("_", "-"))
    if verdict is None:
        return False, f"--order must be one of: {', '.join(ORDERS)}", []
    if check.get("order") == "set aside":
        return (
            False,
            (
                f"check {n}.{k} is set aside and gets no more work: {check.get('aside')}. "
                "Put your time into what is still asked for (`cortiva stage list`)"
            ),
            [],
        )
    found = " ".join(str(found or "").split())
    if len(found) < 30:
        return False, "say what you saw, with figures and where each is from", []
    fixes = [f.strip().rstrip(".") for f in str(fix or "").split(";")]
    fixes = [f[:300] for f in fixes if len(f) >= 8][:MAX_FIXES]
    if verdict == "in order":
        fixes = []
    stamp = _now(now).isoformat()
    check.update({"order": verdict, "found": found[:900], "fixes": fixes, "at": stamp, "by": by})
    check.pop("again", None)
    if verdict == "in order":
        check.pop("needs", None)
        record["waits"] = [
            w
            for w in record.get("waits") or []
            if not (isinstance(w, dict) and (w.get("n"), w.get("k")) == (int(n), int(k)))
        ]
    record["found_at"] = stamp
    save(agents_dir, records)
    return True, verdict, fixes


# ----------------------------------------------------------------------
# 4. Steering
# ----------------------------------------------------------------------


def _hours_since(iso: str, now: datetime) -> float | None:
    try:
        then = datetime.fromisoformat(str(iso))
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return (now - then).total_seconds() / 3600.0


def review_due(record: dict[str, Any], *, now: datetime | None = None, asked_at: str = "") -> bool:
    """Whether the lead should look again: whoever set the mission has
    asked for something since she last did, something new was found a
    while ago, or a day has gone by."""
    now = _now(now)
    since = _hours_since(str(record.get("reviewed_at") or record.get("at") or ""), now)
    if since is None:
        return True
    if since >= REVIEW_EVERY_H:
        return True
    found = _hours_since(str(record.get("found_at") or ""), now)
    reviewed = str(record.get("reviewed_at") or record.get("at") or "")
    if asked_at and str(asked_at) > reviewed:
        return True
    new = bool(record.get("found_at")) and str(record.get("found_at")) > reviewed
    return new and found is not None and since >= REVIEW_AFTER_FOUND_H


def _when(iso: str) -> str:
    try:
        return datetime.fromisoformat(str(iso)).strftime("%-d %b %H:%M")
    except ValueError:
        return ""


# How much of the team's page goes in front of a mind. Written out whole,
# with every finding and every ask of a colleague ever made, the page ran
# to 72,000 characters and was in every member's every piece of work
# (Mini-2, 7 Dec 2026): what is in order is a number, what is not is a
# line, and a member's own findings are theirs to read in full.
PAGE_FOUND = 200
PAGE_OWN_FOUND = 320
# The lead, steering, is given more of each finding, and what her team has
# put to her. A session opens a finding with when and where it looked; at 200
# characters four findings that the form took every post read on her page as
# "NOT IN ORDER ... the keys are still not set", and for three days she
# steered, and told the mission's setter, that it took none (Mini-2, 12 to
# 15 Dec 2026).
PAGE_STEER_FOUND = 600
PAGE_PUT_TO = 8
PAGE_FAULTS = 5
PAGE_OWN_FAULTS = 8
PAGE_NEEDS = 2
PAGE_WAITS = 5
# A member's own page, the whole way through: this many checks are told in a
# line each. Bounded for each stage and not for the page, it reached 34,000
# characters with three stages open, and went whole into every thought and
# every work session of five members (Mini-2, 15 Dec 2026).
PAGE_MEMBER_CHECKS = 6
ONE_CHECK = "`cortiva stage list --check <number>` has each"


def _short(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _needs_latest(check: dict[str, Any]) -> list[dict[str, Any]]:
    """The asks of a colleague on a check, the latest to each person."""
    latest: dict[str, dict[str, Any]] = {}
    for need in check.get("needs") or []:
        if isinstance(need, dict):
            latest[_norm(str(need.get("who")))] = need
    return sorted(latest.values(), key=lambda r: str(r.get("at") or ""))


def _needs_shown(check: dict[str, Any]) -> list[dict[str, Any]]:
    """The asks of a colleague still worth showing on a check: the latest
    to each person, a couple at most."""
    return _needs_latest(check)[-PAGE_NEEDS:]


def _waits_on(need: dict[str, Any], member: str) -> bool:
    """Whether a yes is waited for from ``member``: named alone, with what
    they are called beside it, or by an account that carries their name."""
    if not member:
        return False
    who = str(need.get("who") or "")
    return re.search(rf"(?<![a-z0-9]){re.escape(member)}(?![a-z0-9])", who, re.I) is not None


def _told_to(record: dict[str, Any], member: str) -> set[tuple[int, int]]:
    """The checks told in a line each on ``member``'s page. What is theirs
    to look at comes first; then what last touched them, a fault they found
    or a yes waited for from them, the newest first; then the latest anyone
    found where the work goes first, and what others have yet to look at.
    A short way is told whole; of a long one the rest is named by number."""
    focus = int(record.get("focus") or 0)
    to_look: list[tuple[int, int]] = []
    not_theirs: list[tuple[int, int]] = []
    own: list[tuple[str, tuple[int, int]]] = []
    team: list[tuple[str, tuple[int, int]]] = []
    far: list[tuple[str, tuple[int, int]]] = []
    for st in record.get("stages") or []:
        for c in st.get("checks") or []:
            order = c.get("order")
            if order in ("in order", "set aside"):
                continue
            key = (int(st["n"]), int(c["k"]))
            at = str(c.get("at") or "")
            touched = [str(n.get("at") or "") for n in _needs_latest(c) if _waits_on(n, member)]
            if not order:
                if str(c.get("who")) == member:
                    to_look.append(key)
                elif touched:
                    own.append((max(touched), key))
                else:
                    not_theirs.append(key)
                continue
            if member in (str(c.get("who")), str(c.get("by") or "")):
                touched.append(at)
            if touched:
                own.append((max(touched), key))
            elif key[0] == focus:
                team.append((at, key))
            else:
                far.append((at, key))
    ranked = to_look + [k for row in (own, team, far) for _, k in sorted(row, reverse=True)]
    return set((ranked + not_theirs)[:PAGE_MEMBER_CHECKS])


def put_to(record: dict[str, Any], who: str, limit: int = PAGE_PUT_TO) -> str:
    """What the team has put to ``who`` and waits on their answer for, the
    newest first: each ask once, however many checks it was made on, with
    how often and since when. '' when nothing waits on them."""
    rows: dict[str, dict[str, Any]] = {}
    for st in record.get("stages") or []:
        for c in st.get("checks") or []:
            if c.get("order") in ("in order", "set aside"):
                continue
            for need in _needs_latest(c):
                if not _waits_on(need, who):
                    continue
                at = str(need.get("at") or "")
                row = rows.setdefault(_norm(str(need.get("what")))[:40], {"n": 0, "first": at})
                row["n"] += 1
                row["first"] = min(str(row["first"]), at)
                if at >= str(row.get("at") or ""):
                    row.update(
                        at=at,
                        by=need.get("by"),
                        what=need.get("what"),
                        where=f"{st['n']}.{c['k']}",
                    )
    if not rows:
        return ""
    lines = [
        "Put to you by your team, and waiting on your answer (the newest first). Whoever's "
        "yes it waits on is turned to it before anyone starts something new, and that is you:"
    ]
    for row in sorted(rows.values(), key=lambda r: str(r.get("at")), reverse=True)[:limit]:
        again = f", put {row['n']} times since {_when(str(row['first']))}" if row["n"] > 1 else ""
        lines.append(
            f"- {row.get('by')}, {_when(str(row.get('at')))}, at {row.get('where')}{again}: "
            f"{row.get('what')}"
        )
    if len(rows) > limit:
        lines.append(f"- and {len(rows) - limit} asked earlier ({ONE_CHECK})")
    return "\n".join(lines)


def one(record: dict[str, Any], n: int, k: int = 0) -> str:
    """One stage, or one check of it, written out whole."""
    stage = stage_of(record, n)
    if stage is None:
        return ""
    checks = [c for c in stage.get("checks") or [] if not k or int(c.get("k") or 0) == int(k)]
    if k and not checks:
        return ""
    return page({**record, "stages": [{**stage, "checks": checks}]}, full=True, tail=False)


def page(
    record: dict[str, Any],
    *,
    for_member: str = "",
    full: bool = False,
    tail: bool = True,
    steering: bool = False,
) -> str:
    """The way to the end as it stands: what was believed, what was found.
    Held in view: what is in order is named by its number, what is not is
    told in a line. ``full`` writes every finding out whole. For a member
    the page is held short the whole way through: what is theirs and the
    latest where the work goes first are told, the rest is named. ``tail``
    is what follows the stages: the steer, what waits, what is kept.
    ``steering`` is the page the lead steers from: more of each finding,
    and where she last sent the work without the reason she gave for it."""
    lead = str(record.get("lead") or "the lead")
    brief = bool(for_member) and not full
    leads = not for_member or for_member == lead
    told_to = PAGE_STEER_FOUND if steering else PAGE_FOUND
    told = _told_to(record, for_member) if brief else set()
    focus_n = int(record.get("focus") or 0)
    lines = [
        f"## 🧭 The way to the end: {record.get('title')}",
        f"Laid out by {lead}, {_when(str(record.get('at') or ''))}. {PRINCIPLE}",
        f"The end: {record.get('end')}",
        "",
    ]
    more_asked: list[str] = []
    for st in record.get("stages") or []:
        n = int(st["n"])
        ours = st.get("ours")
        whose = "" if ours is None else " (ours to change)" if ours else " (not ours to change)"
        lines.append(f"{st['n']}. **{st['name']}**{whose}")
        looked = [c for c in st.get("checks") or [] if c.get("order")]
        here = {k for sn, k in told if sn == n}
        # On a member's page a stage is opened where something of it is told.
        opened = not brief or bool(here) or n == focus_n
        if st.get("read") and opened:
            lines.append(f"   Read by: {st['read'] if full else _short(st['read'], 200)}")
        if st.get("known") and (full or not looked):
            lines.append(f"   {lead} believed, before anyone looked: {st['known']}")
        settled: list[str] = []
        earlier: list[str] = []
        unlooked: list[str] = []
        faults = sorted(
            (
                c
                for c in st.get("checks") or []
                if c.get("order") in ("not in order", "could not tell")
            ),
            key=lambda c: str(c.get("at") or ""),
        )
        latest = {int(c["k"]) for c in faults[-PAGE_FAULTS:]}
        for c in st.get("checks") or []:
            who = str(c.get("who") or "nobody yet")
            own = bool(for_member) and for_member in (who, str(c.get("by") or ""))
            mine = " ← yours" if for_member and who == for_member else ""
            what = c["check"] if full else _short(c["check"], PAGE_OWN_FOUND if own else 160)
            if not full and c.get("order") in ("in order", "set aside"):
                # Named by its number; nothing more of it is anybody's work.
                settled.append(
                    f"{st['n']}.{c['k']}" + (" (set aside)" if c["order"] == "set aside" else "")
                )
                continue
            if brief and int(c["k"]) not in here:
                if any(_waits_on(need, for_member) for need in _needs_latest(c)):
                    more_asked.append(f"{st['n']}.{c['k']}")
                elif c.get("order"):
                    earlier.append(f"{st['n']}.{c['k']}")
                else:
                    unlooked.append(f"{st['n']}.{c['k']} ({who})")
                continue
            if not brief and not full and c.get("order") and int(c["k"]) not in latest:
                earlier.append(f"{st['n']}.{c['k']}")
                continue
            if c.get("order") == "set aside":
                lines.append(
                    f"   - {st['n']}.{c['k']} {what} — set aside, no more work goes "
                    f"to it: {c.get('aside')}"
                )
            elif c.get("order"):
                fixes = "; ".join(c.get("fixes") or [])
                found = (
                    c.get("found")
                    if full
                    else _short(c.get("found"), PAGE_OWN_FOUND if own else told_to)
                )
                if fixes and not full:
                    fixes = _short(fixes, told_to)
                lines.append(
                    f"   - {st['n']}.{c['k']} {what} — {c.get('by') or who} looked "
                    f"{_when(str(c.get('at') or ''))}: {str(c['order']).upper()}. "
                    f"{found}" + (f" To put right: {fixes}." if fixes else "") + mine
                )
            else:
                again = ", to be looked at again" if c.get("again") else ""
                lines.append(
                    f"   - {st['n']}.{c['k']} {what} — not looked at yet ({who}{again})" + mine
                )
            if full:
                needs = c.get("needs") or []
            elif brief:
                # The yes waited for from them, when there is one; else the latest.
                every = _needs_latest(c)
                needs = [x for x in every if _waits_on(x, for_member)] or every
                needs = needs[-PAGE_NEEDS:]
            else:
                needs = _needs_shown(c)
            for need in needs:
                yours = " ← waits on you" if _waits_on(need, for_member) else ""
                lines.append(
                    f"     Done by {need.get('by')} and waiting on a yes from "
                    f"{need.get('who')} since {_when(str(need.get('at') or ''))}: "
                    f"{need.get('what') if full else _short(need.get('what'), told_to)}{yours}"
                )
        if earlier and brief:
            lines.append(
                f"   Not in order when last looked at ({ONE_CHECK}): " + ", ".join(earlier)
            )
        elif earlier:
            lines.append(
                f"   Not in order when last looked at, further back ({ONE_CHECK}): "
                + ", ".join(earlier)
            )
        if unlooked:
            lines.append("   Not looked at yet: " + ", ".join(unlooked))
        if settled and brief:
            aside = sum(1 for s in settled if s.endswith("(set aside)"))
            lines.append(
                f"   In order: {len(settled) - aside}."
                + (f" Set aside, no more work goes to them: {aside}." if aside else "")
            )
        elif settled:
            lines.append("   In order, or set aside: " + ", ".join(settled))
        could = [str(o) for o in st.get("own") or []] if opened else []
        if could and not full:
            could = [_short(o, told_to) for o in could[-2:]]
        if could:
            lines.append("   The team could itself, waiting on nobody: " + "; ".join(could))
    if not tail:
        return "\n".join(lines)
    if more_asked:
        lines += ["", f"Waiting on your yes as well ({ONE_CHECK}): " + ", ".join(more_asked)]
    if record.get("reviewed_at"):
        focus = stage_of(record, int(record.get("focus") or 0))
        ready = (
            "what is ours is in order; more can be brought to it"
            if record.get("ready")
            else "what is ours is not yet in order"
        )
        # Her own reason for the last steer is not part of what she steers
        # from: given it back as part of the page, a lead repeated it word for
        # word against four findings and two of her team telling her otherwise.
        why = "" if steering else str(record.get("why") or "")
        if brief:
            why = _short(why, PAGE_OWN_FOUND)
        lines += [
            "",
            f"As {lead} last steered ({_when(str(record['reviewed_at']))}): {ready}."
            + (f" The work goes first to stage {focus['n']}, {focus['name']}." if focus else "")
            + (f" {why}" if why else ""),
        ]
    refused = [r for r in record.get("not_taken_up") or [] if isinstance(r, dict)]
    if brief and not leads:
        refused = [r for r in refused if str(r.get("who")) == for_member]
    if refused:
        lines += ["", f"Told by {lead} and not taken up:"]
        for r in refused[-4:]:
            said, why = str(r.get("told")), str(r.get("why"))
            if brief:
                said, why = _short(said, PAGE_FOUND), _short(why, PAGE_OWN_FOUND)
            lines.append(f'- {r.get("who")}: "{said}" — {why}')
    waits = _waits_standing(record)
    if waits and not full:
        # Said by several members in several wordings, one wait is one line:
        # the latest said of each person, about each set of numbered things.
        said_of: dict[tuple[str, frozenset[str]], dict[str, Any]] = {}
        for w in waits:
            said_of[(_norm(str(w.get("who"))), _refs(str(w.get("what"))))] = w
        waits = list(said_of.values())[-PAGE_WAITS:]
    if waits:
        lines += [
            "",
            "Waiting on people outside the team (the lead carries these; nobody stops for them):",
            *[
                f"- {w.get('who')}: {w.get('what') if full else _short(w.get('what'), told_to)}"
                + (f" — {w['stopped']}" if w.get("stopped") else "")
                for w in waits[:6]
            ],
        ]
    later = [str(x) for x in record.get("later") or []]
    if later and not record.get("ready"):
        # Whoever had the idea sees it is kept; the lead has each at length.
        kept = [x[:200] for x in later[-5:]] if leads else [_short(x, 120) for x in later[-3:]]
        lines += [
            "",
            "Ideas for bringing more in, kept for when what is ours is in order:",
            *[f"- {x}" for x in kept],
        ]
    return "\n".join(lines)


def _waits_standing(record: dict[str, Any], *, now: datetime | None = None) -> list[dict[str, Any]]:
    """What waits on people outside the team: what the lead last said, and
    what a member has said in the last couple of days."""
    moment = _now(now)
    out: list[dict[str, Any]] = []
    for w in record.get("waits") or []:
        if not isinstance(w, dict):
            continue
        if w.get("by"):
            since = _hours_since(str(w.get("at") or ""), moment)
            if since is None or since >= WAIT_KEPT_H:
                continue
        out.append(w)
    return out


def counts(record: dict[str, Any]) -> tuple[int, int, int]:
    """(checks, looked at, found not in order)."""
    checks = [c for s in record.get("stages") or [] for c in s.get("checks") or []]
    looked = [c for c in checks if c.get("order")]
    return len(checks), len(looked), sum(1 for c in looked if c.get("order") == "not in order")


def review_prompt(
    mission: dict[str, Any],
    record: dict[str, Any],
    team: list[tuple[str, str, str]],
    finished: dict[str, list[str]],
    numbers: str = "",
    said: str = "",
    holds: str = "",
    asked: str = "",
    issuer: str = "",
    stopped: dict[str, str] | None = None,
) -> str:
    """The steering ask: what was found, what each member did, what now.
    ``said`` is how the last stand-up closed, when one was held since;
    ``holds`` is what the team's page says it holds and does not;
    ``asked`` is what whoever set the mission (``issuer``) has asked for
    since. What they said to stop has been applied to the page before she
    is asked.

    Steering without the setter's words in front of her, a lead put four
    days of her team's work into delivering a notification he had told
    them to drop, and none into the home page he had raised five times
    (Mini-2, 3 to 7 Dec 2026).

    Steering without that page in front of her, a lead told two members to
    submit the form themselves, promised to set a mail key in a host she had
    no access to, and said nothing of the six faults her team had found in
    the hour before (Mini-2, 3 Dec 2026)."""
    from cortiva.core import asks as _as

    did = "\n".join(
        f"- {aid}: "
        + ("; ".join(f'"{d[:110]}"' for d in finished.get(aid) or []) or "nothing")
        + (
            f". {aid} is {stopped[aid]}. Nothing new is turned to {aid} while it lasts, and "
            f"what {aid} holds that cannot wait goes to someone who is working"
            if stopped and aid in stopped
            else ""
        )
        for aid, _name, _role in team
    )
    who = issuer or "whoever set the mission"
    asked_lines, asked_rule = _as.answer_lines(who), _as.answer_rule(who)
    parts = [
        _mission_line(mission),
        f"Your team:\n{_team_listed(team)}",
        page(record, steering=True),
    ]
    if asked.strip():
        parts.append(asked.strip())
    parts.append(f"What each member finished since you last looked:\n{did}")
    if holds.strip():
        parts.append(
            f"What your team holds today, and what it does not:\n{holds.strip()}\n"
            "What this does not say your team holds, it does not hold."
        )
    if said.strip():
        parts.append(f"How you closed the last stand-up:\n{said.strip()[:1500]}")
    if numbers.strip():
        parts.append(f"What the system reads today:\n{numbers.strip()}")
    put = put_to(record, str(record.get("lead") or ""))
    if put:
        parts.append(put)
    parts.append(
        f"You steer. {PRINCIPLE} The work goes first to the stage, nearest the end, where "
        "what was found costs most. A stage that waits on someone outside the team does not "
        "hold up the others. A member working on something else is turned to it. A member "
        "who is on it and moving is left alone. What you believed about a stage counts for "
        f"nothing against what someone found when they looked. {PAIRED} {FINISH} Whoever's "
        "yes it waits on is turned to it before anyone starts something new.\n"
        "Answer on these lines and nothing else:\n"
        "READY: <YES if everything your business owns on this way is in good enough order "
        "that more brought to it would not be lost; otherwise NO>\n"
        "FOCUS: <the number of the stage where your team's own work will now do most; a "
        "stage whose faults all wait on someone outside the team is not it>\n"
        "WHY: <one sentence, from what was found>\n"
        "TELL: <member> | <what they do next and why it comes first, in a sentence or two>\n"
        "CHECK: <member> | <stage number> | <a check not yet made, or worth making again "
        "now that something has changed>\n"
        "WAITS: <who outside the team> | <what only they can do>\n"
        "OWN: <stage number> | <the member who does it> | <something the team can do "
        "itself, waiting on nobody, that makes that stage do better>\n"
        + (asked_lines if asked.strip() else "")
        + "SAY: <where the mission stands, in two sentences, for the person who set it: only "
        "what was found above, with its figures>\n"
        "Give a TELL line only for a member who should change what they are doing, and a "
        "CHECK line only where one is needed. Every TELL is something that member can do "
        "with what the team holds: a thing that takes an access, an account or a yes the "
        "team does not hold goes under WAITS, with who holds it. No TELL has the team "
        "enter, submit or sign in place of the people the mission depends on. The faults "
        "found come before anything new. For every WAITS line there is an OWN or a TELL "
        "beside it; a team with nothing to do but wait has not looked hard enough. An OWN "
        "with nobody's name on it is done by nobody. A stage whose reading nobody has "
        "yet taken gets a CHECK that takes it: how much reaches that stage today, of "
        "what kind and from where." + (f" {asked_rule}" if asked.strip() else "")
    )
    return "\n\n".join(parts)


def parse_review(answer: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ready": None,
        "focus": 0,
        "why": "",
        "tell": [],
        "check": [],
        "waits": [],
        "own": [],
        "own_by": [],
        "asked": [],
        "say": "",
    }
    for key, said in _lines(answer):
        if key == "READY" and out["ready"] is None:
            word = (said.upper().lstrip("<").split() or [""])[0].strip(".,;:")
            out["ready"] = True if word == "YES" else False if word == "NO" else None
        elif key == "FOCUS" and not out["focus"]:
            m = re.search(r"\d+", said)
            out["focus"] = int(m.group(0)) if m else 0
        elif key == "WHY" and not out["why"]:
            out["why"] = said[:300]
        elif key == "SAY" and not out["say"]:
            out["say"] = said[:500]
        elif key == "TELL":
            who, _, text = said.partition("|")
            who = who.strip().strip("<>").split("(")[0].strip()
            if who and len(text.strip()) >= 12:
                out["tell"].append((who, " ".join(text.split())[:500]))
        elif key == "WAITS" and not said.upper().startswith("NONE"):
            who, _, what = said.partition("|")
            if who.strip() and len(what.strip()) >= 8:
                out["waits"].append((who.strip().strip("<>")[:80], " ".join(what.split())[:300]))
        elif key == "OWN" and not said.upper().startswith("NONE"):
            ref, _, text = said.partition("|")
            m = re.search(r"\d+", ref)
            doer, bar, rest = text.partition("|")
            if bar and len(rest.strip()) >= 8:
                text = rest
                doer = doer.strip().strip("<>").split("(")[0].strip()
            else:
                doer = ""
            if m and len(text.strip()) >= 8 and len(out["own"]) < MAX_OWN:
                out["own"].append((int(m.group(0)), " ".join(text.split())[:240]))
                if doer:
                    out["own_by"].append((doer, int(m.group(0)), " ".join(text.split())[:240]))
        elif key == "ASKED":
            out["asked"].append(said[:500])
        elif key == "CHECK":
            bits = [b.strip() for b in said.split("|")]
            if len(bits) >= 3:
                m = re.search(r"\d+", bits[1])
                who = bits[0].strip("<>").split("(")[0].strip()
                if m and who and len(bits[2]) >= 8:
                    out["check"].append((who, int(m.group(0)), bits[2][:240]))
    return out


def record_review(
    agents_dir: Path, mission_id: str, review: dict[str, Any], *, now: datetime | None = None
) -> dict[str, Any] | None:
    records = load(agents_dir)
    record = records.get(str(mission_id))
    if record is None:
        return None
    if review.get("ready") is not None:
        record["ready"] = bool(review["ready"])
    if review.get("focus") and stage_of(record, int(review["focus"])) is not None:
        record["focus"] = int(review["focus"])
    moment = _now(now)
    said = [{"who": w, "what": t} for w, t in review.get("waits") or []]
    have = {(s["who"], s["what"]) for s in said}
    record["waits"] = said + [
        w
        for w in _waits_standing(record, now=moment)
        if w.get("by") and (w.get("who"), w.get("what")) not in have
    ]
    for n, text in review.get("own") or []:
        stage = stage_of(record, int(n))
        if stage is None:
            continue
        own: list[str] = stage.setdefault("own", [])
        if text.lower() not in {o.lower() for o in own}:
            own.append(text)
            del own[:-5]
    record["why"] = str(review.get("why") or record.get("why") or "")
    record["say"] = str(review.get("say") or record.get("say") or "")
    record["reviewed_at"] = moment.isoformat()
    save(agents_dir, records)
    return record


def can_prompt(text: str, lead_name: str, holds: str, *, own: bool = False) -> str:
    """Asked of the member a lead has told to do something: can it be done
    with what the team holds?

    With what the team holds in front of her, a lead still told her CTO to
    set two variables in a host nobody on the team can open, an hour after a
    member had recorded that only the founder could (Mini-2, 3 Dec 2026).
    The one told to do a thing knows best whether it can be done; what
    cannot is waited on, and what can be done instead is done."""
    opening = (
        f"You named yourself as the one your team waits on for this: {text.strip()}"
        if own
        else f"{lead_name} asks you to do this next: {text.strip()}"
    )
    return (
        f"{opening}\n\n"
        f"What your team holds today, and what it does not:\n{holds.strip()}\n"
        "What this does not say your team holds, it does not hold.\n\n"
        "Walk through what you are asked as if you were doing it this hour. List each "
        "account, access, tool and yes it uses, and look for each above.\n"
        "Answer on these lines and nothing else:\n"
        "USES: <each thing it uses, separated by semicolons>\n"
        "HELD: <YES if your team holds every one of them; otherwise NO>\n"
        "MISSING: <what it uses that your team does not hold; leave out if none>\n"
        "HOLDER: <who outside your team holds that, if you know; leave out if none>\n"
        "INSTEAD: <only if HELD is NO: the part of what you were asked that you can do "
        "today with what your team holds, or one other thing toward the same end that "
        "you can. Say exactly what you will do>"
    )


def parse_can(answer: str) -> tuple[bool | None, str, str, str]:
    """(held, what is missing, who holds it, what the member can do
    instead). ``held`` is None when no verdict was given: the work then
    stands as asked."""
    held: bool | None = None
    missing = holder = instead = ""
    for key, said in _lines(answer):
        if key == "HELD" and held is None:
            word = (said.upper().lstrip("<").split() or [""])[0].strip(".,;:")
            held = True if word == "YES" else False if word == "NO" else None
        elif key == "MISSING" and not missing and not said.upper().startswith("NONE"):
            missing = said[:300]
        elif key == "HOLDER" and not holder and not said.upper().startswith("NONE"):
            holder = said[:80]
        elif key == "INSTEAD" and not instead and len(said) >= 12:
            if not said.upper().startswith("NONE"):
                instead = said[:500]
    return held, missing, holder, instead


def add_wait(
    agents_dir: Path,
    mission_id: str,
    who: str,
    what: str,
    *,
    by: str = "",
    n: int = 0,
    k: int = 0,
    now: datetime | None = None,
) -> None:
    """Something found to wait on someone outside the team, kept on the
    page. Said by a member (``by``), it stays while it is still being said
    and until the check it belongs to is in order: the lead's next steer
    does not wipe it. A lead named herself as the holder of a key twice in
    one day; each time the line was dropped and nothing was left on the
    page to say the team waited on its owner (Mini-2, 3 Dec 2026)."""
    records = load(agents_dir)
    record = records.get(str(mission_id))
    if record is None or not what.strip():
        return
    waits: list[dict[str, Any]] = record.setdefault("waits", [])
    who = who.strip() or "someone outside the team"
    what = " ".join(what.split())[:300]
    stamp = _now(now).isoformat()
    for w in waits:
        if isinstance(w, dict) and (w.get("who"), w.get("what")) == (who, what):
            if by:
                w.update({"by": by, "at": stamp})
                save(agents_dir, records)
            return
    row: dict[str, Any] = {"who": who, "what": what}
    if by:
        row.update({"by": by, "at": stamp})
    if n and k:
        row.update({"n": int(n), "k": int(k)})
    waits.append(row)
    del waits[:-12]
    save(agents_dir, records)


def steer_text(record: dict[str, Any], lead_name: str, text: str) -> str:
    """What a lead tells a member to do next, as that member's task."""
    return (
        f"{STEER_MARK} from {lead_name or record.get('lead')}: {text} This comes ahead of "
        f"what you had, for '{record.get('title')}'. If something stops you, say what and "
        "to whom in the team's chat, and go on with what does not wait on it."
    )


def own_text(record: dict[str, Any], text: str) -> str:
    """What a lead put their own name to, as their own task."""
    return (
        f"{STEER_MARK} of your own: {text} You put your own name to this for "
        f"'{record.get('title')}'. Do it today, or say in the team's chat who holds what it "
        "takes and go on with what does not wait on it."
    )


def keep_for_later(agents_dir: Path, mission_id: str, idea: str) -> bool:
    """An idea for bringing more in, kept on the page until what is there is
    in order. True when it was kept (the way is laid out and not yet ready)."""
    records = load(agents_dir)
    record = records.get(str(mission_id))
    if record is None or record.get("ready"):
        return False
    later: list[str] = record.setdefault("later", [])
    idea = " ".join(str(idea or "").split())[:300]
    if idea and idea not in later:
        later.append(idea)
        del later[:-12]
        save(agents_dir, records)
    return True


def context_block(record: dict[str, Any], agent_id: str, *, full: bool = False) -> str:
    """The way to the end, for a member's context, with what is theirs."""
    text = page(record, for_member=agent_id, full=full)
    if record.get("say") and agent_id == str(record.get("lead")):
        text += (
            "\n\nWhere you last said the mission stands, from what was found: "
            f"{record['say']} Say nothing to anyone about this mission that goes beyond "
            "what is on this page."
        )
    return text


def guide() -> str:
    """How a work session reads the way and records what it found."""
    return (
        "## 🧭 The way to the end\n"
        "- `cortiva stage list` shows the way to the end of your mission, stage by stage: "
        "what was believed, what each member found when they looked, and where your lead "
        "has the work going first. What is yours is told there; the rest is named by "
        "number, and `cortiva stage list --check <number>` writes any one out whole.\n"
        "- `cortiva stage found --stage <n> --check <k> --order <in-order|not-in-order|"
        'could-not-tell> --found "<what you saw, with figures and where each is from>" '
        '[--fix "<fault; fault>"] [--needs "<who>: <what they say yes to, and where it '
        'is>"]` records what you saw when you made a check. A fault you name under --fix '
        "becomes your work to put right at once, so name there what you can do now "
        "yourself. What you have finished that cannot reach the real "
        "thing without someone else's yes goes under --needs: a teammate has it as their "
        "next work, someone outside the team is asked by your lead.\n"
        f"- {FINISH}"
    )
