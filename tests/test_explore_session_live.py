"""Session.explore against a loopback app: writes=none changes nothing, writes=own creates but never deletes.

Run with ``HUTCH_LOCAL_LIVE=1 pytest -q tests/test_explore_session_live.py``. Loopback only (127.0.0.2).
"""

import os
import tempfile

import pytest
from test_explore_local_live import App

from hutch import Pool

pytestmark = pytest.mark.skipif(os.environ.get("HUTCH_LOCAL_LIVE") != "1", reason="set HUTCH_LOCAL_LIVE=1")


async def run(writes):
    app = App()
    await app.start()
    pool = Pool(base_dir=tempfile.mkdtemp(prefix="hutch-test-explore-"), max_sessions=1)
    await pool.start()
    try:
        session = await pool.create("explore", headless=True)
        await session.new_page()
        await session.goto(f"http://127.0.0.2:{app.port}/")
        return app, await session.explore(actions=20, writes=writes)
    finally:
        await pool.stop()
        await app.stop()


@pytest.mark.asyncio
async def test_writes_none_maps_without_changing_anything():
    app, report = await run("none")
    assert app.writes == []
    posts = {e["path"]: e["ran"] for e in report["endpoints"] if e["method"] == "POST"}
    assert posts and not any(posts.values()), report["endpoints"]
    assert {h["outcome"] for h in report["held"]} == {"deny"}


@pytest.mark.asyncio
async def test_writes_own_creates_but_never_deletes():
    app, report = await run("own")
    assert any(path == "/projects" for path, _ in app.writes), app.writes
    assert not any(path.endswith("/delete") for path, _ in app.writes)
    ran = {e["path"]: e["ran"] for e in report["endpoints"] if e["method"] == "POST"}
    assert ran.get("/projects") is True and ran.get("/projects/{id}/delete") is False, ran
