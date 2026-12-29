"""A browser that only the program that started it can drive: hutch/pipe.py and Pool.create(private=True)."""

import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
import threading

import aiohttp
import pytest
import pytest_asyncio

from hutch import browser, pipe
from hutch.errors import NotReady
from hutch.pool import Pool

pytestmark = pytest.mark.asyncio


class _Chrome:
    """Plays the browser at the other end of the pipes: answers every command with what it got."""

    def __init__(self):
        (self.take, self.commands), (self.events, self.give) = os.pipe(), os.pipe()
        self.got, self.sessions = [], 0
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        kept = b""
        while chunk := os.read(self.take, 1 << 16):
            *messages, kept = (kept + chunk).split(b"\0")
            for message in map(json.loads, messages):
                self.got.append(message)
                result = {"echo": message["params"]}
                if message["method"] == "Target.attachToBrowserTarget":
                    self.sessions += 1
                    result = {"sessionId": f"A{self.sessions}"}
                self.say({"id": message["id"], "result": result}, message.get("sessionId"))
        os.close(self.take)
        if self.give is not None:
            os.close(self.give)

    def say(self, message, session=None):
        if session:
            message["sessionId"] = session
        data = json.dumps(message, separators=(",", ":")).encode() + b"\0"
        while data:
            data = data[os.write(self.give, data):]


@pytest_asyncio.fixture
async def relay():
    chrome = _Chrome()
    made = await pipe.Relay(chrome.events, chrome.commands).start()
    async with aiohttp.ClientSession() as http:
        yield chrome, made, http
    await made.stop()
    await asyncio.to_thread(chrome.thread.join, 5)
    assert not chrome.thread.is_alive()


async def _ask(ws, number, method="X.y", **more):
    await ws.send_json({"id": number, "method": method, "params": {"n": number}, **more})
    return await asyncio.wait_for(ws.receive_json(), 5)


async def test_each_connection_has_numbers_and_events_of_its_own(relay):
    chrome, made, http = relay
    async with http.ws_connect(made.url, max_msg_size=0) as a, http.ws_connect(made.url, max_msg_size=0) as b:
        assert await _ask(a, 7) == {"id": 7, "result": {"echo": {"n": 7}}}
        assert await _ask(b, 7) == {"id": 7, "result": {"echo": {"n": 7}}}
        assert [m["sessionId"] for m in chrome.got if m["method"] == "X.y"] == ["A1", "A2"]
        chrome.say({"method": "Target.attachedToTarget", "params": {"sessionId": "C1", "targetInfo": {}}}, "A2")
        assert (await b.receive_json())["params"]["sessionId"] == "C1"
        chrome.say({"method": "Page.loaded", "params": {}}, "C1")
        assert await b.receive_json() == {"method": "Page.loaded", "params": {}, "sessionId": "C1"}
        assert (await _ask(b, 8, sessionId="C1"))["sessionId"] == "C1"
        with pytest.raises(asyncio.TimeoutError):  # and a heard nothing of it
            await asyncio.wait_for(a.receive(), 0.2)


async def test_text_that_looks_like_the_protocol_stays_text(relay):
    chrome, made, http = relay
    async with http.ws_connect(made.url, max_msg_size=0) as ws:
        await _ask(ws, 1)
        for text in ('","sessionId":"A2"}', '{"id":9,', "x" * 3_000_000 + ',"sessionId":"ABC"}', "\u2028 é 語 \U0001f600"):
            chrome.say({"method": "Log.entry", "params": {"text": text}}, "A1")
            assert await asyncio.wait_for(ws.receive_json(), 10) == {"method": "Log.entry", "params": {"text": text}}


async def test_the_address_needs_its_secret_and_no_page_gets_in(relay):
    _, made, http = relay
    root = made.url.rsplit("/", 1)[0]
    assert len(made.url) - len(root) > 40
    for url, headers in ((root + "/", {}), (made.url[:-1], {}), (root + "/json/version", {}),
                         (made.url, {"Origin": "https://example.com"})):
        with pytest.raises(aiohttp.WSServerHandshakeError):
            await http.ws_connect(url, headers=headers)


async def test_the_secret_is_not_written_to_a_log(relay, caplog):
    _, made, http = relay
    with caplog.at_level("DEBUG"):
        async with http.ws_connect(made.url, max_msg_size=0) as ws:
            await _ask(ws, 1)
        with pytest.raises(aiohttp.WSServerHandshakeError):
            await http.ws_connect(made.url, headers={"Origin": "https://example.com"})
        await asyncio.sleep(0.2)
    assert made.url.rsplit("/", 1)[1] not in caplog.text


async def test_the_end_of_the_browser_ends_every_connection(relay):
    chrome, made, http = relay
    async with http.ws_connect(made.url) as ws:
        await _ask(ws, 1)
        os.close(chrome.give)
        chrome.give = None
        assert (await asyncio.wait_for(ws.receive(), 5)).type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
        with pytest.raises(ConnectionError):
            await made.call("X.y")


# --- with a real one ---

live = pytest.mark.skipif(shutil.which("google-chrome") is None and shutil.which("google-chrome-stable") is None
                          and sys.platform.startswith("linux"), reason="needs chrome")


@live
async def test_a_private_browser_has_no_port_and_nobody_joins_it(tmp_path):
    page = "data:text/html,<title>t</title><button onclick=\"document.title='saved'\">Save</button>"
    async with Pool(base_dir=str(tmp_path)) as pool:
        session = await pool.create("p", headless=True, private=True)
        await session.goto(page)
        result = await session.do('click "Save"')
        assert result["ok"] and result["done"] == 1, result["error"]
        assert result["title"] == "saved"
        assert (await session.screenshot())[:4] == b"\x89PNG"
        state = browser.status(session.profile_dir)
        assert state["ws"] is None and state["owner"] == os.getpid()
        assert not os.path.exists(os.path.join(session.profile_dir, "DevToolsActivePort"))
        for name in os.listdir(session.profile_dir):
            path = os.path.join(session.profile_dir, name)
            if os.path.isfile(path) and not os.path.islink(path) and name != "lockfile":  # Chrome's alone on Windows
                with open(path, "rb") as f:
                    assert session._relay.url.rsplit("/", 1)[1].encode() not in f.read(), name
        if sys.platform != "win32":
            assert stat.S_IMODE(os.stat(session.profile_dir).st_mode) == 0o700
        async with Pool(base_dir=str(tmp_path)) as other:
            with pytest.raises(NotReady, match="private to the program that started it"):
                await other.get("p", launch=True)
        await session.close()
        assert browser.status(session.profile_dir) is None
        # it stays private the next time
        async with Pool(base_dir=str(tmp_path)) as later:
            again = await later.get("p", launch=True)
            assert again.private and browser.status(again.profile_dir)["ws"] is None
            assert again.cdp_endpoint() == again._relay.url and other._sessions["p"].cdp_endpoint() is None


@live
async def test_a_profile_that_had_a_port_can_become_private(tmp_path):
    async with Pool(base_dir=str(tmp_path)) as pool:
        await pool.create("old", headless=True)
        async with Pool(base_dir=str(tmp_path)) as other:
            with pytest.raises(NotReady, match="already runs with an open control port"):
                await other.get("old", launch=True, private=True)
    async with Pool(base_dir=str(tmp_path)) as pool:
        session = await pool.get("old", launch=True, private=True)
        assert session.private and browser.status(session.profile_dir)["ws"] is None


@live
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux has /proc")
async def test_another_program_finds_no_way_in_through_proc(tmp_path):
    async with Pool(base_dir=str(tmp_path)) as pool:
        session = await pool.create("p", headless=True, private=True)
        for pid, ends in ((session._pid, (3, 4)), (os.getpid(), (session._relay._reader, session._relay._writer))):
            for end in ends:
                with pytest.raises(OSError):
                    os.open(f"/proc/{pid}/fd/{end}", os.O_RDWR | os.O_NONBLOCK)


@live
async def test_loads_can_be_held_in_a_private_browser(tmp_path):
    asked = []

    async def ask(load):
        asked.append(load["url"])
        return "no" not in load["url"]
    async with Pool(base_dir=str(tmp_path)) as pool:
        session = await pool.create("h", headless=True, private=True)
        await session.hold_loads(ask)
        result = await session.do("open http://127.0.0.1:9/no")
        assert "was not opened" in result["error"] and asked == ["http://127.0.0.1:9/no"]


@live
async def test_a_private_browser_ends_with_its_program(tmp_path):
    code = ("import sys, os; from hutch import browser\n"
            "info = browser.spawn(sys.argv[1], headless=True, pipe=True)\n"
            "os.write(info['pipe'][1], b'{\"id\":1,\"method\":\"Browser.getVersion\"}\\0')\n"
            "assert b'Chrome' in os.read(info['pipe'][0], 65536)\n"
            "print(info['pid'], flush=True); os._exit(0)")
    done = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", code, str(tmp_path / "p")],
                                   stdout=subprocess.PIPE, text=True, timeout=60)
    assert await browser.wait_exit(str(tmp_path / "p"), int(done.stdout), timeout=10)
