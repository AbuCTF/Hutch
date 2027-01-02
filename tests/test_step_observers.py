"""Waiting for a page change must release the browser-side registration too."""

import asyncio
from types import SimpleNamespace

import pytest

from hutch import Pool, steps

pytestmark = pytest.mark.asyncio


_TRACK = """() => {
    const counts = globalThis.counts = {added: 0, removed: 0};
    globalThis.ready = new Promise(resolve => {
        globalThis.MutationObserver = class extends MutationObserver {
            observe(...args) {
                super.observe(...args);
                if (!this.active) {
                    this.active = true;
                    counts.added++;
                    resolve();
                }
            }
            disconnect() {
                super.disconnect();
                if (this.active) {
                    this.active = false;
                    counts.removed++;
                }
            }
        };
    });
}"""


@pytest.mark.parametrize("driver", ["playwright", "patchright"])
@pytest.mark.parametrize("finish", ["timeout", "cancel", "change", "overlap"])
async def test_quiet_page_releases_observers(tmp_path, driver, finish):
    async with Pool(base_dir=str(tmp_path)) as pool:
        session = await pool.create("quiet", driver=driver, private=True, headless=True)
        tab = session._require_page()
        await tab.set_content("<main>Quiet</main>")
        await tab.evaluate(_TRACK)
        run = steps.Run(session)
        if finish == "timeout":
            for _ in range(4):
                await run._stir(0.1)
        else:
            wait = asyncio.create_task(run._stir(30))
            try:
                await asyncio.wait_for(tab.evaluate("ready"), 5)
                if finish == "cancel":
                    wait.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await wait
                else:
                    if finish == "overlap":
                        await run._stir(0.1)
                        assert not wait.done()
                        counts = await tab.evaluate("counts")
                        assert counts["added"] - counts["removed"] == 1
                    await tab.evaluate("document.title = 'Changed'")
                    await asyncio.wait_for(wait, 5)
            finally:
                wait.cancel()
                await asyncio.gather(wait, return_exceptions=True)
        counts = await tab.evaluate("counts")
        assert counts["added"] > 0
        assert counts["added"] == counts["removed"]


async def test_repeated_cancellation_does_not_abandon_browser_cleanup():
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    stopped = []

    async def evaluate(script, *args):
        if not started.is_set():
            started.set()
            await asyncio.Future()
        else:
            cleaning.set()
            await release.wait()
            stopped.append(True)

    tab = SimpleNamespace(evaluate=evaluate, is_closed=lambda: False)
    worker = SimpleNamespace(_active_page=lambda: tab, _clock=None, _followed_tab=None)
    active = asyncio.create_task(steps.Run(worker)._stir(30))
    await asyncio.wait_for(started.wait(), 2)
    active.cancel()
    try:
        await asyncio.wait_for(cleaning.wait(), 2)
        active.cancel()
        await asyncio.sleep(0)
        assert not active.done()
    finally:
        release.set()
        await asyncio.gather(active, return_exceptions=True)
    assert active.cancelled() and stopped == [True]
