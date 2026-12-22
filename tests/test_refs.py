"""Element refs when two programs share one browser, as `hutch call` commands and several agents do."""

import http.server
import re
import threading

import pytest
import pytest_asyncio

from hutch.pool import Pool

_MAIN = b"""<title>M</title><h1>Main</h1><button>Save</button><div id=x></div>
<iframe src="/f" title="inner"></iframe><script>const h = document.createElement('div'); document.body.append(h);
h.attachShadow({mode: 'open'}).innerHTML = '<button>Shady</button>';</script>"""
_FRAME = b"<button onclick=\"this.after('frame saved')\">Frame save</button>"
_PLAIN = b"<title>P</title><button>Save</button><p id=log></p><script>onclick = e => log.append(e.target.textContent)</script>"
_ADD = "() => { document.body.insertAdjacentHTML('beforeend', '<button>One</button><button>Two</button><button>Three</button>'); }"


@pytest.fixture(scope="module")
def site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("content-type", "text/html")
            self.end_headers()
            self.wfile.write({"/f": _FRAME, "/plain": _PLAIN}.get(self.path, _MAIN))

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest_asyncio.fixture
async def two(tmp_path, site):
    """One tab, driven by two programs. The first has met more documents than the second."""
    async with Pool(base_dir=str(tmp_path)) as one:
        first = await one.create("shared", headless=True)
        await first.goto(site + "/?1")
        await first.goto(site + "/")
        async with Pool(base_dir=str(tmp_path)) as other:
            second = await other.get("shared", launch=True)
            await second.use_tab(await first.target_id(first._active_page()))
            yield first, second


def _refs(text):
    found = re.findall(r"- (.*?) \[ref=(\w+)\]", text)
    assert len({ref for _, ref in found}) == len(found), f"two elements have one ref:\n{text}"
    return {ref: what for what, ref in found}


@pytest.mark.asyncio
async def test_both_programs_use_the_same_refs(two):
    first, second = two
    before = await first.aria_snapshot()
    assert await second.aria_snapshot() == before
    await second._active_page().evaluate(_ADD)
    after = await second.aria_snapshot()
    refs = _refs(after)
    assert _refs(before).items() <= refs.items(), "an element keeps its ref"
    assert {'button "One"', 'button "Shady"', 'button "Frame save"'} <= set(refs.values())
    assert await first.aria_snapshot() == after
    await first.click(next(r for r, what in refs.items() if what == 'button "Frame save"'))
    assert "frame saved" in await second.aria_snapshot()


@pytest.mark.asyncio
async def test_a_ref_of_the_page_before_is_gone_in_both(two, site):
    first, second = two
    old = list(_refs(await first.aria_snapshot()))
    await second.aria_snapshot()
    await second.goto(site + "/?2")
    new = _refs(await second.aria_snapshot())
    assert not set(old) & set(new)
    assert await first.aria_snapshot() == await second.aria_snapshot()
    assert await first.missing_refs(old) == old
    assert await second.missing_refs(old) == old
    assert await first.missing_refs(list(new)) == []


@pytest.mark.asyncio
async def test_a_look_by_one_program_does_not_make_the_other_skip_its_own(two, site):
    first, second = two
    await first.do(f"open {site}/plain")
    await second.do("look")
    await second._active_page().evaluate("() => { document.querySelector('button').textContent = 'Delete'; }")
    await second.do("look")
    done = await first.do('click "Save"')
    assert not done["ok"] and 'called "Save"' in done["error"]


@pytest.mark.asyncio
async def test_text_that_looks_like_a_ref_changes_nothing(two, site):
    first, second = two
    await first.goto(site + "/plain")
    page = first._active_page()
    await page.evaluate("() => { document.getElementById('log').textContent = 'see [ref=f7e1] and [ref=f1e1]'; }")
    snap = await first.aria_snapshot()
    assert "see [ref=f7e1] and [ref=f1e1]" in snap
    assert await second.aria_snapshot() == snap
    assert "f7" not in second._documents[second._active_page()]
