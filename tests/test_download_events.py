import asyncio
import json

import pytest

from hutch import Session, commands


@pytest.mark.asyncio
async def test_download_records_pair_interleaved_transfers_and_keep_legacy_rows(tmp_path):
    session = Session("test", str(tmp_path / "p"), headless=True)
    for guid in ("first", "second"):
        session._on_download_begin(dict(guid=guid, url="about:blank", suggestedFilename="same.txt"))
    for guid in ("second", "first"):
        session._on_download_progress(dict(guid=guid, state="completed", receivedBytes=10))
    records = await session.download_events()
    assert [item.seq for item in records] == [1, 2, 3, 4]
    assert records[0].download_id == records[3].download_id
    assert records[1].download_id == records[2].download_id != records[0].download_id
    assert records[-1].received_bytes == 10
    assert all(item.source == "cdp" for item in records)
    assert session.events.since()[0]["type"] == "download"
    rows = await commands.call(session, "download_events", {"after": 3})
    assert json.loads(json.dumps(rows))[0]["state"] == "completed"
    assert await session.download_events(after=4, timeout=.01) == []
    pending = asyncio.create_task(session.download_events(after=4, timeout=30))
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert not session.events._waiters


@pytest.mark.asyncio
async def test_missing_start_and_invalid_cursors(tmp_path):
    session = Session("test", str(tmp_path / "p"), headless=True)
    session._on_download_progress(dict(guid="unknown", state="canceled", receivedBytes=0))
    row, = await session.download_events()
    assert row.state == "canceled" and row.filename is None and row.path is None
    for kwargs in ({"after": -1}, {"after": False}, {"timeout": float("inf")}, {"timeout": -1}):
        with pytest.raises(ValueError):
            await session.download_events(**kwargs)
