"""Executable boundaries for sequential Session.do runs."""

import asyncio

import pytest

from hutch import Session, steps


@pytest.mark.asyncio
async def test_expired_budget_never_starts_the_next_click(tmp_path):
    s = Session("local", str(tmp_path))
    s._context = object()
    runner = steps.Run(s)
    clock = 0
    runner.now = lambda: clock
    executed = []

    async def act(step, last):
        executed.append(step.verb)

    async def finish_checks():
        nonlocal clock
        clock = 2

    runner.step = act
    s._loads_over = finish_checks
    done, error = await steps._steps(s, runner, steps.prepare(s.profile_dir, 'look\nclick "Submit"'), 2)
    assert executed == ["look"]
    assert done == 1 and "line 2" in error and "not started" in error


@pytest.mark.asyncio
async def test_timeout_after_effect_never_advises_repeating_the_click(tmp_path):
    s = Session("local", str(tmp_path))
    s._context = object()
    runner = steps.Run(s)
    clock = 0
    runner.now = lambda: clock
    executed = []

    async def act(step, last):
        nonlocal clock
        executed.append(step.index)
        clock = 2
        raise asyncio.TimeoutError

    runner.step = act
    done, error = await steps._steps(s, runner, steps.prepare(s.profile_dir, 'click "Submit"\nlook'), 2)
    assert executed == [0] and done == 0
    assert "check" in error.lower() and "go on from this line" not in error and "was not done" not in error


@pytest.mark.asyncio
async def test_cancel_during_step_drains_child_and_stops_batch(tmp_path):
    s = Session("local", str(tmp_path))
    runner = steps.Run(s)
    entered, released = asyncio.Event(), asyncio.Event()
    calls = []

    async def act(step, last):
        calls.append(step.index)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    runner.step = act
    task = asyncio.create_task(steps._steps(s, runner, steps.prepare(s.profile_dir, 'click "Submit"\nlook'), 30))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == [0] and released.is_set()


@pytest.mark.asyncio
async def test_expiry_between_browser_steps_leaves_button_untouched(tmp_path, monkeypatch):
    from hutch import Pool

    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("budget", headless=True, private=True, driver="playwright")
        await s.goto("""data:text/html,<title>ready</title><button onclick="document.title='sent'">Submit</button>""")
        clock = 0
        original = s._loads_over

        async def finish_checks():
            nonlocal clock
            await original()
            clock = 2

        monkeypatch.setattr(s, "_clock", lambda: clock)
        monkeypatch.setattr(s, "_loads_over", finish_checks)
        result = await s.do('look\nclick "Submit"', limit=2)
        assert not result["ok"] and result["done"] == 1 and "not started" in result["error"]
        assert await s.evaluate("document.title") == "ready"
