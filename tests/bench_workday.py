"""Opt-in loopback workload. Use pytest -qs tests/bench_workday.py -k 'pilot and playwright'.

Select 'long' in place of 'pilot' for 10,000 input steps plus waits and recovery.
The host review is simulated. No external sites, model or user profile are needed.
"""

import asyncio
import json
import os
import statistics
import time
from pathlib import Path

import pytest
from aiohttp import web

from hutch import Pool, batch_text

_LAYOUTS = ("plain", "nested", "shadow", "review")


def _page(html):
    return web.Response(text=html, content_type="text/html")


def _form(n):
    return f"""<form method="post" action="/save/{n}" target="_top">
        <h2>Details for {n}</h2>
        <label>Summary<input required name=note
            oninput="this.form.querySelector('label[hidden]')?.removeAttribute('hidden')"></label>
        <label>Team<select required name=team>
            <option value="">Choose</option><option>East</option><option>West</option>
        </select></label>
        <label hidden><input type=checkbox name=reviewed required>Check details</label>
        <button type=button onclick="this.form.querySelector('section').hidden=false">Preview</button>
        <section hidden><p>Review case {n}</p><button>Submit case {n}</button></section>
    </form>"""


def _desk(ledger, total, interrupt, recorded, release):
    async def queue(request):
        n = len(ledger)
        if n == total:
            return _page("<title>Complete</title><h1>All done</h1>")
        links = "".join(f'<a hidden href="/edit/{i}" data-id="{i}">Edit case {i}</a>'
                        for i in range(max(0, n - 10), min(total, n + 10)))
        return _page(f"""<title>Queue</title><h1>Case queue</h1><p>Next record {n}</p>
            <label>Find case<input id=filter></label><nav>{links}</nav>
            <script>document.querySelector('#filter').oninput = event => {{
                requestAnimationFrame(() => {{
                    for (const link of document.links) link.hidden = link.dataset.id !== event.target.value;
                }});
            }}</script>""")

    async def edit(request):
        n = int(request.match_info["n"])
        body = _form(n)
        if _LAYOUTS[n % 4] == "nested":
            body = f'<iframe title="Case" src="/outer/{n}" width="880" height="400"></iframe>'
        if _LAYOUTS[n % 4] == "shadow":
            body = f'<div><template shadowrootmode=open>{body}</template></div>'
        return _page(f"<title>Editor {n}</title>{body}")

    async def outer(request):
        n = int(request.match_info["n"])
        return _page(f'<iframe title="Editor" src="/inner/{n}" width="800" height="300"></iframe>')

    async def inner(request):
        return _page(_form(int(request.match_info["n"])))

    async def save(request):
        n = int(request.match_info["n"])
        data = await request.post()
        ledger.append((n, data.get("note"), data.get("team"), data.get("reviewed")))
        if n == interrupt:
            recorded.set()
            await release.wait()
        raise web.HTTPSeeOther(location=f"/receipt/{n}")

    async def receipt(request):
        n = int(request.match_info["n"])
        return _page(f'<title>Receipt</title><h1>Saved case {n}</h1><a href="/queue">Next case</a>')

    app = web.Application()
    app.router.add_get("/queue", queue)
    app.router.add_get("/edit/{n}", edit)
    app.router.add_get("/outer/{n}", outer)
    app.router.add_get("/inner/{n}", inner)
    app.router.add_post("/save/{n}", save)
    app.router.add_get("/receipt/{n}", receipt)
    return web.AppRunner(app)


def _batch(n, note, team, last):
    return "\n".join([
        f'type "Find case" "{n}"',
        f'wait "Edit case {n}" 10',
        f'click "Edit case {n}" => "Details for {n}"',
        f'type "Summary" {json.dumps(note, ensure_ascii=False)}',
        f'select "Team" "{team}"',
        'wait "Check details" 10',
        'check "Check details"',
        f'click "Preview" => "Review case {n}"',
        f'click "Submit case {n}" => "Saved case {n}"',
        f'click "Next case" => "{"All done" if last else "Find case"}"',
    ])


async def _interrupt(batch, recorded, release):
    active = asyncio.create_task(batch)
    saved = asyncio.create_task(recorded.wait())
    try:
        done, _ = await asyncio.wait({active, saved}, return_when=asyncio.FIRST_COMPLETED, timeout=180)
        if active in done:
            pytest.fail(f"batch returned before the held receipt: {active.result()['error']}")
        assert saved in done
    finally:
        active.cancel()
        saved.cancel()
        release.set()
        await asyncio.gather(active, saved, return_exceptions=True)
    assert active.cancelled()


def _fds():
    return len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None


def _sample(driver, total, steps, elapsed, **extra):
    status = Path("/proc/self/statm")
    resident = int(status.read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") if status.is_file() else None
    print(json.dumps({"driver": driver, "writes": total, "confirmed_steps": steps,
                      "seconds": round(elapsed, 3), "runner_rss_bytes": resident, **extra}), flush=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
@pytest.mark.parametrize("total", [9, 1251], ids=["pilot", "long"])
async def test_workday(tmp_path, driver, total):
    initial, fds = asyncio.all_tasks(), _fds()
    ledger, expected, timings = [], [], []
    recorded, release = asyncio.Event(), asyncio.Event()
    interrupt = total // 8 * 4 + 1  # nested editor in both runs
    runner = _desk(ledger, total, interrupt, recorded, release)
    await runner.setup()
    started = time.monotonic()
    inputs = steps = reviews = reply_bytes = model_bytes = 0
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        queue = f"http://127.0.0.1:{runner.addresses[0][1]}/queue"
        async with Pool(base_dir=str(tmp_path)) as pool:
            session = await pool.create("desk", driver=driver, private=True, headless=True)
            children = [session._child_exit]
            await session.goto(queue)
            for n in range(total):
                then = time.monotonic()
                layout = _LAYOUTS[n % 4]
                note = f'Case {n} — 東京 👩‍💻 "verified"'
                team = "West" if n % 2 else "East"
                expected.append((n, note, team, "on"))
                text = _batch(n, note, team, n == total - 1)
                if n == interrupt:
                    await _interrupt(session.do(text, report=True), recorded, release)
                    assert ledger == expected
                    old = session.events
                    await session.close()
                    assert old.terminal and not old._waiters and not session.running
                    session = await pool.get("desk", launch=True)
                    children.append(session._child_exit)
                    assert session.events.stream_id != old.stream_id
                    result = await session.do(f"open {queue}", report=True)
                    assert f"Next record {n + 1}" in result["page"]
                    recovery = time.monotonic() - then
                elif layout == "review":
                    result = await _review(session, text, n)
                    reviews += 1
                else:
                    result = await session.do(text, report=True)
                assert result["ok"], (n, layout, result["error"])
                assert result["done"] == len(result["report"]) == (1 if n == interrupt else 10)
                assert all(row["status"] == "completed" for row in result["report"])
                assert ledger == expected, (n, layout, "missing, duplicated or incorrect write")
                assert not session.events._waiters
                steps += result["done"]
                inputs += sum(row["verb"] in ("type", "click", "check", "select") for row in result["report"])
                reply_bytes += len(json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode())
                model_bytes += len(batch_text(result, max_chars=1024).encode())
                if n != interrupt:
                    timings.append(time.monotonic() - then)
                if (n + 1) % 25 == 0 or n in (0, interrupt) or total < 20:
                    _sample(driver, len(ledger), steps, time.monotonic() - started,
                            layout=layout, inputs=inputs, tasks=len(asyncio.all_tasks()), fds=_fds())
            assert result["title"] == "Complete"
        assert not session.running and session.events.terminal and not session.events._waiters
        assert all(exit_signal is not None and exit_signal.done() and exit_signal.result() for exit_signal in children)
    finally:
        release.set()
        await runner.cleanup()
    await asyncio.sleep(0)
    assert ledger == expected and len(ledger) == total
    assert inputs == (total - 1) * 8 and steps == (total - 1) * 10 + 1
    assert reviews == sum(n % 4 == 3 and n != interrupt for n in range(total))
    extra = asyncio.all_tasks() - initial
    _sample(driver, len(ledger), steps, time.monotonic() - started,
            inputs=inputs, reviews=reviews, reaped=len(children), interrupted_job_s=round(recovery, 3),
            median_job_s=round(statistics.median(timings), 3),
            p95_job_s=round(statistics.quantiles(timings, n=100, method="inclusive")[94], 3),
            reply_bytes=reply_bytes, model_bytes=model_bytes, extra_tasks=len(extra),
            fd_delta=None if fds is None else _fds() - fds)
    assert not extra


async def _review(session, text, n):
    observed = []

    async def approve(step, element):
        if step["index"] == 8:
            if step["verb"] != "click" or not element or element["name"] != f"Submit case {n}":
                return False
            release = session.on_pause(lambda *_: asyncio.get_running_loop().call_soon(session.resume))
            try:
                review = await session.await_human("Check totals", timeout=10, screenshot=False, stay_paused=True)
            finally:
                release()
            observed.append(review["outcome"])
            return review["outcome"] == "resumed" and element["role"] == "button"
        return True

    result = await session.do(text, report=True, before=approve)
    assert observed == ["resumed"], (n, result["error"])
    return result
