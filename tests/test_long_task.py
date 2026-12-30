"""A local consumer reconciles server receipts before resuming a multi-page task."""

import asyncio
import json
import time

import pytest
from aiohttp import web

from hutch import Pool


async def process_queue(root, driver, count, interrupt, *, cancel=False, review=False, timings=None):
    ledger = []
    recorded, release = asyncio.Event(), asyncio.Event()

    async def queue(request):
        i = len(ledger)
        if i == count:
            return web.Response(text="<title>Complete</title><h1>All processed</h1>", content_type="text/html")
        rows = "".join(f'<li>Job {n} <a href="/edit/{n}">Edit job {n}</a></li>' for n in range(i, i + 12))
        return web.Response(text=f"<title>Queue</title><ol>{rows}</ol>", content_type="text/html")

    async def edit(request):
        n = int(request.match_info["n"])
        extra = "" if not review else """
            <label hidden id=review><input name=checked type=checkbox required>Reviewed</label>
            <script>document.querySelector('input[name=note]').oninput = () => {
                requestAnimationFrame(() => {
                    document.querySelector('#review').hidden = false;
                });
            }</script>"""
        return web.Response(content_type="text/html", text=f"""<title>Job {n}</title>
            <form method=post action="/save/{n}">
            <label>Note<input name=note></label>
            <label>Team<select name=team><option>East</option><option>West</option></select></label>
            {extra}
            <button>Save job {n}</button></form>""")

    async def save(request):
        data = await request.post()
        n = int(request.match_info["n"])
        ledger.append((n, data["note"], data["team"], data.get("checked")))
        if cancel and n == interrupt:
            recorded.set()
            await release.wait()
        raise web.HTTPSeeOther(location=f"/receipt/{n}")

    async def receipt(request):
        n = int(request.match_info["n"])
        return web.Response(content_type="text/html", text=f"""<title>Receipt {n}</title>
            <h1>Recorded job {n}</h1><a href="/queue">Continue</a>""")

    app = web.Application()
    app.router.add_get("/queue", queue)
    app.router.add_get("/edit/{n}", edit)
    app.router.add_post("/save/{n}", save)
    app.router.add_get("/receipt/{n}", receipt)
    runner = web.AppRunner(app)
    await runner.setup()
    steps = 0
    expected = []
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/queue"
        async with Pool(base_dir=str(root)) as pool:
            s = await pool.create("queue", driver=driver, private=True, headless=True)
            await s.goto(url)
            for i in range(count):
                started = time.monotonic()
                note = f'Job {i} — 東京 👩‍💻 "ready"'
                team = "West" if i % 2 == 0 else "East"
                expected.append((i, note, team, "on" if review else None))
                confirm = 'wait "Reviewed" 5\ncheck "Reviewed"\n' if review else ""
                check = (f' => "Recorded job {i}"' if i != interrupt or cancel
                         else '\nwait "missing confirmation" 0.1')
                text = (f'click "Edit job {i}" => "Note"\n'
                        f'type "Note" {json.dumps(note, ensure_ascii=False)}\n'
                        f'{confirm}'
                        f'select "Team" "{team}"\n'
                        f'click "Save job {i}"{check}\n'
                        'click "Continue"')
                if cancel and i == interrupt:
                    pending = asyncio.create_task(s.do(text, report=True))
                    try:
                        await asyncio.wait_for(recorded.wait(), 30)
                    finally:
                        pending.cancel()
                        release.set()
                        await asyncio.gather(pending, return_exceptions=True)
                    assert pending.cancelled()
                    result = None
                else:
                    result = await s.do(text, report=True)
                assert ledger == expected, (i, result and result["error"])
                if i == interrupt:
                    if result is not None:
                        assert not result["ok"] and result["done"] == (6 if review else 4)
                        assert result["report"][-1]["status"] == "uncertain"
                        assert result["title"] == f"Receipt {i}"
                        steps += result["done"]
                    old = s.events
                    await s.close()
                    assert old.terminal and not old._waiters and not s.running
                    s = await pool.get("queue", launch=True)
                    assert s.events.stream_id != old.stream_id
                    # Resume from the authoritative queue, never repeat the write.
                    result = await s.do(f"open {url}", report=True)
                    if i + 1 < count:
                        assert f'"Edit job {i + 1}"' in result["page"]
                assert result["ok"], (i, result["error"])
                assert len(result["report"]) == result["done"]
                assert all(row["status"] == "completed" for row in result["report"])
                steps += result["done"]
                assert not s.events._waiters
                if timings is not None:
                    timings.append(time.monotonic() - started)
                    if len(timings) % 25 == 0 or i == interrupt:
                        print(json.dumps({"driver": driver, "verified_posts": len(ledger),
                                          "confirmed_steps": steps, "restarted": i == interrupt}), flush=True)
            assert result["title"] == "Complete"
        assert not s.running and s.events.terminal and not s.events._waiters
    finally:
        release.set()
        await runner.cleanup()
    assert ledger == expected
    return steps, len(ledger)


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_resume_queue_after_interruption(tmp_path, driver, cancel):
    task = process_queue(tmp_path, driver, 3, 1, cancel=cancel)
    # A cancelled call supplies no step report. Count only confirmed steps.
    assert await asyncio.wait_for(task, 120) == (11 if cancel else 15, 3)


@pytest.mark.asyncio
async def test_review_queue_after_missing_receipt(tmp_path):
    task = process_queue(tmp_path, "playwright", 3, 1, review=True)
    assert await asyncio.wait_for(task, 120) == (21, 3)
