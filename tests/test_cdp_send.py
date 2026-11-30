import pytest

from hutch.session import Session


class _FakeCDP:
    def __init__(self):
        self.calls = []

    async def send(self, method, params):
        self.calls.append((method, params))
        return {"ok": True}


def _session():
    s = Session.__new__(Session)   # bypass __init__; cdp_send only touches _cdp_session on this path
    s._cdp_session = _FakeCDP()
    return s


@pytest.mark.asyncio
async def test_cdp_send_parses_a_json_string_positional():
    s = _session()
    await s.cdp_send("Network.enable", '{"maxTotalBufferSize": 10}')
    assert s._cdp_session.calls == [("Network.enable", {"maxTotalBufferSize": 10})]


@pytest.mark.asyncio
async def test_cdp_send_passes_a_dict_through():
    s = _session()
    await s.cdp_send("Page.enable", {"a": 1})
    assert s._cdp_session.calls == [("Page.enable", {"a": 1})]


@pytest.mark.asyncio
async def test_cdp_send_defaults_missing_params_to_empty():
    s = _session()
    await s.cdp_send("Page.enable")
    assert s._cdp_session.calls == [("Page.enable", {})]


@pytest.mark.asyncio
async def test_cdp_send_rejects_a_non_json_string_without_crashing_the_driver():
    s = _session()
    with pytest.raises(ValueError, match="JSON object"):
        await s.cdp_send("Network.enable", "not json")
    assert s._cdp_session.calls == []


@pytest.mark.asyncio
async def test_cdp_send_rejects_a_json_non_object():
    s = _session()
    with pytest.raises(TypeError, match="JSON object"):
        await s.cdp_send("Network.enable", "[1, 2, 3]")
    assert s._cdp_session.calls == []
