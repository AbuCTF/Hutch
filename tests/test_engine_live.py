"""Opt-in Chrome regressions for the fenced persistent engine.

Run with ``HUTCH_FENCED_LIVE=1 pytest -q tests/test_engine_live.py -s``.
The fixture binds loopback only and never contacts an external target.
"""

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from hutch import driver as _driver
from hutch.engine import (
    FencedEngine,
    LaunchConfig,
    PROTOCOL,
    RequestDecision,
    SessionSpec,
    _PATCHRIGHT_DEFAULT_ARGS_TO_REMOVE,
    build_digest,
)
from hutch.netproxy import PrivateNetworkProxy


pytestmark = pytest.mark.skipif(
    os.environ.get("HUTCH_FENCED_LIVE") != "1" or not _driver.available("patchright"),
    reason="set HUTCH_FENCED_LIVE=1 with Patchright installed",
)
_CHROME = "/usr/bin/google-chrome-stable"
_GUARD_ID = "lglldlbdebcchennibncgkehcgloloig"


class _FixtureServer:
    def __init__(self):
        self.server = None
        self.port = None
        self.paths = []
        self.requests = []
        self.seed = True

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.2", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()

    async def _handle(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            method, raw_path, _version = head.split(b" ", 2)[0:3]
            method, path = method.decode(), raw_path.decode()
            self.paths.append(path)
            self.requests.append((method, path))
            if path.startswith("/sw.js"):
                body = (b"fetch('/startup-leak').catch(()=>{});"
                        b"self.addEventListener('fetch',()=>{});")
                content_type = b"application/javascript"
            elif path.startswith(("/startup-leak", "/ws")):
                body, content_type = b"unexpected", b"text/plain"
            elif path.startswith("/captcha/verify"):
                body, content_type = b"accepted", b"text/plain"
            elif self.seed:
                body = b"""<script>
                    document.cookie='warm=seed; Max-Age=86400; SameSite=Lax';
                    localStorage.setItem('warm', 'seed');
                </script>"""
                content_type = b"text/html"
            else:
                body = (b"""<script>
                    window.regResult='pending';
                    navigator.serviceWorker.register('/sw.js')
                      .then(()=>window.regResult='registered')
                      .catch(()=>window.regResult='blocked');
                    window.wsResult='pending';
                    const ws=new WebSocket('ws://127.0.0.2:PORT/ws?secret=value');
                    ws.onopen=()=>window.wsResult='open';
                    ws.onerror=()=>window.wsResult='blocked';
                    window.postResult='pending';
                    fetch('/captcha/verify', {method:'POST', body:'fixture'})
                      .then(()=>window.postResult='accepted')
                      .catch(()=>window.postResult='blocked');
                </script>""").replace(b"PORT", str(self.port).encode())
                content_type = b"text/html"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: " + content_type +
                b"\r\nService-Worker-Allowed: /\r\nContent-Length: " +
                str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


class _Authority:
    def __init__(self):
        self.intents = []

    async def authorize_request(self, intent):
        self.intents.append((intent.method, intent.url, intent.resource_type))
        return RequestDecision(
            correlation_id=intent.correlation_id, allow=True, required_headers={},
            nonce="d" * 24, expires_at=time.time() + 30, signature="fixture")


def _spec(origin):
    return SessionSpec.from_dict({
        "protocol": PROTOCOL, "build_digest": build_digest(),
        "session_id": "live-fixture", "lease_expires_at": time.time() + 120,
        "program_id": "self:fixture", "policy_generation": "5" * 64,
        "policy_digest": "2" * 64, "account_label": "a",
        "credential_handle": "fixture", "credential_digest": "3" * 64,
        "base_origin": origin, "credential_origin": origin,
        "allowed_origins": [origin], "resolver_digest": "4" * 64,
        "profile_binding": "fixture-profile", "profile_mode": "persistent",
        "driver": "patchright-chrome", "display": "headless-lab",
        "network_mode": "authority",
        "capability_ceiling": ["health.ping", "nav.goto", "observe.network"],
        "controller_uid": os.geteuid(), "nonce": "n" * 24,
        "signature": "fixture",
    })


async def _proxy(server, *, held):
    async def resolve(_host, _port):
        return ["127.0.0.2"]

    proxy = PrivateNetworkProxy(
        resolver=resolve, allow_ip=lambda address: address == "127.0.0.2",
        allow_endpoint=lambda host, port: (host, port) == ("127.0.0.2", server.port),
        username="hutch", password="p" * 32, fenced=True)
    return await proxy.start(held=held)


def _preferences(profile):
    return json.loads(profile.joinpath("Default", "Preferences").read_text())


def _browser_cmdline(profile):
    marker = f"--user-data-dir={profile}"
    pipe_candidates = []
    for candidate in Path("/proc").iterdir():
        if not candidate.name.isdigit():
            continue
        try:
            command = candidate.joinpath("cmdline").read_bytes().decode().split("\0")
        except (OSError, UnicodeDecodeError):
            continue
        if "--remote-debugging-pipe" in command and "--type=renderer" not in command:
            pipe_candidates.append(tuple(item for item in command if item))
        if marker in command or any(
                item.startswith("--user-data-dir") and str(profile) in item
                for item in command):
            return tuple(item for item in command if item)
    raise AssertionError(
        f"live Chrome command line was not found for {profile}; "
        f"pipe candidates={pipe_candidates[-4:]!r}")


async def _fenced_run(root, profile, server):
    proxy = await _proxy(server, held=True)
    authority = _Authority()
    origin = f"http://127.0.0.2:{server.port}"
    environment = {
        "HOME": str(root / "home"), "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_CACHE_HOME": str(root / "cache"), "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
    }

    async def verify(intent, decision):
        assert intent.correlation_id == decision.correlation_id and decision.allow

    engine = FencedEngine(
        _spec(origin), authority, verify,
        LaunchConfig(
            executable_path=_CHROME, profile_dir=str(profile),
            proxy_server=proxy.url, proxy_username="hutch",
            proxy_password="p" * 32, headless=True, environment=environment),
        proxy.activate, proxy.note_authority)
    stage = None
    try:
        await engine.start()
        assert server.paths == []
        assert proxy.active and engine._network_guard_extension_id == _GUARD_ID
        stage = engine._network_guard_stage
        assert stage.parent == Path("/tmp")
        cmdline = _browser_cmdline(profile)
        await engine.goto(origin + "/")
        await asyncio.sleep(.5)
        state = await engine._page.evaluate("""() => ({
            webdriver:navigator.webdriver,
            cookie:document.cookie,
            local:localStorage.getItem('warm'),
            reg:window.regResult,
            ws:window.wsResult,
            post:window.postResult,
            chromeRuntime:typeof chrome.runtime,
            nativeSW:String(ServiceWorkerContainer.prototype.register).includes('[native code]'),
            nativeWS:String(WebSocket).includes('[native code]'),
            pw:Object.getOwnPropertyNames(globalThis).filter(name=>name.startsWith('__pw'))
        })""", isolated_context=False)
        probe = await engine._page.evaluate(
            """async id => { try {
                await fetch('chrome-extension://' + id + '/manifest.json');
                return 'readable';
            } catch (_) { return 'blocked'; } }""",
            _GUARD_ID, isolated_context=False)
        evidence = await engine.network()
        return {
            "state": state, "probe": probe, "evidence": evidence,
            "intents": list(authority.intents), "stage": stage,
            "browser_trace": engine.command_trace,
            "sw_trace": engine.service_worker_trace,
            "cmdline": cmdline,
            "proxy_authority": tuple(proxy.authority_audit),
            "proxy_connections": tuple(proxy.connection_audit),
        }
    finally:
        await engine.close()
        await proxy.stop()
        if stage is not None:
            assert not stage.exists()


@pytest.mark.asyncio
async def test_persistent_gate_zero_wire_native_guards_and_warm_relaunch(tmp_path):
    if not Path(_CHROME).is_file():
        pytest.skip("Google Chrome is not installed")
    root = tmp_path / "runtime"
    profile = root / "profile"
    for name in ("home", "config", "cache", "tmp", "profile"):
        root.joinpath(name).mkdir(parents=True, exist_ok=True)

    server = _FixtureServer()
    await server.start()
    seed_proxy = await _proxy(server, held=False)
    try:
        async with _driver.async_playwright("patchright")() as playwright:
            context = await playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile), executable_path=_CHROME,
                headless=True, no_viewport=True, chromium_sandbox=True,
                args=["--disable-blink-features=AutomationControlled"],
                proxy={"server": seed_proxy.url, "username": "hutch",
                       "password": "p" * 32, "bypass": ""})
            page = context.pages[0] if context.pages else await context.new_page()
            origin = f"http://127.0.0.2:{server.port}"
            await page.goto(origin + "/", wait_until="domcontentloaded")
            await page.evaluate(
                "() => navigator.serviceWorker.register('/sw.js').then(r => r.scope)",
                isolated_context=False)
            await asyncio.sleep(.5)
            await context.close()
    finally:
        await seed_proxy.stop()

    baseline_settings = _preferences(profile)["extensions"]["settings"]
    baseline_ids = set(baseline_settings)
    assert baseline_ids and _GUARD_ID not in baseline_ids
    baseline_state = {
        extension_id: {
            key: baseline_settings[extension_id].get(key)
            for key in ("path", "state", "location")}
        for extension_id in baseline_ids}
    server.seed = False
    server.paths.clear()
    server.requests.clear()
    first = await _fenced_run(root, profile, server)
    first_wire = list(server.paths)
    first_requests = list(server.requests)
    first_settings = _preferences(profile)["extensions"]["settings"]
    first_ids = set(first_settings)

    server.paths.clear()
    server.requests.clear()
    second = await _fenced_run(root, profile, server)
    second_wire = list(server.paths)
    second_requests = list(server.requests)
    second_settings = _preferences(profile)["extensions"]["settings"]

    for result, wire, requests in (
            (first, first_wire, first_requests),
            (second, second_wire, second_requests)):
        assert wire and wire[0] == "/"
        assert not any(path.startswith(("/sw.js", "/startup-leak", "/ws"))
                       for path in wire)
        assert ("POST", "/captcha/verify") in requests
        assert result["state"] == {
            "webdriver": False, "cookie": "warm=seed", "local": "seed",
            "reg": "blocked", "ws": "blocked", "post": "accepted",
            "chromeRuntime": "undefined",
            "nativeSW": True, "nativeWS": True, "pw": [],
        }
        assert result["probe"] == "blocked"
        assert any(item["method"] == "WS" for item in result["evidence"]["blocked"])
        assert all("secret" not in str(item) for item in result["evidence"]["blocked"])
        assert result["sw_trace"][0] == "ServiceWorker.enable"
        assert result["sw_trace"][-1] == "CDPSession.detach"
        assert set(result["sw_trace"]).issubset({
            "ServiceWorker.enable", "ServiceWorker.unregister",
            "ServiceWorker.stopWorker", "ServiceWorker.disable", "CDPSession.detach"})
        assert "Runtime.enable" not in result["browser_trace"]
        assert "Console.enable" not in result["browser_trace"]
        assert "--remote-debugging-pipe" in result["cmdline"]
        assert result["cmdline"].count(
            "--disable-blink-features=AutomationControlled") == 1
        assert not any(item in result["cmdline"] for item in (
            "--disable-field-trial-config", "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--enable-features=CDPScreenshotNewSurface",
            "--disable-renderer-backgrounding", "--force-color-profile=srgb"))
        assert not any(item.startswith("--disable-features=") and
                       "ThirdPartyStoragePartitioning" in item
                       for item in result["cmdline"])
        assert all("chrome-extension://" not in url
                   for _method, url, _resource_type in result["intents"])
        correlations = {item["correlation_id"] for item in result["evidence"]["requests"]}
        assert correlations
        assert correlations.issubset({
            item["correlation_id"] for item in result["proxy_authority"]})
        assert all(event["complete"] and event["vetted_addresses"]
                   for event in result["proxy_connections"])
        assert all(set(event["authority_correlations"]).issubset(correlations)
                   for event in result["proxy_connections"])

    assert baseline_ids.issubset(first_settings) and baseline_ids.issubset(second_settings)
    assert _GUARD_ID in first_settings and _GUARD_ID in second_settings
    assert set(second_settings) == first_ids
    for extension_id, expected in baseline_state.items():
        assert {key: first_settings[extension_id].get(key) for key in expected} == expected
        assert {key: second_settings[extension_id].get(key) for key in expected} == expected
    assert {path.name for path in Path("hutch/fenced_extension").iterdir()} == {
        "manifest.json", "rules.json"}
    await server.stop()


@pytest.mark.asyncio
async def test_unsafe_extension_switch_has_no_page_surface_delta(tmp_path):
    if not Path(_CHROME).is_file():
        pytest.skip("Google Chrome is not installed")

    async def surface(playwright, name, extra_args):
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(tmp_path / name), executable_path=_CHROME,
            headless=True, no_viewport=True, chromium_sandbox=True,
            args=["--disable-blink-features=AutomationControlled", *extra_args])
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto("data:text/html,<title>fixture</title>")
            return await page.evaluate("""() => ({
                webdriver:navigator.webdriver, ua:navigator.userAgent,
                platform:navigator.platform, vendor:navigator.vendor,
                languages:navigator.languages, plugins:[...navigator.plugins].map(p=>p.name),
                mimeTypes:[...navigator.mimeTypes].map(m=>m.type),
                chromeKeys:Object.keys(chrome).sort(), chromeRuntime:typeof chrome.runtime,
                nativeWS:String(WebSocket).includes('[native code]'),
                globals:Object.getOwnPropertyNames(globalThis)
                  .filter(n=>/extension|unsafe/i.test(n)).sort()
            })""", isolated_context=False)
        finally:
            await context.close()

    async with _driver.async_playwright("patchright")() as playwright:
        baseline = await surface(playwright, "baseline", [])
        unsafe = await surface(
            playwright, "unsafe", ["--enable-unsafe-extension-debugging"])
    assert unsafe == baseline


@pytest.mark.asyncio
async def test_minimal_switch_ab_has_exact_argv_delta_and_no_detector_surface_delta(
        tmp_path):
    if not Path(_CHROME).is_file():
        pytest.skip("Google Chrome is not installed")

    async def run(playwright, name, ignored, *, capture_argv=False):
        profile = tmp_path / name
        args = ["--proxy-server=http://127.0.0.1:9",
                "--proxy-bypass-list=<-loopback>"]
        if capture_argv:
            # This flag only unlocks Browser.getBrowserCommandLine in the two
            # argv-only controls. Detector surfaces use the unmodified launches.
            args.append("--enable-automation")
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile), executable_path=_CHROME,
            headless=True, no_viewport=True, chromium_sandbox=True,
            ignore_default_args=list(ignored),
            args=args)
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto("data:text/html,<title>switch-ab</title>")
            surface = await page.evaluate("""() => ({
                webdriver:navigator.webdriver, ua:navigator.userAgent,
                platform:navigator.platform, vendor:navigator.vendor,
                languages:navigator.languages,
                plugins:[...navigator.plugins].map(p=>p.name),
                screen:[screen.width,screen.height,screen.colorDepth,screen.pixelDepth],
                window:[innerWidth,innerHeight,outerWidth,outerHeight,devicePixelRatio],
                focus:document.hasFocus(), chromeRuntime:typeof chrome.runtime,
                nativeSW:typeof ServiceWorkerContainer==='undefined' ? 'unavailable' :
                  String(ServiceWorkerContainer.prototype.register).includes('[native code]'),
                nativeWS:String(WebSocket).includes('[native code]'),
                pw:Object.getOwnPropertyNames(globalThis).filter(n=>n.startsWith('__pw'))
            })""", isolated_context=False)
            argv = ()
            if capture_argv:
                cdp = await context.browser.new_browser_cdp_session()
                try:
                    command = await cdp.send("Browser.getBrowserCommandLine")
                    argv = tuple(command["arguments"])
                finally:
                    await cdp.detach()
            return surface, argv
        finally:
            await context.close()

    async with _driver.async_playwright("patchright")() as playwright:
        baseline_surface, _ = await run(playwright, "default", ())
        minimal_surface, _ = await run(
            playwright, "minimal", _PATCHRIGHT_DEFAULT_ARGS_TO_REMOVE)
        _, baseline_argv = await run(
            playwright, "default-argv", (), capture_argv=True)
        _, minimal_argv = await run(
            playwright, "minimal-argv", _PATCHRIGHT_DEFAULT_ARGS_TO_REMOVE,
            capture_argv=True)

    assert baseline_surface == minimal_surface
    assert minimal_surface["webdriver"] is False

    def normalized(argv):
        return {item for item in argv[1:]
                if not item.startswith("--user-data-dir=") and item != "about:blank"}

    removed = normalized(baseline_argv) - normalized(minimal_argv)
    added = normalized(minimal_argv) - normalized(baseline_argv)
    assert removed == set(_PATCHRIGHT_DEFAULT_ARGS_TO_REMOVE)
    assert added == set()
