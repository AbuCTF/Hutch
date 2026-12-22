"""Page loads that wait for a caller's yes, on a real Chrome."""

import asyncio
import http.server
import json
import os
import threading
import time

import pytest
import pytest_asyncio

from hutch import hold
from hutch.pool import Pool

_HOME = """<title>Home</title><h1>Home</h1><a href="/two">Two</a> <a href="/hop">Hop</a>
<a target=_blank rel=opener href="/pop">Popup</a> <a target=_blank rel=noopener href="/pop">Stranger</a>
<button onclick="window.open('/pop')">Open</button> <a href="/file" download>File</a>
<form method=post action="/post"><input aria-label=Word name=q><button>Send</button></form>
<select aria-label=Place onchange="location='/two'"><option>Here<option>There</select><iframe src="/frame"></iframe>"""
_WORKER = """self.addEventListener('install', e => skipWaiting()); self.addEventListener('activate', e => clients.claim());
self.addEventListener('fetch', e => { if (e.request.mode === 'navigate')
  e.respondWith(new Response('<title>Worker</title>made here', {headers: {'content-type': 'text/html'}})) });"""
_PAGES = {
    "/": _HOME, "/two": "<title>Two</title><h1>Second</h1>", "/pop": "<title>Pop</title>popup", "/end": "<title>End</title>",
    "/post": "<title>Posted</title><h1>Sent</h1>", "/frame": "<p>inside</p>", "/file": "x", "/worker.js": _WORKER,
    "/late": "<title>Late</title><script>setTimeout(() => location = '/two', 150)</script><h1>Soon</h1>",
    "/work": """<title>no</title><a href="/two">Two</a> <a target=_blank href="/pop">Popup</a><script>
        navigator.serviceWorker.register('/worker.js').then(() => navigator.serviceWorker.ready).then(() => {
          navigator.serviceWorker.oncontrollerchange = () => document.title = 'ready';
          if (navigator.serviceWorker.controller) document.title = 'ready' })</script>""",
    "/ahead": """<title>Ahead</title><a href="/two">Two</a> <a href="/end">End</a> <a id=o>Other</a> <a id=p>Another</a>
        <script>const other = location.origin.replace('127.0.0.1', 'localhost'); o.href = other + '/pop'; p.href = other + '/post';
        const now = urls => [{urls, eagerness: 'immediate'}], rules = document.createElement('script');
        rules.type = 'speculationrules';
        rules.textContent = JSON.stringify({prerender: now(['/two', p.href]), prefetch: now(['/end', o.href])});
        document.head.append(rules)</script>""",
}


@pytest.fixture(scope="module")
def site():
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def answer(self):
            if self.path != "/favicon.ico":  # the browser asks for it when it likes, not when a step does
                seen.append(f"{self.command} {self.path}")
            hop = {"/hop": "/hop2", "/hop2": "/end"}.get(self.path)
            body = _PAGES.get(self.path.split("?")[0], "").encode()
            self.send_response(302 if hop else 200 if body else 404)
            self.send_header("content-type", "text/javascript" if self.path.endswith(".js") else "text/html")
            if hop:
                self.send_header("location", hop)
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = answer

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.seen, server.url = seen, f"http://127.0.0.1:{server.server_port}"
    yield server
    server.shutdown()


class Asked(list):
    """Answers with ``say``, a value or a function of the load, after ``wait`` seconds."""
    say, wait = True, 0

    async def __call__(self, load):
        self.append(load)
        await asyncio.sleep(self.wait)
        return self.say(load) if callable(self.say) else self.say


@pytest_asyncio.fixture
async def held(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as pool:
        session = await pool.create("held", headless=True)
        asked = Asked()
        await session.hold_loads(asked)
        await session.goto(site.url + "/")
        assert [(a["url"], a["top"]) for a in asked] == [(site.url + "/", True)]
        asked.clear()
        site.seen.clear()
        yield session, asked


def _tabs(session):
    return [p.url for p in session._context.pages]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,path,method", [
    ("Two", "/two", "GET"), ("Popup", "/pop", "GET"), ("Stranger", "/pop", "GET"), ("Open", "/pop", "GET"),
    ("File", "/file", "GET"), ("Send", "/post", "POST")])
async def test_a_refused_load_never_leaves_and_the_page_stays(held, site, name, path, method):
    session, asked = held
    asked.say = "that site is not on the list"
    done = await session.do(f'click "{name}"')
    assert [(a["url"], a["method"], a["top"]) for a in asked] == [(site.url + path, method, True)]
    assert (path == "/pop") == asked[0]["new"] == bool(asked[0]["opener"])
    assert asked[0]["tab"] == (None if path == "/pop" else 0)
    assert not done["ok"] and "that site is not on the list" in done["error"] and path in done["error"]
    assert not site.seen
    await asyncio.sleep(0.3)
    assert _tabs(session) == [site.url + "/"] and "Home" in (await session.view())["text"]


@pytest.mark.asyncio
async def test_each_hop_is_asked_about(held, site):
    session, asked = held
    asked.say = lambda load: not load["url"].endswith("/end")
    done = await session.do('click "Hop"')
    assert not done["ok"]
    assert [a["url"].removeprefix(site.url) for a in asked] == ["/hop", "/hop2", "/end"]
    assert [a["redirected_from"] for a in asked] == [None, site.url + "/hop", site.url + "/hop2"]
    assert site.seen == ["GET /hop", "GET /hop2"] and done["url"] == site.url + "/"


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", [
    'click "Two" => "Second"', 'select "Place" "There"\nwait "Second"', 'type "Word" "x" enter => "Sent"',
    "open /two", 'click "Popup" => "popup"'])
async def test_a_slow_yes_counts_for_no_limit(held, site, monkeypatch, steps):
    session, asked = held
    asked.wait = 7
    session.nav_timeout = 3000
    monkeypatch.setattr("hutch.steps.RUN_MAX", 5)
    done = await session.do(steps.replace(" /", f" {site.url}/"))
    assert done["ok"], done
    assert len(asked) == len(site.seen) - sum("favicon" in s or "frame" in s for s in site.seen) == 1


@pytest.mark.asyncio
async def test_goto_waits_and_says_why_it_was_refused(held, site):
    session, asked = held
    asked.say, asked.wait = "ask me tomorrow", 4
    with pytest.raises(hold.LoadRefused, match="ask me tomorrow"):
        await session.goto(site.url + "/two", timeout=2000)
    assert not site.seen and (await session.view())["title"] == "Home"


@pytest.mark.asyncio
@pytest.mark.parametrize("say", [None, False, 1, "", lambda load: 1 / 0])
async def test_only_true_loads(held, site, say):
    session, asked = held
    asked.say = say
    done = await session.do('click "Two"')
    assert asked and not done["ok"] and not site.seen


@pytest.mark.asyncio
async def test_what_the_person_and_the_page_start_is_asked_too(held, site):
    session, asked = held
    page = session._active_page()
    asked.say = lambda load: load["url"].endswith("/late")
    await session.goto(site.url + "/late")
    await asyncio.sleep(0.6)
    assert [a["url"].removeprefix(site.url) for a in asked] == ["/late", "/two"] and page.url.endswith("/late")
    other = await session._context.new_page()  # a tab the agent is not in: its question holds up nobody
    asked.wait = 5
    going = asyncio.ensure_future(other.goto(site.url + "/late"))
    await asyncio.sleep(0.4)
    started = time.monotonic()
    assert (await session.do("look"))["ok"] and time.monotonic() - started < 3
    going.cancel()


@pytest.mark.asyncio
async def test_frames_only_when_wanted(held, site):
    session, asked = held
    await session.hold_loads(asked, frames=True)
    asked.say = lambda load: load["top"]
    await session.goto(site.url + "/?again")
    assert [(a["url"].removeprefix(site.url), a["top"], a["tab"]) for a in asked] == [("/?again", True, 0), ("/frame", False, 0)]
    assert not [s for s in site.seen if "frame" in s]


@pytest.mark.asyncio
async def test_a_service_worker_shows_nothing_unasked(held, site):
    session, asked = held
    await session.goto(site.url + "/work")
    await session._active_page().wait_for_timeout(1000)
    asked.clear()
    asked.say = False
    for link in ("Two", "Popup"):
        assert not (await session.do(f'click "{link}"'))["ok"]
    assert [a["url"].removeprefix(site.url) for a in asked] == ["/two", "/pop"]


@pytest.mark.asyncio
async def test_nothing_is_fetched_ahead_unasked(held, site):
    session, asked = held
    ahead = {"GET /two", "GET /end", "GET /pop", "GET /post"}
    for link in ("Two", "End", "Other", "Another"):
        asked.say = True
        await session.goto(site.url + "/ahead")
        await asyncio.sleep(0.7)
        asked.say = False
        assert not (await session.do(f'click "{link}"'))["ok"]
    assert len(asked) == 8 and not ahead & set(site.seen)
    asked.say = True
    await session.hold_loads(asked)  # another hold in place of the first: the setting is put back when both are gone
    await session.goto(site.url + "/ahead")
    await asyncio.sleep(0.7)
    assert not ahead & set(site.seen)
    await session.hold_loads(None)
    await session.goto(site.url + "/ahead?once more")
    await asyncio.sleep(0.7)
    assert ahead <= set(site.seen), "Chrome does fetch these ahead when nothing holds them"


class Waiting(Asked):
    """Never answers, and notes which questions were taken back."""
    async def __call__(self, load):
        self.append(load)
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            self.gone = [*getattr(self, "gone", []), load["url"]]
            raise


@pytest.mark.asyncio
async def test_the_settings_tab_of_a_hold_is_never_the_one_that_is_driven(held, site):
    session, asked = held
    for _ in range(3):
        await session.click("h1")  # a tab that opens right after a click is followed
        await session.hold_loads(asked)
        assert session._active_page().url == site.url + "/" and await session.evaluate("document.title") == "Home"


async def _until(true, seconds=3):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "it did not happen in time"
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_a_question_goes_away_with_its_load(held, site):
    session, _ = held
    asked = Waiting()
    await session.hold_loads(asked)
    page = session._active_page()
    cdp = await session._context.new_cdp_session(page)
    two, late, pop = (site.url + p for p in ("/two", "/late", "/pop"))
    await page.evaluate("() => { document.querySelector('a').click(); }")
    await _until(lambda: len(asked) == 1)
    asyncio.ensure_future(cdp.send("Page.navigate", {"url": late}))  # another one in its place
    await _until(lambda: getattr(asked, "gone", None) == [two] and len(asked) == 2)
    await cdp.send("Page.stopLoading")
    await _until(lambda: asked.gone == [two, late])
    going = asyncio.ensure_future(session.do('click "Popup"'))
    await _until(lambda: len(asked) == 3)
    await session._browser_cdp_send("Target.closeTarget", {"targetId": asked[2]["target"]})
    await _until(lambda: asked.gone == [two, late, pop])
    assert (await asyncio.wait_for(going, 10))["url"] == site.url + "/"
    assert not site.seen


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [0, 0.8])
@pytest.mark.parametrize("step", ["do", "goto", "click"])
async def test_a_cancelled_step_takes_its_load_with_it(held, site, step, wait):
    session, _ = held
    asked = Waiting()
    await session.hold_loads(asked)
    work = {"do": lambda: session.do('click "Two"'), "goto": lambda: session.goto(site.url + "/two"),
            "click": lambda: session.click("a")}[step]
    going = asyncio.ensure_future(work())
    if wait:
        await _until(lambda: asked)
    else:
        await asyncio.sleep(0.03)
    going.cancel()
    await asyncio.wait({going})
    await asyncio.sleep(0.5)
    assert going.cancelled() and not site.seen and len(getattr(asked, "gone", [])) == len(asked)
    await session.hold_loads(Asked())
    assert (await session.do('click "Two"'))["ok"] and site.seen == ["GET /two"]


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [False, True])
async def test_a_click_stopped_right_after_its_press_takes_its_load_with_it(held, site, monkeypatch, answered):
    session, _ = held
    asked = Waiting()
    await session.hold_loads(asked)
    press, pressed = session._click, asyncio.Event()

    async def slow(*args, **kwargs):
        await press(*args, **kwargs)
        if answered:
            await _until(lambda: asked)
        pressed.set()
        await asyncio.sleep(5)
    monkeypatch.setattr(session, "_click", slow)
    going = asyncio.ensure_future(session.click("a"))
    await pressed.wait()
    going.cancel()
    await asyncio.wait({going})
    await asyncio.sleep(0.5)
    assert going.cancelled() and not site.seen and len(getattr(asked, "gone", [])) == len(asked)
    monkeypatch.undo()
    await session.hold_loads(Asked())
    assert (await session.do('click "Two"'))["ok"] and site.seen == ["GET /two"]


@pytest.mark.asyncio
async def test_questions_do_not_wait_for_each_other(held, site):
    session, asked = held
    other = await session._context.new_page()
    asked.wait = 0
    slow = asyncio.Event()

    async def answer(load):
        asked.append(load)
        if load["url"].endswith("/late"):
            await slow.wait()
        return True
    await session.hold_loads(answer)
    going = asyncio.ensure_future(other.goto(site.url + "/late"))
    await _until(lambda: asked)
    assert (await asyncio.wait_for(session.do('click "Two"'), 5))["ok"]
    slow.set()
    await going


@pytest.mark.asyncio
async def test_none_takes_it_off(held, site):
    session, asked = held
    await session.hold_loads(None)
    assert (await session.do('click "Two"'))["ok"] and not asked


@pytest.mark.asyncio
async def test_a_lost_connection_ends_the_browser(held, site):
    session, asked = held
    asked.wait = 30
    asked.say = True
    going = asyncio.ensure_future(session.do('click "Two"'))
    await asyncio.sleep(1)
    assert asked
    pid = session._pid
    await session._load_hold._wire._ws.close()
    for _ in range(60):
        await asyncio.sleep(0.1)
        if not __import__("hutch.browser").browser._pid_alive(pid):
            break
    else:
        raise AssertionError("the browser goes on without its hold")
    assert session.events.since(0, {"hold_lost"})
    done = (await asyncio.gather(going, return_exceptions=True))[0]
    assert isinstance(done, Exception) or "connection" in done["error"]


@pytest.mark.asyncio
async def test_a_browser_started_with_a_hold_fetches_nothing_ahead_and_gets_its_setting_back(site, tmp_path):
    def setting(profile):
        with open(os.path.join(profile, "Default", "Preferences"), encoding="utf-8") as f:
            return json.load(f).get("net", {}).get("network_prediction_options")
    async with Pool(base_dir=str(tmp_path)) as pool:
        session = await pool.create("early", headless=True, launch=False)
        asked = []

        async def ask(load):
            asked.append(load["url"])
            return True
        await session.hold_loads(ask)
        await pool.get("early", launch=True)
        assert [p["url"] for p in await session.pages()] == ["about:blank"]
        assert setting(session.profile_dir) == 2
        site.seen.clear()
        await session.goto(site.url + "/ahead")
        await asyncio.sleep(1.5)
        assert asked == [site.url + "/ahead"] and not [s for s in site.seen if s.split()[1] in ("/two", "/end", "/pop", "/post")]
        await session.close()
        assert setting(session.profile_dir) != 2
