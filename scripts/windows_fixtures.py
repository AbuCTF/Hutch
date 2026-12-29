"""Private worker for windows_validation. Never attach to an existing browser."""

import asyncio
import errno
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import time
from unittest.mock import patch

from aiohttp import ClientSession, ClientTimeout, web

from hutch import Pool, __version__, browser, doctor
from hutch.events import EventLog


def require(condition):
    if not condition:
        raise AssertionError("fixture expectation failed")


async def fixture(request):
    if request.path == "/socket":
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_str("ready")
        await ws.close()
        return ws
    if request.path == "/partial":
        response = web.StreamResponse(headers={"Content-Length": "100"})
        await response.prepare(request)
        await response.write(b"part")
        request.transport.close()
        return response
    if request.path == "/file":
        return web.Response(body=b"local", headers={"Content-Disposition": "attachment; filename=note.txt"})
    return web.Response(content_type="text/html", text="""
        <title>Local</title><h1>Fixture</h1><input id="upload" type="file"><a href="/file">Save</a>
        <script>new WebSocket("ws://"+location.host+"/socket").onmessage=e=>document.title=e.data</script>""")


async def simulate(work, url, name):
    active = work / "active"
    stage = work / "pending"
    lock = work / "install.lock"
    digest = hashlib.sha256(b"local").digest()

    async def transaction():
        with lock.open("xb"):
            try:
                async with ClientSession(timeout=ClientTimeout(total=5)) as client:
                    async with client.get(url + ("/partial" if name == "interrupted" else "/file")) as resp:
                        payload = await resp.read()
                if hashlib.sha256(payload).digest() != (bytes(32) if name == "bad_hash" else digest):
                    return "bad_hash"
                if name in ("no_space", "read_only"):
                    raise OSError(errno.ENOSPC if name == "no_space" else errno.EROFS, "injected")
                stage.write_bytes(payload)
                stage.replace(active)
                return "ok"
            finally:
                stage.unlink(missing_ok=True)

    if name == "concurrent":
        outcomes = await asyncio.gather(transaction(), transaction(), return_exceptions=True)
        require(sum(isinstance(e, FileExistsError) for e in outcomes) == 1 and "ok" in outcomes)
    else:
        from aiohttp import ClientPayloadError
        active.write_bytes(b"previous")
        try:
            outcome = await transaction()
        except ClientPayloadError:
            outcome = "interrupted"
        except OSError as exc:
            outcome = {errno.ENOSPC: "no_space", errno.EROFS: "read_only"}[exc.errno]
        if name == "update_rollback":
            require(outcome == "ok" and active.read_bytes() == b"local")
            stage.write_bytes(b"previous")
            stage.replace(active)
        else:
            require(name == outcome)
        require(active.read_bytes() == b"previous")
    lock.unlink(missing_ok=True)
    require(not stage.exists())


async def waits():
    log = EventLog()
    waiting = asyncio.create_task(log.wait(timeout=5))
    await asyncio.sleep(0)
    waiting.cancel()
    result, = await asyncio.gather(waiting, return_exceptions=True)
    require(isinstance(result, asyncio.CancelledError))
    require(await log.wait(timeout=.01) == [] and not log._waiters)


async def exercise(work, url, results):
    cases = results["cases"]

    async def check(name, task):
        started = time.monotonic()
        item = {"name": name, "state": "pass"}
        try:
            await asyncio.wait_for(task, 60)
        except Exception as exc:
            item.update(state="fail", code=type(exc).__name__)
        cases.append({**item, "ms": round((time.monotonic()-started)*1000)})
        return item["state"] == "pass"

    for name in ("concurrent", "interrupted", "bad_hash", "no_space", "read_only", "update_rollback"):
        await check("simulation_" + name, simulate(work, url, name))
    await check("cancel_timeout", waits())
    executable = os.environ.get("HUTCH_CHROME")
    if not executable:
        cases.append(dict(name="browser", state="block", code="BROWSER_MISSING"))
        return
    results["versions"]["chrome"] = browser.browser_version(executable)
    pool = Pool(base_dir=str(work / "profiles"))

    async def start():
        nonlocal session
        require(doctor.embedded_status(browser=executable)["state"] == "unprobed")
        await pool.start()
        session = await pool.create("fixture", headless=True, driver="playwright", private=True, browser=executable)

    async def navigate():
        await session.goto(url + "/first")
        await session.wait_for_function("document.title === 'ready'", timeout=5000)
        require("Fixture" in str(await session.snapshot()))

    async def history():
        await session.goto(url + "/second")
        await session.go_back()
        require(await session.evaluate("location.pathname") == "/first")
        await session.go_forward()
        require(await session.evaluate("location.pathname") == "/second")

    async def choose():
        upload = work / "sample.txt"
        upload.write_text("example")
        for files in ([str(upload)], []):
            cursor = session.events.last
            await session.click("#upload")
            require(await session.events.wait(cursor, {"filechooser"}, 5))
            await session.set_files(files)
            require(await session.evaluate("document.getElementById('upload').files.length") == len(files))

    async def download():
        output = work / "note.txt"
        await session.expect_download("a", save_path=str(output), timeout=10)
        require(output.read_bytes() == b"local")

    async def crash():
        # Only terminate the Popen returned for this new private profile, never a discovered PID.
        handles = []
        spawn = browser.spawn

        def capture(profile, **options):
            require(Path(profile) == work / "profiles" / "crash" and options["pipe"])
            info = spawn(profile, **options)
            handles.append(info["process"])
            return info

        with patch.object(browser, "spawn", capture):
            victim = await pool.create("crash", headless=True, driver="playwright", private=True,
                                       browser=executable)
        require(len(handles) == 1 and handles[0].poll() is None)
        gone = asyncio.Event()
        unsubscribe = victim.on_close(lambda _: gone.set())
        try:
            handles[0].kill()
            await asyncio.wait_for(gone.wait(), 10)
            require(not victim.is_alive)
        finally:
            unsubscribe()

    async def shutdown():
        await pool.stop()
        require(session is None or not session.running)

    session = None
    try:
        if await check("status_doctor_launch", start()):
            for action in (navigate, history, choose, download, crash):
                await check(action.__name__, action())
    finally:
        await check("shutdown", shutdown())


async def main(work):
    require(work.name == "work" and work.parent.name.startswith(".windows-test-"))
    require((work.parent / ".owner").is_file() and Path(os.environ["HOME"]) == work / "home")
    require(Path(os.environ["HUTCH_BASE_DIR"]) == work / "profiles")
    results = dict(versions={"hutch": __version__, "playwright": version("playwright")}, cases=[])
    app = web.Application()
    app.router.add_get("/{path:.*}", fixture)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        await exercise(work, f"http://127.0.0.1:{runner.addresses[0][1]}", results)
    finally:
        await runner.cleanup()
    (work / "cases.json").write_text(json.dumps(results))


if __name__ == "__main__":
    asyncio.run(main(Path.cwd()))
