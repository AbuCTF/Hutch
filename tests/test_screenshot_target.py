"""Only the selected, drivable tab can supply a screenshot."""

from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Session, driver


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
