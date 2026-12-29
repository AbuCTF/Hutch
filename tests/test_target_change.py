"""Never dispatch the next action on a surviving tab after losing the current one."""

import pytest

from hutch import Pool, steps


@pytest.mark.asyncio
@pytest.mark.parametrize("close", [True, False])
async def test_lost_target_stops_batch_before_identically_named_button(tmp_path, monkeypatch, close):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("worker", headless=True, private=True, driver="playwright")
        page = """data:text/html,<title>quiet</title><button onclick="document.title='sent'">Send</button>"""
        await s.goto(page)
        assert (await s.do("look"))["ok"]
        survivor = s._active_page()
        original = await s.new_page()
        await s.goto(page)
        assert s._active_page() is original and original is not survivor
        dispatch = steps.Run.step

        async def change_after_first_step(run, step, last):
            await dispatch(run, step, last)
            if step.index == 0:
                if close:
                    await original.close()
                else:
                    await s.switch_page(0)

        monkeypatch.setattr(steps.Run, "step", change_after_first_step)
        result = await s.do('look\nclick "Send"', report=True)
        assert await survivor.title() == "quiet"
        assert result["done"] == 1 and not result["ok"], result["error"]
        assert result["report"][1]["status"] == "not_started"
        assert result["report"][1]["reason"] == ("target_closed" if close else "target_changed")
        assert "target" in result["error"] and "line 2" in result["error"]


@pytest.mark.asyncio
async def test_close_during_preparation_cannot_redirect_the_first_click(tmp_path, monkeypatch):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("worker", headless=True, private=True, driver="playwright")
        page = """data:text/html,<title>quiet</title><button onclick="document.title='sent'">Send</button>"""
        await s.goto(page)
        survivor = s._active_page()
        original = await s.new_page()
        await s.goto(page)
        prepare = steps.Run._note_masked

        async def close_after_preparation(run, tab):
            await prepare(run, tab)
            assert tab is original
            await original.close()

        monkeypatch.setattr(steps.Run, "_note_masked", close_after_preparation)
        result = await s.do('click "Send"')
        assert await survivor.title() == "quiet"
        assert result["done"] == 0 and "target" in result["error"] and "report" not in result


@pytest.mark.asyncio
async def test_explicit_tab_close_can_continue_on_the_remaining_tab(tmp_path):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("worker", headless=True, private=True, driver="playwright")
        await s.goto("""data:text/html,<title>quiet</title><button onclick="document.title='sent'">Send</button>""")
        await s.new_page()
        result = await s.do('tab close\nclick "Send"', report=True)
        assert result["ok"] and result["done"] == 2 and result["title"] == "sent"
        assert result["report"][0]["start"]["target_id"] != result["report"][1]["start"]["target_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("close", [False, True])
async def test_target_change_during_resolution_does_not_type_into_matching_field(tmp_path, monkeypatch, close):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("worker", headless=True, private=True, driver="playwright")
        page = 'data:text/html,<label>Name<input></label>'
        await s.goto(page)
        assert (await s.do("look"))["ok"]
        survivor = s._active_page()
        original = await s.new_page()
        await s.goto(page)
        resolve = steps.Run._resolve

        async def change_after_lookup(run, target, wait):
            node = await resolve(run, target, wait)
            if close:
                await original.close()
            else:
                await s.switch_page(0)
            return node

        monkeypatch.setattr(steps.Run, "_resolve", change_after_lookup)
        result = await s.do('type "Name" "sample"\npress Enter', report=True)
        assert await survivor.input_value("input") == ""
        assert result["done"] == 0 and not result["ok"]
        row, = result["report"]
        assert row["status"] == "uncertain" and row["reason"] == "target_changed"


@pytest.mark.asyncio
async def test_explicit_tab_switch_is_a_new_action_boundary(tmp_path):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("worker", headless=True, private=True, driver="playwright")
        await s.goto("""data:text/html,<button onclick="document.title='sent'">Send</button>""")
        target = await s.target_id()
        await s.new_page()
        result = await s.do('tab 0\nclick "Send"', report=True)
        assert result["ok"] and result["title"] == "sent"
        assert result["report"][1]["start"]["target_id"] == target


@pytest.mark.asyncio
async def test_first_target_is_bound_before_recalling_cached_page(tmp_path, monkeypatch):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("worker", headless=True, private=True, driver="playwright")
        page = """data:text/html,<title>quiet</title><button onclick="document.title='sent'">Send</button>"""
        await s.goto(page)
        survivor = s._active_page()
        await s.new_page()
        await s.goto(page)
        recall = steps.Run.recall

        async def switch_during_recall(run):
            await recall(run)
            await s.switch_page(0)

        monkeypatch.setattr(steps.Run, "recall", switch_during_recall)
        result = await s.do('click "Send"', report=True)
        assert await survivor.title() == "quiet"
        assert result["done"] == 0 and result["report"][0]["reason"] == "target_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("verb", ["wait", "click"])
async def test_late_followed_popup_can_receive_a_wait_but_not_a_prepared_click(tmp_path, monkeypatch, verb):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("worker", headless=True, private=True, driver="playwright")
        await s.goto("data:text/html,<title>opener</title>")
        opener = s._active_page()
        prepare = steps.Run._note_masked

        async def popup_during_wait(run, tab):
            await prepare(run, tab)
            if run.s._step == 1:
                async with opener.expect_popup(timeout=5000) as opened:
                    await opener.evaluate("() => {window.open('about:blank')}")
                popup = await opened.value
                await popup.set_content("""<title>child</title><button onclick="document.title='sent'">Arrived</button>""")
                assert s._active_page() is popup

        monkeypatch.setattr(steps.Run, "_note_masked", popup_during_wait)
        result = await s.do(f'look\n{verb} "Arrived"\nlook', report=True)
        assert result["title"] == "child"
        if verb == "wait":
            assert result["ok"] and result["done"] == 3, result["error"]
        else:
            assert not result["ok"] and result["done"] == 1
            assert result["report"][1]["reason"] == "target_changed"
