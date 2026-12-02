import asyncio
import base64
import json
import struct
import sys

from hutch import challenge
from hutch.session import _command_solver, _with_program


def _fake_png(w, h, pad=64):
    raw = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + struct.pack(">II", w, h)
           + b"\x08\x06\x00\x00\x00" + b"\x00" * pad)
    return base64.b64encode(raw).decode()


class ImageSurface:
    """A surface that answers the screenshot read and records where the pointer pressed."""

    def __init__(self, png):
        self.png = png
        self.presses = []

    async def evaluate(self, expression):
        return [1280, 720]

    async def send(self, method, params=None):
        if method == "Page.captureScreenshot":
            return {"data": self.png}
        if method == "Input.dispatchMouseEvent" and (params or {}).get("type") == "mousePressed":
            self.presses.append((round(params["x"], 1), round(params["y"], 1)))
        return {}


class FakeSurface:
    """A surface whose evaluate answers the handful of reads solve()/solve_arkose() make, and whose send
    records the user-agent override so a test can check it was applied."""

    def __init__(self, attrs=None, *, pagedata="", arkose=None):
        self.attrs = attrs or []
        self.pagedata = pagedata
        self.arkose = arkose or {}
        self.injected = None
        self.sent = []
        self.ua = None

    async def evaluate(self, expression):
        if "data-sitekey" in expression:
            return self.attrs
        if "_cf_chl_opt" in expression:
            return self.pagedata
        if "data-pkey" in expression:
            return self.arkose
        if "fc-token" in expression:
            self.injected = expression
            return {"applied": True, "field": "fc-token", "callback_fired": "callback" not in expression}
        self.injected = expression
        return "callback" if '"onPass"' in expression else "fields"

    async def send(self, method, params=None):
        self.sent.append((method, params))
        if method == "Emulation.setUserAgentOverride":
            self.ua = (params or {}).get("userAgent")
        return {}


def frame(url):
    return [{"kind": "recaptcha", "frame": {"url": url}, "box": {}, "checkbox": None}]


def turnstile_frame():
    return [{"kind": "turnstile", "frame": {"url": "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/"
             "h/g/turnstile/f/ov2/av0/rch/abc/0x4AAAAAAAW9zqSPAlyOSMfO/auto/fbE/new/normal"},
             "box": {}, "checkbox": None}]


def test_solver_gets_the_sitekey_from_the_widget_frame_and_its_token_lands_in_the_page():
    seen = []

    async def solver(task):
        seen.append(task)
        return {"token": "TOKEN-123"}

    surf = FakeSurface([{"sitekey": "6Le-wvkSAAAAAPBMRTvw0Q4Muexq9bi0DJwx_mJ-", "callback": "onPass", "action": "",
                         "data": "", "turnstile": False, "invisible": False}])
    url = "https://www.google.com/recaptcha/enterprise/anchor?ar=1&k=6Le-wvkSAAAAAPBMRTvw0Q4Muexq9bi0DJwx_mJ-&co=x"
    out = asyncio.run(challenge.solve(surf, frame(url), solver, "https://app.example/signup"))
    assert out == {"solved": True, "via": "solver", "delivered": "callback",
                   "sitekey": "6Le-wvkSAAAAAPBMRTvw0Q4Muexq9bi0DJwx_mJ-"}
    # the checkbox/grid vendor is named recaptcha_v2 to the external contract, not "recaptcha"
    assert seen[0]["kind"] == "recaptcha_v2" and seen[0]["enterprise"]
    assert seen[0]["url"] == "https://app.example/signup"
    assert '"TOKEN-123"' in surf.injected


def test_turnstile_sitekey_comes_from_the_frame_path_and_carries_pagedata():
    seen = []

    async def solver(task):
        seen.append(task)
        return {"token": "T"}

    surf = FakeSurface(pagedata="CHL-PAGE-DATA")
    out = asyncio.run(challenge.solve(surf, turnstile_frame(), solver, "https://x.example/"))
    assert out["solved"] and out["sitekey"] == "0x4AAAAAAAW9zqSPAlyOSMfO"
    assert seen[0]["kind"] == "turnstile" and seen[0]["pagedata"] == "CHL-PAGE-DATA"


def test_recaptcha_v2_sitekey_comes_from_the_anchor_frame_url():
    # Accounts-2 field note: the sitekey was only on the anchor iframe src, no data-sitekey in the DOM;
    # solve() reads it off the frame url, so the clear/solve path covers it (no read_challenge needed).
    seen = []

    async def solver(task):
        seen.append(task)
        return {"token": "T"}

    url = "https://www.google.com/recaptcha/api2/anchor?ar=1&k=6Le-wvkSAAAAAPBMRTvw0Q4Muexq9bi0DJwx_mJ-&co=x"
    out = asyncio.run(challenge.solve(FakeSurface([]), frame(url), solver, "https://app.example/signup"))
    assert out["solved"] and out["sitekey"] == "6Le-wvkSAAAAAPBMRTvw0Q4Muexq9bi0DJwx_mJ-"
    assert seen[0]["kind"] == "recaptcha_v2" and seen[0]["sitekey"] == "6Le-wvkSAAAAAPBMRTvw0Q4Muexq9bi0DJwx_mJ-"


def test_a_missing_sitekey_is_refused():
    async def solver(task):
        return {"token": "T"}

    none = asyncio.run(challenge.solve(FakeSurface(), frame("https://www.google.com/recaptcha/api2/anchor?co=x"),
                                       solver, "https://x.example/"))
    assert none == {"solved": False, "reason": "no sitekey found"}


def test_the_solved_user_agent_is_applied_before_the_token_is_injected():
    async def solver(task):
        return {"token": "TOKEN-UA", "user_agent": "Mozilla/5.0 SolverUA"}

    surf = FakeSurface([{"sitekey": "6LeTEST", "callback": "onPass", "action": "", "data": "",
                         "turnstile": False, "invisible": False}])
    url = "https://www.google.com/recaptcha/api2/anchor?k=6LeTEST&co=x"
    out = asyncio.run(challenge.solve(surf, frame(url), solver, "https://app.example/signup"))
    assert out["solved"]
    # the verify request must carry the user agent the solver presented, set over DevTools
    assert surf.ua == "Mozilla/5.0 SolverUA"
    assert ("Emulation.setUserAgentOverride", {"userAgent": "Mozilla/5.0 SolverUA"}) in surf.sent


def test_arkose_params_are_read_and_the_token_lands_in_fc_token():
    seen = []

    async def solver(task):
        seen.append(task)
        return {"token": "ARKOSE|TOK", "user_agent": "ArkoseUA/1"}

    surf = FakeSurface(arkose={"sitekey": "PUBKEY-123", "subdomain": "client-api.arkoselabs.com",
                               "callback": "arkoseDone"})
    out = asyncio.run(challenge.solve_arkose(surf, solver, "https://shop.example/checkout"))
    assert out["solved"] and out["kind"] == "arkose" and out["sitekey"] == "PUBKEY-123"
    assert seen[0] == {"kind": "arkose", "url": "https://shop.example/checkout", "sitekey": "PUBKEY-123",
                       "subdomain": "client-api.arkoselabs.com", "data": ""}
    assert surf.ua == "ArkoseUA/1"
    assert '"ARKOSE|TOK"' in surf.injected and "fc-token" in surf.injected


def test_arkose_without_a_public_key_is_refused():
    async def solver(task):
        return {"token": "T"}

    out = asyncio.run(challenge.solve_arkose(FakeSurface(arkose={}), solver, "https://x.example/"))
    assert out == {"solved": False, "reason": "no arkose public key found"}


def test_with_program_stamps_the_program_onto_every_task():
    seen = []

    async def solver(task):
        seen.append(task)
        return {"token": "T"}

    wrapped = _with_program(solver, "h1:example")
    asyncio.run(wrapped({"kind": "arkose", "sitekey": "K"}))
    assert seen[0] == {"kind": "arkose", "sitekey": "K", "program": "h1:example"}


def test_image_geometry_helpers():
    assert challenge._shot_scale(2000, 1000) == 0.5
    assert challenge._shot_scale(500, 300) == 1.0
    assert challenge._png_size(base64.b64decode(_fake_png(640, 480))) == (640, 480)
    assert challenge._map_point(100, 50, {"x": 300, "y": 400}, 2.0, 2.0) == (350.0, 425.0)
    # a 3x3 grid over a 300x300 box: cell 1 top-left center, 5 middle, 9 bottom-right
    box = {"x": 0, "y": 0, "width": 300, "height": 300}
    assert challenge._cell_center(1, 3, 3, box) == (50.0, 50.0)
    assert challenge._cell_center(9, 3, 3, box) == (250.0, 250.0)


def test_image_solver_points_map_to_the_page_and_are_clicked():
    async def solver(task):
        assert task["kind"] == "image" and task["mode"] == "coordinates"
        assert task["rows"] is None and isinstance(task["image"], str)
        return {"points": [[100, 50]]}

    async def still_open():
        return False

    surf = ImageSurface(_fake_png(200, 100))
    box = {"x": 300, "y": 400, "width": 200, "height": 100}  # shot 200x100 -> scale 1:1
    out = asyncio.run(challenge.solve_image(surf, challenge.pointer_for(surf), solver, box,
                                            "https://x.example/", still_open))
    assert out == {"solved": True, "via": "image", "clicks": 1}
    assert surf.presses == [(400.0, 450.0)]  # box origin + point/scale


def test_image_solver_grid_mode_clicks_cell_centers():
    async def solver(task):
        assert task["mode"] == "grid" and task["rows"] == 3 and task["cols"] == 3
        return {"cells": [1, 5, 9]}

    async def still_open():
        return False

    surf = ImageSurface(_fake_png(300, 300))
    box = {"x": 0, "y": 0, "width": 300, "height": 300}
    out = asyncio.run(challenge.solve_image(surf, challenge.pointer_for(surf), solver, box,
                                            "https://x.example/", still_open, rows=3, cols=3))
    assert out["solved"] and out["clicks"] == 3
    assert surf.presses == [(50.0, 50.0), (150.0, 150.0), (250.0, 250.0)]


def test_image_solver_error_stops_the_round():
    async def solver(task):
        return {"error": "ERROR_CAPTCHA_UNSOLVABLE"}

    async def still_open():
        return True

    surf = ImageSurface(_fake_png(200, 100))
    box = {"x": 0, "y": 0, "width": 200, "height": 100}
    out = asyncio.run(challenge.solve_image(surf, challenge.pointer_for(surf), solver, box,
                                            "https://x.example/", still_open))
    assert out["solved"] is False and "UNSOLVABLE" in out["reason"] and out["clicks"] == 0
    assert surf.presses == []


def test_hutch_solver_command_reads_json_on_stdin_and_returns_its_json(tmp_path, monkeypatch):
    monkeypatch.setenv("HUTCH_CONFIG", str(tmp_path / "config.json"))  # isolate from a user-configured solver
    echo = 'import json,sys; t=json.load(sys.stdin); print(json.dumps({"token": "tok-" + t["sitekey"]}))'
    monkeypatch.setenv("HUTCH_SOLVER", f"{sys.executable} -c '{echo}'")
    out = asyncio.run(_command_solver()({"kind": "turnstile", "sitekey": "0xABC"}))
    assert out == {"token": "tok-0xABC"}
    monkeypatch.delenv("HUTCH_SOLVER")
    assert _command_solver() is None
    assert json.dumps(out)


class DetectSurf:
    """A minimal DevTools surface for detect(): one iframe whose src matches a vendor, with a box the test
    controls (zeros = parked/hidden, real coords = shown)."""

    def __init__(self, frame_url, iframe_src, box):
        self._frame_url, self._iframe_src, self._box = frame_url, iframe_src, box

    async def send(self, method, params=None):
        p = params or {}
        if method == "DOM.getDocument":
            return {"root": {"nodeId": 1}}
        if method == "DOM.querySelectorAll":
            return {"nodeIds": [10] if p.get("selector") == "iframe" else []}
        if method == "DOM.getAttributes":
            return {"attributes": ["src", self._iframe_src] if p.get("nodeId") == 10 else []}
        if method == "Network.getCookies":
            return {"cookies": []}
        if method == "DOM.getBoxModel":
            return {"model": {"content": self._box}}
        return {}

    async def child_frames(self):
        return [{"id": "f1", "url": self._frame_url}]

    async def local_frames(self):
        return []

    async def info(self):
        return {"url": "https://app.example/signup"}


def test_detect_counts_a_frame_visible_only_when_its_iframe_has_a_box():
    hc = "https://newassets.hcaptcha.com/captcha/v1/abc/frame"
    parked = asyncio.run(challenge.detect(DetectSurf(hc, hc, [0, 0, 0, 0, 0, 0, 0, 0])))
    shown = asyncio.run(challenge.detect(DetectSurf(hc, hc, [10, 20, 110, 20, 110, 70, 10, 70])))
    hp = next(v for v in parked if v["vendor"] == "hcaptcha")
    hs = next(v for v in shown if v["vendor"] == "hcaptcha")
    assert hp["visible"] is False and any("frame" in s for s in hp["signals"])  # present, not blocking
    assert hs["visible"] is True  # a real on-screen challenge frame blocks
