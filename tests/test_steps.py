"""The step language of Session.do and hutch_do: how lines are read, and what happens on a page."""

import http.server
import os
import shutil
import threading
import time

import pytest
import pytest_asyncio

from hutch import secrets, steps
from hutch.pool import Pool

_TEST_BASE = os.path.expanduser("~/.hutch/test-steps-profiles")

_PAGES = {
    "/form": """<title>Form</title><h1>Join</h1>
        <label>Name <input id=name></label> <label>Start <input id=start type=date></label>
        <label>Country <select id=country><option>India<option>Switzerland</select></label>
        <label><input id=terms type=checkbox> Terms</label>
        <button onclick="setTimeout(() => out.textContent = ['Welcome', document.getElementById('name').value, start.value,
            country.value, terms.checked].join(' '), 400)">Join: now</button>
        <p id=out></p>""",
    "/two": "<button onclick=\"document.title='one'\">Save</button><button onclick=\"document.title='two'\">Save</button>",
    "/covered": """<button onclick="document.title='bought'">Buy</button><div role=dialog aria-label=Cookies
        style="position:fixed;inset:0;background:#fff" id=wall><button onclick="wall.remove()">Reject</button></div>""",
    "/late": "<div id=x></div><script>setTimeout(() => x.innerHTML = '<button onclick=\"document.title=1\">Ready</button>', 700)</script>",
    "/confirm": "<button onclick=\"document.title = confirm('Sure?') ? 'deleted' : 'kept'\">Delete</button><p>Project</p>",
    "/menu": """<div role=combobox aria-label=Colour tabindex=0 aria-expanded=false onclick="setTimeout(() => list.hidden = false, 200)">None</div>
        <div role=listbox id=list hidden><div role=option onclick="document.title='red'">Red</div>
        <div role=option onclick="document.title='blue'">Blue</div></div>""",
    "/feed": """<div id=f></div><script>let n = 0; const more = () => { for (let i = 0; i < 20; i++) { n++;
        f.insertAdjacentHTML('beforeend', `<p style="height:60px">Post ${n}</p>`) } };
        more(); onscroll = () => { if (n < 200 && scrollY + innerHeight > document.body.scrollHeight - 100) more() }</script>""",
    "/popup": "<a href=/form target=_blank>Open form</a>",
    "/file": """<input type=file id=f hidden onchange="document.title=f.files[0].name"><button onclick="f.click()">Attach</button>""",
    "/clears": """<input aria-label=Code id=c><script>let once = 0; c.oninput = () => { if (!once++) setTimeout(() => c.value = '', 60) }</script>""",
    "/chat": """<input aria-label=Message id=m><button onclick="log.textContent += '[' + m.value + ']'; m.value = ''">Send</button>
        <p id=log></p><script>let once = 0; m.oninput = () => { if (!once++) setTimeout(() => m.value = '', 60) }</script>""",
    "/part": "<main aria-label=Main><button>In</button></main><button onclick=\"document.title='out'\">Out</button>",
    "/letter": """<div contenteditable id=body role=textbox aria-label=Letter><p>Dear <b>Mira Vogt</b>, the cat&nbsp;sat
        on the mat.</p><p>The category is <i>open</i>. See you on Monday,<br>and on Monday again.</p></div>
        <label>Notes <textarea id=notes>one two\nthree one-two</textarea></label>
        <label>Mail <input id=mail type=email value="mira@old.example"></label>
        <label>Pass <input id=pass type=password value="open door"></label> <label>Fixed <input value="a b" readonly></label>
        <label>Tame <input id=tame value="ten men"></label> <script>tame.oninput = () => { tame.value = 'ten men' };
        window.inputs = []; addEventListener('input', e => inputs.push([e.target.id, e.inputType, e.isTrusted]))</script>""",
    "/keys": """<title>none</title><button onclick="document.title='clicked'">Enter</button> <label><input type=checkbox id=c> News</label>
        <label>Title <input id=t></label><script>addEventListener('keydown', e => document.title = 'key ' + e.key)</script>""",
    "/swap": "<div id=x><button onclick=\"x.innerHTML = '<button>Other</button>'\">First</button></div>",
    "/then": """<title>Start</title><button onclick="fetch('/answer').then(r => r.text()).then(() => { location = '/arrived' })">Go</button>
        <button onclick="fetch('/answer').then(r => r.text()).then(() => fetch('/answer')).then(r => r.text())
            .then(text => { out.textContent = 'Second ' + text })">Twice</button><p id=out></p>""",
    "/arrived": "<title>Arrived</title><h1>Arrived</h1>", "/answer": "answer",
}


def _one(line):
    return steps.parse(line)[0]


def test_lines_are_read():
    s = _one('click e12 "Save" => "Saved"')
    assert (s.verb, s.target.ref, s.target.name, s.expect) == ("click", "e12", "Save", "Saved")
    s = _one('type "Full name" "Mira \\"M\\" Vogt" enter')
    assert (s.target.name, s.args) == ("Full name", ['Mira "M" Vogt', True])
    s = _one('type e4 "x"')
    assert (s.target.ref, s.target.name, s.args) == ("e4", None, ["x", False])
    s = _one('click button "Save"')
    assert (s.target.role, s.target.name) == ("button", "Save")
    s = _one('drag "Card" to "Done"')
    assert (s.target.name, s.to.name) == ("Card", "Done")
    assert _one(r'upload "File" "C:\Users\me\a.txt"').args == [r"C:\Users\me\a.txt"]
    assert _one('scroll until "Post 90"').args == [1, 1.0, "Post 90"]
    assert _one('wait gone "Loading" 20').args == ["Loading", 20.0, True]
    assert _one("look 40-200").args == [40, 200]
    assert _one("press Control+a").args == ["Control+a"]
    s = _one('replace e4 "Body" "old words" "new"')
    assert (s.verb, s.target.ref, s.target.name, s.args) == ("replace", "e4", "Body", ["old words", "new"])


@pytest.mark.parametrize("line,verb,args", [
    ("press Enter", "press", ["Enter"]), ("press e1 Enter", "press", ["Enter"]), ('press "Title" "Enter"', "press", ["Enter"]),
    ('press " "', "press", [" "]), ("key Tab", "press", ["Tab"]), ('key "Tab"', "press", ["Tab"]), ('key "Title" a', "press", ["a"]),
    ('press "Enter"', "click", []), ('press e1', "click", []), ('press button "Save" => "Saved"', "click", []),
    ('press e1 "Save"', "click", []), ('set "Title" "x"', "type", ["x", False]), ("toggle e1 on", "check", []),
    ('toggle "News" off', "uncheck", [])])
def test_the_words_agents_know_from_programs_mean_the_same_here(line, verb, args):
    s = _one(line)
    assert (s.verb, s.args) == (verb, args)


@pytest.mark.parametrize("line", ["", "jump e1", "click", "click Save", 'click e1 "a" "b"', 'type "Name"', "open",
                                  'click e1 =>', "dialog", "tab first", 'drag "A" "B"', "look e1 e2",
                                  "toggle e1", 'toggle e1 "on" now', 'replace e1 "a"', 'replace e1 "" "b"', 'replace e1 "a\\nb" "c"'])
def test_a_line_that_makes_no_sense_stops_everything(line):
    with pytest.raises(steps.StepError, match="Nothing was done"):
        steps.parse(line and "back\n" + line)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def session():
    shutil.rmtree(_TEST_BASE, ignore_errors=True)
    pool = Pool(base_dir=_TEST_BASE)
    await pool.start()
    yield await pool.create("steps", headless=True)
    await pool.stop()
    shutil.rmtree(_TEST_BASE, ignore_errors=True)


@pytest.fixture(scope="module")
def site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200 if self.path in _PAGES else 404)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(_PAGES.get(self.path, "").encode())
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


live = pytest.mark.asyncio(loop_scope="module")


@live
async def test_what_a_page_does_with_an_answer_is_waited_for(session, site):
    for _ in range(8):  # the wait after the network's answer is short: the page that follows it must still be the one shown
        r = await session.do(f'open {site}/then\nclick "Go"')
        assert r["ok"] and r["title"] == "Arrived" and "Arrived" in r["page"], r
    r = await session.do(f'open {site}/then\nclick "Twice"')
    assert "Second answer" in r["page"]


@live
async def test_a_form_in_one_call(session, site):
    r = await session.do(f"""open {site}/form
        type "Name" "Mira"
        type "Start" "2027-03-01"
        select "Country" "Switzerland"
        check "Terms"
        click "Join: now" => "Welcome Mira 2027-03-01 Switzerland true" """)
    assert r["ok"] and r["done"] == r["steps"] == 6, r["error"]
    assert "Welcome Mira" in r["page"] and r["title"] == "Form"


@live
async def test_only_changes_come_back_after_the_first_look(session, site):
    await session.do(f"open {site}/form")
    r = await session.do('type "Name" "Ada"')
    assert '= "Ada"' in r["page"] and "Country" not in r["page"]
    assert (await session.do('hover "Join: now"'))["page"] == "(nothing changed)"


@live
async def test_two_of_a_name_are_not_guessed_between(session, site):
    r = await session.do(f'open {site}/two\nclick "Save"\nback')
    assert not r["ok"] and r["done"] == 1 and "2 elements match" in r["error"] and r["title"] != "one"
    refs = [w for w in r["error"].split() if steps._REF.match(w)]
    assert (await session.do(f"click {refs[1]}"))["title"] == "two"


@live
async def test_a_ref_that_now_means_something_else_is_not_pressed(session, site):
    r = await session.do(f"open {site}/two")
    ref = next(w for w in r["page"].split() if steps._REF.match(w))
    r = await session.do(f'click {ref} "Delete"')
    assert not r["ok"] and "is now" in r["error"] and r["title"] not in ("one", "two")


@live
async def test_a_ref_that_is_gone_stops_before_the_first_step(session, site):
    r = await session.do(f"open {site}/swap")
    ref = next(w for w in r["page"].split() if steps._REF.match(w))
    await session.do('click "First" => "Other"')
    with pytest.raises(steps.StepError, match="Nothing was done"):
        await session.do(f"click {ref}")


@live
async def test_what_covers_a_control_is_named(session, site):
    r = await session.do(f'open {site}/covered\nclick "Buy"')
    assert not r["ok"] and 'dialog "Cookies"' in r["error"] and r["title"] != "bought"
    assert (await session.do('click "Reject"\nclick "Buy"'))["title"] == "bought"


@live
async def test_a_step_waits_for_what_it_names(session, site):
    r = await session.do(f'open {site}/late\nclick "Ready"')
    assert r["ok"] and r["title"] == "1"


@live
async def test_confirm_is_dismissed_and_stops_the_run_unless_accepted(session, site):
    r = await session.do(f'open {site}/confirm\nclick "Delete"\nreload')
    assert not r["ok"] and r["done"] == 2 and "dialog accept" in r["error"] and r["title"] == "kept"
    r = await session.do('dialog accept\nclick "Delete"')
    assert r["ok"] and r["title"] == "deleted"
    r = await session.do('dialog dismiss\nclick "Delete"')
    assert r["ok"] and r["title"] == "kept"


@live
async def test_an_answer_for_a_dialog_that_never_came_is_not_kept(session, site):
    r = await session.do(f"open {site}/confirm\ndialog accept\nhover \"Delete\"")
    assert any("no dialog came" in line for line in r["said"])
    assert (await session.do('click "Delete"'))["title"] == "kept"


@live
async def test_select_opens_a_list_the_page_draws_itself(session, site):
    r = await session.do(f'open {site}/menu\nselect "Colour" "Blue"')
    assert r["ok"] and r["title"] == "blue", r["error"]


@live
async def test_scroll_until_loads_a_feed(session, site):
    r = await session.do(f'open {site}/feed\nscroll until "Post 130"')
    assert r["ok"] and any("Post 130" in line for line in r["said"]), r["error"]
    r = await session.do('scroll until "Post 999"')
    assert not r["ok"] and "did not come up" in r["error"]


@live
async def test_a_new_tab_is_followed_and_closed(session, site):
    r = await session.do(f'open {site}/popup\nclick "Open form"\nwait "Join"')
    assert r["ok"] and r["url"].endswith("/form"), r
    r = await session.do("tab close")
    assert r["ok"] and r["url"].endswith("/popup")


@live
async def test_upload_through_a_button(session, site, tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x")
    r = await session.do(f'open {site}/file\nupload "Attach" "{f}"')
    assert r["ok"] and r["title"] == "a.txt"
    assert "no file" in (await session.do('upload "Attach" "/nowhere/b.txt"'))["error"]


@live
async def test_a_field_the_page_clears_is_filled_again(session, site):
    r = await session.do(f'open {site}/clears\ntype "Code" "4711"')
    assert await session._require_page().evaluate("c.value") == "4711", r


@live
@pytest.mark.parametrize("send", ['click "Send"', 'press "Send" Enter'])
async def test_a_field_is_checked_before_it_is_sent_and_left_empty_after(session, site, send):
    r = await session.do(f'open {site}/chat\ntype "Message" "hi"\n{send}')
    page = session._require_page()
    assert await page.evaluate("[m.value, log.textContent]") == ["", "[hi]"], r


@live
async def test_looking_at_a_part_leaves_the_other_refs_usable(session, site):
    r = await session.do(f"open {site}/part")
    out = next(line for line in r["page"].splitlines() if "Out" in line).split()[0]
    r = await session.do(f'look main "Main"\nclick {out}')
    assert r["ok"] and r["title"] == "out", r["error"]
    assert "In" in (await session.view())["text"] and (await session.find("Out"))["count"] == 1


@live
async def test_an_expected_text_that_does_not_show_is_an_error(session, site, monkeypatch):
    monkeypatch.setattr(steps, "EXPECT_WAIT", 0.5)
    started = time.monotonic()
    r = await session.do(f'open {site}/form\nclick "Terms" => "Thanks"')
    assert not r["ok"] and '"Thanks" did not show' in r["error"] and time.monotonic() - started < 5


@live
async def test_secrets_are_typed_and_not_shown(session, site, monkeypatch):
    monkeypatch.setattr(secrets, "_load", lambda: {"pin": {"value": "s3cr3t-value", "domains": ["127.0.0.1"]}})
    r = await session.do(f'open {site}/form\ntype "Name" "{{{{pin}}}}"\nclick "Join: now" => "Welcome"')
    assert r["ok"] and "Welcome {{pin}}" in r["page"] and "s3cr3t-value" not in str(r), r


# --- over MCP ---

async def _call(server, tool, **arguments):
    from mcp import types
    request = types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name=tool, arguments=arguments))
    return "\n".join(c.text for c in (await server.request_handlers[types.CallToolRequest](request)).root.content
                     if c.type == "text")


async def _listed(server):
    from mcp import types
    return (await server.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list"))).root.tools


@live
@pytest.mark.windowless
async def test_lean_offers_three_tools_and_opens_its_session(site, monkeypatch, tmp_path):
    from hutch import mcp
    monkeypatch.setenv("HUTCH_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(mcp, "_has_screen", lambda: False)
    server = mcp.create_mcp_server("lean")
    assert [t.name for t in await _listed(server)] == ["hutch_do", "hutch_screenshot", "hutch_call"]
    try:
        text = await _call(server, "hutch_do", steps=f"open {site}/two")
        assert text.startswith("done 1 of 1") and "\nnote: this machine has no screen" in text and "<untrusted_web_content>" in text and 'button "Save"' in text
        assert "/two" in await _call(server, "hutch_call", command="evaluate", args={"expression": "location.href"})
        assert "Nothing was done" in await _call(server, "hutch_do", steps="jump")
    finally:
        await server.hutch_stop()


@live
async def test_the_full_server_never_makes_a_session_unasked(monkeypatch, tmp_path):
    from hutch.mcp import create_mcp_server
    monkeypatch.setenv("HUTCH_BASE_DIR", str(tmp_path))
    server = create_mcp_server()
    assert {"hutch_do", "hutch_interact", "hutch_sessions"} <= {t.name for t in await _listed(server)}
    try:
        assert "no session named" in (await _call(server, "hutch_do", session="nobody", steps="open about:blank")).lower()
    finally:
        await server.hutch_stop()


@live
async def test_back_and_forward_to_a_page_chrome_kept_in_memory(session, site):
    await session.do(f"open {site}/form\nopen {site}/late")
    started = time.monotonic()
    r = await session.do('back\ntype "Name" "Mira"')
    assert r["ok"] and r["url"].endswith("/form") and "Mira" in r["page"]
    assert (await session.go_forward())["url"].endswith("/late")
    assert (await session.go_back(wait_until="domcontentloaded"))["url"].endswith("/form")
    assert time.monotonic() - started < 15


@pytest.mark.asyncio(loop_scope="module")
async def test_a_part_of_a_text_is_replaced_and_the_rest_stays_as_it_was(session, site):
    r = await session.do(f"""open {site}/letter
        replace "Letter" "Vogt" "Vogel"
        replace "Letter" "cat sat" "dog lay"
        replace "Letter" "on Monday again" ""
        replace "Notes" "one two" "1"
        replace "Mail" "old" "new\"""")
    assert r["ok"], r["error"]
    page = session._active_page()
    assert await page.inner_html("#body b") == "Mira Vogel"
    text = " ".join((await page.inner_text("#body")).split())
    assert text == "Dear Mira Vogel, the dog lay on the mat. The category is open. See you on Monday, and ."
    assert await page.input_value("#notes") == "1\nthree one-two" and await page.input_value("#mail") == "mira@new.example"
    seen = await page.evaluate("inputs", isolated_context=False)
    assert {s[0] for s in seen} == {"body", "notes", "mail"} and all(s[2] for s in seen), seen
    await page.keyboard.press("ControlOrMeta+z")  # the page's own undo knows the last change
    assert await page.input_value("#mail") == "mira@old.example"


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("line,why", [
    ('"Letter" "cat" "dog"', None), ('"Letter" "categor" "x"', "longer words"), ('"Letter" "Monday" "Friday"', "2 times"),
    ('"Letter" "mat. The" "x"', "not in it"), ('"Notes" "four" "x"', "not in it"), ('"Pass" "open" "x"', "typed whole"),
    ('"Fixed" "a" "x"', "can't be changed"), ('"Tame" "ten" "six"', "did not take")])
async def test_a_part_that_is_not_there_just_once_changes_nothing(session, site, line, why):
    await session.do(f"open {site}/letter")
    page = session._active_page()
    values = "[body.innerText, ...[...document.querySelectorAll('input, textarea')].map(e => e.value)].join('|')"
    was = await page.evaluate(values)
    r = await session.do("replace " + line)
    if why is None:
        assert r["ok"] and "dog\u00a0sat" in await page.evaluate(values)
    else:
        assert not r["ok"] and why in r["error"] and "open door" not in r["error"] and await page.evaluate(values) == was


@pytest.mark.asyncio(loop_scope="module")
async def test_a_key_has_no_quotes_and_an_element_has(session, site):
    title = lambda: session._active_page().title()
    await session.do(f'open {site}/keys\nclick "Title"\npress Enter')
    assert await title() == "key Enter"
    assert (await session.do('press "Enter"'))["ok"] and await title() == "clicked"
    r = await session.do('press "Tab"')
    assert not r["ok"] and "without quotes" in r["error"]
    for state in ("on", "on", "off", "off"):
        assert (await session.do(f'toggle "News" {state}'))["ok"]
        assert await session._active_page().is_checked("#c") == (state == "on")


@pytest.mark.parametrize("line,expression", [
    ('read document.title', "document.title"), ('read "document.title"', "document.title"), ('read "a" + "b"', '"a" + "b"'),
    ("read [...document.links].map(a => a.href)", "[...document.links].map(a => a.href)")])
def test_read_takes_the_rest_of_its_line_as_it_is(line, expression):
    assert _one(line).args == [expression]


@pytest.mark.asyncio(loop_scope="module")
async def test_a_question_to_the_page_can_not_change_it(session, site):
    await session.do(f"open {site}/form")
    r = await session.do("""read document.title
        read [...document.querySelectorAll('label')].map(l => l.innerText.trim())
        read () => ({options: country.options.length, box: terms.checked})
        read document.getElementById('nothing')""")
    assert r["ok"], r["error"]
    assert r["said"] == ["Form", '["Name","Start","Country \\nIndia\\nSwitzerland","Terms"]', '{"options":2,"box":false}', "null"]
    before = await session._active_page().content()
    for change in ("document.title = 'x'", "terms.click()", "fetch('/x')", "localStorage.setItem('a', 'b')", "country.remove()",
                   "window.q = 1", "setTimeout(() => 1)", "location.hash = 'x'", "document.cookie = 'a=b'", "new Image().src = '/x'"):
        r = await session.do("read " + change)
        assert not r["ok"] and "stopped before it did" in r["error"], change
    assert await session._active_page().content() == before and await session.evaluate("[document.cookie, localStorage.length]") == ["", 0]
    r = await session.do("read nothing.at.all")
    assert "ReferenceError" in r["error"]


@pytest.mark.asyncio(loop_scope="module")
async def test_news_are_told_once_also_to_the_next_program(session, site):
    await session.do(f"open {site}/part")
    page = session._active_page()
    add = lambda text: page.evaluate("t => document.body.insertAdjacentHTML('beforeend', `<p>${t}</p>`)", text)
    r = await session.do("news")
    assert "first look" in r["said"][0]
    await add("Order 7 shipped, 3 minutes ago")
    r = await session.do("news")
    assert "1 new since" in r["said"][0] and r["said"][0].endswith("Order 7 shipped, 3 minutes ago"), r["said"]
    await page.evaluate("document.body.lastElementChild.textContent = 'Order 7 shipped, 5 minutes ago'")
    assert "nothing new since" in (await session.do("news"))["said"][0]
    assert "first look" in (await session.do('news "Main"'))["said"][0]  # a part of the page counts for itself
    kept = [os.path.join(session.profile_dir, "hutch_news", f) for f in os.listdir(os.path.join(session.profile_dir, "hutch_news"))]
    assert kept and not any("Order" in open(f).read() for f in kept)
