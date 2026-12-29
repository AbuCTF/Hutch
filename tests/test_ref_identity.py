"""A name supplied with a ref checks identity, even when the name is unique."""

import pytest

from hutch import Pool, steps


async def _button_ref(session):
    result = await session.do("look")
    assert result["ok"]
    ref, = [word for word in result["said"][0].split() if steps._REF.fullmatch(word)]
    return ref


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
@pytest.mark.parametrize("change", ["clone", "navigate"])
async def test_named_ref_cannot_follow_a_replacement(tmp_path, driver, change):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        session = await pool.create("worker", headless=True, private=True, driver=driver)
        page = """data:text/html,<title>quiet</title><button onclick="document.title='sent'">Send</button>"""
        await session.goto(page)
        original = await _button_ref(session)
        tab = session._require_page()
        if change == "clone":
            await tab.evaluate("() => { const b = document.querySelector('button'); b.replaceWith(b.cloneNode(true)) }")
        else:
            await session.goto(page + "<p>Second document</p>")
        current = await _button_ref(session)
        assert current != original

        result = await session.do(f'click {original} "Send"', report=True)
        assert await tab.title() == "quiet"
        assert not result["ok"] and result["done"] == 0
        assert original in result["error"] and "no longer" in result["error"]
        assert (await session.do(f'click {current} "Send"'))["title"] == "sent"
