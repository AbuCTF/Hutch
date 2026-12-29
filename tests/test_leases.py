import asyncio
import json
import os

import pytest
import pytest_asyncio

from hutch import browser
from hutch.pool import Pool


@pytest_asyncio.fixture
async def base(tmp_path):
    yield str(tmp_path / "profiles")
    for name in os.listdir(tmp_path / "profiles") if (tmp_path / "profiles").exists() else []:
        await browser.stop(str(tmp_path / "profiles" / name))


_PAGE = "data:text/html,<title>{}</title><input id=q>"


@pytest.mark.asyncio
async def test_two_agents_never_drive_the_same_tab(base):
    async with Pool(base_dir=base) as one:
        a = await one.create("shared", headless=True)
        await a.goto(_PAGE.format("a"))
        mine = a._active_page()
        leases = os.listdir(os.path.join(a.profile_dir, "hutch_leases"))
        assert len(leases) == 1
        async with Pool(base_dir=base) as two:
            b = await two.get("shared", launch=True)
            await b.goto(_PAGE.format("b"))
            assert await mine.title() == "a"
            assert await b.evaluate("document.title") == "b"
            tabs = await b.pages()
            held = {t["title"]: t["held"] for t in tabs}
            assert held["b"] == "me" and held["a"].startswith("agent shared (pid")
            other = next(t["index"] for t in tabs if t["title"] == "a")
            with pytest.raises(RuntimeError, match="held by agent"):
                await b.switch_page(other)

            assert a.release_tab()["released"]
            await b.switch_page(other)
            assert await b.evaluate("document.title") == "a"
        assert len(os.listdir(os.path.join(a.profile_dir, "hutch_leases"))) == 0


@pytest.fixture
def windows(monkeypatch):
    """Browsers that Hutch takes for ones with a window, on machines without a screen too."""
    spawn, status = browser.spawn, browser.status
    monkeypatch.setattr(browser, "spawn", lambda d, **kw: {**spawn(d, **{**kw, "headless": True}), "headless": False})
    monkeypatch.setattr(browser, "status", lambda d: (st := status(d)) and {**st, "headless": False})


@pytest.mark.asyncio
async def test_agents_in_one_window_keep_to_their_own_tab(base, windows):
    async with Pool(base_dir=base) as one:
        a = await one.create("shared")
        await a.goto(_PAGE.format("a"))
        two = Pool(base_dir=base)
        await two.start()
        b = await two.get("shared", launch=True)
        assert a._owned and not b._owned and not a.headless and not b.headless
        await b.goto(_PAGE.format("b"))
        assert await a.evaluate("document.title") == "a" and await b.evaluate("document.title") == "b"
        # a tab somebody opens by hand in that window is not where the agent goes on
        await browser.cdp_call(a._ws, "Target.createTarget", {"url": _PAGE.format("person")})
        await asyncio.sleep(0.5)
        assert await a.evaluate("document.title") == "a"
        await a.close_other_tabs()
        assert await b.evaluate("document.title") == "b"
        with pytest.raises(RuntimeError, match="held by agent"):
            await a.switch_page(next(t["index"] for t in await a.pages() if t["title"] == "b"))
        await two.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("window", [True, False])
async def test_a_tab_another_agent_is_just_opening_is_left_to_it(base, monkeypatch, request, window, named):
    """The agent that started the browser acts between the first moment of another agent's tab and its lease."""
    if window:
        request.getfixturevalue("windows")
    async with Pool(base_dir=base) as one:
        a = await one.create("shared", headless=not window)
        start = a._active_page()
        two = Pool(base_dir=base)
        await two.start()
        b = await two.get("shared", launch=True)
        ready, release = asyncio.Event(), asyncio.Event()
        remember = a._remember_target

        async def later(page, stream):
            if not named:  # the first agent does not know yet which tab this is
                ready.set()
                await release.wait()
            await remember(page, stream)
            ready.set()
        monkeypatch.setattr(a, "_remember_target", later)
        make, took = b._context.new_page, []

        async def opened():
            page = await make()
            try:
                await asyncio.wait_for(ready.wait(), 5)
                assert len(a._pages) == 2
                assert (a._pages[1] in a._target_ids) == named
                took.append(a._active_page())
            finally:
                release.set()
            return page
        monkeypatch.setattr(b._context, "new_page", opened)
        await b.goto(_PAGE.format("b"))
        assert took == [start]
        await a.goto(_PAGE.format("a"))
        assert await b.evaluate("document.title") == "b" and await a.evaluate("document.title") == "a"
        assert len(await a.pages()) == 2 and len(os.listdir(os.path.join(a.profile_dir, "hutch_leases"))) == 2
        assert not os.listdir(os.path.join(a.profile_dir, "hutch_opening"))
        await two.stop()


@pytest.mark.asyncio
async def test_what_another_agents_tab_opens_is_left_to_that_agent(base):
    async with Pool(base_dir=base) as one:
        a = await one.create("shared", headless=True)
        await a.goto(_PAGE.format("a"))
        mine = a._active_page()
        async with Pool(base_dir=base) as two:
            b = await two.get("shared", launch=True)
            await b.goto(_PAGE.format("b") + "<button onclick='window.open().document.title = `opened`'>Open</button>")
            await b._active_page().click("button")  # the page does it, the agent has not looked yet
            for _ in range(300):
                if len(a._pages) == 3 and a._pages[2] in a._target_ids and b._focus is not b._pages[1]:
                    break
                await asyncio.sleep(0.01)
            assert a._active_page() is mine and await a.evaluate("document.title") == "a"
            assert await b.evaluate("document.title") == "opened"
            assert {t["title"]: t["held"][:5] for t in await a.pages()} == {"a": "me", "b": "agent", "opened": "agent"}


@pytest.mark.asyncio
async def test_a_question_in_a_window_is_the_agents_until_a_person_takes_over(base, windows):
    async with Pool(base_dir=base) as pool:
        s = await pool.create("asks")
        await s.goto("data:text/html,<title>-</title><button onclick='document.title=confirm(`sure`)'>Delete</button>"
                     "<input type=file aria-label=Photo>")
        result = await asyncio.wait_for(s.do('click "Delete"'), 10)
        assert result["done"] == 1 and await s.evaluate("document.title") == "false", result
        await s.do('click "Photo"')
        assert s.events.since(0, {"filechooser"})

        page, seen = s._active_page(), s.events.last
        hand = await page.context.new_cdp_session(page)
        await hand.send("Page.enable")
        s.pause("a person takes over")
        await page.evaluate("setTimeout(() => document.querySelector('button').click())")
        assert (await s.events.wait(seen, {"dialog"}, timeout=5))[0]["handled"] == "human"
        await hand.send("Page.handleJavaScriptDialog", {"accept": True})
        assert await page.title() == "true"
        await page.locator("input").click()
        await asyncio.sleep(0.5)
        assert not s.events.since(seen, {"filechooser"})
        s.resume()
        await s.do('click "Photo"')
        assert len(s.events.since(seen, {"filechooser"})) == 1


@pytest.mark.asyncio
async def test_dead_owner_lease_is_ignored(base):
    async with Pool(base_dir=base) as pool:
        s = await pool.create("stale", headless=True)
        await s.goto(_PAGE.format("x"))
        page = s._active_page()
        tid = s._target_ids[page]
        s._release(tid)
        with open(s._lease_file(tid), "w") as f:
            json.dump({"owner": "gone", "pid": 2 ** 22 + 12345, "session": "old"}, f)
        assert s._active_page() is page and s._holder(tid) == "me"


class _Polls:
    """Loopback pages that keep polling, like a busy app: /<name> polls /api/poll?from=<name>."""

    def __init__(self):
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                name = self.path.strip("/")
                body = (b'{"ok":true}' if self.path.startswith("/api") else
                        f"<title>{name}</title><script>setInterval(() => fetch('/api/poll?from={name}'), 200)"
                        "</script>".encode())
                self.send_response(200)
                self.send_header("content-type", "text/html")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        try:
            self.server = http.server.ThreadingHTTPServer(("127.0.0.2", 0), Handler)
        except OSError:  # a Mac has no 127.0.0.2 until somebody adds it
            self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://{}:{}".format(*self.server.server_address[:2])


async def _person_browser(base, monkeypatch, app, tabs):
    """A browser someone else started and is using (tabs of their own), seen by Hutch as headed."""
    async with Pool(base_dir=base) as pool:
        profile = (await pool.create("shared", headless=True)).profile_dir
    info = browser.spawn(profile, headless=True, tie_to_parent=False)
    for name in tabs:
        await browser.cdp_call(info["ws"], "Target.createTarget", {"url": f"{app.base}/{name}"})
    real = browser.status
    monkeypatch.setattr(browser, "status", lambda d: (st := real(d)) and {**st, "headless": False})
    return info


async def _page_urls(info):
    targets = (await browser.cdp_call(info["ws"], "Target.getTargets"))["targetInfos"]
    return sorted(t["url"].rsplit("/", 1)[-1] for t in targets if t["type"] == "page")


@pytest.mark.asyncio
async def test_runs_on_a_shared_browser_reuse_the_agent_tab_and_watch_only_it(base, monkeypatch):
    app = _Polls()
    info = await _person_browser(base, monkeypatch, app, ["mail", "docs"])
    try:
        async with Pool(base_dir=base) as pool:
            s = await pool.get("shared", launch=True)
            assert not s._owned and not s.headless
            await s.goto(f"{app.base}/work")
            await asyncio.sleep(1.5)
            polled = {e.url.rsplit("=", 1)[1] for e in s.context.network.all() if "/api/poll" in e.url}
            assert polled == {"work"}, polled
        assert await _page_urls(info) == ["about:blank", "docs", "mail", "work"]

        async with Pool(base_dir=base) as pool:
            s = await pool.get("shared", launch=True)
            await s.goto(f"{app.base}/again")
            assert await _page_urls(info) == ["about:blank", "again", "docs", "mail"]
            async with Pool(base_dir=base) as other:
                busy = await other.get("shared", launch=True)
                await busy.goto(f"{app.base}/second")
                assert await _page_urls(info) == ["about:blank", "again", "docs", "mail", "second"]
            await s.close_page()
            assert await _page_urls(info) == ["about:blank", "docs", "mail", "second"]
            assert await s.close_page() is None
    finally:
        app.server.shutdown()


@pytest.mark.asyncio
async def test_tabs_close_shuts_the_listed_tabs_only(base, monkeypatch, capsys):
    import argparse

    from hutch import cli

    app = _Polls()
    info = await _person_browser(base, monkeypatch, app, ["mail", "docs", "spare"])
    try:
        listed = await _page_urls(info)
        args = argparse.Namespace(name="shared", base_dir=base, close=None)
        await cli.cmd_tabs(args)
        header, *lines = capsys.readouterr().out.splitlines()
        assert header.split() == ["TAB", "TITLE", "ADDRESS"]
        order = [line.split()[-1].rsplit("/", 1)[-1] for line in lines]
        assert sorted(order) == listed
        args.close = [order.index("spare"), order.index("mail")]
        await cli.cmd_tabs(args)
        for _ in range(50):  # chrome answers closeTarget before the tab is gone
            if len(await _page_urls(info)) == 2:
                break
            await asyncio.sleep(0.05)
        assert await _page_urls(info) == ["about:blank", "docs"]
        args.close = [9]
        with pytest.raises(cli.Fail, match="no tab 9"):
            await cli.cmd_tabs(args)
    finally:
        app.server.shutdown()


@pytest.mark.asyncio
async def test_hutch_call_tab_drives_the_tab_an_agent_holds(base, monkeypatch, capsys):
    import argparse

    from hutch import cli

    app = _Polls()
    info = await _person_browser(base, monkeypatch, app, ["mail"])

    async def call(cmd, *values, tab=None):
        async with Pool(base_dir=base) as pool:
            await cli.cmd_call(pool, argparse.Namespace(name="shared", base_dir=base, cmd=cmd, args=list(values),
                                                        tab=tab))
        return capsys.readouterr().out

    try:
        async with Pool(base_dir=base) as pool:
            agent = await pool.get("shared", launch=True)
            await agent.goto(f"{app.base}/work")
            capsys.readouterr()
            await cli.cmd_tabs(argparse.Namespace(name="shared", base_dir=base, close=None))
            header, *listing = capsys.readouterr().out.splitlines()
            assert "USED BY" in header
            assert [line for line in listing if "agent, process " in line] == [
                line for line in listing if "/work" in line]
            await call("goto", f"{app.base}/moved", tab="agent")
            assert await _page_urls(info) == ["about:blank", "mail", "moved"]
            mail = next(i for i, line in enumerate(listing) if "/mail" in line)
            assert "mail" in await call("evaluate", "document.title", tab=str(mail))
        with pytest.raises(cli.Fail, match="no agent holds a tab"):
            await call("evaluate", "1", tab="agent")
    finally:
        app.server.shutdown()


@pytest.mark.asyncio
async def test_networkidle_on_a_page_that_never_goes_quiet_returns_with_a_note(base):
    import time

    app = _Polls()
    try:
        async with Pool(base_dir=base) as pool:
            s = await pool.create("busy", headless=True)
            started = time.monotonic()
            state = await s.goto(f"{app.base}/busy", wait_until="networkidle", timeout=4000)
            assert time.monotonic() - started < 12 and "still busy" in state["note"], state
            assert "note" not in await s.reload()
    finally:
        app.server.shutdown()
