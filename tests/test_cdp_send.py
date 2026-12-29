import pytest

from hutch.session import Session


class _FakeCDP:
    def __init__(self):
        self.calls = []

    async def send(self, method, params):
        self.calls.append((method, params))
        return {"ok": True}


def _session(tmp_path):
    s = Session("local", str(tmp_path))
    s._cdp_page = object()
    s._require_page = lambda: s._cdp_page
    s._cdp_session = _FakeCDP()
    return s


@pytest.mark.asyncio
async def test_cdp_send_parses_a_json_string_positional(tmp_path):
    s = _session(tmp_path)
    await s.cdp_send("Network.enable", '{"maxTotalBufferSize": 10}')
    assert s._cdp_session.calls == [("Network.enable", {"maxTotalBufferSize": 10})]


@pytest.mark.asyncio
async def test_cdp_send_passes_a_dict_through(tmp_path):
    s = _session(tmp_path)
    await s.cdp_send("Page.enable", {"a": 1})
    assert s._cdp_session.calls == [("Page.enable", {"a": 1})]


@pytest.mark.asyncio
async def test_cdp_send_defaults_missing_params_to_empty(tmp_path):
    s = _session(tmp_path)
    await s.cdp_send("Page.enable")
    assert s._cdp_session.calls == [("Page.enable", {})]


@pytest.mark.asyncio
async def test_cdp_send_rejects_a_non_json_string_without_crashing_the_driver(tmp_path):
    s = _session(tmp_path)
    with pytest.raises(ValueError, match="JSON object"):
        await s.cdp_send("Network.enable", "not json")
    assert s._cdp_session.calls == []


@pytest.mark.asyncio
async def test_cdp_send_rejects_a_json_non_object(tmp_path):
    s = _session(tmp_path)
    with pytest.raises(TypeError, match="JSON object"):
        await s.cdp_send("Network.enable", "[1, 2, 3]")
    assert s._cdp_session.calls == []
