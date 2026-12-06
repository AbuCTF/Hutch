import http.server
import os
import threading

import pytest
import pytest_asyncio

from hutch import browser, challenge
from hutch.pool import Pool
from hutch.session import ChallengeBlocked, SessionState

_PAGE = b"""<title>shop</title>
<button id=plain>Plain</button>
<button id=wall>Wall</button>
<button id=unwall>Unwall</button>
<button id=hwall>hCaptcha</button>
<script>
window.touches = 0;
const box = (html) => {
  const div = document.createElement('div');
  div.innerHTML = html;
  const el = div.firstElementChild;
  ['pointerdown', 'mousedown', 'click'].forEach(t => el.addEventListener(t, () => window.touches++));
  document.body.append(el);
};
wall.onclick = () => box('<div id="px-captcha" style="width:300px;height:80px">Press and hold</div>');
unwall.onclick = () => document.getElementById('px-captcha')?.remove();
hwall.onclick = () => box('<div class="h-captcha" data-sitekey="10000000-ffff-ffff-ffff-000000000001" '
                          + 'style="width:300px;height:78px"></div>');
</script>"""

_MOMENT = b"""<title>Just a moment...</title><p>Checking your browser</p>
<script>setTimeout(() => { document.title = 'shop'; }, 2500);</script>"""
_TWICE = b"""<title>Just a moment...</title><p>Checking your browser</p>
<script>setTimeout(() => { document.title = 'shop'; }, 1000);
setTimeout(() => { document.title = 'Just a moment...'; }, 1600);
setTimeout(() => { document.title = 'shop'; }, 4000);</script>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = {"/": _PAGE, "/moment": _MOMENT, "/twice": _TWICE}.get(self.path)
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        self.wfile.write(body or b"")


@pytest.fixture(scope="module")
def site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest_asyncio.fixture
async def pool(tmp_path):
    base = str(tmp_path / "profiles")
    async with Pool(base_dir=base) as pool:
        yield pool
    if os.path.isdir(base):
        for name in os.listdir(base):
            await browser.stop(os.path.join(base, name))


def _challenge_events(session):
    return [(e["status"], e.get("kind")) for e in session.events.since(0, {"challenge"})
            if e["status"] in ("detected", "blocked")]


@pytest.mark.asyncio
async def test_off_runs_no_detection(pool, site, monkeypatch):
    session = await pool.create("off", headless=True)

    async def never(surf):
        raise AssertionError("detection ran with auto_clear off")

    monkeypatch.setattr(challenge, "blocking", never)
    await session.goto(site)
    result = await session.click("#wall")
    assert result["effects"]["challenge"] is None
    assert session.state == SessionState.ACTIVE


@pytest.mark.asyncio
async def test_auto_clear_sticks_to_the_profile(pool):
    from hutch.session import Session

    session = await pool.create("sticky", launch=False, auto_clear=True)
    assert Session.from_profile_dir(session.profile_dir).auto_clear is True


@pytest.mark.asyncio
async def test_a_passive_interstitial_is_waited_out(pool, site):
    session = await pool.create("moment", headless=True, auto_clear=True)
    result = await session.goto(site + "/moment")
    outcome = result["effects"]["challenge"]
    assert outcome["status"] in ("clear", "passed") and outcome["kind"] == "interstitial", outcome
    assert outcome["via"] == "passive"
    assert set(outcome) == {"status", "kind", "seconds", "via"}
    assert session.state == SessionState.ACTIVE
    assert result["title"] == "shop"
    assert _challenge_events(session) == [("detected", "interstitial")]
    assert outcome["seconds"] < 6, outcome


@pytest.mark.asyncio
async def test_a_wall_that_comes_back_is_waited_out_again(pool, site):
    session = await pool.create("twice", headless=True, auto_clear=True)
    result = await session.goto(site + "/twice")
    outcome = result["effects"]["challenge"]
    assert outcome["status"] in ("clear", "passed") and outcome["via"] == "passive", outcome
    assert result["title"] == "shop"
    assert 5.3 < outcome["seconds"] < 7.8, outcome


@pytest.mark.asyncio
async def test_forbids_bypass_still_waits_out_an_interstitial(pool, site):
    session = await pool.create("moment-forbid", headless=True, auto_clear=True, tags={"forbids_bypass": "true"})
    result = await session.goto(site + "/moment")
    outcome = result["effects"]["challenge"]
    assert outcome["status"] in ("clear", "passed") and outcome["via"] == "passive", outcome
    assert session.state == SessionState.ACTIVE


@pytest.mark.asyncio
async def test_an_unclearable_challenge_blocks_until_resumed(pool, site):
    session = await pool.create("wall", headless=True, auto_clear=True)
    await session.goto(site)
    result = await session.click("#wall")
    outcome = result["effects"]["challenge"]
    assert outcome == {"status": "blocked", "kind": "human", "seconds": outcome["seconds"], "via": None,
                       "cause": "unsupported"}
    assert session.state == SessionState.PAUSED and session.pause_reason == "challenge"
    assert _challenge_events(session) == [("detected", "human"), ("blocked", "human")]

    with pytest.raises(ChallengeBlocked, match="human challenge"):
        await session.click("#plain")
    with pytest.raises(ChallengeBlocked):
        await session.scroll()

    held = await session.await_human(timeout=0.3, poll=0.1, screenshot=False, stay_paused=True)
    assert held["outcome"] == "timeout" and session.state == SessionState.PAUSED
    with pytest.raises(ChallengeBlocked):
        await session.click("#plain")

    done = await session.await_human(until="challenge", timeout=5, poll=0.1, screenshot=False)
    assert done["outcome"] == "cleared" and session.state == SessionState.ACTIVE
    result = await session.click("#unwall")
    assert result["effects"]["challenge"] is None and session.state == SessionState.ACTIVE


@pytest.mark.asyncio
async def test_forbids_bypass_blocks_without_touching_the_widget(pool, site, monkeypatch):
    session = await pool.create("forbid", headless=True, auto_clear=True, tags={"forbids_bypass": "true"})

    async def no_clear(**kwargs):
        raise AssertionError("clear_challenge ran for a program that forbids bypass")

    monkeypatch.setattr(session, "clear_challenge", no_clear)
    await session.goto(site)
    result = await session.click("#hwall")
    outcome = result["effects"]["challenge"]
    assert outcome["status"] == "blocked" and outcome["cause"] == "hitl" and outcome["kind"] == "hcaptcha"
    assert await session.evaluate("window.touches") == 0
    assert session.state == SessionState.PAUSED
    session.resume()
    assert session.state == SessionState.ACTIVE


@pytest.mark.asyncio
async def test_the_interceptor_does_not_recurse(pool, site, monkeypatch):
    session = await pool.create("recurse", headless=True, auto_clear=True)
    calls = []

    async def clearing(**kwargs):
        calls.append(1)
        inner = await session.press("body", "Tab")
        assert inner["effects"]["challenge"] is None
        return {"status": "passed", "kind": "human", "seconds": 0.2, "clicks": 1, "token": "secret"}

    monkeypatch.setattr(session, "clear_challenge", clearing)
    await session.goto(site)
    result = await session.click("#wall")
    assert calls == [1]
    assert result["effects"]["challenge"] == {"status": "passed", "kind": "human", "seconds": 0.2,
                                              "via": "local"}
    assert session.state == SessionState.ACTIVE
