import asyncio
import uuid
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio

from hutch.context import ConsoleEntry, Context, NetworkEntry, RingBuffer
from hutch.pool import Pool


@pytest.fixture
def ctx():
    return Context(network_cap=10, console_cap=10)


@pytest_asyncio.fixture
async def pool(tmp_path):
    async with Pool(base_dir=str(tmp_path / "profiles"), max_sessions=3) as p:
        yield p


@asynccontextmanager
async def _captured(session, kind, matches):
    ready = asyncio.Event()

    def receive(event, entry):
        if event == kind and matches(entry):
            ready.set()

    unsubscribe = session.context.subscribe(receive)
    try:
        yield
        await asyncio.wait_for(ready.wait(), 10)
    finally:
        unsubscribe()


async def _open(session, url):
    page = await session.new_page()
    async with _captured(session, "network", lambda e: e.resource_type == "document" and e.url == url):
        await page.goto(url)
    return page


def _name():
    return f"t-{uuid.uuid4().hex[:8]}"


class TestRingBuffer:

    def test_append_and_all(self):
        rb = RingBuffer(5)
        for i in range(3):
            rb.append(NetworkEntry(seq=i, method="GET", url=f"/{i}"))
        assert len(rb) == 3
        assert len(rb.all()) == 3

    def test_eviction(self):
        rb = RingBuffer(3)
        for i in range(5):
            rb.append(NetworkEntry(seq=i, method="GET", url=f"/{i}"))
        assert len(rb) == 3
        urls = [e.url for e in rb.all()]
        assert urls == ["/2", "/3", "/4"]

    def test_since(self):
        rb = RingBuffer(10)
        for i in range(1, 6):
            rb.append(NetworkEntry(seq=i, method="GET", url=f"/{i}"))
        after = rb.since(3)
        assert len(after) == 2
        assert [e.seq for e in after] == [4, 5]

    def test_query_pattern(self):
        rb = RingBuffer(10)
        rb.append(NetworkEntry(seq=1, method="GET", url="/api/users"))
        rb.append(NetworkEntry(seq=2, method="GET", url="/static/main.js"))
        rb.append(NetworkEntry(seq=3, method="POST", url="/api/login"))
        results = rb.query(pattern="*/api/*")
        assert len(results) == 2

    def test_query_method(self):
        rb = RingBuffer(10)
        rb.append(NetworkEntry(seq=1, method="GET", url="/a"))
        rb.append(NetworkEntry(seq=2, method="POST", url="/b"))
        results = rb.query(method="post")
        assert len(results) == 1
        assert results[0].url == "/b"

    def test_query_types(self):
        rb = RingBuffer(10)
        for seq, kind in enumerate(("document", "script", "fetch", "image", "xhr"), 1):
            rb.append(NetworkEntry(seq=seq, method="GET", url=f"/{kind}", resource_type=kind))
        assert [e.url for e in rb.query(types={"fetch", "xhr", "document"})] == ["/document", "/fetch", "/xhr"]

    def test_query_status_range(self):
        rb = RingBuffer(10)
        rb.append(NetworkEntry(seq=1, method="GET", url="/a", status=200))
        rb.append(NetworkEntry(seq=2, method="GET", url="/b", status=404))
        rb.append(NetworkEntry(seq=3, method="GET", url="/c", status=500))
        results = rb.query(status=range(400, 500))
        assert len(results) == 1
        assert results[0].status == 404


class TestContext:

    def test_cursor_increments(self, ctx):
        assert ctx.cursor == 0
        ctx._next_seq()
        assert ctx.cursor == 1
        ctx._next_seq()
        assert ctx.cursor == 2

    def test_subscribe(self, ctx):
        events = []
        ctx.subscribe(lambda t, e: events.append((t, e)))
        entry = ConsoleEntry(seq=ctx._next_seq(), level="error", text="fail")
        ctx.console.append(entry)
        ctx._emit("console", entry)
        assert len(events) == 1
        assert events[0][0] == "console"

    def test_diff_empty(self, ctx):
        d = ctx.diff()
        assert d.cursor == 0
        assert d.network_added == []
        assert d.console_added == []

    def test_diff_with_cookies(self, ctx):
        old = [{"name": "a", "domain": ".x.com", "path": "/", "value": "1"}]
        new = [
            {"name": "a", "domain": ".x.com", "path": "/", "value": "1"},
            {"name": "b", "domain": ".x.com", "path": "/", "value": "2"},
        ]
        ctx._last_cookies = old
        d = ctx.diff(current_cookies=new)
        assert len(d.cookies_added) == 1
        assert d.cookies_added[0]["name"] == "b"
        assert d.cookies_removed == []

    def test_diff_cookie_removed(self, ctx):
        old = [{"name": "a", "domain": ".x.com", "path": "/", "value": "1"}]
        ctx._last_cookies = old
        d = ctx.diff(current_cookies=[])
        assert len(d.cookies_removed) == 1
        assert d.cookies_removed[0]["name"] == "a"


@pytest.mark.asyncio
class TestContextIntegration:

    async def test_network_capture(self, pool, local_document):
        name = _name()
        s = await pool.create(name, headless=True)
        assert s.context is not None
        await _open(s, local_document)

        reqs = s.context.network.all()
        assert len(reqs) > 0
        doc = [r for r in reqs if r.resource_type == "document"]
        assert len(doc) >= 1
        assert doc[0].status == 200
        assert doc[0].url == local_document

    async def test_console_capture(self, pool):
        name = _name()
        s = await pool.create(name, headless=True, driver="playwright")
        page = await s.new_page()
        await page.goto("data:text/html,<h1>test</h1>")
        async with _captured(s, "console", lambda e: e.text == "hutch-error"):
            await page.evaluate("console.log('hutch-marker')")
            await page.evaluate("console.error('hutch-error')")

        logs = s.context.console.all()
        texts = [e.text for e in logs]
        assert "hutch-marker" in texts
        assert "hutch-error" in texts

        errors_only = s.context.query_console(level="error")
        assert any("hutch-error" in e.text for e in errors_only)

    async def test_snapshot(self, pool, local_document):
        name = _name()
        s = await pool.create(name, headless=True)
        await _open(s, local_document)

        snap = await s.snapshot()
        assert snap.url == local_document
        assert snap.title == "Local document"
        assert len(snap.network) > 0
        assert snap.cursor > 0

        snap2 = await s.snapshot()
        assert len(snap2.network) == 0

    async def test_snapshot_full(self, pool, local_document):
        name = _name()
        s = await pool.create(name, headless=True)
        await _open(s, local_document)

        await s.snapshot()
        snap = await s.snapshot(full=True)
        assert len(snap.network) > 0

    async def test_snapshot_with_storage(self, pool, local_document):
        name = _name()
        s = await pool.create(name, headless=True)
        page = await _open(s, local_document)
        await page.evaluate("localStorage.setItem('hutch_key', 'hutch_val')")

        snap = await s.snapshot(storage=True)
        assert snap.storage is not None
        assert snap.storage["localStorage"]["hutch_key"] == "hutch_val"

    async def test_diff(self, pool, local_document):
        name = _name()
        s = await pool.create(name, headless=True, driver="playwright")
        page = await _open(s, local_document)

        snap1 = await s.snapshot()
        c1 = snap1.cursor
        assert len(snap1.network) > 0

        async with _captured(s, "console", lambda e: e.text == "after-snap"):
            await page.evaluate("console.log('after-snap')")

        d = await s.diff(since=c1)
        assert any("after-snap" in e.text for e in d.console_added)
        assert len(d.network_added) == 0

    async def test_navigation_capture(self, pool, local_document):
        name = _name()
        s = await pool.create(name, headless=True)
        await _open(s, local_document)

        navs = s.context.navigations.all()
        assert len(navs) >= 1
        assert any(n.url == local_document for n in navs)

    async def test_network_query_pattern(self, pool, local_document):
        name = _name()
        s = await pool.create(name, headless=True)
        await _open(s, local_document)

        all_reqs = s.context.query_network()
        matching = s.context.query_network(pattern="*/document")
        assert 0 < len(matching) <= len(all_reqs)
        assert all(e.url == local_document for e in matching)

    async def test_error_capture(self, pool):
        name = _name()
        s = await pool.create(name, headless=True, driver="playwright")
        page = await s.new_page()
        await page.goto("data:text/html,<h1>test</h1>")
        async with _captured(s, "error", lambda e: "hutch-uncaught" in e.message):
            await page.evaluate("setTimeout(() => { throw new Error('hutch-uncaught') }, 0)")

        errs = s.context.errors.all()
        assert any("hutch-uncaught" in e.message for e in errs)


class _Request:
    def __init__(self, url, resource_type):
        self.url, self.resource_type, self.method, self.headers = url, resource_type, "GET", {}
        self.post_data, self.failure = None, "net::ERR_ABORTED"


def test_busy_counts_young_open_requests_and_lets_long_lived_ones_age_out(ctx):
    fetch, beacon, poll = _Request("https://a.test/api", "fetch"), _Request("https://a.test/px", "ping"), \
        _Request("https://a.test/poll", "xhr")
    for request in (fetch, beacon, poll):
        ctx._on_request(request)
    assert ctx.busy() == 2
    ctx._open[poll] -= 5
    assert ctx.busy() == 1
    ctx._on_request_failed(fetch)
    assert ctx.busy() == 0
    assert ctx.last_activity > 0
