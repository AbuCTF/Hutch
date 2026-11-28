"""Values in masked fields never reach agent-visible output, whichever surface asks.

Run with ``HUTCH_LOCAL_LIVE=1 pytest -q tests/test_masked_fields_live.py``. Loopback only.
"""

import http.server
import json
import os
import tempfile
import threading
from pathlib import Path

import pytest

from hutch import Pool, commands

pytestmark = pytest.mark.skipif(os.environ.get("HUTCH_LOCAL_LIVE") != "1", reason="set HUTCH_LOCAL_LIVE=1")

KEY = "rdme_xn8f3k2l9q0w7e5r"
MASKED = "styled-hidden-7741"
NAMED = "tok_live_55aa66bb"
API_KEY = "rdme_" + "z" * 73
UNLABELLED = "ok_live_9f8e7d6c5b4a3f2e1d0c"
FOR_LABEL = "cs_77d1e0f4a9b2c3d8"
SHOWN = "whsec_4b1f9a2c7d3e8f60aa"
BESIDE = "k3y9q8w7e6r5t4y3u2i1"
PROJECT = "64f1a2b3c4d5e6f7a8b9c0d1"
CLIENT = "client-8842-public-id"
PAGE = f"""<html><body><h1>Settings</h1>
<label>API Key <input id=key type=password></label>
<label>Recovery <input id=css style="-webkit-text-security: disc" value="{MASKED}"></label>
<label>Signing token <input name=signing_token value="{NAMED}"></label>
<label>Project name <input id=name value="Visible Project"></label>
<section><p>API Key</p><div class=row><input readonly value="{UNLABELLED}"><button>Copy</button><button>Rotate</button></div></section>
<label for=cs>Client secret</label><span>shown once</span><input id=cs value="{FOR_LABEL}">
<dl><dt>Webhook signing key</dt><dd><code>{SHOWN}</code></dd></dl>
<div><input readonly value="{BESIDE}"><button aria-label="Regenerate">R</button></div>
<div><span>Project ID</span><div><input readonly value="{PROJECT}"><button>Copy</button></div></div>
<div><span>Client ID</span><code>{CLIENT}</code><button>Copy</button></div>
<script>document.getElementById('key').value = '{KEY}'; fetch('/api/data')</script>
</body></html>""".encode()


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body, ctype = (PAGE, "text/html") if self.path != "/api/data" else (
            json.dumps({"project": {"name": "Docs", "apiKey": API_KEY}}).encode(), "application/json")
        self.send_response(200)
        self.send_header("content-type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.mark.asyncio
async def test_masked_values_never_reach_output():
    server = http.server.ThreadingHTTPServer(("127.0.0.2", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    pool = Pool(base_dir=tempfile.mkdtemp(prefix="hutch-test-mask-"), max_sessions=1)
    await pool.start()
    try:
        session = await pool.create("mask", headless=True)
        await session.new_page()
        await session.goto(f"http://127.0.0.2:{server.server_port}/")
        outputs = {
            "inner_text": await commands.call(session, "inner_text", positional=["body"]),
            "aria": await session.aria_snapshot(),
            "interactive": await session.aria_snapshot(interactive=True),
            "page_state": await session.page_state(),
            "snapshot": await session.snapshot(),
            "content": await session.content(),
            "elements": await session.devtools("elements", selector="#key"),
            "evaluate": await session.evaluate("document.getElementById('key').value"),
            "call": await commands.call(session, "page_state"),
        }
        har = await session.devtools("har", path=os.path.join(tempfile.mkdtemp(prefix="hutch-test-har-"), "a.har"))
        outputs["har"] = Path(har["path"]).read_text()
        assert "/api/data" in outputs["har"]
        for surface, value in outputs.items():
            text = json.dumps(value, default=str)
            for secret in (KEY, MASKED, NAMED, API_KEY, UNLABELLED, FOR_LABEL, SHOWN, BESIDE):
                assert secret not in text, f"{surface} leaked {secret[:6]}"
        for shown in ("Visible Project", PROJECT, CLIENT):
            assert shown in outputs["aria"], shown
    finally:
        await pool.stop()
        server.shutdown()
