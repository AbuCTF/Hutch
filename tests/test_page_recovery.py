import os
import shutil

import pytest
import pytest_asyncio

from hutch import session as session_mod
from hutch.pool import Pool

_TEST_BASE = os.path.expanduser("~/.hutch/test-recovery-profiles")
_PAGE = "data:text/html,<html><body><h1>ok</h1></body></html>"


@pytest_asyncio.fixture
async def pool():
    if os.path.isdir(_TEST_BASE):
        shutil.rmtree(_TEST_BASE)
    os.makedirs(_TEST_BASE, exist_ok=True)
    p = Pool(base_dir=_TEST_BASE, max_sessions=3)
    await p.start()
    yield p
    await p.stop()
    if os.path.isdir(_TEST_BASE):
        shutil.rmtree(_TEST_BASE)


@pytest.mark.asyncio
class TestPageRecovery:

    async def test_sync_pages_readopts_a_live_but_untracked_tab(self, pool):
        s = await pool.create("rec-sync", headless=True)
        await s.goto(_PAGE)
        # simulate a missed 'page' event: forget everything we track while the tab is still live
        s._pages.clear()
        s._focus = None
        s._front = None
        assert s._active_page() is not None   # re-adopted from the context
        assert len([p for p in s._pages if not p.is_closed()]) >= 1

    async def test_no_drivable_tab_raises_instead_of_silent_empty(self, pool, monkeypatch):
        s = await pool.create("rec-loud", headless=True)
        await s.goto(_PAGE)
        monkeypatch.setattr(s, "_active_page", lambda: None)
        for call in (s.page_state(), s.observe(), s.evaluate("1+1")):
            with pytest.raises(RuntimeError, match="detached"):
                await call

    async def test_evaluate_times_out_loudly_when_the_page_never_returns(self, pool, monkeypatch):
        s = await pool.create("rec-timeout", headless=True)
        await s.goto(_PAGE)
        monkeypatch.setattr(session_mod, "_EVAL_TIMEOUT", 1)
        with pytest.raises(RuntimeError, match="did not return"):
            await s.evaluate("new Promise(() => {})")
