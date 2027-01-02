"""A visible button near the edge of a feed must keep its record."""

import pytest
import pytest_asyncio

from hutch import Pool, steps

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module", params=["playwright", "patchright"])
async def worker(request, tmp_path_factory):
    async with Pool(base_dir=str(tmp_path_factory.mktemp("click"))) as pool:
        yield await pool.create("click", headless=True, private=True, driver=request.param)


async def _button(worker, *, shadow, offscreen=False, recycle=True):
    tab = worker._require_page()
    await tab.set_content("<!doctype html><title>Quiet</title><main></main>")
    await tab.evaluate("""([shadow, offscreen, recycle]) => {
        const main = document.querySelector('main');
        const root = shadow ? main.attachShadow({mode: 'open'}) : main;
        root.innerHTML = '<section style="height:180px;overflow:auto">' +
            '<div style="height:144px"></div><div role=listitem><span>R-4</span> <button>Save</button></div>' +
            '<div style="height:900px"></div></section>';
        const panel = root.querySelector('section'), name = root.querySelector('span');
        if (offscreen) panel.firstChild.style.height = '600px';
        if (recycle) panel.onscroll = () => name.textContent = 'R-5';
        window.writes = [];
        root.querySelector('button').onclick = () => writes.push(name.textContent);
        window.panel = panel;
    }""", [shadow, offscreen, recycle])
    return tab


@pytest.mark.parametrize("shadow", [False, True])
@pytest.mark.parametrize("review", [False, True])
async def test_visible_button_needs_no_recentering(worker, shadow, review):
    tab = await _button(worker, shadow=shadow)
    approve = (lambda *_: True) if review else None
    result = await worker.do('click "Save" in "R-4"', before=approve, report=True)
    assert await tab.evaluate("[panel.scrollTop, writes]") == [0, ["R-4"]]
    assert result["ok"] and result["done"] == 1


@pytest.mark.parametrize("shadow", [False, True])
async def test_reveal_offscreen_button_and_click_once(worker, shadow):
    tab = await _button(worker, shadow=shadow, offscreen=True, recycle=False)
    result = await worker.do('click "Save" in "R-4"', report=True)
    assert result["ok"] and result["done"] == 1
    assert await tab.evaluate("panel.scrollTop") > 0
    assert await tab.evaluate("writes") == ["R-4"]


@pytest.mark.parametrize("shadow", [False, True])
async def test_scrolling_cannot_transfer_a_click_to_a_different_record(worker, shadow):
    tab = await _button(worker, shadow=shadow, offscreen=True)
    result = await worker.do('click "Save" in "R-4"\nlook', report=True)
    assert await tab.evaluate("panel.scrollTop") > 0
    assert await tab.evaluate("writes") == []
    assert not result["ok"] and result["done"] == 0
    assert len(result["report"]) == 1
    assert "changed while scrolling" in result["error"]


@pytest.mark.parametrize("address", ["name", "checked_ref"])
async def test_scroll_cannot_transfer_a_click_to_a_renamed_button(worker, address):
    tab = await _button(worker, shadow=True, offscreen=True, recycle=False)
    await tab.evaluate("""() => {
        panel.onscroll = () => panel.querySelector("button").textContent = "Delete";
    }""")
    target = '"Save"'
    if address == "checked_ref":
        view = await worker.do("look")
        ref = next(word for word in view["said"][0].split() if steps._REF.fullmatch(word))
        target = f'{ref} "Save"'
    result = await worker.do(f"click {target}", report=True)
    assert await tab.evaluate("panel.scrollTop") > 0
    assert await tab.evaluate("writes") == []
    assert not result["ok"] and "changed while scrolling" in result["error"]


@pytest.mark.parametrize("scoped", [True, False])
async def test_waiting_for_a_cover_cannot_transfer_the_click(worker, monkeypatch, scoped):
    tab = worker._require_page()
    await tab.set_content("""<title>Quiet</title>
        <div role=listitem><span id=record>R-4</span>
          <button id=action onclick="document.title=record.textContent">Save</button></div>
        <div id=cover style="position:fixed;inset:0">Refreshing</div>""")
    on = worker._on
    seen = []

    async def refresh(page, ref, script, *args):
        result = await on(page, ref, script, *args)
        if script == steps._COVER_JS and result:
            seen.append(result)
            if scoped:
                await tab.evaluate("record.textContent = 'R-5'; cover.remove()")
            else:
                await tab.evaluate("action.textContent = 'Delete'; cover.remove()")
        return result

    monkeypatch.setattr(worker, "_on", refresh)
    result = await worker.do('click "Save" in "R-4"' if scoped else 'click "Save"', report=True)
    assert len(seen) == 1
    assert await tab.title() == "Quiet"
    assert not result["ok"] and result["done"] == 0
    assert "changed while" in result["error"]
