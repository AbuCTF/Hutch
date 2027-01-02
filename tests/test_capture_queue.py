"""Captures on a shared page own its masks and overlays until cleanup finishes."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session
from hutch.errors import NotReady


def fixture(tmp_path):
    session = Session("local", str(tmp_path))
    page = Mock(url="about:blank", is_closed=Mock(return_value=False))
    session._active_page = Mock(return_value=page)
    session._aria = AsyncMock(return_value="")
    page.evaluate = AsyncMock(return_value=[800, 600])
    page.evaluate_handle = AsyncMock(return_value=Mock(evaluate=AsyncMock(), dispose=AsyncMock()))
    session._mask_secrets = AsyncMock()
    session._unmask_secrets = AsyncMock()
    return session, page


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["viewport", "append", "mask", "focus"])
async def test_changed_target_during_capture_preparation_never_dispatches(tmp_path, stage):
    s, page = fixture(tmp_path)
    overlay = page.evaluate_handle.return_value
    page.screenshot = AsyncMock(return_value=b"unexpected")

    def change(*args):
        if stage == "focus":
            s._active_page.return_value = Mock()
        else:
            s._dom_generation[page] = object()
        return [800, 600]

    if stage == "viewport":
        page.evaluate.side_effect = change
    elif stage == "append":
        overlay.evaluate.side_effect = lambda script: change() if "append" in script else None
    else:
        s._mask_secrets.side_effect = change
    with pytest.raises(NotReady, match="changed"):
        if stage == "mask":
            await s.screenshot()
        else:
            await s.annotated_screenshot(mask_secrets=stage != "append")
    page.screenshot.assert_not_awaited()
    if stage == "viewport":
        page.evaluate_handle.assert_not_awaited()
    if stage in ("append", "focus"):
        overlay.dispose.assert_awaited_once()
    if stage in ("mask", "focus"):
        s._unmask_secrets.assert_awaited_once_with(page)


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_annotation_cannot_follow_navigation_between_tree_and_image(tmp_path, driver, monkeypatch):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("navigation", headless=True, private=True, driver=driver)
        page = s._require_page()
        await page.goto("data:text/html,<button>First</button>")
        read = s._aria
        path = tmp_path / "existing.png"
        path.write_bytes(b"original")

        async def navigate(tab, **kwargs):
            tree = await read(tab, **kwargs)
            await tab.goto("data:text/html,<button>Next</button>")
            return tree

        with monkeypatch.context() as patch:
            patch.setattr(s, "_aria", navigate)
            with pytest.raises(NotReady, match="changed"):
                await s.annotated_screenshot(path=path)
        assert path.read_bytes() == b"original"
        assert await page.locator("html > div").count() == 0
        image, legend = await s.annotated_screenshot(path=path)
        assert path.read_bytes() == image
        assert "Next" in legend and "First" not in legend


@pytest.mark.asyncio
@pytest.mark.parametrize("annotated_first", [True, False])
async def test_capture_waits_through_unmask_and_releases_on_cancel(tmp_path, annotated_first):
    s, page = fixture(tmp_path)
    cleaning, release = asyncio.Event(), asyncio.Event()

    async def unmask(tab):
        cleaning.set()
        await release.wait()

    s._unmask_secrets.side_effect = unmask
    page.screenshot = AsyncMock(return_value=b"png")
    one, two = s.annotated_screenshot, s.screenshot
    if not annotated_first:
        one, two = two, one
    first = asyncio.create_task(one())
    await asyncio.wait_for(cleaning.wait(), 3)
    cancelled = asyncio.create_task(two())
    next_shot = asyncio.create_task(two())
    try:
        await asyncio.sleep(0)
        cancelled.cancel()
        await asyncio.sleep(0)
        assert page.screenshot.await_count == 1
        assert s._aria.await_count == int(annotated_first)
        assert s._mask_secrets.await_count == 1
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(first, cancelled, next_shot, return_exceptions=True), 3)
    assert first.result() and cancelled.cancelled() and next_shot.result()
    assert page.screenshot.await_count == s._unmask_secrets.await_count == 2
    assert s._aria.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["focus", "reload", "url"])
async def test_queued_screenshot_rechecks_its_page_before_writing(tmp_path, change):
    s, page = fixture(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    async def capture(**kwargs):
        started.set()
        await release.wait()
        return b"png"

    page.screenshot = AsyncMock(side_effect=capture)
    first = asyncio.create_task(s.screenshot())
    await asyncio.wait_for(started.wait(), 3)
    waiting = asyncio.create_task(s.screenshot(path=str(tmp_path / "delayed.png")))
    try:
        await asyncio.sleep(0)
        if change == "focus":
            s._active_page.return_value = Mock()
        elif change == "reload":
            s._dom_generation[page] = object()
        else:
            page.url += "#next"
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(first, waiting, return_exceptions=True), 3)
    assert first.result() == b"png"
    with pytest.raises(NotReady, match="changed"):
        waiting.result()
    page.screenshot.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_overlapping_captures_keep_masks_until_each_capture_returns(tmp_path, driver, monkeypatch):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("queue", headless=True, private=True, driver=driver)
        page = s._require_page()
        await page.set_content('<input type=password value="fixture"><button>OK</button>')
        started, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
        masks = []

        async def capture(**kwargs):
            if not started.is_set():
                started.set()
                await release.wait()
            masks.append(await page.locator("[data-hutch-mask-ts]").count())
            return b"fixture"

        async def second():
            queued.set()
            return await s.annotated_screenshot()

        monkeypatch.setattr(page, "screenshot", capture)
        first = asyncio.create_task(s.screenshot())
        await asyncio.wait_for(started.wait(), 5)
        following = asyncio.create_task(second())
        try:
            await asyncio.wait_for(queued.wait(), 5)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(first, following), 10)
        assert masks == [1, 1]
        assert await page.locator("html > div, [data-hutch-mask-ts]").count() == 0
