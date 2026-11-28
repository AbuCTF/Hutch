"""Session.request, the repeater, against a loopback app that records what it receives.

Run with ``HUTCH_LOCAL_LIVE=1 pytest -q tests/test_request_live.py``. Loopback only (127.0.0.2).
"""

import asyncio
import http.server
import json
import os
import tempfile
import threading

import pytest

from hutch import Pool

pytestmark = pytest.mark.skipif(os.environ.get("HUTCH_LOCAL_LIVE") != "1", reason="set HUTCH_LOCAL_LIVE=1")


class _Outside:
    """127.0.0.3, a host nothing may reach; it records every hit."""

    def __init__(self):
        self.hits = []
        outside = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outside.hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            do_POST = do_GET

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.3", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.3:{self.server.server_port}"


class _App:
    def __init__(self, outside=None):
        self.seen = []
        app = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _reply(self, status, body=b"", headers=()):
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                app.seen.append({"method": "GET", "path": self.path, "cookie": self.headers.get("cookie")})
                if self.path == "/go":
                    return self._reply(302, headers=[("location", "/landing")])
                if self.path == "/away":
                    return self._reply(302, headers=[("location", outside.base + "/stolen")])
                if self.path == "/maps":
                    return self._reply(200, b'<html><body><script src="/app.js"></script></body></html>',
                                       [("content-type", "text/html")])
                if self.path == "/app.js":
                    return self._reply(200, b"x = 1;\n//# sourceMappingURL=app.js.map",
                                       [("content-type", "text/javascript")])
                if self.path == "/app.js.map":
                    return self._reply(302, headers=[("location", outside.base + "/cdn/app.js.map")])
                if self.path == "/landing":
                    return self._reply(200, b"landed", [("content-type", "text/plain")])
                self._reply(200, b"<html><body>app</body></html>",
                            [("content-type", "text/html"), ("set-cookie", "sid=owner7f3a9c2e; Path=/")])

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0)).decode()
                if self.path == "/submit":
                    app.seen.append({"method": "POST", "path": self.path, "body": body})
                    return self._reply(303, headers=[("location", "/landing")])
                app.seen.append({"method": "POST", "path": self.path, "body": body, "cookie": self.headers.get("cookie"),
                                 "x-test": self.headers.get("x-test"), "type": self.headers.get("content-type")})
                self._reply(201, json.dumps({"created": body}).encode(), [("content-type", "application/json"),
                                                                           ("x-request-id", "r-1")])

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.2", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.2:{self.server.server_port}"


@pytest.mark.asyncio
async def test_repeater_resends_a_captured_request_with_edits_from_the_signed_in_tab():
    app = _App()
    pool = Pool(base_dir=tempfile.mkdtemp(prefix="hutch-test-request-"), max_sessions=1)
    await pool.start()
    try:
        session = await pool.create("repeater", headless=True)
        await session.new_page()
        await session.goto(app.base + "/")
        await session.evaluate("fetch('/api/items', {method: 'POST', headers: {'x-test': 'one', "
                               "'content-type': 'application/json'}, body: JSON.stringify({name: 'a'})})"
                               ".then(r => r.status)")
        for _ in range(50):
            posted = [e for e in session.context.network.all() if e.url.endswith("/api/items") and e.status]
            if posted:
                break
            await asyncio.sleep(0.1)
        seq = posted[-1].seq

        sent = await session.request(seq=seq, headers={"x-test": "two", "cookie": "sid=forged"}, body='{"name":"b"}')
        assert sent["status"] == 201 and sent["headers"]["x-request-id"] == "r-1", sent
        assert json.loads(sent["body"]) == {"created": '{"name":"b"}'}
        assert "cookie" in sent["dropped"] and sent["seq"] > seq
        last = app.seen[-1]
        assert (last["method"], last["body"], last["x-test"], last["type"]) == (
            "POST", '{"name":"b"}', "two", "application/json"), last
        assert last["cookie"] == "sid=owner7f3a9c2e", last

        bounced = await session.request(app.base + "/go", follow=False)
        assert (bounced["status"], bounced["location"]) == (302, app.base + "/landing"), bounced
        assert not any(s["path"] == "/landing" for s in app.seen)

        await session.request(app.base + "/api/items", method="POST", body="x", credentials="omit")
        assert app.seen[-1]["cookie"] is None, app.seen[-1]
    finally:
        await pool.stop()
        app.server.shutdown()


@pytest.mark.asyncio
async def test_redirects_are_followed_only_on_the_same_host_and_maps_never_leave_it():
    outside = _Outside()
    app = _App(outside)
    pool = Pool(base_dir=tempfile.mkdtemp(prefix="hutch-test-request-"), max_sessions=1)
    await pool.start()
    try:
        session = await pool.create("redirects", headless=True)
        await session.new_page()
        await session.goto(app.base + "/")

        hop = await session.request(app.base + "/go")
        assert (hop["status"], hop["body"], hop["url"]) == (200, "landed", app.base + "/landing"), hop
        assert hop["redirects"] == [{"status": 302, "from": app.base + "/go", "to": app.base + "/landing"}]

        away = await session.request(app.base + "/away")
        assert (away["status"], away["location"]) == (302, outside.base + "/stolen"), away
        assert "not followed" in away["note"] and "redirects" not in away

        posted = await session.request(app.base + "/submit", method="POST", body="a=1")
        assert posted["status"] == 200 and posted["redirects"][0]["status"] == 303, posted
        assert [s["method"] for s in app.seen if s["path"] == "/landing"][-1] == "GET"

        await session.goto(app.base + "/maps")
        named = await session.devtools("routes", maps=True)
        assert "redirects elsewhere" in named["map_errors"][app.base + "/app.js.map"], named
        assert outside.hits == [], outside.hits
    finally:
        await pool.stop()
        app.server.shutdown()
        outside.server.shutdown()
