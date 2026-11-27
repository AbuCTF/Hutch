"""Policy-blind browser engine for a trusted external authority.

The fenced engine does not decide scope, credentials, or mutations.  It starts
one persistent Chrome context over the Playwright pipe while the connection
proxy is held closed, installs browser-wide native request controls, removes
persisted web service workers, and only then asks the caller to open the proxy.
Every HTTP request is still decided by an injected authority.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import stat
import tempfile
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
    "user-agent", "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
}
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_SAFE_DISPLAY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_WEB_SCHEMES = ("http://", "https://")
_AUTHORITY_METHODS = frozenset({
    "GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS",
})
_PATCHRIGHT_DISABLED_FEATURES = (
    "AvoidUnnecessaryBeforeUnloadCheckSync",
    "DestroyProfileOnBrowserClose",
    "DialMediaRouteProvider",
    "GlobalMediaControls",
    "HttpsUpgrades",
    "LensOverlay",
    "PaintHolding",
    "ThirdPartyStoragePartitioning",
    "BlockOriginHeaderModificationOnRedirect",
    "AvoidCorsURLLoaderRestartOnRedirect",
    "Translate",
    "AutoDeElevate",
    "OptimizationHints",
    "NetworkTimeServiceQuerying",
    "AimEnabled",
    "msForceBrowserSignIn",
    "msEdgeUpdateLaunchServicesPreferredVersion",
)
# Exact Patchright 1.64.4 defaults removed from the fenced lane.  Keep the
# dependency pinned with this tuple: a changed combined feature switch must
# fail review rather than silently restore Playwright's detectable defaults.
_PATCHRIGHT_DEFAULT_ARGS_TO_REMOVE = (
    "--disable-field-trial-config",
    "--disable-background-networking",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-features=" + ",".join(_PATCHRIGHT_DISABLED_FEATURES),
    "--enable-features=CDPScreenshotNewSurface",
    "--disable-hang-monitor",
    "--disable-prompt-on-repost",
    "--disable-renderer-backgrounding",
    "--force-color-profile=srgb",
    "--disable-sync",
)
_NETWORK_GUARD_ID = "lglldlbdebcchennibncgkehcgloloig"
_NETWORK_GUARD_KEY = (
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAtcaqV0QACk+qkncOU1xl/9PHG+pD"
    "isgaLZCiWkC/Gwa6B2RAd4qGas1iE0d0UupuQjAZDApEtOdgw5bBJgtfQO6jouC3nWB3XS"
    "fm2YF2czQFqmbazHonXYHoBmhqNJVLBlVqLBg/PL3YRbrgkOS737EY22Lx2gQIX1Ab4M8xW"
    "fWqFbU7OmolNcrxio18K5e9RN1UmCWVrfb06LNvlpZPs6wJRRtW4YJqQRbWGBgAZs+fAN3e"
    "8sQMTVPtts6q+YEILEBUM6s/o/pYWwA05YEE5wEzjulCVKzbYqSp5sXDfsN3KeWdWENMEJTI"
    "ST8fW8Bkmr8AraQKTpc+7O5BzaO5DQIDAQAB")
_NETWORK_GUARD_MANIFEST = {
    "manifest_version": 3,
    "name": "Hutch Fenced Network Guard",
    "version": "1.0.0",
    "description": "Blocks protocols that the fenced request authority cannot inspect.",
    "key": _NETWORK_GUARD_KEY,
    "permissions": ["declarativeNetRequest"],
    "declarative_net_request": {
        "rule_resources": [{
            "id": "fenced_rules", "enabled": True, "path": "rules.json",
        }],
    },
}
_NETWORK_GUARD_RULES = [
    {"id": 1, "priority": 1, "action": {"type": "block"},
     "condition": {"regexFilter": "^ws://", "resourceTypes": ["websocket"]}},
    {"id": 2, "priority": 1, "action": {"type": "block"},
     "condition": {"regexFilter": "^wss://", "resourceTypes": ["websocket"]}},
]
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
        if self.network_mode not in ("get_head_only", "authority"):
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
    profile_dir: str
    proxy_server: str
    proxy_username: str
    proxy_password: str
    headless: bool = True
    browser_args: tuple[str, ...] = ()
    environment: Mapping[str, str] | None = None

    def validate(self) -> None:
        if not self.executable_path.startswith("/"):
            raise EngineValidationError("browser executable must be absolute")
        if not self.profile_dir.startswith("/"):
            raise EngineValidationError("browser profile must be absolute")
        parsed = urllib.parse.urlsplit(self.proxy_server)
        if parsed.scheme not in ("http", "socks5") or not parsed.hostname or not parsed.port:
            raise EngineValidationError("a concrete connection proxy is required")
        if not self.proxy_username or len(self.proxy_username) > 128 \
                or len(self.proxy_password) < 24 or len(self.proxy_password) > 512 \
                or ":" in self.proxy_username \
                or any(char in self.proxy_username + self.proxy_password for char in "\r\n"):
            raise EngineValidationError("authenticated connection proxy credentials are required")
        owned_switches = (
            "--remote-debugging", "--user-data-dir", "--proxy-server",
            "--proxy-bypass-list", "--no-proxy-server", "--host-resolver-rules",
            "--load-extension", "--disable-extensions", "--disable-features",
            "--enable-features", "--disable-blink-features",
            "--enable-blink-features", "--headless", "--no-sandbox",
            "--disable-web-security", "--ignore-certificate-errors",
        )
        if any(str(arg).startswith(owned_switches) for arg in self.browser_args):
            raise EngineValidationError("caller attempted an engine-owned browser switch")
        environment = dict(self.environment or {})
        required = {"HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "TMPDIR"}
        if not required.issubset(environment) or any(
                not str(environment[key]).startswith("/") for key in required):
            raise EngineValidationError("a confined browser environment is required")
        forbidden = {"DBUS_SESSION_BUS_ADDRESS", "PIPEWIRE_REMOTE", "WAYLAND_SOCKET",
                     "SSH_AUTH_SOCK"}
        if forbidden.intersection(environment):
            raise EngineValidationError("ambient desktop access is forbidden")
        display = str(environment.get("DISPLAY") or "")
        wayland = str(environment.get("WAYLAND_DISPLAY") or "")
        if self.headless:
            if display or wayland:
                raise EngineValidationError("headless launch cannot inherit a display")
        elif bool(display) == bool(wayland):
            raise EngineValidationError("headed launch requires exactly one confined display")
        elif display and not _SAFE_DISPLAY.fullmatch(display):
            raise EngineValidationError("invalid confined X display")
        elif wayland:
            runtime = str(environment.get("XDG_RUNTIME_DIR") or "")
            if not _SAFE_DISPLAY.fullmatch(wayland) or "/" in wayland \
                    or not runtime.startswith("/"):
                raise EngineValidationError("invalid confined Wayland display")


def build_digest() -> str:
    root = Path(__file__).parent
    paths = (Path(__file__), root / "fenced_extension" / "manifest.json",
             root / "fenced_extension" / "rules.json")
    digest = hashlib.sha256()
    for path in paths:
        data = path.read_bytes()
        name = path.relative_to(root).as_posix().encode()
        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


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


def _safe_websocket_url(url: str) -> dict:
    parsed = urllib.parse.urlsplit(str(url))
    if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
        raise EngineValidationError("WebSocket URL must be absolute")
    http_scheme = "http" if parsed.scheme == "ws" else "https"
    http_origin = _origin(urllib.parse.urlunsplit(
        (http_scheme, parsed.netloc, "/", "", "")))
    ws_origin = ("ws" if http_scheme == "http" else "wss") + http_origin[len(http_scheme):]
    path = parsed.path or "/"
    return {"origin": ws_origin,
            "path_sha256": hashlib.sha256(path.encode()).hexdigest()}


def _merge_headers(browser_headers: Mapping[str, str],
                   required_headers: Mapping[str, str]) -> list[dict[str, str]]:
    """Replace in place and append without reordering Chrome's header list."""
    replacements: dict[str, tuple[str, str]] = {}
    for raw_name, raw_value in required_headers.items():
        name, value = str(raw_name), str(raw_value)
        lowered = name.lower()
        if not _HEADER_NAME.fullmatch(name) or lowered in _FORBIDDEN_INJECTED_HEADERS \
                or any(char in value for char in "\r\n") or lowered in replacements:
            raise EngineValidationError("authority attempted a forbidden header override")
        replacements[lowered] = (name, value)

    result = []
    used = set()
    for raw_name, raw_value in browser_headers.items():
        name, value = str(raw_name), str(raw_value)
        replacement = replacements.get(name.lower())
        if replacement is not None:
            value = replacement[1]
            used.add(name.lower())
        result.append({"name": name, "value": value})
    for lowered, (name, value) in replacements.items():
        if lowered not in used:
            result.append({"name": name, "value": value})
    return result


def _is_service_worker_script(headers: Mapping[str, str]) -> bool:
    lowered = {str(name).lower(): str(value).strip().lower()
               for name, value in headers.items()}
    return lowered.get("service-worker") == "script" \
        or lowered.get("sec-fetch-dest") == "serviceworker"


def _is_web_url(value: object) -> bool:
    return str(value).lower().startswith(_WEB_SCHEMES)


def _validated_network_guard() -> Path:
    extension = Path(__file__).with_name("fenced_extension")
    try:
        if extension.is_symlink() or not extension.is_dir():
            raise ValueError("not a real directory")
        entries = {item.name for item in extension.iterdir()}
        if entries != {"manifest.json", "rules.json"}:
            raise ValueError("unexpected extension content")
        manifest_path = extension / "manifest.json"
        rules_path = extension / "rules.json"
        if any(path.is_symlink() or not path.is_file()
               for path in (manifest_path, rules_path)):
            raise ValueError("unsafe extension files")
        manifest = json.loads(manifest_path.read_text())
        rules = json.loads(rules_path.read_text())
    except Exception as exc:
        raise EngineError("fenced native network guard is malformed") from exc
    if manifest != _NETWORK_GUARD_MANIFEST or rules != _NETWORK_GUARD_RULES:
        raise EngineError("fenced native network guard differs from the reviewed rules")
    return extension


class FencedEngine:
    """Minimal Chrome engine.  Scope and signature truth come from *authority*."""

    def __init__(self, spec: SessionSpec, authority: RequestAuthority,
                 verify_decision: DecisionVerifier, launch: LaunchConfig,
                 activate_network: Callable[[], Awaitable[None] | None],
                 note_network_authority: Callable[[str, str], Awaitable[None] | None],
                 *, runtime=None):
        spec.validate()
        launch.validate()
        if not callable(activate_network):
            raise EngineValidationError("a held-network activator is required")
        if not callable(note_network_authority):
            raise EngineValidationError("a network authority audit binding is required")
        if spec.display == "headless-lab" and not launch.headless:
            raise EngineValidationError("headless display requires a headless launch")
        if spec.display == "cage-nested" and (
                launch.headless or not (launch.environment or {}).get("WAYLAND_DISPLAY")):
            raise EngineValidationError("nested Cage requires confined headed Wayland")
        if spec.display == "xvfb" and (
                launch.headless or not (launch.environment or {}).get("DISPLAY")):
            raise EngineValidationError("Xvfb requires a confined X display")
        self.spec = spec
        self.authority = authority
        self.verify_decision = verify_decision
        self.launch_config = launch
        self.activate_network = activate_network
        self.note_network_authority = note_network_authority
        self._runtime = runtime
        self._owns_runtime = runtime is None
        self._browser = self._context = self._page = self._cdp = None
        self._network_active = False
        self._network_guard_extension_id: str | None = None
        self._network_guard_stage: Path | None = None
        self._network_guard_stage_inode: int | None = None
        self._network: list[dict] = []
        self._blocked: list[dict] = []
        self._next_correlation = 1
        self._command_trace: list[str] = []
        self._service_worker_trace: list[str] = []
        self._gate_tasks: set[asyncio.Task] = set()
        self._gate_error: str | None = None
        self._start_lock = asyncio.Lock()

    @property
    def command_trace(self) -> tuple[str, ...]:
        return tuple(self._command_trace)

    @property
    def service_worker_trace(self) -> tuple[str, ...]:
        return tuple(self._service_worker_trace)

    async def start(self) -> dict:
        async with self._start_lock:
            if self._browser is not None and self._network_active:
                return await self.ping()
            try:
                if self._runtime is None:
                    self._runtime = await _driver.async_playwright("patchright")().start()
                args = [
                    *self.launch_config.browser_args,
                    "--disable-quic",
                    "--enable-unsafe-extension-debugging",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--proxy-bypass-list=<-loopback>",
                ]
                if not self.launch_config.headless \
                        and (self.launch_config.environment or {}).get("WAYLAND_DISPLAY") \
                        and not any(arg.startswith("--ozone-platform") for arg in args):
                    args.append("--ozone-platform=wayland")
                self._context = await self._runtime.chromium.launch_persistent_context(
                    user_data_dir=self.launch_config.profile_dir,
                    executable_path=self.launch_config.executable_path,
                    headless=self.launch_config.headless,
                    no_viewport=True,
                    chromium_sandbox=True,
                    accept_downloads=False,
                    ignore_default_args=list(_PATCHRIGHT_DEFAULT_ARGS_TO_REMOVE),
                    args=args,
                    env=dict(self.launch_config.environment or {}),
                    proxy={"server": self.launch_config.proxy_server,
                           "username": self.launch_config.proxy_username,
                           "password": self.launch_config.proxy_password,
                           "bypass": ""},
                )
                self._browser = self._context.browser
                if self._browser is None:
                    raise EngineError("persistent Chrome did not expose its browser connection")
                self._cdp = await self._browser.new_browser_cdp_session()
                self._cdp.on("Fetch.requestPaused", self._schedule_paused)
                await self._send_cdp("Fetch.enable", {
                    "patterns": [{"urlPattern": "http*", "requestStage": "Request"}],
                })
                await self._load_native_network_guard()
                await self._select_blank_page()
                await self._remove_persisted_service_workers()
                self._page.on("websocket", self._record_websocket_attempt)
                self._page.on(
                    "dialog", lambda dialog: asyncio.create_task(dialog.dismiss()))
                self._page.on(
                    "download", lambda download: asyncio.create_task(download.cancel()))
                activated = self.activate_network()
                if inspect.isawaitable(activated):
                    await activated
                self._network_active = True
                return await self.ping()
            except Exception:
                await self.close()
                raise

    async def _load_native_network_guard(self) -> None:
        extension = self._stage_network_guard(_validated_network_guard())
        result = await self._send_cdp(
            "Extensions.loadUnpacked", {"path": str(extension)})
        extension_id = str((result or {}).get("id") or "")
        if extension_id != _NETWORK_GUARD_ID:
            raise EngineError("fenced native network guard identity mismatch")
        self._network_guard_extension_id = extension_id

    def _stage_network_guard(self, source: Path) -> Path:
        parent = Path(str((self.launch_config.environment or {}).get("TMPDIR") or ""))
        try:
            parent_info = parent.lstat()
            if parent.is_symlink() or not stat.S_ISDIR(parent_info.st_mode):
                raise ValueError("unsafe staging parent")
            stage = Path(tempfile.mkdtemp(prefix="hutch-fenced-extension.", dir=parent))
            os.chmod(stage, 0o700)
            for name in ("manifest.json", "rules.json"):
                destination = stage / name
                destination.write_bytes(source.joinpath(name).read_bytes())
                os.chmod(destination, 0o400)
        except Exception as exc:
            if "stage" in locals():
                shutil.rmtree(stage, ignore_errors=True)
            raise EngineError("could not stage the fenced native network guard") from exc
        self._network_guard_stage = stage
        self._network_guard_stage_inode = stage.lstat().st_ino
        return stage

    def _remove_network_guard_stage(self) -> None:
        stage, inode = self._network_guard_stage, self._network_guard_stage_inode
        if stage is None:
            return
        try:
            parent = Path(str((self.launch_config.environment or {}).get("TMPDIR") or ""))
            if stage.parent.resolve() != parent.resolve() or stage.is_symlink() \
                    or stage.lstat().st_ino != inode:
                raise EngineError("fenced native network guard staging identity changed")
            shutil.rmtree(stage)
        finally:
            self._network_guard_stage = None
            self._network_guard_stage_inode = None

    async def _select_blank_page(self) -> None:
        pages = list(self._context.pages)
        blank = next((page for page in pages if page.url == "about:blank"), None)
        if blank is None:
            blank = await self._context.new_page()
        for page in pages:
            if page is not blank:
                await page.close()
        self._page = blank

    async def _remove_persisted_service_workers(self) -> None:
        """Remove web registrations before egress; extension workers are retained."""
        session = await self._context.new_cdp_session(self._page)
        registrations_ready = asyncio.Event()
        versions_ready = asyncio.Event()
        registrations: dict[str, Mapping] = {}
        versions: dict[str, Mapping] = {}

        def registration_update(event: Mapping) -> None:
            for item in event.get("registrations") or ():
                scope = str(item.get("scopeURL") or "")
                if scope:
                    registrations[scope] = dict(item)
            registrations_ready.set()

        def version_update(event: Mapping) -> None:
            for item in event.get("versions") or ():
                version_id = str(item.get("versionId") or "")
                if version_id:
                    versions[version_id] = dict(item)
            versions_ready.set()

        session.on("ServiceWorker.workerRegistrationUpdated", registration_update)
        session.on("ServiceWorker.workerVersionUpdated", version_update)
        try:
            await self._send_service_worker(session, "ServiceWorker.enable")
            await asyncio.wait_for(
                asyncio.gather(registrations_ready.wait(), versions_ready.wait()), 2.0)
            for scope, registration in registrations.items():
                if _is_web_url(scope) and not registration.get("isDeleted"):
                    await self._send_service_worker(
                        session,
                        "ServiceWorker.unregister", {"scopeURL": scope})
            for version_id, version in versions.items():
                if _is_web_url(version.get("scriptURL")) \
                        and str(version.get("status") or "") not in (
                            "redundant", "stopped"):
                    await self._send_service_worker(
                        session,
                        "ServiceWorker.stopWorker", {"versionId": version_id})
            await self._send_service_worker(session, "ServiceWorker.disable")
        finally:
            try:
                await session.detach()
                self._service_worker_trace.append("CDPSession.detach")
            except Exception:
                pass

    async def _send_service_worker(self, session, method: str,
                                   params: Mapping | None = None):
        if not method.startswith("ServiceWorker."):
            raise EngineValidationError("invalid service-worker cleanup command")
        self._service_worker_trace.append(method)
        return await session.send(method, dict(params or {}))

    def _record_websocket_attempt(self, websocket) -> None:
        try:
            safe = {"method": "WS", **_safe_websocket_url(websocket.url),
                    "resource_type": "websocket"}
        except Exception:
            safe = {"method": "WS", "origin": None, "path_sha256": None,
                    "resource_type": "websocket"}
        self._blocked.append(safe)
        del self._blocked[:-MAX_NETWORK_EVENTS]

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
        browser_headers = dict(request.get("headers") or {})
        mode_allows_method = method in ("GET", "HEAD") \
            if self.spec.network_mode == "get_head_only" \
            else method in _AUTHORITY_METHODS
        if _is_service_worker_script(browser_headers) \
                or safe["resource_type"] in ("serviceworker", "service_worker") \
                or not mode_allows_method \
                or safe["origin"] not in self.spec.allowed_origins:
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
            browser_headers=browser_headers,
        )
        try:
            decision = await self.authority.authorize_request(intent)
            verified = self.verify_decision(intent, decision)
            if inspect.isawaitable(verified):
                await verified
            if decision.correlation_id != correlation or decision.expires_at <= time.time() \
                    or not decision.allow:
                raise EnginePolicyDenied("request denied")
            noted = self.note_network_authority(correlation, url)
            if inspect.isawaitable(noted):
                await noted
            params = {"requestId": request_id}
            if decision.required_headers:
                params["headers"] = _merge_headers(
                    intent.browser_headers, decision.required_headers)
            await self._send_cdp("Fetch.continueRequest", params)
            self._network.append({**safe, "correlation_id": correlation})
            del self._network[:-MAX_NETWORK_EVENTS]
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
        if not self._network_active:
            raise EngineError("connection proxy is still held closed")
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
        try:
            self._remove_network_guard_stage()
        except Exception:
            _log.exception("fenced native network guard staging cleanup failed")
        if self._owns_runtime and self._runtime is not None:
            try:
                await self._runtime.stop()
            except Exception:
                pass
        self._context = self._browser = self._page = self._cdp = None
        self._network_active = False
        self._network_guard_extension_id = None
        if self._owns_runtime:
            self._runtime = None
        self._gate_tasks.clear()


def protocol_fixture() -> str:
    """Canonical EngineHello JSON used by cross-repository contract tests."""
    return json.dumps(hello(digest="0" * 64).to_dict(), sort_keys=True, separators=(",", ":"))
