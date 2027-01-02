"""Find a record in a fixed-height panel that reuses five DOM rows."""

import asyncio
from itertools import pairwise

import pytest
import pytest_asyncio

from hutch import Pool

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module", params=["playwright", "patchright"])
async def worker(request, tmp_path_factory):
    async with Pool(base_dir=str(tmp_path_factory.mktemp("feed"))) as pool:
        yield await pool.create("feed", headless=True, private=True, driver=request.param)


async def _feed(worker, mode, up=False):
    tab = worker._require_page()
    markup = '<div id="mount"></div>'
    if mode == "frame":
        markup = f"""<iframe width="600" height="300" srcdoc='{markup}'></iframe>"""
    await tab.set_content(f"<!doctype html><title>Quiet</title>{markup}")
    frame = tab.frames[-1]
    await frame.evaluate("""([mode, up]) => {
        const mount = document.getElementById("mount");
        const root = mode === "shadow" ? mount.attachShadow({mode: "open"}) : mount;
        root.innerHTML = '<section aria-label="Entries" tabindex="0" style="height:180px;width:460px;overflow:auto;' +
                         'overscroll-behavior:contain"><div style="height:4320px"><div></div></div></section>';
        const feed = root.querySelector("section");
        if (mode === "center") {
            feed.style.cssText += ";position:fixed;left:50%;top:50%;transform:translate(-50%,-50%)";
        }
        const rows = feed.firstChild.firstChild;
        rows.innerHTML = '<div role="listitem" style="height:36px"><span></span> <button>Save</button></div>'.repeat(5);
        window.positions = [];
        function render() {
            const start = Math.floor(feed.scrollTop / 36);
            rows.style.transform = "translateY(" + start * 36 + "px)";
            positions.push(start);
            [...rows.children].forEach((row, i) => {
                row.firstChild.textContent = "Item-" + String(start + i).padStart(4, "0");
                row.lastChild.onclick = () => top.document.title = row.firstChild.textContent;
            });
        }
        feed.onscroll = () => requestAnimationFrame(render);
        feed.scrollTop = up ? feed.scrollHeight : 0;
        render();
    }""", [mode, up])
    return tab, frame


@pytest.mark.parametrize("mode,index", [("panel", 8), ("center", 34), ("shadow", 8), ("frame", 8), ("panel", 106)])
async def test_scroll_until_does_not_skip_recycled_rows(worker, mode, index):
    up = index > 100
    tab, frame = await _feed(worker, mode, up)
    target = "" if mode == "center" else 'region "Entries" '
    item = f"Item-{index:04}"
    command = f'scroll {"up " if up else ""}{target}until "{item}"\nclick "Save" in "{item}"'
    result = await worker.do(command, report=True)
    positions = await frame.evaluate("positions")
    assert result["ok"] and result["done"] == 2, (result["error"], positions)
    assert await tab.title() == item
    assert all(abs(a - b) <= 5 for a, b in pairwise(positions))


async def test_end_of_scroll_is_reported_without_network_capture(worker, monkeypatch):
    await _feed(worker, "panel", up=True)
    monkeypatch.setattr(worker, "context", None)
    result = await worker.do('scroll "Entries" until "Item-0777"', report=True)
    assert not result["ok"] and result["done"] == 0
    assert "did not come up" in result["error"]


async def test_scroll_stops_when_the_route_changes(worker):
    tab, _ = await _feed(worker, "panel")
    await tab.evaluate("""() => {
        window.addEventListener("wheel", () => {
            location.hash = "other-records";
            document.body.innerHTML = '<p>Replacement list</p><button>Save</button>';
            document.querySelector('button').onclick = () => document.title = "wrong";
        }, {once: true});
    }""")
    result = await worker.do('scroll "Entries" until "Replacement list"\nclick "Save"', report=True)
    assert await tab.title() == "Quiet"
    assert not result["ok"] and result["done"] == 0
    assert [(s["status"], s["reason"]) for s in result["report"]] == [("uncertain", "target_changed")]


async def test_cancelled_search_never_issues_another_wheel(worker, monkeypatch):
    tab, _ = await _feed(worker, "center")
    sent = asyncio.Event()
    wheel = tab.mouse.wheel
    calls = []

    async def interrupt(x, y):
        calls.append((x, y))
        await wheel(x, y)
        sent.set()
        await asyncio.Future()

    monkeypatch.setattr(tab.mouse, "wheel", interrupt)
    task = asyncio.create_task(worker.do('scroll until "Item-0034"\nclick "Save" in "Item-0034"'))
    try:
        await asyncio.wait_for(sent.wait(), 10)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and len(calls) == 1 and not worker.events._waiters
    assert (await worker.do("look"))["ok"]
    assert await tab.title() == "Quiet"


@pytest.mark.parametrize("change", ["replace", "rename"])
async def test_scroll_stays_with_the_requested_region(worker, change):
    tab, _ = await _feed(worker, "panel")
    await tab.evaluate("""change => {
        const panel = document.querySelector("section");
        panel.addEventListener("wheel", () => {
            const replacement = change === "replace" ? panel.cloneNode(false) : panel;
            if (change === "replace") panel.replaceWith(replacement);
            else replacement.setAttribute("aria-label", "Other records");
            replacement.innerHTML = "<p>New list</p><button>Confirm</button>";
            replacement.querySelector("button").onclick = () => document.title = "wrong";
        }, {once: true});
    }""", change)
    result = await worker.do('scroll region "Entries" until "New list"\nclick "Confirm"', report=True)
    assert await tab.title() == "Quiet"
    assert not result["ok"] and result["done"] == 0
    assert [(s["status"], s["reason"]) for s in result["report"]] == [("uncertain", "target_changed")]
