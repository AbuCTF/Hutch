import os
import shutil

import pytest
import pytest_asyncio

from hutch.pool import Pool

_TEST_BASE = os.path.expanduser("~/.hutch/test-framerect-profiles")

# an iframe at a known page offset holding a button at a known in-frame offset: frame_rect must return the
# button's rect in PAGE VIEWPORT coords (iframe offset + in-frame offset), the way it does across an OOPIF.
_PAGE = (
    "data:text/html,<html><body style='margin:0;padding:0'>"
    "<button id='top' style='position:absolute;left:5px;top:5px;width:30px;height:12px'>t</button>"
    "<iframe name='inner' style='position:absolute;left:40px;top:70px;width:200px;height:120px;border:0'"
    " srcdoc=\"<body style='margin:0;padding:0'>"
    "<button id='b' style='position:absolute;left:10px;top:20px;width:40px;height:16px'>x</button></body>\">"
    "</iframe></body></html>"
)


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


def _near(got, want, tol=3):
    return abs(got - want) <= tol


@pytest.mark.asyncio
class TestFrameRect:

    async def test_rect_in_a_child_frame_is_viewport_relative(self, pool):
        s = await pool.create("fr-child", headless=True)
        await s.goto(_PAGE)
        box = await s.frame_rect("#b", name="inner")
        assert box is not None
        assert _near(box["x"], 50) and _near(box["y"], 90)   # 40+10, 70+20
        assert _near(box["width"], 40) and _near(box["height"], 16)

    async def test_rect_on_the_main_page(self, pool):
        s = await pool.create("fr-main", headless=True)
        await s.goto(_PAGE)
        box = await s.frame_rect("#top")
        assert _near(box["x"], 5) and _near(box["y"], 5)

    async def test_missing_frame_raises(self, pool):
        s = await pool.create("fr-miss", headless=True)
        await s.goto(_PAGE)
        with pytest.raises(RuntimeError, match="frame not found"):
            await s.frame_rect("#b", name="nope")
