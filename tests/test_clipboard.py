"""Shortcut boundaries without any access to the system clipboard."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, commands, steps


@pytest.mark.asyncio
async def test_capture_each_shortcut_before_the_next_key(tmp_path):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("worker", headless=True, private=True, driver="playwright")
        await s.goto("data:text/html,<textarea></textarea>")
        page = s._require_page()
        await page.evaluate("""() => {
            const field = document.querySelector('textarea');
            field.focus();
            field.value = 'café 🌱\\n二';
            window.keys = [];
            window.take = () => { const value = window.pending; window.pending = null; return value };
            addEventListener('keydown', event => {
                if (['Control', 'Meta'].includes(event.key)) return;
                event.preventDefault();
                keys.push(event.key);
                window.pending = null;
                if (event.key === 'a') field.select();
                if (['x', 'c'].includes(event.key)) {
                    window.pending = field.value.slice(field.selectionStart, field.selectionEnd);
                    if (event.key === 'x') field.setRangeText('');
                }
            }, true);
        }""")
        captured = []

        async def capture(index, operation):
            captured.append((index, operation, await page.evaluate("take()")))
            return "private callback result"

        run = "press ControlOrMeta+a\npress ControlOrMeta+c\npress ControlOrMeta+x\npress z"
        with pytest.raises(ValueError, match="on_clipboard_shortcut"):
            await s.do(run, on_clipboard_shortcut=True)
        denied = await s.do("press ControlOrMeta+x", report=True, before=lambda *_: False,
                            on_clipboard_shortcut=capture)
        assert not denied["ok"] and "clipboard_shortcut" not in denied["report"][0]
        assert not captured and await page.evaluate("keys") == []
        result = await s.do(run, report=True, on_clipboard_shortcut=capture)
        assert result["ok"], result["error"]
        assert captured == [(1, "copy", "café 🌱\n二"), (2, "cut", "café 🌱\n二")]
        assert await page.evaluate("keys") == ["a", "c", "x", "z"]
        assert await page.evaluate("take()") is None
        assert [r.get("clipboard_shortcut") for r in result["report"]] == [None, "copy", "cut", None]
        assert "private callback result" not in str(result)
        assert "café" not in str(result["report"])

        def fail(*args):
            raise RuntimeError("private error")

        stopped = await s.do("press ControlOrMeta+c\npress z", report=True, on_clipboard_shortcut=fail)
        assert stopped["done"] == 0 and not stopped["ok"]
        assert stopped["report"][0]["reason"] == "clipboard_callback"
        assert stopped["report"][0]["status"] == "uncertain"
        assert "private error" not in str(stopped)
        assert await page.evaluate("keys.slice(-1)") == ["c"]

        entered, drained = asyncio.Event(), asyncio.Event()

        async def hold(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                drained.set()

        task = asyncio.create_task(s.do("press ControlOrMeta+x\npress z", on_clipboard_shortcut=hold))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert drained.is_set()
        assert await page.evaluate("keys.slice(-1)") == ["x"]


@pytest.mark.asyncio
@pytest.mark.parametrize("key, expected", [
    ("Control+c", "copy"), ("Meta+KeyX", "cut"), ("ControlOrMeta+x", "cut"),
    ("Control+v", None), ("x", None), ("Control+Shift+c", None), ("Alt+x", None),
])
async def test_shortcuts_require_successful_dispatch_and_exact_chord(tmp_path, key, expected):
    session = Mock()
    press = session._require_page.return_value.keyboard.press = AsyncMock()
    callback = Mock(return_value=None)
    run = steps.Run(session, on_clipboard_shortcut=callback)
    step, = steps.prepare(tmp_path, f"press {key}")
    press.side_effect = RuntimeError("dispatch failed")
    with pytest.raises(RuntimeError):
        await run._press(step)
    callback.assert_not_called()
    press.side_effect = None
    await run._press(step)
    if expected:
        callback.assert_called_once_with(0, expected)
    else:
        callback.assert_not_called()


@pytest.mark.asyncio
async def test_shortcut_hook_is_python_only():
    assert "on_clipboard_shortcut" not in commands.describe("do")[0]["signature"]
    with pytest.raises(ValueError, match="Python only"):
        await commands.call(None, "do", {"steps": "press Control+x", "on_clipboard_shortcut": True})


@pytest.mark.asyncio
async def test_generic_report_records_dispatch_even_if_settling_times_out(tmp_path):
    from hutch import Session

    session = Session("local", str(tmp_path))
    session._context = object()
    runner = steps.Run(session)
    page = Mock()
    page.keyboard.press = AsyncMock()
    session._require_page = lambda: page

    async def dispatch(step, last):
        await runner._press(step)
        raise asyncio.TimeoutError

    runner.step = dispatch
    rows = []
    batch = steps.prepare(tmp_path, "press Control+x\npress Enter")
    done, error = await steps._steps(session, runner, batch, 5, rows)
    assert done == 0 and error
    assert rows[0]["clipboard_shortcut"] == "cut"
    assert rows[0]["reason"] == "timeout" and rows[0]["status"] == "uncertain"
    page.keyboard.press.assert_awaited_once_with("Control+x")
