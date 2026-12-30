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


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_edits_cannot_redirect_a_later_action(tmp_path, driver):
    mutations = [
        "b.textContent='Archive'",
        "b.textContent='Save and send'",
        "b.after(b.cloneNode(true))",
        "b.replaceWith(b.cloneNode(true))",
        "b.setAttribute('aria-label','Discard')",
    ]
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("edits", private=True, driver=driver, headless=True)
        page = s._require_page()
        for change in mutations:
            await page.set_content(f"""<title>quiet</title><label>Note<input oninput="{change}"></label>
                <button id=b onclick="document.title='sent'">Save</button>""")
            result = await s.do('type "Note" "Mira"\nclick "Save"\nread document.title', report=True)
            assert await page.title() == "quiet" and result["done"] == 1, change
            assert [row["status"] for row in result["report"]] == ["completed", "not_started"]
            assert result["report"][-1]["reason"] == "element_changed"
            assert "look" in result["error"].lower()


@pytest.mark.asyncio
async def test_replacement_field_cannot_take_next_input(tmp_path):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("edits", private=True, headless=True)
        page = s._require_page()
        await page.set_content("""<label>First<input oninput="b.setAttribute('aria-label','Other')"></label>
            <input id=b aria-label="Last" oninput="document.title='typed'">""")
        result = await s.do('type "First" "A"\ntype "Last" "B"', report=True)
        assert result["done"] == 1 and await page.input_value("#b") == ""
        assert result["report"][-1]["reason"] == "element_changed"


@pytest.mark.asyncio
async def test_edit_expectation_cannot_authorize_renamed_save(tmp_path):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("edits", private=True, headless=True)
        page = s._require_page()
        await page.set_content("""<title>quiet</title>
            <label>Note<input oninput="b.textContent='Save and send'; msg.textContent='Ready'"></label>
            <p id=msg></p><button id=b onclick="document.title='sent'">Save</button>""")
        result = await s.do('type "Note" "Mira" => "Ready"\nclick "Save"', report=True)
        assert result["done"] == 1 and await page.title() == "quiet"
        assert result["report"][-1]["reason"] == "element_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["rename", "clone", "duplicate", "stable", "new"])
async def test_edit_preflight_matches_exact_control(tmp_path, change):
    from unittest.mock import AsyncMock, Mock

    from hutch import Session

    s = Session("local", str(tmp_path))
    tab = Mock(url="about:blank", is_closed=Mock(return_value=False))
    s._active_page = s._require_page = lambda: tab
    run = steps.Run(s)
    run._step_page = tab
    save = '- button "Save" [ref=e1]'
    old = "" if change == "new" else save
    s._aria = AsyncMock(return_value=old)
    prior = await run.page()
    run._before_edit = (prior, run._raw, None)
    clone = save.replace("e1", "e2")
    s._aria.return_value = {"rename": save.replace("Save", "Save and send"), "clone": clone,
                            "duplicate": save + "\n" + clone}.get(change, save)
    action, = steps.parse('click "Save"')
    if change in ("new", "stable"):
        await run._after_edit(action, tab)
        assert (await run.resolve(action.target)).ref == "e1"
    else:
        with pytest.raises(steps._ElementChanged):
            await run._after_edit(action, tab)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [
    'select "Team" "West"', 'select "Colour" "Blue"', 'check "Notify"', 'uncheck "Email"',
    'type "Note" "Mira"\nwait "Ready" 1',
])
async def test_form_changes_do_not_authorize_a_different_submit(tmp_path, action):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("form", private=True, headless=True)
        page = s._require_page()
        await page.set_content("""<title>quiet</title>
            <label>Team<select><option>East</option><option>West</option></select></label>
            <button onclick="b.textContent='Save and send'; blue.hidden=false">Colour</button>
            <div role=option hidden id=blue onclick="this.hidden=true">Blue</div>
            <label>Email<input type=checkbox checked></label>
            <label>Notify<input type=checkbox></label><label>Note<input></label>
            <p id=msg></p><button id=b onclick="document.title='sent'">Save</button>
            <script>document.oninput = () => {
                b.textContent='Save and send'; msg.textContent='Ready'
            }</script>""")
        result = await s.do(action + '\nclick "Save"', report=True)
        assert await page.title() == "quiet"
        assert result["done"] == len(action.splitlines())
        assert result["report"][-1]["reason"] == "element_changed"


@pytest.mark.asyncio
async def test_intermediate_field_cannot_hide_a_changed_submit(tmp_path):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("sequence", private=True, headless=True)
        page = s._require_page()
        await page.set_content("""<title>quiet</title>
            <label>First<input oninput="b.textContent='Save and send'"></label>
            <label>Last<input></label>
            <button id=b onclick="document.title='sent'">Save</button>""")
        result = await s.do('type "First" "Mira"\ntype "Last" "Vogt"\nclick "Save"', report=True)
        assert await page.title() == "quiet"
        assert result["done"] == 2
        assert result["report"][-1]["reason"] == "element_changed"
