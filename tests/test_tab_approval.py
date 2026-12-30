"""An index is not a durable approval for whichever tab later occupies that slot."""

from unittest.mock import AsyncMock

import pytest

from hutch import Pool, steps

pytestmark = pytest.mark.asyncio

_PAGE = """data:text/html,<title>quiet</title><button onclick="document.title='sent'">Send</button>"""


@pytest.mark.parametrize("driver", ["playwright", "patchright"])
@pytest.mark.parametrize("change", ["before_approval", "close", "reload", "close_after_reload"])
async def test_approved_tab_step_cannot_move_to_the_wrong_document(tmp_path, monkeypatch, driver, change):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("review", headless=True, private=True, driver=driver)
        await s.goto(_PAGE)
        original = s._require_page()
        survivor = await s.new_page()
        await survivor.goto(_PAGE)
        active = await s.new_page()
        await active.goto(_PAGE)
        assert s._active_page() is active
        prepared = steps.Run._note_masked
        asked = []

        async def prepare(run, tab):
            await prepared(run, tab)
            if change == "before_approval" and run.s._step == 0:
                await original.close()

        async def approve(step, element):
            asked.append(step["verb"])
            if step["verb"] == "tab":
                if change == "close":
                    await original.close()
                elif change == "reload":
                    await original.reload()
                elif change == "close_after_reload":
                    await active.reload()
            return True

        monkeypatch.setattr(steps.Run, "_note_masked", prepare)
        command = "tab close" if change == "close_after_reload" else "tab 0"
        result = await s.do(command + '\nclick "Send"', report=True, before=approve)
        assert await survivor.title() == "quiet"
        if not original.is_closed():
            assert await original.title() == "quiet"
        assert not active.is_closed() and s._active_page() is active
        assert not result["ok"] and result["done"] == 0
        row, = result["report"]
        assert row["status"] == "not_started" and row["reason"] == "target_changed"
        assert asked == ([] if change == "before_approval" else ["tab"])


@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_a_tab_step_reads_only_the_requested_final_view(tmp_path, driver):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("counts", headless=True, private=True, driver=driver)
        await s.goto(_PAGE)
        target = await s.target_id()
        await s.new_page()
        read = s._aria = AsyncMock(wraps=s._aria)
        result = await s.do("tab 0", report=True, before=lambda *_: True)
        assert result["ok"] and result["title"] == "quiet"
        assert result["report"][0]["end"]["target_id"] == target
        assert "Send" in result["page"]
        read.assert_awaited_once()
        read.reset_mock()
        result = await s.do("tab close", report=True)
        assert result["ok"] and result["report"][0]["end"]["target_id"] != target
        read.assert_awaited_once()


@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_approver_can_check_the_intended_tab_by_id(tmp_path, driver):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("selection", headless=True, private=True, driver=driver)
        await s.goto(_PAGE)
        target = await s.target_id()
        await s.new_page()
        original = await s.target_id()
        decisions = []

        def approve(step, element):
            decisions.append((step["tab"], step["tab_target"]))
            return True

        result = await s.do("tab 0\ntab close", before=approve, report=True)
        assert result["ok"] and result["done"] == 2, result.get("error")
        stream = result["report"][0]["start"]["stream_id"]
        assert decisions == [(1, {"index": 0, "target_id": target, "stream_id": stream}),
                             (1, {"index": 1, "target_id": target, "stream_id": stream})]
        assert await s.target_id() == original
