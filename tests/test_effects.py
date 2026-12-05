import http.server
import os
import threading

import pytest
import pytest_asyncio

from hutch import browser
from hutch.pool import Pool


_PAGE = b"""<title>effects</title>
<button id=lazy>Load more</button>
<button id=busy>Stay busy</button>
<button id=cookie>Change cookie</button>
<button id=storage>Change storage</button>
<button id=windows>Open windows</button>
<script>
document.cookie = 'session=one; path=/';
localStorage.setItem('changed-key', 'one');
localStorage.setItem('removed-key', 'gone');
lazy.onclick = async () => {
  const data = await fetch('/data.json').then(response => response.json());
  const script = document.createElement('script');
  script.src = '/chunk.js';
  document.head.append(script);
  setTimeout(() => {
    const button = document.createElement('button');
    button.textContent = data.label;
    document.body.append(button);
  }, 150);
};
busy.onclick = () => setInterval(() => {
  document.body.dataset.tick = String(Date.now());
}, 50);
cookie.onclick = () => { document.cookie = 'session=two; path=/'; };
storage.onclick = () => {
  localStorage.setItem('changed-key', 'two');
  localStorage.setItem('added-key', 'new');
  localStorage.removeItem('removed-key');
  sessionStorage.setItem('session-key', 'new');
};
windows.onclick = () => {
  alert('opened');
  window.open('/popup', '_blank');
};
</script>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        bodies = {
            "/": ("text/html", _PAGE),
            "/data.json": ("application/json", b'{"label":"Lazy action"}'),
            "/chunk.js": ("application/javascript", b"window.chunkLoaded = true;"),
            "/popup": ("text/html", b"<title>popup</title><h1>Popup</h1>"),
        }
        content_type, body = bodies.get(self.path, ("text/plain", b"not found"))
        self.send_response(200 if self.path in bodies else 404)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def effects_site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest_asyncio.fixture
async def effects_session(tmp_path, effects_site):
    base = str(tmp_path / "profiles")
    async with Pool(base_dir=base) as pool:
        session = await pool.create("effects", headless=True)
        await session.goto(effects_site)
        yield session
    if os.path.isdir(base):
        for name in os.listdir(base):
            await browser.stop(os.path.join(base, name))


@pytest.mark.asyncio
async def test_click_reports_lazy_network_script_and_dom(effects_session):
    result = await effects_session.click("#lazy")
    effects = result["effects"]

    assert any(item["url"].endswith("/data.json") for item in effects["network"]["requests"])
    assert any(item["url"].endswith("/chunk.js") for item in effects["network"]["new_scripts"])
    assert "Lazy action" in effects["dom"]["diff"]
    assert effects["settle"]["dom_quiet"] is True
    assert effects["settle"]["timed_out"] is False


@pytest.mark.asyncio
async def test_settle_timeout_has_reason(effects_session):
    result = await effects_session.click("#busy")
    settle = result["effects"]["settle"]

    assert settle["timed_out"] is True
    assert settle["dom_quiet"] is False
    assert "dom_quiet_timeout" in settle["reason"]


@pytest.mark.asyncio
async def test_cookie_value_change_reports_name_only(effects_session):
    result = await effects_session.click("#cookie")

    cookies = result["effects"]["cookies"]
    assert cookies["added"] == []
    assert cookies["removed"] == []
    assert cookies["changed"] == ["session"]
    assert cookies["changed_truncated"] is False


@pytest.mark.asyncio
async def test_full_effects_report_storage_keys_only(effects_session):
    effects_session.effects = "full"
    result = await effects_session.click("#storage")

    storage = result["effects"]["storage"]
    assert storage["local"]["added"] == ["added-key"]
    assert storage["local"]["removed"] == ["removed-key"]
    assert storage["local"]["changed"] == ["changed-key"]
    assert storage["session"]["added"] == ["session-key"]
    assert storage["session"]["removed"] == []
    assert storage["session"]["changed"] == []


@pytest.mark.asyncio
async def test_dialog_and_popup_are_action_effects(effects_session):
    result = await effects_session.click("#windows")
    effects = result["effects"]

    assert any(event["type"] == "dialog" for event in effects["events"])
    assert any(event["type"] == "popup" for event in effects["events"])
    assert any(tab["url"].endswith("/popup") for tab in effects["tabs"]["opened"])


def test_effects_text_lists_only_what_happened():
    from hutch.mcp import _effects_text

    effects = {
        "settle": {"waited_ms": 540, "reason": None},
        "page": {"before": {"url": "http://a/"}, "after": {"url": "http://a/"}},
        "network": {
            "requests": [
                {"method": "GET", "url": "http://a/data.json", "status": 200, "resource_type": "fetch"},
                {"method": "GET", "url": "http://a/chunk.js", "status": 200, "resource_type": "script"},
                {"method": "GET", "url": "http://a/p.png", "status": 200, "resource_type": "image"},
            ],
            "requests_truncated": True,
            "failed": [],
            "new_scripts": [{"url": "http://a/chunk.js", "status": 200, "size": 10}],
        },
        "console": [], "errors": [], "events": [],
        "tabs": {"opened": [], "closed": []},
        "cookies": {"added": [], "removed": [], "changed": ["session"]},
        "storage": None,
        "challenge": None,
    }
    text = _effects_text(effects)
    assert text.splitlines() == [
        "effects: settled in 540 ms",
        "request: GET http://a/data.json 200 fetch",
        "other requests: 1 image",
        "new script: http://a/chunk.js 200",
        "cookies changed: session",
        "more not shown: network.requests",
    ]
