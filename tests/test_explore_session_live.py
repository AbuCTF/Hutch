"""Session.explore against a loopback app: writes=none changes nothing, writes=own creates but never deletes.

Run with ``HUTCH_LOCAL_LIVE=1 pytest -q tests/test_explore_session_live.py``. Loopback only (127.0.0.2).
"""

import os
import tempfile

import pytest
from test_explore_local_live import App

from hutch import Pool

pytestmark = pytest.mark.skipif(os.environ.get("HUTCH_LOCAL_LIVE") != "1", reason="set HUTCH_LOCAL_LIVE=1")


async def run(writes):
    app = App()
    await app.start()
    pool = Pool(base_dir=tempfile.mkdtemp(prefix="hutch-test-explore-"), max_sessions=1)
    await pool.start()
    try:
        session = await pool.create("explore", headless=True)
        await session.new_page()
        await session.goto(f"http://127.0.0.2:{app.port}/")
        return app, await session.explore(actions=20, writes=writes)
    finally:
        await pool.stop()
        await app.stop()


@pytest.mark.asyncio
async def test_writes_none_maps_without_changing_anything():
    app, report = await run("none")
    assert app.writes == []
    posts = {e["path"]: e["ran"] for e in report["endpoints"] if e["method"] == "POST"}
    assert posts and not any(posts.values()), report["endpoints"]
    assert {h["outcome"] for h in report["held"]} == {"deny"}


@pytest.mark.asyncio
async def test_writes_own_creates_but_never_deletes():
    app, report = await run("own")
    assert any(path == "/projects" for path, _ in app.writes), app.writes
    assert not any(path.endswith("/delete") for path, _ in app.writes)
    ran = {e["path"]: e["ran"] for e in report["endpoints"] if e["method"] == "POST"}
    assert ran.get("/projects") is True and ran.get("/projects/{id}/delete") is False, ran


class _Edge:
    """An app on 127.0.0.2 whose same-origin /hub-go/ redirects to 127.0.0.3, linked in-tab and as a new tab."""

    def __init__(self):
        import http.server
        import threading

        self.outside_hits = []
        edge = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.server.server_address[0] == "127.0.0.3":
                    edge.outside_hits.append(self.path)
                elif self.path.startswith("/hub-go/"):
                    self.send_response(302)
                    self.send_header("location", f"http://127.0.0.3:{edge.outside.server_port}/login")
                    self.end_headers()
                    return
                body = (f'<html><body><h1>Owlbot</h1><a href="/hub-go/a">Be the first</a> '
                        f'<a target="_blank" href="/hub-go/b">Open hub</a> '
                        f'<a href="http://127.0.0.3:{edge.outside.server_port}/docs">Docs</a> '
                        f'<a href="/settings">Settings</a></body></html>').encode()
                self.send_response(200)
                self.send_header("content-type", "text/html")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.outside = http.server.ThreadingHTTPServer(("127.0.0.3", 0), Handler)
        self.app = http.server.ThreadingHTTPServer(("127.0.0.2", 0), Handler)
        for server in (self.outside, self.app):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    def close(self):
        for server in (self.outside, self.app):
            server.shutdown()


@pytest.mark.asyncio
async def test_the_tab_never_leaves_the_app_through_links_redirects_or_new_tabs():
    edge = _Edge()
    pool = Pool(base_dir=tempfile.mkdtemp(prefix="hutch-test-explore-"), max_sessions=1)
    await pool.start()
    try:
        session = await pool.create("explore-edge", headless=True)
        page = await session.new_page()
        start = f"http://127.0.0.2:{edge.app.server_port}/"
        await session.goto(start)
        tabs = len(page.context.pages)
        report = await session.explore(actions=12)
        assert edge.outside_hits == [], edge.outside_hits
        why = {b["why"] for b in report["external"]}
        assert {"redirect off the app", "new tab", "external link"} <= why, report["external"]
        assert page.url.startswith(start) and len(page.context.pages) == tabs
        assert not report["stop"].startswith("error"), report["stop"]
    finally:
        await pool.stop()
        edge.close()


@pytest.mark.asyncio
async def test_an_interrupted_run_keeps_its_partial_report_and_progress_events():
    import asyncio

    app = App()
    await app.start()
    pool = Pool(base_dir=tempfile.mkdtemp(prefix="hutch-test-explore-"), max_sessions=1)
    await pool.start()
    try:
        session = await pool.create("explore-cut", headless=True)
        await session.new_page()
        await session.goto(f"http://127.0.0.2:{app.port}/")
        task = asyncio.create_task(session.explore(actions=50))
        for _ in range(600):
            if session.last_explore and session.last_explore["actions"] >= 2:
                break
            await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session.last_explore["stop"] == "interrupted" and session.last_explore["actions"] >= 2
        assert len(session.events.since(0, {"explore"})) >= 2
    finally:
        await pool.stop()
        await app.stop()


_WIDGETS = b"""<html><body><div id="root"><h1>Board</h1>
<div class="card" onclick="fetch('/api/ping')">Ping card</div>
<span class="row" style="cursor:pointer" data-go="/api/pong">Pong row</span>
<button onclick="fetch('/api/button')">Real button</button>
<select onchange="fetch('/api/plan?v=' + this.value)"><option>free</option><option>pro</option></select></div>
<script>
document.getElementById('root').addEventListener('click', e => {
  const go = e.target.closest('[data-go]'); if (go) fetch(go.dataset.go);
});
const later = '/api/never-called';
</script><script src="/app.js"></script></body></html>"""
_MAP = b'{"version":3,"sources":["src/admin.ts"],"sourcesContent":["fetch(`/api/hidden-admin/${id}`)"],"mappings":""}'


@pytest.mark.asyncio
async def test_divs_with_listeners_and_delegated_pointer_rows_are_explored_and_routes_list_the_rest():
    import http.server
    import threading

    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            kind, body = {"/app.js": ("text/javascript", b"window.ready = 1;\n//# sourceMappingURL=app.js.map"),
                          "/app.js.map": ("application/json", _MAP)}.get(self.path, ("text/html", _WIDGETS))
            if self.path.startswith("/api/"):
                kind, body = "application/json", b"{}"
            self.send_response(200)
            self.send_header("content-type", kind)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.2", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    pool = Pool(base_dir=tempfile.mkdtemp(prefix="hutch-test-explore-"), max_sessions=1)
    await pool.start()
    try:
        session = await pool.create("explore-widgets", headless=True)
        await session.new_page()
        await session.goto(f"http://127.0.0.2:{server.server_port}/")
        report = await session.explore(actions=10)
        paths = {e["path"] for e in report["endpoints"] if e["method"] == "GET"}
        assert {"/api/ping", "/api/pong", "/api/button", "/api/plan?v"} <= paths, (paths, hits)
        assert "/api/plan?v=pro" in hits, hits
        assert "/api/never-called" in report["unrequested_routes"], report
        routes = await session.devtools("routes")
        assert {"path": "/api/never-called", "requested": False} in [
            {k: r[k] for k in ("path", "requested")} for r in routes["routes"]], routes
        assert "/app.js.map" not in hits and "original_files" not in routes
        routes = await session.devtools("routes", maps=True)
        assert "/app.js.map" in hits and routes["original_files"] == ["src/admin.ts"], routes
        assert {"path": "/api/hidden-admin/{}", "requested": False} in [
            {k: r[k] for k in ("path", "requested")} for r in routes["routes"]], routes
    finally:
        await pool.stop()
        server.shutdown()
