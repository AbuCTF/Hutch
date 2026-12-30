"""An upload answers only the chooser opened by the intended live tab."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session


def _page(s):
    tab = Mock(context=s._context, url="about:blank", is_closed=Mock(return_value=False))
    s._pages.append(tab)
    s._target_ids[tab] = f"T{len(s._pages)}"
    return tab


def _start(tmp_path):
    s = Session("worker", str(tmp_path), headless=True, capture=False)
    s._context = Mock()
    s._focus = _page(s)
    return s, s._focus


def _choose(s, page):
    chooser = Mock(page=page, is_multiple=Mock(return_value=False), set_files=AsyncMock())
    s._on_file_chooser(chooser)
    return chooser, s.events.since(0, {"filechooser"})[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["answered", "cancelled", "failed"])
async def test_a_new_question_cannot_receive_the_old_answer(tmp_path, outcome):
    s, page = _start(tmp_path)
    first, question = _choose(s, page)
    started, release = asyncio.Event(), asyncio.Event()

    async def dispatch(files):
        started.set()
        await release.wait()
        if outcome == "failed":
            raise RuntimeError("interrupted")

    first.set_files.side_effect = dispatch
    response = asyncio.create_task(s.set_files([]))
    await asyncio.wait_for(started.wait(), 2)
    with pytest.raises(RuntimeError):
        await s.set_files([])
    second, later = _choose(s, page)
    if outcome == "cancelled":
        response.cancel()
    release.set()
    if outcome == "answered":
        assert await response == {"files": []}
        assert question["answered"] is True
    else:
        with pytest.raises(asyncio.CancelledError if outcome == "cancelled" else RuntimeError):
            await response
        assert question["status"] == "uncertain"
    assert not later.get("answered")
    assert s._file_chooser is second
    first.set_files.assert_awaited_once_with([])
    second.set_files.assert_not_awaited()
    await s.set_files([])
    assert later["answered"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["close", "navigation", "crash", "pause", "disconnect", "replacement",
                                    "scope", "focus", "identity", "generation"])
async def test_stale_file_question_does_not_dispatch(tmp_path, change):
    s, page = _start(tmp_path)
    s._setup_page(page)
    handlers = {kind: cb for kind, cb in (call.args for call in page.on.call_args_list)}
    chooser, question = _choose(s, page)
    if change == "close":
        page.is_closed.return_value = True
        handlers["close"](page)
    elif change == "navigation":
        handlers["framenavigated"](page.main_frame)
    elif change == "crash":
        handlers["crash"](page)
    elif change == "pause":
        s.pause()
        s.resume()
    elif change == "disconnect":
        s._end_stream("disconnected")
    elif change == "replacement":
        s._context = Mock()
    elif change == "identity":
        s._target_ids[page] = "changed"
    elif change == "generation":
        s._dom_generation[page] = object()
    elif change == "scope":
        page.url = "http://localhost/"
        s._allow = {"127.0.0.1"}
    else:
        s._focus = _page(s)
    with pytest.raises(RuntimeError):
        await s.set_files([])
    chooser.set_files.assert_not_awaited()
    assert not question.get("answered")
    if change not in ("focus", "scope"):
        assert s._file_chooser is None and question["status"] == "expired"


@pytest.mark.asyncio
async def test_unrelated_page_events_do_not_retire_a_request(tmp_path):
    s, first = _start(tmp_path)
    other = _page(s)
    chooser, question = _choose(s, first)
    s._on_page_closed(other)
    await s.set_files([])
    chooser.set_files.assert_awaited_once_with([])
    assert question["answered"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
@pytest.mark.parametrize("race", ["another_tab", "second_question"])
async def test_upload_click_cannot_answer_an_unrelated_file_question(tmp_path, driver, race, monkeypatch):
    upload = tmp_path / "fixture.txt"
    upload.write_text("fixture")
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("local", headless=True, private=True, driver=driver)
        other = s._require_page()
        await other.set_content('<input id="wrong" type="file">')
        page = await s.new_page()
        await page.set_content('<button>Attach</button><input id="first" type="file"><input id="later" type="file">')
        approved = []

        async def confirm(step, node):
            approved.append((step["verb"], node["name"]))
            return True

        async def click(tab, ref):
            assert tab is page
            for actor, selector in ([(other, "#wrong")] if race == "another_tab"
                                    else [(page, "#first"), (page, "#later")]):
                seq = s.events.last
                await actor.click(selector)
                assert await s.events.wait(seq, {"filechooser"}, timeout=5)

        monkeypatch.setattr(s, "_click", click)
        result = await s.do(f'upload "Attach" "{upload}"', before=confirm, report=True)
        assert approved == [("upload", "Attach")]
        for tab in (page, other):
            assert await tab.evaluate("Array.from(document.querySelectorAll('input'), e => e.files.length).every(n => !n)")
        assert result["done"] == 0 and "file chooser" in result["error"]
        assert str(upload) not in result["error"]
        assert result["report"][0]["status"] == "uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["scope", "selection", "navigation"])
async def test_direct_file_assignment_rechecks_before_dispatch(tmp_path, change):
    s, page = _start(tmp_path)
    s._require_page = Mock(return_value=page)
    page.set_input_files = AsyncMock()
    s._effect_result = AsyncMock()

    async def prepare(*args):
        if change == "scope":
            page.url = "http://localhost/"
            s._allow = {"127.0.0.1"}
        if change == "selection":
            s._focus = _page(s)
        if change == "navigation":
            s._dom_generation[page] = object()

    s._effect_start = prepare
    with pytest.raises(RuntimeError):
        await s.set_input_files("input", [])
    page.set_input_files.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["answered", "failed", "cancel", "pause", "new_request", "closed"])
async def test_one_handle_release_per_retired_file_question(tmp_path, end):
    s, page = _start(tmp_path)
    chooser, original = _choose(s, page)
    released = asyncio.Event()
    chooser.element.dispose = AsyncMock(side_effect=released.set)
    if end == "answered":
        await s.set_files([])
    elif end == "failed":
        chooser.set_files.side_effect = RuntimeError("synthetic interruption")
        with pytest.raises(RuntimeError, match="interruption"):
            await s.set_files([])
    elif end == "cancel":
        entered = asyncio.Event()

        async def sending(files):
            entered.set()
            await asyncio.Future()

        chooser.set_files.side_effect = sending
        task = asyncio.create_task(s.set_files([]))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif end == "pause":
        s.pause()
    elif end == "new_request":
        second, later = _choose(s, page)
        second.element.dispose = AsyncMock()
        await asyncio.sleep(0)
        assert original["status"] == "expired"
        assert "status" not in later
        second.element.dispose.assert_not_awaited()
        await s.set_files([])
    else:
        await asyncio.gather(s.close(), s.close())
    await asyncio.wait_for(released.wait(), 1)
    await s.close()
    assert not s._chooser_cleanups
    chooser.element.dispose.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_release_error_does_not_reverse_the_driver_result(tmp_path):
    s, page = _start(tmp_path)
    chooser, event = _choose(s, page)
    chooser.element.dispose = AsyncMock(side_effect=RuntimeError("already detached"))
    assert await s.set_files([]) == {"files": []}
    assert event["status"] == "answered"
    chooser.element.dispose.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_repeated_cancellation_does_not_abandon_disposal(tmp_path):
    s, page = _start(tmp_path)
    chooser, event = _choose(s, page)
    entered, release = asyncio.Event(), asyncio.Event()

    async def disposal():
        entered.set()
        await release.wait()

    chooser.element.dispose = AsyncMock(side_effect=disposal)
    answer = asyncio.create_task(s.set_files([]))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert event["status"] == "answered"
        answer.cancel()
        await asyncio.sleep(0)
        answer.cancel()
        await asyncio.sleep(0)
        assert not answer.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await answer
    assert event["status"] == "answered" and not s._chooser_cleanups
    chooser.element.dispose.assert_awaited_once_with()
