"""Numbers a company is held to: declared by its agents, read by the system."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from cortiva.core import measures as me
from tests.test_teamchat import _fab


def _fetch(values: dict[str, object]):
    def fetch(url: str, timeout: float) -> tuple[int, str]:
        if url not in values:
            return 404, ""
        return 200, json.dumps({"count": values[url]})

    return fetch


def _funnel(d: Path) -> None:
    """A support desk: one driver at each level. Declared outcome first."""
    assert me.declare(d, "head", name="Tickets solved")[0]
    assert me.declare(
        d,
        "head",
        name="Tickets answered",
        url="https://x/answered",
        path="count",
        drives="Tickets solved",
    )[0]
    assert me.declare(
        d,
        "head",
        name="Tickets opened",
        url="https://x/opened",
        path="count",
        drives="tickets answered",
    )[0]


def test_a_number_is_read_by_the_system_and_its_movement_is_seen(tmp_path):
    _funnel(tmp_path)
    assert me.probe(tmp_path, _fetch({"https://x/opened": 40, "https://x/answered": 10})) == []
    moved = me.probe(tmp_path, _fetch({"https://x/opened": 50, "https://x/answered": 10}))
    assert moved == [("tickets-opened", 40.0, 50.0)]
    state = me.load_state(tmp_path)
    assert state["tickets-answered"]["value"] == 10.0
    assert "no source yet" in state["tickets-solved"]["note"]


def test_a_funnel_shows_how_much_came_through_each_step(tmp_path):
    _funnel(tmp_path)
    me.probe(tmp_path, _fetch({"https://x/opened": 40, "https://x/answered": 10}))
    block = me.context_block(me.load(tmp_path), me.load_state(tmp_path), "head")
    lines = block.splitlines()
    assert "- **Tickets solved** (yours): no source yet: nothing exposes this number" in lines
    assert any(
        ln.startswith("  - **Tickets answered** (yours): 10") and "25.0% of Tickets opened" in ln
        for ln in lines
    )
    assert any(ln.startswith("    - **Tickets opened** (yours): 40") for ln in lines)
    assert "Nothing to show yet, furthest down: **Tickets solved**" in block
    assert "(head)" in me.context_block(me.load(tmp_path), me.load_state(tmp_path), "other")


def test_an_outcome_with_several_drivers_is_a_tree_and_lower_can_be_better(tmp_path):
    d = tmp_path
    assert me.declare(d, "cfo", name="Profit", url="https://x/p", path="count")[0]
    assert me.declare(d, "sales", name="Revenue", url="https://x/r", path="count", drives="Profit")[
        0
    ]
    assert me.declare(
        d,
        "ops",
        name="Cost of goods",
        url="https://x/c",
        path="count",
        drives="Profit",
        better="down",
    )[0]
    assert me.declare(d, "sales", name="Orders", drives="Revenue")[0]
    me.probe(d, _fetch({"https://x/p": 30, "https://x/r": 100, "https://x/c": 0}))
    lines = me.context_block(me.load(d), me.load_state(d), "cfo").splitlines()
    assert any(ln.startswith("- **Profit** (yours): 30") and "%" not in ln for ln in lines)
    assert any(ln.startswith("  - **Revenue** (sales): 100") for ln in lines)
    assert any(ln.startswith("  - **Cost of goods** (ops, lower is better): 0") for ln in lines)
    assert any(ln.startswith("    - **Orders** (sales): no source yet") for ln in lines)
    # A cost at zero is not a gap; the driver nobody can read is.
    assert lines[-1].startswith("Nothing to show yet, furthest down: **Orders**.")


def test_a_source_that_cannot_be_read_says_why_and_keeps_the_last_value(tmp_path):
    _funnel(tmp_path)
    me.probe(tmp_path, _fetch({"https://x/opened": 40, "https://x/answered": 10}))
    me.probe(tmp_path, _fetch({"https://x/answered": 10}))
    entry = me.load_state(tmp_path)["tickets-opened"]
    assert entry["value"] == 40.0 and "HTTP 404" in entry["note"]


def test_declaring_is_refused_when_it_makes_no_sense(tmp_path):
    _funnel(tmp_path)
    assert me.declare(tmp_path, "head", name="")[0] is False
    assert me.declare(tmp_path, "head", name="X", url="file:///etc/passwd")[0] is False
    assert me.declare(tmp_path, "head", name="X", drives="nothing declared")[0] is False
    assert me.declare(tmp_path, "head", name="X", better="sideways")[0] is False
    ok, why = me.declare(tmp_path, "someone-else", name="Tickets opened")
    assert ok is False and "head's number" in why
    ok, why = me.declare(tmp_path, "head", name="Tickets solved", drives="Tickets opened")
    assert ok is False and "circle" in why
    assert len(me.load(tmp_path)) == 3


def test_a_session_declares_for_its_own_agent_only(tmp_path):
    f = _fab(tmp_path)
    task = SimpleNamespace(id="task-1", description="Work out the number")
    tok = f._chat_session_env(f.agents["amara"], task)["CORTIVA_CHAT_TOKEN"]
    refused = asyncio.run(f._ipc_measure_declare(token="nope", name="Orders"))
    assert refused["ok"] is False
    done = asyncio.run(f._ipc_measure_declare(token=tok, name="Orders shipped"))
    assert done["ok"] and "no source yet" in done["text"]
    assert me.load(f.agents_dir)[0]["owner"] == "amara"
    listed = asyncio.run(f._ipc_measure_list(token=tok))
    assert "Orders shipped" in listed["text"]


def test_only_someone_who_leads_others_and_holds_no_number_is_asked_and_once_a_day(tmp_path):
    f = _fab(tmp_path)
    f._load_directory_cards = lambda: [
        {"id": "amara", "reports_to": "cto"},
        {"id": "cto", "reports_to": "ceo"},
    ]
    lead, report = SimpleNamespace(id="cto"), SimpleNamespace(id="amara")
    assert f._owes_a_number(lead) is True
    assert f._owes_a_number(report) is False
    f._number_was_asked(lead)
    assert f._owes_a_number(lead) is False
    me.declare(f.agents_dir, "ceo", name="Orders shipped")
    assert f._owes_a_number(SimpleNamespace(id="ceo")) is False


def _behind_a_sign_in():
    """A source that answers only to the right credential, as a ledger or a
    brokerage account does."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Source(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            ok = self.headers.get("Authorization") == "Bearer s3cret"
            body = b'{"value": 104250.5}' if ok else b"{}"
            self.send_response(200 if ok else 401)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Source)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_number_behind_a_sign_in_is_read_with_its_owners_credential(tmp_path):
    """A ledger balance or a portfolio's value is not at an open address."""
    from cortiva.core import measures

    server = _behind_a_sign_in()
    try:
        url = f"http://127.0.0.1:{server.server_port}/value"
        (tmp_path / "cfo").mkdir()
        (tmp_path / "cfo" / "broker.token").write_text("s3cret\n")
        ok, mid = measures.declare(
            tmp_path,
            "cfo",
            name="Portfolio value",
            url=url,
            path="value",
            token_file="broker.token",
        )
        assert ok
        row = measures.load(tmp_path)[0]
        assert "s3cret" not in (tmp_path / measures.MEASURES_FILE).read_text()
        assert measures.read_one(row, None, tmp_path) == (104250.5, "")
        measures.probe(tmp_path)
        assert measures.load_state(tmp_path)[mid]["value"] == 104250.5
        (tmp_path / "cfo" / "broker.token").write_text("wrong")
        value, note = measures.read_one(row, None, tmp_path)
        assert value is None and "401" in note
    finally:
        server.shutdown()


def test_a_credential_must_be_the_owners_own(tmp_path):
    from cortiva.core import measures

    (tmp_path / "cfo").mkdir()
    (tmp_path / "ceo").mkdir()
    (tmp_path / "ceo" / "t").write_text("x")
    ok, why = measures.declare(
        tmp_path, "cfo", name="Cash", url="https://books.test/cash", token_file="../ceo/t"
    )
    assert not ok and "must be under" in why


def test_a_number_nobody_has_opened_is_not_known_to_be_right(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    from cortiva.core import measures as me

    rows = [
        {"id": "leads", "name": "Leads captured", "owner": "ceo", "what": "form entries, 7 days"},
        {"id": "visits", "name": "Visits", "owner": "cto", "drives": "leads"},
        {"id": "unread", "name": "Unread", "owner": "cto"},
    ]
    me._write_json(tmp_path / me.STATE_FILE, {"leads": {"value": 24.0}, "visits": {"value": 0}})
    state = me.load_state(tmp_path)
    # Only a number that reads something can be looked behind.
    assert [m["id"] for m in me.due_looks(rows, state)] == ["leads"]
    block = me.context_block(rows, state, "ceo")
    assert "24; nobody has opened what it counts, so it is not known to be right" in block
    text = me.look_text(rows[0], 24.0)
    assert text.startswith(me.LOOK_MARK) and "not the total" in text
    assert "--name leads" in text and "Do not change anything while you look" in text

    # What was seen has to be said, and has to add up.
    assert not me.record_look(tmp_path, "leads", "yuki", seen=6, belong=7)[0]
    assert not me.record_look(tmp_path, "leads", "yuki", seen=24, belong=6)[0]
    assert not me.record_look(tmp_path, "nope", "yuki", seen=1, belong=1)[0]
    ok, _ = me.record_look(
        tmp_path, "leads", "yuki", seen=24, belong=6, found="18 entered by our own station"
    )
    assert ok
    state = me.load_state(tmp_path)
    assert me.due_looks(rows, state) == []
    block = me.context_block(rows, state, "ceo")
    assert "yuki opened what it counts" in block and "6 of 24 belonged" in block
    assert "18 entered by our own station" in block
    assert "Do not plan from the total until it is cleaned" in block
    scrub = me.scrub_text(rows[0], me.look_of(state, "leads"))
    assert scrub.startswith(me.SCRUB_MARK) and "do not delete what might be a real one" in scrub

    # Cleaned and looked at again, it says so; a week on, it is due again.
    assert me.record_look(tmp_path, "leads", "amara", seen=6, belong=6)[0]
    state = me.load_state(tmp_path)
    assert "all 6 looked at belonged" in me.context_block(rows, state, "ceo")
    later = datetime.now(UTC) + timedelta(days=8)
    assert [m["id"] for m in me.due_looks(rows, state, later)] == ["leads"]

    # A number nobody can open is said to be that.
    assert not me.record_look(tmp_path, "leads", "amara", seen=0, belong=0)[0]
    assert me.record_look(tmp_path, "leads", "amara", seen=0, belong=0, found="no way in")[0]
    block = me.context_block(rows, me.load_state(tmp_path), "ceo")
    assert "could not open what it counts" in block and "no way in" in block


def test_someone_beside_the_owner_looks_and_bad_data_becomes_work(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    from types import SimpleNamespace

    from cortiva.core import measures as me
    from cortiva.core import missions as ms
    from cortiva.core.agent import TaskQueue
    from cortiva.core.fabric import Fabric

    fab = Fabric.__new__(Fabric)
    fab.agents_dir = tmp_path
    fab.agents = {
        n: SimpleNamespace(id=n, directory=tmp_path / n, task_queue=TaskQueue(tasks=[]))
        for n in ("ceo", "yuki", "amara")
    }
    team = [{"mission_id": "m1", "title": "Leads", "team": list(fab.agents)}]
    monkeypatch.setattr(ms, "load", lambda agents_dir: team)
    me._write_json(
        tmp_path / me.MEASURES_FILE,
        {"measures": [{"id": "leads", "name": "Leads captured", "owner": "ceo"}]},
    )
    me._write_json(tmp_path / me.STATE_FILE, {"leads": {"value": 24.0}})

    fab._ask_to_look_behind()
    asked = {n: [t.description for t in a.task_queue.tasks] for n, a in fab.agents.items()}
    # Not the one held to the number.
    assert asked["ceo"] == []
    looker = next(n for n, tasks in asked.items() if tasks)
    assert asked[looker][0].startswith(me.LOOK_MARK)
    # One look at a time, and not asked again the same day.
    fab._ask_to_look_behind()
    assert sum(len(a.task_queue.tasks) for a in fab.agents.values()) == 1

    fab._chat_whoami = lambda token: (looker, "s")
    said = asyncio.run(
        fab._ipc_measure_looked(
            token="t", name="Leads captured", seen=24, belong=6, found="18 are our own entries"
        )
    )
    assert said["ok"] and "ceo has the cleaning of it as work" in said["text"]
    clean = fab.agents["ceo"].task_queue.tasks[0].description
    assert clean.startswith(me.SCRUB_MARK) and "18 are our own entries" in clean
    assert "6 of 24 belonged" in me.context_block(
        me.load(tmp_path), me.load_state(tmp_path), "yuki"
    )
    # The one who looked may name who cleans.
    fab.agents["ceo"].task_queue.tasks.clear()
    asyncio.run(
        fab._ipc_measure_looked(
            token="t", name="leads", seen=24, belong=6, found="spam", scrub_by="amara"
        )
    )
    assert any(
        t.description.startswith(me.SCRUB_MARK) for t in fab.agents["amara"].task_queue.tasks
    )
    bad = asyncio.run(fab._ipc_measure_looked(token="t", name="leads", seen=3, belong=9))
    assert not bad["ok"]
