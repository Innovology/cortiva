"""A note a colleague's work session leaves in an inbox as a file is read."""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

from cortiva.core.fabric import Fabric


def _fabric(tmp_path: Path) -> tuple[Fabric, SimpleNamespace, Path]:
    fab = Fabric.__new__(Fabric)
    fab._load_directory_cards = lambda: [
        {"id": "ceo", "first": "Maren", "email": "maren@books.example"},
        {"id": "andre", "first": "Andre", "email": "andre@books.example"},
    ]
    agent = SimpleNamespace(id="cto", directory=tmp_path / "cto")
    inbox = agent.directory / "inbox"
    inbox.mkdir(parents=True)
    return fab, agent, inbox


def test_a_note_left_as_a_file_is_shown_once_with_who_it_is_from(tmp_path: Path) -> None:
    fab, agent, inbox = _fabric(tmp_path)
    (inbox / "2026-12-07-andre-pr-request.md").write_text(
        "---\nto: cto\nfrom: andre\ndate: 2026-12-07\n"
        'subject: "PR request: new article ready"\n---\n\n'
        "# PR Request\n\nPlease open a pull request for content/posts/due-diligence.md.\n"
    )
    (inbox / "2026-12-07-ceo-delegate-task-26.md").write_text(
        "---\nfrom: Maren (CEO)\nto: CTO (Samantha)\nre: task-26\ntype: directive\n---\n\n"
        "Review the runbook.\n"
    )
    (inbox / "scribble.md").write_text("Remember the bank mandate\n\nIt is due on Friday.\n")

    # A note left lately is something arrived, as mail is.
    assert fab._inbound_changed_since(agent, time.time()) is True
    notes = fab._inbox_notes(agent, inbox, inbox / "read")

    by = {n["from"]: n for n in notes}
    # Who it is from is an address the rest of the inbox can weigh, where one is known.
    assert set(by) == {"andre@books.example", "maren@books.example", "a colleague's work session"}
    article = by["andre@books.example"]
    assert article["subject"].startswith("PR request: new article ready (a note left in your inbox")
    assert "inbox/read/2026-12-07-andre-pr-request.md" in article["subject"]
    assert article["text"].startswith("# PR Request") and "due-diligence.md" in article["text"]
    assert by["maren@books.example"]["subject"].startswith("task-26")
    assert by["a colleague's work session"]["subject"].startswith("Remember the bank mandate")
    # Read once: they are filed, and a second look shows nothing.
    assert fab._inbound_changed_since(agent, time.time()) is False
    assert sorted(p.name for p in (inbox / "read").iterdir()) == [
        "2026-12-07-andre-pr-request.md",
        "2026-12-07-ceo-delegate-task-26.md",
        "scribble.md",
    ]
    assert fab._inbox_notes(agent, inbox, inbox / "read") == []


def test_notes_nobody_read_for_hours_are_filed_unread_and_the_rest_come_a_few_at_a_time(
    tmp_path: Path,
) -> None:
    fab, agent, inbox = _fabric(tmp_path)
    old = time.time() - 5 * 3600
    for i in range(40):
        p = inbox / f"old-{i}.md"
        p.write_text(f"---\nfrom: andre\nsubject: old {i}\n---\nstale\n")
        os.utime(p, (old, old))
    for i in range(9):
        p = inbox / f"new-{i}.md"
        p.write_text(f"---\nfrom: andre\nsubject: new {i}\n---\nfresh\n")
        os.utime(p, (time.time() - i * 60, time.time() - i * 60))

    first = fab._inbox_notes(agent, inbox, inbox / "read")

    # The newest few now; what went unread for hours is not delivered late as news.
    assert [n["subject"].split(" (")[0] for n in first] == [f"new {i}" for i in range(6)]
    assert len(list(inbox.glob("old-*.md"))) == 0 and len(list(inbox.glob("new-*.md"))) == 3
    second = fab._inbox_notes(agent, inbox, inbox / "read")
    assert [n["subject"].split(" (")[0] for n in second] == ["new 6", "new 7", "new 8"]
    assert list(inbox.glob("*.md")) == []
