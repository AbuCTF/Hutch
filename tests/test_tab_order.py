import pytest

from hutch import browser, cli


@pytest.mark.asyncio
async def test_page_targets_numbering_is_stable_across_calls(monkeypatch):
    # Chrome returns getTargets in an order that can change between calls; the same two calls that back
    # `hutch tabs` and `hutch call --tab N` must agree, or --tab N drives the wrong tab.
    pages = [
        {"targetId": "c", "type": "page", "url": "about:blank"},
        {"targetId": "a", "type": "page", "url": "http://x/mail"},
        {"targetId": "b", "type": "page", "url": "http://x/work"},
    ]
    orders = [pages, list(reversed(pages))]

    async def fake(ws, method, *a, **k):
        return {"targetInfos": orders.pop(0) + [{"targetId": "w", "type": "worker"}]}

    monkeypatch.setattr(browser, "cdp_call", fake)
    first = [t["targetId"] for t in await cli._page_targets("ws://x")]
    second = [t["targetId"] for t in await cli._page_targets("ws://x")]
    assert first == second == ["a", "b", "c"]
