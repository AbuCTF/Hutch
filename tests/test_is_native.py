import os
import shutil

import pytest
import pytest_asyncio

from hutch.pool import Pool
from hutch.selftest import _os

_TEST_BASE = os.path.expanduser("~/.hutch/test-isnative-profiles")


@pytest_asyncio.fixture
async def pool():
    if os.path.isdir(_TEST_BASE):
        shutil.rmtree(_TEST_BASE)
    os.makedirs(_TEST_BASE, exist_ok=True)
    p = Pool(base_dir=_TEST_BASE, max_sessions=2)
    await p.start()
    yield p
    await p.stop()
    if os.path.isdir(_TEST_BASE):
        shutil.rmtree(_TEST_BASE)


@pytest.mark.asyncio
async def test_is_native_reads_a_coherent_unspoofed_browser(pool):
    s = await pool.create("nat", headless=True)
    await s.goto("data:text/html,<title>x</title>")
    v = await s.is_native()
    assert v["webdriver"] is False
    assert v["native"] is True, v["reasons"]
    assert _os(v["userAgent"]) == "linux"          # this box is Linux; no Windows/mac tell
    assert "timezone" in v and isinstance(v.get("gpu"), dict)
