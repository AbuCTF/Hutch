"""An optional validator for the accessibility text in page_state."""

import json

import pytest

from hutch import Pool, commands


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_reuse_requires_identical_snapshot_in_the_same_tab(tmp_path, driver):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("local", headless=True, private=True, driver=driver)
        url = "data:text/html,<title>Inbox</title><button>First</button><button>Second</button>"
        await s.goto(url)
        default = await s.page_state()
        assert set(default) == {"url", "title", "dom", "changes"}
        assert "First" in default["dom"]
        with pytest.raises(ValueError, match="dom_cursor"):
            await s.page_state(dom_cursor=True)

        first = await s.page_state(dom_cursor="")
        cursor = first["dom_cursor"]
        assert cursor and first["dom"] == default["dom"] and not first["dom_reused"]
        same = await commands.call(s, "page_state", {"dom_cursor": cursor})
        assert same["dom_reused"] and same["dom"] is None and same["dom_cursor"] == cursor
        assert json.loads(json.dumps(same)) == same
        await s.evaluate("document.querySelector('button').focus()")
        focused = await s.page_state(dom_cursor=cursor)
        assert focused["dom"] and focused["dom"] != first["dom"]
        assert not focused["dom_reused"] and focused["dom_cursor"] != cursor
        stale = await s.page_state(dom_cursor=cursor)
        assert stale["dom"] == focused["dom"] and not stale["dom_reused"]

        await s.new_page()
        await s.goto(url)
        other = await s.page_state(dom_cursor=stale["dom_cursor"])
        assert other["dom"] and not other["dom_reused"]
        await s._require_page().reload()
        refreshed = await s.page_state(dom_cursor=other["dom_cursor"])
        assert refreshed["dom"] and not refreshed["dom_reused"]
        assert refreshed["dom_cursor"] != other["dom_cursor"]


@pytest.mark.asyncio
async def test_missing_tree_or_reconnection_cannot_authorize_reuse(tmp_path):
    from unittest.mock import AsyncMock, Mock

    from hutch import Session
    from hutch.events import EventLog

    s = Session("local", str(tmp_path))
    page = Mock(url="about:blank", title=AsyncMock(return_value="Inbox"))
    s._active_page = lambda: page
    s._aria = AsyncMock(return_value="button")
    cursor = (await s.page_state(dom_cursor=""))["dom_cursor"]
    s.events = EventLog()
    fresh = await s.page_state(dom_cursor=cursor)
    assert fresh["dom"] == "button" and not fresh["dom_reused"]
    s._aria.return_value = None
    cursor = fresh["dom_cursor"]
    missing = await s.page_state(dom_cursor=cursor)
    assert missing["dom"] is None and not missing["dom_reused"] and missing["dom_cursor"] is None
    s._aria.return_value = "button"
    assert (await s.page_state(dom_cursor=cursor))["dom"] == "button"


@pytest.mark.asyncio
async def test_intervening_batch_cannot_relabel_the_callers_cached_tree(tmp_path):
    from unittest.mock import AsyncMock, Mock

    from hutch import Session, steps

    s = Session("local", str(tmp_path))
    page = Mock(url="about:blank", title=AsyncMock(return_value="Inbox"))
    s._active_page = lambda: page
    s._aria = AsyncMock(return_value="before")
    cursor = (await s.page_state(dom_cursor=""))["dom_cursor"]
    run = steps.Run(s)
    run._raw = (page, page.url, "after", 1)
    run._shown()
    s._aria.return_value = "after"
    result = await s.page_state(dom_cursor=cursor)
    assert not result["dom_reused"] and result["dom"] == "after"


@pytest.mark.asyncio
async def test_cli_cursor_mode_preserves_json_even_when_changes_empty(monkeypatch, capsys):
    from argparse import Namespace
    from unittest.mock import AsyncMock

    from hutch import cli

    reply = {"dom": "focused button", "changes": "", "dom_cursor": "d123", "dom_reused": False}
    drive = AsyncMock(return_value=reply)
    monkeypatch.setattr(cli, "_drive", drive)
    await cli.cmd_call(None, Namespace(name="local", cmd="page_state", args=["dom_cursor="]))
    assert drive.await_args.args[3] == {"dom_cursor": ""}
    assert json.loads(capsys.readouterr().out) == reply


@pytest.mark.asyncio
async def test_target_switch_during_conditional_read_refuses_a_mixed_result(tmp_path):
    from unittest.mock import AsyncMock, Mock

    from hutch import Session

    s = Session("local", str(tmp_path))
    first = Mock(url="about:blank", title=AsyncMock(return_value="Inbox"))
    s._active_page = Mock(return_value=first)
    s._aria = AsyncMock(return_value="button")
    cursor = (await s.page_state(dom_cursor=""))["dom_cursor"]

    async def switch(page):
        s._active_page.return_value = Mock()
        return "button"

    s._aria = switch
    with pytest.raises(RuntimeError, match="target changed"):
        await s.page_state(dom_cursor=cursor)


@pytest.mark.asyncio
async def test_unchanged_batch_reads_fresh_tree_but_parses_only_once(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from hutch import Session, steps

    s = Session("local", str(tmp_path))
    page = Mock(url="about:blank", evaluate=AsyncMock(return_value=123))
    s._active_page = s._require_page = lambda: page
    raw = '- button "Send" [ref=e1]'
    s._aria = AsyncMock(return_value=raw)
    s._remember_snapshot(page, page.url, raw, 0)
    parse = Mock(wraps=steps.reader.lines)
    monkeypatch.setattr(steps.reader, "lines", parse)
    run = steps.Run(s)
    assert await run.show() == "(nothing changed)"
    s._aria.assert_awaited_once_with(page)
    parse.assert_called_once_with(raw)
    assert s._read_at[page] == 123 and s._seen[page][2] > 0
    run.whole = True
    assert "Send" in await run.show()


@pytest.mark.asyncio
@pytest.mark.parametrize("main_frame", [True, False])
async def test_navigation_during_conditional_read_cannot_issue_a_cursor(tmp_path, main_frame):
    from unittest.mock import AsyncMock, Mock

    from hutch import Session

    s = Session("local", str(tmp_path), capture=False)
    page = Mock(url="about:blank", title=AsyncMock(return_value="Inbox"), is_closed=Mock(return_value=False))
    s._active_page = lambda: page
    s._pages = [page]
    s._watch(page)
    callbacks = {name: fn for (name, fn), _ in page.on.call_args_list}
    s._aria = AsyncMock(return_value="earlier")
    first = await s.page_state(dom_cursor="")

    async def navigate(tab):
        callbacks["framenavigated"](tab.main_frame if main_frame else Mock())
        return "obsolete"

    s._aria = navigate
    with pytest.raises(RuntimeError, match="navigat"):
        await s.page_state(dom_cursor=first["dom_cursor"], dom_patch=True)
    s._aria = AsyncMock(return_value="current")
    fresh = await s.page_state(dom_cursor=first["dom_cursor"], dom_patch=True)
    assert fresh["dom"] == "current" and not fresh.get("dom_patch")
    assert "obsolete" not in (fresh["changes"] or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [True, False])
async def test_batch_cannot_pair_old_address_with_new_tree(tmp_path, repeat):
    from unittest.mock import Mock

    from hutch import Session, steps

    s = Session("local", str(tmp_path))
    page = Mock(url="about:blank")
    s._require_page = lambda: page
    calls = []

    async def navigate(tab):
        calls.append(tab)
        if len(calls) == 1 or repeat:
            tab.url = "data:text/html,editor"
            s._dom_generation[tab] = object()
            return '- button "obsolete" [ref=e1]'
        return '- button "Save" [ref=e2]'

    s._aria = navigate
    run = steps.Run(s)
    if repeat:
        with pytest.raises(steps.StepError, match="navigation"):
            await run.page()
        assert run._raw is None
    else:
        await run.page()
        assert run._raw[1] == page.url and "Save" in run._raw[2]
    assert calls == [page, page]


@pytest.mark.asyncio
async def test_fresh_read_does_not_probe_for_reusable_tree(tmp_path):
    from unittest.mock import AsyncMock, Mock

    from hutch import Session, steps

    s = Session("local", str(tmp_path), capture=False)
    s._context = object()
    page = Mock(url="about:blank", frames=[], title=AsyncMock(return_value="Inbox"),
                is_closed=Mock(return_value=False), evaluate=AsyncMock(return_value=None))
    s._active_page = s._require_page = lambda: page
    s._aria = AsyncMock(return_value='- button "Save" [ref=e1]')
    s._remember_snapshot(page, page.url, "old", 0)
    s._read_at[page] = [1, 2]
    for action in ('find "Save"', "look", 'wait "Save" 1'):
        assert (await steps.run(s, action))["ok"]
    assert s._aria.await_count == 4  # wait also returns a fresh final view
    assert all(c.args[0] != steps._unread_js() for c in page.evaluate.await_args_list)
