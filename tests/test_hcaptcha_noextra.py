import sys

import pytest

from hutch import hcaptcha


@pytest.mark.asyncio
async def test_without_the_vision_extra_solve_declines_instead_of_raising(monkeypatch):
    monkeypatch.setitem(sys.modules, "numpy", None)
    monkeypatch.setitem(sys.modules, "PIL", None)
    out = await hcaptcha.solve(None, None, None)
    assert not out["solved"] and out["reason"] == "vision extra not installed"
