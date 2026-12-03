"""_act must press Submit only when the button label has flipped off Skip (the no-Skip guarantee, live-action
level). The pure decision is tested in test_hcaptcha_fsm.py; here we check that _act applies it to a live label:
a Skip button is never pressed, a Verify/Next button is. The browser is stubbed, so this runs in the gate venv."""
import random

import pytest

import hutch.hcaptcha as hc
from hutch import hcaptcha_fsm as fsm


async def _nosleep(_):
    pass


def _const_label(value):
    async def _f(*a, **k):
        return value
    return _f


class _Pointer:
    def __init__(self):
        self.rng = random.Random(0)
        self.clicks = []

    async def click(self, x, y, *a):
        self.clicks.append((round(x), round(y)))

    async def drag(self, *a):
        self.clicks.append(("drag", *(round(v) for v in a[:4])))


class _Surf:
    async def send(self, *a, **k):
        return {}


def _page():
    grid = [[c * 30, r * 30, 30, 30] for r in range(3) for c in range(3)]
    return {"tiles": grid, "submit": [10, 100, 40, 15], "crumbs": 1}


def _pacer():
    return fsm.Pacer(rng=random.Random(0), sleep=_nosleep)


@pytest.mark.asyncio
async def test_act_never_presses_a_skip_button(monkeypatch):
    monkeypatch.setattr(hc, "_label", _const_label(fsm.SKIP))
    p = _Pointer()
    pressed = await hc._act(_Surf(), p, {"x": 0, "y": 0}, {"id": "f"}, _page(), {"cells": [1, 5]}, _pacer(), settle=0)
    assert pressed is False
    assert len(p.clicks) == 2  # the two tiles only -- the Skip button was NOT pressed


@pytest.mark.asyncio
async def test_act_presses_submit_once_the_label_flips(monkeypatch):
    monkeypatch.setattr(hc, "_label", _const_label(fsm.VERIFY))
    p = _Pointer()
    pressed = await hc._act(_Surf(), p, {"x": 0, "y": 0}, {"id": "f"}, _page(), {"cells": [1, 5]}, _pacer(), settle=0)
    assert pressed is True
    assert len(p.clicks) == 3  # two tiles + the submit press


@pytest.mark.asyncio
async def test_act_with_no_button_reports_placed(monkeypatch):
    monkeypatch.setattr(hc, "_label", _const_label(fsm.OTHER))
    p = _Pointer()
    page = {**_page(), "submit": None}
    pressed = await hc._act(_Surf(), p, {"x": 0, "y": 0}, {"id": "f"}, page, {"points": [[5, 5]]}, _pacer(), settle=0)
    assert pressed is True  # nothing to gate on; the placement itself is the action
    assert len(p.clicks) == 1
