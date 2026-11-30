import time
import types

import pytest

import hutch.session as session_mod
from hutch.session import Session, load_state


def _stub():
    emitted = []
    s = types.SimpleNamespace(events=types.SimpleNamespace(emit=lambda *a, **k: emitted.append(k)))
    return s, emitted


def test_load_state_reports_a_consistent_ratio():
    st = load_state()
    if st:  # platforms without getloadavg return {}
        assert st["cores"] >= 1
        assert st["ratio"] == round(st["load1"] / st["cores"], 2)


@pytest.mark.asyncio
async def test_await_quiet_is_a_noop_without_max_load():
    s, emitted = _stub()
    await Session._await_quiet(s, None)
    assert emitted == []


@pytest.mark.asyncio
async def test_await_quiet_returns_at_once_when_the_box_is_quiet(monkeypatch):
    monkeypatch.setattr(session_mod, "load_state", lambda: {"load1": 0.5, "cores": 4, "ratio": 0.12})
    s, emitted = _stub()
    t0 = time.monotonic()
    await Session._await_quiet(s, 1.5, budget=5)
    assert time.monotonic() - t0 < 0.5 and emitted == []


@pytest.mark.asyncio
async def test_await_quiet_gives_up_within_budget_when_the_box_stays_busy(monkeypatch):
    monkeypatch.setattr(session_mod, "load_state", lambda: {"load1": 40, "cores": 4, "ratio": 10})
    s, emitted = _stub()
    await Session._await_quiet(s, 1.5, budget=0.0)
    assert any(e.get("status") == "load-wait-timeout" for e in emitted)
