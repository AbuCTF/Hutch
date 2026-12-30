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


@pytest.mark.asyncio
async def test_busy_field_lookup_and_fill_gate_use_action_deadline(tmp_path):
    session = Session("local", str(tmp_path))
    field = AsyncMock()
    field.evaluate.return_value = True

    async def lookup(ref, *, state, timeout):
        assert ref == "aria-ref=e4" and state == "attached"
        if timeout < 650:
            raise TimeoutError("busy")
        return field

    page = Mock(wait_for_selector=AsyncMock(side_effect=lookup))
    assert await session._on(page, "aria-ref=e4", "e => !!e")
    await session._fillable_gate(page, "aria-ref=e4", "e4")
    assert page.wait_for_selector.await_count == field.dispose.await_count == 2


@pytest.mark.asyncio
async def test_fill_timeout_is_not_a_missing_field(tmp_path):
    session = Session("local", str(tmp_path))
    page = Mock(wait_for_selector=AsyncMock(side_effect=TimeoutError("busy")))
    with pytest.raises(RuntimeError, match="timed out"):
        await session._fillable_gate(page, "aria-ref=e4", "e4")
    page.wait_for_selector.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["visible", "hidden", "cancel"])
async def test_fill_gate_releases_selector_handle(tmp_path, outcome):
    import asyncio

    session = Session("local", str(tmp_path))
    field = AsyncMock()
    page = Mock(query_selector=AsyncMock(return_value=field))
    field.evaluate.return_value = outcome == "visible"
    if outcome == "cancel":
        field.evaluate.side_effect = asyncio.CancelledError
    if outcome == "visible":
        await session._fillable_gate(page, "#note", "#note")
    else:
        with pytest.raises(asyncio.CancelledError if outcome == "cancel" else RuntimeError):
            await session._fillable_gate(page, "#note", "#note")
    field.dispose.assert_awaited_once_with()
