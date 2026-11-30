import argparse
import os
import shutil

import pytest
import pytest_asyncio

from hutch import cli
from hutch.pool import Pool

_BASE = os.path.expanduser("~/.hutch/test-cliargs-profiles")
_FORM = "data:text/html,<html><body><input id=zip name=zip><input id=user name=user></body></html>"


@pytest_asyncio.fixture
async def pool():
    if os.path.isdir(_BASE):
        shutil.rmtree(_BASE)
    os.makedirs(_BASE, exist_ok=True)
    p = Pool(base_dir=_BASE, max_sessions=3)
    await p.start()
    yield p
    await p.stop()
    if os.path.isdir(_BASE):
        shutil.rmtree(_BASE)


@pytest.mark.asyncio
async def test_fill_digit_value_through_the_cli_stays_a_string(pool):
    s = await pool.create("cli-fill", headless=True)
    await s.goto(_FORM)
    await cli.cmd_call(pool, argparse.Namespace(
        name="cli-fill", base_dir=_BASE, cmd="fill", args=["#zip", "53840"], tab=None))
    assert await s.evaluate('document.getElementById("zip").value') == "53840"


@pytest.mark.asyncio
async def test_mouse_click_accepts_string_coordinates(pool):
    s = await pool.create("cli-mouse", headless=True)
    await s.goto(_FORM)
    await s.mouse_click("40", "40")   # the CLI hands coords through as strings now
