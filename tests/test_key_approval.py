"""A key without an explicit selector still has a specific recipient."""

import asyncio

import pytest
import pytest_asyncio

from hutch import Pool

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module", params=["playwright", "patchright"])
async def editor(request, tmp_path_factory):
    async with Pool(base_dir=str(tmp_path_factory.mktemp("focus"))) as pool:
        yield await pool.create("editor", private=True, headless=True, driver=request.param)


async def _document(editor, layout):
    page = editor._require_page()
    fields = '<input aria-label="Note" id="a"><input aria-label="Note" id="b">'
    await page.set_content("<title>Draft</title><main></main>")
    if layout == "frame":
        await page.evaluate("""html => {
            for (let i = 0; i < 2; i++) {
                const frame = document.createElement("iframe");
                document.body.appendChild(frame);
                frame.contentDocument.body.innerHTML = html;
            }
        }""", fields)
        root = "frames[0].document"
    elif layout == "shadow":
        await page.evaluate("""html => {
            document.querySelector("main").attachShadow({mode: "open"}).innerHTML = html;
        }""", fields)
        root = "document.querySelector('main').shadowRoot"
    else:
        await page.evaluate("html => document.querySelector('main').innerHTML = html", fields)
        root = "document"
    await page.evaluate("""() => {
        for (const win of [window, ...Array.from(frames)]) {
            win.document.onkeydown = event => {
                event.preventDefault();
                document.title = "Key dispatched";
            };
        }
    }""")
    if layout != "body":
        await page.evaluate(f"{root}.getElementById('a').focus()")
    return page, root


@pytest.mark.parametrize("layout, mutate", [
    ("body", "root.getElementById('b').focus()"),
    ("plain", "root.getElementById('b').focus()"),
    ("plain", "const copy = a.cloneNode(); a.replaceWith(copy); copy.focus()"),
    ("frame", "frames[1].document.getElementById('a').focus()"),
    ("shadow", "root.getElementById('b').focus()"),
])
async def test_key_stops_on_recipient_change(editor, layout, mutate):
    page, root = await _document(editor, layout)
    asked, clips = [], []

    async def approve(line, element):
        asked.append(element)
        await page.evaluate(f"() => {{ const root = {root}, a = root.getElementById('a'); {mutate} }}")
        return True

    result = await editor.do("press Control+x\npress Enter", before=approve, report=True,
                             on_clipboard_shortcut=lambda index, action: clips.append((index, action)))
    assert await page.title() == "Draft" and not clips
    assert len(asked) == 1
    assert asked[0] is None if layout == "body" else asked[0]["name"] == "Note"
    assert not result["ok"] and result["done"] == 0 and len(result["report"]) == 1
    assert "changed while it was being approved" in result["error"]


@pytest.mark.parametrize("layout", ["plain", "body", "frame", "shadow"])
async def test_unchanged_recipient_accepts_one_key(editor, layout):
    page, _ = await _document(editor, layout)
    asked = []
    result = await editor.do("press Enter", before=lambda line, element: asked.append(element) or True)
    assert result["ok"] and result["done"] == 1 and await page.title() == "Key dispatched"
    assert len(asked) == 1
    assert asked[0] is None if layout == "body" else asked[0]["name"] == "Note"


async def test_cancelled_key_approval_releases_batch(editor):
    page, _ = await _document(editor, "frame")
    entered = asyncio.Event()

    async def hold(line, element):
        entered.set()
        await asyncio.Future()

    task = asyncio.create_task(editor.do("press Enter", before=hold))
    try:
        await asyncio.wait_for(entered.wait(), 10)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await page.title() == "Draft"
    assert (await editor.do("press Enter", before=lambda *_: True))["ok"]


@pytest.mark.parametrize("outcome", ["approve", "reject", "cancel"])
async def test_key_releases_frame_and_field_handles(editor, monkeypatch, outcome):
    page, _ = await _document(editor, "frame")
    opened, disposed = [], []

    def track(frame):
        original = frame.evaluate_handle

        async def acquire(*args, **kwargs):
            handle = await original(*args, **kwargs)
            dispose = handle.dispose
            opened.append(handle)

            async def release():
                await dispose()
                disposed.append(handle)

            monkeypatch.setattr(handle, "dispose", release)
            return handle

        monkeypatch.setattr(frame, "evaluate_handle", acquire)

    for frame in page.frames:
        track(frame)

    async def approve(*args):
        if outcome == "cancel":
            raise asyncio.CancelledError
        return outcome == "approve"

    result = await editor.do("press Enter", before=approve)
    assert result["ok"] == (outcome == "approve")
    assert len(opened) >= 2
    assert len(opened) == len(disposed) and set(opened) == set(disposed)
