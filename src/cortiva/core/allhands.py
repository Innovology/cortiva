"""The stand-up: once a day, short, everyone working says what they finished,
what they do next and what is in their way, and whoever leads answers each.

It was built as an all-hands held when someone set a time for it. Nobody
set one: it was held four times on the day it was written and not again
in the fortnight after, while a team finished three thousand pieces of
work with nobody asking, across the room, what each was doing and why
(Mini-2, 18 Nov to 3 Dec 2026). It is now held every day unless someone
stops it.

It is run by the fabric as a sequence of steps, each one a piece of one
agent's own thinking against that agent's own memory, role and state:

1. The convener opens from what the system itself shows.
2. Each person on the floor, in turn, says what they finished, what they
   do next, what they wait on that they cannot change, and what they can
   do themselves meanwhile. The convener answers each before the next
   speaks.
3. The convener closes: who does what before the next one.
4. Each person decides what they take away as their own work.

Whatever waits on someone else is paired with something that does not. A
team that could not set a mail key, open a database or sign in to its own
site spent its days saying so; all that while it could have written the
next article or made the front page better, with its own hands, and
either would have served the same end.

Everything said is written into every participant's memory as it happens.
Nothing here knows what the organisation does.

Files, under ``<agents_dir>/.allhands/``:

- ``config.json``        when it is held (``{"at": "HH:MM"}``, UTC); an empty
  time stops it; with no file it is held at ``DEFAULT_AT``
- ``<date>.json``        the record of that day's meeting
- ``<date>.md``          the same, to be read
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DIR = ".allhands"
CONFIG = "config.json"
# Held daily at this time (UTC) unless another is set or it is stopped.
DEFAULT_AT = "09:00"
MAX_TAKES = 2
SAID_CHARS = 2400

OPENING = (
    "You are opening today's stand-up. It is short. Everyone working today hears "
    "this; then each says what they finished, what they do next and what is in "
    "their way, and you answer each. In under 200 words, as yourself, in plain "
    "prose: where things stand, from what the system shows and from what the "
    "team found when it looked (above). If a way to the end is laid out above, "
    "say which stage the work goes to first and why. Say what has changed since "
    "the last stand-up. Say what waits on someone outside the team, with whom "
    "and for how long. Say nothing that goes beyond what is above; where what "
    "you said or believed before differs from it, say so. Promise only what can "
    "be done with what your team holds (above): a thing that takes an access, an "
    "account or a yes your team does not hold is yours to ask for, not to "
    "promise. Do not lean on anyone listed as not currently working."
)

FLOOR = (
    "{convener} has opened the stand-up, and the colleagues before you have "
    "spoken (above). Answer as yourself, in under 150 words, on these lines:\n"
    "DONE: what you finished since the last stand-up. The system's own record "
    "of it is above; claim nothing past it.\n"
    "NEXT: the one thing you do next, and what it serves (the stage of the way "
    "to the end, if one is laid out above).\n"
    "WAITS: anything you need that you cannot change yourself: what it is, and "
    "who holds it. NONE if nothing.\n"
    "MEANWHILE: for each thing under WAITS, something toward the same end that "
    "you can do yourself, with what your team holds, waiting on nobody. More of "
    "what already works, or a better version of what is there, counts. Waiting "
    "is not on the list.\n"
    "ASK: one question or challenge for {convener}, resting on something "
    "specific above that you can quote. If anyone, {convener} included, has "
    "promised something that takes what your team does not hold (above), say "
    "so here. Leave the line out if you have none."
)

ANSWER = (
    "{speaker} has spoken (above, last). Answer them directly in under 120 "
    "words. Is their NEXT what comes first? If it is, say carry on. If it is "
    "not, say what they do instead and why, from what was found. For anything "
    "under WAITS: you carry what waits on people outside the team, so say who "
    "you will ask and for exactly what; they do not stop for it. Promise "
    "nothing that takes what your team does not hold (above): you can ask for "
    "a key or an access, you cannot produce one. Ask nobody to stand in for "
    "the people the work is for: something the team enters or submits itself "
    "is not one of them doing it, and proves nothing the system does not "
    "already read. Confirm their MEANWHILE, or name a better one they can do "
    "with their own hands. Answer their ASK if they had one. Where you were "
    "wrong, say so."
)

CLOSING = (
    "The floor has finished; everything said is above. Close the stand-up in "
    "under 200 words. One line for each person: what they do before the next "
    "one. Where the way to the end (above) shows faults the team found, those "
    "come first: say who mends which. Then each thing that waits on someone "
    "outside the team: who holds it, and what you are asking them for today. "
    "Then anything raised that is not being done now, and why. Hand no work to "
    "anyone listed as not currently working, and none that needs what your "
    "team does not hold; take none on yourself that you cannot do with what "
    "you hold; and none that has the team stand in for the people the work is "
    "for."
)

TAKE = (
    "The stand-up has ended. {convener}'s close is above, with what colleagues "
    "have already taken on. The call is yours and nobody else's: what do you "
    "take on yourself and do before the next one? What you said under NEXT and "
    "MEANWHILE is yours unless {convener} turned you to something else. One "
    "piece of work has one owner: do not take what a colleague has already "
    "taken, even in other words. Reply with one line per item, at most two, and "
    "nothing else:\n"
    "TAKE: <the task, one line>\n"
    "NONE — nothing of yours comes out of this"
)


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(path: Path, data: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        text = data if isinstance(data, str) else json.dumps(data, indent=2)
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.debug("could not write %s", path, exc_info=True)


def config(agents_dir: Path) -> dict[str, Any]:
    data = _read(Path(agents_dir) / DIR / CONFIG)
    return data if isinstance(data, dict) else {}


def held_at(agents_dir: Path) -> str:
    """The time of day (UTC) it is held: the time set, ``DEFAULT_AT`` when
    none was ever set, empty when it was stopped."""
    cfg = config(agents_dir)
    return str(cfg.get("at") or "") if "at" in cfg else DEFAULT_AT


def schedule(agents_dir: Path, at: str) -> tuple[bool, str]:
    """Set the time of day (UTC) it is held; an empty time stops it."""
    at = str(at or "").strip()
    if at and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at):
        return False, "the time is HH:MM, 24-hour, UTC"
    _write(Path(agents_dir) / DIR / CONFIG, {"at": at})
    return True, at


def record_path(agents_dir: Path, day: str) -> Path:
    return Path(agents_dir) / DIR / f"{day}.json"


def load(agents_dir: Path, day: str) -> dict[str, Any]:
    data = _read(record_path(agents_dir, day))
    return data if isinstance(data, dict) else {}


def latest(agents_dir: Path) -> dict[str, Any]:
    try:
        days = sorted(
            p.stem
            for p in (Path(agents_dir) / DIR).glob("*.json")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}(-\d+)?", p.stem)
        )
    except OSError:
        days = []
    return load(agents_dir, days[-1]) if days else {}


def next_id(agents_dir: Path, day: str) -> str:
    """The day for the first meeting of a day, ``<day>-2`` for a second."""
    if not load(agents_dir, day):
        return day
    n = 2
    while load(agents_dir, f"{day}-{n}"):
        n += 1
    return f"{day}-{n}"


_TAKE_RE = re.compile(r"^\s*(?:[-*\d.)]+\s*)?[*_`]*TAKE\b[*_`]*\s*[:—–-]?\s*(.+)$", re.IGNORECASE)


def takes(reply: str) -> list[str]:
    """The items someone took on, from their one-line-each answer."""
    out: list[str] = []
    for line in str(reply or "").splitlines():
        m = _TAKE_RE.match(line)
        if not m:
            continue
        item = m.group(1).strip(" *_`<>").strip()
        if item and item.rstrip(".").upper() not in ("NONE", "NOTHING", "N/A") and item not in out:
            out.append(item)
    return out[:MAX_TAKES]


_SMALL = frozenset(
    "the a an and or of to for in on with by from at as is are be this that my our "
    "your their it its into via per up out all any new before after next".split()
)


def _words(item: str) -> set[str]:
    return {
        w for w in re.findall(r"[a-z0-9]+", str(item).lower()) if len(w) > 2 and w not in _SMALL
    }


def already_taken(item: str, taken: list[dict[str, Any]]) -> str:
    """Whose it already is, when most of this item's words are in one
    someone took before; empty when it is new work."""
    mine = _words(item)
    if len(mine) < 3:
        return ""
    for t in taken:
        theirs = _words(str(t.get("item")))
        if theirs and len(mine & theirs) / min(len(mine), len(theirs)) >= 0.6:
            return str(t.get("agent"))
    return ""


def due(agents_dir: Path, now: datetime | None = None) -> bool:
    """True when it has not been stopped, its time has passed today, and
    today's has not been started."""
    at = held_at(agents_dir)
    if not at:
        return False
    now = now or datetime.now(UTC)
    if now.strftime("%H:%M") < at:
        return False
    return not load(agents_dir, now.strftime("%Y-%m-%d"))


def order(floor: list[str], day: str) -> list[str]:
    """Who speaks when. The last to speak has heard the most, so the order
    turns by one each day."""
    people = sorted(floor)
    if not people:
        return []
    try:
        k = datetime.strptime(day, "%Y-%m-%d").toordinal() % len(people)
    except ValueError:
        k = 0
    return people[k:] + people[:k]


def said(text: str) -> str:
    """What someone said, as it is kept: trimmed, bounded."""
    text = re.sub(r"\n{3,}", "\n\n", str(text or "").strip())
    return text if len(text) <= SAID_CHARS else text[:SAID_CHARS].rstrip() + " […]"


def transcript(record: dict[str, Any], names: dict[str, str]) -> str:
    """Everything said so far, in the order it was said."""

    def who(aid: str) -> str:
        return names.get(aid) or aid

    parts: list[str] = []
    if record.get("opening"):
        parts.append(f"### {who(str(record.get('convener')))} opened\n{record['opening']}")
    for turn in record.get("turns") or []:
        brought = turn.get("recalled")
        note = f" (brought {brought} memories)" if brought is not None else ""
        parts.append(
            f"### {who(str(turn.get('agent')))} said{note}\n{turn.get('said') or '(nothing)'}"
        )
        if turn.get("answer"):
            parts.append(f"### {who(str(record.get('convener')))} answered\n{turn['answer']}")
    if record.get("closing"):
        parts.append(
            f"### {who(str(record.get('convener')))} closed with this position\n{record['closing']}"
        )
    taken = [f"- {who(str(t.get('agent')))}: {t.get('item')}" for t in record.get("taken") or []]
    if taken:
        parts.append("### Taken on\n" + "\n".join(taken))
    refused = [
        f"- {who(str(t.get('agent')))}: {t.get('item')} (already {who(str(t.get('owner')))}'s)"
        for t in record.get("not_placed") or []
    ]
    if refused:
        parts.append("### Not placed: one owner each\n" + "\n".join(refused))
    return "\n\n".join(parts)


def minutes(record: dict[str, Any], names: dict[str, str]) -> str:
    floor = ", ".join(names.get(a) or a for a in record.get("floor") or [])
    return (
        f"# Stand-up, {record.get('day')}\n\n"
        f"Opened by {names.get(str(record.get('convener'))) or record.get('convener')}. "
        f"On the floor, in speaking order: {floor or 'nobody'}.\n\n"
        + transcript(record, names)
        + "\n"
    )
