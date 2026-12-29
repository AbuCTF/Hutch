"""An attached button can take longer to resolve than a stale-ref probe."""

from unittest.mock import AsyncMock, Mock

import pytest

from hutch import steps
from hutch.session import Session


@pytest.mark.asyncio
async def test_busy_renderer_resolves_attached_button_before_one_click(tmp_path):
    session = Session("local", str(tmp_path))
    button = AsyncMock()
    button.evaluate.return_value = {"clickable": True, "hit": True, "x": 42, "y": 18}
    button.owner_frame.return_value = None

    async def lookup(ref, *, state, timeout):
        assert ref == "aria-ref=e12" and state == "attached"
        if timeout < 650:
            raise TimeoutError(f"attached button needs 650 ms, got {timeout} ms")
        return button

    page = Mock()
    page.wait_for_selector = AsyncMock(side_effect=lookup)
    page.mouse.click = AsyncMock()
    await steps.Run(session)._press_it(None, page, steps.reader.Node("button", "Save", "e12"))
    page.wait_for_selector.assert_called_once()
    button.dispose.assert_awaited_once_with()
    page.mouse.click.assert_awaited_once_with(42, 18)
    page.click.assert_not_called()


@pytest.mark.asyncio
async def test_stale_ref_probe_keeps_its_short_deadline(tmp_path):
    session = Session("local", str(tmp_path))
    page = Mock()
    page.wait_for_selector = AsyncMock(side_effect=TimeoutError("missing ref"))
    assert not await session._there(page, "aria-ref=e12")
    page.wait_for_selector.assert_awaited_once_with("aria-ref=e12", state="attached", timeout=300)
