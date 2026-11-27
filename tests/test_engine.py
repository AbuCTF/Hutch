import asyncio
import base64
import hashlib
import json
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
    build_digest,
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
    def __init__(self, order, *, fail_on=None):
        self.order = order
        self.handlers = {}
        self.commands = []
        self.fail_on = fail_on

    def on(self, event, handler):
        self.handlers[event] = handler

    async def send(self, method, params=None):
        params = dict(params or {})
        self.order.append(method)
        self.commands.append((method, params))
        if self.fail_on == method:
            raise RuntimeError(f"fixture {method} failure")
        if method == "Extensions.loadUnpacked":
            return {"id": "lglldlbdebcchennibncgkehcgloloig"}

    async def emit_request(self, url, *, method="GET", headers=None,
                           resource_type="Document"):
        task = self.handlers["Fetch.requestPaused"]({
            "requestId": f"request-{len(self.commands)}",
            "resourceType": resource_type,
            "request": {"url": url, "method": method, "headers": headers or {}},
        })
        if task is not None:
            await task


class FakeServiceWorkerCdp(FakeCdp):
    def __init__(self, order, *, registrations=(), versions=(), fail_on=None):
        super().__init__(order, fail_on=fail_on)
        self.registrations = list(registrations)
        self.versions = list(versions)

    async def send(self, method, params=None):
        result = await super().send(method, params)
        if method == "ServiceWorker.enable":
            self.handlers["ServiceWorker.workerRegistrationUpdated"](
                {"registrations": self.registrations})
            self.handlers["ServiceWorker.workerVersionUpdated"](
                {"versions": self.versions})
        return result

    async def detach(self):
        self.order.append("sw.detach")


class FakePage:
    def __init__(self, cdp, order):
        self.cdp = cdp
        self.order = order
        self.url = "about:blank"
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler

    def emit(self, event, value):
        return self.handlers[event](value)

    async def goto(self, url, **_kwargs):
        self.order.append("page.goto")
        await self.cdp.emit_request(
            url, headers={"Accept": "text/html", "Origin": "http://source.test"})
        if self.cdp.commands[-1][0] == "Fetch.continueRequest":
            self.url = url
            return
        raise RuntimeError("navigation blocked")

    async def content(self):
        return "<html><title>fixture</title><body>ok</body></html>"

    async def close(self):
        self.order.append("page.close")


class FakeContext:
    def __init__(self, browser, cdp, order, *, sw_registrations=(), sw_versions=(),
                 fail_on=None):
        self.browser = browser
        self.cdp = cdp
        self.order = order
        self.pages = [FakePage(cdp, order)]
        self.sw_cdp = FakeServiceWorkerCdp(
            order, registrations=sw_registrations, versions=sw_versions,
            fail_on=fail_on)

    async def new_cdp_session(self, _page):
        self.order.append("new_cdp_session")
        return self.sw_cdp

    async def new_page(self):
        self.order.append("new_page")
        page = FakePage(self.cdp, self.order)
        self.pages.append(page)
        return page

    async def close(self):
        self.order.append("context.close")


class FakeBrowser:
    def __init__(self, order, *, fail_on=None):
        self.order = order
        self.cdp = FakeCdp(order, fail_on=fail_on)

    async def new_browser_cdp_session(self):
        self.order.append("new_browser_cdp_session")
        return self.cdp

    async def close(self):
        self.order.append("browser.close")


class FakeChromium:
    def __init__(self, order, *, fail_on=None, sw_registrations=(), sw_versions=()):
        self.order = order
        self.fail_on = fail_on
        self.sw_registrations = sw_registrations
        self.sw_versions = sw_versions
        self.browser = None
        self.context = None
        self.kwargs = None

    async def launch_persistent_context(self, **kwargs):
        self.kwargs = kwargs
        self.order.append("launch_persistent_context")
        self.browser = FakeBrowser(self.order, fail_on=self.fail_on)
        self.context = FakeContext(
            self.browser, self.browser.cdp, self.order,
            sw_registrations=self.sw_registrations, sw_versions=self.sw_versions,
            fail_on=self.fail_on)
        return self.context


class FakeRuntime:
    def __init__(self, *, fail_on=None, sw_registrations=(), sw_versions=()):
        self.order = []
        self.chromium = FakeChromium(
            self.order, fail_on=fail_on, sw_registrations=sw_registrations,
            sw_versions=sw_versions)


def _engine(authority, *, verifier=None, fail_on=None, sw_registrations=(),
            sw_versions=(), spec_changes=None, launch_changes=None,
            activation_error=None):
    runtime = FakeRuntime(
        fail_on=fail_on, sw_registrations=sw_registrations,
        sw_versions=sw_versions)
    checked = []

    async def verify(intent, decision):
        checked.append((intent, decision))

    async def activate():
        runtime.order.append("network.activate")
        if activation_error:
            raise RuntimeError(activation_error)

    async def note_authority(correlation_id, url):
        runtime.order.append(("network.authority", correlation_id, url))

    launch_values = {
        "executable_path": "/opt/google/chrome/chrome",
        "profile_dir": "/var/lib/hutch/profiles/fixture-a",
        "proxy_server": "http://127.0.0.1:18888",
        "proxy_username": "hutch",
        "proxy_password": "p" * 32,
        "browser_args": ("--no-first-run",),
        "environment": {"LANG": "C.UTF-8", "HOME": "/tmp/hutch-home",
                        "XDG_CONFIG_HOME": "/tmp/hutch-config",
                        "XDG_CACHE_HOME": "/tmp/hutch-cache",
                        "TMPDIR": "/tmp"},
    }
    launch_values.update(launch_changes or {})
    engine = FencedEngine(
        _spec(**(spec_changes or {})), authority, verifier or verify,
        LaunchConfig(**launch_values), activate, note_authority, runtime=runtime)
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


def test_fenced_extension_is_static_websocket_only_and_has_no_page_code():
    extension = Path(__file__).parents[1] / "hutch" / "fenced_extension"
    manifest = json.loads(extension.joinpath("manifest.json").read_text())
    rules = json.loads(extension.joinpath("rules.json").read_text())
    assert manifest["manifest_version"] == 3
    assert manifest["permissions"] == ["declarativeNetRequest"]
    assert not ({"content_scripts", "background", "web_accessible_resources",
                 "externally_connectable", "host_permissions"} & set(manifest))
    assert {rule["condition"]["regexFilter"] for rule in rules} == {
        "^ws://", "^wss://"}
    assert all(rule["action"] == {"type": "block"}
               and rule["condition"]["resourceTypes"] == ["websocket"]
               for rule in rules)
    assert {path.name for path in extension.iterdir()} == {"manifest.json", "rules.json"}
    public_key = base64.b64decode(manifest["key"])
    extension_id = "".join(
        chr(ord("a") + int(nibble, 16))
        for nibble in hashlib.sha256(public_key).hexdigest()[:32])
    assert extension_id == "lglldlbdebcchennibncgkehcgloloig"

    root = extension.parent
    digest = hashlib.sha256()
    for path in (root / "engine.py", extension / "manifest.json",
                 extension / "rules.json"):
        data = path.read_bytes()
        name = path.relative_to(root).as_posix().encode()
        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    assert build_digest() == digest.hexdigest()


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
    with pytest.raises(EngineValidationError, match="engine-owned"):
        LaunchConfig(
            executable_path="/chrome", profile_dir="/profile",
            proxy_server="http://127.0.0.1:1",
            proxy_username="hutch", proxy_password="p" * 32,
            browser_args=("--remote-debugging-port=9222",)).validate()
    with pytest.raises(EngineValidationError, match="proxy"):
        LaunchConfig(executable_path="/chrome", profile_dir="/profile", proxy_server="",
                     proxy_username="hutch", proxy_password="p" * 32).validate()
    with pytest.raises(EngineValidationError, match="authenticated"):
        LaunchConfig(executable_path="/chrome", profile_dir="/profile",
                     proxy_server="http://127.0.0.1:1",
                     proxy_username="", proxy_password="").validate()
    with pytest.raises(EngineValidationError, match="confined"):
        LaunchConfig(
            executable_path="/chrome", profile_dir="/profile",
            proxy_server="http://127.0.0.1:1",
            proxy_username="hutch", proxy_password="p" * 32,
            environment={}).validate()
    with pytest.raises(EngineValidationError, match="headless"):
        LaunchConfig(
            executable_path="/chrome", profile_dir="/profile",
            proxy_server="http://127.0.0.1:1",
            proxy_username="hutch", proxy_password="p" * 32,
            environment={"HOME": "/tmp/a", "XDG_CONFIG_HOME": "/tmp/b",
                         "XDG_CACHE_HOME": "/tmp/c", "TMPDIR": "/tmp/d",
                         "WAYLAND_DISPLAY": "wayland-0"}).validate()


def test_headed_wayland_requires_a_relative_socket_and_private_runtime():
    base = {
        "executable_path": "/chrome", "profile_dir": "/profile",
        "proxy_server": "http://127.0.0.1:1", "proxy_username": "hutch",
        "proxy_password": "p" * 32, "headless": False,
        "environment": {"HOME": "/tmp/a", "XDG_CONFIG_HOME": "/tmp/b",
                        "XDG_CACHE_HOME": "/tmp/c", "TMPDIR": "/tmp/d",
                        "XDG_RUNTIME_DIR": "/run/user/957/hutch",
                        "WAYLAND_DISPLAY": "wayland-0"},
    }
    LaunchConfig(**base).validate()
    for environment in (
        {**base["environment"], "WAYLAND_DISPLAY": "/run/user/1000/wayland-0"},
        {key: value for key, value in base["environment"].items()
         if key != "XDG_RUNTIME_DIR"},
        {**base["environment"], "DBUS_SESSION_BUS_ADDRESS": "unix:path=/outer"},
    ):
        with pytest.raises(EngineValidationError):
            LaunchConfig(**{**base, "environment": environment}).validate()


@pytest.mark.asyncio
async def test_gate_and_native_guards_are_installed_before_network_activation():
    engine, runtime, _ = _engine(Authority())
    assert await engine.start() == {"ready": True, "origin": None, "path_sha256": None}
    order = runtime.order
    assert order.index("Fetch.enable") < order.index("Extensions.loadUnpacked")
    assert order.index("Extensions.loadUnpacked") < order.index("ServiceWorker.enable")
    assert order.index("ServiceWorker.disable") < order.index("network.activate")
    args = runtime.chromium.kwargs["args"]
    assert "--proxy-bypass-list=<-loopback>" in args
    assert "--enable-unsafe-extension-debugging" in args
    assert "--disable-blink-features=AutomationControlled" not in args
    ignored = runtime.chromium.kwargs["ignore_default_args"]
    assert "--disable-field-trial-config" in ignored
    assert "--disable-background-networking" in ignored
    assert "--disable-background-timer-throttling" in ignored
    assert "--disable-renderer-backgrounding" in ignored
    assert "--force-color-profile=srgb" in ignored
    assert "--disable-blink-features=AutomationControlled" not in ignored
    assert any(item.startswith("--disable-features=")
               and "ThirdPartyStoragePartitioning" in item
               for item in ignored)
    assert runtime.chromium.kwargs["proxy"] == {
        "server": "http://127.0.0.1:18888", "username": "hutch",
        "password": "p" * 32, "bypass": ""}
    assert not any(item.startswith("--proxy-server") for item in args)
    assert not any(item.startswith("--remote-debugging-port") for item in args)
    assert runtime.chromium.kwargs["user_data_dir"] == \
        "/var/lib/hutch/profiles/fixture-a"
    assert runtime.chromium.kwargs["no_viewport"] is True
    assert "service_workers" not in runtime.chromium.kwargs
    assert "route_web_socket" not in order
    assert "Runtime.enable" not in engine.command_trace
    assert "Console.enable" not in engine.command_trace
    assert engine.service_worker_trace == (
        "ServiceWorker.enable", "ServiceWorker.disable", "CDPSession.detach")
    assert not any(method.startswith(("Runtime.", "Console."))
                   for method in engine.service_worker_trace)
    await engine.close()

    parser = _VisibleTextParser()
    parser.feed("<p>" + "x" * 70_000 + "</p>")
    text, truncated = parser.rendered()
    assert truncated and len(text.encode()) <= 64_000


@pytest.mark.asyncio
async def test_headed_cage_launch_uses_persistent_wayland_without_viewport_emulation():
    environment = {
        "LANG": "C.UTF-8", "HOME": "/var/lib/hutch/home",
        "XDG_CONFIG_HOME": "/var/lib/hutch/config",
        "XDG_CACHE_HOME": "/var/lib/hutch/cache", "TMPDIR": "/tmp",
        "XDG_RUNTIME_DIR": "/run/user/957/hutch-cage-session",
        "WAYLAND_DISPLAY": "wayland-0",
    }
    engine, runtime, _ = _engine(
        Authority(), spec_changes={"display": "cage-nested", "profile_mode": "persistent"},
        launch_changes={"headless": False, "environment": environment})
    await engine.start()
    kwargs = runtime.chromium.kwargs
    assert kwargs["headless"] is False and kwargs["no_viewport"] is True
    assert "--ozone-platform=wayland" in kwargs["args"]
    assert kwargs["env"]["WAYLAND_DISPLAY"] == "wayland-0"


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
    assert [item["name"] for item in params["headers"]] == [
        "Accept", "Origin", "X-Bug-Bounty"]
    headers = {item["name"]: item["value"] for item in params["headers"]}
    assert headers["Origin"] == "http://source.test"
    assert headers["X-Bug-Bounty"] == "researcher@example.com"
    authority_events = [item for item in runtime.order
                        if isinstance(item, tuple) and item[0] == "network.authority"]
    assert authority_events == [(
        "network.authority", authority.intents[0].correlation_id,
        "http://a.test:8080/path?secret=value")]
    assert runtime.order.index(authority_events[0]) < \
        runtime.order.index("Fetch.continueRequest")
    assert (await engine.network())["requests"][-1]["correlation_id"] == \
        authority.intents[0].correlation_id
    observed = await engine.observe_digest()
    assert observed["bytes"] > 0 and len(observed["sha256"]) == 64


@pytest.mark.asyncio
async def test_untouched_request_omits_headers_from_continue_request():
    engine, runtime, _ = _engine(Authority())
    await engine.start()
    await engine.goto("http://a.test:8080/path")
    method, params = runtime.chromium.browser.cdp.commands[-1]
    assert method == "Fetch.continueRequest"
    assert params == {"requestId": params["requestId"]}


@pytest.mark.asyncio
async def test_required_header_replaces_in_place_without_reordering_browser_headers():
    authority = Authority(headers={"accept": "application/json", "X-Required": "yes"})
    engine, runtime, _ = _engine(authority)
    await engine.start()
    await engine.goto("http://a.test:8080/path")
    _method, params = runtime.chromium.browser.cdp.commands[-1]
    assert params["headers"] == [
        {"name": "Accept", "value": "application/json"},
        {"name": "Origin", "value": "http://source.test"},
        {"name": "X-Required", "value": "yes"},
    ]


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
async def test_authority_network_mode_admits_standard_methods_only_after_origin_check():
    authority = Authority()
    engine, runtime, _ = _engine(
        authority, spec_changes={"network_mode": "authority"})
    await engine.start()
    await runtime.chromium.browser.cdp.emit_request(
        "http://b.test:8081/recaptcha/verify", method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        resource_type="Fetch")
    assert authority.intents[-1].method == "POST"
    assert runtime.chromium.browser.cdp.commands[-1][0] == "Fetch.continueRequest"

    before = len(authority.intents)
    await runtime.chromium.browser.cdp.emit_request(
        "http://outside.test/recaptcha/verify", method="POST")
    await runtime.chromium.browser.cdp.emit_request(
        "http://a.test:8080/trace", method="TRACE")
    assert len(authority.intents) == before
    assert runtime.chromium.browser.cdp.commands[-1][0] == "Fetch.failRequest"


@pytest.mark.asyncio
async def test_get_head_only_mode_blocks_post_before_authority():
    authority = Authority()
    engine, runtime, _ = _engine(authority)
    await engine.start()
    await runtime.chromium.browser.cdp.emit_request(
        "http://a.test:8080/verify", method="POST")
    assert authority.intents == []
    assert runtime.chromium.browser.cdp.commands[-1][0] == "Fetch.failRequest"


@pytest.mark.asyncio
async def test_native_service_worker_script_is_blocked_before_authority():
    authority = Authority()
    engine, runtime, _ = _engine(authority)
    await engine.start()
    await runtime.chromium.browser.cdp.emit_request(
        "http://a.test:8080/sw.js", headers={"Service-Worker": "script"},
        resource_type="Other")
    assert authority.intents == []
    assert runtime.chromium.browser.cdp.commands[-1][0] == "Fetch.failRequest"

    await runtime.chromium.browser.cdp.emit_request(
        "http://a.test:8080/sw.js", headers={}, resource_type="ServiceWorker")
    assert authority.intents == []
    assert runtime.chromium.browser.cdp.commands[-1][0] == "Fetch.failRequest"


@pytest.mark.asyncio
async def test_blocked_websocket_attempt_is_visible_as_safe_broker_evidence():
    engine, _runtime, _ = _engine(Authority())
    await engine.start()
    websocket = type("WebSocket", (), {
        "url": "wss://a.test:8080/private/socket?token=secret"})()
    engine._page.emit("websocket", websocket)
    blocked = (await engine.network())["blocked"][-1]
    assert blocked == {
        "method": "WS", "origin": "wss://a.test:8080",
        "path_sha256": hashlib.sha256(b"/private/socket").hexdigest(),
        "resource_type": "websocket",
    }
    assert "secret" not in str(blocked)


@pytest.mark.asyncio
async def test_persisted_web_service_workers_are_removed_before_activation_only():
    registrations = [
        {"scopeURL": "https://a.test/app/", "isDeleted": False},
        {"scopeURL": "chrome-extension://component/", "isDeleted": False},
    ]
    versions = [
        {"versionId": "web-1", "scriptURL": "https://a.test/sw.js",
         "status": "activated"},
        {"versionId": "extension-1", "scriptURL": "chrome-extension://component/sw.js",
         "status": "activated"},
    ]
    engine, runtime, _ = _engine(
        Authority(), sw_registrations=registrations, sw_versions=versions)
    await engine.start()
    commands = runtime.chromium.context.sw_cdp.commands
    assert ("ServiceWorker.unregister", {"scopeURL": "https://a.test/app/"}) \
        in commands
    assert ("ServiceWorker.stopWorker", {"versionId": "web-1"}) in commands
    assert not any("chrome-extension" in str(params) or params.get("versionId") == "extension-1"
                   for method, params in commands
                   if method in ("ServiceWorker.unregister", "ServiceWorker.stopWorker"))
    assert runtime.order.index("ServiceWorker.stopWorker") < \
        runtime.order.index("network.activate")


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_command", [
    "Fetch.enable", "Extensions.loadUnpacked", "ServiceWorker.enable",
])
async def test_native_gate_setup_failure_is_terminal_and_never_activates_network(
        failed_command):
    engine, runtime, _ = _engine(Authority(), fail_on=failed_command)
    with pytest.raises(RuntimeError, match=failed_command):
        await engine.start()
    assert "network.activate" not in runtime.order
    assert "context.close" in runtime.order


@pytest.mark.asyncio
async def test_activation_failure_closes_persistent_context():
    engine, runtime, _ = _engine(Authority(), activation_error="proxy stayed closed")
    with pytest.raises(RuntimeError, match="proxy stayed closed"):
        await engine.start()
    assert runtime.order.count("network.activate") == 1
    assert "context.close" in runtime.order


@pytest.mark.asyncio
async def test_first_navigation_cannot_race_network_activation():
    engine, runtime, _ = _engine(Authority())
    entered = asyncio.Event()
    release = asyncio.Event()

    async def activate():
        runtime.order.append("network.activation-held")
        entered.set()
        await release.wait()

    engine.activate_network = activate
    starting = asyncio.create_task(engine.start())
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(EngineError, match="held closed"):
        await engine.goto("http://a.test:8080/path")
    assert "page.goto" not in runtime.order
    release.set()
    assert (await starting)["ready"] is True
    await engine.goto("http://a.test:8080/path")
    assert runtime.order.count("page.goto") == 1


@pytest.mark.asyncio
async def test_denied_or_forbidden_header_request_fails_closed():
    for authority in (
        Authority(allow=False),
        Authority(headers={"Host": "outside.test"}),
        Authority(headers={"Origin": "http://outside.test"}),
        Authority(headers={"User-Agent": "marker"}),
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
