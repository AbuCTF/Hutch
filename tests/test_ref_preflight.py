"""Presence probes are shared within one preflight only."""

import asyncio
from unittest.mock import AsyncMock, Mock, call

import pytest

from hutch import Pool, Session, reader, steps
from hutch.errors import NotReady


@pytest.mark.asyncio
async def test_repeated_refs_get_one_probe_and_keep_missing_order(tmp_path):
    s = Session("local", str(tmp_path))
    tab = Mock()
    s._require_page = s._active_page = lambda: tab
    s._documents[tab] = {"f2": "f7"}
    tab.locator.return_value.count = AsyncMock(return_value=0)
    s._there = AsyncMock(side_effect=lambda page, selector: selector == "aria-ref=e1")
    selectors = ["#save", "e1", "f7e3", None, "e2", "e1", "f7e3", "e2", "f7e3"]
    assert await s.missing_refs(iter(selectors)) == ["f7e3", "e2", "f7e3", "e2", "f7e3"]
    assert s._there.await_args_list == [
        call(tab, "aria-ref=e1"), call(tab, "aria-ref=f2e3"), call(tab, "aria-ref=e2")
    ]


@pytest.mark.asyncio
async def test_presence_is_not_reused_after_preflight_or_a_step(tmp_path):
    s = Session("local", str(tmp_path))
    tab = Mock()
    s._require_page = s._active_page = lambda: tab
    tab.locator.return_value.count = AsyncMock(return_value=0)
    s._there = AsyncMock(return_value=True)
    assert not await s.missing_refs(["e3"] * 40)
    run = steps.Run(s)
    target = steps.Target(ref="e3")
    assert (await run.resolve(target)).ref == "e3"
    s._there.return_value = False
    with pytest.raises(steps.StepError, match="no longer"):
        await run.resolve(target)
    assert s._there.await_count == 3


@pytest.mark.asyncio
async def test_each_ref_is_translated_on_the_tab_being_probed(tmp_path):
    s = Session("local", str(tmp_path))
    tab, other = Mock(), Mock()
    s._require_page = lambda: tab
    s._active_page = lambda: other
    s._documents[tab] = {"f2": "f1"}
    s._documents[other] = {"f7": "f1"}
    tab.locator.return_value.count = AsyncMock(return_value=0)
    s._there = AsyncMock(return_value=False)
    assert await s.missing_refs(["f1e1"]) == ["f1e1"]
    s._there.assert_awaited_once_with(tab, "aria-ref=f2e1")


@pytest.mark.asyncio
async def test_attached_control_does_not_need_a_temporary_handle(tmp_path):
    s = Session("local", str(tmp_path))
    tab = Mock(wait_for_selector=AsyncMock(side_effect=TimeoutError("handle lookup took over 300 ms")))
    s._require_page = s._active_page = lambda: tab
    tab.locator.return_value.count = AsyncMock(return_value=1)
    assert await s.missing_refs(["e2"] * 20) == []
    tab.locator.assert_called_once_with("aria-ref=e2")
    tab.locator.return_value.count.assert_awaited_once_with()
    tab.wait_for_selector.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_ref_keeps_its_short_grace_period(tmp_path):
    s = Session("local", str(tmp_path))
    tab = Mock(wait_for_selector=AsyncMock(return_value=AsyncMock()))
    s._require_page = s._active_page = lambda: tab
    tab.locator.return_value.count = AsyncMock(return_value=0)
    assert await s.missing_refs(["e1", "e1"]) == []
    tab.wait_for_selector.assert_awaited_once_with("aria-ref=e1", state="attached", timeout=300)
    tab.wait_for_selector.return_value.dispose.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_timed_out_renderer_is_not_evidence_of_removal(tmp_path):
    s = Session("local", str(tmp_path))
    tab = Mock(wait_for_selector=AsyncMock(side_effect=TimeoutError))
    s._require_page = s._active_page = lambda: tab
    tab.locator.return_value.count = AsyncMock(side_effect=asyncio.TimeoutError)
    with pytest.raises(NotReady, match="timed out"):
        await s.missing_refs(["e4", "e5"])
    tab.wait_for_selector.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_during_probe_drains_the_entire_group(tmp_path):
    s = Session("local", str(tmp_path))
    tab = Mock(wait_for_selector=AsyncMock(side_effect=TimeoutError))
    s._require_page = s._active_page = lambda: tab
    both, tasks = asyncio.Event(), set()

    async def blocked():
        tasks.add(asyncio.current_task())
        if len(tasks) == 2:
            both.set()
        await asyncio.Event().wait()

    tab.locator.return_value.count = blocked
    probe = asyncio.create_task(s.missing_refs(["e2", "e2", "e3"]))
    try:
        await asyncio.wait_for(both.wait(), 2)
    finally:
        probe.cancel()
        await asyncio.gather(probe, return_exceptions=True)
    assert probe.cancelled() and len(tasks) == 2 and all(t.cancelled() for t in tasks)


@pytest.mark.asyncio
async def test_one_cancelled_lookup_cannot_leave_a_sibling_running(tmp_path):
    s = Session("local", str(tmp_path))
    tab = Mock()
    s._require_page = s._active_page = lambda: tab
    entered, siblings = asyncio.Event(), []

    async def cancelled():
        await entered.wait()
        raise asyncio.CancelledError

    async def blocked():
        siblings.append(asyncio.current_task())
        entered.set()
        await asyncio.Event().wait()

    tab.locator.side_effect = lambda ref: Mock(count=cancelled if ref == "aria-ref=e2" else blocked)
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(s.missing_refs(["e2", "e3"]), 3)
        assert len(siblings) == 1 and siblings[0].cancelled()
    finally:
        for task in siblings:
            task.cancel()
        await asyncio.gather(*siblings, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_current_and_removed_frame_and_shadow_refs_in_chrome(tmp_path, driver):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("views", private=True, headless=True, driver=driver)
        page = s._require_page()
        await page.set_content("""<button>Main</button>
            <div><template shadowrootmode=open><button>Shadow</button></template></div>
            <iframe srcdoc="<button>Framed</button>"></iframe>""")
        refs = {n.name: n.ref for n in reader.controls(reader.lines(await s.aria_snapshot()))}
        queries = [refs["Framed"], refs["Main"], refs["Shadow"], refs["Framed"]]
        assert not await s.missing_refs(queries)
        async with page.expect_event("framedetached", timeout=10000):
            await page.evaluate("document.querySelector('iframe').remove()")
        assert await s.missing_refs(queries) == [refs["Framed"], refs["Framed"]]
        await page.evaluate("document.querySelector('div').remove()")
        assert await s.missing_refs(queries) == [refs["Framed"], refs["Shadow"], refs["Framed"]]
