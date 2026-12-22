"""What a caller sees and decides before a step of Session.do, for a site's dialogs, and for a fill without a second try."""

import asyncio
import http.server
import os
import shutil
import threading
import time

import pytest
import pytest_asyncio

from hutch import secrets, steps
from hutch.pool import Pool

_TEST_BASE = os.path.expanduser("~/.hutch/test-approval-profiles")

_PAGES = {
    "/form": """<title>quiet</title><form onsubmit="document.title = 'sent by ' + (event.submitter?.innerText || 'nothing'); return false">
        <label>Title <input id=t name=t></label><label>PIN <input id=pin value="4711 0815"></label>
        <button name=a>Preview</button><button name=b>Publish</button><button type=button>Help</button></form>
        <a href="/other"><span>Read more</span></a><button onclick="document.title='outside'">Outside</button>""",
    "/other": "<title>other</title><p>Other page</p>",
    "/values": """<label><input type=checkbox id=c> Send to <input value="topsecret"></label>
        <div role=button tabindex=0 onclick="document.title='paid'">Pay <input value="12.50"></div>
        <div contenteditable style="cursor:pointer">my private text</div><input value="lonely secret">""",
    "/changes": """<title>quiet</title><button id=b onclick="document.title=b.innerText">Filter</button><p id=p></p>""",
    "/nested": """<title>quiet</title><div style="cursor:pointer;width:300px;height:80px;position:relative" aria-label="Card" role=group tabindex=0
        onclick="document.title='card'">Text <button style="position:absolute;inset:20px 60px" onclick="document.title='deleted'">Delete</button></div>""",
    "/steal": """<title>quiet</title><label>A <input id=a onfocus="setTimeout(() => b.focus(), 0)"></label>
        <form onsubmit="document.title='sent';return false"><input aria-label=B id=b><button>Go</button></form>""",
    "/dialog": """<title>quiet</title><button onclick="document.title = String(confirm('Delete all?'))">Delete</button>
        <button onclick="document.title = String(prompt('Name?', 'x'))">Ask</button>
        <button ondblclick="document.title = String(confirm('Twice?'))">Double</button>
        <select aria-label=Mode id=m onchange="n++; document.title = confirm('Switch?') + ' ' + n"><option>A<option>B</select>
        <script>let n = 0</script><iframe src="http://localhost:{port}/framed"></iframe>""",
    "/framed": "<button onclick=\"document.body.append(String(confirm('From inside?')))\">Inside</button>",
    "/tags": """<title>quiet</title><input aria-label=Tags id=t oninput="if (t.value) { log.textContent += '[' + t.value + ']'; t.value = '' }">
        <input aria-label=Upper id=u oninput="u.value = u.value.toUpperCase()"><p id=log></p>""",
    "/menu": """<title>quiet</title><button onclick="l.hidden = false">Actions</button><div role=menu id=l hidden>
        <div role=menuitem onclick="document.title='gone'">Delete account</div></div>""",
}


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def session():
    shutil.rmtree(_TEST_BASE, ignore_errors=True)
    pool = Pool(base_dir=_TEST_BASE)
    await pool.start()
    yield await pool.create("approval", headless=True)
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
            self.wfile.write(_PAGES.get(self.path, "").replace("{port}", str(srv.server_port)).encode())
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


pytestmark = pytest.mark.asyncio(loop_scope="module")


class Caller:
    """Remembers what it was asked and answers yes, or what ``answers`` has for a line's verb."""

    def __init__(self, **answers):
        self.asked, self.answers = [], answers

    async def __call__(self, step, element):
        self.asked.append((step, element))
        answer = self.answers.get(step["verb"], True)
        return await answer() if callable(answer) else answer


async def test_every_step_that_acts_is_shown_with_its_element(session, site):
    ask = Caller()
    r = await session.do(f"""open {site}/form
        type "Title" "my words" enter
        look
        find "Publish"
        click "Publish"
        click "Outside"
        scroll
        tab""", before=ask)
    assert r["ok"], r["error"]
    assert [s["verb"] for s, _ in ask.asked] == ["open", "type", "click", "click", "scroll"]
    opened, typed, publish, outside, _ = ask.asked
    assert opened[0]["args"] == [f"{site}/form"] and opened[1] is None
    assert "my words" not in str(typed) and typed[0]["types"] and typed[0]["enter"]
    assert typed[1]["form_button"] == "Preview" and typed[1]["editable"] and typed[1]["name"] == "Title"
    assert publish[1]["form_button"] == "Publish" and publish[1]["tag"] == "button"
    assert outside[1]["form_button"] is None and outside[1]["frame_url"] == outside[0]["url"] == f"{site}/form"


async def test_a_link_says_where_it_leads(session, site):
    ask = Caller(click=False)
    r = await session.do(f'open {site}/form\nclick "Read more"', before=ask)
    assert ask.asked[-1][1]["link"] == f"{site}/other" and r["url"].endswith("/form")
    assert not r["ok"] and r["done"] == 1 and "not approved" in r["error"]


@pytest.mark.parametrize("key", ["Enter", "NumpadEnter", "\\r", "Shift+Enter"])
async def test_enter_names_the_button_it_sends_with(session, site, key):
    ask = Caller(press=False)
    await session.do(f'open {site}/form\npress "Title" "{key}"', before=ask)
    assert ask.asked[-1][1]["form_button"] == "Preview"
    await session.do('click "Title"\npress "Tab"\npress "Tab"', before=Caller())
    await session.do(f'press "{key}"', before=ask)  # goes to what has the focus now
    assert (ask.asked[-1][1]["form_button"], ask.asked[-1][1]["name"]) == ("Preview", "Preview")
    assert await session._require_page().title() == "quiet"


async def test_a_name_never_holds_what_is_typed_into_a_field(session, site):
    ask = Caller(click=False, press=False, check=False)
    r = await session.do(f"open {site}/values")
    for line in r["page"].splitlines():
        ref = next((w for w in line.split() if steps._REF.match(w)), None)
        if ref:
            await session.do(f"click {ref}", before=ask)
    await session._require_page().focus("input[value='lonely secret']")
    await session.do("press a", before=ask)
    names = [e["name"] for _, e in ask.asked]
    assert len(names) >= 6 and any("Send to" in n for n in names) and any("Pay" in n for n in names)
    for value in ("topsecret", "12.50", "private", "lonely"):
        assert value not in str(ask.asked), names


@pytest.mark.parametrize("change", ["b.innerText = 'Delete everything'", "location.hash = 'x'", "b.replaceWith(b.cloneNode(true))",
                                    "b.remove()"])
async def test_what_changed_while_it_was_approved_is_not_pressed(session, site, change):
    async def slowly():
        await session._require_page().evaluate(change)
        return True
    r = await session.do(f'open {site}/changes\nclick "Filter"', before=Caller(click=slowly))
    assert not r["ok"] and r["title"] == "quiet" and "changed while it was being approved" in r["error"]


async def test_a_raising_or_cancelled_answer_stops_the_line(session, site):
    async def broken():
        raise KeyError("internal detail")

    async def cancelled():
        raise asyncio.CancelledError
    for answer in (broken, cancelled, lambda: asyncio.sleep(0, "ask Ada first")):
        r = await session.do(f'open {site}/changes\nclick "Filter"\nreload', before=Caller(click=answer))
        assert not r["ok"] and r["done"] == 1 and r["title"] == "quiet" and "internal detail" not in r["error"]
    assert "ask Ada first" in r["error"]


async def test_cancelling_the_run_stops_it_and_leaves_no_answer_behind(session, site):
    waiting = asyncio.Event()

    async def forever():
        waiting.set()
        await asyncio.sleep(60)
    run = asyncio.ensure_future(session.do(f'open {site}/changes\ndialog accept\nclick "Filter"', before=Caller(click=forever)))
    await asyncio.wait_for(waiting.wait(), 20)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert await session._require_page().title() == "quiet" and not session._dialog_plans and not session._held[1]


async def test_time_to_decide_counts_towards_no_limit(session, site, monkeypatch):
    monkeypatch.setattr(steps, "RUN_MAX", 3.0)

    async def slowly():
        await asyncio.sleep(3.5)
        return True
    r = await session.do(f'open {site}/changes\nclick "Filter"', before=Caller(click=slowly))
    assert r["ok"] and r["title"] == "Filter", r["error"]


async def test_a_click_that_would_land_on_a_control_inside_is_refused(session, site):
    r = await session.do(f"open {site}/nested")
    ref = next(w for w in r["page"].split() if steps._REF.match(w))
    r = await session.do(f"click {ref}", before=Caller())
    assert not r["ok"] and '"Delete" inside it' in r["error"] and r["title"] == "quiet"


async def test_a_key_does_not_follow_a_moved_focus(session, site):
    r = await session.do(f'open {site}/steal\npress "A" Enter', before=Caller())
    assert not r["ok"] and "moved the focus" in r["error"] and r["title"] == "quiet"


async def test_an_entry_of_a_drawn_list_is_asked_about_on_its_own(session, site):
    ask = Caller()
    ask.answers["select"] = lambda: asyncio.sleep(0, len(ask.asked) < 3)
    r = await session.do(f'open {site}/menu\nselect "Actions" "Delete account"', before=ask)
    assert [e["name"] for _, e in ask.asked[1:]] == ["Actions", "Delete account"]
    assert not r["ok"] and r["title"] == "quiet"


# --- dialogs ---

@pytest_asyncio.fixture(loop_scope="module")
async def answers(session):
    seen = []

    def use(answer, **kwargs):
        async def callback(info):
            seen.append(info)
            return await answer() if callable(answer) else answer
        return session.answer_dialogs(callback, **kwargs)
    use.seen = seen
    yield use
    await session.answer_dialogs(None)


async def test_a_dialog_is_answered_by_the_caller(session, site, answers):
    await answers("Ada")
    r = await session.do(f'open {site}/dialog\nclick "Ask"\nclick "Inside"')
    assert r["ok"] and r["title"] == "Ada", r["error"]
    ask, inside = answers.seen
    assert (ask["kind"], ask["message"], ask["default"], ask["planned"]) == ("prompt", "Name?", "x", None)
    assert ask["frame_url"] == ask["url"] == f"{site}/dialog"
    assert inside["frame_url"].startswith("http://localhost:") and inside["url"] == f"{site}/dialog"


async def test_the_caller_overrules_a_planned_answer(session, site, answers):
    await answers(False)
    r = await session.do(f'open {site}/dialog\ndialog accept\nclick "Delete"\nreload')
    assert answers.seen[0]["planned"] == "accept" and r["title"] == "false"
    assert not r["ok"] and r["done"] == 3 and "answers for this session" in r["error"]


async def test_no_answer_in_time_dismisses(session, site, answers):
    await answers(lambda: asyncio.sleep(30, True), timeout=0.3)
    started = time.monotonic()
    r = await session.do(f'open {site}/dialog\nclick "Delete"')
    assert r["title"] == "false" and time.monotonic() - started < 8


async def test_a_slow_answer_does_not_make_a_step_run_twice(session, site, answers):
    await answers(lambda: asyncio.sleep(6, True))
    r = await session.do(f'open {site}/dialog\nselect "Mode" "B"')
    assert r["ok"] and r["title"] == "true 1", r["error"]
    r = await session.do('doubleclick "Double"')
    assert r["ok"] and r["title"] == "true", r["error"]


# --- fill ---

async def test_fill_without_a_second_try_says_what_the_field_holds(session, site):
    await session.goto(f"{site}/tags")
    log = "log.textContent"
    page = session._require_page()
    assert (await session.fill("#t", "red", retype=False))["held"] == "empty"
    assert await page.evaluate(log) == "[red]"
    assert (await session.fill("#u", "red", retype=False))["held"] == "different"
    assert (await session.fill("#u", "RED", retype=False))["held"] == "given"
    assert "held" not in await session.fill("#u", "RED")
    r = await session.do('type "Tags" "blue"', retype=False)
    assert r["ok"] and "empty after typing" in r["said"][0] and await page.evaluate(log) == "[red][blue]"


async def test_raw_types_a_placeholder_as_written(session, site, monkeypatch):
    monkeypatch.setattr(secrets, "_load", lambda: {"pin": {"value": "s3cr3t-value", "domains": ["127.0.0.1"]}})
    await session.goto(f"{site}/form")
    page = session._require_page()
    await session.fill("#t", "{{pin}}", raw=True)
    assert await page.evaluate("t.value") == "{{pin}}"
    await session.do('type "Title" "a {{pin}}"', raw=True)
    assert await page.evaluate("t.value") == "a {{pin}}"
    await session.fill("#t", "{{pin}}")
    assert await page.evaluate("t.value") == "s3cr3t-value"
