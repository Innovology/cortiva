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
