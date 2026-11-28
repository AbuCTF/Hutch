"""clear_challenge on loopback pages: another vendor's widget is reported, never cleared or called clear.

Run with ``HUTCH_LOCAL_LIVE=1 pytest -q tests/test_challenge_live.py``. Loopback only; no vendor script loads.
"""

import http.server
import os
import tempfile
import threading

import pytest

from hutch import Pool

pytestmark = pytest.mark.skipif(os.environ.get("HUTCH_LOCAL_LIVE") != "1", reason="set HUTCH_LOCAL_LIVE=1")

_PAGES = {
    "/hcaptcha": b'<html><body><form><div class="h-captcha" data-sitekey="10000000-ffff-ffff-ffff-000000000001" '
                 b'style="width:303px;height:78px;border:1px solid #ccc"></div><button>Sign up</button></form>'
                 b'</body></html>',
    "/hold": b'<html><head><title>Access to this page has been denied</title></head><body>'
             b'<div id="px-captcha" style="width:250px;height:60px">Press &amp; Hold</div></body></html>',
    "/plain": b"<html><body><form><input name=email><button>Sign up</button></form></body></html>",
}


@pytest.mark.asyncio
async def test_other_vendors_are_unsupported_and_a_plain_page_is_clear():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = _PAGES.get(self.path, b"")
            self.send_response(200 if body else 404)
            self.send_header("content-type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.2", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    pool = Pool(base_dir=tempfile.mkdtemp(prefix="hutch-test-challenge-"), max_sessions=1)
    await pool.start()
    try:
        session = await pool.create("vendors", headless=True)
        await session.new_page()
        base = f"http://127.0.0.2:{server.server_port}"
        seen = {}
        for path in _PAGES:
            await session.goto(base + path)
            seen[path] = await session.clear_challenge(timeout=20)
        assert (seen["/hcaptcha"]["status"], seen["/hcaptcha"]["kind"]) == ("unsupported", "hcaptcha"), seen
        assert (seen["/hold"]["status"], seen["/hold"]["kind"]) == ("unsupported", "human"), seen
        assert seen["/plain"]["status"] == "clear" and "vendors" not in seen["/plain"], seen
        assert all(r["clicks"] == 0 for r in seen.values())
    finally:
        await pool.stop()
        server.shutdown()
