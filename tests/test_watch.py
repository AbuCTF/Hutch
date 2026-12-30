"""Session.watch: what a viewer sees of the tab, and what their mouse and keyboard do in it."""

import asyncio
import http.server
import io
import threading
import time

import pytest
import pytest_asyncio

from hutch import watch
from hutch.pool import Pool

_PAGES = {
    "/": """<title>Home</title><body style="margin:0;font:16px sans-serif"><div id=box style="width:60px;height:60px;background:red"></div>
        <input id=name style="position:absolute;left:100px;top:0;width:200px;height:30px">
        <a href=/two style="position:absolute;left:100px;top:50px">Two</a>
        <button style="position:absolute;left:100px;top:100px" onclick="window.open('/popup')">Open</button>
        <select id=pick style="position:absolute;left:100px;top:150px;width:120px;height:30px" onchange="document.title='picked ' + pick.value">
            <option>One<option disabled>Two<optgroup label=More><option>Three</optgroup></select>
        <div style="height:3000px"></div>
        <script>const seen = []; for (const t of ['mousedown', 'mouseup', 'dblclick', 'contextmenu', 'keydown', 'keyup', 'wheel', 'compositionupdate'])
            addEventListener(t, e => seen.push([t, e.clientX ?? e.key ?? e.data, e.clientY ?? e.code, e.detail, e.shiftKey, e.location, e.repeat, e.isTrusted]), true);
        const run = (n, done = () => {}) => { let i = 0; const next = () => { box.style.marginLeft = i++ * 5 + 'px'; if (i < n) requestAnimationFrame(next);
            else { box.style.background = 'rgb(0,255,0)'; done(); } }; next(); };</script>""",
    "/two": "<title>Second</title><h1>Second page</h1>",
    "/popup": "<title>Popup</title><h1>Popup</h1>",
    "/white": "<title>White</title>",
    "/white2": "<title>Other</title>",
}


@pytest.fixture(scope="module")
def site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = _PAGES.get(self.path)
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write((body or "").encode())

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


class Viewer:
    def __init__(self):
        self.pictures, self.told, self.slow = [], [], 0

    async def frame(self, picture):
        self.pictures.append(picture)
        await asyncio.sleep(self.slow)

    async def page(self, info):
        self.told.append(info)

    def colour(self, x, y):
        image = pytest.importorskip("PIL.Image")
        shown = self.pictures[-1]
        return image.open(io.BytesIO(shown["jpeg"])).convert("RGB").getpixel((x * shown["scale"], y * shown["scale"]))


async def until(true, seconds=5):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "it did not happen in time"
        await asyncio.sleep(0.02)


@pytest_asyncio.fixture
async def shown(site, tmp_path):
    async with Pool(base_dir=str(tmp_path)) as pool:
        session = await pool.create("w", headless=True)
        await session.goto(site + "/")
        viewer = Viewer()
        view = await session.watch(viewer.frame, viewer.page, width=1000, height=600)
        await until(lambda: viewer.pictures and viewer.pictures[-1]["width"] == 1000 and viewer.told)
        yield session, view, viewer


def _in_page(session, js):
    return session._active_page().evaluate(js, isolated_context=False)


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_a_fine_screen_gets_a_sharp_picture_and_clicks_stay_where_they_belong(shown):
    session, view, viewer = shown
    await view.resize(900, 500, 2)
    await until(lambda: viewer.pictures[-1]["scale"] == 2)
    picture = viewer.pictures[-1]
    assert (picture["width"], picture["height"], picture["title"], picture["tab"]) == (900, 500, "Home", 0)
    assert await _in_page(session, "[innerWidth, innerHeight, devicePixelRatio]") == [900, 500, 2]
    await _in_page(session, "run(60)")
    for _ in range(10):
        await session._active_page().mouse.click(400, 300)
        await view.send({"type": "down", "x": 400, "y": 300, "button": "left"})
        await view.send({"type": "up", "x": 400, "y": 300, "button": "left"})
    await asyncio.sleep(0.1)
    seen = await _in_page(session, "seen.filter(s => s[0] == 'mousedown').map(s => [s[1], s[2]])")
    assert seen == [[400, 300]] * 20
    assert (await session.screenshot())[16:24] == (900).to_bytes(4, "big") + (500).to_bytes(4, "big")  # what coordinates mean


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_a_picture_says_where_the_page_is_also_when_it_looks_the_same(shown, site):
    session, view, viewer = shown
    await session.goto(site + "/white")
    await until(lambda: viewer.pictures[-1]["url"] == site + "/white")
    await session.goto(site + "/white2")  # it looks the same, and is another page
    await until(lambda: (viewer.pictures[-1]["url"], viewer.pictures[-1]["title"]) == (site + "/white2", "Other"))
    assert viewer.pictures[-1]["jpeg"] == viewer.pictures[-2]["jpeg"]
    await _in_page(session, "document.title = 'Renamed'")
    await until(lambda: viewer.pictures[-1]["title"] == "Renamed")
    count = len(viewer.pictures)
    await asyncio.sleep(0.5)
    assert len(viewer.pictures) == count, "a page that rests and stays where it is sends nothing"


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_a_phone_has_no_scrollbars(shown):
    session, view, viewer = shown
    widths = "[innerWidth, document.documentElement.clientWidth]"
    with_bars = await _in_page(session, widths)
    await view.resize(400, 700, 2, bars=False)
    await until(lambda: viewer.pictures[-1]["width"] == 400)
    assert await _in_page(session, widths) == [400, 400]
    await session.new_page()  # the next tab it shows is a phone's too
    await session.goto("data:text/html,<title>Next</title><div style='height:3000px'>")
    await until(lambda: viewer.pictures[-1]["title"] == "Next")
    assert await _in_page(session, widths) == [400, 400]
    await view.resize(1000, 600, bars=True)
    await until(lambda: viewer.pictures[-1]["width"] == 1000)
    assert (await _in_page(session, widths))[1] == 1000 - (with_bars[0] - with_bars[1])


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_scrollbars_go_from_a_page_that_is_there_already(shown):
    """Chrome only leaves them out when it lays a page out, and nothing makes it do that when the size stays."""
    session, view, viewer = shown
    widths = "[innerWidth, document.documentElement.clientWidth]"
    await view.stop()
    assert (await _in_page(session, widths))[0] == 1000
    view = await session.watch(viewer.frame, bars=False)
    assert await _in_page(session, widths) == [1000, 1000]
    async with view._turn:  # as on a slow machine: the view turns to the new tab when its page has come
        await session.new_page()
        await session.goto("data:text/html,<title>Late</title><div style='height:3000px'>")
    await until(lambda: viewer.pictures[-1]["title"] == "Late")
    assert await _in_page(session, widths) == [1000, 1000]


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_a_page_gets_narrower_than_its_window_can(shown, monkeypatch):
    """On Windows and macOS a window stops at a least width. Here one stops at 500 everywhere."""
    session, view, viewer = shown
    size = "[innerWidth, document.documentElement.clientWidth, innerHeight, devicePixelRatio]"
    send = view._wire.send

    async def stops(method, params=None, *args, **more):
        if method == "Browser.setContentsSize":
            params = {**params, "width": max(500, params["width"])}
        return await send(method, params, *args, **more)
    monkeypatch.setattr(view._wire, "send", stops)
    await view.resize(400, 700, 2, bars=False)
    await until(lambda: (viewer.pictures[-1]["width"], viewer.pictures[-1]["height"], viewer.pictures[-1]["scale"]) == (400, 700, 2))
    assert await _in_page(session, size) == [400, 400, 700, 2]
    await _in_page(session, "seen.length = 0")
    await view.send({"type": "down", "x": 380, "y": 300, "button": "left"})
    await view.send({"type": "up", "x": 380, "y": 300, "button": "left"})
    await session._active_page().mouse.click(390, 310)
    assert await _in_page(session, "seen.filter(s => s[0] == 'mousedown').map(s => [s[1], s[2]])") == [[380, 300], [390, 310]]
    assert (await session.screenshot())[16:24] == (400).to_bytes(4, "big") + (700).to_bytes(4, "big")
    await session.new_page()
    await session.goto("data:text/html,<title>Next</title><div style='height:3000px'>")
    await until(lambda: viewer.pictures[-1]["title"] == "Next" and viewer.pictures[-1]["width"] == 400)
    assert await _in_page(session, size) == [400, 400, 700, 2]
    await view.resize(900, 600)
    await until(lambda: viewer.pictures[-1]["width"] == 900)
    assert await _in_page(session, size) == [900, 900, 600, 1]


@pytest.mark.asyncio
@pytest.mark.windowless
@pytest.mark.parametrize("slow", [0, 0.25])
async def test_the_last_picture_is_the_page_as_it_ended(shown, slow):
    session, view, viewer = shown
    viewer.slow = slow
    # Chrome can take longer than two seconds to schedule 40 animation frames.
    # Measure delivery from the final mutation and check the actual JPEG.
    await asyncio.wait_for(_in_page(session, "new Promise(done => run(40, done))"), 10)
    def delivered():
        red, green, _ = viewer.colour(195 + 30, 30)
        return green > 200 and red < 100

    await until(delivered, seconds=2)
    red, green, _ = viewer.colour(195 + 30, 30)
    assert green > 200 > 100 > red, len(viewer.pictures)
    count = len(viewer.pictures)
    await asyncio.sleep(0.5)
    assert len(viewer.pictures) == count  # a page that rests costs nothing


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_it_follows_the_session_and_tells_what_the_page_is(shown, site):
    session, view, viewer = shown
    assert {k: viewer.told[-1][k] for k in ("url", "title", "forward")} == {"url": site + "/", "title": "Home", "forward": False}
    await session.click("button")
    await until(lambda: viewer.pictures[-1]["title"] == "Popup")
    assert viewer.pictures[-1]["width"] == 1000
    await session._active_page().close()
    await until(lambda: viewer.told[-1]["title"] == "Home" and viewer.pictures[-1]["title"] == "Home")
    await _in_page(session, "document.title = 'Changed'")  # no picture comes with that
    await until(lambda: viewer.told[-1]["title"] == "Changed")
    await view.send({"type": "open", "url": site + "/two"})
    await until(lambda: viewer.told[-1]["title"] == "Second" and viewer.told[-1]["back"] and not viewer.told[-1]["loading"])
    assert any(t["loading"] for t in viewer.told)
    await view.send({"type": "back"})
    await until(lambda: viewer.told[-1]["url"] == site + "/" and viewer.told[-1]["forward"])
    await view.send({"type": "forward"})
    await until(lambda: viewer.told[-1]["title"] == "Second")
    await view.send({"type": "reload"})
    with pytest.raises(ValueError, match="http"):
        await view.send({"type": "open", "url": "file:///etc/passwd"})


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_the_persons_hands(shown):
    session, view, viewer = shown

    async def click(x, y, clicks=1, button="left", **more):
        await view.send({"type": "down", "x": x, "y": y, "button": button, "clicks": clicks, **more})
        await view.send({"type": "up", "x": x, "y": y, "button": button, "clicks": clicks, **more})

    looks = []
    for x, y in ((110, 60), (150, 15), (500, 300)):
        await view.send({"type": "move", "x": x, "y": y})
        await asyncio.sleep(0.1)
        looks.append(await view.send({"type": "move", "x": x, "y": y}))
    assert looks == ["pointer", "text", "default"]

    await click(150, 15)
    for key, code in (("H", "KeyH"), ("i", "KeyI"), ("@", "KeyQ")):
        await view.send({"type": "keydown", "key": key, "code": code, "modifiers": ["ctrl", "alt"] if key == "@" else []})
        await view.send({"type": "keyup", "key": key, "code": code})
    await view.send({"type": "text", "text": " ünd 你好"})
    await asyncio.sleep(0.1)
    assert await _in_page(session, "document.getElementById('name').value") == "Hi@ ünd 你好"
    await view.send({"type": "compose", "text": "に"})
    await view.send({"type": "text", "text": "日"})
    await view.send({"type": "keydown", "key": "Backspace", "code": "Backspace"})
    await view.send({"type": "keydown", "key": "ArrowLeft", "code": "ArrowLeft", "modifiers": ["shift"], "repeat": True})
    await asyncio.sleep(0.1)
    assert await _in_page(session, "[document.getElementById('name').value, String(getSelection())]") == ["Hi@ ünd 你好", "好"]

    await _in_page(session, "seen.length = 0")
    await click(500, 300)
    await click(500, 300, 2)
    await click(500, 300, 1, "right", modifiers=["shift"])
    await view.send({"type": "keydown", "key": "Shift", "code": "ShiftRight", "location": 2, "modifiers": ["shift"]})
    await view.send({"type": "wheel", "x": 500, "y": 300, "dy": 200})
    await until(lambda: viewer.pictures[-1]["scroll_y"] > 150)
    for _ in range(40):  # the page scrolls before its script hears of the wheel
        seen = await _in_page(session, "seen")
        kinds = [s[0] for s in seen]
        if "wheel" in kinds:
            break
        await asyncio.sleep(0.05)
    assert kinds.count("mousedown") == 3 and "dblclick" in kinds and "contextmenu" in kinds and "wheel" in kinds, seen
    assert all(s[-1] for s in seen) and seen[kinds.index("contextmenu")][4]
    assert ["keydown", "Shift", "ShiftRight", 0, True, 2, False, True] in seen


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_a_list_opens_at_the_viewer(shown):
    session, view, viewer = shown
    await view.send({"type": "down", "x": 150, "y": 165, "button": "left"})
    await view.send({"type": "up", "x": 150, "y": 165, "button": "left"})
    await until(lambda: viewer.told[-1].get("menu"))
    menu = viewer.told[-1]["menu"]
    assert (menu["x"], menu["y"], menu["width"], menu["height"], menu["selected"]) == (100, 150, 120, 30, 0)
    assert [(o["text"], o["disabled"], o["group"]) for o in menu["options"]] == [
        ("One", False, None), ("Two", True, None), ("Three", False, "More")]
    await view.send({"type": "choose", "index": 2})
    await until(lambda: viewer.told[-1]["menu"] is None and viewer.told[-1]["title"] == "picked Three")


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_it_goes_on_while_a_load_waits_and_a_person_is_asked_as_well(shown, site):
    session, view, viewer = shown
    asked, answer = [], asyncio.get_running_loop().create_future()

    async def decide(load):
        asked.append(load["url"])
        return await answer

    await session.hold_loads(decide)
    await until(lambda: viewer.told[-1]["title"] == "Home")
    await _in_page(session, "setTimeout(run, 500, 100)")
    await view.send({"type": "open", "url": site + "/two"})
    await until(lambda: asked)
    count = len(viewer.pictures)
    await until(lambda: len(viewer.pictures) > count + 3)
    started = time.monotonic()
    await view.send({"type": "move", "x": 500, "y": 300})
    assert time.monotonic() - started < 0.3 and view.alive
    answer.set_result(True)
    await until(lambda: viewer.told[-1]["title"] == "Second")
    assert asked == [site + "/two"]


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_nothing_is_captured_while_it_rests_or_after_it_ended(shown):
    session, view, viewer = shown
    await view.pause()
    count = len(viewer.pictures)
    await _in_page(session, "run(20)")
    await asyncio.sleep(0.5)
    assert len(viewer.pictures) == count
    await view.resume()
    await until(lambda: len(viewer.pictures) > count and viewer.colour(95 + 30, 30)[1] > 200)
    await view.stop()
    count = len(viewer.pictures)
    await _in_page(session, "run(5)")
    await asyncio.sleep(0.3)
    assert len(viewer.pictures) == count and not view.alive and not session._views
    assert await _in_page(session, "[innerWidth, innerHeight]") == [1000, 600]  # nothing moves under the agent
    again = await session.watch(viewer.frame)
    await session.close()
    assert not again.alive


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_what_it_refuses(shown):
    session, view, viewer = shown
    for bad in ({"width": 100}, {"width": 10, "height": 10}, {"width": 800, "height": 600, "scale": 9}):
        with pytest.raises(ValueError):
            await session.watch(viewer.frame, **bad)
    with pytest.raises(ValueError):
        await session.watch("print")
    with pytest.raises(ValueError):
        await view.send({"type": "dance"})


@pytest.mark.parametrize("event,number,text", [
    ({"key": "a", "code": "KeyA"}, 65, "a"), ({"key": "A", "code": "KeyA"}, 65, "A"), ({"key": "!", "code": "Digit1"}, 49, "!"),
    ({"key": "Enter", "code": "Enter"}, 13, "\r"), ({"key": "Tab", "code": "Tab"}, 9, None), ({"key": ";", "code": "Semicolon"}, 186, ";"),
    ({"key": "5", "code": "Numpad5", "location": 3}, 101, "5"), ({"key": "F5", "code": "F5"}, 116, None), ({"key": "ü", "code": ""}, 0, "ü")])
def test_keys(event, number, text):
    down = watch._key("keydown", event, 0)
    assert (down["windowsVirtualKeyCode"], down.get("text")) == (number, text)
    assert "text" not in watch._key("keydown", event, 2) and "text" not in watch._key("keyup", event, 0)
