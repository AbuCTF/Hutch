"""An embedded client using only the public Python API and the core driver."""

import pytest

from hutch import Pool


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_embedded_consumer_can_resume_after_startup_and_receive_a_download(tmp_path):
    page = tmp_path / "welcome.html"
    page.write_text('<title>Ready</title><a download="note.txt" href="data:text/plain,hello">Save</a>')
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        session = await pool.create("embedded", driver="playwright", private=True, headless=True)
        await session.goto(page.as_uri())
        assert "Save" in str(await session.snapshot())
        cursor = session.events.last
        result = await session.expect_download("a", save_path=str(tmp_path / "note.txt"), timeout=10)
        assert result["suggested_filename"] == "note.txt"
        assert (tmp_path / "note.txt").read_bytes() == b"hello"
        events = session.events.since(cursor, {"download"})
        records = await session.download_events(after=cursor)
        assert records[0].seq == events[0]["seq"]
        assert any(r.state == "completed" and r.download_id == records[0].download_id for r in records)
        assert events[0]["state"] == "started"
        assert any(event["state"] == "completed" for event in events)
    assert not session.is_alive and not session.running


def test_embedded_status_checks_only_the_requested_runtime(tmp_path, monkeypatch):
    import json
    import sys

    from hutch import __version__, doctor

    def unexpected(*args, **kwargs):
        pytest.fail("embedded status must not inspect profiles, agents or launch a process")

    for name in ("_attachable", "_agents", "_test_page", "_computer"):
        monkeypatch.setattr(doctor, name, unexpected)
    missing = tmp_path / "private" / "browser"
    status = doctor.embedded_status(browser=str(missing))
    assert status["schema"] == 1 and status["version"] == __version__
    assert status["code"] == "BROWSER_MISSING"
    assert str(tmp_path) not in json.dumps(status)
    assert not missing.parent.exists()
    assert doctor.embedded_status(browser=str(tmp_path))["code"] == "BROWSER_NOT_EXECUTABLE"

    # A file check cannot establish that an executable actually speaks CDP.
    status = doctor.embedded_status(browser=sys.executable)
    assert status["state"] == "unprobed" and status["code"] is None
    assert status["driver"] == "playwright" and status["driverVersion"]
    assert sys.executable not in json.dumps(status)


def test_missing_driver_blocks_preflight_before_browser_lookup(monkeypatch):
    from importlib import metadata

    from hutch import browser, doctor

    def missing(name):
        assert name == "playwright"
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", missing)
    monkeypatch.setattr(browser, "find_executable", lambda _: pytest.fail("unexpected lookup"))
    status = doctor.embedded_status()
    assert status["state"] == "blocked" and status["code"] == "DRIVER_MISSING"
    assert status["driverVersion"] is None
