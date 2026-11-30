import os
import shutil

import pytest
import pytest_asyncio

from hutch import browser
from hutch.pool import Pool

_BASE = os.path.expanduser("~/.hutch/test-tabprune-profiles")


@pytest_asyncio.fixture
async def pool():
    if os.path.isdir(_BASE):
        shutil.rmtree(_BASE)
    p = Pool(base_dir=_BASE, max_sessions=3)
    await p.start()
    yield p
    await p.stop()
    for name in os.listdir(_BASE) if os.path.isdir(_BASE) else []:
        await browser.stop(os.path.join(_BASE, name))
    if os.path.isdir(_BASE):
        shutil.rmtree(_BASE)


@pytest.mark.asyncio
async def test_close_other_tabs_leaves_one_clean_tab(pool):
    s = await pool.create("prune", headless=True)
    await s.goto("data:text/html,<title>keep</title>")
    for t in ("a", "b", "c"):
        p = await s.new_page()
        await p.goto(f"data:text/html,<title>{t}</title>")
    assert len([p for p in s._pages if not p.is_closed()]) == 4
    result = await s.close_other_tabs()
    assert result["closed"] == 3 and result["pages"] == 1
    # the kept tab is still drivable
    assert "keep" in await s.evaluate("document.title") or await s.evaluate("document.title") in ("a", "b", "c", "keep")


@pytest.mark.asyncio
async def test_screenshot_raises_when_no_drivable_tab(pool, tmp_path):
    s = await pool.create("shot", headless=True)
    # close the only page so there is nothing to shoot
    for p in list(s._pages):
        await p.close()
    s._sync_pages()
    with pytest.raises(RuntimeError, match="detached|no drivable"):
        await s.screenshot(path=str(tmp_path / "x.png"))
    assert not os.path.exists(str(tmp_path / "x.png"))
