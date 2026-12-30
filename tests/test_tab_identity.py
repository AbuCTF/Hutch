"""Carry identity across list and action calls, even with identical tabs."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session, cli, commands, daemon
from hutch.errors import NotReady, UsageError
from hutch.events import EventLog

pytestmark = pytest.mark.asyncio


def _session(root):
    s = Session("local", str(root), headless=True, capture=False)
    s._owned, s._context = True, Mock(pages=[])
    for tid in ("chosen", "survivor", "active"):
        page = Mock(is_closed=Mock(return_value=False), url="about:blank",
                    title=AsyncMock(return_value="Same"), close=AsyncMock(), bring_to_front=AsyncMock())
        s._pages.append(page)
        s._target_ids[page] = tid
        s._agent_pages.add(page)
        assert s._lease(page)
    s._focus = s._pages[-1]
    s.page_state = AsyncMock(return_value={"title": "Same"})
    return s, *s._pages


@pytest.mark.parametrize("action", ["switch_page", "release_tab", "close_page"])
@pytest.mark.parametrize("change", ["closed", "reassigned", "new_connection"])
async def test_guarded_action_never_uses_the_replacement(tmp_path, action, change):
    s, chosen, survivor, active = _session(tmp_path)
    old = await commands.call(s, "pages")
    assert "tab_target" not in old[0]
    guarded = await commands.call(s, "pages", {"identify": True})
    target = guarded[0]["tab_target"]
    assert target == {"index": 0, "target_id": "chosen", "stream_id": s.events.stream_id}
    if change == "closed":
        chosen.is_closed.return_value = True
    elif change == "reassigned":
        s._target_ids[chosen] = "other"
    else:
        s.events = EventLog()
    with pytest.raises(NotReady, match="changed"):
        await commands.call(s, action, target)
    assert s._focus is active and set(s._leased) == {"chosen", "active", "survivor"}
    for page in (chosen, survivor, active):
        page.close.assert_not_called()
        page.bring_to_front.assert_not_called()
    s._release_all()


@pytest.mark.parametrize("change", ["navigate", "same_url", "stream", "id"])
async def test_the_listing_cannot_mix_tabs_or_documents(tmp_path, change):
    s, first, _, last = _session(tmp_path)

    async def reading():
        if change == "navigate":
            first.url = "about:blank#later"
        elif change == "same_url":
            s._dom_generation[first] = object()
        elif change == "stream":
            s.events = EventLog()
        else:
            s._target_ids[first] = "new"
        return "Same"

    last.title.side_effect = reading
    with pytest.raises(NotReady, match="tabs changed"):
        await s.pages()
    s._release_all()


async def test_listing_adds_no_claim_or_identity_for_a_personal_or_unconfirmed_tab(tmp_path):
    s, personal, missing, active = _session(tmp_path)
    s._owned = s.headless = False
    s._agent_pages.discard(personal)
    s._release("chosen")
    s._release("survivor")
    del s._target_ids[missing]
    listed = await s.pages(identify=True)
    for row in listed[:2]:
        request = row["tab_target"]
        assert request["target_id"] is None and request["stream_id"] == s.events.stream_id
        with pytest.raises(UsageError, match="target_id"):
            await s.close_page(**request)
    assert listed[2]["tab_target"]["target_id"] == "active"
    assert s._leased == {"active": active}
    personal.close.assert_not_called()
    missing.close.assert_not_called()
    s._release_all()


@pytest.mark.parametrize("action", ["switch_page", "release_tab", "close_page"])
async def test_partial_identity_is_not_an_unguarded_request(tmp_path, action):
    s, chosen, _, active = _session(tmp_path)
    with pytest.raises(UsageError, match="identify"):
        await s.pages(identify="true")
    for extra in ({"target_id": "chosen"}, {"stream_id": "x"}, {"target_id": False, "stream_id": "x"},
                  {"target_id": None}, {"stream_id": None}, {"target_id": None, "stream_id": None},
                  {"target_id": "chosen", "stream_id": " "}, {"target_id": " ", "stream_id": s.events.stream_id}):
        with pytest.raises(UsageError, match="target_id"):
            await commands.call(s, action, {"index": 0, **extra})
    assert s._focus is active and s._leased["chosen"] is chosen
    chosen.close.assert_not_called()
    chosen.bring_to_front.assert_not_called()
    s._release_all()


@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_public_guarded_actions_across_real_reordering(tmp_path, driver):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("queue", headless=True, private=True, driver=driver)
        await s.goto("data:text/html,<title>Same</title>")
        original = s._require_page()
        second = await s.new_page()
        await second.goto("data:text/html,<title>Same</title>")
        await s.new_page()
        active = await s.target_id()
        rows = await s.pages(identify=True)
        await original.close()
        for action in ("switch_page", "release_tab", "close_page"):
            with pytest.raises(NotReady, match="changed"):
                await commands.call(s, action, rows[0]["tab_target"])
        assert not second.is_closed() and await s.target_id() == active
        current = (await s.pages(identify=True))[0]["tab_target"]
        assert current["target_id"] == rows[1]["tab_target"]["target_id"]
        assert (await s.switch_page(**current))["title"] == "Same"
        with pytest.raises(NotReady, match="changed"):
            s.release_tab(**current)
        refreshed = (await s.pages(identify=True))[1]["tab_target"]
        assert s.release_tab(**refreshed) == {"released": True}
        await s.close_page(**refreshed)
        assert second.is_closed() and await s.target_id() == active


async def test_cli_preserves_the_complete_selector_without_rebinding(tmp_path, capsys, monkeypatch):
    s, first, survivor, active = _session(tmp_path)
    monkeypatch.setattr(daemon, "enabled", lambda: False)
    monkeypatch.setattr(cli, "_load", lambda *_: SimpleNamespace(endpoint="fixture"))
    pool = Mock(get=AsyncMock(return_value=s))
    args = SimpleNamespace(name="local", cmd="pages", args=["identify=true"], tab=None)
    await cli.cmd_call(pool, args)
    rows = json.loads(capsys.readouterr().out)
    first.is_closed.return_value = True
    args.cmd = "close_page"
    args.args = [f"{key}={value}" for key, value in rows[0]["tab_target"].items()]
    with pytest.raises(NotReady, match="changed"):
        await cli.cmd_call(pool, args)
    survivor.close.assert_not_called()
    assert s._focus is active
    s._release_all()
