"""A disposable application worker can disappear independently of the browser."""

import asyncio
import json
import runpy
import sqlite3
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from hutch import Pool

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "receipt.py"


@pytest.fixture
def journal(tmp_path):
    example = runpy.run_path(str(EXAMPLE))
    path = tmp_path / "operations.sqlite"
    example["initialize"](path)
    return path, example["submit_once"]


@pytest.mark.asyncio
async def test_interrupted_attempt_needs_an_exact_receipt(journal):
    path, attempt = journal
    submit = AsyncMock(side_effect=asyncio.CancelledError)
    lookup = AsyncMock(return_value=None)
    with pytest.raises(asyncio.CancelledError):
        await attempt(path, "job", "v1", submit, lookup)
    lookup.assert_not_awaited()
    for receipt in [None, ("other", "v1"), ("job", "v2"), ("job", "v1")]:
        lookup.return_value = receipt
        expected = "confirmed" if receipt == ("job", "v1") else "review"
        assert await attempt(path, "job", "v1", submit, lookup) == expected
    assert await attempt(path, "job", "v2", submit, lookup) == "conflict"
    assert lookup.await_count == 4
    submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_competitors_never_dispatch_together(journal):
    path, attempt = journal
    entered, release = asyncio.Event(), asyncio.Event()

    async def save():
        entered.set()
        await release.wait()

    submit = AsyncMock(side_effect=save)
    lookup = AsyncMock(return_value=None)
    active = asyncio.create_task(attempt(path, "job", "v1", submit, lookup))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert await asyncio.wait_for(attempt(path, "job", "v1", submit, lookup), 5) == "review"
    finally:
        release.set()
        await asyncio.gather(active, return_exceptions=True)
    assert active.result() == "review"
    submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_lost_journal_does_not_authorize_a_fresh_attempt(journal):
    path, attempt = journal
    with pytest.raises(FileExistsError):
        runpy.run_path(str(EXAMPLE))["initialize"](path)
    path.unlink()
    submit = AsyncMock()
    with pytest.raises(sqlite3.Error):
        await attempt(path, "job", "v1", submit, AsyncMock())
    submit.assert_not_awaited()
    assert not path.exists()


@pytest.mark.asyncio
async def test_contended_journal_fails_before_dispatch(journal):
    path, attempt = journal
    submit, lookup = AsyncMock(), AsyncMock()
    lock = sqlite3.connect(path)
    try:
        lock.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError):
            await attempt(path, "job", "v1", submit, lookup)
    finally:
        lock.close()
    submit.assert_not_awaited()
    lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_cancellation_before_dispatch_leaves_reservation_for_review(journal, monkeypatch):
    path, attempt = journal
    submit, lookup = AsyncMock(), AsyncMock(return_value=None)
    original = attempt.__globals__["_reserve"]

    def lose_reply(*args):
        assert original(*args) == "new"
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setitem(attempt.__globals__, "_reserve", lose_reply)
        with pytest.raises(asyncio.CancelledError):
            await attempt(path, "job", "v1", submit, lookup)
    assert await attempt(path, "job", "v1", submit, lookup) == "review"
    submit.assert_not_awaited()


# The host process owns approval and the journal. Its trusted browser worker
# survives loss of the host. Only synthetic operation facts cross this pipe.
_HOST = """
import asyncio, json, runpy, sys
from pathlib import Path
attempt = runpy.run_path(sys.argv[1])["submit_once"]
async def submit():
    print("submit", flush=True)
    input()
async def lookup(key):
    print("lookup", flush=True)
    return tuple(json.loads(input()))
print(asyncio.run(attempt(Path(sys.argv[2]), "job", "v1", submit, lookup)), flush=True)
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_process_loss_after_save_before_acknowledgement(tmp_path, driver, journal):
    path, _ = journal
    ledger = []
    recorded, release = asyncio.Event(), asyncio.Event()

    async def form(request):
        return web.Response(content_type="text/html", text="""
            <form method=post><input type=hidden name=revision value=v1>
            <button>Save</button></form>""")

    async def save(request):
        ledger.append(("job", (await request.post())["revision"]))
        recorded.set()
        await release.wait()
        return web.Response(text="Saved")

    async def host():
        return await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", _HOST, str(EXAMPLE), str(path),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)

    async def receive(proc):
        return (await asyncio.wait_for(proc.stdout.readline(), 15)).strip()

    async def stop(proc):
        if proc.returncode is None:
            proc.kill()
        await asyncio.wait_for(proc.wait(), 10)

    app = web.Application()
    app.router.add_get("/", form)
    app.router.add_post("/", save)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        async with Pool(base_dir=str(tmp_path / "sessions")) as pool:
            session = await pool.create("test", headless=True, private=True, driver=driver)
            await session.goto(f"http://127.0.0.1:{runner.addresses[0][1]}/")
            worker = await host()
            action = None
            try:
                assert await receive(worker) == b"submit"
                action = asyncio.create_task(session.do('click "Save" => "Saved"', report=True))
                await asyncio.wait_for(recorded.wait(), 30)
                await stop(worker)
                assert worker.returncode != 0
            finally:
                release.set()
                await stop(worker)
                if action:
                    await asyncio.wait_for(asyncio.gather(action, return_exceptions=True), 30)
            assert action.result()["ok"]
            worker = await host()
            try:
                assert await receive(worker) == b"lookup"
                worker.stdin.write(json.dumps(ledger[0]).encode() + b"\n")
                await worker.stdin.drain()
                assert await receive(worker) == b"confirmed"
                assert await asyncio.wait_for(worker.wait(), 10) == 0
            finally:
                await stop(worker)
            assert ledger == [("job", "v1")]
    finally:
        release.set()
        await runner.cleanup()
