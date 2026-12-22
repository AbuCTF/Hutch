import http.server
import os
import shutil
import threading

import pytest
import pytest_asyncio

from hutch.pool import Pool

_TEST_BASE = os.path.expanduser("~/.hutch/test-frameclick-profiles")

_PAGES = {
    # a decoy where the frame's own coordinates would land on the page around it
    "/": """<body style="margin:0"><button style="position:absolute;left:0;top:0;width:260px;height:130px"
        onclick="document.title='decoy'">Decoy</button>
        <iframe src="http://localhost:{port}/middle" style="position:absolute;left:300px;top:{top}px;width:500px;
        height:300px;border:7px solid;padding:5px"></iframe></body>""",
    "/middle": """<body style="margin:0"><iframe src="http://127.0.0.1:{port}/inner" style="position:absolute;
        left:40px;top:60px;width:300px;height:150px"></iframe></body>""",
    "/inner": """<body style="margin:0"><button style="position:absolute;left:20px;top:30px"
        onclick="this.textContent='pressed'">Pay</button></body>""",
    "/parts": """<main><button>In</button></main><button onclick="document.title='out'">Out</button>""",
    "/board": """<div id=card style="width:80px;height:30px;background:#def">Card</div>
        <div id=done style="position:absolute;left:300px;top:100px;width:200px;height:200px">Done</div>
        <script>let c, far = 0; card.onpointerdown = () => { c = card };
        onpointermove = () => { if (c) far++ };
        onpointerup = e => { if (c && far > 2 && document.elementsFromPoint(e.clientX, e.clientY).includes(done))
        document.title = 'dropped'; c = null }</script>""",
}


@pytest_asyncio.fixture
async def site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path, _, query = self.path.partition("?")
            data = _PAGES.get(path, "").replace("{port}", str(srv.server_port)).replace("{top}", query or "200")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(data.encode())
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/"
    srv.shutdown()


@pytest_asyncio.fixture
async def session():
    shutil.rmtree(_TEST_BASE, ignore_errors=True)
    pool = Pool(base_dir=_TEST_BASE)
    await pool.start()
    yield await pool.create("frames", headless=True)
    await pool.stop()
    shutil.rmtree(_TEST_BASE, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("top", [200, 3000])
async def test_click_lands_inside_nested_cross_origin_frames(session, site, top):
    await session.goto(f"{site}?{top}")
    snap = await session.aria_snapshot()
    line = next(line for line in snap.splitlines() if '"Pay"' in line)
    state = await session.click(line.split("[ref=")[1].split("]")[0])
    assert '"pressed"' in state["dom"]
    assert state["title"] != "decoy"


@pytest.mark.asyncio
async def test_a_click_waits_until_the_frame_sees_the_mouse(session, site, monkeypatch):
    """Right after a scroll Chrome can send the mouse to where the frame was, and the page around a frame of another
    site drops a click it gets that way: here 3 of 70 on a busy machine. The first move of this test goes nowhere."""
    await session.goto(f"{site}?3000")
    snap = await session.aria_snapshot()
    ref = next(line for line in snap.splitlines() if '"Pay"' in line).split("[ref=")[1].split("]")[0]
    mouse = session._active_page().mouse
    move, moves = mouse.move, []

    async def lost(x, y, **more):
        moves.append((x, y))
        if len(moves) > 1:
            await move(x, y, **more)
    monkeypatch.setattr(mouse, "move", lost)
    state = await session.click(ref)
    assert '"pressed"' in state["dom"] and len(moves) == 2


@pytest.mark.asyncio
async def test_drag_passes_through_the_way_there(session, site):
    await session.goto(site + "board")
    assert (await session.drag_and_drop("#card", "#done"))["title"] == "dropped"


@pytest.mark.asyncio
async def test_a_part_of_the_page_leaves_the_refs_outside_it_usable(session, site):
    await session.goto(site + "parts")
    snap = await session.aria_snapshot()
    ref = next(line for line in snap.splitlines() if '"Out"' in line).split("[ref=")[1].split("]")[0]
    assert "Out" not in await session.aria_snapshot(selector="main")
    assert (await session.click(ref))["title"] == "out"
