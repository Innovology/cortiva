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
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ASKS_FILE = ".mission_asks.json"

WANTS = "wants"
STOP = "stop"

OPEN = "open"
SEEN = "seen"
NOT = "not"
STOPPED = "stopped"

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


Ask = Callable[[str], Awaitable[str]]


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
) -> list[dict[str, Any]]:
    """Keep what one message asked for. Returns what is new or asked again."""
    records = load(agents_dir)
    record = records.setdefault(str(mission_id), {})
    asks: list[dict[str, Any]] = record.setdefault("asks", [])
    at = str(message.get("at") or "") or _now(now).isoformat()
    words = " ".join(str(message.get("words") or "").split())[:420]
    moved: list[dict[str, Any]] = []
    for kind, what, same in items:
        known = next((a for a in asks if same and int(a.get("n") or 0) == int(same)), None)
        if known is None:
            known = next((a for a in asks if _norm(str(a.get("what"))) == _norm(what)), None)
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
            "state": OPEN,
        }
        asks.append(new)
        moved.append(new)
    record.setdefault("read", {})[str(message["key"])] = _now(now).isoformat()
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
    return seeing or "nobody is on it"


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
    member's own context: what still stands, in few words."""
    rows = [a for a in record.get("asks") or [] if isinstance(a, dict)]
    if not rows:
        return ""

    def last(ask: dict[str, Any]) -> str:
        again = [str(t.get("at") if isinstance(t, dict) else t) for t in ask.get("again") or []]
        return max([str(ask.get("at") or ""), *again])

    # What they have asked for most often comes first, then what they asked
    # for last; nothing still asked for is left out of sight.
    standing = sorted(
        (a for a in rows if a.get("state") == OPEN),
        key=lambda a: (len(a.get("again") or []), last(a)),
        reverse=True,
    )
    answered = sorted(
        (a for a in rows if a.get("state") != OPEN),
        key=lambda a: str(a.get("answered_at") or ""),
        reverse=True,
    )
    if brief and not standing:
        return ""
    lines = [f"## 📣 What {issuer}, who set this mission, has asked for since", WORD]
    cut = 160 if brief else 320
    told = standing[: (6 if brief else limit)]
    for a in told:
        kind = "WANTS" if a.get("kind") == WANTS else "WANTS STOPPED"
        times = 1 + len(a.get("again") or [])
        often = f", asked {times} times" if times > 1 else ""
        lines.append(
            f"{a['n']}. {kind} ({_times(a)}{often}): {a.get('what')} — in {issuer}'s "
            f'words: "{str(a.get("said"))[:cut]}" — {_stands(a, on)}'
        )
    rest = standing[len(told) :]
    if rest:
        lines.append(
            "Also asked for and still standing: "
            + "; ".join(
                f"{a['n']}. {'' if a.get('kind') == WANTS else 'stop: '}"
                f"{str(a.get('what'))[:80]} ({_day(last(a))})"
                for a in rest[:24]
            )
        )
    if answered and not brief:
        lines.append("Answered:")
        for a in answered[:5]:
            lines.append(f"{a['n']}. {str(a.get('what'))[:100]} — {_stands(a, on)[:220]}")
    return "\n".join(lines)


def answer_lines(issuer: str) -> str:
    """The lines a lead answers each standing ask with when she steers."""
    return (
        f"ASKED: <the number of something {issuer} wants> | <the member who sees to it> | "
        "<the number of the stage it belongs to>\n"
        f"ASKED: <number> | SEEN | <where {issuer} can already see it done>\n"
        f"ASKED: <number> | STOPPED | <for something {issuer} wants stopped: the numbers "
        "of the checks on the way that get no more work because of it>\n"
        f"ASKED: <number> | NOT | <why it will not be done, as you will say it to "
        f"{issuer}>\n"
    )


def answer_rule(issuer: str) -> str:
    return (
        f"Everything {issuer} has asked for that nobody is on gets an ASKED line: the "
        "member who sees to it and the stage it belongs to, or where it can already be "
        "seen, or a plain no. That member looks at whether it is there and puts right "
        f"what is not. What {issuer} wants stopped gets no more work, checks or waiting, "
        "whatever the way as laid out says. What the mission's setter asks for is not "
        "kept for later and does not wait for another stage to be in order."
    )


def parse_answers(lines: list[str]) -> list[tuple[int, str, str]]:
    """(number, who or SEEN/STOPPED/NOT, the rest) from the ASKED lines."""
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
