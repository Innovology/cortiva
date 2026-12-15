"""Shared test setup."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_stand_up_unless_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-up is held every day unless someone stops it, so a fabric
    with two agents holds one at its first heartbeat after the hour. A test
    that is not about the stand-up runs without one, whatever the time of
    day it is run at; a test that is about it sets the hour itself."""
    from cortiva.core import allhands

    monkeypatch.setattr(allhands, "DEFAULT_AT", "")


@pytest.fixture(autouse=True)
def _no_real_claude(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test launches the real ``claude``. Where it is installed, every
    agent a test put to sleep had its identity rewritten by the frontier
    model: a run of the suite spent the allowance of whoever ran it and
    waited on the network, and passed or stalled by how fast that answered.
    Here it is as it is where the program is not installed; a test that is
    about the call puts its own stand-in in place."""
    if request.node.path.name == "test_deep_think_resolve.py":
        return
    from cortiva.skills.claude_code_deep_think import wrapper

    def _absent(*_args: object, **_kwargs: object) -> None:
        raise wrapper.DeepThinkError("claude is not launched from a test")

    monkeypatch.setattr(wrapper, "deep_think", _absent)
