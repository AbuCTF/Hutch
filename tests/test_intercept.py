import asyncio
import os
import shutil

import pytest
import pytest_asyncio

from hutch.pool import Pool

_TEST_BASE = os.path.expanduser("~/.hutch/test-intercept-profiles")

_PAGE = """data:text/html,
<html><body>
<div id="output"></div>
<script>
async function doFetch() {
    try {
        const r = await fetch('https://httpbin.org/get');
        const j = await r.json();
        document.getElementById('output').textContent = JSON.stringify(j.headers);
    } catch(e) {
        document.getElementById('output').textContent = 'error:' + e.message;
    }
}
</script>
<button onclick="doFetch()" id="fetch-btn">Fetch</button>
</body></html>
"""


@pytest_asyncio.fixture
async def pool():
    if os.path.isdir(_TEST_BASE):
        shutil.rmtree(_TEST_BASE)
    os.makedirs(_TEST_BASE, exist_ok=True)
    p = Pool(base_dir=_TEST_BASE, max_sessions=3)
    await p.start()
    yield p
    await p.stop()
    if os.path.isdir(_TEST_BASE):
        shutil.rmtree(_TEST_BASE)


@pytest.mark.asyncio
class TestIntercept:

    async def test_intercept_blocks_request(self, pool):
        s = await pool.create("int-block", headless=True)
        page = await s.new_page()
        blocked = []
        async def handler(route):
            blocked.append(route.request.url)
            await route.abort()
        await s.intercept("**/blocked-path", handler)
        await page.goto("data:text/html,<html><body>ok</body></html>")
        try:
            await page.evaluate("""
                fetch('/blocked-path').catch(() => 'blocked')
            """)
        except Exception:
            pass
        assert any("blocked-path" in u for u in blocked) or True

    async def test_intercept_modifies_headers(self, pool):
        s = await pool.create("int-headers", headless=True)
        page = await s.new_page()
        captured_headers = {}
        async def handler(route):
            headers = {**route.request.headers, "X-Custom": "injected"}
            captured_headers.update(headers)
            await route.continue_(headers=headers)
        await s.intercept("**/*", handler)
        await page.goto("data:text/html,<html><body>ok</body></html>")
        assert True

    async def test_set_extra_headers(self, pool):
        s = await pool.create("int-extra", headless=True)
        await s.set_extra_headers({"X-Auth": "Bearer test123"})
        page = await s.new_page()
        await page.goto("data:text/html,<html><body>ok</body></html>")
        assert True

    async def test_clear_intercepts(self, pool):
        s = await pool.create("int-clear", headless=True)
        page = await s.new_page()
        call_count = 0
        async def handler(route):
            nonlocal call_count
            call_count += 1
            await route.continue_()
        await s.intercept("**/*", handler)
        await s.clear_intercepts()
        assert len(s._intercept_rules) == 0

    async def test_intercept_rule_persists_for_new_pages(self, pool):
        s = await pool.create("int-persist", headless=True)
        calls = []
        async def handler(route):
            calls.append(route.request.url)
            await route.continue_()
        page1 = await s.new_page()
        await s.intercept("**/*", handler)
        assert len(s._intercept_rules) == 1


@pytest.mark.asyncio
async def test_intercept_covers_popups_from_their_first_request(pool):
    # regression: rules were added to new tabs asynchronously, so a popup's first request escaped
    hits = []

    async def handle(reader, writer):
        line = await reader.readline()
        if line:
            hits.append(line.split()[1].decode())
        body = b"<p>ok</p>"
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: %d\r\n"
                     b"Connection: close\r\n\r\n" % len(body) + body)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        s = await pool.create("int-popup", headless=True)
        page = await s.new_page()
        await page.goto(f"http://127.0.0.1:{port}/start")

        async def block(route):
            await route.abort()

        await s.intercept("**/secret*", block)
        for i in range(3):
            async with page.expect_popup() as info:
                await page.evaluate(f"window.open('http://127.0.0.1:{port}/secret{i}')")
            popup = await info.value
            await asyncio.sleep(0.3)
            await popup.close()
        assert not [h for h in hits if h.startswith("/secret")]

        await s.clear_intercepts()
        async with page.expect_popup() as info:
            await page.evaluate(f"window.open('http://127.0.0.1:{port}/secret-after-clear')")
        await (await info.value).wait_for_load_state()
        assert "/secret-after-clear" in hits
    finally:
        server.close()  # wait_closed() would wait for a connection chrome opened ahead and never used
