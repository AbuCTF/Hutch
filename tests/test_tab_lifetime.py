"""A tab that closes itself must leave the session's live set."""

import gc
import weakref
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session
from hutch.context import Context
from hutch.errors import NotReady


class Page:
    def __init__(self):
        self.listeners = defaultdict(list)

    def on(self, event, fn):
        self.listeners[event].append(fn)

    def emit(self, event, value):
        for fn in list(self.listeners[event]):
            fn(value)


def test_capture_does_not_keep_dead_page_identities():
    ctx = Context()
    pages = [Page() for _ in range(1000)]
    for page in pages:
        ctx.hook_page(page)
        ctx.hook_page(page)
        assert len(page.listeners["request"]) == 1
    assert len(ctx._pages) == 1000
    old = weakref.ref(page)
    del page, pages
    gc.collect()
    assert old() is None and not ctx._pages


def test_clearing_observations_does_not_double_capture_an_open_tab():
    ctx, page = Context(), Page()
    ctx.hook_page(page)
    ctx.clear()
    ctx.hook_page(page)
    page.emit("console", SimpleNamespace(type="log", text="new document", location={}))
    assert [e.text for e in ctx.console.all()] == ["new document"]


def test_closed_targets_leave_only_one_terminal_observation(tmp_path):
    s = Session("worker", str(tmp_path))
    first, other = Page(), Page()
    s._pages = [first, other]
    s._focus = s._front = first
    s._target_jobs[first] = object()
    s._target_ids[first] = "T1"
    s._openers[other] = first
    s._remember_snapshot(first, "about:blank", "first", 10)
    s._documents[first] = {"f1": "f2"}
    s._read_at[first] = 10
    s._on_page_closed(first)
    s._on_page_closed(first)
    assert s._pages == [other] and s._focus is None and s._front is None
    assert first not in s._seen and first not in s._documents and first not in s._read_at
    assert s._openers.get(other) is None
    assert first not in s._target_jobs and s.events.last == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["close", "reorder", "replace"])
async def test_page_enumeration_never_returns_reassigned_indices(tmp_path, change):
    s = Session("worker", str(tmp_path))
    s._context = Mock()
    first, other, new = [Mock(url="about:blank", title=AsyncMock(return_value="Same"),
                              is_closed=Mock(return_value=False)) for _ in range(3)]
    s._pages = [first, other]

    async def changed():
        if change == "close":
            first.is_closed.return_value = True
            s._pages.remove(first)
        elif change == "reorder":
            s._pages.reverse()
        else:
            s._pages = [new, other]
        return "Same"

    first.title.side_effect = changed
    with pytest.raises(NotReady, match="tabs changed"):
        await s.pages()


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_live_tab_count_tracks_external_closes(tmp_path, driver):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("tabs", private=True, driver=driver, headless=True)
        first = s._require_page()
        for index in range(5):
            tab = await s.new_page()
            await tab.set_content(f"<title>Live {index}</title><button>Save</button>")
            assert (await s.page_state(dom_cursor=""))["title"] == f"Live {index}"
            await tab.close()
            assert s._pages == [first] and s._active_page() is first
            assert tab not in s._seen and len(s.context._pages) == 1
        observations = await s.observations(types=["target_closed"])
        assert len({event.target_id for event in observations.items}) == 5
