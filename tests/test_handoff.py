import asyncio
import os
import shutil

import pytest
import pytest_asyncio

from hutch.pool import Pool
from hutch.session import SessionState

_TEST_BASE = os.path.expanduser("~/.hutch/test-handoff-profiles")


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
class TestSessionPauseResume:

    async def test_session_starts_active(self, pool):
        s = await pool.create("ho-active", headless=True)
        assert s.state == SessionState.ACTIVE
        assert s.pause_reason is None

    async def test_pause_sets_state(self, pool):
        s = await pool.create("ho-pause", headless=True)
        s.pause("captcha")
        assert s.state == SessionState.PAUSED
        assert s.pause_reason == "captcha"

    async def test_pause_blocks_observe(self, pool):
        s = await pool.create("ho-block", headless=True)
        page = await s.new_page()
        await page.goto("data:text/html,<html><body><button>x</button></body></html>")
        await asyncio.sleep(0.2)

        s.pause("captcha")
        with pytest.raises(RuntimeError, match="paused"):
            await s.observe()

    async def test_pause_blocks_new_page(self, pool):
        s = await pool.create("ho-np", headless=True)
        s.pause("auth_expired")
        with pytest.raises(RuntimeError, match="paused"):
            await s.new_page()

    async def test_pause_allows_snapshot(self, pool):
        s = await pool.create("ho-snap", headless=True)
        page = await s.new_page()
        await page.goto("data:text/html,<html><body>test</body></html>")
        await asyncio.sleep(0.2)

        s.pause("captcha")
        snap = await s.snapshot()
        assert snap.url != ""

    async def test_resume_restores_active(self, pool):
        s = await pool.create("ho-res", headless=True)
        s.pause("captcha")
        assert s.state == SessionState.PAUSED
        s.resume()
        assert s.state == SessionState.ACTIVE
        assert s.pause_reason is None

    async def test_resume_allows_observe(self, pool):
        s = await pool.create("ho-resobs", headless=True)
        page = await s.new_page()
        await page.goto("data:text/html,<html><body><button>x</button></body></html>")
        await asyncio.sleep(0.2)

        s.pause("captcha")
        s.resume()
        elements = await s.observe()
        assert len(elements) > 0

    async def test_pause_callback_fires(self, pool):
        s = await pool.create("ho-cb", headless=True)
        events = []
        s.on_pause(lambda name, reason: events.append((name, reason)))
        s.pause("mfa")
        assert len(events) == 1
        assert events[0] == ("ho-cb", "mfa")

    async def test_double_pause_noop(self, pool):
        s = await pool.create("ho-dbl", headless=True)
        events = []
        s.on_pause(lambda name, reason: events.append(reason))
        s.pause("captcha")
        s.pause("auth_expired")
        assert len(events) == 1
        assert s.pause_reason == "captcha"

    async def test_status_includes_state(self, pool):
        s = await pool.create("ho-stat", headless=True)
        st = s.status()
        assert st["state"] == "active"
        s.pause("captcha")
        st = s.status()
        assert st["state"] == "paused"
        assert st["pause_reason"] == "captcha"


