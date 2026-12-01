import functools
import http.server
import json
import os
import threading

import pytest
import pytest_asyncio

from hutch import challenge
from hutch.pool import Pool

_FIX = os.path.join(os.path.dirname(__file__), "fixtures")


@pytest_asyncio.fixture
async def site():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=_FIX)
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_port}/"
    srv.shutdown()


@pytest.mark.asyncio
async def test_turnstile_read_and_apply(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("ts", headless=True)
        await s.goto(site + "turnstile.html")
        ch = await s.read_challenge()
        assert ch["kind"] == "turnstile"
        assert ch["sitekey"] == "0x4AAAAAAATEST"
        assert ch["action"] == "signup"
        assert ch["data"] == "blob123"

        res = await s.apply_token("turnstile", "TOKENXYZ", user_agent="HutchUA/9.9")
        assert res["applied"] and res["callback_fired"]
        assert await s.evaluate("document.querySelector('[name=cf-turnstile-response]').value") == "TOKENXYZ"
        assert await s.evaluate("window.__tsCalled") == "TOKENXYZ"
        assert await s.evaluate("navigator.userAgent") == "HutchUA/9.9"


@pytest.mark.asyncio
async def test_recaptcha_v2_read_and_apply(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("v2", headless=True)
        await s.goto(site + "recaptcha_v2.html")
        ch = await s.read_challenge()
        assert ch["kind"] == "recaptcha_v2"
        assert ch["sitekey"] == "6Lv2TESTKEY"
        assert ch["enterprise"] is False

        res = await s.apply_token("recaptcha_v2", "RCTOKEN")
        assert res["applied"] and res["callback_fired"]
        assert await s.evaluate("document.querySelector('[name=g-recaptcha-response]').value") == "RCTOKEN"
        assert await s.evaluate("window.__rcCalled") == "RCTOKEN"


@pytest.mark.asyncio
async def test_recaptcha_v3_render_read(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("v3", headless=True)
        await s.goto(site + "recaptcha_v3.html")
        ch = await s.read_challenge()
        assert ch["kind"] == "recaptcha_v3"
        assert ch["sitekey"] == "6Lv3ENTERPRISEKEY"
        assert ch["enterprise"] is True
        assert ch["action"] is None  # not armed, so no action captured


@pytest.mark.asyncio
async def test_arkose_read_and_apply(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("ark", headless=True)
        await s.goto(site + "arkose.html")
        ch = await s.read_challenge()
        assert ch["kind"] == "arkose"
        assert ch["sitekey"] == "ARK0SEPUBLICKEY"

        res = await s.apply_token("arkose", "FCTOKEN")
        assert res["applied"] and res["callback_fired"]
        assert await s.evaluate("document.querySelector('[name=fc-token]').value") == "FCTOKEN"
        assert await s.evaluate("window.__arkCalled") == "FCTOKEN"


@pytest.mark.asyncio
async def test_v3_hook_captures_action_and_injects_quietly(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("v3hook", headless=True)
        await s.goto(site + "recaptcha_v3_hook.html")
        armed = await s.arm_solver()
        key = armed["key"]

        # the page's own execute still works and the hook records its (sitekey, action)
        got = await s.evaluate("window.grecaptcha.enterprise.execute('6LsHOOKKEY', {action: 'login'})")
        assert got == "REAL-login"
        ch = await s.read_challenge()
        assert ch["kind"] == "recaptcha_v3"
        assert ch["sitekey"] == "6LsHOOKKEY"
        assert ch["action"] == "login"

        # after applying, the next execute resolves to our token
        await s.apply_token("recaptcha_v3", "INJECTED-TOKEN")
        assert await s.evaluate("window.grecaptcha.enterprise.execute('6LsHOOKKEY', {action: 'login'})") == "INJECTED-TOKEN"

        # the wrapper is quiet: native toString/name preserved, no identifiable global, store non-enumerable
        assert await s.evaluate("window.grecaptcha.enterprise.execute.name") == "execute"
        assert await s.evaluate("window.grecaptcha.enterprise.execute.toString().includes('REAL-')") is True
        assert await s.evaluate("Object.keys(window).some(k => k.toLowerCase().includes('hutch'))") is False
        assert await s.evaluate(f"Object.getOwnPropertyDescriptor(window, {key!r}).enumerable") is False
        assert await s.evaluate(f"Object.keys(window).includes({key!r})") is False


@pytest.mark.asyncio
async def test_no_challenge_returns_none(tmp_path):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("none", headless=True)
        await s.goto("data:text/html,<title>plain</title><p>nothing here</p>")
        assert await s.read_challenge() is None


@pytest.mark.asyncio
async def test_apply_token_rejects_unknown_kind_and_empty_token(tmp_path):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("guard", headless=True)
        await s.goto("data:text/html,<title>x</title>")
        with pytest.raises(ValueError, match="unknown kind"):
            await s.apply_token("hcaptcha", "tok")
        with pytest.raises(ValueError, match="non-empty"):
            await s.apply_token("turnstile", "")


@pytest.mark.asyncio
async def test_inject_fires_the_callback_from_grecaptcha_cfg(tmp_path, site):
    # Accounts-2 field note: a site set its reCAPTCHA callback in render opts, not data-callback, so the
    # token landed in the field but the callback never fired. The inject now walks ___grecaptcha_cfg.
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("cfg", headless=True)
        await s.goto(site + "recaptcha_v2_cfg.html")
        how = await s.evaluate(challenge._INJECT_JS % (json.dumps("TOK-CFG"), json.dumps("")))
        assert how == "cfg-callback"
        assert await s.evaluate("window.__cfgCalled") == "TOK-CFG"
        assert await s.evaluate("document.querySelector('[name=g-recaptcha-response]').value") == "TOK-CFG"
