"""Filling a text of several lines never presses Enter, whatever the page does to the field."""

import os
import shutil

import pytest
import pytest_asyncio

from hutch.pool import Pool

_TEST_BASE = os.path.expanduser("~/.hutch/test-filllines-profiles")
_TEXT = "Hi Ada,\n\nsee you\tin June.\n"
_SENDS = "onkeydown=\"if (event.key === 'Enter' || event.key === 'Tab') document.title += '!'\""
_FIELDS = {
    "editor": f"<div id=f contenteditable style='height:60px' {_SENDS}>old</div>",
    "trims": f"<textarea id=f {_SENDS} oninput=\"this.value = this.value.trim()\">old</textarea>",
    "one line": f"<form onsubmit=\"document.title += '!'; return false\"><input id=f value=old {_SENDS}></form>",
    "clears once": f"""<textarea id=f {_SENDS}></textarea><script>let n = 0;
        f.oninput = () => {{ if (!n++) setTimeout(() => f.value = '', 50) }}</script>""",
    "editor that clears once": f"""<div id=f contenteditable style='height:60px' {_SENDS}></div><script>let n = 0;
        f.oninput = () => {{ if (!n++) setTimeout(() => f.textContent = '', 50) }}</script>""",
    "one line that clears once": f"""<form onsubmit="document.title += '!'; return false"><input id=f {_SENDS}></form>
        <script>let n = 0; f.oninput = () => {{ if (!n++) setTimeout(() => f.value = '', 50) }}</script>""",
}


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def pool():
    shutil.rmtree(_TEST_BASE, ignore_errors=True)
    async with Pool(base_dir=_TEST_BASE) as p:
        yield p
    shutil.rmtree(_TEST_BASE, ignore_errors=True)


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("humanize", [False, True])
async def test_a_text_of_several_lines_is_filled_and_nothing_is_sent(pool, humanize):
    s = await pool.create(f"lines{humanize:d}", headless=True, humanize=humanize)
    page = await s.new_page()
    for name, field in _FIELDS.items():
        await page.set_content(f"<title>quiet</title>{field}")
        await s.fill("#f", _TEXT)
        held = await page.evaluate("f.value ?? f.innerText")
        assert "".join(held.split()) == "HiAda,seeyouinJune.", (name, held)
        assert await page.title() == "quiet", (name, held)
