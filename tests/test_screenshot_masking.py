import os
import shutil

import pytest
import pytest_asyncio

from hutch.pool import Pool

_TEST_BASE = os.path.expanduser("~/.hutch/test-mask-profiles")

# A password field the site renders UNMASKED (type=text, "show password" default), the swapcard leak,
# plus a real password field and a benign field that must stay legible in evidence.
_PAGE = """data:text/html,
<html><body>
<input type="password" id="pw" value="real-pw-1234">
<input type="text" name="password" id="shown" value="shown-pw-5678">
<input type="text" name="email" id="email" value="user@example.com">
</body></html>
"""


@pytest_asyncio.fixture
async def pool():
    if os.path.isdir(_TEST_BASE):
        shutil.rmtree(_TEST_BASE)
    os.makedirs(_TEST_BASE, exist_ok=True)
    p = Pool(base_dir=_TEST_BASE, max_sessions=3)
    await p.start()
    yield p
    await p.stop()
    if os.path.isdir(_TEST_BASE):
        shutil.rmtree(_TEST_BASE)


async def _security(s, selector):
    return await s.evaluate(
        f"getComputedStyle(document.querySelector('{selector}')).webkitTextSecurity")


@pytest.mark.asyncio
class TestScreenshotMasking:

    async def test_shown_password_is_masked_and_restored(self, pool):
        s = await pool.create("mask-shown", headless=True)
        await s.goto(_PAGE)
        page = s._active_page()

        assert await _security(s, "#shown") == "none"  # site shows it in cleartext

        await s._mask_secrets(page)
        assert await _security(s, "#shown") == "disc"   # password-named field hidden
        assert await _security(s, "#email") == "none"   # benign field untouched
        assert await s.evaluate("document.querySelector('#shown').hasAttribute('data-hutch-mask-ts')")

        await s._unmask_secrets(page)
        assert await _security(s, "#shown") == "none"   # restored
        assert await s.evaluate("document.querySelector('#shown').hasAttribute('data-hutch-mask-ts')") is False

    async def test_screenshot_masks_by_default_and_leaves_no_residue(self, pool):
        s = await pool.create("mask-shot", headless=True)
        await s.goto(_PAGE)
        png = await s.screenshot()
        assert isinstance(png, bytes) and len(png) > 100
        # the capture restored the DOM: no mask markers and the shown field is cleartext again
        assert await _security(s, "#shown") == "none"
        assert await s.evaluate(
            "document.querySelectorAll('[data-hutch-mask-ts],[data-hutch-mask-f]').length") == 0

    async def test_reveal_secrets_opt_out_does_not_mask(self, pool):
        s = await pool.create("mask-opt", headless=True)
        await s.goto(_PAGE)
        page = s._active_page()
        await s.screenshot(mask_secrets=False)
        # opt-out path never touched the field
        assert await s.evaluate(
            "document.querySelectorAll('[data-hutch-mask-ts]').length") == 0
