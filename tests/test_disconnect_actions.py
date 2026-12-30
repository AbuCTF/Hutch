"""A lost acknowledgement does not make a dispatched action safe to replay."""

from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session, driver

Closed = driver.TARGET_CLOSED[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["playwright", "patchright"])
async def test_locator_click_commits_once_when_the_reply_is_lost(tmp_path, backend):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("worker", headless=True, driver=backend, private=True)
        await s.goto("""data:text/html,<title>0</title><button onclick="document.title=+document.title+1">Save</button>""")
        page = s._require_page()
        s._recover_page = AsyncMock(return_value=True)
        s._effect_result = AsyncMock(side_effect=Closed("lost reply"))
        with pytest.raises(Closed, match="lost reply"):
            await s.locator_click(role="button", name="Save")
        assert await page.title() == "1"
        s._recover_page.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["playwright", "patchright"])
async def test_file_assignment_is_not_repeated_when_the_reply_is_lost(tmp_path, backend, monkeypatch):
    upload = tmp_path / "example.txt"
    upload.write_text("local example")
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("worker", headless=True, driver=backend, private=True)
        await s.goto("""data:text/html,<title>0</title><input type=file onchange="document.title=+document.title+1">""")
        page = s._require_page()
        send = AsyncMock(wraps=page.set_input_files)
        monkeypatch.setattr(page, "set_input_files", send)
        s._recover_page = AsyncMock(return_value=True)
        s._effect_result = AsyncMock(side_effect=Closed("lost reply"))
        with pytest.raises(Closed, match="lost reply"):
            await s.set_input_files("input", str(upload))
        send.assert_awaited_once_with("input", str(upload))
        assert await page.title() == "1"
        assert await page.evaluate("document.querySelector('input').files[0].name") == upload.name
        s._recover_page.assert_awaited_once()


def session_with_page(tmp_path):
    s = Session("local", str(tmp_path))
    s._context = Mock()
    page = AsyncMock(context=s._context, is_closed=Mock(return_value=False), url="about:blank")
    s._pages.append(page)
    s._target_ids[page] = "local"
    s._active_page = Mock(return_value=page)
    s._recover_page = AsyncMock(return_value=True)
    s._effect_start = AsyncMock()
    s._effect_result = AsyncMock(side_effect=Closed("lost reply"))
    return s, page


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [
    ("press", ("button", "Enter")), ("select_option", ("select", "one")),
    ("dblclick", ("button",)), ("right_click", ("button",)), ("hover", ("button",)),
    ("tap", ("button",)), ("check", ("input",)), ("uncheck", ("input",)),
    ("set_checked", ("input", True)), ("set_input_files", ("input", [])),
    ("drag_and_drop", ("#source", "#target")), ("scroll", ()),
    ("go_back", ()), ("go_forward", ()), ("reload", ()),
])
async def test_effect_failure_does_not_restart_the_action(tmp_path, name, args):
    s, page = session_with_page(tmp_path)
    s._through_history = AsyncMock()
    s._drag_to = AsyncMock()
    with pytest.raises(Closed, match="lost reply"):
        await getattr(s, name)(*args)
    if name == "set_input_files":
        page.set_input_files.assert_awaited_once_with(*args)
    s._effect_start.assert_awaited_once()
    s._effect_result.assert_awaited_once()
    s._recover_page.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("name,method,args", [
    ("keyboard_insert_text", "keyboard.insert_text", ("café",)),
    ("keyboard_down", "keyboard.down", ("a",)), ("keyboard_up", "keyboard.up", ("a",)),
    ("mouse_move", "mouse.move", (2, 3)), ("mouse_wheel", "mouse.wheel", (0, 2)),
    ("dispatch_event", "dispatch_event", ("button", "click")), ("focus", "focus", ("input",)),
    ("evaluate", "evaluate", ("document.title = 'done'",)),
])
async def test_input_disconnect_does_not_repeat_dispatch(tmp_path, name, method, args):
    s, page = session_with_page(tmp_path)
    s._remember_masked = AsyncMock()
    call = page
    for field in method.split("."):
        call = getattr(call, field)
    call.side_effect = Closed("lost reply")
    with pytest.raises(Closed):
        await getattr(s, name)(*args)
    call.assert_awaited_once()


@pytest.mark.asyncio
async def test_content_read_keeps_its_single_retry(tmp_path):
    s, page = session_with_page(tmp_path)
    s._remember_masked = AsyncMock()
    page.content.side_effect = [Closed("lost reply"), "ready"]
    assert await s.content() == "ready"
    assert page.content.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["frame_click", "frame_evaluate", "frame_fill", "locator_fill"])
async def test_frame_and_locator_disconnect_cannot_repeat_writes(tmp_path, action):
    s, page = session_with_page(tmp_path)
    frame = Mock(fill=AsyncMock(), evaluate=AsyncMock(side_effect=Closed("lost reply")))
    page.frame = Mock(return_value=frame)
    frame.locator.return_value.nth.return_value.click = AsyncMock()
    s._resolve_one = AsyncMock(return_value=AsyncMock())
    s._fillable_gate = AsyncMock()
    s._ensure_filled = AsyncMock()
    with pytest.raises(Closed):
        if action == "frame_click":
            await s.frame_click("button", name="local")
        elif action == "frame_evaluate":
            await s.frame_evaluate("document.title = 'done'", name="local")
        elif action == "frame_fill":
            await s.frame_fill("input", "new", name="local")
        else:
            await s.locator_fill("new", label="Name")
    if action == "frame_evaluate":
        frame.evaluate.assert_awaited_once()
    else:
        s._effect_start.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["fill", "fill_once", "frame_fill"])
async def test_lost_fill_reply_cannot_trigger_retyping_or_enter(tmp_path, action):
    s, page = session_with_page(tmp_path)
    s._effect_result = AsyncMock(return_value={})
    s._fillable_gate = AsyncMock()
    s._ensure_filled = AsyncMock()
    s._on = AsyncMock(return_value="given")
    s._put = AsyncMock(side_effect=Closed("lost fill reply"))
    frame = Mock(fill=AsyncMock(side_effect=Closed("lost fill reply")))
    page.frame = Mock(return_value=frame)
    with pytest.raises(Closed, match="lost fill reply"):
        if action == "frame_fill":
            await s.frame_fill("input", "value", name="local")
        else:
            await s.fill("input", "value", retype=action != "fill_once", press_enter=True)
    s._ensure_filled.assert_not_awaited()
    page.keyboard.press.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["check", "state"])
async def test_lost_check_reply_cannot_trigger_a_proxy_click(tmp_path, lost):
    s, page = session_with_page(tmp_path)
    s._effect_result = AsyncMock(return_value={})
    page.check.side_effect = Closed("lost check reply") if lost == "check" else RuntimeError("hidden")
    s._on = AsyncMock(return_value=False, side_effect=Closed("lost state reply") if lost == "state" else None)
    s._click_proxy = AsyncMock()
    with pytest.raises(Closed, match="lost"):
        await s.check("input")
    s._click_proxy.assert_not_awaited()
