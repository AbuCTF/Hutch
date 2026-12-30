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


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["busy", "unknown", "moved", "denied"])
async def test_checkbox_uses_verified_state_and_one_approved_target(tmp_path, failure):
    session = Session("local", str(tmp_path))
    tab = Mock(url="about:blank", is_closed=Mock(return_value=False))
    session._active_page = session._require_page = lambda: tab
    session._click = AsyncMock()
    session._guard_action_host = Mock()
    field = AsyncMock()
    reads = []

    async def read(*args):
        reads.append(1)
        if failure == "unknown":
            raise TimeoutError("cannot read state")
        if failure == "moved":
            session._dom_generation[tab] = object()
        return len(reads) > 1

    async def lookup(ref, *, state, timeout):
        assert ref == "aria-ref=e12" and state == "attached"
        if failure == "busy" and timeout < 650:
            raise TimeoutError("busy renderer")
        return field

    field.evaluate.side_effect = read
    tab.wait_for_selector = AsyncMock(side_effect=lookup)
    run = steps.Run(session)
    run._step_page = tab
    session._aria = AsyncMock(return_value='- checkbox "Reviewed" [ref=e12]')
    step, = steps.parse('check "Reviewed"')
    run.ask = AsyncMock(side_effect=steps.StepError("denied") if failure == "denied" else None)
    if failure == "busy":
        await run._check(step)
        session._click.assert_awaited_once_with(tab, "e12")
        assert tab.wait_for_selector.await_count == field.dispose.await_count == 2
        run.ask.assert_awaited_once()
        assert run.ask.await_args.args[1].name == "Reviewed"
    else:
        expected = {"unknown": TimeoutError, "moved": steps._ElementChanged, "denied": steps.StepError}
        with pytest.raises(expected[failure]):
            await run._check(step)
        session._click.assert_not_awaited()
        if failure == "denied":
            run.ask.assert_awaited_once()


@pytest.mark.asyncio
async def test_checkbox_set_while_awaiting_approval_is_not_toggled_back(tmp_path):
    from hutch import Pool

    async with Pool(tmp_path) as pool:
        s = await pool.create("review", driver="playwright", private=True, headless=True)
        page = s._require_page()
        await page.set_content("""<title>quiet</title>
            <label><input type=checkbox onclick="document.title='clicked'">Reviewed</label>""")

        async def approve(step, element):
            assert element["name"] == "Reviewed"
            await page.evaluate("document.querySelector('input').checked = true")
            return True

        result = await s.do('check "Reviewed"', before=approve, report=True)
        assert await page.title() == "quiet"
        assert await page.is_checked("input")
        assert result["ok"] and result["done"] == 1
