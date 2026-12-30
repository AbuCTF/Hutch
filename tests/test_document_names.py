"""Keep document identity stable without sending all previous names to every page."""

import json
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Session


@pytest.mark.asyncio
async def test_reference_assignment_does_not_send_history(tmp_path):
    s = Session("refs", str(tmp_path), headless=True)
    page = Mock()
    sent = []

    async def assign(script, candidate):
        sent.append(candidate)
        return candidate if isinstance(candidate, str) else candidate[0]

    page.main_frame.evaluate = assign
    for i in range(1, 501):
        snapshot = f'- button "Row {i}" [ref=f{i}e1]'
        assert await s._name_documents(page, snapshot, [None], whole=True) == snapshot
    assert len(sent) == 500
    assert max(len(json.dumps(arg)) for arg in sent) <= 8
    assert s._at("f500e1", page) == "aria-ref=f500e1"


@pytest.mark.asyncio
async def test_collisions_include_existing_frames_and_documents_named_during_this_read(tmp_path):
    s = Session("refs", str(tmp_path), headless=True)
    page = Mock()
    s._documents[page] = {"f9": "f2", "f10": "f4"}
    page.main_frame.evaluate = AsyncMock(return_value="f5")
    s._on = AsyncMock(return_value="f6")
    snap = '- button "First" [ref=f2e1]\n  - button "Other" [ref=f4e2]'
    named = await s._name_documents(page, snap, ["f1", None, "f3"], whole=True)
    assert page.main_frame.evaluate.await_args.args[-1] == "f5"
    assert s._on.await_args.args[-1] == "f6"
    assert named == '- button "First" [ref=f5e1]\n  - button "Other" [ref=f6e2]'
    assert s._at("f5e1", page) == "aria-ref=f2e1"
    assert s._at("f6e2", page) == "aria-ref=f4e2"


@pytest.mark.asyncio
async def test_a_name_already_chosen_by_another_caller_wins(tmp_path):
    s = Session("refs", str(tmp_path), headless=True)
    page = Mock()
    page.main_frame.evaluate = AsyncMock(return_value="")
    snap = '- button "Confirm" [ref=f7e3]'
    for _ in range(2):
        assert await s._name_documents(page, snap, [""], whole=True) == '- button "Confirm" [ref=e3]'
    page.main_frame.evaluate.assert_awaited_once()
    assert s._at("e3", page) == "aria-ref=f7e3"
    assert s._at("f7e3", page) == "aria-ref=gone-f7e3"
