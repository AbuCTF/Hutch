import time
from pathlib import Path

import pytest

from hutch.engine import (
    EngineError,
    EnginePolicyDenied,
    EngineValidationError,
    FencedEngine,
    LaunchConfig,
    PROTOCOL,
    RequestDecision,
    SessionSpec,
    _VisibleTextParser,
    hello,
    protocol_fixture,
)


def _spec(**changes):
    value = {
        "protocol": PROTOCOL,
        "build_digest": "1" * 64,
        "session_id": "fixture-session",
        "lease_expires_at": time.time() + 300,
        "program_id": "self:fixture",
        "policy_generation": "5" * 64,
        "policy_digest": "2" * 64,
        "account_label": "a",
        "credential_handle": "fixture-credential",
        "credential_digest": "3" * 64,
        "base_origin": "http://a.test:8080",
        "credential_origin": "http://a.test:8080",
        "allowed_origins": ["http://a.test:8080", "http://b.test:8081"],
        "resolver_digest": "4" * 64,
        "profile_binding": "fixture-profile",
        "profile_mode": "ephemeral",
        "driver": "patchright-chrome",
        "display": "headless-lab",
        "network_mode": "get_head_only",
        "capability_ceiling": ["health.ping", "nav.goto", "observe.digest"],
        "controller_uid": 957,
        "nonce": "n" * 24,
        "signature": "fixture-signature",
    }
    value.update(changes)
    return SessionSpec.from_dict(value)


class Authority:
    def __init__(self, *, allow=True, headers=None):
        self.allow = allow
        self.headers = headers or {}
        self.intents = []

    async def authorize_request(self, intent):
        self.intents.append(intent)
        return RequestDecision(
            correlation_id=intent.correlation_id,
            allow=self.allow,
            required_headers=self.headers,
            nonce="d" * 24,
            expires_at=time.time() + 30,
            signature="signed-by-fixture-authority",
        )


class FakeCdp:
    def __init__(self, order):
        self.order = order
        self.handlers = {}
        self.commands = []

    def on(self, event, handler):
        self.handlers[event] = handler

    async def send(self, method, params):
        self.order.append(method)
        self.commands.append((method, params))

    async def emit_request(self, url, *, method="GET", headers=None):
        task = self.handlers["Fetch.requestPaused"]({
            "requestId": f"request-{len(self.commands)}",
            "resourceType": "Document",
            "request": {"url": url, "method": method, "headers": headers or {}},
        })
        if task is not None:
            await task


class FakePage:
    def __init__(self, cdp, order):
        self.cdp = cdp
        self.order = order
        self.url = "about:blank"

    def on(self, _event, _handler):
        pass

    async def goto(self, url, **_kwargs):
        self.order.append("page.goto")
        await self.cdp.emit_request(url, headers={"Origin": "http://source.test"})
        if self.cdp.commands[-1][0] == "Fetch.continueRequest":
            self.url = url
            return
        raise RuntimeError("navigation blocked")

    async def content(self):
        return "<html><title>fixture</title><body>ok</body></html>"


class FakeContext:
    def __init__(self, cdp, order):
        self.cdp = cdp
        self.order = order
        self.pages = []

    async def route_web_socket(self, _pattern, _handler):
        self.order.append("route_web_socket")

    async def new_page(self):
        self.order.append("new_page")
        page = FakePage(self.cdp, self.order)
        self.pages.append(page)
        return page

    async def close(self):
        self.order.append("context.close")


class FakeBrowser:
    def __init__(self, order):
        self.order = order
        self.cdp = FakeCdp(order)
        self.context = FakeContext(self.cdp, order)

    async def new_browser_cdp_session(self):
        self.order.append("new_browser_cdp_session")
        return self.cdp

    async def new_context(self, **kwargs):
        self.order.append(("new_context", kwargs))
        return self.context

    async def close(self):
        self.order.append("browser.close")


class FakeChromium:
    def __init__(self, order):
        self.order = order
        self.browser = FakeBrowser(order)
        self.kwargs = None

    async def launch(self, **kwargs):
        self.kwargs = kwargs
        self.order.append("browser.launch")
        return self.browser


class FakeRuntime:
    def __init__(self):
        self.order = []
        self.chromium = FakeChromium(self.order)


def _engine(authority, *, verifier=None):
    runtime = FakeRuntime()
    checked = []

    async def verify(intent, decision):
        checked.append((intent, decision))

    engine = FencedEngine(
        _spec(), authority, verifier or verify,
        LaunchConfig(
            executable_path="/opt/google/chrome/chrome",
            proxy_server="http://127.0.0.1:18888",
            proxy_username="hutch",
            proxy_password="p" * 32,
            browser_args=("--no-first-run",),
            environment={"LANG": "C.UTF-8", "HOME": "/tmp/hutch-home",
                         "XDG_CONFIG_HOME": "/tmp/hutch-config",
                         "XDG_CACHE_HOME": "/tmp/hutch-cache",
                         "TMPDIR": "/tmp/hutch-tmp"},
        ),
        runtime=runtime,
    )
    return engine, runtime, checked


def test_protocol_fixture_is_canonical_and_truthful():
    manifest = hello(digest="0" * 64).to_dict()
    assert manifest["protocol"] == "hutch-engine/1"
    assert manifest["drivers"] == ["patchright-chrome"]
    assert "patchright-chrome" in protocol_fixture()
    assert "camoufox" not in protocol_fixture()
    assert "input.click" not in manifest["capabilities"]
    fixture = Path(__file__).with_name("fixtures").joinpath("engine_hello_v1.json")
    assert fixture.read_text().strip() == protocol_fixture()


def test_session_spec_is_strict_immutable_and_canonical():
    spec = _spec()
    assert spec.allowed_origins == (
        "http://a.test:8080", "http://b.test:8081")
    with pytest.raises(EngineValidationError, match="extra"):
        SessionSpec.from_dict({**spec.__dict__, "unexpected": True})
    with pytest.raises(EngineValidationError, match="canonical"):
        _spec(allowed_origins=["http://b.test:8081", "http://a.test:8080"])
    with pytest.raises(EngineValidationError, match="expired"):
        _spec(lease_expires_at=time.time() - 1)
    with pytest.raises(EngineValidationError, match="arrays"):
        _spec(allowed_origins="http://a.test:8080")
    with pytest.raises(EngineValidationError, match="generation"):
        _spec(policy_generation="")


def test_launch_rejects_tcp_debugging_and_missing_proxy():
    with pytest.raises(EngineValidationError, match="TCP"):
        LaunchConfig(
            executable_path="/chrome", proxy_server="http://127.0.0.1:1",
            proxy_username="hutch", proxy_password="p" * 32,
            browser_args=("--remote-debugging-port=9222",)).validate()
    with pytest.raises(EngineValidationError, match="proxy"):
        LaunchConfig(executable_path="/chrome", proxy_server="",
                     proxy_username="hutch", proxy_password="p" * 32).validate()
    with pytest.raises(EngineValidationError, match="authenticated"):
        LaunchConfig(executable_path="/chrome", proxy_server="http://127.0.0.1:1",
                     proxy_username="", proxy_password="").validate()
    with pytest.raises(EngineValidationError, match="confined"):
        LaunchConfig(
            executable_path="/chrome", proxy_server="http://127.0.0.1:1",
            proxy_username="hutch", proxy_password="p" * 32,
            environment={}).validate()
    with pytest.raises(EngineValidationError, match="desktop"):
        LaunchConfig(
            executable_path="/chrome", proxy_server="http://127.0.0.1:1",
            proxy_username="hutch", proxy_password="p" * 32,
            environment={"HOME": "/tmp/a", "XDG_CONFIG_HOME": "/tmp/b",
                         "XDG_CACHE_HOME": "/tmp/c", "TMPDIR": "/tmp/d",
                         "WAYLAND_DISPLAY": "wayland-0"}).validate()


@pytest.mark.asyncio
async def test_gate_is_installed_before_context_or_page():
    engine, runtime, _ = _engine(Authority())
    assert await engine.start() == {"ready": True, "origin": None, "path_sha256": None}
    order = runtime.order
    assert order.index("Fetch.enable") < next(
        index for index, item in enumerate(order)
        if isinstance(item, tuple) and item[0] == "new_context")
    assert order.index("Fetch.enable") < order.index("new_page")
    args = runtime.chromium.kwargs["args"]
    assert "--proxy-bypass-list=<-loopback>" in args
    assert runtime.chromium.kwargs["proxy"] == {
        "server": "http://127.0.0.1:18888", "username": "hutch",
        "password": "p" * 32, "bypass": ""}
    assert not any(item.startswith("--proxy-server") for item in args)
    assert not any(item.startswith("--remote-debugging-port") for item in args)
    assert "Runtime.enable" not in engine.command_trace
    assert "Console.enable" not in engine.command_trace
    await engine.close()

    parser = _VisibleTextParser()
    parser.feed("<p>" + "x" * 70_000 + "</p>")
    text, truncated = parser.rendered()
    assert truncated and len(text.encode()) <= 64_000


@pytest.mark.asyncio
async def test_allowed_request_is_verified_and_origin_is_preserved():
    authority = Authority(headers={"X-Bug-Bounty": "researcher@example.com"})
    engine, runtime, checked = _engine(authority)
    await engine.start()
    result = await engine.goto("http://a.test:8080/path?secret=value")
    assert result["origin"] == "http://a.test:8080"
    assert "secret" not in str(result)
    assert len(authority.intents) == len(checked) == 1
    method, params = runtime.chromium.browser.cdp.commands[-1]
    assert method == "Fetch.continueRequest"
    headers = {item["name"]: item["value"] for item in params["headers"]}
    assert headers["Origin"] == "http://source.test"
    assert headers["X-Bug-Bounty"] == "researcher@example.com"
    observed = await engine.observe_digest()
    assert observed["bytes"] > 0 and len(observed["sha256"]) == 64


@pytest.mark.asyncio
async def test_visible_text_is_bounded_capability_gated_and_avoids_runtime_domain():
    engine, _runtime, _ = _engine(Authority())
    await engine.start()
    with pytest.raises(EnginePolicyDenied, match="not capability-authorized"):
        await engine.observe_visible_text()
    await engine.close()

    engine, _runtime, _ = _engine(Authority())
    engine.spec = _spec(capability_ceiling=[
        "health.ping", "nav.goto", "observe.digest", "observe.visible_text"])
    await engine.start()

    async def content():
        return ("<html><body><h1>Detector result</h1><script>secret()</script>"
                "<p>Runtime.enable: false</p></body></html>")

    engine._page.content = content
    observed = await engine.observe_visible_text()
    assert observed["text"] == "Detector result\nRuntime.enable: false"
    assert "secret" not in observed["text"] and not observed["truncated"]
    assert "Runtime.enable" not in engine.command_trace
    assert "Console.enable" not in engine.command_trace
    await engine.close()


@pytest.mark.asyncio
async def test_disallowed_origin_is_blocked_before_authority():
    authority = Authority()
    engine, runtime, _ = _engine(authority)
    await engine.start()
    await runtime.chromium.browser.cdp.emit_request("http://outside.test/secret")
    assert authority.intents == []
    assert runtime.chromium.browser.cdp.commands[-1][0] == "Fetch.failRequest"


@pytest.mark.asyncio
async def test_denied_or_forbidden_header_request_fails_closed():
    for authority in (
        Authority(allow=False),
        Authority(headers={"Host": "outside.test"}),
        Authority(headers={"Origin": "http://outside.test"}),
    ):
        engine, runtime, _ = _engine(authority)
        await engine.start()
        await runtime.chromium.browser.cdp.emit_request("http://a.test:8080/blocked")
        assert runtime.chromium.browser.cdp.commands[-1][0] == "Fetch.failRequest"
        await engine.close()


@pytest.mark.asyncio
async def test_malformed_paused_url_fails_closed():
    engine, runtime, _ = _engine(Authority())
    await engine.start()
    await runtime.chromium.browser.cdp.emit_request("file:///etc/passwd")
    assert runtime.chromium.browser.cdp.commands[-1][0] == "Fetch.failRequest"


@pytest.mark.asyncio
async def test_gate_task_crash_is_observed_and_terminal(monkeypatch):
    engine, runtime, _ = _engine(Authority())
    await engine.start()

    async def crashed(_event):
        raise RuntimeError("fixture gate crash")

    monkeypatch.setattr(engine, "_handle_paused", crashed)
    task = engine._schedule_paused({})
    with pytest.raises(RuntimeError, match="fixture gate crash"):
        await task
    await __import__("asyncio").sleep(0)
    with pytest.raises(EngineError, match="request gate failed"):
        await engine.ping()
    assert "browser.close" in runtime.order


@pytest.mark.asyncio
async def test_gate_terminal_state_survives_browser_close_failure(monkeypatch, caplog):
    engine, runtime, _ = _engine(Authority())
    await engine.start()

    async def crashed(_event):
        raise RuntimeError("fixture gate crash")

    async def close_failed():
        raise RuntimeError("fixture survivor")

    monkeypatch.setattr(engine, "_handle_paused", crashed)
    monkeypatch.setattr(runtime.chromium.browser, "close", close_failed)
    task = engine._schedule_paused({})
    with pytest.raises(RuntimeError, match="fixture gate crash"):
        await task
    await __import__("asyncio").sleep(0)
    with pytest.raises(EngineError, match="request gate failed"):
        await engine.ping()
    assert "terminal fenced browser close failed" in caplog.text


@pytest.mark.asyncio
async def test_goto_checks_origin_before_page_navigation():
    engine, runtime, _ = _engine(Authority())
    await engine.start()
    with pytest.raises(EnginePolicyDenied):
        await engine.goto("http://outside.test/path")
    assert "page.goto" not in runtime.order
