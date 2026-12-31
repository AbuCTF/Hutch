import dataclasses
import json
import os
import subprocess
import sys

import pytest

from hutch import browser, commands
from hutch.session import SessionState


def test_registry_exposes_session_commands_only():
    names = commands.names()
    for n in ("click", "type", "type_text", "mouse_down", "keyboard_insert_text", "set_cookies",
              "websocket_log", "aria_snapshot", "arm_dialog"):
        assert n in names
    for n in ("launch", "close", "intercept", "expose_function", "spawn_options", "_ref"):
        assert n not in names and not commands.exists(n)
    sig = commands.describe("click")[0]["signature"]
    assert sig == "click(selector, *, wait_after='networkidle', timeout=5000)"
    assert commands.describe("type")[0]["signature"].startswith("type(selector, text")


def test_plain_makes_results_json_safe():
    @dataclasses.dataclass
    class D:
        a: bytes
        b: tuple

    out = commands.plain({"d": D(b"\x89PNG", (1, SessionState.ACTIVE)), 2: {3}})
    assert out == {"d": {"a": {"base64": "iVBORw=="}, "b": [1, "active"]}, "2": [3]}
    json.dumps(out)


@pytest.mark.asyncio
async def test_call_checks_arguments_against_the_signature():
    class Fake:
        async def click(self, selector, *, wait_after="networkidle", timeout=5000):
            return selector

    assert await commands.call(Fake(), "click", {"selector": "e1"}) == "e1"
    assert await commands.call(Fake(), "click", positional=["e2"]) == "e2"
    with pytest.raises(ValueError, match="click\\(selector"):
        await commands.call(Fake(), "click", {"bogus": 1})
    with pytest.raises(KeyError):
        await commands.call(Fake(), "launch", {})


def test_cli_call(tmp_path):
    base = str(tmp_path / "profiles")
    run = lambda *a: subprocess.run([sys.executable, "-m", "hutch.cli", "--base-dir", base, *a],
                                    capture_output=True, text=True, timeout=90)
    try:
        assert "mouse_down(" in run("call", "help").stdout
        assert run("create", "c").returncode == 0
        out = run("call", "c", "set_content", "<h1>hi</h1><p>x</p>")
        assert out.returncode == 0, out.stderr
        assert run("call", "c", "inner_text", "h1").stdout.strip() == "hi"
        compact = run("do", "c", "look", "--max-chars", "256")
        assert compact.returncode == 0, compact.stderr
        assert compact.stdout.startswith("done 1 of 1") and "hi" in compact.stdout
        assert len(compact.stdout.rstrip()) <= 256
        assert compact.stdout.rstrip().endswith("</untrusted_web_content>")
        assert json.loads(run("call", "c", "evaluate", "[1, 2]").stdout) == [1, 2]
        bad = run("call", "c", "click", "wait_after=load")
        assert bad.returncode == 1 and bad.stderr.startswith("hutch: click(selector")
        assert browser.status(os.path.join(base, "c"))
    finally:
        run("stop", "--all")


@pytest.mark.asyncio
async def test_mcp_call_tool(tmp_path):
    pytest.importorskip("mcp")
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    base = str(tmp_path / "profiles")
    params = StdioServerParameters(command=sys.executable, args=["-m", "hutch.mcp"],
                                   env={**os.environ, "HUTCH_BASE_DIR": base})
    async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
        await client.initialize()
        res = await client.call_tool("hutch_call", {"command": "help"})
        assert "keyboard_insert_text" in res.content[0].text
        res = await client.call_tool("hutch_call", {"command": "help keyboard_insert_text"})
        assert res.content[0].text.startswith("keyboard_insert_text(text)")
        await client.call_tool("hutch_sessions", {"action": "create", "name": "m", "headless": True})
        await client.call_tool("hutch_call", {"session": "m", "command": "set_content",
                                              "args": {"html": "<input id=q autofocus>"}})
        await client.call_tool("hutch_call", {"session": "m", "command": "keyboard_insert_text",
                                              "args": {"text": "typed"}})
        res = await client.call_tool("hutch_call", {"session": "m", "command": "input_value",
                                                    "args": {"selector": "#q"}})
        assert res.content[0].text == '<untrusted_web_content>\n"typed"\n</untrusted_web_content>'
        cursor = ""
        for reused in (False, True):
            res = await client.call_tool("hutch_call", {"session": "m", "command": "page_state",
                                                        "args": {"dom_cursor": cursor}})
            text = res.content[0].text
            assert text.startswith("<untrusted_web_content>\n") and text.endswith("\n</untrusted_web_content>")
            state = json.loads(text.splitlines()[1])
            assert state["dom_reused"] is reused and (state["dom"] is None) is reused
            if reused:
                assert state["dom_cursor"] == cursor
            cursor = state["dom_cursor"]
            assert cursor
        html = "".join(f"<button>Item {i}</button>" for i in range(40))
        await client.call_tool("hutch_call", {"session": "m", "command": "set_content", "args": {"html": html}})
        request = {"session": "m", "command": "page_state", "args": {"dom_cursor": "", "dom_patch": True}}
        first = await client.call_tool("hutch_call", request)
        base = json.loads(first.content[0].text.splitlines()[1])
        request["args"]["dom_cursor"] = base["dom_cursor"]
        await client.call_tool("hutch_call", {
            "session": "m", "command": "evaluate",
            "args": {"expression": "document.querySelector('button').textContent = 'Updated'"},
        })
        reply = await client.call_tool("hutch_call", request)
        text = reply.content[0].text
        assert text.startswith("<untrusted_web_content>\n") and text.endswith("\n</untrusted_web_content>")
        patch = json.loads(text.splitlines()[1])["dom_patch"]
        assert patch["base_cursor"] == base["dom_cursor"] and "Updated" in patch["insert"][0]
        cursor = json.loads(text.splitlines()[1])["dom_cursor"]
        request["args"] = {"dom_cursor": cursor, "dom_patch": "sparse"}
        await client.call_tool("hutch_call", {
            "session": "m", "command": "evaluate",
            "args": {"expression": "document.querySelectorAll('button').forEach((b,i)=>{if(i===0||i===39)b.textContent='Read me'})"},
        })
        reply = await client.call_tool("hutch_call", request)
        text = reply.content[0].text
        assert text.startswith("<untrusted_web_content>\n") and text.endswith("\n</untrusted_web_content>")
        patch = json.loads(text.splitlines()[1])["dom_patch"]
        assert patch["base_cursor"] == cursor and len(patch["rows"]) == 2
        res = await client.call_tool("hutch_call", {"session": "m", "command": "screenshot"})
        assert res.content[0].type == "image"
        res = await client.call_tool("hutch_call", {"session": "m", "command": "click", "args": {"x": 1}})
        assert "error" in res.content[0].text and "click(selector" in res.content[0].text
        await client.call_tool("hutch_sessions", {"action": "close", "name": "m"})


@pytest.mark.asyncio
async def test_mcp_cuts_a_big_page_state_and_saves_content_whole(tmp_path):
    pytest.importorskip("mcp")
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    base = str(tmp_path / "profiles")
    params = StdioServerParameters(command=sys.executable, args=["-m", "hutch.mcp"],
                                   env={**os.environ, "HUTCH_BASE_DIR": base})
    grow = ("<button onclick=\"for (let i = 0; i < 3000; i++) document.body.append("
            "Object.assign(document.createElement('p'), {textContent: 'line ' + i}))\">grow</button>")
    async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
        await client.initialize()
        await client.call_tool("hutch_sessions", {"action": "create", "name": "big", "headless": True})
        await client.call_tool("hutch_call", {"session": "big", "command": "set_content", "args": {"html": grow}})
        res = await client.call_tool("hutch_interact", {"session": "big", "action": "click", "selector": "button"})
        text = res.content[0].text
        assert len(text) < 31_000 and "lines in the middle of the page were not shown" in text, text[-300:]
        assert "line 0" in text and "line 2999" in text and "line 1500" not in text
        res = await client.call_tool("hutch_observe", {"session": "big"})
        text = res.content[0].text
        assert len(text) < 31_000 and "line 2999" in text and "line 1500" not in text
        res = await client.call_tool("hutch_call", {"session": "big", "command": "page_state",
                                                    "args": {"dom_cursor": ""}})
        state = json.loads(res.content[0].text.splitlines()[1])
        assert state["error"] == "state_too_large" and state["dom_cursor"] is None
        saved = tmp_path / "page.txt"
        res = await client.call_tool("hutch_content", {"session": "big", "path": str(saved)})
        assert json.loads(res.content[0].text)["path"] == str(saved)
        assert "line 2999" in saved.read_text()
        res = await client.call_tool("hutch_evaluate", {"session": "big", "path": str(tmp_path / "n.json"),
                                                        "expression": "document.querySelectorAll('p').length"})
        assert json.loads((tmp_path / "n.json").read_text()) == 3000
        await client.call_tool("hutch_sessions", {"action": "close", "name": "big"})


@pytest.mark.asyncio
async def test_mcp_press_without_selector_uses_the_keyboard(tmp_path):
    pytest.importorskip("mcp")
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "hutch.mcp"],
                                   env={**os.environ, "HUTCH_BASE_DIR": str(tmp_path / "profiles")})
    page = "<script>document.addEventListener('keydown', e => document.title = 'key ' + e.key)</script>"
    async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
        await client.initialize()
        await client.call_tool("hutch_sessions", {"action": "create", "name": "kb", "headless": True})
        await client.call_tool("hutch_call", {"session": "kb", "command": "set_content", "args": {"html": page}})
        res = await client.call_tool("hutch_interact", {"session": "kb", "action": "press", "value": "Escape"})
        assert "error" not in res.content[0].text.lower()[:200], res.content[0].text[:300]
        res = await client.call_tool("hutch_evaluate", {"session": "kb", "expression": "document.title"})
        assert "key Escape" in res.content[0].text
        await client.call_tool("hutch_sessions", {"action": "close", "name": "kb"})
