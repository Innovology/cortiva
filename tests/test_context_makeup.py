"""What a long context is made of is said in the log, part by part."""

from __future__ import annotations

import logging
from types import SimpleNamespace

from cortiva.core.context import makeup
from cortiva.core.fabric import Fabric


def _context() -> str:
    identity = "# Ana (Bookkeeper) — Responsibilities\n\n## Primary\nKeep the books.\n"
    page = "## 🧭 The way to the end: Books closed each month\n" + "1. a stage\n" * 4000
    floor = "## 🏭 Your factory floor\n\n" + "- **digest** (ready): sends it\n" * 900
    plan = "# ana — Plan\n\n- [ ] Match the 14 bank lines\n"
    return "\n\n---\n\n".join([identity, page, floor, plan])


def test_a_context_is_told_by_its_largest_parts() -> None:
    said = makeup(_context(), top=2)
    assert said.startswith(f"{len(_context()):,} characters in 5 parts. The largest: ")
    # Named by its first line, the largest first, with its size.
    first, second = said.split("The largest: ")[1].split("; ")[:2]
    assert first.endswith("## 🧭 The way to the end: Books closed each month")
    assert int(first.split(" ")[0].replace(",", "")) > 40_000
    assert second.endswith("## 🏭 Your factory floor")
    assert "; the other 3 are " in said
    assert makeup("") == "0 characters in 0 parts"
    assert makeup("one line") == "8 characters in 1 parts. The largest: 8 one line"


def test_a_long_context_is_sized_in_the_log_and_a_short_one_is_not(caplog) -> None:
    fab = Fabric.__new__(Fabric)
    ana = SimpleNamespace(id="ana")
    with caplog.at_level(logging.INFO, logger="cortiva.fabric"):
        fab._note_context(ana, "execute", "## Plan\n- [ ] one thing\n")
        assert not [r for r in caplog.records if "Context for" in r.getMessage()]
        fab._note_context(ana, "execute", _context())
    lines = [r.getMessage() for r in caplog.records if "Context for" in r.getMessage()]
    assert len(lines) == 1 and lines[0].startswith("Context for ana (execute): ")
    assert "The way to the end" in lines[0] and "Your factory floor" in lines[0]
    # Sizing a context never stops the thought it was built for.
    fab._note_context(ana, "replan", None)  # type: ignore[arg-type]
