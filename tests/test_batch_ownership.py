"""Concurrent batch writes must never interleave on one Session."""

import asyncio

import pytest

from hutch import Pool, Session, commands, steps
from hutch.errors import NotReady


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_waiting_form_keeps_its_own_value(tmp_path, driver):
    async with Pool(tmp_path) as pool:
        session = await pool.create("form", driver=driver, private=True, headless=True)
        page = session._require_page()
        await page.set_content("""<label>Note<input id=n oninput="msg.textContent='Pending'"></label>
            <p id=msg></p><button onclick="document.title=n.value">Preview</button>""")
        first = asyncio.create_task(session.do('type "Note" "A"\nwait "Ready" 15\nclick "Preview"', report=True))
        try:
            await page.wait_for_function("document.querySelector('#msg').textContent === 'Pending'", timeout=10000)
            with pytest.raises(NotReady, match="batch") as exc:
                await commands.call(session, "do", {"steps": 'type "Note" "other value"'})
            assert "other value" not in str(exc.value)
            assert await page.input_value("#n") == "A"
            await page.evaluate("document.querySelector('#msg').textContent='Ready'")
            result = await first
            assert result["ok"] and result["done"] == 3 and await page.title() == "A"
        finally:
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
        assert (await session.do('type "Note" "B"'))["ok"]


@pytest.mark.asyncio
async def test_exclusion_is_per_session_and_survives_cancel_cleanup(tmp_path, monkeypatch):
    s, other = [Session(name, str(tmp_path / name)) for name in ("one", "two")]
    entered, cleanup, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def run(session, text, **kwargs):
        calls.append(text)
        if text == "owner":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup.set()
                await finish.wait()
        return text

    monkeypatch.setattr(steps, "run", run)
    owner = asyncio.create_task(s.do("owner"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert await other.do("other") == "other"
        owner.cancel()
        await asyncio.wait_for(cleanup.wait(), 2)
        with pytest.raises(NotReady):
            await s.do("overlap")
    finally:
        finish.set()
        await asyncio.gather(owner, return_exceptions=True)
    assert owner.cancelled()
    assert await s.do("next") == "next"
    assert calls == ["owner", "other", "next"]


@pytest.mark.asyncio
async def test_exclusion_covers_disconnect_recovery(tmp_path, monkeypatch):
    from hutch.session import TargetClosedError

    s = Session("local", str(tmp_path))
    calls = []

    async def run(session, text, **kwargs):
        calls.append(text)
        if text == "submit":
            raise TargetClosedError[0]("lost reply")
        return text

    async def recover():
        with pytest.raises(NotReady):
            await s.do("overlap")
        return True

    monkeypatch.setattr(steps, "run", run)
    monkeypatch.setattr(s, "_recover_page", recover)
    with pytest.raises(TargetClosedError):
        await s.do("submit")
    assert await s.do("next") == "next"
    assert calls == ["submit", "next"]


@pytest.mark.asyncio
async def test_approval_can_read_observations_but_not_reenter_do(tmp_path):
    async with Pool(tmp_path) as pool:
        s = await pool.create("review", driver="playwright", headless=True, private=True)
        await s.goto('data:text/html,<title>ready</title><button onclick="document.title=1">Send</button>')
        observed = []

        async def review(step, element):
            observed.append((await s.observations()).stream_id)
            with pytest.raises(NotReady):
                await s.do('click "Send"')
            return False

        result = await asyncio.wait_for(s.do('click "Send"', before=review), 10)
        assert observed == [s.events.stream_id]
        assert not result["ok"] and result["done"] == 0
        assert await s.evaluate("document.title") == "ready"
        assert (await s.do("look"))["ok"]
