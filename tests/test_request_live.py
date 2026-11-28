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


class _App:
    def __init__(self):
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
                self._reply(200, b"<html><body>app</body></html>",
                            [("content-type", "text/html"), ("set-cookie", "sid=owner7f3a9c2e; Path=/")])

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0)).decode()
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
        assert (bounced["status"], bounced["location"]) == (302, "/landing"), bounced
        assert not any(s["path"] == "/landing" for s in app.seen)

        await session.request(app.base + "/api/items", method="POST", body="x", credentials="omit")
        assert app.seen[-1]["cookie"] is None, app.seen[-1]
    finally:
        await pool.stop()
        app.server.shutdown()
