import asyncio
import json
import sys

from hutch import challenge
from hutch.session import _command_solver


class FakeSurface:
    def __init__(self, attrs):
        self.attrs, self.injected = attrs, None

    async def evaluate(self, expression):
        if "data-sitekey" in expression:
            return self.attrs
        self.injected = expression
        return "callback" if '"onPass"' in expression else "fields"


def frame(url):
    return [{"kind": "recaptcha", "frame": {"url": url}, "box": {}, "checkbox": None}]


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
    assert seen[0]["kind"] == "recaptcha" and seen[0]["enterprise"] and seen[0]["url"] == "https://app.example/signup"
    assert '"TOKEN-123"' in surf.injected


def test_turnstile_sitekey_comes_from_the_frame_path_and_a_missing_one_is_refused():
    async def solver(task):
        return {"token": "T"}

    turnstile = [{"kind": "turnstile", "frame": {"url": "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/"
                  "h/g/turnstile/f/ov2/av0/rch/abc/0x4AAAAAAAW9zqSPAlyOSMfO/auto/fbE/new/normal"}, "box": {}, "checkbox": None}]
    out = asyncio.run(challenge.solve(FakeSurface([]), turnstile, solver, "https://x.example/"))
    assert out["solved"] and out["sitekey"] == "0x4AAAAAAAW9zqSPAlyOSMfO"
    none = asyncio.run(challenge.solve(FakeSurface([]), frame("https://www.google.com/recaptcha/api2/anchor?co=x"),
                                       solver, "https://x.example/"))
    assert none == {"solved": False, "reason": "no sitekey found"}


def test_hutch_solver_command_reads_json_on_stdin_and_returns_its_json(monkeypatch):
    echo = 'import json,sys; t=json.load(sys.stdin); print(json.dumps({"token": "tok-" + t["sitekey"]}))'
    monkeypatch.setenv("HUTCH_SOLVER", f"{sys.executable} -c '{echo}'")
    out = asyncio.run(_command_solver()({"kind": "turnstile", "sitekey": "0xABC"}))
    assert out == {"token": "tok-0xABC"}
    monkeypatch.delenv("HUTCH_SOLVER")
    assert _command_solver() is None
    assert json.dumps(out)
