"""Hidden controls cannot transfer a pointer click to an unrelated element."""

import pytest
import pytest_asyncio

from hutch import Pool
from hutch.errors import NotReady

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module", params=["playwright", "patchright"])
async def worker(request, tmp_path_factory):
    async with Pool(base_dir=str(tmp_path_factory.mktemp("recipient"))) as pool:
        yield await pool.create("recipient", headless=True, private=True, driver=request.param)


_HIDDEN = 'style="position:absolute;opacity:0;width:1px;height:1px;pointer-events:none"'
_WRONG = '<button type=button id=wrong onclick="document.title=\'wrong\'">Other</button>'
_CONTROL = f'<input type=checkbox id=target {_HIDDEN}>'
_TOGGLE = '<button role=checkbox aria-checked=false type=button onclick="document.title=\'wrong\'">Option</button>'


@pytest.mark.parametrize("markup", [
    _CONTROL + _WRONG,
    _CONTROL.replace("id=target", "id=target aria-labelledby=wrong") + _WRONG,
    _TOGGLE + _CONTROL.replace("id=target", 'id=target aria-hidden=true') + _TOGGLE,
    _CONTROL + '<label for=target>' + _WRONG + '</label>',
    _CONTROL + '<label for=target>Notify</label>' + _WRONG.replace("id=wrong", 'style="position:fixed;inset:0"'),
    '<input type=checkbox id=target onclick="document.title=\'wrong\'">' +
    _CONTROL.replace("id=target", "id=target class=chosen") + '<label for=target>Other</label>',
], ids=["unrelated", "naming-only", "ambiguous", "nested-action", "covered", "another-control"])
async def test_hidden_control_needs_a_confirmed_recipient(worker, markup):
    tab = worker._require_page()
    await tab.set_content("<title>Quiet</title><main>" + markup + "</main>")
    selector = ".chosen" if "class=chosen" in markup else "#target"
    caught = None
    try:
        await worker.click(selector, wait_after=None)
    except NotReady as error:
        caught = error
    assert await tab.title() == "Quiet"
    assert caught and "click" in str(caught) and "Other" not in str(caught)


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("opacity", ["0", "0.4"])
async def test_transparent_button_cannot_press_the_button_beneath_it(worker, review, opacity):
    tab = worker._require_page()
    await tab.set_content("""<title>Quiet</title>
        <style>button {position:absolute;inset:20px auto auto 20px;width:120px;height:60px}</style>
        <button onclick="document.title='wrong'">Discard</button>
        <button style="opacity:OPACITY;pointer-events:none">Save</button>""".replace("OPACITY", opacity))
    result = await worker.do('click "Save"\nlook', before=(lambda *_: True) if review else None, report=True)
    assert await tab.title() == "Quiet"
    assert not result["ok"] and result["done"] == 0 and len(result["report"]) == 1
    assert "click" in result["error"]


@pytest.mark.parametrize("shadow", [False, True])
async def test_hidden_checkbox_can_still_use_its_own_label(worker, shadow):
    tab = worker._require_page()
    await tab.set_content("<title>Quiet</title><main></main>")
    await tab.evaluate("""([shadow, contents]) => {
        const host = document.querySelector("main");
        const root = shadow ? host.attachShadow({mode: "open"}) : host;
        root.innerHTML = contents;
        const target = root.querySelector("input");
        target.onchange = () => document.title = "" + target.checked;
    }""", [shadow, _CONTROL + '<label for=target><span>Notify</span></label>'])
    await worker.click("#target", wait_after=None)
    assert await tab.title() == "true"


async def test_direct_click_never_falls_through_a_disabled_pointer(worker):
    tab = worker._require_page()
    await tab.set_content("""<title>Quiet</title>
        <style>button {position:absolute;inset:20px auto auto 20px;width:120px;height:60px}</style>
        <button onclick="document.title='wrong'">Discard</button>
        <button id=save style="pointer-events:none">Save</button>""")
    with pytest.raises(NotReady, match="click"):
        await worker.click("#save", wait_after=None)
    assert await tab.title() == "Quiet"


async def test_missing_frame_confirmation_cannot_authorize_a_coordinate_click(worker, monkeypatch):
    tab = worker._require_page()
    await tab.set_content(f"<title>Quiet</title>{_CONTROL}<label for=target>Notify</label>")

    async def not_reached(*args):
        return False

    monkeypatch.setattr(worker, "_reaches", not_reached)
    with pytest.raises(NotReady, match="click"):
        await worker.click("#target", wait_after=None)
    assert not await tab.is_checked("#target")


async def test_pointer_recipient_changes_before_an_approved_click(worker, monkeypatch):
    tab = worker._require_page()
    await tab.set_content("""<title>Quiet</title>
        <style>button {position:absolute;inset:20px auto auto 20px;width:120px;height:60px}</style>
        <button onclick="document.title='wrong'">Cancel</button>
        <button id=save>Save</button>""")
    original = worker._click_point
    reviewed = []

    def approve(step, control):
        reviewed.append(control["name"])
        return True

    async def show_cover(*args, **kwargs):
        if reviewed:
            await tab.evaluate("document.getElementById('save').style.pointerEvents = 'none'")
        return await original(*args, **kwargs)

    monkeypatch.setattr(worker, "_click_point", show_cover)
    result = await worker.do('click "Save"\nlook', before=approve, report=True)
    assert reviewed == ["Save"]
    assert await tab.title() == "Quiet"
    assert not result["ok"] and result["done"] == 0
    assert "cannot confirm" in result["error"]


async def test_frame_error_never_confirms_a_pointer_hit(worker, monkeypatch):
    from unittest.mock import AsyncMock

    from hutch import driver

    tab = worker._require_page()
    await tab.set_content(f"<title>Quiet</title>{_CONTROL}<label for=target>Notify</label>")
    frame = AsyncMock()
    frame.evaluate.side_effect = driver.ERRORS[0]("frame gone")
    point = await worker._click_point(tab, "#target")
    assert point["hit"]
    monkeypatch.setattr(worker, "_click_point", AsyncMock(return_value={**point, "frame": frame}))
    with pytest.raises(NotReady, match="click"):
        await worker.click("#target", wait_after=None)
    assert not await tab.is_checked("#target")


@pytest.mark.parametrize("markup", [
    '<form id=other></form><form>' + _TOGGLE.replace('type=button', 'type=button form=other') + _CONTROL + '</form>',
    _CONTROL + '<div>Separate item</div>' + _TOGGLE,
    _CONTROL.replace("id=target", 'id=target aria-label=Notify') + _TOGGLE.replace('role=checkbox', 'role=checkbox aria-label=Archive'),
    _CONTROL + _TOGGLE.replace("aria-checked=false", "aria-checked=unknown"),
], ids=["different-form", "separate", "different-label", "unknown-state"])
async def test_lookalike_checkbox_is_not_a_safe_substitute(worker, markup):
    tab = worker._require_page()
    await tab.set_content("<title>Quiet</title><div>" + markup.replace("id=target", "id=target aria-hidden=true") + "</div>")
    caught = None
    try:
        await worker.click("#target", wait_after=None)
    except NotReady as error:
        caught = error
    assert await tab.title() == "Quiet"
    assert caught and "click" in str(caught)
