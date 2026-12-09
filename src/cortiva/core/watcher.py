"""The watcher: a small model beside each member that notices know-how forming.

A member's work sessions already write down how they did a thing and how
they got out of trouble. Each note was filed under the one task it came
from, so the same lesson was written again for the next task (one recovery
seven times), nothing said whether the way had held, and the mind that
plans the work never saw any of it (Mini-2, Nov 2026).

The watcher follows the work instead. The fabric tells it what a session
was asked, each step it took, what it said at the end and what it wrote
down. A small model, asked one small thing at a time and never in the
member's way, then decides:

- is this a kind of work that will come again, and is it a kind already
  known? (``SAME n`` / ``NEW <kind>`` / ``ONCE``)
- how the procedure for that kind should now read;
- when the same piece of work comes back after being reported done, why
  the way it was done did not hold.

Whether a way of working succeeded is never the member's word. A piece of
work that stays done counts as held; one that returns counts against the
procedure, with the reason written beside it.

Everything is kept in the member's own directory, so it moves with them.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.request
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

WATCH_DIR = ".watcher"
SEEN_FILE = "seen.jsonl"
CURSOR_FILE = "seen.cursor"
STORE_FILE = "procedures.json"
CONFIG_FILE = "watcher.json"

# Work that has not come back in this long is taken to have held.
HELD_AFTER_S = 24 * 3600.0
MAX_STEPS_SEEN = 40
MAX_TRAPS = 8
MAX_WHYS = 6
MD_START = "<!-- learned from work: start -->"
MD_END = "<!-- learned from work: end -->"

Ask = Callable[[str], Awaitable[str]]


# ----------------------------------------------------------------------
# Where the small model is
# ----------------------------------------------------------------------


def config(home: Path | None = None) -> dict[str, str]:
    """The small model's address; empty when none is set."""
    path = (home or Path.home() / ".cortiva") / CONFIG_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not str(data.get("url") or "").startswith("http"):
        return {}
    return {"url": str(data["url"]).rstrip("/"), "model": str(data.get("model") or "")}


# A small model's server can stop answering and go on listening: one ran
# out of memory, its generation thread died, and it gave an error to every
# question for a day and a half, some 2,600 of them, each written to the log
# and none acted on (Mini-2, 6-7 Dec 2026). After this many unanswered
# questions running, the command written beside its address is run.
RESTART_AFTER = 5
RESTART_EVERY_S = 600.0


def restart_command(home: Path | None = None) -> list[str]:
    """The command that brings the small model's server back, where one is
    written beside its address (``"restart": [...]``); [] when none is."""
    path = (home or Path.home() / ".cortiva") / CONFIG_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    cmd = data.get("restart") if isinstance(data, dict) else None
    if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) and c for c in cmd):
        return []
    return list(cmd)


def http_ask(cfg: dict[str, str], *, timeout: float = 45.0) -> Ask:
    """An ``ask`` that puts one question to an OpenAI-compatible server."""

    def _post(prompt: str) -> str:
        body = json.dumps(
            {
                "model": cfg.get("model") or "default",
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 500,
                "temperature": 0.2,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            cfg["url"] + "/chat/completions",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8"))
        return str(data["choices"][0]["message"].get("content") or "")

    async def ask(prompt: str) -> str:
        return await asyncio.to_thread(_post, prompt)

    return ask


# ----------------------------------------------------------------------
# What the watcher is told
# ----------------------------------------------------------------------


def step_line(tool_name: str, tool_input: dict[str, Any] | None) -> str:
    """One step of a session, as a line the small model can read."""
    inp = tool_input or {}
    what = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("url") or ""
    return f"{tool_name}: {' '.join(str(what).split())}"[:180]


def _dir(agent_dir: Path) -> Path:
    return agent_dir / WATCH_DIR


def saw(agent_dir: Path, kind: str, **fields: Any) -> None:
    """Tell the watcher something happened. Cheap: one line appended."""
    d = _dir(agent_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
        with (d / SEEN_FILE).open("a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": kind, "at": time.time(), **fields}, default=str) + "\n")
    except OSError:
        pass


def waiting(agent_dir: Path) -> int:
    """How many things the watcher has been told and not yet thought about."""
    return len(_unread(agent_dir)[0])


def _unread(agent_dir: Path) -> tuple[list[dict[str, Any]], int]:
    d = _dir(agent_dir)
    try:
        lines = (d / SEEN_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], 0
    try:
        done = int((d / CURSOR_FILE).read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        done = 0
    done = min(done, len(lines))
    out: list[dict[str, Any]] = []
    for ln in lines[done:]:
        try:
            ev = json.loads(ln)
        except ValueError:
            ev = {}
        out.append(ev if isinstance(ev, dict) else {})
    return out, done


def _advance(agent_dir: Path, to: int) -> None:
    d = _dir(agent_dir)
    try:
        lines = (d / SEEN_FILE).read_text(encoding="utf-8").splitlines()
        if to >= 400:
            # Keep the file short: drop what has been thought about.
            (d / SEEN_FILE).write_text("".join(ln + "\n" for ln in lines[to:]), encoding="utf-8")
            to = 0
        (d / CURSOR_FILE).write_text(str(to), encoding="utf-8")
    except OSError:
        pass


# ----------------------------------------------------------------------
# What the member knows how to do
# ----------------------------------------------------------------------


def load(agent_dir: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads((_dir(agent_dir) / STORE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return (
        [p for p in data if isinstance(p, dict) and p.get("kind")] if isinstance(data, list) else []
    )


def save(agent_dir: Path, procs: list[dict[str, Any]]) -> None:
    d = _dir(agent_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / (STORE_FILE + ".tmp")
        tmp.write_text(json.dumps(procs, indent=1), encoding="utf-8")
        tmp.replace(d / STORE_FILE)
    except OSError:
        pass


def _new(kind: str, now: float) -> dict[str, Any]:
    return {
        "id": f"p{int(now * 1000):x}",
        "kind": kind,
        "steps": "",
        "tried": 0,
        "held": 0,
        "came_back": 0,
        "traps": [],
        "whys": [],
        "tasks": [],
        "open": [],
        "backs": {},
        "made": now,
        "last": now,
    }


def _by_task(procs: list[dict[str, Any]], task_key: str) -> dict[str, Any] | None:
    if not task_key:
        return None
    return next((p for p in procs if task_key in (p.get("tasks") or [])), None)


def _first_line(reply: str) -> str:
    for ln in str(reply or "").splitlines():
        ln = ln.strip().strip("`*").strip()
        if ln:
            return ln
    return ""


def _kinds_listed(procs: list[dict[str, Any]]) -> str:
    return "\n".join(f"{i}. {p['kind']}" for i, p in enumerate(procs, 1)) or "(none yet)"


def _what_was_done(ev: dict[str, Any]) -> str:
    parts: list[str] = []
    notes = [n for n in ev.get("notes") or [] if isinstance(n, dict)]
    wrote = [str(n.get("text") or "") for n in notes if n.get("kind") == "procedure"]
    if wrote:
        parts.append("Their own write-up of how:\n" + "\n".join(wrote)[:1500])
    trail = [str(s) for s in ev.get("trail") or []][-MAX_STEPS_SEEN:]
    if trail:
        parts.append("Steps taken, in order:\n" + "\n".join(trail)[:2500])
    said = str(ev.get("said") or "").strip()
    if said:
        parts.append("What they reported at the end:\n" + said[:500])
    return "\n\n".join(parts) or "(nothing recorded)"


async def _which_kind(ask: Ask, ev: dict[str, Any], procs: list[dict[str, Any]]) -> tuple[str, Any]:
    """('same', procedure) | ('new', kind) | ('once', None).

    Two small questions, not one with three answers: asked all at once, a
    4B model answered ``SAME 1`` against an empty book (Mini-2, 3 Dec 2026).
    """
    work = (
        f"A colleague was asked to do this:\n{str(ev.get('desc') or '')[:400]}\n\n"
        f"{_what_was_done(ev)[:1800]}\n\n"
    )
    if procs:
        reply = _first_line(
            await ask(
                work + f"Kinds of work they already have a procedure for:\n{_kinds_listed(procs)}"
                "\n\nIs what they just did one of those kinds of work? Reply with the number "
                "of the kind, or NONE. Nothing else."
            )
        )
        m = re.search(r"\d+", reply)
        if m and not re.match(r"(?i)^none\b", reply) and 1 <= int(m.group(0)) <= len(procs):
            return "same", procs[int(m.group(0)) - 1]
    reply = _first_line(
        await ask(
            work + "Is this a kind of work that someone in their job will have to do again, "
            "on another occasion? If yes, name the kind of work in at most ten words, the way "
            "a handbook chapter would be titled, with no ticket numbers and no people's "
            "names (for example: Rebase a pull request that conflicts with main). If it is "
            "a one-off that will not come again, reply ONCE. Reply with the name or ONCE, "
            "nothing else."
        )
    )
    reply = re.sub(r"(?i)^(new|kind|name)\s*[:\-]\s*", "", reply).strip(" .\"'")
    if re.match(r"(?i)^once\b", reply) or len(reply) < 6:
        return "once", None
    return "new", " ".join(reply.split())[:120]


def _shows_how(ev: dict[str, Any]) -> bool:
    """Is there anything here that says how the work was done?"""
    notes = [n for n in ev.get("notes") or [] if isinstance(n, dict)]
    return any(n.get("kind") == "procedure" for n in notes) or len(ev.get("trail") or []) >= 2


_ADDRESS_RE = re.compile(r"https?://[^\s/'\"`<>)]+")


async def _steps(ask: Ask, proc: dict[str, Any], ev: dict[str, Any]) -> str:
    """The procedure rewritten from what was done. Empty when what was done
    is not on record, or when the answer names somewhere the record does
    not: given only a title, a 4B model wrote eight confident steps for a
    dashboard that does not exist (Mini-2, 3 Dec 2026)."""
    if not _shows_how(ev):
        return ""
    done = _what_was_done(ev)
    reply = await ask(
        f"You keep a colleague's book of procedures. This one is for: {proc['kind']}\n\n"
        f"The procedure as it reads now:\n{proc.get('steps') or '(not written yet)'}\n\n"
        f"They have just done this kind of work again.\n{done}\n\n"
        "Write the procedure as it should now read: at most eight numbered steps, in order. "
        "Use only commands, paths, tools and addresses that appear above: add nothing from "
        "your own knowledge. Replace anything that belongs to this one piece of work (a "
        "ticket number, a branch name) with a <placeholder>. Leave out steps that were "
        "detours. If what is above does not show how the work was done, reply: NOT ENOUGH. "
        "Reply with the steps only."
    )
    if re.match(r"(?i)^\W*not enough", str(reply or "")):
        return ""
    lines = [ln.rstrip() for ln in str(reply or "").splitlines() if ln.strip()]
    steps = "\n".join(lines[:12])[:2500]
    shown = done + "\n" + str(proc.get("steps") or "")
    if any(a not in shown for a in _ADDRESS_RE.findall(steps)):
        return ""
    return steps


async def _trap(ask: Ask, proc: dict[str, Any], text: str) -> None:
    traps: list[str] = proc.setdefault("traps", [])
    listed = "\n".join(f"{i}. {t}" for i, t in enumerate(traps, 1)) or "(none yet)"
    reply = _first_line(
        await ask(
            f"A colleague doing this kind of work ({proc['kind']}) lost time to a false step "
            f"and wrote down how they got past it:\n{text[:900]}\n\n"
            f"Traps already written down for this kind of work:\n{listed}\n\n"
            "If it is one of those, reply SAME. Otherwise reply with one line for the next "
            "person: what goes wrong, as it looks -> what fixes it. No ticket numbers."
        )
    )
    if not reply or re.match(r"(?i)^same\b", reply) or len(reply) < 12:
        return
    traps.append(reply[:400])
    del traps[:-MAX_TRAPS]


async def _why_back(ask: Ask, proc: dict[str, Any], before: dict[str, Any], reason: str) -> str:
    reply = _first_line(
        await ask(
            f"A colleague did this kind of work: {proc['kind']}\n"
            f"The piece of work: {str(before.get('desc') or '')[:300]}\n"
            f"They reported it done, saying: {str(before.get('said') or '')[:400]}\n\n"
            f"It has come back to them. What is known about why: {reason[:500] or 'nothing'}\n\n"
            "If this is simply work that is meant to be done again and again (a regular "
            "check, a daily round), reply with the one word: routine.\n"
            "Otherwise, in one sentence, why did the way it was done not hold? If nothing "
            "here says, reply: not known."
        )
    )
    return reply[:400] or "not known"


async def reported_done(
    ask: Ask, proc: dict[str, Any], desc: str, task_key: str
) -> dict[str, Any] | None:
    """The earlier report, if this piece of work was already reported done
    and has not yet been seen to hold. The same work comes round under new
    words (a review of one pull request was asked for twice in twenty
    minutes, worded differently: Mini-2, 3 Dec 2026), so where the words
    differ the small model is asked."""
    opened = [o for o in proc.get("open") or [] if isinstance(o, dict)][-6:]
    if not opened:
        return None
    exact = [o for o in opened if o.get("task_key") == task_key]
    if exact:
        return exact[-1]
    # Work made from one template opens with the same two hundred characters
    # (two different ideas were taken for one: Mini-2, 3 Dec 2026).
    listed = "\n".join(f"{i}. {str(o.get('desc'))[:600]}" for i, o in enumerate(opened, 1))
    reply = _first_line(
        await ask(
            f"A colleague has been asked to do this:\n{desc[:600]}\n\n"
            f"Pieces of work they recently reported done:\n{listed}\n\n"
            "Is what they are asked now the very same piece of work as one of those (the "
            "same pull request, the same document, the same person to answer), given to "
            "them again? Work of the same kind on a different thing does not count. Reply "
            "with the number, or NONE. Nothing else."
        )
    )
    m = re.search(r"\d+", reply)
    if not m or re.match(r"(?i)^none\b", reply) or not 1 <= int(m.group(0)) <= len(opened):
        return None
    return opened[int(m.group(0)) - 1]


def _came_back(proc: dict[str, Any], task_key: str, why: str, now: float) -> dict[str, Any] | None:
    """Count a piece of work that was reported done and is with the member again."""
    opened = [o for o in proc.get("open") or [] if o.get("task_key") == task_key]
    if not opened:
        return None
    before = opened[-1]
    proc["open"] = [o for o in proc.get("open") or [] if o.get("task_key") != task_key]
    proc["came_back"] = int(proc.get("came_back") or 0) + 1
    back = proc.setdefault("backs", {}).setdefault(task_key, {"n": 0})
    back["n"] = int(back.get("n") or 0) + 1
    back["desc"] = str(before.get("desc") or "")[:200]
    back["why"] = why
    whys: list[dict[str, Any]] = proc.setdefault("whys", [])
    whys.append({"at": now, "why": why})
    del whys[:-MAX_WHYS]
    return before


async def think(
    agent_dir: Path, ask: Ask, *, now: float | None = None, limit: int = 4
) -> list[dict[str, Any]]:
    """Think about what has been seen since last time. Returns what changed,
    one entry each: ``{"what": "new"|"again"|"back"|"once", "kind": ...}``."""
    now = time.time() if now is None else now
    events, done = _unread(agent_dir)
    if not events:
        return []
    procs = load(agent_dir)
    out: list[dict[str, Any]] = []
    taken = 0
    for ev in events:
        if taken >= limit:
            break
        done += 1
        kind = ev.get("kind")
        key = str(ev.get("task_key") or "")
        if kind == "back":
            proc = _by_task(procs, key)
            if proc is None:
                continue
            opened = [o for o in proc.get("open") or [] if o.get("task_key") == key]
            if not opened:
                continue
            taken += 1
            why = await _why_back(ask, proc, opened[-1], str(ev.get("why") or ""))
            _came_back(proc, key, why, now)
            out.append({"what": "back", "kind": proc["kind"], "why": why, "id": proc["id"]})
            continue
        if kind == "failed":
            proc = _by_task(procs, key)
            if proc is not None:
                whys = proc.setdefault("whys", [])
                whys.append({"at": now, "why": "the session failed: " + str(ev.get("why"))[:200]})
                del whys[:-MAX_WHYS]
            continue
        if kind != "did":
            continue
        taken += 1
        proc = _by_task(procs, key)
        what = "again"
        if proc is None:
            verdict, got = await _which_kind(ask, ev, procs)
            if verdict == "once":
                out.append({"what": "once", "kind": str(ev.get("desc") or "")[:80]})
                continue
            if verdict == "new":
                proc = _new(str(got), now)
                procs.append(proc)
                what = "new"
            else:
                proc = got
        assert proc is not None
        earlier = await reported_done(ask, proc, str(ev.get("desc") or ""), key)
        if earlier is not None and earlier.get("task_key"):
            # The same piece of work, whatever it was called this time.
            key = str(earlier["task_key"])
        if key and any(o.get("task_key") == key for o in proc.get("open") or []):
            # Reported done before, and here it is being done again.
            before = [o for o in proc["open"] if o.get("task_key") == key][-1]
            why = await _why_back(
                ask, proc, before, "it was given to them again. This time: " + str(ev.get("said"))
            )
            if re.match(r"(?i)^routine\b", why):
                # A regular round: the last one was done, and here is the next.
                proc["open"] = [o for o in proc["open"] if o.get("task_key") != key]
                proc["held"] = int(proc.get("held") or 0) + 1
            else:
                _came_back(proc, key, why, now)
                out.append({"what": "back", "kind": proc["kind"], "why": why, "id": proc["id"]})
        notes = [n for n in ev.get("notes") or [] if isinstance(n, dict)]
        wrote_how = any(n.get("kind") == "procedure" for n in notes)
        if not proc.get("steps") or wrote_how:
            steps = await _steps(ask, proc, ev)
            if steps:
                proc["steps"] = steps
        for n in notes:
            if n.get("kind") == "recovery" and str(n.get("text") or "").strip():
                await _trap(ask, proc, str(n["text"]))
        proc["tried"] = int(proc.get("tried") or 0) + 1
        proc["last"] = now
        if key:
            tasks: list[str] = proc.setdefault("tasks", [])
            if key not in tasks:
                tasks.append(key)
                del tasks[:-40]
            proc.setdefault("open", []).append(
                {
                    "task_key": key,
                    "at": now,
                    "desc": str(ev.get("desc") or "")[:600],
                    "said": str(ev.get("said") or "")[:400],
                }
            )
        out.append({"what": what, "kind": proc["kind"], "id": proc["id"]})
    save(agent_dir, procs)
    _advance(agent_dir, done)
    return out


def settle(agent_dir: Path, *, now: float | None = None) -> list[dict[str, Any]]:
    """Work reported done that has stayed done is counted as held."""
    now = time.time() if now is None else now
    procs = load(agent_dir)
    held: list[dict[str, Any]] = []
    for p in procs:
        still: list[dict[str, Any]] = []
        for o in p.get("open") or []:
            if now - float(o.get("at") or now) >= HELD_AFTER_S:
                p["held"] = int(p.get("held") or 0) + 1
                held.append({"what": "held", "kind": p["kind"], "id": p["id"], "steps": p["steps"]})
            else:
                still.append(o)
        p["open"] = still
    if held:
        save(agent_dir, procs)
    return held


# ----------------------------------------------------------------------
# What the member is shown
# ----------------------------------------------------------------------


def _record(p: dict[str, Any]) -> str:
    tried, held, back = (int(p.get(k) or 0) for k in ("tried", "held", "came_back"))
    waiting_on = len(p.get("open") or [])
    parts = [f"done {tried} time{'s' if tried != 1 else ''}"]
    if held:
        parts.append(f"{held} stayed done")
    if back:
        parts.append(f"{back} came back")
    if waiting_on:
        parts.append(f"{waiting_on} too recent to say")
    return ", ".join(parts)


async def match(agent_dir: Path, desc: str, task_key: str, ask: Ask) -> dict[str, Any] | None:
    """The procedure for the kind of work a task is, if the member has one."""
    procs = load(agent_dir)
    known = _by_task(procs, task_key)
    if known is not None:
        return known
    have = [p for p in procs if p.get("steps")]
    if not have:
        return None
    reply = _first_line(
        await ask(
            f"A colleague is about to do this:\n{desc[:400]}\n\n"
            f"Kinds of work they have a written procedure for:\n{_kinds_listed(have)}\n\n"
            "Is it one of those kinds of work? Reply with the number of the kind, or NONE. "
            "Nothing else."
        )
    )
    m = re.search(r"\d+", reply)
    if not m or re.match(r"(?i)^none\b", reply) or not 1 <= int(m.group(0)) <= len(have):
        return None
    return have[int(m.group(0)) - 1]


def _ago(seconds: float) -> str:
    if seconds < 5400:
        return f"{max(1, round(seconds / 60))} minutes"
    if seconds < 172800:
        return f"{round(seconds / 3600)} hours"
    return f"{round(seconds / 86400)} days"


def block(
    p: dict[str, Any],
    task_key: str = "",
    *,
    earlier: dict[str, Any] | None = None,
    now: float | None = None,
) -> str:
    """A procedure, as shown to the session about to do that kind of work."""
    lines = [
        f"## 🧰 You have done this kind of work before: {p['kind']}",
        f"Your record on it: {_record(p)}. Whether it stayed done is what the world "
        "showed afterwards, not what was reported.",
    ]
    back_key = str((earlier or {}).get("task_key") or task_key)
    back = (p.get("backs") or {}).get(back_key) if back_key else None
    if back and int(back.get("n") or 0) >= 1:
        n = int(back["n"])
        lines.append(
            f"\nThis same piece of work has come back to you {n} time{'s' if n != 1 else ''} "
            f"after being reported done. Last time, why it did not hold: {back.get('why')}. "
            "Done the same way it will come back again: change the way, or say plainly what "
            "stops it and who can move that."
        )
    if earlier is not None:
        since = (time.time() if now is None else now) - float(earlier.get("at") or 0)
        lines.append(
            f"\nYou reported this same piece of work done {_ago(since)} ago, saying: "
            f'"{str(earlier.get("said") or "")[:300]}"\n'
            "It is with you again. First find out what has changed since then. If nothing "
            "has, do not do it over: say that it stands and what it now waits on. If "
            "something has, do only what that change calls for."
        )
        task_key = str(earlier.get("task_key") or task_key)
    if p.get("steps"):
        lines.append("\nHow you do it:\n" + str(p["steps"]))
    if p.get("traps"):
        lines.append("\nTraps you have met:\n" + "\n".join(f"- {t}" for t in p["traps"]))
    whys = [str(w.get("why")) for w in p.get("whys") or [] if w.get("why") != "not known"]
    if whys:
        lines.append("\nWhen it did not hold:\n" + "\n".join(f"- {w}" for w in whys[-3:]))
    lines.append(
        "\nStart from this. Where a step is wrong now, do what works and write the "
        "correction in your debrief; the procedure is rewritten from what you did."
    )
    return "\n".join(lines)


def mind_block(agent_dir: Path, *, limit: int = 8) -> str:
    """What the member knows how to do, for the mind that plans the work."""
    procs = sorted(load(agent_dir), key=lambda p: float(p.get("last") or 0), reverse=True)
    if not procs:
        return ""
    lines = [
        "## 🧰 What you know how to do, from your own work",
        "Kept by watching what you did and whether it stayed done.",
    ]
    for p in procs[:limit]:
        lines.append(f"- {p['kind']} ({_record(p)})")
    returned = [
        (int(b.get("n") or 0), str(b.get("desc") or k), str(b.get("why") or "not known"))
        for p in procs
        for k, b in (p.get("backs") or {}).items()
        if int(b.get("n") or 0) >= 2
    ]
    if returned:
        lines.append("\nReported done and back with you more than once:")
        for n, desc, why in sorted(returned, reverse=True)[:4]:
            lines.append(f"- {n} times: {desc[:120]}. Why it did not hold: {why}")
    return "\n".join(lines)


def markdown(procs: list[dict[str, Any]]) -> str:
    """The procedures as a section of the member's procedures file."""
    out = [MD_START, "## Learned from my own work", ""]
    for p in sorted(procs, key=lambda p: float(p.get("last") or 0), reverse=True)[:20]:
        if not p.get("steps"):
            continue
        out += [f"### {p['kind']}", f"*{_record(p)}*", "", str(p["steps"]), ""]
        if p.get("traps"):
            out += ["Traps:", *[f"- {t}" for t in p["traps"]], ""]
    out.append(MD_END)
    return "\n".join(out)


def write_markdown(agent_dir: Path) -> bool:
    """Keep the learned section of ``identity/procedures.md`` current.
    Everything outside the section is left as it is."""
    procs = [p for p in load(agent_dir) if p.get("steps")]
    path = agent_dir / "identity" / "procedures.md"
    if not procs or not path.parent.is_dir():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        text = ""
    section = markdown(procs)
    if MD_START in text and MD_END in text:
        head, rest = text.split(MD_START, 1)
        new = head + section + rest.split(MD_END, 1)[1]
    else:
        new = text.rstrip() + "\n\n" + section + "\n"
    if new == text:
        return False
    try:
        path.write_text(new, encoding="utf-8")
    except OSError:
        return False
    return True
