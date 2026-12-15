"""A member's session is carried on while it is small, and renewed when it is not."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from cortiva.adapters.memory.inmemory import InMemoryAdapter
from cortiva.core.fabric import Fabric


def _fabric(tmp_path: Path) -> Fabric:
    return Fabric(
        agents_dir=tmp_path / "agents", memory=InMemoryAdapter(), consciousness=MagicMock()
    )


def _record(cwd: Path, sid: str, calls: list[tuple[int, int, int]]) -> None:
    """Write session *sid*'s record: one assistant line per (input, written, read)."""
    folder = cwd / ".claude" / "projects" / "-some-workspace"
    folder.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "user", "message": {"role": "user", "content": "go on"}})]
    for fresh, written, read in calls:
        lines.append(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "id": f"msg_{len(lines)}",
                        "usage": {
                            "input_tokens": fresh,
                            "cache_creation_input_tokens": written,
                            "cache_read_input_tokens": read,
                            "output_tokens": 200,
                        },
                    },
                }
            )
        )
    lines.append(json.dumps({"type": "user", "message": {"role": "user", "content": "x" * 50}}))
    (folder / f"{sid}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_a_small_session_is_carried_on(tmp_path: Path) -> None:
    fabric = _fabric(tmp_path)
    agent = fabric.register_agent("a-01")
    cwd = tmp_path / "ws"
    cwd.mkdir()
    (cwd / ".claude_session").write_text("s-small\n", encoding="utf-8")
    _record(cwd, "s-small", [(10, 18_000, 0), (12, 900, 18_010), (9, 1_200, 18_922)])

    assert fabric._carried_tokens(cwd, "s-small") == 9 + 1_200 + 18_922
    assert fabric._session_to_carry_on(agent, cwd) == "s-small"


def test_a_session_that_has_grown_is_not_carried_into_the_next_task(tmp_path: Path) -> None:
    fabric = _fabric(tmp_path)
    agent = fabric.register_agent("a-02")
    cwd = tmp_path / "ws"
    cwd.mkdir()
    (cwd / ".claude_session").write_text("s-grown", encoding="utf-8")
    _record(cwd, "s-grown", [(10, 20_000, 0), (14, 2_000, 465_000)])

    assert fabric._carried_tokens(cwd, "s-grown") == 467_014
    assert fabric._session_to_carry_on(agent, cwd) is None


def test_the_last_call_is_what_counts_not_the_largest(tmp_path: Path) -> None:
    """A session its own tool has since shortened is small again."""
    fabric = _fabric(tmp_path)
    agent = fabric.register_agent("a-03")
    cwd = tmp_path / "ws"
    cwd.mkdir()
    (cwd / ".claude_session").write_text("s-short", encoding="utf-8")
    _record(cwd, "s-short", [(10, 2_000, 300_000), (10, 30_000, 0)])

    assert fabric._session_to_carry_on(agent, cwd) == "s-short"


def test_a_session_with_no_record_is_carried_on_as_before(tmp_path: Path) -> None:
    fabric = _fabric(tmp_path)
    agent = fabric.register_agent("a-04")
    cwd = tmp_path / "ws"
    cwd.mkdir()
    assert fabric._session_to_carry_on(agent, cwd) is None  # nothing kept yet

    (cwd / ".claude_session").write_text("s-unknown", encoding="utf-8")
    assert fabric._carried_tokens(cwd, "s-unknown") is None
    assert fabric._session_to_carry_on(agent, cwd) == "s-unknown"


def test_a_long_record_is_read_from_its_end(tmp_path: Path) -> None:
    fabric = _fabric(tmp_path)
    cwd = tmp_path / "ws"
    cwd.mkdir()
    _record(cwd, "s-long", [(10, 1_000, 40_000)] * 4_000 + [(11, 500, 90_000)])
    record = next((cwd / ".claude" / "projects").glob("*/s-long.jsonl"))
    assert record.stat().st_size > fabric._SESSION_TAIL_BYTES

    assert fabric._carried_tokens(cwd, "s-long") == 90_511
