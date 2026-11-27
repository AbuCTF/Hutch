import asyncio
import dataclasses

import pytest

from hutch.explore import types as t


def test_requests_cross_the_boundary_as_templates_and_digests_only():
    for cls in (t.ObservedRequest, t.HeldRequest, t.SurfaceSnapshot):
        names = {f.name for f in dataclasses.fields(cls)}
        assert {"url_template", "url_digest"} <= names
        assert not names & {"url", "raw_url", "query", "body", "headers"}


def test_actions_carry_handles_not_values():
    assert {f.name for f in dataclasses.fields(t.Fill)} == {"element", "value"}
    assert {f.name for f in dataclasses.fields(t.Navigate)} == {"route"}
    assert set(t.ExplorerAction.__args__) == {t.Click, t.Fill, t.Navigate}


def test_listeners_distinguish_not_collected_from_none_found():
    element = t.Element(t.ElementRef("e1"), "button", "Save", "main > button")
    assert element.listeners is None
    assert t.Element(t.ElementRef("e2"), "button", "Save", "b", listeners=()).listeners == ()


def test_values_are_frozen():
    cell = t.CoverageCell("button:Save", t.StateKey("s1"), t.Role("a"))
    with pytest.raises(dataclasses.FrozenInstanceError):
        cell.role = t.Role("b")


def test_the_authority_decides_what_applies():
    class Adapter:
        role = t.Role("a")

        async def resolve_request(self, request_id, disposition, *, proposed_class=t.RequestClass.UNKNOWN):
            return t.RequestOutcome(request_id, disposition, t.Disposition.DENY, "authority denied")

    outcome = asyncio.run(
        Adapter().resolve_request(t.RequestId("r1"), t.Disposition.ALLOW, proposed_class=t.RequestClass.CREATE_OWN)
    )
    assert outcome.asked is t.Disposition.ALLOW and outcome.applied is t.Disposition.DENY
