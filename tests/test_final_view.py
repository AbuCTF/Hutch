"""An interrupted final observation never erases or replays completed steps."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session, steps


def _session(tmp_path):
    s = Session("local", str(tmp_path), capture=False)
    s._context = object()
    old, other = [Mock(url="about:blank", frames=[], is_closed=Mock(return_value=False),
                       title=AsyncMock(return_value=title), evaluate=AsyncMock(return_value=123))
                  for title in ("Original", "Other")]
    s._pages = [old, other]
    s._active_page = s._require_page = Mock(return_value=old)
    s.blocking_challenge = AsyncMock(return_value=None)
    s._aria = AsyncMock(return_value='- button "Done" [ref=e1]')
    return s, old, other


def _check_completed(result):
    assert result["ok"] and result["done"] == 1
    assert len(result["report"]) == 1 and result["report"][0]["status"] == "completed"
    assert result["view_status"] == "unavailable"
    assert not result["page"] and not result["title"] and not result["url"]
    assert any("final" in note and "look" in note for note in result["notes"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["marker", "tree", "title"])
async def test_switch_while_reporting_never_mixes_tabs(tmp_path, stage):
    s, original, other = _session(tmp_path)
    calls = []

    async def switch(*args):
        s._active_page.return_value = other
        return "Old marker or title"

    async def read(tab):
        calls.append(tab)
        if len(calls) == 2 and stage == "tree":
            await switch()
        return '- button "Done" [ref=e1]'

    if stage == "marker":
        async def evaluate(script, *args):
            if script == steps._read_js():
                return await switch()

        original.evaluate.side_effect = evaluate
    elif stage == "title":
        original.title.side_effect = switch
    s._aria = read
    result = await steps.run(s, 'wait "Done" 1', report=True)
    _check_completed(result)
    assert other not in calls
    assert not s._seen and not s._read_at


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["url", "frame", "stream"])
async def test_title_never_gets_paired_with_obsolete_page_text(tmp_path, change):
    s, tab, _ = _session(tmp_path)

    async def update():
        if change == "url":
            tab.url += "#next"
        elif change == "frame":
            s._dom_generation[tab] = object()
        else:
            s._end_stream("disconnected")
        return "Obsolete"

    tab.title.side_effect = update
    result = await steps.run(s, 'wait "Done" 1', report=True)
    _check_completed(result)
    assert not s._seen and not s._read_at


@pytest.mark.asyncio
async def test_report_does_not_clobber_newer_cursor(tmp_path):
    s, tab, _ = _session(tmp_path)
    current = {}
    reads = 0

    async def read(page):
        nonlocal reads
        reads += 1
        if reads == 2:
            s._aria = AsyncMock(return_value="newer")
            current.update(await s.page_state(dom_cursor=""))
        return '- button "Done" [ref=e1]'

    s._aria = read
    result = await steps.run(s, 'wait "Done" 1', report=True)
    _check_completed(result)
    assert s._seen[tab][1] == "newer" and not s._read_at
    assert (await s.page_state(dom_cursor=current["dom_cursor"]))["dom_reused"]


@pytest.mark.asyncio
async def test_cancel_during_final_title_leaves_view_unpublished(tmp_path):
    s, tab, _ = _session(tmp_path)
    started = asyncio.Event()

    async def wait():
        started.set()
        await asyncio.Future()

    tab.title.side_effect = wait
    task = asyncio.create_task(steps.run(s, 'wait "Done" 1', report=True))
    try:
        await asyncio.wait_for(started.wait(), 3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not s._seen and not s._read_at


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_one_real_click_survives_replacement_at_report_time(tmp_path, driver, monkeypatch):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("local", headless=True, private=True, driver=driver)
        tab = s._require_page()
        await tab.set_content("""<title>Original</title>
            <button data-count="0" onclick="this.dataset.count++; this.textContent='Done'">Save</button>""")
        title = tab.title
        writes = []

        async def navigate():
            old = await title()
            writes.append(await tab.evaluate("Number(document.querySelector('button').dataset.count)"))
            await tab.goto("data:text/html,<title>Next</title><button>Continue</button>")
            return old

        with monkeypatch.context() as patch:
            patch.setattr(tab, "title", navigate)
            result = await s.do('click "Save" => "Done"', report=True)
        _check_completed(result)
        assert writes == [1]
        assert "Continue" in (await s.do("look"))["said"][0]


@pytest.mark.asyncio
async def test_lost_renderer_during_final_read_preserves_step_receipt(tmp_path):
    from hutch import driver

    s, _, _ = _session(tmp_path)
    s._aria.side_effect = ['- button "Done" [ref=e1]', driver.TARGET_CLOSED[0]("renderer closed")]
    result = await steps.run(s, 'wait "Done" 1', report=True)
    _check_completed(result)
    assert not s._seen and not s._read_at
    assert s._aria.await_count == 2


@pytest.mark.asyncio
async def test_legacy_result_keeps_its_shape_when_the_final_view_is_lost(tmp_path):
    s, tab, _ = _session(tmp_path)

    async def navigate():
        tab.url += "#next"
        return "Obsolete"

    tab.title.side_effect = navigate
    result = await steps.run(s, 'wait "Done" 1')
    assert result["ok"] and result["done"] == 1 and not result["page"]
    assert "report" not in result and "view_status" not in result
    assert any("look" in note for note in result["notes"])
