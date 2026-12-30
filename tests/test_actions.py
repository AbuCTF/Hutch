import asyncio
import functools
import http.server
import os
import threading

import pytest
import pytest_asyncio

from hutch.pool import Pool

_FIX = os.path.join(os.path.dirname(__file__), "fixtures")

_FORM_PAGE = """data:text/html,
<html><body>
<form id="login" action="/api/login" method="POST">
  <input type="text" name="username" id="user" placeholder="Username">
  <input type="password" name="password" id="pass" placeholder="Password">
  <select name="role" id="role">
    <option value="user">User</option>
    <option value="admin">Admin</option>
  </select>
  <button type="submit" id="submit-btn">Log In</button>
</form>
<a href="/admin" id="admin-link">Admin Panel</a>
<textarea id="bio" name="bio" placeholder="Bio"></textarea>
<div id="output"></div>
<script>
  document.getElementById('login').addEventListener('submit', function(e) {
    e.preventDefault();
    document.getElementById('output').textContent = 'submitted:' +
      document.getElementById('user').value;
  });
</script>
</body></html>
"""


@pytest_asyncio.fixture
async def pool(tmp_path):
    async with Pool(base_dir=str(tmp_path / "profiles")) as p:
        yield p


@pytest_asyncio.fixture
async def site():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=_FIX)
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_port}/"
    srv.shutdown()


@pytest.mark.asyncio
class TestSessionActions:

    async def test_goto_returns_state(self, pool):
        s = await pool.create("act-goto", headless=True)
        result = await s.goto(_FORM_PAGE)
        assert "url" in result
        assert "title" in result
        assert "dom" in result

    async def test_goto_creates_page_if_none(self, pool):
        s = await pool.create("act-goto2", headless=True)
        page = await s.new_page()
        pages_before = s.page_count
        await s.goto(_FORM_PAGE)
        assert s.page_count >= pages_before

    async def test_fill_and_submit(self, pool):
        s = await pool.create("act-fill", headless=True)
        await s.goto(_FORM_PAGE)
        await asyncio.sleep(0.2)
        await s.fill("#user", "testuser")
        state = await s.click("#submit-btn")
        output = await s.evaluate(
            'document.getElementById("output").textContent')
        assert output == "submitted:testuser"

    async def test_fill_press_enter(self, pool):
        s = await pool.create("act-enter", headless=True)
        await s.goto(_FORM_PAGE)
        await asyncio.sleep(0.2)
        await s.fill("#user", "admin", press_enter=True)

    async def test_type_text(self, pool):
        s = await pool.create("act-type", headless=True)
        await s.goto(_FORM_PAGE)
        await asyncio.sleep(0.2)
        await s.type_text("#user", "slow-typed")
        val = await s.evaluate('document.getElementById("user").value')
        assert val == "slow-typed"

    async def test_select_option(self, pool):
        s = await pool.create("act-select", headless=True)
        await s.goto(_FORM_PAGE)
        await asyncio.sleep(0.2)
        await s.select_option("#role", "admin")
        val = await s.evaluate('document.getElementById("role").value')
        assert val == "admin"

    async def test_press_key(self, pool):
        s = await pool.create("act-press", headless=True)
        await s.goto(_FORM_PAGE)
        await asyncio.sleep(0.2)
        await s.fill("#user", "test")
        await s.press("#user", "Backspace")
        val = await s.evaluate('document.getElementById("user").value')
        assert val == "tes"

    async def test_evaluate(self, pool):
        s = await pool.create("act-eval", headless=True)
        await s.goto(_FORM_PAGE)
        await asyncio.sleep(0.2)
        result = await s.evaluate("1 + 1")
        assert result == 2

    async def test_screenshot(self, pool):
        s = await pool.create("act-shot", headless=True)
        await s.goto(_FORM_PAGE)
        await asyncio.sleep(0.2)
        png = await s.screenshot()
        assert isinstance(png, bytes)
        assert len(png) > 100


@pytest.mark.asyncio
class TestCookiesAndStorage:

    async def test_cookies_empty_initially(self, pool):
        s = await pool.create("act-ck1", headless=True)
        page = await s.new_page()
        cookies = await s.cookies()
        assert isinstance(cookies, list)

    async def test_delete_cookies(self, pool):
        s = await pool.create("act-ck2", headless=True)
        page = await s.new_page()
        await page.goto("data:text/html,<html><body>ok</body></html>")
        await s.delete_cookies()
        cookies = await s.cookies()
        assert cookies == []

    async def test_storage_operations(self, pool):
        s = await pool.create("act-st1", headless=True)
        page = await s.new_page()
        await page.goto("data:text/html,<html><body>ok</body></html>")
        store = await s.storage()
        assert "localStorage" in store
        assert "sessionStorage" in store

    @pytest.mark.parametrize("driver", ["playwright", "patchright"])
    async def test_set_storage(self, pool, local_document, driver):
        s = await pool.create("act-st2", headless=True, driver=driver)
        page = await s.new_page()
        await page.goto(local_document)
        await s.set_storage("theme", "abc123")
        assert await s.evaluate('localStorage.getItem("theme")') == "abc123"
        other = await s.new_page()
        await other.goto(local_document)
        assert (await s.storage())["localStorage"]["theme"] == "abc123"

    @pytest.mark.parametrize("driver", ["playwright", "patchright"])
    async def test_set_session_storage(self, pool, local_document, driver):
        s = await pool.create("act-st3", headless=True, driver=driver)
        page = await s.new_page()
        await page.goto(local_document)
        await s.set_storage("layout", "xyz", session_storage=True)
        assert await s.evaluate('sessionStorage.getItem("layout")') == "xyz"
        await page.reload()
        assert (await s.storage())["sessionStorage"]["layout"] == "xyz"
        other = await s.new_page()
        await other.goto(local_document)
        assert "layout" not in (await s.storage())["sessionStorage"]
        assert await page.evaluate('sessionStorage.getItem("layout")') == "xyz"


# v0.41 action-layer robustness (React controlled fill, Radix/hidden-input redirect), served from local fixtures.

@pytest.mark.asyncio
async def test_fill_falls_back_to_typing_when_the_value_does_not_stick(tmp_path, site):
    # the fixture empties the field on a programmatic set (as a React controlled input does), so plain
    # fill() leaves it blank; fill() must notice and type the value in for real
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("rf", headless=True)
        await s.goto(site + "react_fill.html")
        await s.fill("#ri", "hello world")
        assert await s.evaluate("document.getElementById('ri').value") == "hello world"


@pytest.mark.asyncio
async def test_fill_humanize_types_into_a_controlled_input(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("rfh", headless=True)
        s.humanize = True
        await s.goto(site + "react_fill.html")
        await s.fill("#ri", "typed value")
        assert await s.evaluate("document.getElementById('ri').value") == "typed value"


@pytest.mark.asyncio
async def test_check_redirects_a_hidden_radix_input_to_its_button(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("rx", headless=True)
        await s.goto(site + "radix_checkbox.html")
        await s.check("#rx-input")  # the real input is sr-only; the visible button is what toggles
        assert await s.evaluate("window.__rxChecked") is True
        assert await s.evaluate("document.getElementById('rx-btn').getAttribute('aria-checked')") == "true"


@pytest.mark.asyncio
async def test_click_redirects_a_hidden_radix_input_to_its_button(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("rxc", headless=True)
        await s.goto(site + "radix_checkbox.html")
        await s.click("#rx-input", wait_after=None)
        assert await s.evaluate("window.__rxChecked") is True


# v0.42 fill robustness: fail loud on a target that cannot take text; survive an async-clearing controlled
# input; the same retype robustness inside a frame.

@pytest.mark.asyncio
async def test_fill_fails_loud_on_a_hidden_input(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("fh", headless=True)
        await s.goto(site + "hidden_input.html")
        with pytest.raises(Exception, match="hidden"):
            await s.fill("#secret", "x")  # display:none until the reveal button is clicked


@pytest.mark.asyncio
async def test_fill_fails_loud_on_a_missing_selector(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("fm", headless=True)
        await s.goto(site + "hidden_input.html")
        with pytest.raises(Exception, match="no element matches"):
            await s.fill("#nope", "x")


@pytest.mark.asyncio
async def test_fill_retypes_after_an_async_clear(tmp_path, site):
    # the field accepts the programmatic set, then clears it a tick later; the immediate check passes but
    # the post-settle re-check catches the clear and retypes for real
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("ac", headless=True)
        await s.goto(site + "async_clear_fill.html")
        await s.fill("#ai", "late value")
        assert await s.evaluate("document.getElementById('ai').value") == "late value"


@pytest.mark.asyncio
async def test_frame_fill_retypes_into_a_controlled_input(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("ff", headless=True)
        await s.goto(site + "frame_fill.html")
        await asyncio.sleep(0.2)
        await s.frame_fill("#fi", "framed value", name="inner")
        assert await s.frame_evaluate(
            "document.getElementById('fi').value", name="inner") == "framed value"


@pytest.mark.asyncio
async def test_frame_click_and_rect_honor_nth(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("fn", headless=True)
        await s.goto(site + "frame_multi.html")
        await asyncio.sleep(0.2)
        r0 = await s.frame_rect(".b", name="inner", nth=0)
        r1 = await s.frame_rect(".b", name="inner", nth=1)
        assert r1["x"] > r0["x"]  # the second match sits to the right of the first
        await s.frame_click(".b", name="inner", nth=1)
        assert await s.frame_evaluate("window.__clicked", name="inner") == 1


@pytest.mark.asyncio
async def test_drag_runs_the_whole_gesture_in_one_call(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("dg", headless=True)
        await s.goto(site + "drag.html")
        await asyncio.sleep(0.1)
        await s.drag(30, 40, 200, 40, steps=20)
        assert await s.evaluate("window.__down") == {"x": 30, "y": 40}  # pressed at the start, not 0,0
        assert await s.evaluate("window.__up") == {"x": 200, "y": 40}   # released exactly at the target
        assert await s.evaluate("window.__moves") >= 10                 # eased path, not a single jump


@pytest.mark.asyncio
async def test_locator_click_prefers_the_exact_match(tmp_path, site):
    # "Devam Et" is a substring of the SSO button "Google ile devam et"; the click must land on the exact
    # match, not an arbitrary first (which once navigated off-scope to accounts.google.com)
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("ex1", headless=True)
        await s.goto(site + "exact_text.html")
        await s.locator_click(text="Devam Et")
        assert await s.evaluate("window.__hit") == "b1"


@pytest.mark.asyncio
async def test_locator_click_refuses_an_ambiguous_match(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("ex2", headless=True)
        await s.goto(site + "exact_text.html")
        with pytest.raises(Exception, match="matched 2 elements"):
            await s.locator_click(text="Submit")  # two identical buttons, no exact winner
        assert await s.evaluate("window.__hit") is None  # nothing was clicked


@pytest.mark.asyncio
async def test_locator_click_nth_overrides_the_refusal(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("ex3", headless=True)
        await s.goto(site + "exact_text.html")
        await s.locator_click(text="Submit", nth=1)
        assert await s.evaluate("window.__hit") == "d2"


@pytest.mark.asyncio
async def test_screenshot_masks_a_secret_filled_reformatting_field(tmp_path, site, monkeypatch):
    # a {{secret}} filled into a plain tel field (which reformats on input) must be blurred in a screenshot;
    # redact covers text but not pixels, and the field matches no masking heuristic -- only the value match
    monkeypatch.setenv("HUTCH_SECRETS", str(tmp_path / "secrets.json"))
    from hutch import secrets as _secrets
    _secrets.set_secret("phone_pii", "915550100100", ["localhost"])
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("sc", headless=True)
        await s.goto(site + "secret_field.html")
        await s.fill("#phone", "{{phone_pii}}")  # the page reformats it to +91 98765-43210
        masked = await s.screenshot()
        plain = await s.screenshot(mask_secrets=False)
        assert masked != plain  # the secret-filled tel field is blurred only in the masked screenshot


@pytest.mark.asyncio
async def test_screenshot_masks_from_disk_without_in_process_state(tmp_path, site, monkeypatch):
    # a separate hutch call process does the fill and the screenshot, so self._masked is empty at screenshot
    # time; the blur must come from the on-disk secret store, not in-process memory
    monkeypatch.setenv("HUTCH_SECRETS", str(tmp_path / "secrets.json"))
    from hutch import secrets as _secrets
    _secrets.set_secret("phone_pii", "915550100100", ["localhost"])
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("sd", headless=True)
        await s.goto(site + "secret_field.html")
        await s.fill("#phone", "{{phone_pii}}")
        s._masked.clear()  # simulate the fresh screenshot process: no in-process secret memory
        masked = await s.screenshot()
        plain = await s.screenshot(mask_secrets=False)
        assert masked != plain  # still blurred, from the on-disk store


def test_screenshot_blurs_a_secret_across_two_cli_processes(tmp_path, monkeypatch):
    # the regression that would have caught the live miss: fill in ONE hutch call process, screenshot in
    # ANOTHER, and the secret-filled field must still be blurred -- the blur cannot depend on in-process state
    import subprocess
    import sys
    import threading
    import http.server

    secrets_file = str(tmp_path / "secrets.json")
    monkeypatch.setenv("HUTCH_SECRETS", secrets_file)
    from hutch import secrets as _secrets
    _secrets.set_secret("phone_pii", "915550100100", ["localhost"])

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=_FIX)
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_port

    worktree = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {**os.environ, "PYTHONPATH": worktree, "HUTCH_SECRETS": secrets_file}
    base = str(tmp_path / "profiles")
    name = "xproc"
    masked, plain = str(tmp_path / "masked.png"), str(tmp_path / "plain.png")

    def hutch(*a, timeout=120):
        r = subprocess.run([sys.executable, "-m", "hutch.cli", "--base-dir", base, *a],
                           env=env, capture_output=True, text=True, timeout=timeout)
        assert r.returncode == 0, f"hutch {a}: {r.stderr[-400:]}"
        return r

    try:
        hutch("create", name)                                                      # create the persistent profile
        hutch("call", name, "goto", f"http://localhost:{port}/secret_field.html")  # process: auto-launch + nav
        hutch("call", name, "fill", "#phone", "{{phone_pii}}")                      # process 2: the FILL
        hutch("screenshot", name, masked)                                          # process 3: the SCREENSHOT
        hutch("screenshot", name, plain, "--reveal-secrets")                       # reference, unmasked
        with open(masked, "rb") as f:
            mb = f.read()
        with open(plain, "rb") as f:
            pb = f.read()
        assert mb and pb and mb != pb  # blurred only in the masked shot, though fill and screenshot were separate processes
    finally:
        subprocess.run([sys.executable, "-m", "hutch.cli", "--base-dir", base, "destroy", name],
                       env=env, capture_output=True, text=True, timeout=60)
        srv.shutdown()


@pytest.mark.asyncio
async def test_click_follows_an_agent_opened_tab(tmp_path, site):
    # a verify link (target=_blank rel=noopener) fires the context 'page' event but not 'popup'; the agent's
    # click should still move focus to the opened tab, not leave it stranded on the opener
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("nt", headless=True)
        await s.goto(site + "newtab.html")
        await s.click("#go", wait_after=None)
        await asyncio.sleep(0.4)  # let the new tab open, be adopted, and load
        assert (await s.evaluate("location.href")).endswith("newtab_child.html")


def test_host_in_allowlist_wildcard_vs_apex():
    from hutch.session import _host_in_allowlist
    assert _host_in_allowlist("sub.example.com", ["*.example.com"])
    assert _host_in_allowlist("a.b.example.com", ["*.example.com"])
    assert not _host_in_allowlist("example.com", ["*.example.com"])    # apex NOT matched by a wildcard
    assert _host_in_allowlist("example.com", ["example.com"])           # apex matched by an exact entry
    assert not _host_in_allowlist("evil.com", ["example.com"])
    assert not _host_in_allowlist("notexample.com", ["*.example.com"])  # suffix must be a dotted boundary
    assert _host_in_allowlist("API.Example.com", ["*.example.com"])     # case-insensitive


@pytest.mark.parametrize("entry,host,ok", [
    ("app*.hubspot.com", "app.hubspot.com", True),
    ("app*.hubspot.com", "app-eu1.hubspot.com", True),
    ("app*.hubspot.com", "x.app.hubspot.com", False),   # a star does not cross a dot
    ("app*.hubspot.com", "evilapp.hubspot.com", False),  # the label must start with "app"
    ("*-api-*.acronis.com", "eu-api-2.acronis.com", True),
    ("*.sip.*.twilio.com", "a.sip.us1.twilio.com", True),
    ("*.sip.*.twilio.com", "sip.us1.twilio.com", False),  # leading *. needs >= 1 subdomain label
    ("www.amazon.*", "www.amazon.evil", False),           # a star in the last two labels is refused
    ("*.pattex.*", "shop.pattex.de", False),
])
def test_host_in_allowlist_label_globs(entry, host, ok):
    # mirrors the scope gate's label-glob semantics (a star within one label, leading *. = subdomains)
    from hutch.session import _host_in_allowlist
    assert _host_in_allowlist(host, [entry]) is ok


@pytest.mark.asyncio
async def test_document_guard_blocks_an_offsite_redirect(tmp_path):
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/bounce":  # 302 to the off-allowlist host (127.0.0.1)
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/offsite.html")
                self.end_headers()
            else:
                body = b"<h1>offsite</h1>" if self.path == "/offsite.html" else b"<h1>onsite</h1>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_port
    try:
        async with Pool(base_dir=str(tmp_path)) as p:
            s = await p.create("dg", headless=True)
            await s.set_allow("localhost")  # only localhost allowed; 127.0.0.1 is off-list
            await s.goto(f"http://localhost:{port}/onsite.html")
            try:
                await s.goto(f"http://localhost:{port}/bounce")  # 302 -> 127.0.0.1 -> blocked
            except Exception:
                pass
            blocks = s.scope_blocks()
            assert any(b["host"] == "127.0.0.1" and b["to"].endswith("offsite.html") for b in blocks)
            assert "127.0.0.1" not in (await s.evaluate("location.hostname"))  # never landed off-scope
    finally:
        srv.shutdown()


@pytest.mark.asyncio
async def test_doc_guard_mid_label_glob_allows_and_logs_blocks_to_disk(tmp_path):
    # the hubspot field case: app*.hubspot.com must ALLOW app.hubspot.com (not a false block), and an
    # off-list host must be blocked AND logged to disk so a separate hutch call process can read it
    from hutch.session import Session
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("hg", headless=True)
        await s.set_allow("api.hubspot.com, app*.hubspot.com")  # intentionally no *.hubspot.com

        def mock_route(url):
            box = {"v": None}

            class _Frame:
                parent_frame = None
                url = ""

            class _Req:
                resource_type = "document"
                frame = _Frame()

            class R:
                request = _Req()

                async def fallback(self):
                    box["v"] = "allow"

                async def abort(self, *a):
                    box["v"] = "block"

            R.request.url = url
            return R(), box

        r, box = mock_route("https://app.hubspot.com/login")
        await s._doc_guard_route(r)
        assert box["v"] == "allow"  # app.hubspot.com matches app*.hubspot.com -- NOT a false block

        r, box = mock_route("https://login.hubspot-sso.example/oauth")
        await s._doc_guard_route(r)
        assert box["v"] == "block"  # off-list host refused

        assert any(b["host"] == "login.hubspot-sso.example" for b in s.scope_blocks())
        # cross-process: a fresh Session on the same profile reads the refusal log from disk
        s2 = Session.from_profile_dir(s.profile_dir)
        assert any(b["host"] == "login.hubspot-sso.example" for b in s2.scope_blocks())


@pytest.mark.asyncio
async def test_switch_page_and_close_page_accept_a_string_index(tmp_path, site):
    # the CLI passes a positional index as a string; switch_page/close_page must coerce it, not TypeError
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("sp", headless=True)
        await s.goto(site + "newtab_child.html")  # tab 0
        await s.new_page()                         # tab 1 (about:blank)
        await s.switch_page("1")
        assert (await s.evaluate("location.href")) == "about:blank"
        await s.switch_page("0")
        assert (await s.evaluate("location.href")).endswith("newtab_child.html")
        await s.close_page("1")  # string index must not TypeError


@pytest.mark.asyncio
async def test_actions_refuse_on_an_off_allowlist_page(tmp_path, site):
    # with set_allow on, no action may land on a page whose host is off-list (the wrong-tab OTP guard)
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("ag", headless=True)
        await s.goto(site + "secret_field.html")  # localhost, allowed (no allowlist yet)
        await s.set_allow("example.com")           # now localhost is OFF-list
        with pytest.raises(Exception, match="off the set_allow allowlist"):
            await s.fill("#phone", "x")            # a locator/typing action refuses
        with pytest.raises(Exception, match="off the set_allow allowlist"):
            await s.mouse_click(10, 10)            # a coordinate action refuses too
        with pytest.raises(Exception, match="off the set_allow allowlist"):
            await s.keyboard_type("x")             # a key action refuses too


@pytest.mark.asyncio
async def test_goto_opens_a_fresh_tab_instead_of_driving_an_off_allowlist_tab(tmp_path):
    import http.server
    import threading
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=_FIX)
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_port
    try:
        async with Pool(base_dir=str(tmp_path)) as p:
            s = await p.create("gr", headless=True)
            await s.goto(f"http://127.0.0.1:{port}/newtab_child.html")   # off-list-to-be tab (no allowlist yet)
            await s.set_allow("localhost")                               # 127.0.0.1 now off-list
            await s.goto(f"http://localhost:{port}/secret_field.html")   # allowed; must NOT drive the 127.0.0.1 tab
            assert "localhost" in (await s.evaluate("location.hostname"))  # active page is a fresh localhost tab
            urls = [pg.url for pg in s._pages if not pg.is_closed()]
            assert any("127.0.0.1" in u and "newtab_child" in u for u in urls)  # off-list tab untouched
            assert any("localhost" in u and "secret_field" in u for u in urls)  # fresh tab for the goto
    finally:
        srv.shutdown()


def test_retry_on_disconnect_does_not_rerun_a_non_idempotent_action():
    # a click/submit whose first attempt may have dispatched must NOT be re-run on a disconnect (that is how
    # braze_inc got 3 accounts); retry=False recovers the connection but runs the body exactly once
    from hutch.session import _retry_on_disconnect
    from hutch import driver as _driver
    _Closed = _driver.TARGET_CLOSED[0]  # TARGET_CLOSED is a tuple of the playwright/patchright classes

    noidem, idem = [], []

    class Fake:
        name = "t"

        async def _recover_page(self):
            return True

        @_retry_on_disconnect(retry=False)
        async def submit(self):
            noidem.append(1)
            raise _Closed("Target page, context or browser has been closed")

        @_retry_on_disconnect  # default retry=True (idempotent)
        async def read(self):
            idem.append(1)
            raise _Closed("Target page, context or browser has been closed")

    f = Fake()
    with pytest.raises(Exception):
        asyncio.run(f.submit())
    assert len(noidem) == 1  # non-idempotent: ran ONCE, never re-dispatched
    with pytest.raises(Exception):
        asyncio.run(f.read())
    assert len(idem) == 2    # idempotent default: ran twice (once + one retry)


@pytest.mark.asyncio
async def test_click_dispatches_exactly_once(tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("cc", headless=True)
        await s.goto(site + "click_count.html")
        await s.click("#submit")
        assert await s.evaluate("window.__count") == 1  # no double dispatch (the re-click fallback is gone)
        s.humanize = True
        await s.click("#submit")
        assert await s.evaluate("window.__count") == 2  # one more, not two


@pytest.mark.asyncio
async def test_text_output_redacts_a_reformatted_phone(tmp_path, site, monkeypatch):
    # evaluate/inner_text must redact a phone the page renders reformatted (the exact-value redact misses it),
    # but must NOT mask a 6-digit OTP the worker needs
    monkeypatch.setenv("HUTCH_SECRETS", str(tmp_path / "secrets.json"))
    from hutch import secrets as _secrets
    _secrets.set_secret("phone_pii", "915550100100", ["localhost"])
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("tr", headless=True)
        await s.goto(site + "phone_text.html")
        shown = await s.evaluate("document.getElementById('shown').textContent")
        assert "55501" not in shown and "00100" not in shown and "[masked]" in shown  # reformatted phone gone
        otp = await s.evaluate("document.getElementById('otp').textContent")
        assert "543210" in otp  # a 6-digit OTP stays visible to the worker
        assert "55501" not in (await s.inner_text("#shown"))  # inner_text redacts it too


@pytest.mark.asyncio
async def test_wait_for_response_returns_a_bounded_body(tmp_path, site):
    # wall-capture: wait_for_response can also return a bounded, redacted body (the submit's verdict)
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("wr", headless=True)
        await s.goto(site + "fetcher.html")
        resp, _ = await asyncio.gather(
            s.wait_for_response("**/api_echo.json*", body=1024),
            s.evaluate("void fetch('api_echo.json?1')"),
        )
        assert resp["status"] == 200
        assert "hello-body-123" in resp["body"] and resp["body_truncated"] is False
        resp2, _ = await asyncio.gather(
            s.wait_for_response("**/api_echo.json*", body=5),
            s.evaluate("void fetch('api_echo.json?2')"),
        )
        assert len(resp2["body"]) == 5 and resp2["body_truncated"] is True  # bounded


@pytest.mark.asyncio
async def test_goto_reuses_a_non_web_tab_instead_of_spawning_duplicates(tmp_path):
    # the 0.42.10 regression: a non-web active page (chrome-error/newtab, host "chromewebdata"/"newtab")
    # was treated as off-list, so goto opened a new tab every time; it must navigate the agent's own tab
    import http.server
    import threading
    from hutch.session import _is_web
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=_FIX)
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_port
    try:
        async with Pool(base_dir=str(tmp_path)) as p:
            s = await p.create("dup", headless=True)
            await s.set_allow("localhost")                      # factory always sets an allowlist
            try:
                await s.goto(f"http://127.0.0.1:{port}/newtab_child.html")  # off-list -> blocked -> chrome-error page
            except Exception:
                pass
            for _ in range(50):  # let the blocked nav settle onto chrome-error (a warm newtab is already settled)
                live = [pg for pg in s._pages if not pg.is_closed()]
                if live and live[0].url.startswith("chrome-error"):
                    break
                await asyncio.sleep(0.1)
            for _ in range(3):
                await s.goto(f"http://localhost:{port}/newtab_child.html")  # allowed; must REUSE the tab
            tabs = [pg for pg in s._pages if not pg.is_closed() and _is_web(pg)]
            assert len(tabs) == 1  # one working tab, not a duplicate per goto
    finally:
        srv.shutdown()


@pytest.mark.asyncio
async def test_fill_raises_without_leaking_the_value_when_a_field_stays_empty(tmp_path, site):
    # a controlled input that drops every set must fail LOUD, never silently -- and never echo the value
    secret = "topsecretvalue99"
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("fe", headless=True)
        await s.goto(site + "revert_empty.html")
        with pytest.raises(RuntimeError) as ei:
            await s.fill("#f", secret)
        msg = str(ei.value)
        assert "empty" in msg and secret not in msg


@pytest.mark.asyncio
async def test_native_set_fills_a_controlled_input_and_fires_events(tmp_path, site):
    # the last-resort fallback: native prototype setter + input/change events (what React commits)
    from hutch.session import _ref
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("ns", headless=True)
        await s.goto(site + "native_input.html")
        await s._native_set(s._active_page(), _ref("#f"), "hello-native")
        val = await s.evaluate("document.getElementById('f').value")
        fired = await s.evaluate("window.__events.join(',')")
        assert val == "hello-native" and "input" in fired and "change" in fired


@pytest.mark.asyncio
async def test_coord_point_confirms_the_centre_and_detects_an_overlay(tmp_path, site):
    # the coordinate-primary click confirms the centre with elementFromPoint, so an overlay is never mis-clicked
    from hutch.session import _ref, _PROXY_POINT_JS
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("cp", headless=True)
        await s.goto(site + "overlay_button.html")
        page = s._active_page()
        covered = await page.eval_on_selector(_ref("#b"), _PROXY_POINT_JS)
        assert covered["hit"] is False  # overlay sits over the button centre -> not confirmed
        await s.evaluate("document.getElementById('ov').remove()")
        clear = await page.eval_on_selector(_ref("#b"), _PROXY_POINT_JS)
        assert clear["hit"] is True  # centre now lands on the button -> confirmed
        await s.click("#b")
        assert await s.evaluate("window.__c") == 1  # single coordinate dispatch fired the handler once


@pytest.mark.asyncio
async def test_capture_failure_masks_the_submitted_password_and_stays_capped(tmp_path, site):
    # the wall-capture bundle must never leak a credential and must stay cheap in a worker's context
    import json
    from hutch import secrets as _secrets
    _secrets.set_secret("pw", "STOREDPW123", ["localhost"])
    async with Pool(base_dir=str(tmp_path)) as p:
        s = await p.create("wc", headless=True)
        await s.goto(site + "submit_form.html")
        await s.click("#go")
        await asyncio.sleep(0.5)  # let the POST be captured
        bundle = await s.capture_failure()
        blob = json.dumps(bundle)
        assert "STOREDPW123" not in blob  # the stored password never surfaces
        assert bundle["submit"]["method"] == "POST" and "[masked]" in bundle["submit"]["req_body"]
        assert "cookie" not in {k.lower() for k in bundle["submit"]["req_headers"]}  # no credential headers
        assert any("CAPTCHA" in t for t in bundle["toasts"])  # the inline error is surfaced for diagnosis
        assert len(blob) <= 4096  # capped
