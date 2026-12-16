"""What the one who set a mission has asked for since.

A mission is written down once. The person who set it goes on talking: in
replies to proposals, in remarks, in questions. What they say there is what
they want, and it was kept nowhere a lead would steer from.

On Mini-2 the founder wrote to four of a five-member team about the home
page five times in a fortnight ("it looks like a 5 year old designed it",
"have you seen how awful the homepage is?", "I would have thought sorting
out the homepage design would be higher") and once that the site could have
thousands more articles. Each message became a directive that closed when
someone replied to it, or after three days. The team replied each time. No
work on either was ever given to anyone. On 2 December he wrote "There is
no need for me to be notified on a lead. Drop it"; that was acknowledged
the same morning, and for the five days after it the team's plan put its
work on delivering that notification (17 November to 7 December 2026).

So what the setter asks for is kept with the mission, in their words, until
it can be seen or they take it back:

- every message they send a member of the team is read once, by a small
  model asked one small thing: is there something here they want, or want
  stopped, and is it something already asked for?
- what stands is in front of the lead whenever she lays out or steers the
  way, and in front of every member with the mission itself;
- an ask is answered by work with a member's name on it, by where it can be
  seen, or by a plain no said back to them. A reply is none of these.

Whether a thing asked for is there to be seen is the setter's to say: a
message from them asking again opens it again.

Two more things are kept beside what is asked for, because a team that had
neither told its founder three things in two days that were not so (Mini-2,
8 and 9 Dec 2026):

- what the setter tells the team is so. "This is a test lead submitted by
  Amara" asks for nothing and stops nothing; it is a fact, and it stands in
  front of every member and every session that does a member's work;
- what the team's own hands put into the live system as a trial. A session
  that fills a form in as an invented person says so when it reports, and
  the team keeps it, so that a colleague does not take it for someone come
  in from outside.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ASKS_FILE = ".mission_asks.json"

WANTS = "wants"
STOP = "stop"
# Something the setter tells the team is so. It is not asked for and not
# answered: it stands, and what the team does and writes goes by it.
SAYS = "says"

OPEN = "open"
SEEN = "seen"
NOT = "not"
STOPPED = "stopped"
STANDS = "stands"

# How much of one message is put to the reader, and how many are read in
# one pass: the reading never holds up the work.
MAX_WORDS = 900
READ_AT_ONCE = 15
MAX_SHOWN = 12

WORD = (
    "What the one who set the mission has asked for since outranks the way as it was "
    "laid out. A reply is not the thing asked for: it is answered when it can be seen, "
    "or when they are told plainly that it will not be done and why."
)


# ----------------------------------------------------------------------
# The record
# ----------------------------------------------------------------------


def load(agents_dir: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads((Path(agents_dir) / ASKS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(agents_dir: Path, records: dict[str, dict[str, Any]]) -> None:
    path = Path(agents_dir) / ASKS_FILE
    tmp = path.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(records, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def of(agents_dir: Path, mission_id: str) -> dict[str, Any]:
    record = load(agents_dir).get(str(mission_id))
    return record if isinstance(record, dict) else {}


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())[:80]


def _day(iso: str) -> str:
    try:
        return datetime.fromisoformat(str(iso)).strftime("%-d %b")
    except ValueError:
        return ""


# ----------------------------------------------------------------------
# What they wrote
# ----------------------------------------------------------------------

_QUOTED = re.compile(r"^\s*(>|On\b.{4,200}\bwrote:\s*$|-{2,}\s*Original Message)", re.I)
_QUOTE_OPENS = re.compile(r"^\s*On\b.{4,200}$", re.I)
_PHONE = re.compile(r"^\s*(tel|mob|mobile|phone|m|t)?[:.]?\s*\+?[\d][\d ()./-]{6,}\s*$", re.I)


def own_words(text: str) -> str:
    """What the sender wrote this time. The thread quoted below it is not
    theirs to say again, and how to reach them is nobody's to pass on."""
    lines = str(text or "").replace("\r", "").split("\n")
    kept: list[str] = []
    for i, line in enumerate(lines):
        if _QUOTED.match(line):
            break
        # "On <date> <someone>" with "wrote:" carried onto the next line.
        if _QUOTE_OPENS.match(line) and re.search(
            r"\bwrote:\s*$", lines[i + 1] if i + 1 < len(lines) else ""
        ):
            break
        kept.append(line.rstrip())
    while kept and (not kept[-1].strip() or _PHONE.match(kept[-1])):
        kept.pop()
    # A name alone on the last line, under the message, is a signature.
    if len(kept) >= 2 and re.fullmatch(r"\s*[A-Z][\w'.-]+(\s+[A-Z][\w'.-]+){1,3}\s*", kept[-1]):
        kept.pop()
        while kept and not kept[-1].strip():
            kept.pop()
    return "\n".join(kept).strip()


def _about(subject: Any) -> str:
    """What a message answers: its subject without the marks of a reply."""
    return _norm(re.sub(r"^\s*((re|fwd?)\s*:\s*)+", "", str(subject or ""), flags=re.I))


def _address(text: str) -> str:
    m = re.search(r"[\w.+-]+@[\w.-]+", str(text or ""))
    return m.group(0).lower() if m else str(text or "").strip().lower()


def messages(
    agents_dir: Path,
    members: list[str],
    addresses: set[str],
    *,
    since: str = "",
) -> list[dict[str, Any]]:
    """Every message the mission's setter has sent a member of its team
    since it was set, oldest first, each once however many of them got it."""
    wanted = {a.lower() for a in addresses if a}
    if not wanted:
        return []
    found: dict[str, dict[str, Any]] = {}
    for member in members:
        inbox = Path(agents_dir) / member / "inbox"
        for path in [*inbox.glob("*.json"), *(inbox / "read").glob("*.json")]:
            try:
                mail = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(mail, dict) or _address(str(mail.get("from") or "")) not in wanted:
                continue
            words = own_words(str(mail.get("text") or mail.get("body") or ""))
            if len(words) < 8:
                continue
            at = str(mail.get("received_at") or "")
            if not at:
                try:
                    at = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
                except OSError:
                    at = ""
            if since and at and at < since:
                continue
            subject = " ".join(str(mail.get("subject") or "").split())
            key = hashlib.sha1(  # noqa: S324 - a name for the message, not a secret
                (_norm(subject) + "|" + _norm(words[:400])).encode("utf-8")
            ).hexdigest()[:16]
            row = found.setdefault(
                key, {"key": key, "at": at, "to": [], "subject": subject, "words": words}
            )
            if member not in row["to"]:
                row["to"].append(member)
            if at and (not row["at"] or at < row["at"]):
                row["at"] = at
    return sorted(found.values(), key=lambda r: (str(r["at"]), str(r["key"])))


def unread(record: dict[str, Any], mail: list[dict[str, Any]]) -> list[dict[str, Any]]:
    read = record.get("read") or {}
    return [m for m in mail if m["key"] not in read]


# ----------------------------------------------------------------------
# Reading one message
# ----------------------------------------------------------------------


def standing(record: dict[str, Any]) -> list[dict[str, Any]]:
    """What has been asked for and is not yet answered."""
    return [a for a in record.get("asks") or [] if isinstance(a, dict) and a.get("state") == OPEN]


def read_prompt(issuer: str, message: dict[str, Any], title: str) -> str:
    """One small question about one message, read on its own: what does it
    ask for? Shown what had been asked before, a small model wrote that list
    out again under every message and missed "Drop it" (Mini-2, 7 Dec 2026)."""
    return (
        f"{issuer} set a team the mission '{title}'. The team wrote to {issuer} under "
        f'the subject "{message.get("subject")}", and on '
        f"{_day(str(message.get('at') or ''))} {issuer} answered:\n\n"
        f'"""\n{str(message.get("words"))[:MAX_WORDS]}\n"""\n\n'
        "Does this answer ask the team for anything? Most answers hold one thing, or "
        "none.\n"
        f"WANTS: something {issuer} wants to exist or to be different. A remark or a "
        'question that says what they expected to find is an ask: "I would have thought X '
        'came first" gives WANTS: X first. "Have you seen how poor Y is?" gives WANTS: Y '
        "made good.\n"
        f'STOP: something {issuer} wants dropped or not done. "Drop it", "I am not doing '
        'Z", "there is no need for W" or a no to what the team proposed gives STOP: with '
        "what it is.\n"
        "NOTHING: YES when the answer asks for nothing: a thanks, a plain fact, a rebuke "
        "with nothing to do in it, or an account of what they did themselves.\n"
        "Say each thing in full, so that someone who has not seen the message knows what "
        "to make or what to stop, in under twenty-five words. One thing is one line: what "
        "they want is not also written as its opposite to stop. Use only what is in the "
        "answer and its subject. Each line starts with WANTS:, STOP: or NOTHING:."
    )


def parse_read(answer: str) -> list[tuple[str, str]]:
    """(kind, what) for each thing a message asks for; [] when nothing."""
    out: list[tuple[str, str]] = []
    for raw in str(answer or "").splitlines():
        line = raw.strip().lstrip("-*• ").strip()
        key, sep, said = line.partition(":")
        key = key.strip().upper().strip("*")
        said = " ".join(said.split()).strip("<>").strip().rstrip(".")
        if not sep or key not in ("WANTS", "STOP"):
            continue
        if len(said) < 8 or said.upper().startswith(("NONE", "NOTHING", "N/A")):
            continue
        kind = WANTS if key == "WANTS" else STOP
        if all(_norm(said) != _norm(w) for _k, w in out):
            out.append((kind, said[:240]))
    return out[:4]


def same_prompt(issuer: str, what: str, rows: list[dict[str, Any]]) -> str:
    """Is this something already asked for, said again?"""
    listed = "\n".join(f"{a['n']}. {a.get('what')}" for a in rows)
    return (
        f"{issuer} has asked a team for these things:\n{listed}\n\n"
        f'Now {issuer} has asked for: "{what}"\n\n'
        "Is that one of the things in the list, asked for again in other words? It is the "
        "same only when doing the one would be doing the other.\n"
        "Answer with one line and nothing else: SAME <its number>, or NEW."
    )


def parse_same(answer: str, rows: list[dict[str, Any]]) -> int:
    """The number of the ask this repeats, or 0."""
    for raw in str(answer or "").splitlines():
        line = raw.strip().upper().lstrip("-*• ")
        if line.startswith("NEW"):
            return 0
        m = re.match(r"SAME\D{0,6}(\d+)", line)
        if m and any(int(a.get("n") or 0) == int(m.group(1)) for a in rows):
            return int(m.group(1))
    return 0


# How far back messages read before the team kept what it is told are read
# again for that, once; and how many are read in one pass, the latest first.
# The question is deliberated: answered at once, the model said NOTHING to
# all twelve of a founder's messages it was tried on, "This is a test lead"
# among them (Mini-2, 9 Dec 2026).
SAYS_BACK_DAYS = 14
SAYS_AT_ONCE = 4
SAYS_TRIES = 2


def says_prompt(issuer: str, message: dict[str, Any], title: str) -> str:
    """One small question about one message: does it tell the team that
    something is so?

    A founder answered a brief on a lead with "This is a test lead submitted
    by Amara". Forty minutes later the lead wrote back that he was "a real,
    live, qualified lead. He is not a test", because none of the team's own
    rules for spotting a test matched him, and said it again the next
    morning. A member's session had typed that lead into the form four days
    before (Mini-2, 4 to 9 Dec 2026)."""
    return (
        f"{issuer} set a team the mission '{title}'. The team wrote to {issuer} under "
        f'the subject "{message.get("subject")}", and on '
        f"{_day(str(message.get('at') or ''))} {issuer} answered:\n\n"
        f'"""\n{str(message.get("words"))[:MAX_WORDS]}\n"""\n\n'
        "Does this answer tell the team that something is so: a fact the team did not "
        f'have, or a correction to what the team told {issuer}? "That one was a test", '
        '"I signed in yesterday without trouble" and "we already have one of those" each '
        "do. A wish, an instruction, a liking, a thanks, a doubt, or a question that "
        f"tells the team nothing does not: what {issuer} is unsure of is not something "
        f"{issuer} says is so.\n"
        "Answer with one line and nothing else:\n"
        f"SAYS: <what {issuer} tells the team is so, in under twenty-five words. Say only "
        'what the answer itself says. The subject is there to name what "this" or "it" '
        "points at, and nothing else from it goes in>\n"
        "or\n"
        "NOTHING"
    )


def parse_says(answer: str) -> str:
    """What a message tells the team is so; '' when it tells it nothing."""
    for raw in str(answer or "").splitlines():
        line = raw.strip().lstrip("-*• ").strip()
        key, sep, said = line.partition(":")
        if not sep or key.strip().upper().strip("*") != "SAYS":
            continue
        said = " ".join(said.split()).strip("<>* ").rstrip(".")
        if len(said) >= 8 and not said.upper().startswith(("NONE", "NOTHING", "N/A")):
            return said[:240]
    return ""


def same_said_prompt(issuer: str, what: str, rows: list[dict[str, Any]]) -> str:
    """Is this something the setter has already told the team, said again?"""
    listed = "\n".join(f"{a['n']}. {a.get('what')}" for a in rows)
    return (
        f"{issuer} has told a team that these things are so:\n{listed}\n\n"
        f'Now {issuer} has told it: "{what}"\n\n'
        "Is that one of the things in the list, said again in other words? It is the same "
        "only when it is about the same thing and says the same of it.\n"
        "Answer with one line and nothing else: SAME <its number>, or NEW."
    )


def says_unread(
    record: dict[str, Any], mail: list[dict[str, Any]], *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Messages not yet read for what they tell the team is so. One read
    before that was kept is read again for it, if it is recent."""
    read = record.get("read_says") or {}
    cutoff = (_now(now) - timedelta(days=SAYS_BACK_DAYS)).isoformat()
    waiting = [m for m in mail if m["key"] not in read and str(m.get("at") or "") >= cutoff]
    return sorted(waiting, key=lambda m: str(m.get("at") or ""), reverse=True)


def says_tried(agents_dir: Path, mission_id: str, key: str) -> int:
    """Count a reading that gave no answer. Returns how many there have been."""
    records = load(agents_dir)
    tries: dict[str, int] = records.setdefault(str(mission_id), {}).setdefault("says_tries", {})
    tries[str(key)] = int(tries.get(str(key)) or 0) + 1
    save(agents_dir, records)
    return tries[str(key)]


Ask = Callable[[str], Awaitable[str]]


async def read_says(
    ask: Ask, issuer: str, message: dict[str, Any], record: dict[str, Any], title: str
) -> list[tuple[str, str, int]] | None:
    """Read one message for what it tells the team is so: [(SAYS, what, the
    number of the thing it says again or 0)], or [] when it tells nothing.
    None when the reader gave no answer at all."""
    answer = await ask(says_prompt(issuer, message, title))
    what = parse_says(answer)
    if not what:
        return [] if "NOTHING" in str(answer or "").upper() else None
    # Kept in few words, a thing told names what it is about only by the
    # subject it answers: "this is a test lead" under one lead's name and
    # "this is another fake lead" under another's were taken for one thing
    # said twice (Mini-2, 9 Dec 2026). Only what was said under the same
    # subject can be the same thing said again.
    about = _about(message.get("subject"))
    rows = [a for a in said_so(record) if _about(a.get("subject")) == about][-20:]
    same = parse_same(await ask(same_said_prompt(issuer, what, rows)), rows) if rows else 0
    return [(SAYS, what, same)]


async def read(
    ask: Ask, issuer: str, message: dict[str, Any], record: dict[str, Any], title: str
) -> list[tuple[str, str, int]]:
    """Read one message: (kind, what, the number of the ask it repeats or 0)
    for each thing it asks for."""
    out: list[tuple[str, str, int]] = []
    for kind, what in parse_read(await ask(read_prompt(issuer, message, title))):
        rows = [
            a for a in record.get("asks") or [] if isinstance(a, dict) and a.get("kind") == kind
        ][-20:]
        same = 0
        if rows:
            same = parse_same(await ask(same_prompt(issuer, what, rows)), rows)
        out.append((kind, what, same))
    return out


def record_read(
    agents_dir: Path,
    mission_id: str,
    message: dict[str, Any],
    items: list[tuple[str, str, int]],
    *,
    now: datetime | None = None,
    mark: str = "read",
) -> list[dict[str, Any]]:
    """Keep what one message asked for, or told the team is so. Returns what
    is new or said again. ``mark`` names the reading this was."""
    records = load(agents_dir)
    record = records.setdefault(str(mission_id), {})
    asks: list[dict[str, Any]] = record.setdefault("asks", [])
    at = str(message.get("at") or "") or _now(now).isoformat()
    words = " ".join(str(message.get("words") or "").split())[:420]
    moved: list[dict[str, Any]] = []
    about = _about(message.get("subject"))
    for kind, what, same in items:
        known = next((a for a in asks if same and int(a.get("n") or 0) == int(same)), None)
        if known is None:
            known = next((a for a in asks if _norm(str(a.get("what"))) == _norm(what)), None)
        if (
            known is not None
            and SAYS in (kind, known.get("kind"))
            and (known.get("kind") != kind or _about(known.get("subject")) != about)
        ):
            known = None
        if known is not None:
            times: list[dict[str, str]] = known.setdefault("again", [])
            if at != known.get("at") and all(t.get("at") != at for t in times):
                times.append({"at": at, "said": words})
            # Asked for again, it is not there as far as they can see.
            if known.get("state") in (SEEN, NOT):
                known["was"] = {"state": known.get("state"), "where": known.get("where", "")}
                known["state"] = OPEN
            if known not in moved:
                moved.append(known)
            continue
        new = {
            "n": max((int(a.get("n") or 0) for a in asks), default=0) + 1,
            "kind": kind,
            "what": what,
            "said": words,
            "at": at,
            "to": list(message.get("to") or []),
            "subject": str(message.get("subject") or "")[:140],
            "again": [],
            "state": STANDS if kind == SAYS else OPEN,
        }
        asks.append(new)
        moved.append(new)
    record.setdefault(mark, {})[str(message["key"])] = _now(now).isoformat()
    if moved:
        record["asked_at"] = _now(now).isoformat()
    save(agents_dir, records)
    return moved


# ----------------------------------------------------------------------
# What stands, for the lead and the team
# ----------------------------------------------------------------------


def _times(ask: dict[str, Any]) -> str:
    days = [_day(str(ask.get("at") or ""))] + [
        _day(str(t.get("at") if isinstance(t, dict) else t)) for t in ask.get("again") or []
    ]
    days = [d for d in days if d]
    if len(days) <= 1:
        return days[0] if days else ""
    return f"{days[0]}, and again {', '.join(days[1:6])}"


def _stands(ask: dict[str, Any], on: dict[int, str] | None = None) -> str:
    state = ask.get("state")
    when = _day(str(ask.get("answered_at") or ""))
    if state == SEEN:
        return f"your team says it can be seen ({when}): {ask.get('where')}"
    if state == NOT:
        return f"your team has said it will not be done ({when}): {ask.get('where')}"
    if state == STOPPED:
        return f"stopped ({when}): {ask.get('where')}"
    seeing = (on or {}).get(int(ask.get("n") or 0))
    if seeing:
        return seeing
    # Said to be there, weighed by a colleague, and found not yet so.
    no = ask.get("weighed_no")
    if isinstance(no, dict) and no.get("why"):
        return (
            f"nobody is on it; {no.get('by')} weighed it ({_day(str(no.get('at') or ''))}) "
            f"and it is not yet there: {str(no.get('why'))[:160]}"
        )
    return "nobody is on it"


def stops(record: dict[str, Any]) -> list[dict[str, Any]]:
    """What the setter has said to stop. It stays in force: nothing is
    done, checked or waited for toward it until they say otherwise."""
    return [
        a
        for a in record.get("asks") or []
        if isinstance(a, dict) and a.get("kind") == STOP and a.get("state") in (OPEN, STOPPED)
    ]


def unfold_said(agents_dir: Path, mission_id: str, mail: list[dict[str, Any]]) -> int:
    """Put right what was kept as one thing told twice when it was told of
    two things: a later message folded into something said under another
    subject becomes a thing told in its own right, in the setter's own
    words. Returns how many were."""
    records = load(agents_dir)
    record = records.get(str(mission_id)) or {}
    asks: list[dict[str, Any]] = [a for a in record.get("asks") or [] if isinstance(a, dict)]
    by_at = {str(m.get("at") or ""): m for m in mail}
    made: list[dict[str, Any]] = []
    for a in asks:
        if a.get("kind") != SAYS:
            continue
        kept: list[Any] = []
        for t in a.get("again") or []:
            m = by_at.get(str(t.get("at") if isinstance(t, dict) else t))
            if m is None or _about(m.get("subject")) == _about(a.get("subject")):
                kept.append(t)
                continue
            words = " ".join(str(m.get("words") or "").split())
            made.append(
                {
                    "kind": SAYS,
                    "what": words[:240],
                    "said": words[:420],
                    "at": str(m.get("at") or ""),
                    "to": list(m.get("to") or []),
                    "subject": str(m.get("subject") or "")[:140],
                    "again": [],
                    "state": STANDS,
                }
            )
        a["again"] = kept
    if not made:
        return 0
    top = max((int(a.get("n") or 0) for a in asks), default=0)
    for i, new in enumerate(sorted(made, key=lambda x: str(x["at"])), 1):
        record["asks"].append({"n": top + i, **new})
    save(agents_dir, records)
    return len(made)


def said_so(record: dict[str, Any]) -> list[dict[str, Any]]:
    """What the setter has told the team is so, oldest first."""
    return [a for a in record.get("asks") or [] if isinstance(a, dict) and a.get("kind") == SAYS]


# ----------------------------------------------------------------------
# What the team's own hands put in as a trial
# ----------------------------------------------------------------------

TRIALS_SHOWN = 10


def trial_ask() -> str:
    """What every session that does a member's work is asked to say."""
    return (
        "What has to come from outside the team (a customer, an enquiry, a payment) is "
        "never made by the team to stand for one, however a task words it: a trial shows "
        "that the way works, is named a trial where it is entered, and meets no condition "
        "that asks for the real thing. If in this session you put anything made up into a "
        "live system (a form filled in as an invented person or company, a test order, a "
        "trial entry), end your report with one line for each: `TRIAL: <the name or "
        "reference it will be seen under there>`. The team keeps these, so that no "
        "colleague takes one of its own for something come in from outside."
    )


def parse_trials(report: str) -> list[str]:
    """The made-up things a session says it put into a live system."""
    out: list[str] = []
    for raw in str(report or "").splitlines():
        line = raw.strip().lstrip("-*•> ").strip("`* ")
        key, sep, said = line.partition(":")
        if not sep or key.strip().strip("*`").upper() != "TRIAL":
            continue
        said = " ".join(said.split()).strip("<>`* ").rstrip(".")
        if len(said) < 3 or said.upper().startswith(("NONE", "NOTHING", "N/A", "NO ")):
            continue
        if all(_norm(said) != _norm(w) for w in out):
            out.append(said[:160])
    return out[:8]


def trials(record: dict[str, Any]) -> list[dict[str, Any]]:
    return [t for t in record.get("trials") or [] if isinstance(t, dict) and t.get("what")]


def own_trial(
    agents_dir: Path,
    mission_id: str,
    what: str,
    by: str,
    *,
    task: str = "",
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Keep something a member's hands put into the live system as a trial.
    Returns it when it is new."""
    what = " ".join(str(what or "").split())[:160]
    if len(what) < 3:
        return None
    records = load(agents_dir)
    record = records.setdefault(str(mission_id), {})
    rows: list[dict[str, Any]] = record.setdefault("trials", [])
    if any(_norm(str(t.get("what"))) == _norm(what) for t in rows if isinstance(t, dict)):
        return None
    new = {"what": what, "by": by, "at": _now(now).isoformat(), "task": str(task or "")[:160]}
    rows.append(new)
    del rows[:-60]
    save(agents_dir, records)
    return new


def _told_lines(record: dict[str, Any], issuer: str, *, brief: bool) -> list[str]:
    """What the setter has told the team is so, and what the team's own
    hands put in as trials: the same lines for a member and for the lead."""
    lines: list[str] = []
    says = said_so(record)
    if says:
        lines.append(
            f"{issuer} has told the team these are so. They are so: nothing the team "
            f"does, records or tells {issuer} treats them otherwise, whatever the team's "
            "own checks and rules say:"
        )
        for a in says[-(5 if brief else 10) :]:
            about = re.sub(r"^\s*((re|fwd?)\s*:\s*)+", "", str(a.get("subject") or ""), flags=re.I)
            lines.append(
                f"{a['n']}. SAYS ({_times(a)}"
                + (f', answering "{about[:90]}"' if about else "")
                + f"): {a.get('what')} — in {issuer}'s words: "
                f'"{str(a.get("said"))[: 140 if brief else 240]}"'
            )
    own = trials(record)
    if own:
        lines.append(
            "Put into the live system by this team's own hands as trials. They did not "
            f"come from outside, and nobody counts one or reports one to {issuer} as if "
            "it had:"
        )
        lines.append(
            "; ".join(
                f"{t.get('what')} ({t.get('by')}, {_day(str(t.get('at') or ''))})"
                for t in own[-TRIALS_SHOWN:]
            )
        )
    return lines


def for_hands(record: dict[str, Any], issuer: str) -> str:
    """What a session that does a member's work must know of what the
    setter has said: what is so, what is stopped, what is the team's own.

    The sessions were handed the mission and its unmet conditions and none
    of this. One wrote the founder that a lead he had called a test "is not
    a test"; another, with "a real lead is stored" unmet in front of it,
    submitted one "with a disguised browser so it would look real", and a
    colleague's session mailed the founder four times in five minutes about
    the new qualified lead (Mini-2, 8 and 9 Dec 2026)."""
    lines = _told_lines(record, issuer, brief=False)
    halted = stops(record)
    if halted:
        lines.append(
            f"{issuer} has said to stop these. Nothing is done toward them, and "
            f"{issuer} is not asked for anything they would need:"
        )
        # With their own words beside each: a session takes what it is
        # handed to the letter, and a stop said in the team's words can
        # read wider than what was said.
        for a in halted[-10:]:
            lines.append(
                f"{a['n']}. STOP ({_times(a)}): {a.get('what')} — in {issuer}'s words: "
                f'"{str(a.get("said"))[:200]}"'
            )
    if not lines:
        return ""
    return (
        f"### What {issuer} has said since — kept by the system from {issuer}'s own "
        "messages to the team\n" + "\n".join(lines)
    )


def _last(ask: dict[str, Any]) -> str:
    again = [str(t.get("at") if isinstance(t, dict) else t) for t in ask.get("again") or []]
    return max([str(ask.get("at") or ""), *again])


def block(
    record: dict[str, Any],
    issuer: str,
    *,
    on: dict[int, str] | None = None,
    limit: int = MAX_SHOWN,
    brief: bool = False,
) -> str:
    """What the setter has asked for since, and what has come of each.
    ``on`` says who is seeing to an ask, by its number. ``brief`` is for a
    member's own context: what still stands, in few words.

    What nobody is on comes first. Shown the oftenest-asked first, a lead
    gave ten asks to members and left "thousands more articles", asked
    once, in the line of the rest, where it stayed (Mini-2, 7 Dec 2026)."""
    rows = [a for a in record.get("asks") or [] if isinstance(a, dict)]
    wants = [a for a in rows if a.get("kind") == WANTS and a.get("state") == OPEN]
    halted = stops(record)
    answered = sorted(
        (a for a in rows if a.get("kind") == WANTS and a.get("state") != OPEN),
        key=lambda a: str(a.get("answered_at") or ""),
        reverse=True,
    )
    told_so = _told_lines(record, issuer, brief=brief)
    if not (rows or told_so) or (brief and not wants and not halted and not told_so):
        return ""
    seeing = on or {}
    # Nobody on it first; then the oftenest asked; then the latest asked.
    wants.sort(key=_last, reverse=True)
    wants.sort(key=lambda a: (int(a["n"]) in seeing, -len(a.get("again") or [])))
    lines = [f"## 📣 What {issuer}, who set this mission, has asked for since", WORD]
    cut = 160 if brief else 320
    told = wants[: (6 if brief else limit)]
    for a in told:
        times = 1 + len(a.get("again") or [])
        often = f", asked {times} times" if times > 1 else ""
        lines.append(
            f"{a['n']}. WANTS ({_times(a)}{often}): {a.get('what')} — in {issuer}'s "
            f'words: "{str(a.get("said"))[:cut]}" — {_stands(a, seeing)}'
        )
    rest = wants[len(told) :]
    if rest:
        lines.append(
            "Also asked for and still standing: "
            + "; ".join(
                f"{a['n']}. {str(a.get('what'))[:80]} ({_day(_last(a))}; "
                f"{'someone is on it' if int(a['n']) in seeing else 'nobody is on it'})"
                for a in rest[:24]
            )
        )
    if halted:
        lines.append(
            f"{issuer} has said to stop these. Nothing is done, checked or waited for "
            "toward them, whatever the way as laid out says:"
        )
        for a in halted[-(6 if brief else 12) :]:
            lines.append(
                f"{a['n']}. STOP ({_times(a)}): {a.get('what')}"
                + ("" if brief else f' — in {issuer}\'s words: "{str(a.get("said"))[:200]}"')
            )
    lines.extend(told_so)
    if answered and not brief:
        lines.append("Answered:")
        for a in answered[:5]:
            lines.append(f"{a['n']}. {str(a.get('what'))[:100]} — {_stands(a, seeing)[:220]}")
    return "\n".join(lines)


def answer_lines(issuer: str) -> str:
    """The lines a lead answers each standing ask with when she steers."""
    return (
        f"ASKED: <the number of something {issuer} wants> | <the member who sees to it> | "
        "<the number of the stage it belongs to>\n"
        f"ASKED: <number> | SEEN | <where {issuer} can already see it done>\n"
        f"ASKED: <number> | NOT | <why it will not be done, as you will say it to "
        f"{issuer}>\n"
    )


def answer_rule(issuer: str) -> str:
    return (
        f"Everything {issuer} wants that nobody is on gets an ASKED line, whether it is "
        "told above in full or named in the line of the rest: the member who sees to it "
        "and the stage it belongs to, or where it can already be seen, or a plain no. "
        "That member looks at whether it is there and puts right what is not. What the "
        "mission's setter asks for is not kept for later and does not wait for another "
        "stage to be in order."
    )


# ----------------------------------------------------------------------
# What they said to stop, applied to the way
# ----------------------------------------------------------------------


def unweighed(stop: dict[str, Any], keys: list[str]) -> list[str]:
    """The checks (as '4.7') a stop has not yet been weighed against."""
    seen = set(stop.get("weighed") or [])
    return [k for k in keys if k not in seen]


def _stop_said(issuer: str, stop: dict[str, Any]) -> str:
    return (
        f"{issuer}, who set this mission, wrote on {_day(str(stop.get('at')))}: "
        f'"{str(stop.get("said"))[:300]}"\n'
        f"Your team took that as: stop {stop.get('what')}."
    )


def aside_prompt(issuer: str, stop: dict[str, Any], checks: list[str], mission: str) -> str:
    """One small question about one thing the setter said to stop: which
    checks on the way are about it? Every check is answered.

    Asked to name such checks herself in her steer, a lead wrote the number
    of a stage and nothing was set aside. Asked to pick them out of a list,
    the model answered NONE to thirty-six checks, fourteen of which waited
    on the very notification that had been stopped; asked yes or no of
    each, and given time to think, it named those fourteen and no others
    (Mini-2, 7 Dec 2026)."""
    listed = "\n".join(checks)
    return (
        f"{mission}\n\n{_stop_said(issuer, stop)}\n\n"
        "These checks on your team's way are not in order, or not yet looked at:\n"
        f"{listed}\n\n"
        f"Go through them one at a time. A check is about the thing {issuer} said to stop "
        "when what it looks for, or waits for, is that thing being done or delivered. A "
        "check about something else that only mentions it is not.\n"
        "Answer with one line for every check and nothing else:\n"
        "<the check's number> | YES or NO"
    )


def waits_prompt(issuer: str, record: dict[str, Any], waits: list[str], mission: str) -> str:
    """One question about what the team says it is waiting on: is any of it
    for something the setter has said to stop? Every wait is answered.

    With eleven checks set aside and the condition worded again, a lead's
    next summary still said the mission waited on the two settings the
    stopped notification needed, with a date by which the setter was to
    make them. Put one stop at a time, the model also took a member's
    question about how to produce more articles as being about "use OpenAI
    for anything"; told a thing stopped is that thing and nothing wider,
    and asked of all the stops at once, it named the one wait that was for
    the stopped notification, twice running (Mini-2, 7 Dec 2026)."""
    said = "\n".join(
        f"S{a['n']}. {a.get('what')} — wrote on {_day(str(a.get('at')))}: "
        f'"{str(a.get("said"))[:220]}"'
        for a in stops(record)
    )
    listed = "\n".join(waits)
    return (
        f"{mission}\n\n{issuer}, who set this mission, has said to stop these:\n{said}\n\n"
        "Your team says it is waiting on these, from people outside it:\n"
        f"{listed}\n\n"
        f"Go through them one at a time. One is about a thing {issuer} said to stop only "
        "when what is waited for is that very thing being done, delivered or made "
        "possible. Something that only shares a word with it is not: a thing said to "
        "stop is that thing and nothing wider.\n"
        "Answer with one line for every one of them and nothing else:\n"
        "<its number> | <S and the number of the stop it is about, or NONE>"
    )


def told_prompt(issuer: str, record: dict[str, Any], lead_name: str, told: str) -> str:
    """Asked of a member before they take up what their lead tells them:
    is it toward something the setter has said to stop?

    With the stopped notification's checks set aside and its condition
    worded again, a lead still told her CTO, twice in an evening, to draft
    the settings that notification needed, and each time it became a work
    session (Mini-2, 7 Dec 2026)."""
    said = "\n".join(
        f"S{a['n']}. {a.get('what')} — wrote on {_day(str(a.get('at')))}: "
        f'"{str(a.get("said"))[:220]}"'
        for a in stops(record)
    )
    return (
        f"{lead_name} asks you to do this next: {told.strip()}\n\n"
        f"{issuer}, who set your mission, has said to stop these:\n{said}\n\n"
        f"Would doing what you are asked be doing, or making possible, one of the very "
        f"things {issuer} said to stop? A thing said to stop is that thing and nothing "
        "wider; what only shares a word with it is not.\n"
        "Answer with one line and nothing else:\n"
        "STOPPED: <S and the number of the stop>\n"
        "or\n"
        "CLEAR"
    )


def parse_told(answer: str, record: dict[str, Any]) -> int:
    """The number of the stop an instruction is toward, or 0."""
    known = {int(a["n"]) for a in stops(record)}
    for raw in str(answer or "").splitlines():
        line = raw.strip().lstrip("-*• ").strip("* ")
        if line.upper().startswith("CLEAR"):
            return 0
        m = re.match(r"STOPPED\W{0,6}S?\s*(\d{1,3})", line, re.I)
        if m and int(m.group(1)) in known:
            return int(m.group(1))
    return 0


def parse_waits(answer: str) -> list[tuple[int, int]]:
    """(the wait's number, the stop it is about) for each wait that is
    about a stop."""
    out: list[tuple[int, int]] = []
    for raw in str(answer or "").splitlines():
        m = re.match(
            r"[-*•\s]*\**(\d{1,3})\**[.)]?\s*\|\s*\**\s*S\s*(\d{1,3})\b", raw.strip(), re.I
        )
        if m and all(int(m.group(1)) != i for i, _ in out):
            out.append((int(m.group(1)), int(m.group(2))))
    return out


def waits_unweighed(record: dict[str, Any], keys: list[str]) -> list[str]:
    """The waits (by name) not yet weighed against every stop in force."""
    latest = max((int(a["n"]) for a in stops(record)), default=0)
    seen = record.get("waits_weighed") or {}
    return [k for k in keys if int(seen.get(k) or 0) < latest]


def mark_waits(agents_dir: Path, mission_id: str, keys: list[str]) -> None:
    records = load(agents_dir)
    record = records.get(str(mission_id))
    if record is None:
        return
    latest = max((int(a["n"]) for a in stops(record)), default=0)
    seen: dict[str, int] = record.setdefault("waits_weighed", {})
    for k in keys:
        seen[k] = latest
    for k in list(seen)[:-300]:
        seen.pop(k, None)
    save(agents_dir, records)


def stop_note(issuer: str, stop: dict[str, Any]) -> str:
    """What is written beside a wait that is for something stopped."""
    return (
        f"{issuer} said to stop what this is for ({_day(str(stop.get('at')))}: "
        f'"{str(stop.get("said"))[:160]}"); it is not asked for again'
    )


def parse_aside(answer: str) -> list[tuple[int, int]]:
    """(stage, check) for each check answered YES."""
    out: list[tuple[int, int]] = []
    for raw in str(answer or "").splitlines():
        m = re.match(
            r"[-*•\s]*\**(\d{1,2})\.(\d{1,3})\**\s*\|\s*\**\s*(YES|NO)\b", raw.strip(), re.I
        )
        if m and m.group(3).upper() == "YES":
            pair = (int(m.group(1)), int(m.group(2)))
            if pair not in out:
                out.append(pair)
    return out


def mark_weighed(
    agents_dir: Path,
    mission_id: str,
    n: int,
    keys: list[str],
    aside: list[str] | None = None,
    *,
    now: datetime | None = None,
) -> None:
    """A stop has now been weighed against these checks; it is in force,
    and says which checks it has set aside."""
    records = load(agents_dir)
    stop = ask_of(records.get(str(mission_id)) or {}, n)
    if stop is None:
        return
    seen: list[str] = stop.setdefault("weighed", [])
    seen += [k for k in keys if k not in seen]
    del seen[:-400]
    was = [w for w in str(stop.get("where") or "").split(", ") if re.fullmatch(r"\d+\.\d+", w)]
    stop["state"] = STOPPED
    stop["where"] = ", ".join([*was, *[k for k in aside or [] if k not in was]])
    stop["answered_at"] = _now(now).isoformat()
    save(agents_dir, records)


def condition_prompt(issuer: str, stop: dict[str, Any], describe: str, title: str) -> str:
    """One small question about one condition and one stop: does the
    condition, as worded, still ask for the thing that was stopped? Put all
    the stops at once, the model cut the wrong clause (Mini-2, 7 Dec 2026)."""
    return (
        f"The mission: {title}.\n{_stop_said(issuer, stop)}\n\n"
        f'One of the mission\'s conditions, which your team proves, reads:\n"{describe}"\n\n'
        f"Is there a part of this condition that asks for the very thing {issuer} said to "
        "stop? If there is, write the condition again with that part taken out and "
        "everything else kept, in one full sentence. If there is not, keep it.\n"
        "Answer with one line and nothing else:\n"
        "KEEP\n"
        "or\n"
        "REWORD: <the condition, worded again>"
    )


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def parse_condition(answer: str, was: str) -> str:
    """The condition worded again, or '' when it is kept as it is. The
    same words again are not a rewording, and nor is one that says more
    than the condition did: a part is taken out, nothing is added."""
    for raw in str(answer or "").splitlines():
        line = raw.strip().lstrip("-*• ").strip()
        key, sep, said = line.partition(":")
        if sep and key.strip().strip("*").upper() == "REWORD":
            new = " ".join(said.split()).strip('"“” ')
            if len(new) >= 20 and _plain(new) != _plain(was) and len(new) <= len(was) + 20:
                return new[:400]
    return ""


def touch(agents_dir: Path, mission_id: str, *, now: datetime | None = None) -> None:
    """What was asked for has changed the way: the lead looks again."""
    records = load(agents_dir)
    record = records.get(str(mission_id))
    if record is not None:
        record["asked_at"] = _now(now).isoformat()
        save(agents_dir, records)


def conditions_unweighed(stop: dict[str, Any], cids: list[str]) -> list[str]:
    """The conditions a stop has not been weighed against."""
    seen = set(stop.get("conditions") or [])
    return [c for c in cids if c not in seen]


def mark_condition(agents_dir: Path, mission_id: str, n: int, cid: str) -> None:
    records = load(agents_dir)
    stop = ask_of(records.get(str(mission_id)) or {}, n)
    if stop is None:
        return
    seen: list[str] = stop.setdefault("conditions", [])
    if cid not in seen:
        seen.append(cid)
    save(agents_dir, records)


def parse_answers(lines: list[str]) -> list[tuple[int, str, str]]:
    """(number, who or SEEN/NOT, the rest) from the ASKED lines."""
    out: list[tuple[int, str, str]] = []
    for said in lines:
        bits = [b.strip().strip("<>") for b in str(said).split("|")]
        if len(bits) < 3:
            continue
        m = re.search(r"\d+", bits[0])
        text = " ".join(" | ".join(bits[2:]).split())
        if m and bits[1] and text:
            out.append((int(m.group(0)), bits[1].split("(")[0].strip(), text[:400]))
    return out


def ask_of(record: dict[str, Any], n: int) -> dict[str, Any] | None:
    return next(
        (
            a
            for a in record.get("asks") or []
            if isinstance(a, dict) and int(a.get("n") or 0) == int(n)
        ),
        None,
    )


def answer(
    agents_dir: Path,
    mission_id: str,
    n: int,
    state: str,
    where: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Record how an ask ended: seen, stopped, or not to be done."""
    if state not in (SEEN, NOT, STOPPED):
        return None
    records = load(agents_dir)
    ask = ask_of(records.get(str(mission_id)) or {}, n)
    if ask is None:
        return None
    ask["state"] = state
    ask["where"] = " ".join(str(where or "").split())[:300]
    ask["answered_at"] = _now(now).isoformat()
    save(agents_dir, records)
    return ask


# ----------------------------------------------------------------------
# What they have since said is settled
# ----------------------------------------------------------------------

SETTLE_AT_ONCE = 6


def unsettled(
    record: dict[str, Any], mail: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """(ask, what the setter has written since asking) for each thing still
    asked for that has not been held against everything written since."""
    out: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for a in record.get("asks") or []:
        if not isinstance(a, dict) or a.get("kind") != WANTS or a.get("state") != OPEN:
            continue
        later = [m for m in mail if str(m.get("at") or "") > _last(a)]
        seen = str(a.get("settle_seen") or "")
        if later and str(later[-1].get("at") or "") > seen:
            out.append((a, later[-40:]))
    return out


def settle_prompt(issuer: str, ask: dict[str, Any], later: list[dict[str, Any]], title: str) -> str:
    """One small question about one thing asked for: has the setter since
    said it is done, or no longer wanted?

    Read back to the day the mission was set, a founder's "my credentials
    do not work" stood as something still asked for, though four days later
    he had written that he had signed in. A lead gave it to herself, a
    member made a new password, and it was sent to him by email three
    weeks after he had stopped needing one (Mini-2, 7 Dec 2026)."""
    said = "\n".join(f'- {day}: "{text[:300]}"' for day, text in words(ask))
    listed = "\n".join(
        f"{i}. ({_day(str(m.get('at')))}, to {', '.join(m.get('to') or [])}) "
        f'"{" ".join(str(m.get("words")).split())[:260]}"'
        for i, m in enumerate(later, 1)
    )
    return (
        f"{issuer}, who set the mission '{title}', asked for something in these "
        f"words:\n{said}\nYour team took that as: {ask.get('what')}.\n\n"
        f"Since then {issuer} has written these to your team, in order:\n{listed}\n\n"
        f"Does anything {issuer} wrote later say that this is done, has happened, or is no "
        "longer wanted? A later message settles it only when it is about this same thing. "
        "One that stops or drops something else does not, and nor does one that says "
        f"nothing of it. Go only by what {issuer} wrote, not by what you believe has been "
        "done.\n"
        "Answer with one line and nothing else:\n"
        "SETTLED: <the number of the message that says so>\n"
        "or\n"
        "STANDS"
    )


def parse_settle(answer: str, count: int) -> int:
    """The number of the later message that settles it, or 0."""
    for raw in str(answer or "").splitlines():
        line = raw.strip().lstrip("-*• ").strip("* ")
        if line.upper().startswith("STANDS"):
            return 0
        m = re.match(r"SETTLED\W{0,6}(\d{1,3})", line, re.I)
        if m and 1 <= int(m.group(1)) <= count:
            return int(m.group(1))
    return 0


def settled(
    agents_dir: Path,
    mission_id: str,
    n: int,
    later: list[dict[str, Any]],
    by: int,
    issuer: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Record that an ask has been held against what was written since:
    closed on the setter's own word when a later message settles it."""
    records = load(agents_dir)
    ask = ask_of(records.get(str(mission_id)) or {}, n)
    if ask is None or not later:
        return None
    ask["settle_seen"] = str(later[-1].get("at") or "")
    if 1 <= by <= len(later):
        message = later[by - 1]
        ask["state"] = SEEN
        ask["where"] = (
            f"{issuer} wrote on {_day(str(message.get('at')))}: "
            f'"{" ".join(str(message.get("words")).split())[:220]}"'
        )
        ask["answered_at"] = _now(now).isoformat()
        ask.pop("claim", None)
    save(agents_dir, records)
    return ask


# ----------------------------------------------------------------------
# What is said to be there, weighed against what they wrote
# ----------------------------------------------------------------------

WEIGH_TRIES = 3


def words(ask: dict[str, Any]) -> list[tuple[str, str]]:
    """(day, what they wrote) for each time the setter asked for this."""
    out = [(_day(str(ask.get("at") or "")), str(ask.get("said") or ""))]
    for t in ask.get("again") or []:
        if isinstance(t, dict) and t.get("said") and t.get("said") != ask.get("said"):
            out.append((_day(str(t.get("at") or "")), str(t["said"])))
    return out[:6]


def claim(
    agents_dir: Path,
    mission_id: str,
    n: int,
    *,
    by: str,
    found: str,
    stage: int,
    check: int,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """A member says what was asked for is there. It is not yet seen: it
    waits to be weighed by a colleague against the setter's own words."""
    records = load(agents_dir)
    ask = ask_of(records.get(str(mission_id)) or {}, n)
    if ask is None or ask.get("state") != OPEN:
        return None
    ask["claim"] = {
        "by": by,
        "found": " ".join(str(found or "").split())[:900],
        "stage": int(stage),
        "check": int(check),
        "at": _now(now).isoformat(),
        "tries": 0,
    }
    save(agents_dir, records)
    return ask


def claims(record: dict[str, Any]) -> list[dict[str, Any]]:
    """What members have said is there and nobody has yet weighed."""
    return [
        a
        for a in record.get("asks") or []
        if isinstance(a, dict) and a.get("state") == OPEN and isinstance(a.get("claim"), dict)
    ]


def weigh_prompt(issuer: str, ask: dict[str, Any], doer: str, title: str) -> str:
    """The question put to a colleague who did not do the work: would the
    setter, reading their own words again, say this is what they asked for?

    A founder wrote that his home page's "design and imagery would leave me
    emotionally dead". A member put a faint picture behind the headline and
    was about to record the ask as there to be seen (Mini-2, 7 Dec 2026)."""
    said = "\n".join(f'- {day}: "{text[:420]}"' for day, text in words(ask))
    found = str((ask.get("claim") or {}).get("found") or "")
    return (
        f"The mission: {title}.\n{issuer}, who set it, asked for something in these "
        f"words:\n{said}\nYour team took that as: {ask.get('what')}.\n\n"
        f'{doer} now says it is there to be seen, and describes it so:\n"{found}"\n\n'
        f"Weigh it as {issuer} would, reading their own words again and taking nothing on "
        f"trust. What would have to be there for {issuer} to say that this is what they "
        f"asked for? Does what {doer} describes amount to that, or to a part of it? A part "
        "done is not the thing done, and a thing merged or approved is not a thing "
        f"{issuer} can see. Weigh this one thing only: where {issuer}'s words ask for "
        f"other things as well, those are other work and are not held against {doer} "
        "here.\n"
        "Answer on these lines and nothing else:\n"
        "SO: YES or NO\n"
        "WHY: <one sentence>\n"
        f"MISSING: <if NO: what {issuer} would still find missing, said as something "
        f"{doer} can make or change>"
    )


def parse_weigh(answer: str) -> tuple[bool | None, str, str]:
    """(so, why, what is still missing); ``so`` is None with no verdict."""
    so: bool | None = None
    why = missing = ""
    for raw in str(answer or "").splitlines():
        head, sep, rest = raw.strip().lstrip("*-# ").partition(":")
        key = head.strip().strip("*").upper()
        rest = " ".join(rest.split()).strip("*<> ")
        if not sep or not rest:
            continue
        if key == "SO" and so is None:
            word = rest.split()[0].strip(".,").upper()
            so = True if word == "YES" else False if word == "NO" else None
        elif key == "WHY" and not why:
            why = rest[:300]
        elif key == "MISSING" and not missing and not rest.upper().startswith(("NONE", "N/A")):
            missing = rest[:300]
    return so, why, missing


def weighed(
    agents_dir: Path,
    mission_id: str,
    n: int,
    so: bool | None,
    by: str,
    why: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Record a weighing. Yes: it is seen. No: it is still asked for, and
    says why. No verdict: it is weighed again, a few times at most, and
    then taken as the member said, with that written beside it."""
    records = load(agents_dir)
    ask = ask_of(records.get(str(mission_id)) or {}, n)
    held = (ask or {}).get("claim")
    if ask is None or not isinstance(held, dict):
        return None
    stamp = _now(now).isoformat()
    where = (
        f"{held.get('by')} at check {held.get('stage')}.{held.get('check')}: {held.get('found')}"
    )
    if so is None:
        held["tries"] = int(held.get("tries") or 0) + 1
        if held["tries"] < WEIGH_TRIES:
            save(agents_dir, records)
            return ask
        so, why = True, "nobody could be got to weigh it"
    ask.pop("claim", None)
    if so:
        ask["state"] = SEEN
        ask["where"] = f"{where} (weighed by {by}: {why})"[:400]
        ask["answered_at"] = stamp
    else:
        ask["weighed_no"] = {"by": by, "why": why[:300], "at": stamp}
    save(agents_dir, records)
    return ask


GO_ON_MARK = "Go on without the answer"
# Something asked for that is not yet there, with no work on it in its
# member's hands, is put back in them this often and no oftener: kept
# moving, not made into a stream of notes that nothing has changed.
GO_ON_EVERY_H = 3.0
# Gone on with this many times by one member and still not there, the lead
# is asked whether it is coming nearer in those hands or is where it was.
# Where it was, it goes to a colleague's.
GO_ON_PASS = 3


def still_prompt(
    issuer: str,
    ask: dict[str, Any],
    name: str,
    goes: int,
    found: str,
    earlier: list[dict[str, Any]],
    title: str,
) -> str:
    """One small question about one thing asked for: is it moving in the
    hands it is in? A count alone would take work from a member who makes a
    part more of it each time; what each go found says which it is."""
    rows = [
        f'- {_day(str(e.get("at") or ""))}: "{str(e.get("found"))[:260]}"'
        for e in earlier[-3:]
        if isinstance(e, dict) and e.get("found")
    ]
    rows.append(f'- now: "{found[:420]}"')
    return (
        f"The mission: {title}.\n{issuer}, who set it, asked for: {ask.get('what')} "
        f"({_times(ask)}).\n{name} has it, has gone on with it {goes} times, and it is not "
        f"there yet. What {name} found, the latest last:\n" + "\n".join(rows) + "\n\n"
        f"Is it coming nearer in {name}'s hands, or is it where it was? It is where it was "
        f"when a go ends at the same thing {name} cannot get past. It is nearer when "
        "something new was made, or a part more of it is on the real thing.\n"
        "Answer with one line and nothing else: NEARER or WHERE IT WAS"
    )


def parse_still(answer: str) -> bool | None:
    """True when it is where it was, False when it is nearer, None with no
    answer."""
    for raw in str(answer or "").splitlines():
        line = " ".join(raw.upper().replace("*", " ").split()).strip(" .:-")
        if line.startswith("WHERE IT WAS"):
            return True
        if line.startswith("NEARER"):
            return False
    return None


def go_on_text(
    ask: dict[str, Any],
    issuer: str,
    who: str,
    what: str,
    n: int,
    k: int,
    mission_id: str,
    *,
    passed: tuple[str, int, str] | None = None,
) -> str:
    """The task that keeps something asked for moving while a question
    about it is out.

    Asked for "thousands more articles", a member counted fifteen, wrote
    fifty-five outlines, sent them to the founder with three paths to
    choose from, and waited. Nothing in what the founder had written needed
    his choice before an article could be written (Mini-2, 7 Dec 2026).

    ``passed`` is (who had it, how many times they went on with it, what
    they last found) when it comes from a colleague's hands. A member who
    alone on the team could pass work to the site made the change the
    founder had asked for three times, and so could not pass it; told to go
    on eleven times in two days, they found each time that it waited on an
    approval from outside. A colleague who made the same change would have
    needed only theirs (Mini-2, 7 to 9 Dec 2026)."""
    if passed is not None:
        prev, goes, found = passed
        waits = (
            f"It stood still in {prev}'s hands through {goes} goes, and is yours now. "
            f'{prev} last found: "{found[:320]}" What holds a thing up for the one who '
            f"made it does not always hold it for a colleague: a yes that {prev} cannot "
            f"give to {prev}'s own work, {prev} can give to yours. See whether, made or "
            f"carried by you, it reaches the real thing. Where it does, make it so, and "
            f"ask {prev} for what is {prev}'s to give."
        )
    else:
        waits = (
            f'You now wait on {who} for: "{what[:240]}".'
            if who.strip()
            else "It is not there yet, nobody is waited on for it, and you hold no work on it."
        )
    return (
        f"{GO_ON_MARK} {n}.{k}: {issuer} asked for this themselves ({_times(ask)}): "
        f"{ask.get('what')}. {waits} A question back, "
        "to the one who asked or to anyone else outside your team, does not hold the "
        "work. Decide it yourself as you would if no answer ever came, and say which way "
        f"you went and why where {issuer} will see it. Then make the next piece of the "
        "thing itself, not a plan or a proposal for it, and put it on the real thing. An "
        "answer, when it comes, corrects the course. If it waits only because it is "
        "yours, the one who makes a thing not being the one to pass it, give the making "
        'to a colleague and keep the passing: `--needs "<colleague>: make this again as '
        'yours, so that I can pass it: <what and where>"`. If nothing at all can be made '
        "without what you wait for (a secret, money, a signature), say exactly that and "
        "what you tried. Then record what is there now: `cortiva stage found --mission "
        f"{mission_id} --stage {n} --check {k} --order <in-order|not-in-order> --found "
        '"<what you see>"`. Where your piece needs a teammate\'s hands or yes to reach the '
        'real thing, add `--needs "<who>: <what, and where it is>"`: that makes it their '
        "next work, which a note left for them does not."
    )


def check_wording(ask: dict[str, Any], issuer: str) -> str:
    """How an ask reads as a check on the way: is it there to be seen?"""
    said = str(ask.get("said") or "")
    quote = said[:150] + ("…" if len(said) > 150 else "")
    return (
        f"{issuer} asked for this ({_times(ask)}): {str(ask.get('what'))[:150]}. In "
        f'{issuer}\'s words: "{quote}" Is it there to be seen on the real thing, as '
        f"{issuer} would see it?"
    )


def refs(text: str) -> list[tuple[int, int]]:
    """The checks a line names by number: '4.13, 4.16' → [(4, 13), (4, 16)]."""
    return [(int(a), int(b)) for a, b in re.findall(r"\b(\d{1,2})\.(\d{1,3})\b", str(text or ""))]
