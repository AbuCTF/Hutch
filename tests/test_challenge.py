import asyncio
import random

import pytest

from hutch import challenge


class Script:
    """Stands in for a browser: widgets(), tokens() and grid_open() answer from a script."""

    def __init__(self, monkeypatch, *, shown=None, tokens=None, grid=False):
        self.shown, self.tok, self.grid, self.clicks = shown or [], tokens or {"ready": "complete"}, grid, []
        monkeypatch.setattr(challenge, "widgets", self._widgets)
        monkeypatch.setattr(challenge, "tokens", self._tokens)
        monkeypatch.setattr(challenge, "grid_open", self._grid)
        monkeypatch.setattr(challenge, "_grid_box", self._grid_box)
        monkeypatch.setattr(challenge, "click_checkbox", self._click)

    async def _widgets(self, surf):
        return self.shown() if callable(self.shown) else self.shown

    async def _tokens(self, surf):
        return self.tok() if callable(self.tok) else self.tok

    async def _grid(self, surf):
        return self.grid

    async def _grid_box(self, surf):
        if self.grid:
            return {"id": "gridframe", "local": False}, {"x": 0, "y": 0, "width": 300, "height": 300}
        return None, None

    async def _click(self, surf, widget, pointer):
        self.clicks.append(widget["kind"])
        self.tok = {"turnstile": 700, "ready": "complete"}
        return (1, 1)


def box(x=10, y=10, w=24, h=24):
    return {"x": x, "y": y, "width": w, "height": h}


def widget(kind="turnstile", checkbox=True):
    return {"kind": kind, "frame": {}, "box": box(0, 0, 300, 65), "checkbox": box() if checkbox else None}


@pytest.mark.asyncio
async def test_no_challenge_is_clear(monkeypatch):
    Script(monkeypatch)
    out = await challenge.clear(challenge.Surface(), timeout=5, settle=0.1)
    assert out["status"] == "clear" and out["clicks"] == 0


@pytest.mark.asyncio
async def test_checkbox_is_clicked_once_and_passes(monkeypatch):
    s = Script(monkeypatch, shown=[widget()])
    out = await challenge.clear(challenge.Surface(), timeout=10, settle=0.1)
    assert out["status"] == "passed" and out["clicked"] is True and s.clicks == ["turnstile"]


@pytest.mark.asyncio
async def test_forbidden_site_is_never_clicked(monkeypatch):
    s = Script(monkeypatch, shown=[widget()])
    out = await challenge.clear(challenge.Surface(), timeout=5, forbids_bypass=True)
    assert out["status"] == "hitl" and out["reason"] == "forbids_bypass" and s.clicks == []


@pytest.mark.asyncio
async def test_grid_stops_without_guessing(monkeypatch):
    s = Script(monkeypatch, shown=[widget("recaptcha", checkbox=False)], grid=True)
    out = await challenge.clear(challenge.Surface(), timeout=5, settle=0.1)
    assert out["status"] == "grid-required" and s.clicks == []


@pytest.mark.asyncio
async def test_rote_takes_a_grid_first_only_when_switched_on(monkeypatch):
    from hutch import recaptcha

    s = Script(monkeypatch, shown=[widget("recaptcha", checkbox=False)], grid=True)
    calls = []

    async def rote(surf, pointer, solver, url):
        calls.append(url)
        s.grid = False
        return {"solved": True, "via": "recaptcha", "boards": 2, "local": 1, "fallbacks": 1}

    monkeypatch.setattr(recaptcha, "solve", rote)
    monkeypatch.delenv("HUTCH_RECAPTCHA_ROTE", raising=False)
    out = await challenge.clear(challenge.Surface(), timeout=5, settle=0.1)
    assert out["status"] == "grid-required" and not calls
    for off in ("0", "false", "no", ""):
        monkeypatch.setenv("HUTCH_RECAPTCHA_ROTE", off)
        out = await challenge.clear(challenge.Surface(), timeout=5, settle=0.1)
        assert out["status"] == "grid-required" and not calls
    s.grid = True
    monkeypatch.setenv("HUTCH_RECAPTCHA_ROTE", "1")
    out = await challenge.clear(challenge.Surface(), timeout=5, settle=0.1)
    assert out["status"] == "solved" and out["via"] == "recaptcha" and len(calls) == 1


@pytest.mark.asyncio
async def test_grid_falls_back_to_the_image_path_when_no_token(monkeypatch):
    Script(monkeypatch, shown=[widget("recaptcha", checkbox=False)], grid=True)
    calls = []

    async def no_token(surf, shown, solver, url):
        calls.append("token")
        return {"solved": False, "reason": "no token"}

    async def image_ok(surf, pointer, solver, box, url, still_open, **kw):
        calls.append("image")
        return {"solved": True, "via": "image", "clicks": 3}

    monkeypatch.setattr(challenge, "solve", no_token)
    monkeypatch.setattr(challenge, "solve_image", image_ok)
    out = await challenge.clear(challenge.Surface(), timeout=5, settle=0.1, solver=lambda t: {})
    assert out["status"] == "solved" and out["via"] == "image" and calls == ["token", "image"]


@pytest.mark.asyncio
async def test_grid_token_success_skips_the_image_path(monkeypatch):
    Script(monkeypatch, shown=[widget("recaptcha", checkbox=False)], grid=True)
    calls = []

    async def token_ok(surf, shown, solver, url):
        calls.append("token")
        return {"solved": True, "via": "solver", "sitekey": "K"}

    async def image(surf, *a, **k):
        calls.append("image")
        return {"solved": True}

    monkeypatch.setattr(challenge, "solve", token_ok)
    monkeypatch.setattr(challenge, "solve_image", image)
    out = await challenge.clear(challenge.Surface(), timeout=5, settle=0.1, solver=lambda t: {})
    assert out["status"] == "solved" and calls == ["token"]


@pytest.mark.asyncio
async def test_waits_while_the_widget_is_still_verifying(monkeypatch):
    seen = {"n": 0}

    def shown():
        seen["n"] += 1
        return [widget(checkbox=seen["n"] > 3)]

    s = Script(monkeypatch, shown=shown)
    out = await challenge.clear(challenge.Surface(), timeout=10, settle=0.1)
    assert out["status"] == "passed" and s.clicks == ["turnstile"] and seen["n"] > 3


@pytest.mark.asyncio
async def test_widget_that_never_shows_a_box_times_out(monkeypatch):
    s = Script(monkeypatch, shown=[widget(checkbox=False)])
    out = await challenge.clear(challenge.Surface(), timeout=2, settle=0.1)
    assert out["status"] == "timeout" and s.clicks == []


@pytest.mark.asyncio
async def test_token_already_present_needs_no_click(monkeypatch):
    s = Script(monkeypatch, shown=[widget(checkbox=False)], tokens={"turnstile": 709})
    out = await challenge.clear(challenge.Surface(), timeout=5)
    assert out["status"] == "passed" and out["clicked"] is False and s.clicks == []


def test_checkbox_finder_pierces_shadow_roots_and_reads_attributes():
    tree = {"nodeName": "#document", "children": [{"nodeName": "HTML", "children": [
        {"nodeName": "BODY", "children": [], "shadowRoots": [
            {"nodeName": "#document-fragment", "children": [
                {"nodeName": "LABEL", "children": [
                    {"nodeName": "INPUT", "nodeId": 9, "attributes": ["type", "checkbox"]}]}]}]}]}]}
    assert challenge._find(tree, challenge._is_checkbox)["nodeId"] == 9
    assert challenge._find({"nodeName": "DIV"}, challenge._is_checkbox) is None


def test_widget_urls():
    assert challenge.TURNSTILE.search("https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/turnstile/f/av0")
    assert challenge.RECAPTCHA.search("https://www.google.com/recaptcha/api2/anchor?ar=1&k=abc")
    assert challenge.RECAPTCHA_GRID.search("https://www.recaptcha.net/recaptcha/enterprise/bframe?hl=en")
    assert not challenge.TURNSTILE.search("https://example.com/turnstile/")


@pytest.mark.asyncio
async def test_pointer_arrives_over_a_path_then_presses(monkeypatch):
    events = []

    class Surf(challenge.Surface):
        async def send(self, method, params=None):
            events.append((method, (params or {}).get("type")))
            return {"result": {"value": [1280, 720]}}

    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda *_: real_sleep(0))
    pointer = challenge.Pointer(Surf(), random.Random(1))
    await pointer.click(400, 300)
    kinds = [t for m, t in events if m == "Input.dispatchMouseEvent"]
    assert kinds.count("mouseMoved") > 5 and kinds[-2:] == ["mousePressed", "mouseReleased"]


@pytest.mark.asyncio
@pytest.mark.parametrize("act", ["click", "drag"])
async def test_a_press_cut_off_mid_way_still_releases_the_button(monkeypatch, act):
    events = []

    class Surf(challenge.Surface):
        async def send(self, method, params=None):
            kind = (params or {}).get("type")
            events.append(kind)
            if kind == "mousePressed":
                await asyncio.Event().wait()
            return {"result": {"value": [1280, 720]}}

    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda *_: real_sleep(0))
    pointer = challenge.Pointer(Surf(), random.Random(1))
    task = asyncio.ensure_future(pointer.click(400, 300) if act == "click" else pointer.drag(400, 300, 500, 300))
    while "mousePressed" not in events:
        await real_sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events[-2:] == ["mousePressed", "mouseReleased"]


@pytest.mark.asyncio
async def test_session_routes_events_and_honours_the_forbids_bypass_tag(tmp_path, monkeypatch):
    from hutch.session import Session

    s = Session("c", str(tmp_path / "c"), tags={"forbids_bypass": "true"})
    monkeypatch.setattr(s, "_require_active", lambda: None)
    monkeypatch.setattr(s, "_active_page", lambda: object())
    seen = {}

    async def fake_clear(surf, *, timeout, forbids_bypass, on_event, solver=None):
        seen["forbids"] = forbids_bypass
        on_event("challenge", status="clicked", kind="turnstile")
        return {"status": "hitl" if forbids_bypass else "passed", "kind": "turnstile", "seconds": 1.0, "clicks": 0}

    monkeypatch.setattr(challenge, "clear", fake_clear)
    monkeypatch.setattr(challenge, "surface", lambda page, x=None: challenge.Surface())
    out = await s.clear_challenge(timeout=5)
    assert out["status"] == "hitl" and seen["forbids"] is True
    assert s.status()["challenge"] == "hitl"
    assert [e["status"] for e in s.events.since(0, {"challenge"})] == ["clicked"]
    assert (await s.clear_challenge(timeout=5, forbids_bypass=False))["status"] == "passed"


@pytest.mark.asyncio
async def test_an_interstitial_is_never_scripted_while_it_is_up(monkeypatch):
    s = Script(monkeypatch, shown=[widget()])
    polled = []

    async def tokens(surf):
        polled.append(1)
        return {}

    monkeypatch.setattr(challenge, "tokens", tokens)

    class Surf(challenge.Surface):
        async def info(self):
            return {"title": "Just a moment...", "url": "https://example.com/"}

    await challenge.clear(Surf(), timeout=3, settle=0.1)
    assert polled == [] and s.clicks == ["turnstile"]


@pytest.mark.asyncio
async def test_a_page_that_never_loaded_is_not_reported_clear(monkeypatch):
    Script(monkeypatch, tokens={"ready": "loading"})
    out = await challenge.clear(challenge.Surface(), timeout=2, settle=0.1)
    assert out["status"] == "load-failed" and out["clicks"] == 0 and "never finished" in out["reason"]


@pytest.mark.asyncio
async def test_a_page_that_loads_late_is_judged_once_it_has(monkeypatch):
    seen = {"n": 0}

    def tokens():
        seen["n"] += 1
        return {"ready": "complete" if seen["n"] > 4 else "loading"}

    Script(monkeypatch, tokens=tokens)
    out = await challenge.clear(challenge.Surface(), timeout=10, settle=0.1)
    assert out["status"] == "clear" and seen["n"] > 4


@pytest.mark.asyncio
async def test_a_browser_error_page_fails_at_once(monkeypatch):
    Script(monkeypatch)

    class Surf(challenge.Surface):
        async def info(self):
            return {"title": "example.com", "url": "chrome-error://chromewebdata/"}

    out = await challenge.clear(Surf(), timeout=30, settle=0.1)
    assert out["status"] == "load-failed" and out["seconds"] < 2


@pytest.mark.asyncio
async def test_a_widget_seen_on_a_slow_page_still_times_out_as_a_timeout(monkeypatch):
    Script(monkeypatch, shown=[widget(checkbox=False)], tokens={"ready": "loading"})
    out = await challenge.clear(challenge.Surface(), timeout=2, settle=0.1)
    assert out["status"] == "timeout"


@pytest.mark.asyncio
async def test_an_error_page_the_document_gives_away_fails_at_once(monkeypatch):
    Script(monkeypatch, tokens={"ready": "complete", "errorPage": True})
    out = await challenge.clear(challenge.Surface(), timeout=30, settle=0.1)
    assert out["status"] == "load-failed" and out["seconds"] < 2


_NODES = {"script[src]": [10, 11], "div.h-captcha[data-sitekey], textarea[name=h-captcha-response]": [20]}
_SRCS = {10: "https://js.hcaptcha.com/1/api.js?onload=go",
         11: "https://shop.test/149e9513-01fa-4fb0-aad4-566afd725d1b/2d206a39-8ed7-437e-a3be-862e0f06eea3/ips.js"}


class _Vendors(challenge.Surface):
    """A login page with an hCaptcha checkbox, Akamai's sensor cookie and a Kasada tenant script."""

    def __init__(self, frames=("https://newassets.hcaptcha.com/captcha/v1/a1/static/hcaptcha.html#frame=checkbox",)):
        self.frames, self.scripted, self.nodes, self.srcs = list(frames), False, dict(_NODES), _SRCS

    async def send(self, method, params=None):
        if method == "Runtime.evaluate":
            self.scripted = True
        return {
            "DOM.getDocument": {"root": {"nodeId": 1}},
            "DOM.querySelectorAll": {"nodeIds": self.nodes.get((params or {}).get("selector"), [])},
            "DOM.getAttributes": {"attributes": ["src", self.srcs.get((params or {}).get("nodeId"), "")]},
            "DOM.getBoxModel": {"model": {"content": [0, 0, 300, 0, 300, 78, 0, 78]}},
            "Network.getCookies": {"cookies": [{"name": "_abck"}, {"name": "KP_UIDz"}, {"name": "session"}]},
        }.get(method, {})

    async def child_frames(self):
        return []

    async def local_frames(self):
        return [{"id": "F2", "url": url, "local": True} for url in self.frames]

    async def info(self):
        return {"title": "Sign in", "url": "https://shop.test/login"}


@pytest.mark.asyncio
async def test_detect_names_every_vendor_and_whether_it_blocks():
    surf = _Vendors()
    found = {v["vendor"]: v for v in await challenge.detect(surf)}
    assert not surf.scripted
    assert set(found) == {"hcaptcha", "akamai", "kasada"}, found
    assert found["hcaptcha"]["interactive"] and found["hcaptcha"]["visible"]
    assert [s.split()[0] for s in found["hcaptcha"]["signals"]] == ["frame", "script", "element"]
    assert found["akamai"] == {"vendor": "akamai", "interactive": False, "visible": False, "signals": ["cookie _abck"]}
    assert found["kasada"]["signals"][-1] == "cookie KP_UIDz" and not found["kasada"]["interactive"]


@pytest.mark.asyncio
async def test_a_challenge_hutch_cannot_clear_is_unsupported_not_clear(monkeypatch):
    Script(monkeypatch)
    out = await challenge.clear(_Vendors(), timeout=5, settle=0.1)
    assert out["status"] == "unsupported" and out["kind"] == "hcaptcha" and out["clicks"] == 0, out
    quiet = _Vendors(frames=())
    quiet.nodes = {}
    out = await challenge.clear(quiet, timeout=5, settle=0.1)
    assert out["status"] == "clear" and {v["vendor"] for v in out["vendors"]} == {"akamai", "kasada"}, out


class _HCap(challenge.Surface):
    """An hCaptcha whose sitekey, rqdata and invisibility are read from the widget iframe and host div."""

    def __init__(self, frames=(
        "https://newassets.hcaptcha.com/captcha/v1/a/static/hcaptcha.html"
        "#frame=challenge&sitekey=10000000-ffff-ffff-ffff-000000000001&size=invisible&rqdata=RQDATA123",)):
        self.frames = list(frames)

    async def send(self, method, params=None):
        return {
            "DOM.getDocument": {"root": {"nodeId": 1}},
            "DOM.querySelectorAll": {"nodeIds": [7]},
            "DOM.getAttributes": {"attributes": ["class", "h-captcha", "data-sitekey", "div-sitekey-xyz"]},
        }.get(method, {})

    async def child_frames(self):
        return []

    async def local_frames(self):
        return [{"id": "F", "url": u, "local": True} for u in self.frames]

    async def info(self):
        return {"title": "Sign up", "url": "https://signup.test/register"}


@pytest.mark.asyncio
async def test_hcaptcha_params_read_sitekey_rqdata_and_invisibility():
    out = await challenge._hcaptcha_params(_HCap())
    assert out["url"] == "https://signup.test/register"
    assert out["sitekey"] == "10000000-ffff-ffff-ffff-000000000001"
    assert out["rqdata"] == "RQDATA123"
    assert out["invisible"] is True


@pytest.mark.asyncio
async def test_hcaptcha_sitekey_falls_back_to_the_host_div():
    out = await challenge._hcaptcha_params(_HCap(frames=()))
    assert out["sitekey"] == "div-sitekey-xyz" and out["invisible"] is False


@pytest.mark.asyncio
async def test_unsupported_hcaptcha_carries_solver_params(monkeypatch):
    Script(monkeypatch)
    out = await challenge.clear(_HCap(), timeout=5, settle=0.1)
    assert out["status"] == "unsupported" and out["kind"] == "hcaptcha"
    assert out["hcaptcha"]["sitekey"] == "10000000-ffff-ffff-ffff-000000000001"
    assert out["hcaptcha"]["invisible"] is True


@pytest.mark.asyncio
async def test_forbids_bypass_leaves_other_vendors_untouched(monkeypatch):
    from hutch import hcaptcha

    Script(monkeypatch)

    async def no_solve(*args, **kwargs):
        raise AssertionError("hcaptcha touched on a site that forbids bypass")

    monkeypatch.setattr(hcaptcha, "solve", no_solve)
    out = await challenge.clear(_Vendors(), timeout=5, settle=0.1, forbids_bypass=True)
    assert out["status"] == "hitl" and out["kind"] == "hcaptcha" and out["reason"] == "forbids_bypass"


@pytest.mark.asyncio
async def test_blocking_names_what_holds_the_page(monkeypatch):
    s = Script(monkeypatch, shown=[widget()], tokens={"turnstile": 700})
    quiet = _Vendors(frames=())
    quiet.nodes = {}
    assert await challenge.blocking(quiet) is None
    s.tok = {"turnstile": 0}
    assert await challenge.blocking(quiet) == "turnstile"
    s.shown = []
    assert await challenge.blocking(_Vendors()) == "hcaptcha"

    class Moment(challenge.Surface):
        async def info(self):
            return {"title": "Just a moment...", "url": "https://example.com/"}

    assert await challenge.blocking(Moment()) == "interstitial"

    class Anubis(challenge.Surface):
        async def info(self):
            return {"title": "Making sure you’re not a bot!", "url": "https://git.example.org/"}

    assert await challenge.blocking(Anubis()) == "interstitial"

    class POWBlock(challenge.Surface):
        async def info(self):
            return {"title": "POWBlock Check…", "url": "https://forum.example.org/"}

    assert await challenge.blocking(POWBlock()) == "interstitial"
    from hutch import handoff
    assert handoff._INTERSTITIAL_TITLE.search("Vérification POWBlock…")
