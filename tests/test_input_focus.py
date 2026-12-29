"""Keyboard input addressed to a field must not follow focus to another one."""

from unittest.mock import AsyncMock

import pytest

from hutch import Pool, Session, driver


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["playwright", "patchright"])
async def test_targeted_enter_stops_if_focus_moves(tmp_path, backend):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("local", private=True, headless=True, driver=backend)
        await s.goto("data:text/html,<title>quiet</title>")
        page = s._require_page()
        await page.set_content("""<title>quiet</title>
          <label>Name <input id=a oninput="b.focus()" onfocus="if (this.value) b.focus()"></label>
          <input id=b onkeydown="if (event.key === 'Enter') document.title = 'sent'">""")
        for retype in (True, False):
            await page.evaluate("a.value = ''")
            with pytest.raises(RuntimeError, match="focus"):
                await s.fill("#a", "local", press_enter=True, retype=retype)
            assert await page.title() == "quiet"

        await page.evaluate("a.value = ''")
        result = await s.do('type "Name" "local" enter\npress Enter', report=True)
        assert result["done"] == 0 and not result["ok"] and "focus" in result["error"]
        assert await page.title() == "quiet"

        result = await s.do('press "Name" Enter')
        assert not result["ok"] and "focus" in result["error"]
        assert await page.title() == "quiet"
        assert (await s.do("press Enter"))["title"] == "sent"


@pytest.mark.asyncio
async def test_failed_refocus_stops_fallback_typing(tmp_path):
    s = Session("local", str(tmp_path))
    s._on = AsyncMock(side_effect=driver.TARGET_CLOSED[0]("frame detached"))
    keyboard = AsyncMock()
    with pytest.raises(driver.TARGET_CLOSED):
        await s._type_into(None, "input", "local", keyboard)
    keyboard.type.assert_not_awaited()
