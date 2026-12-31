"""Lossless, opt-in changes against one complete accessibility snapshot."""

import json
from argparse import Namespace
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session, cli, commands


def restore(previous, cursor, result):
    patch = result["dom_patch"]
    assert patch["base_cursor"] == cursor != result["dom_cursor"]
    assert result["dom"] is None and not result["dom_reused"]
    lines = previous.split("\n")
    if "rows" in patch:
        last = -1
        for index, text in patch["rows"]:
            assert last < index < len(lines) and "\n" not in text
            lines[index] = text
            last = index
        return "\n".join(lines)
    start = patch["start"]
    assert 0 <= start <= start + patch["delete"] <= len(lines)
    lines[start:start + patch["delete"]] = patch["insert"]
    return "\n".join(lines)


def synthetic(tmp_path, text):
    s = Session("local", str(tmp_path))
    page = Mock(url="about:blank", title=AsyncMock(return_value="Inbox"))
    s._active_page = lambda: page
    s._aria = AsyncMock(return_value=text)
    return s


_TREE = "\n".join(f'- button "Item {i}" [ref=e{i}]' for i in range(100))


@pytest.mark.asyncio
async def test_sparse_requires_matching_base_and_explicit_mode(tmp_path):
    s = synthetic(tmp_path, _TREE)
    for args in ({"dom_patch": "sparse"}, {"dom_patch": "yes", "dom_cursor": ""}):
        with pytest.raises(ValueError, match="dom_patch"):
            await s.page_state(**args)
    s._aria.assert_not_awaited()
    first = await s.page_state(dom_cursor="")
    cursor = first["dom_cursor"]
    lines = _TREE.split("\n")
    lines[0], lines[-1] = "東京 👩‍💻\r\u2028", ""
    changed = s._aria.return_value = "\n".join(lines)
    result = await commands.call(s, "page_state", {"dom_cursor": cursor, "dom_patch": "sparse"})
    assert result["dom_patch"]["rows"] == [[0, lines[0]], [99, ""]]
    assert restore(_TREE, cursor, json.loads(json.dumps(result))) == changed
    same = await s.page_state(dom_cursor=result["dom_cursor"], dom_patch="sparse")
    assert same["dom_reused"] and "dom_patch" not in same
    stale = await s.page_state(dom_cursor=cursor, dom_patch="sparse")
    assert stale["dom"] == changed and "dom_patch" not in stale
    s._aria.return_value = _TREE
    legacy = await s.page_state(dom_cursor=stale["dom_cursor"], dom_patch=True)
    assert legacy["dom"] == _TREE and "dom_patch" not in legacy


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [128, 129])
async def test_sparse_bound_and_dense_fallback(tmp_path, count):
    old = ("old\n" + "x" * 100 + "\n") * count + "x" * 1000
    s = synthetic(tmp_path, old)
    cursor = (await s.page_state(dom_cursor=""))["dom_cursor"]
    changed = s._aria.return_value = old.replace("old", "new")
    result = await s.page_state(dom_cursor=cursor, dom_patch="sparse")
    assert restore(old, cursor, result) == changed
    assert ("rows" in result["dom_patch"]) == (count == 128)
    s._aria.return_value = changed.replace("new", "x").replace("x", "y")
    dense = await s.page_state(dom_cursor=result["dom_cursor"], dom_patch="sparse")
    assert dense["dom"] == s._aria.return_value and "dom_patch" not in dense


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "intro\n" + _TREE, _TREE + "\n", _TREE.split("\n", 1)[1],
    _TREE.replace("Item 50", "選択 👩‍💻\r\nline\u2028two"),
    _TREE.replace("[ref=e50]", "[active] [ref=e50]"),
    _TREE.replace("[ref=e50]", "[ref=f1e27]"),
])
async def test_patch_round_trip_and_stale_retry(tmp_path, change):
    s = synthetic(tmp_path, _TREE)
    first = await s.page_state(dom_cursor="", dom_patch=True)
    cursor = first["dom_cursor"]
    assert first["dom"] == _TREE
    s._aria.return_value = change
    result = await commands.call(s, "page_state", {"dom_cursor": cursor, "dom_patch": True})
    assert restore(first["dom"], cursor, json.loads(json.dumps(result))) == change
    assert len(json.dumps(result)) < len(json.dumps(change))
    same = await s.page_state(dom_cursor=result["dom_cursor"], dom_patch=True)
    assert same["dom_reused"] and not same.get("dom_patch")
    stale = await s.page_state(dom_cursor=cursor, dom_patch=True)
    assert stale["dom"] == change and not stale.get("dom_patch")


@pytest.mark.asyncio
async def test_patch_requires_opt_in_and_a_smaller_reply(tmp_path):
    s = synthetic(tmp_path, _TREE)
    for args in ({"dom_patch": True}, {"dom_patch": 1, "dom_cursor": ""}):
        with pytest.raises(ValueError, match="dom_"):
            await s.page_state(**args)
    s._aria.assert_not_awaited()
    first = await s.page_state(dom_cursor="")
    s._aria.return_value = _TREE + "\nextra"
    ordinary = await s.page_state(dom_cursor=first["dom_cursor"])
    assert ordinary["dom"] == s._aria.return_value and "dom_patch" not in ordinary
    s._aria.return_value = "small"
    small = await s.page_state(dom_cursor=ordinary["dom_cursor"], dom_patch=True)
    assert small["dom"] == "small" and not small.get("dom_patch")
    s._aria.return_value = _TREE
    full = await s.page_state(dom_cursor=small["dom_cursor"], dom_patch=True)
    assert full["dom"] == _TREE and not full.get("dom_patch")


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_real_patch_against_fresh_tree_and_reload(tmp_path, driver):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("local", headless=True, private=True, driver=driver)
        await s.goto("data:text/html,<title>Local</title>")
        page = s._require_page()
        await page.set_content("".join(f"<button>Item {i}</button>" for i in range(100)))
        first = await s.page_state(dom_cursor="")
        await page.evaluate("document.querySelectorAll('button')[40].textContent='東京 📦'")
        result = await s.page_state(dom_cursor=first["dom_cursor"], dom_patch=True)
        assert restore(first["dom"], first["dom_cursor"], result) == await s._aria(page)
        await page.evaluate("document.querySelectorAll('button').forEach((b,i)=>{if(i===0||i===99)b.textContent='📦'})")
        cursor = result["dom_cursor"]
        base = restore(first["dom"], first["dom_cursor"], result)
        result = await s.page_state(dom_cursor=cursor, dom_patch="sparse")
        assert len(result["dom_patch"]["rows"]) == 2
        assert restore(base, cursor, result) == await s._aria(page)
        await page.reload()
        await page.set_content("".join(f"<button>Item {i}</button>" for i in range(100)))
        fresh = await s.page_state(dom_cursor=result["dom_cursor"], dom_patch=True)
        assert fresh["dom"] and not fresh.get("dom_patch")


@pytest.mark.asyncio
async def test_cli_can_request_patch(monkeypatch, capsys):
    drive = AsyncMock(return_value={"dom": None, "dom_patch": {"start": 1}})
    monkeypatch.setattr(cli, "_drive", drive)
    await cli.cmd_call(None, Namespace(name="local", cmd="page_state", args=["dom_cursor=d1", "dom_patch=true"]))
    assert drive.await_args.args[3] == {"dom_cursor": "d1", "dom_patch": True}
    assert json.loads(capsys.readouterr().out) == drive.return_value
    await cli.cmd_call(None, Namespace(name="local", cmd="page_state", args=["dom_cursor=d1", "dom_patch=sparse"]))
    assert drive.await_args.args[3] == {"dom_cursor": "d1", "dom_patch": "sparse"}
