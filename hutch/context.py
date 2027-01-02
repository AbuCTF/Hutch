import contextlib
import fnmatch
import inspect
import os
import time
import weakref
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

from .events import _Subscribers


@dataclass
class NetworkEntry:
    seq: int
    method: str
    url: str
    status: Optional[int] = None
    request_headers: dict = field(default_factory=dict)
    response_headers: Optional[dict] = None
    request_body: Optional[str] = None
    response_body: Optional[str] = None
    resource_type: str = "other"
    timing: float = 0.0
    size: int = 0
    timestamp: float = 0.0
    phases: Optional[dict] = None
    server: str | None = None
    tls: dict | None = None
    redirected_from: str | None = None
    from_service_worker: bool = False
    set_cookies: list | None = None
    frame: str | None = None


@dataclass
class SocketEntry:
    seq: int
    url: str
    opened: float
    closed: float | None = None
    sent: int = 0
    received: int = 0


@dataclass
class FrameEntry:
    seq: int
    socket: int
    direction: str
    size: int
    text: str | None = None
    timestamp: float = 0.0


@dataclass
class ConsoleEntry:
    seq: int
    level: str
    text: str
    source: Optional[str] = None
    line: Optional[int] = None
    timestamp: float = 0.0


@dataclass
class ErrorEntry:
    seq: int
    message: str
    stack: Optional[str] = None
    timestamp: float = 0.0


@dataclass
class NavigationEntry:
    seq: int
    url: str
    timestamp: float = 0.0


@dataclass
class Snapshot:
    url: str
    title: str
    cursor: int
    timestamp: float
    cookies: list = field(default_factory=list)
    dom: Optional[str] = None
    screenshot: Optional[bytes] = None
    network: list = field(default_factory=list)
    console: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    navigations: list = field(default_factory=list)
    storage: Optional[dict] = None


@dataclass
class Diff:
    cursor: int
    network_added: list = field(default_factory=list)
    console_added: list = field(default_factory=list)
    errors_added: list = field(default_factory=list)
    navigations_added: list = field(default_factory=list)
    cookies_added: list = field(default_factory=list)
    cookies_removed: list = field(default_factory=list)


_INTERNAL_SCHEMES = ("chrome://", "chrome-untrusted://", "chrome-extension://",
                     "devtools://", "edge://", "brave://")

_BODY_MAX = 65536
_BODY_MAX_RESPONSE = 1_048_576  # 1 MB default for response body capture
_SCRIPT_MAX = 8 * 1_048_576
_FRAME_TEXT_MAX = 2048
_BODY_BUDGET = int(float(os.environ.get("HUTCH_CAPTURE_MB", 64)) * 1_048_576)
_CONSOLE_MAX = 16384
_PENDING_MAX = 2000
_LONG_LIVED = frozenset({"websocket", "eventsource", "media", "image", "font", "ping", "manifest", "prefetch",
                         "texttrack", "cspviolationreport"})

_TEXT_CONTENT_TYPES = frozenset({
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-javascript",
    "application/xhtml+xml",
    "application/x-www-form-urlencoded",
    "application/ld+json",
    "application/manifest+json",
    "application/graphql",
    "application/soap+xml",
    "application/graphql-response+json",
    "application/csp-report",
    "application/problem+json",
    "application/vnd.api+json",
})


def _should_capture_body(content_type):
    """Return True for text-based content types worth capturing."""
    if not content_type:
        return False
    ct = content_type.split(";")[0].strip().lower()
    if ct.startswith(("text/", "application/json")):
        return True
    if ct in _TEXT_CONTENT_TYPES:
        return True
    if ct.endswith(("+json", "+xml")):
        return True
    return False


def _cookie_shape(raw):
    """A Set-Cookie header as its name and attributes, never its value."""
    parts = [p.strip() for p in raw.split(";")]
    return {"name": parts[0].split("=", 1)[0].strip(), "attributes": [p for p in parts[1:] if p]}


def _body_size(entry):
    def size(text):
        if not text:
            return 0
        return len(text) if text.isascii() else len(text.encode("utf-8", "surrogatepass"))

    return size(entry.request_body) + size(entry.response_body)


class RingBuffer:

    def __init__(self, maxlen):
        self._buf = deque(maxlen=maxlen)

    def append(self, item):
        self._buf.append(item)

    def since(self, seq):
        return [e for e in self._buf if e.seq > seq]

    def all(self):
        return list(self._buf)

    def query(self, **filters):
        results = list(self._buf)
        for key, val in filters.items():
            if val is None:
                continue
            if key == "pattern":
                results = [e for e in results if fnmatch.fnmatch(
                    getattr(e, "url", getattr(e, "text", "")), val)]
            elif key == "since":
                results = [e for e in results if e.seq > val]
            elif key == "method":
                results = [e for e in results if getattr(e, "method", "") == val.upper()]
            elif key == "types":
                results = [e for e in results if getattr(e, "resource_type", None) in val]
            elif key == "level":
                results = [e for e in results if getattr(e, "level", "") == val]
            elif key == "status":
                if isinstance(val, range):
                    results = [e for e in results
                               if getattr(e, "status", None) is not None
                               and getattr(e, "status") in val]
                else:
                    results = [e for e in results if getattr(e, "status", None) == val]
        return results

    def __len__(self):
        return len(self._buf)

    def clear(self):
        self._buf.clear()


def _phases(timing):
    """Milliseconds per phase from Playwright's request.timing (each mark is relative to startTime, -1 when absent)."""
    def span(start, end):
        a, b = timing.get(start, -1), timing.get(end, -1)
        return round(b - a, 1) if a >= 0 and b >= a else None
    return {
        "dns": span("domainLookupStart", "domainLookupEnd"),
        "connect": span("connectStart", "connectEnd"),
        "tls": span("secureConnectionStart", "connectEnd"),
        "wait": span("requestStart", "responseStart"),
        "download": span("responseStart", "responseEnd"),
        "total": round(timing["responseEnd"], 1) if timing.get("responseEnd", -1) >= 0 else None,
    }


class Context:

    def __init__(self, network_cap=1000, console_cap=500,
                 max_body_size=_BODY_MAX_RESPONSE, body_budget=_BODY_BUDGET):
        self.network = RingBuffer(network_cap)
        self.console = RingBuffer(console_cap)
        self.errors = RingBuffer(console_cap)
        self.navigations = RingBuffer(500)
        self.websockets = RingBuffer(200)
        self.frames = RingBuffer(2000)
        self._seq = 0
        self._cleared_through = 0
        self._pending = {}
        self._open = {}
        self.last_activity = 0.0
        self._pages = weakref.WeakSet()
        self._listeners = weakref.WeakKeyDictionary()
        self._last_cookies = []
        self._subscribers = _Subscribers()
        self._max_body_size = max_body_size
        self._body_budget = body_budget
        self._body_bytes = 0
        self._answered = {}
        self._finished_early = {}
        self._response_observer = None

    def _next_seq(self):
        self._seq += 1
        return self._seq

    @property
    def cursor(self):
        return self._seq

    def hook_page(self, page):
        if page in self._pages:
            return
        self._pages.add(page)
        self._listen(page, "close", self._unhook)
        self._listen(page, "request", self._on_request)
        self._listen(page, "response", self._on_response)
        self._listen(page, "requestfailed", self._on_request_failed)
        self._listen(page, "requestfinished", self._on_finished)
        self._listen(page, "console", self._on_console)
        self._listen(page, "pageerror", self._on_error)
        self._listen(page, "framenavigated", self._on_navigation)
        self._listen(page, "websocket", self._on_websocket)

    def _listen(self, source, event, callback):
        connection = self._listeners
        listeners = connection.setdefault(source, [])
        # A driver can already have scheduled the coroutine at disconnect.
        if inspect.iscoroutinefunction(callback):
            async def receive_async(value):
                if listeners and connection is self._listeners:
                    await callback(value)
            receive = receive_async
        else:
            def receive_sync(value):
                if listeners and connection is self._listeners:
                    callback(value)
            receive = receive_sync
        listeners.append((event, receive))
        source.on(event, receive)

    def _unhook(self, source):
        self._pages.discard(source)
        listeners = self._listeners.pop(source, [])
        registered = tuple(listeners)
        listeners.clear()
        for event, callback in registered:
            with contextlib.suppress(Exception):  # a closed driver can refuse removal
                source.remove_listener(event, callback)

    def _disconnect(self):
        for source in list(self._listeners):
            self._unhook(source)
        # Queued callbacks can outlive even the weak entry for their driver.
        self._listeners = weakref.WeakKeyDictionary()
        self._reset_pending()

    def busy(self, window=1.5):
        """Requests still open that started less than ``window`` seconds ago; a long poll or a beacon ages out."""
        now = time.time()
        return sum(now - started < window for started in self._open.values())

    def _capture_bodies(self):
        return self._body_budget > 0 and self.network._buf.maxlen != 0

    def _on_request(self, request):
        if request.url.startswith(_INTERNAL_SCHEMES):
            return
        if request.resource_type not in _LONG_LIVED:
            self.last_activity = time.time()
            self._open[request] = self.last_activity
            if len(self._open) > _PENDING_MAX:
                self._open.pop(next(iter(self._open)))
        body = None
        try:
            body = request.post_data if self._capture_bodies() else None
            if body and len(body) > _BODY_MAX:
                body = body[:_BODY_MAX]
        except Exception:
            pass

        entry = NetworkEntry(
            seq=self._next_seq(),
            method=request.method,
            url=request.url,
            request_headers=dict(request.headers),
            request_body=body,
            resource_type=request.resource_type,
            timestamp=time.time(),
        )
        if len(self._pending) >= _PENDING_MAX:
            self._pending.pop(next(iter(self._pending)))
        self._pending[request] = entry

    async def _on_response(self, response):
        if response.url.startswith(_INTERNAL_SCHEMES):
            return
        if response.request in self._open:
            self.last_activity = time.time()
        entry = self._pending.pop(response.request, None)
        if not entry:
            entry = NetworkEntry(
                seq=self._next_seq(),
                method=response.request.method,
                url=response.url,
                request_headers=dict(response.request.headers),
                resource_type=response.request.resource_type,
                timestamp=time.time(),
            )

        entry.status = response.status
        entry.response_headers = dict(response.headers)
        entry.timing = (time.time() - entry.timestamp) * 1000
        entry.size = int(response.headers.get("content-length", 0))
        await self._enrich(entry, response)
        if entry.seq <= self._cleared_through:
            return

        content_type = response.headers.get("content-type", "")
        cap = _SCRIPT_MAX if entry.resource_type == "script" else self._max_body_size
        if _should_capture_body(content_type):
            declared = int(response.headers.get("content-length", 0))
            observer = self._response_observer
            observe = observer is not None and observer.accepts(entry)
            if observe:
                prepare = getattr(observer, "prepare_body", None)
                if callable(prepare):
                    observe = prepare()
            if observe or (self._capture_bodies() and declared <= cap):
                try:
                    raw = await response.body()
                    if entry.seq <= self._cleared_through:
                        return
                    if raw is not None and (observe or len(raw) <= cap):
                        text = raw.decode("utf-8", errors="replace")
                        if len(raw) <= cap:
                            entry.response_body = text
                            entry.size = len(raw)
                        if observe:
                            observer.observe(entry, text)
                except Exception:
                    pass

        if entry.seq <= self._cleared_through:
            return
        self._add_network(entry)
        if self._finished_early.pop(response.request, None):
            await self._finish(entry, response.request)
        else:
            self._answered[response.request] = entry
            if len(self._answered) > _PENDING_MAX:
                self._answered.pop(next(iter(self._answered)))
        if entry.seq > self._cleared_through:
            self._emit("network", entry)

    async def _enrich(self, entry, response):
        """Where the answer came from: server address, TLS, redirect, frame, service worker, cookies set."""
        request = response.request
        with contextlib.suppress(Exception):
            if request.redirected_from:
                entry.redirected_from = request.redirected_from.url
        with contextlib.suppress(Exception):
            if request.frame.parent_frame:
                entry.frame = request.frame.url
        with contextlib.suppress(Exception):
            entry.from_service_worker = bool(response.from_service_worker)
        with contextlib.suppress(Exception):
            addr = await response.server_addr()
            if addr:
                entry.server = f"{addr['ipAddress']}:{addr['port']}"
        if entry.url.startswith("https:"):
            with contextlib.suppress(Exception):
                details = await response.security_details()
                if details:
                    entry.tls = {"protocol": details.get("protocol"), "issuer": details.get("issuer"),
                                 "subject": details.get("subjectName"), "valid_to": details.get("validTo")}
        with contextlib.suppress(Exception):
            cookies = [_cookie_shape(h["value"]) for h in await response.headers_array()
                       if h["name"].lower() == "set-cookie"]
            if cookies:
                entry.set_cookies = cookies

    def _on_websocket(self, ws):
        sock = SocketEntry(seq=self._next_seq(), url=ws.url, opened=time.time())
        self.websockets.append(sock)

        def closed(source):
            sock.closed = time.time()
            self._unhook(source)

        self._listen(ws, "framesent", lambda payload: self._frame(sock, "sent", payload))
        self._listen(ws, "framereceived", lambda payload: self._frame(sock, "received", payload))
        self._listen(ws, "close", closed)

    def _frame(self, sock, direction, payload):
        text = payload[:_FRAME_TEXT_MAX] if isinstance(payload, str) else None
        size = len(payload.encode()) if isinstance(payload, str) else len(payload or b"")
        if direction == "sent":
            sock.sent += 1
        else:
            sock.received += 1
        self.frames.append(FrameEntry(seq=self._next_seq(), socket=sock.seq, direction=direction,
                                      size=size, text=text, timestamp=time.time()))

    async def _on_finished(self, request):
        """Chrome's own resource timing, split into phases, and the bytes that crossed the wire."""
        if self._open.pop(request, None) is not None:
            self.last_activity = time.time()
        entry = self._answered.pop(request, None)
        if entry is None:
            self._finished_early[request] = True
            if len(self._finished_early) > _PENDING_MAX:
                self._finished_early.pop(next(iter(self._finished_early)))
            return
        await self._finish(entry, request)

    async def _finish(self, entry, request):
        entry.phases = _phases(request.timing)
        try:
            sizes = await request.sizes()
            entry.size = sizes.get("responseBodySize") or entry.size
        except Exception:
            pass

    def log_entry(self, params):
        """A browser log entry from the CDP Log domain: network errors, violations, deprecations."""
        item = params.get("entry") or {}
        last = self.console._buf[-1] if len(self.console._buf) else None
        if last and last.text == item.get("text") and last.source == item.get("url"):
            return
        entry = ConsoleEntry(
            seq=self._next_seq(),
            level=item.get("level", "info"),
            text=f"[{item.get('source', 'other')}] {item.get('text', '')}"[:_CONSOLE_MAX],
            source=item.get("url"),
            line=item.get("lineNumber"),
            timestamp=time.time(),
        )
        self.console.append(entry)
        self._emit("console", entry)

    @property
    def body_bytes(self):
        """UTF-8 bytes in retained request and response text, excluding metadata."""
        return self._body_bytes

    def _add_network(self, entry):
        """Append within the byte budget: the oldest bodies go first, their metadata stays."""
        buf = self.network._buf
        if buf.maxlen == 0:
            entry.request_body = entry.response_body = None
            return
        if len(buf) == buf.maxlen:
            oldest = buf[0]
            self._body_bytes -= _body_size(oldest)
            # A late requestfinished can keep the evicted entry in _answered.
            oldest.request_body = oldest.response_body = None
        self.network.append(entry)
        incoming = _body_size(entry)
        if incoming > self._body_budget:
            # Evicting earlier captures cannot make this pair fit.
            entry.request_body = entry.response_body = None
            return
        self._body_bytes += incoming
        if self._body_bytes <= self._body_budget:
            return
        target = self._body_budget * 0.8
        for old in buf:
            if self._body_bytes <= target or old is entry:
                break
            size = _body_size(old)
            if size:
                old.request_body = old.response_body = None
                self._body_bytes -= size

    def _on_request_failed(self, request):
        if self._open.pop(request, None) is not None:
            self.last_activity = time.time()
        entry = self._pending.pop(request, None)
        if entry:
            failure = request.failure
            entry.status = 0
            entry.timing = (time.time() - entry.timestamp) * 1000
            entry.response_headers = {"x-failure": failure or "unknown"}
            self._add_network(entry)
            self._emit("network", entry)

    def _on_console(self, msg):
        location = msg.location if hasattr(msg, "location") else {}
        entry = ConsoleEntry(
            seq=self._next_seq(),
            level=msg.type,
            text=msg.text if len(msg.text) <= _CONSOLE_MAX else msg.text[:_CONSOLE_MAX] + "…",
            source=location.get("url") if isinstance(location, dict) else None,
            line=location.get("lineNumber") if isinstance(location, dict) else None,
            timestamp=time.time(),
        )
        self.console.append(entry)
        self._emit("console", entry)

    def _on_error(self, error):
        entry = ErrorEntry(
            seq=self._next_seq(),
            message=str(error),
            stack=error.stack if hasattr(error, "stack") else None,
            timestamp=time.time(),
        )
        self.errors.append(entry)
        self._emit("error", entry)

    def _on_navigation(self, frame):
        if frame.parent_frame:
            return
        entry = NavigationEntry(
            seq=self._next_seq(),
            url=frame.url,
            timestamp=time.time(),
        )
        self.navigations.append(entry)
        self._emit("navigation", entry)

    def _emit(self, event_type, entry):
        for sub in self._subscribers:
            sub(event_type, entry)

    def subscribe(self, callback):
        return self._subscribers.add(callback)

    def set_response_observer(self, observer):
        self._response_observer = observer

    def query_network(self, **filters):
        return self.network.query(**filters)

    def query_console(self, **filters):
        return self.console.query(**filters)

    def diff(self, since=0, current_cookies=None):
        cookies_added = []
        cookies_removed = []
        if current_cookies is not None:
            old_set = {(c.get("name"), c.get("domain"), c.get("path"))
                       for c in self._last_cookies}
            new_set = {(c.get("name"), c.get("domain"), c.get("path"))
                       for c in current_cookies}
            cookies_added = [c for c in current_cookies
                             if (c.get("name"), c.get("domain"), c.get("path"))
                             not in old_set]
            cookies_removed = [c for c in self._last_cookies
                               if (c.get("name"), c.get("domain"), c.get("path"))
                               not in new_set]
            self._last_cookies = list(current_cookies)

        return Diff(
            cursor=self._seq,
            network_added=self.network.since(since),
            console_added=self.console.since(since),
            errors_added=self.errors.since(since),
            navigations_added=self.navigations.since(since),
            cookies_added=cookies_added,
            cookies_removed=cookies_removed,
        )

    def _reset_pending(self):
        # A response can still be awaiting headers, a body or transfer timing.
        self._cleared_through = self._seq
        self._pending.clear()
        self._open.clear()
        self._answered.clear()
        self._finished_early.clear()
        self.last_activity = 0.0

    def clear(self):
        self._reset_pending()
        self.network.clear()
        self.console.clear()
        self.errors.clear()
        self.navigations.clear()
        self.websockets.clear()
        self.frames.clear()
        self._body_bytes = 0
        self._last_cookies = []
