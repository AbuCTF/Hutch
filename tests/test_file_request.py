"""An embedded caller can review and answer a specific file request through public APIs."""

import argparse
import asyncio
import dataclasses
import json
from unittest.mock import AsyncMock, Mock

import pytest

import hutch
from hutch import Pool, Session, cli, commands
from hutch.errors import NotReady


@pytest.mark.asyncio
async def test_no_pending_request_is_a_normal_result(tmp_path):
    s = Session("local", str(tmp_path), headless=True)
    assert await s.file_request() is None
    assert await commands.call(s, "file_request") is None
    for value in (None, 0, True, "", "   ", []):
        with pytest.raises(ValueError, match="request_id"):
            await s.set_files([], request_id=value)
        with pytest.raises(ValueError, match="request_id"):
            await s.dismiss_file_chooser(value)
    with pytest.raises(NotReady, match="file chooser"):
        await s.dismiss_file_chooser("not-open")


def _live(tmp_path):
    s = Session("reader", str(tmp_path), headless=True, capture=False)
    s._context = Mock()
    page = s._focus = Mock(context=s._context, url="about:blank", is_closed=Mock(return_value=False))
    s._pages = [page]
    s._target_ids[page] = "t1"
    return s


def _prompt(s):
    element = Mock(evaluate=AsyncMock(return_value=[".txt", False, False]), dispose=AsyncMock())
    chooser = Mock(page=s._focus, element=element, set_files=AsyncMock(), is_multiple=Mock(return_value=False))
    s._on_file_chooser(chooser)
    return chooser


@pytest.mark.asyncio
async def test_request_received_while_paused_releases_the_input(tmp_path):
    session = _live(tmp_path)
    session.pause()
    ignored = _prompt(session)
    session.resume()
    assert await session.file_request() is None
    assert not session.events.since(0, {"filechooser"})
    await session.close()
    ignored.set_files.assert_not_awaited()
    ignored.element.dispose.assert_awaited_once_with()
    assert not session._chooser_cleanups


@pytest.mark.asyncio
async def test_cli_reports_json_for_empty_review_answer_and_dismissal(tmp_path, capsys, monkeypatch):
    session = _live(tmp_path)
    session.events.stream_id = "1" * 32  # a valid hex id should not become a CLI number

    async def in_process(pool, args, cmd, kw, positional):
        return await commands.call(session, cmd, kw, positional)

    monkeypatch.setattr(cli, "_drive", in_process)

    async def call(command, *args):
        await cli.cmd_call(None, argparse.Namespace(name="local", cmd=command, args=list(args)))
        return json.loads(capsys.readouterr().out)

    assert await call("file_request") is None
    first = _prompt(session)
    request = await call("file_request")
    token = "request_id=" + request["request_id"]
    with pytest.raises(ValueError, match="request_id"):
        await call("set_files", "files:=[]", "request_id=null")
    first.set_files.assert_not_called()
    assert (await call("set_files", "files:=[]", token))["status"] == "answered"
    first.set_files.assert_awaited_once_with([])
    second = _prompt(session)
    token = "request_id=" + (await call("file_request"))["request_id"]
    assert (await call("dismiss_file_chooser", token))["status"] == "dismissed"
    second.set_files.assert_not_awaited()
    assert await call("file_request") is None
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["replace", "dismiss", "cancel", "second_answer"])
async def test_review_may_become_stale_during_validation(tmp_path, interruption):
    s = _live(tmp_path)
    first = _prompt(s)
    request = await s.file_request()
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait(*args):
        entered.set()
        await release.wait()
        return [".txt", False, False]

    first.element.evaluate.side_effect = wait
    sending = asyncio.create_task(s.set_files([], request_id=request.request_id))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if interruption == "replace":
            second = _prompt(s)
        if interruption == "dismiss":
            await s.dismiss_file_chooser(request.request_id)
        if interruption == "cancel":
            sending.cancel()
        if interruption == "second_answer":
            first.element.evaluate.side_effect = None
            await s.set_files([], request_id=request.request_id)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError if interruption == "cancel" else NotReady):
        await sending
    assert first.set_files.await_count == int(interruption == "second_answer")
    if interruption == "replace":
        next_request = await s.file_request()
        assert next_request.request_id != request.request_id
        second.set_files.assert_not_awaited()
    if interruption == "cancel":
        assert await s.file_request() == request
    await s.close()


@pytest.mark.asyncio
async def test_request_is_independent_of_mutable_rows_and_other_sessions(tmp_path):
    first, second = _live(tmp_path / "one"), _live(tmp_path / "two")
    one, two = _prompt(first), _prompt(second)
    question = await first.file_request()
    row, = second.events.since()
    row.update(seq=question.seq, request_id=question.request_id, multiple=True, tab=123, target_id="other")
    later = await second.file_request()
    assert later.seq == question.seq and later.request_id != question.request_id
    assert later.tab == 0 and not later.multiple and later.target_id == "t1"
    with pytest.raises(NotReady):
        await second.set_files([], request_id=question.request_id)
    two.set_files.assert_not_awaited()
    one.set_files.side_effect = RuntimeError("synthetic local path")
    with pytest.raises(NotReady) as failure:
        await first.set_files([], request_id=question.request_id)
    assert "synthetic local path" not in str(failure.value)
    assert await first.file_request() is None
    await asyncio.gather(first.close(), second.close())


async def _open(s, selector):
    start = await s.observations()
    await s.click(selector)
    update = await s.observations(after=start.cursor, stream_id=start.stream_id, types=["filechooser"], timeout=5)
    item, = update.items
    request = await s.file_request()
    assert isinstance(request, hutch.FileRequest)
    assert (request.seq, request.stream_id) == (item.seq, update.stream_id)
    assert request.target_id == item.target_id and request.tab == item.tab
    assert request.request_id and request == await s.file_request()
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_review_answer_and_dismiss_do_not_expose_or_clear_files(tmp_path, driver):
    fixture = tmp_path / "chooser.html"
    fixture.write_text("""<title>Files</title>
        <input id=report type=file accept=".txt,text/plain" onchange="this.dataset.changes = 1 + +(this.dataset.changes || 0)">
        <input id=extras type=file multiple>""")
    document = tmp_path / "reviewed ü.txt"
    document.write_text("fixture", encoding="utf8")
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("local", headless=True, private=True, driver=driver)
        await s.goto(fixture.as_uri())
        assert await s.file_request() is None
        first = await _open(s, "#report")
        assert first.accept == ".txt,text/plain" and not first.multiple and not first.directory
        with pytest.raises(dataclasses.FrozenInstanceError):
            first.tab = 7
        public = await commands.call(s, "file_request")
        assert public == dataclasses.asdict(first)
        assert str(tmp_path) not in json.dumps(public)
        with pytest.raises(ValueError, match="one file"):
            await s.set_files([str(document)] * 2, request_id=first.request_id)
        assert first == await s.file_request()

        receipt = await commands.call(s, "set_files", {"files": [str(document)], "request_id": first.request_id})
        assert receipt == {"status": "answered", "request_id": first.request_id, "count": 1}
        assert await s.file_request() is None
        state = "[report.files.length, report.files[0]?.name, report.dataset.changes]"
        assert await s.evaluate(state) == [1, document.name, "1"]
        again = await _open(s, "#report")
        assert again.request_id != first.request_id
        with pytest.raises(NotReady, match="file chooser"):
            await s.set_files([], request_id=first.request_id)
        with pytest.raises(NotReady, match="file chooser"):
            await s.dismiss_file_chooser(first.request_id)
        assert again == await s.file_request()
        receipt = await commands.call(s, "dismiss_file_chooser", {"request_id": again.request_id})
        assert receipt == {"status": "dismissed", "request_id": again.request_id}
        assert await s.evaluate(state) == [1, document.name, "1"]
        assert await s.file_request() is None
        with pytest.raises(NotReady):
            await s.dismiss_file_chooser(again.request_id)

        clear = await _open(s, "#report")
        assert (await s.set_files([], request_id=clear.request_id))["count"] == 0
        assert await s.evaluate("report.files.length") == 0
        multiple = await _open(s, "#extras")
        assert multiple.multiple and not multiple.accept
        await s.set_files([str(document), str(fixture)], request_id=multiple.request_id)
        assert await s.evaluate("extras.files.length") == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_old_identity_or_changed_input_cannot_authorize_a_later_question(tmp_path, driver):
    fixture = tmp_path / "two.html"
    fixture.write_text('<input id=a type=file><input id=b type=file>')
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("local", headless=True, private=True, driver=driver)
        await s.goto(fixture.as_uri())
        old = await _open(s, "#a")
        current = await _open(s, "#b")
        with pytest.raises(NotReady):
            await s.set_files([str(fixture)], request_id=old.request_id)
        assert await s.file_request() == current
        assert await s.evaluate("b.files.length") == 0
        await s.dismiss_file_chooser(current.request_id)
        for mutation in ("a.accept = '.png'", "a.multiple = true", "a.disabled = true",
                         "a.webkitdirectory = true", "a.replaceWith(a.cloneNode())"):
            await s.goto(fixture.as_uri())
            original = await _open(s, "#a")
            await s.evaluate(mutation)
            with pytest.raises(NotReady, match="file chooser"):
                await s.set_files([str(fixture)], request_id=original.request_id)
            assert await s.file_request() is None
            assert await s.evaluate("a.files.length") == 0
        await s.goto(fixture.as_uri())
        previous = await _open(s, "#a")
        await s.goto(fixture.as_uri())
        assert await s.file_request() is None
        with pytest.raises(NotReady):
            await s.set_files([], request_id=previous.request_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_only_a_dispatched_batch_click_retires_a_pending_choice(tmp_path, driver):
    fixture = tmp_path / "button.html"
    fixture.write_text('<title>Initial</title><input id=f type=file><button onclick="document.title+=1">Continue</button>')
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("local", headless=True, private=True, driver=driver)
        await s.goto(fixture.as_uri())
        pending = await _open(s, "#f")
        refused = await s.do('click "Continue"', before=lambda *_: False, report=True)
        assert refused["done"] == 0 and "not approved" in refused["error"]
        assert await s.file_request() == pending
        result = await s.do('click "Continue"', report=True)
        assert result["done"] == 1 and result["title"] == "Initial1"
        assert await s.file_request() is None
        with pytest.raises(NotReady):
            await s.set_files([], request_id=pending.request_id)
