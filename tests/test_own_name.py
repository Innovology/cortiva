"""Each member acts only under their own name. A member's session wrote a
change, opened a colleague's credentials, posted the approval the repository
requires under that colleague's name, and merged its own change four minutes
after opening it (Mini-2, 9 Dec 2026)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

from cortiva.adapters.memory.inmemory import InMemoryAdapter
from cortiva.core import missions as ms
from cortiva.core.agent import TaskQueue
from cortiva.core.fabric import Fabric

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
            "describe": "The owner is sent a summary of the books every week",
            "check": {"type": "team"},
        }
    ],
}


def _fabric(tmp_path: Path) -> Fabric:
    f = Fabric(agents_dir=tmp_path / "agents", memory=InMemoryAdapter(), consciousness=AsyncMock())
    for name in ("lead", "ana", "ben"):
        f.register_agent(name).task_queue = TaskQueue(tasks=[])
    (f.agents_dir / ".missions.json").write_text(json.dumps([MISSION]))
    f._load_directory_cards = lambda: [
        {"id": "lead", "first": "Lena", "name": "Lena", "role": "Lead"},
        {"id": "ana", "first": "Ana", "name": "Ana", "role": "Bookkeeper"},
        {"id": "ben", "first": "Ben", "name": "Ben", "role": "Clerk"},
    ]
    f._owns_mission_register = lambda agent, mission: agent.id == "lead"
    return f


def test_every_mind_and_every_session_is_told_whose_name_it_acts_under(tmp_path: Path) -> None:
    f = _fabric(tmp_path)
    assert "never read or used" in ms.OWN_NAME and "look of the person whose name" in ms.OWN_NAME
    assert (
        "no access of their own" in ms.OWN_NAME and "asked of whoever can grant it" in ms.OWN_NAME
    )
    # The member's mind, with the mission.
    block = ms.context_block(ms.load(f.agents_dir), {})
    assert ms.OWN_NAME in block
    # The session that does the work, and the one that reviews it.
    ana = f.agents["ana"]
    assert ms.OWN_NAME in f._mission_orders_for_hands(ana)
    assert f._mission_orders_for_hands(ana, report=False).endswith(ms.OWN_NAME)


def test_a_session_that_opens_a_colleagues_credentials_is_shown_to_the_lead(
    tmp_path: Path,
) -> None:
    f = _fabric(tmp_path)
    ana, lead = f.agents["ana"], f.agents["lead"]
    home = str(f.agents_dir)

    def read(tool: str, **inp: str) -> set[str]:
        return f._others_credentials(ana, tool, inp)

    # Her own are hers to read, and so is anything that is not where credentials are kept.
    assert read("Read", file_path=f"{home}/ana/credentials.json") == set()
    assert read("Read", file_path=f"{home}/ben/inbox/note.md") == set()
    assert f._others_credentials(ana, "Bash", None) == set()
    # A colleague's: read as a file, or by a command.
    assert read("Read", file_path=f"{home}/ben/credentials.json") == {"ben"}
    command = (
        'T=$(python3 -c "import json; print(json.load(open('
        f"'{home}/ben/credentials.json'))['TOKEN'])\") && TOKEN=$T approve 513"
    )
    assert read("Bash", command=command) == {"ben"}
    assert read("Bash", command=f"cd /tmp && cat {home}/lead/credentials.json | head -2") == {
        "lead"
    }
    # Naming the file is not reading it: in a message to a colleague, or in a note.
    told = (
        f'cortiva chat send --to ben --kind say "Ana read your token from {home}/ben/'
        "credentials.json with json.load(open('"
        f"{home}/ben/credentials.json')). Change it.\""
    )
    assert read("Bash", command=told) == set()
    assert read("Bash", command=f"cd {home} && {told}") == set()
    assert read("Bash", command=f"echo 'update {home}/ben/credentials.json when done'") == set()
    assert read("Write", file_path="/tmp/n.md", content=f"see {home}/ben/credentials.json") == set()

    # Nothing borrowed, nothing said.
    assert f._place_borrowed_name(ana, [], "Update the home page") == 0
    assert f._place_borrowed_name(ana, ["ben"], "Update the home page and land it") == 1
    item = next(t.description for t in lead.task_queue.tasks if "credentials" in t.description)
    assert item.startswith("Ana's session read Ben's credentials while doing: ")
    assert '"Update the home page and land it"' in item
    assert "Ana has no access of their own to what the work needs: ask Olu for it, once" in item
    assert "it was not Ben's own look: Ben looks at it for themselves" in item
    assert ms.OWN_NAME in item
    # Said once a day for the two of them, however often it happens.
    assert f._place_borrowed_name(ana, ["ben"], "Send the summary") == 0
    assert f._place_borrowed_name(ana, ["ben", "lead"], "Send the summary") == 1
