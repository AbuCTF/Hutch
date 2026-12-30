"""Compare one pool per job with one pool per batch using only loopback fixtures.

Run explicitly with python -m pytest -q -s bench/pool_burst.py.
"""

import asyncio
import json
import statistics
import time
from contextlib import AsyncExitStack

import pytest
from aiohttp import web

from hutch import Pool


async def _form(request):
    return web.Response(content_type="text/html", text="""
        <label>Item<input oninput="localStorage.item=this.value"></label>
        <h1></h1><script>document.querySelector('h1').textContent=localStorage.item||'Empty'</script>""")


async def _job(pool, url, index, driver):
    session = await pool.create(f"job{index}", driver=driver, private=True, headless=True)
    try:
        await session.goto(url)
        assert "Empty" in (await session.do("look"))["said"][0]
        record = f"record-{index}"
        result = await session.do(f'type "Item" "{record}"\nreload => "{record}"')
        assert result["ok"], result["error"]
        assert await session.evaluate("document.querySelector('h1').textContent") == record
    finally:
        await session.close()
    assert not session.running


async def _measure(root, driver, url, shared):
    pairs = []
    start = time.perf_counter()
    async with AsyncExitStack() as stack:
        pool = await stack.enter_async_context(Pool(root)) if shared else None

        async def run(index):
            if pool is None:
                async with Pool(root / str(index)) as single:
                    await _job(single, url, index, driver)
            else:
                await _job(pool, url, index, driver)

        for i in range(0, 10, 2):
            before = time.perf_counter()
            outcomes = await asyncio.gather(run(i), run(i + 1), return_exceptions=True)
            for result in outcomes:
                if isinstance(result, BaseException):
                    raise result
            pairs.append(time.perf_counter() - before)
    return {"driver": driver, "shared": shared, "jobs": 10,
            "total_s": time.perf_counter() - start,
            "median_pair_s": statistics.median(pairs), "max_pair_s": max(pairs)}


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_burst(tmp_path, driver):
    app = web.Application()
    app.router.add_get("/", _form)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/"
        for shared in (False, True):
            result = await _measure(tmp_path / ("shared" if shared else "cold"), driver, url, shared)
            print(json.dumps(result), flush=True)
    finally:
        await runner.cleanup()
