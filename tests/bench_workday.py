"""Opt-in loopback workload. Use pytest -qs tests/bench_workday.py -k 'pilot and playwright'.

Select 'long' in place of 'pilot' for 10,000 input steps plus waits and recovery.
On Linux, 'probe' and 'endurance' also lose a private Chrome during a second save.
The host review is simulated. No external sites, model or user profile are needed.
"""

import asyncio
import json
import os
import signal
import statistics
import sys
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


def _desk(ledger, cases, holds):
    async def queue(request):
        n = cases.start + len(ledger)
        if n == cases.stop:
            return _page("<title>Complete</title><h1>All done</h1>")
        links = "".join(f'<a hidden href="/edit/{i}" data-id="{i}">Edit case {i}</a>'
                        for i in range(max(cases.start, n - 10), min(cases.stop, n + 10)))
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
        if n in holds:
            recorded, release = holds[n]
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


def _parent_pid(pid):
    status = Path(f"/proc/{pid}/status").read_text()
    return int(next(line.split()[1] for line in status.splitlines() if line.startswith("PPid:")))


def _interrupt_child(session, root):
    """Pin the child identity before the final parent and exit checks."""
    pid, exited = session._pid, session._child_exit
    if (not session._owned or not session.private or not session.headless or session.endpoint
            or root.resolve() not in Path(session.profile_dir).resolve().parents
            or not isinstance(pid, int) or pid <= 1 or pid == os.getpid()
            or exited is None or exited.done()):
        raise RuntimeError("expected an owned private headless child in the test root")
    descriptor = os.pidfd_open(pid)
    try:
        if _parent_pid(pid) != os.getpid() or exited.done():
            raise RuntimeError("lost the owned child")
        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
    finally:
        os.close(descriptor)


async def _interrupt(session, text, recorded, release, *, crash_root=None):
    active = asyncio.create_task(session.do(text, report=True))
    saved = asyncio.create_task(recorded.wait())
    tasks = [active, saved]
    try:
        done, _ = await asyncio.wait({active, saved}, return_when=asyncio.FIRST_COMPLETED, timeout=180)
        if active in done:
            pytest.fail(f"batch returned before the held receipt: {active.result()['error']}")
        assert saved in done
        if crash_root is not None:
            stream, exited = session.events, session._child_exit
            terminal = asyncio.create_task(stream.read(after=stream.last, types=["filechooser"], timeout=15))
            tasks.append(terminal)
            await asyncio.sleep(0)
            assert stream._waiters
            _interrupt_child(session, crash_root)
            assert await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(exited)), 15)
            assert (await terminal).terminal == "disconnected" and not stream._waiters
            release.set()
            result = await asyncio.wait_for(active, 20)
            assert not result["ok"] and result["done"] == 8
            last = result["report"][-1]
            assert (last["index"], last["status"], last["reason"]) == (8, "uncertain", "browser_closed")
            return
    finally:
        for task in tasks:
            task.cancel()
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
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
    await _workday(tmp_path, driver, total, crash=False)


_NEEDS_PIDFD = pytest.mark.skipif(
    not (sys.platform == "linux" and hasattr(os, "pidfd_open")
         and hasattr(signal, "pidfd_send_signal") and Path("/proc/self/status").is_file()),
    reason="abrupt child exit requires Linux pidfds and procfs",
)


@_NEEDS_PIDFD
@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
@pytest.mark.parametrize("total", [14, 1252], ids=["probe", "endurance"])
async def test_disruption(tmp_path, driver, total):
    await _workday(tmp_path, driver, total, crash=True)


@_NEEDS_PIDFD
@pytest.mark.asyncio
@pytest.mark.parametrize("section", range(10))
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_section(tmp_path, driver, section):
    """One independently repeatable section with 1,000 confirmed inputs."""
    await _workday(tmp_path, driver, 127, crash=True, section=section)


def _plan(total, *, section=0):
    first = section * total
    cases = range(first, first + total)
    # Keep the nested interruption and the shadow crash at the same
    # point in each section, adjusted for the four rotating layouts.
    cancel = cases[total // 8 * 4 + (1 - first) % 4]
    crash = cases[total * 3 // 16 * 4 + (2 - first) % 4]
    return cases, cancel, crash


async def _workday(tmp_path, driver, total, *, crash, section=0):
    initial, fds = asyncio.all_tasks(), _fds()
    ledger, expected, timings = [], [], []
    cases, interrupt, lost = _plan(total, section=section)
    if not crash:
        lost = None
    holds = {n: (asyncio.Event(), asyncio.Event()) for n in (interrupt, lost) if n is not None}
    recovery = {}
    runner = _desk(ledger, cases, holds)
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
            for count, n in enumerate(cases, 1):
                then = time.monotonic()
                layout = _LAYOUTS[n % 4]
                note = f'Case {n} — 東京 👩‍💻 "verified"'
                team = "West" if n % 2 else "East"
                expected.append((n, note, team, "on"))
                text = _batch(n, note, team, count == total)
                if n in holds:
                    await _interrupt(session, text, *holds[n], crash_root=tmp_path if n == lost else None)
                    assert ledger == expected
                    old = session.events
                    await session.close()
                    assert old.terminal and not old._waiters and not session.running
                    session = await pool.get("desk", launch=True)
                    children.append(session._child_exit)
                    assert session.events.stream_id != old.stream_id
                    result = await session.do(f"open {queue}", report=True)
                    assert f"Next record {n + 1}" in result["page"]
                    recovery["crashed_job_s" if n == lost else "interrupted_job_s"] = round(time.monotonic() - then, 3)
                elif layout == "review":
                    result = await _review(session, text, n)
                    reviews += 1
                else:
                    result = await session.do(text, report=True)
                assert result["ok"], (n, layout, result["error"])
                assert result["done"] == len(result["report"]) == (1 if n in holds else 10)
                assert all(row["status"] == "completed" for row in result["report"])
                assert ledger == expected, (n, layout, "missing, duplicated or incorrect write")
                assert not session.events._waiters
                steps += result["done"]
                inputs += sum(row["verb"] in ("type", "click", "check", "select") for row in result["report"])
                reply_bytes += len(json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode())
                model_bytes += len(batch_text(result, max_chars=1024).encode())
                if n not in holds:
                    timings.append(time.monotonic() - then)
                if count % 25 == 0 or count == 1 or n in holds or total < 20:
                    _sample(driver, len(ledger), steps, time.monotonic() - started,
                            first_id=cases.start, layout=layout, inputs=inputs, tasks=len(asyncio.all_tasks()), fds=_fds())
            assert result["title"] == "Complete"
        assert not session.running and session.events.terminal and not session.events._waiters
        assert all(exit_signal is not None and exit_signal.done() and exit_signal.result() for exit_signal in children)
    finally:
        for _, release in holds.values():
            release.set()
        await runner.cleanup()
    await asyncio.sleep(0)
    assert ledger == expected and len(ledger) == total
    assert inputs == (total - len(holds)) * 8 and steps == (total - len(holds)) * 10 + len(holds)
    assert reviews == sum(n % 4 == 3 and n not in holds for n in cases)
    extra = asyncio.all_tasks() - initial
    written = {row[0] for row in ledger}
    _sample(driver, len(ledger), steps, time.monotonic() - started,
            first_id=cases.start, last_id=cases[-1], inputs=inputs, reviews=reviews, reaped=len(children), **recovery,
            duplicate_writes=len(ledger) - len(written), missing_writes=len(set(cases) - written),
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
