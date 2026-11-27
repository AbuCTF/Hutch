"""Policy-blind browser engine for a trusted external authority.

The fenced engine does not decide scope, credentials, or mutations.  It starts
Chrome over the Playwright pipe, installs a browser-wide request pause before
creating a context, and asks an injected authority for every HTTP request.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import time
import urllib.parse
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Protocol

from . import driver as _driver


PROTOCOL = "hutch-engine/1"
MAX_FRAME_BYTES = 1_000_000
MAX_NETWORK_EVENTS = 5_000
MAX_VISIBLE_TEXT_BYTES = 64_000
_ENGINE_CAPABILITIES = (
    "health.ping", "nav.goto", "observe.digest", "observe.network",
    "observe.visible_text", "tabs.list",
)
_FORBIDDEN_INJECTED_HEADERS = {
    "connection", "content-length", "cookie", "host", "origin",
    "proxy-authenticate", "proxy-authorization", "proxy-connection", "te",
    "trailer", "transfer-encoding", "upgrade", "via", "forwarded",
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
}
_log = logging.getLogger(__name__)


class _VisibleTextParser(HTMLParser):
    """Bounded text extraction without JavaScript or Runtime evaluation."""

    _SKIP = {"script", "style", "template", "noscript"}
    _BREAK = {"br", "p", "div", "li", "tr", "section", "article", "h1", "h2", "h3",
              "h4", "h5", "h6"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, _attrs):
        tag = tag.lower()
        if tag in self._SKIP:
            self._skip_depth += 1
        elif not self._skip_depth and tag in self._BREAK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif not self._skip_depth and tag in self._BREAK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)

    def rendered(self) -> tuple[str, bool]:
        text = "\n".join(
            line for line in (" ".join(raw.split()) for raw in "".join(self.parts).splitlines())
            if line)
        encoded = text.encode()
        if len(encoded) <= MAX_VISIBLE_TEXT_BYTES:
            return text, False
        return encoded[:MAX_VISIBLE_TEXT_BYTES].decode("utf-8", "ignore"), True


class EngineError(RuntimeError):
    """Base error for the fenced engine SPI."""


class EngineValidationError(EngineError):
    """The immutable session or an operation is malformed."""


class EnginePolicyDenied(EngineError):
    """The authority denied an operation."""


@dataclass(frozen=True)
class EngineHello:
    protocol: str
    build_digest: str
    drivers: tuple[str, ...]
    displays: tuple[str, ...]
    capabilities: tuple[str, ...]
    limits: Mapping[str, int]

    def to_dict(self) -> dict:
        value = asdict(self)
        value["drivers"] = list(self.drivers)
        value["displays"] = list(self.displays)
        value["capabilities"] = list(self.capabilities)
        value["limits"] = dict(self.limits)
        return value


@dataclass(frozen=True)
class SessionSpec:
    protocol: str
    build_digest: str
    session_id: str
    lease_expires_at: float
    program_id: str
    policy_generation: str
    policy_digest: str
    account_label: str
    credential_handle: str
    credential_digest: str
    base_origin: str
    credential_origin: str
    allowed_origins: tuple[str, ...]
    resolver_digest: str
    profile_binding: str
    profile_mode: str
    driver: str
    display: str
    network_mode: str
    capability_ceiling: tuple[str, ...]
    controller_uid: int
    nonce: str
    signature: str

    @classmethod
    def from_dict(cls, value: Mapping) -> "SessionSpec":
        required = set(cls.__dataclass_fields__)
        if set(value) != required:
            missing = sorted(required - set(value))
            extra = sorted(set(value) - required)
            raise EngineValidationError(
                f"invalid session fields; missing={missing}, extra={extra}")
        if not isinstance(value["allowed_origins"], (list, tuple)) \
                or not isinstance(value["capability_ceiling"], (list, tuple)):
            raise EngineValidationError("session collections must be arrays")
        spec = cls(
            **{**value,
               "allowed_origins": tuple(value["allowed_origins"]),
               "capability_ceiling": tuple(value["capability_ceiling"])})
        spec.validate()
        return spec

    def validate(self) -> None:
        if self.protocol != PROTOCOL:
            raise EngineValidationError("unsupported engine protocol")
        if self.driver != "patchright-chrome":
            raise EngineValidationError("fenced v1 requires patchright-chrome")
        if self.network_mode != "get_head_only":
            raise EngineValidationError("unsupported fenced network mode")
        if self.profile_mode not in ("ephemeral", "persistent"):
            raise EngineValidationError("invalid profile mode")
        if self.display not in ("cage-nested", "xvfb", "headless-lab"):
            raise EngineValidationError("invalid display")
        if self.lease_expires_at <= time.time():
            raise EngineValidationError("engine lease expired")
        if not self.session_id or not self.program_id or not self.profile_binding:
            raise EngineValidationError("session identity is incomplete")
        if len(self.allowed_origins) == 0 or len(self.allowed_origins) > 32:
            raise EngineValidationError("invalid allowed origins")
        origins = tuple(sorted({_origin(item) for item in self.allowed_origins}))
        if origins != self.allowed_origins:
            raise EngineValidationError("allowed origins are not canonical and sorted")
        if _origin(self.base_origin) not in origins:
            raise EngineValidationError("base origin is not allowed")
        if _origin(self.credential_origin) not in origins:
            raise EngineValidationError("credential origin is not allowed")
        if not self.policy_generation:
            raise EngineValidationError("policy generation is missing")
        if len(set(self.capability_ceiling)) != len(self.capability_ceiling) \
                or not set(self.capability_ceiling).issubset(_ENGINE_CAPABILITIES):
            raise EngineValidationError("invalid capability ceiling")
        for digest in (self.build_digest, self.policy_generation, self.policy_digest,
                       self.resolver_digest, self.credential_digest):
            if not isinstance(digest, str) or digest and (
                    len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)):
                raise EngineValidationError("invalid digest")
        if self.controller_uid < 0 or len(self.nonce) < 24 or not self.signature:
            raise EngineValidationError("session authority binding is incomplete")


@dataclass(frozen=True)
class RequestIntent:
    correlation_id: str
    session_id: str
    policy_digest: str
    url: str
    method: str
    resource_type: str
    browser_headers: Mapping[str, str]


@dataclass(frozen=True)
class RequestDecision:
    correlation_id: str
    allow: bool
    required_headers: Mapping[str, str]
    nonce: str
    expires_at: float
    signature: str


class RequestAuthority(Protocol):
    async def authorize_request(self, intent: RequestIntent) -> RequestDecision: ...


DecisionVerifier = Callable[[RequestIntent, RequestDecision], Awaitable[None] | None]


@dataclass(frozen=True)
class LaunchConfig:
    executable_path: str
    proxy_server: str
    proxy_username: str
    proxy_password: str
    headless: bool = True
    browser_args: tuple[str, ...] = ()
    environment: Mapping[str, str] | None = None

    def validate(self) -> None:
        if not self.executable_path.startswith("/"):
            raise EngineValidationError("browser executable must be absolute")
        parsed = urllib.parse.urlsplit(self.proxy_server)
        if parsed.scheme not in ("http", "socks5") or not parsed.hostname or not parsed.port:
            raise EngineValidationError("a concrete connection proxy is required")
        if not self.proxy_username or len(self.proxy_username) > 128 \
                or len(self.proxy_password) < 24 or len(self.proxy_password) > 512 \
                or ":" in self.proxy_username \
                or any(char in self.proxy_username + self.proxy_password for char in "\r\n"):
            raise EngineValidationError("authenticated connection proxy credentials are required")
        if any(arg.startswith("--remote-debugging-port") for arg in self.browser_args):
            raise EngineValidationError("TCP browser debugging is forbidden")
        environment = dict(self.environment or {})
        required = {"HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "TMPDIR"}
        if not required.issubset(environment):
            raise EngineValidationError("a confined browser environment is required")
        forbidden = {"DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS",
                     "PIPEWIRE_REMOTE"}
        if forbidden.intersection(environment):
            raise EngineValidationError("ambient desktop access is forbidden")


def build_digest() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def hello(*, digest: str | None = None) -> EngineHello:
    return EngineHello(
        protocol=PROTOCOL,
        build_digest=digest or build_digest(),
        drivers=("patchright-chrome",),
        displays=("cage-nested", "xvfb", "headless-lab"),
        capabilities=_ENGINE_CAPABILITIES,
        limits={"max_tabs": 1, "max_frame_bytes": MAX_FRAME_BYTES},
    )


def _origin(url: str) -> str:
    parsed = urllib.parse.urlsplit(str(url))
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise EngineValidationError("URL must be absolute HTTP(S)")
    if parsed.username or parsed.password:
        raise EngineValidationError("URL userinfo is forbidden")
    host = parsed.hostname.encode("idna").decode("ascii").lower()
    default = 80 if parsed.scheme == "http" else 443
    port = parsed.port or default
    suffix = "" if port == default else f":{port}"
    return f"{parsed.scheme}://{host}{suffix}"


def _safe_url(url: str) -> dict:
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path or "/"
    return {
        "origin": _origin(url),
        "path_sha256": hashlib.sha256(path.encode()).hexdigest(),
    }


def _merge_headers(browser_headers: Mapping[str, str],
                   required_headers: Mapping[str, str]) -> dict[str, str]:
    result = {str(key): str(value) for key, value in browser_headers.items()}
    lower = {key.lower(): key for key in result}
    for raw_name, raw_value in required_headers.items():
        name, value = str(raw_name), str(raw_value)
        if name.lower() in _FORBIDDEN_INJECTED_HEADERS or "\r" in value or "\n" in value:
            raise EngineValidationError("authority attempted a forbidden header override")
        old = lower.get(name.lower())
        if old is not None:
            del result[old]
        result[name] = value
        lower[name.lower()] = name
    return result


class FencedEngine:
    """Minimal Chrome engine.  Scope and signature truth come from *authority*."""

    def __init__(self, spec: SessionSpec, authority: RequestAuthority,
                 verify_decision: DecisionVerifier, launch: LaunchConfig,
                 *, runtime=None):
        spec.validate()
        launch.validate()
        self.spec = spec
        self.authority = authority
        self.verify_decision = verify_decision
        self.launch_config = launch
        self._runtime = runtime
        self._owns_runtime = runtime is None
        self._browser = self._context = self._page = self._cdp = None
        self._network: list[dict] = []
        self._blocked: list[dict] = []
        self._next_correlation = 1
        self._command_trace: list[str] = []
        self._gate_tasks: set[asyncio.Task] = set()
        self._gate_error: str | None = None

    @property
    def command_trace(self) -> tuple[str, ...]:
        return tuple(self._command_trace)

    async def start(self) -> dict:
        if self._browser is not None:
            return await self.ping()
        try:
            if self._runtime is None:
                self._runtime = await _driver.async_playwright("patchright")().start()
            args = [
                "--disable-quic",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--proxy-bypass-list=<-loopback>",
                *self.launch_config.browser_args,
            ]
            self._browser = await self._runtime.chromium.launch(
                executable_path=self.launch_config.executable_path,
                headless=self.launch_config.headless,
                chromium_sandbox=True,
                args=args,
                env=dict(self.launch_config.environment or {}),
                proxy={"server": self.launch_config.proxy_server,
                       "username": self.launch_config.proxy_username,
                       "password": self.launch_config.proxy_password,
                       "bypass": ""},
            )
            self._cdp = await self._browser.new_browser_cdp_session()
            self._cdp.on("Fetch.requestPaused", self._schedule_paused)
            await self._send_cdp("Fetch.enable", {
                "patterns": [{"urlPattern": "http*", "requestStage": "Request"}],
            })
            self._context = await self._browser.new_context(
                service_workers="block", accept_downloads=False)
            if hasattr(self._context, "route_web_socket"):
                await self._context.route_web_socket("**/*", lambda route: route.close())
            self._page = await self._context.new_page()
            self._page.on("dialog", lambda dialog: asyncio.create_task(dialog.dismiss()))
            self._page.on("download", lambda download: asyncio.create_task(download.cancel()))
            return await self.ping()
        except Exception:
            await self.close()
            raise

    async def _send_cdp(self, method: str, params: Mapping | None = None):
        if method in ("Runtime.enable", "Console.enable"):
            raise EngineValidationError(f"forbidden CDP command: {method}")
        self._command_trace.append(method)
        return await self._cdp.send(method, dict(params or {}))

    def _schedule_paused(self, event: Mapping):
        task = asyncio.create_task(self._handle_paused(event))
        self._gate_tasks.add(task)
        task.add_done_callback(self._gate_finished)
        return task

    def _gate_finished(self, task: asyncio.Task) -> None:
        self._gate_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            return
        self._gate_error = f"request gate failed: {type(error).__name__}"
        _log.error("fenced browser request gate failed",
                   exc_info=(type(error), error, error.__traceback__))
        if self._browser is not None:
            asyncio.create_task(self._close_terminal_browser())

    async def _close_terminal_browser(self) -> None:
        try:
            await self._browser.close()
        except Exception:
            _log.exception("terminal fenced browser close failed")

    def _check_gate(self) -> None:
        if self._gate_error:
            raise EngineError(self._gate_error)

    async def _handle_paused(self, event: Mapping) -> None:
        request = dict(event.get("request") or {})
        request_id = event.get("requestId")
        if not request_id:
            return
        method = str(request.get("method") or "").upper()
        url = str(request.get("url") or "")
        try:
            safe = {"method": method, **_safe_url(url),
                    "resource_type": str(event.get("resourceType") or "other").lower()}
        except Exception:
            await self._send_cdp("Fetch.failRequest", {
                "requestId": request_id, "errorReason": "BlockedByClient"})
            return
        if method not in ("GET", "HEAD") or safe["origin"] not in self.spec.allowed_origins:
            self._blocked.append(safe)
            del self._blocked[:-MAX_NETWORK_EVENTS]
            await self._send_cdp("Fetch.failRequest", {
                "requestId": request_id, "errorReason": "BlockedByClient"})
            return
        correlation = f"{self.spec.session_id}:{self._next_correlation}"
        self._next_correlation += 1
        intent = RequestIntent(
            correlation_id=correlation,
            session_id=self.spec.session_id,
            policy_digest=self.spec.policy_digest,
            url=url,
            method=method,
            resource_type=safe["resource_type"],
            browser_headers=dict(request.get("headers") or {}),
        )
        try:
            decision = await self.authority.authorize_request(intent)
            verified = self.verify_decision(intent, decision)
            if inspect.isawaitable(verified):
                await verified
            if decision.correlation_id != correlation or decision.expires_at <= time.time() \
                    or not decision.allow:
                raise EnginePolicyDenied("request denied")
            headers = _merge_headers(intent.browser_headers, decision.required_headers)
            self._network.append(safe)
            del self._network[:-MAX_NETWORK_EVENTS]
            await self._send_cdp("Fetch.continueRequest", {
                "requestId": request_id,
                "headers": [{"name": key, "value": value}
                            for key, value in headers.items()],
            })
        except Exception:
            self._blocked.append(safe)
            del self._blocked[:-MAX_NETWORK_EVENTS]
            await self._send_cdp("Fetch.failRequest", {
                "requestId": request_id, "errorReason": "BlockedByClient"})

    async def ping(self) -> dict:
        self._check_gate()
        if self._page is None:
            raise EngineError("engine is not running")
        if self._page.url == "about:blank":
            return {"ready": True, "origin": None, "path_sha256": None}
        return {"ready": True, **_safe_url(self._page.url)}

    async def goto(self, url: str, *, timeout_ms: int = 30_000) -> dict:
        self._check_gate()
        if _origin(url) not in self.spec.allowed_origins:
            raise EnginePolicyDenied("navigation origin is not allowed")
        await self._page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        if _origin(self._page.url) not in self.spec.allowed_origins:
            raise EnginePolicyDenied("final navigation origin is not allowed")
        return await self.ping()

    async def observe_digest(self) -> dict:
        self._check_gate()
        content = await self._page.content()
        encoded = content.encode()
        if len(encoded) > 2_000_000:
            raise EngineValidationError("page exceeds the observation ceiling")
        return {
            **(await self.ping()),
            "bytes": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
        }

    async def observe_visible_text(self) -> dict:
        """Return bounded rendered text for an authority-approved observation lane.

        This reuses the DOM serialization already used by digest observation. It
        does not evaluate JavaScript or enable Runtime/Console CDP domains.
        """
        self._check_gate()
        if "observe.visible_text" not in self.spec.capability_ceiling:
            raise EnginePolicyDenied("visible-text observation is not capability-authorized")
        content = await self._page.content()
        encoded = content.encode()
        if len(encoded) > 2_000_000:
            raise EngineValidationError("page exceeds the observation ceiling")
        parser = _VisibleTextParser()
        parser.feed(content)
        text, truncated = parser.rendered()
        rendered = text.encode()
        return {**(await self.ping()), "text": text, "bytes": len(rendered),
                "sha256": hashlib.sha256(rendered).hexdigest(), "truncated": truncated}

    async def network(self) -> dict:
        self._check_gate()
        return {"requests": list(self._network), "blocked": list(self._blocked)}

    async def tabs(self) -> dict:
        self._check_gate()
        return {"tabs": [
            {"index": index, **({"origin": None, "path_sha256": None}
                                if page.url == "about:blank" else _safe_url(page.url))}
            for index, page in enumerate(self._context.pages)
        ]}

    async def close(self) -> None:
        current = asyncio.current_task()
        pending = [task for task in self._gate_tasks
                   if task is not current and not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for item in (self._context, self._browser):
            if item is not None:
                try:
                    await item.close()
                except Exception:
                    pass
        if self._owns_runtime and self._runtime is not None:
            try:
                await self._runtime.stop()
            except Exception:
                pass
        self._context = self._browser = self._page = self._cdp = None
        self._runtime = None
        self._gate_tasks.clear()


def protocol_fixture() -> str:
    """Canonical EngineHello JSON used by cross-repository contract tests."""
    return json.dumps(hello(digest="0" * 64).to_dict(), sort_keys=True, separators=(",", ":"))
