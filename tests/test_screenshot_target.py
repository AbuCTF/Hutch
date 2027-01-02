"""Only the selected, drivable tab can supply a screenshot."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session, driver


@pytest.mark.asyncio
async def test_repeated_cancel_drains_annotation_cleanup(tmp_path):
    s = Session("local", str(tmp_path))
    page = Mock(evaluate=AsyncMock(return_value=[800, 600]), screenshot=AsyncMock())
    s._active_page = s._require_page = lambda: page
    s._aria = AsyncMock(return_value="")
    appended, removing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def evaluate(script):
        if "append" in script:
            appended.set()
            await asyncio.Event().wait()
        else:
            removing.set()
            await release.wait()

    overlay = Mock(evaluate=AsyncMock(side_effect=evaluate), dispose=AsyncMock())
    page.evaluate_handle = AsyncMock(return_value=overlay)
    task = asyncio.create_task(s.annotated_screenshot())
    try:
        await asyncio.wait_for(appended.wait(), 3)
        task.cancel()
        await asyncio.wait_for(removing.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert task.cancelled()
    overlay.dispose.assert_awaited_once()
    page.screenshot.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["playwright", "patchright"])
async def test_annotation_cleanup_preserves_page_owned_nodes(tmp_path, kind, monkeypatch):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("ownership", headless=True, private=True, driver=kind)
        page = s._require_page()
        await page.set_content('<div id="__hutch_annotations">Original</div><button>Confirm</button>')
        await page.evaluate("window.original = document.querySelector('div'); void 0")
        before = await page.content()
        png, legend = await s.annotated_screenshot()
        assert png.startswith(b"\x89PNG") and "Confirm" in legend
        assert await page.content() == before
        assert await page.evaluate("window.original.isConnected")

        async def replaced(**kwargs):
            await page.set_content('<p id="__hutch_annotations">Replacement</p>')
            raise RuntimeError("capture interrupted")

        monkeypatch.setattr(page, "screenshot", replaced)
        with pytest.raises(RuntimeError, match="capture interrupted"):
            await s.annotated_screenshot()
        assert await page.inner_text("body") == "Replacement"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["playwright", "patchright"])
async def test_cancelling_during_mask_removes_partial_changes(tmp_path, kind, monkeypatch):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("cancel", headless=True, private=True, driver=kind)
        page = s._require_page()
        await page.set_content('<input type="password" value="fixture"><button>Confirm</button>')
        masked = asyncio.Event()
        mask = s._mask_secrets

        async def pause(tab):
            await mask(tab)
            masked.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(s, "_mask_secrets", pause)
        shot = AsyncMock()
        monkeypatch.setattr(page, "screenshot", shot)
        task = asyncio.create_task(s.annotated_screenshot())
        try:
            await asyncio.wait_for(masked.wait(), timeout=10)
            assert await page.locator("[data-hutch-mask-ts]").count() == 1
            assert await page.locator("html > div").count() == 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        shot.assert_not_awaited()
        assert await page.locator("html > div, [data-hutch-mask-ts]").count() == 0


@pytest.mark.asyncio
async def test_no_drivable_tab_means_no_screenshot(tmp_path):
    s = Session("local", str(tmp_path))
    page = Mock()
    page.is_closed.return_value = False
    s._pages = [page]
    s._context = Mock(pages=[page])
    s._lease = Mock(return_value=False)
    s._shoot = AsyncMock(return_value=b"other")
    with pytest.raises(RuntimeError, match="no drivable tab"):
        await s.screenshot(path=str(tmp_path / "capture.png"))
    s._shoot.assert_not_awaited()


@pytest.mark.asyncio
async def test_lost_screenshot_never_follows_focus_to_another_tab(tmp_path):
    s = Session("local", str(tmp_path))
    first, other = Mock(), Mock()
    other.is_closed.return_value = False
    s._context = Mock()
    s._pages = [other]
    s._active_page = Mock(side_effect=[first, other])
    s._recover_page = AsyncMock(return_value=True)
    s._shoot = AsyncMock(side_effect=[driver.TARGET_CLOSED[0]("target closed"), b"other"])
    with pytest.raises(driver.TARGET_CLOSED):
        await s.screenshot()
    s._shoot.assert_awaited_once_with(first, {"full_page": False, "scale": "css"}, True)
    s._recover_page.assert_not_awaited()
