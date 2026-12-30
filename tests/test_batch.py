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
    rows = []
    done, error = await steps._steps(s, runner, steps.prepare(s.profile_dir, 'look\nclick "Submit"'), 2, rows)
    assert [row["status"] for row in rows] == ["completed", "not_started"]
    assert rows[-1]["reason"] == "deadline"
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
    rows = []
    done, error = await steps._steps(s, runner, steps.prepare(s.profile_dir, 'click "Submit"\nlook'), 2, rows)
    assert rows[0]["status"] == "uncertain" and rows[0]["reason"] == "timeout"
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


@pytest.mark.asyncio
async def test_action_report_records_effect_before_failed_expectation(tmp_path, monkeypatch):
    from hutch import Pool, commands

    async with Pool(base_dir=str(tmp_path / "reports")) as pool:
        s = await pool.create("worker", headless=True, private=True, driver="playwright")
        await s.goto("""data:text/html,<title>0</title><button onclick="document.title=Number(document.title)+1">Send</button>""")
        assert "report" not in await s.do("look")
        monkeypatch.setattr(steps, "EXPECT_WAIT", 0)
        result = await commands.call(s, "do", {
            "steps": 'look\nclick "Send" => "missing"\nclick "Send"', "report": True,
        })
        assert result["done"] == 1 and not result["ok"]
        assert await s.evaluate("document.title") == "1"
        first, second = result["report"]
        assert [first["status"], second["status"]] == ["completed", "uncertain"]
        assert second["index"] == 1 and second["verb"] == "click"
        assert first["end"] == second["start"]
        assert second["start"]["target_id"] == await s.target_id()
        assert "missing" not in str(result["report"]) and "Send" not in str(result["report"])


@pytest.mark.asyncio
async def test_report_distinguishes_policy_stop_from_unstarted_line(tmp_path):
    from hutch import Pool

    async with Pool(base_dir=str(tmp_path / "reports")) as pool:
        s = await pool.create("worker", headless=True, private=True, driver="playwright")
        await s.goto("""data:text/html,<button onclick="confirm('continue')">Ask</button>""")
        result = await s.do('click "Ask"\nreload', report=True)
        assert not result["ok"] and result["done"] == 1
        row, = result["report"]
        assert row["status"] == "stopped" and row["reason"] == "dialog_dismissed"
        events = await s.observations(stream_id=row["start"]["stream_id"], after=row["start"]["cursor"])
        assert any(e.type == "dialog" and e.seq <= row["end"]["cursor"] for e in events.items)


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_cancel_waits_for_approval_cleanup_and_ignores_late_answer(tmp_path, cleanup_fails):
    s = Session("local", str(tmp_path))
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    callbacks = []

    async def approve(step, element):
        callbacks.append(asyncio.current_task())
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            if cleanup_fails:
                raise RuntimeError("cleanup failed")
            return True

    runner = steps.Run(s, before=approve)
    step, = steps.prepare(s.profile_dir, "reload")
    pending = asyncio.create_task(runner.ask(step))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        pending.cancel()
        await asyncio.wait_for(cleaning.wait(), 2)
        assert not pending.done()
        assert s._held[1] == 1
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(pending, *callbacks, return_exceptions=True), 2)
    assert pending.cancelled() and callbacks[0].done() and not s._held[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_repeated_cancel_keeps_batch_until_child_settles(tmp_path, monkeypatch, cleanup_fails):
    from hutch.errors import NotReady

    session = Session("local", str(tmp_path))
    started, cleaning, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    children = []

    async def work():
        children.append(asyncio.current_task())
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await finish.wait()
            if cleanup_fails:
                raise RuntimeError("cleanup failed")

    async def run(session, text, **kwargs):
        if text == "owner":
            await steps.within(lambda: 0, work(), 30)
        return text

    monkeypatch.setattr(steps, "run", run)
    task = asyncio.create_task(session.do("owner"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.wait_for(cleaning.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        with pytest.raises(NotReady):
            await session.do("second")
    finally:
        finish.set()
        await asyncio.wait_for(asyncio.gather(task, *children, return_exceptions=True), 2)
    assert task.cancelled() and children[0].done()
    assert await session.do("third") == "third"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_timeout_drains_work_even_if_caller_cancels_during_cleanup(cancel):
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def work():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            raise RuntimeError("late cleanup failure")

    child = asyncio.create_task(work())
    await asyncio.wait_for(started.wait(), 2)
    owner = asyncio.create_task(steps.within(lambda: 10, child, 5))
    try:
        await asyncio.wait_for(cleaning.wait(), 2)
        if cancel:
            owner.cancel()
            await asyncio.sleep(0)
        assert not owner.done()
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(owner, child, return_exceptions=True), 2)
    with pytest.raises(asyncio.CancelledError if cancel else asyncio.TimeoutError):
        owner.result()
