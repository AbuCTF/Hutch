"""Every DevTools panel against a real headless Chrome and a loopback app.

Run with ``HUTCH_LOCAL_LIVE=1 pytest -q tests/test_devtools_live.py``. Loopback only (127.0.0.2).
"""

import asyncio
import json
import os
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from hutch import driver as _driver
from hutch.pool import Pool

pytestmark = pytest.mark.skipif(
    os.environ.get("HUTCH_LOCAL_LIVE") != "1" or not _driver.available("patchright"),
    reason="set HUTCH_LOCAL_LIVE=1 with Patchright installed",
)

PAGE = """<!doctype html><title>devtools</title>
<div id="box" style="display:block;opacity:0.5;color:rgb(1, 2, 3)">box text</div>
<script>
localStorage.setItem("k", "v");
indexedDB.open("hutchdb", 3);
const ws = new WebSocket("ws://" + location.host + "/ws");
ws.onopen = () => ws.send("hello");
</script>
<script src="/app.js"></script>"""


async def _page(_request):
    return web.Response(text=PAGE, content_type="text/html", headers={"Set-Cookie": "sid=topsecret; Path=/; HttpOnly"})


async def _script(_request):
    return web.Response(text="window.appLoaded = true;", content_type="text/javascript")


async def _ws(request):
    sock = web.WebSocketResponse()
    await sock.prepare(request)
    async for msg in sock:
        if msg.type == aiohttp.WSMsgType.TEXT:
            await sock.send_str(msg.data)
    return sock


@pytest.mark.asyncio
async def test_every_panel_reads_a_real_page(tmp_path):
    app = web.Application()
    app.router.add_get("/", _page)
    app.router.add_get("/app.js", _script)
    app.router.add_get("/ws", _ws)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.2", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    origin = f"http://127.0.0.2:{port}"
    pool = Pool(base_dir=str(tmp_path / "profiles"), max_sessions=1)
    await pool.start()
    try:
        s = await pool.create("dev", headless=True)
        await s.new_page()
        await s.goto(origin + "/")
        await asyncio.sleep(2)

        top = next(e for e in s.context.network.all() if e.url == origin + "/")
        assert top.server == f"127.0.0.2:{port}" and top.phases is not None
        assert top.set_cookies == [{"name": "sid", "attributes": ["Path=/", "HttpOnly"]}]
        assert "topsecret" not in json.dumps(top.set_cookies)

        box = await s.devtools("elements", selector="#box")
        assert box["tag"] == "div" and box["attributes"]["id"] == "box" and box["text"] == "box text"
        assert box["style"]["opacity"] == "0.5" and box["style"]["color"] == "rgb(1, 2, 3)" and box["box"]["width"] > 0

        listing = await s.devtools("sources")
        assert [x["url"] for x in listing["external"]] == [origin + "/app.js"] and listing["inline"]["count"] == 1
        script = await s.devtools("sources", url=origin + "/app.js")
        assert script["text"] == "window.appLoaded = true;"

        store = await s.devtools("application")
        assert store["origin"] == origin and store["localStorage"] == {"k": "v"}
        assert {"name": "hutchdb", "version": 3} in store["indexedDB"]
        assert [c["name"] for c in store["cookies"]] == ["sid"]
        assert isinstance(store["cacheStorage"], list) and isinstance(store["serviceWorkers"], list)

        perf = await s.devtools("performance")
        assert perf["navigation"]["responseEnd"] >= 0 and perf["resources"]["script"]["count"] == 1

        sockets = (await s.devtools("websockets"))["sockets"]
        assert len(sockets) == 1 and sockets[0]["url"] == f"ws://127.0.0.2:{port}/ws"
        assert [(f["direction"], f["text"]) for f in sockets[0]["frames"]] == [("sent", "hello"), ("received", "hello")]

        written = await s.devtools("har", path=str(tmp_path / "capture.har"))
        har = json.loads(Path(written["path"]).read_text())
        urls = [e["request"]["url"] for e in har["log"]["entries"]]
        assert origin + "/" in urls and origin + "/app.js" in urls and written["entries"] == len(urls)
    finally:
        await pool.stop()
        await runner.cleanup()
