"""The Explorer's adapter for a plain local Chrome page, the kind Hutch's local Session drives.

Observation reads the accessibility tree and DOM over a page CDP session, never page script. Clicks and
typing are native input events. A context route holds every write: reads continue at once, any other method
waits until the Explorer resolves it, and anything but ALLOW aborts it inside the browser. `allowed_origins` is
the app's edge, not a filter: pages, scripts and images from anywhere load as usual, but the tab never leaves it.
A link or script navigation to another origin, and a redirect from an app URL to another origin (seen at the
response stage, before the browser follows it), are answered with 204 No Content so the tab stays where it is; a
link that opens a new tab is answered the same way and the tab closed. Each is recorded. A write to another
origin is not sent.
With `writes="none"` every write is recorded and refused, so an app can be mapped without changing it.
Raw URLs and input values stay inside the adapter and the resolver.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from html.parser import HTMLParser

from hutch import driver as _driver
from hutch.explore.core import state_key
from hutch.explore.types import (
    ActionOutcome,
    Checkpoint,
    Click,
    Disposition,
    Element,
    ElementRef,
    ExplorerAction,
    Fill,
    HeldRequest,
    InputHandle,
    InputResolver,
    ObservedRequest,
    RequestClass,
    RequestId,
    RequestOutcome,
    Role,
    StateKey,
    SurfaceSnapshot,
)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
NUMBER = re.compile(r"\d+")
MAX_CHECKPOINTS = 512
MAX_ELEMENTS = 400
MAX_CLICKABLES = 80
MAX_VISIBLE_TEXT_BYTES = 64_000
_INTERACTIVE_ROLES = frozenset({
    "button", "link", "textbox", "searchbox", "combobox", "checkbox", "radio",
    "switch", "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "option",
    "spinbutton", "slider", "listbox",
})
_NOT_CONTROLS = frozenset({"html", "head", "body", "label", "option"})
_CONSTRAINT_ATTRIBUTES = ("maxlength", "minlength", "pattern", "min", "max", "step")
_ID_SEGMENT = re.compile(
    r"^(\d+|[0-9a-f]{12,}|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}|[A-Za-z0-9_.~-]{24,})$", re.I)


class AdapterError(RuntimeError):
    pass


def _origin(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(str(url))
        port = parsed.port
    except ValueError as e:
        raise AdapterError(f"URL does not parse: {e}") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise AdapterError("URL must be absolute HTTP(S)")
    if parsed.username or parsed.password:
        raise AdapterError("URL userinfo is forbidden")
    host = parsed.hostname.encode("idna").decode("ascii").lower()
    default = 80 if parsed.scheme == "http" else 443
    port = port or default
    return f"{parsed.scheme}://{host}" + ("" if port == default else f":{port}")


def _path_template(url: str) -> str:
    """Path with id-like segments as {id} and the query reduced to its sorted parameter names."""
    parsed = urllib.parse.urlsplit(str(url))
    segments = ["{id}" if _ID_SEGMENT.match(part) else part for part in (parsed.path or "/").split("/")]
    names = sorted({name for name, _ in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)})
    return "/".join(segments) + ("?" + "&".join(names) if names else "")


class _VisibleTextParser(HTMLParser):
    """Bounded page text from serialized HTML, without running script in the page."""

    _SKIP = {"script", "style", "template", "noscript"}
    _BREAK = {"br", "p", "div", "li", "tr", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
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
        text = "\n".join(line for line in (" ".join(raw.split()) for raw in "".join(self.parts).splitlines()) if line)
        encoded = text.encode()
        if len(encoded) <= MAX_VISIBLE_TEXT_BYTES:
            return text, False
        return encoded[:MAX_VISIBLE_TEXT_BYTES].decode("utf-8", "ignore"), True


FAILURES = (*_driver.ERRORS, *_driver.TIMEOUTS, AdapterError, KeyError)


def name_template(name: str) -> str:
    return NUMBER.sub("{n}", " ".join(name.split()))[:120]


def _digest(url: str) -> str:
    return hashlib.sha256((urllib.parse.urlsplit(url).path or "/").encode()).hexdigest()


def _body_keys(request) -> tuple[str, ...]:
    raw = request.post_data or ""
    kind = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if kind == "application/json":
        try:
            data = json.loads(raw)
        except ValueError:
            return ()
        return tuple(sorted(data)) if isinstance(data, dict) else ()
    if kind == "application/x-www-form-urlencoded":
        return tuple(sorted({k for k, _ in urllib.parse.parse_qsl(raw, keep_blank_values=True)}))
    return ()


@dataclass
class _Held:
    request: object
    decided: asyncio.Future


def _allowed(origin: str) -> str:
    try:
        return _origin(origin)
    except AdapterError:
        raise AdapterError(f"{origin!r} is not an http(s) origin; give one origin or a list of them") from None


def _safe_origin(url: str) -> str:
    try:
        return _origin(url)
    except AdapterError:
        return url.split(":", 1)[0] + ":"


class LocalAdapter:
    def __init__(self, page, role: Role, resolver: InputResolver, *,
                 allowed_origins: Iterable[str] | Callable[[str], bool] | None = None,
                 canaries: Mapping[InputHandle, str] | None = None, settle_ms: int = 800,
                 hold_wait_ms: int = 1500, hold_seconds: float = 120, writes: str = "own") -> None:
        if writes not in ("own", "none"):
            raise ValueError("writes is 'own' or 'none'")
        self.writes = writes
        self.page, self.role, self.resolver = page, role, resolver
        if allowed_origins is None or callable(allowed_origins):
            self._allows = allowed_origins
        else:
            origins = frozenset(_allowed(o) for o in ([allowed_origins] if isinstance(allowed_origins, str)
                                                       else allowed_origins))
            self._allows = origins.__contains__
        self.canaries = canaries if canaries is not None else {}
        self.settle_ms, self.hold_wait_ms, self.hold_seconds = settle_ms, hold_wait_ms, hold_seconds
        self.blocked: list[dict] = []
        self.resolved: list[tuple[RequestId, Disposition, RequestClass]] = []
        self._held: dict[RequestId, _Held] = {}
        self._log: list[ObservedRequest] = []
        self._seen = 0
        self._next = 1
        self._checkpoints: dict[str, str] = {}
        self._return: str | None = None
        self._cdp = self._cdp_for = None
        self._guard = self._main_frame = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        await self.page.context.route("**/*", self._route)
        if self._allows is None:
            return
        self.page.context.on("page", self._on_tab)
        self._guard = await self.page.context.new_cdp_session(self.page)
        self._main_frame = (await self._guard.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
        self._guard.on("Fetch.requestPaused", self._on_document)
        await self._guard.send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Response"}]})

    async def stop(self) -> None:
        await self.page.context.unroute("**/*", self._route)
        if self._guard is not None:
            self.page.context.remove_listener("page", self._on_tab)
            with contextlib.suppress(*_driver.ERRORS):
                await self._guard.send("Fetch.disable")
                await self._guard.detach()
            self._guard = None
        for held in self._held.values():
            if not held.decided.done():
                held.decided.set_result(Disposition.DENY)

    async def _route(self, route, request) -> None:
        url = request.url
        try:
            origin = _origin(url)
        except AdapterError:
            await route.continue_()
            return
        method = request.method.upper()
        if self._allows is not None and request.is_navigation_request():
            frame = self._frame_of(request)
            why = ("new tab" if frame is None or frame.page is not self.page else
                   "external link" if frame == self.page.main_frame and not self._allows(origin) else None)
            if why:
                self.blocked.append({"method": method, "origin": origin, "path_template": _path_template(url), "why": why})
                await route.fulfill(status=204, body="")
                return
        if self._allows is not None and not self._allows(origin):
            if method in SAFE_METHODS:
                await route.continue_()
                return
            self.blocked.append({"method": method, "origin": origin, "path_template": _path_template(url),
                                 "why": "write to another origin"})
            await route.abort("blockedbyclient")
            return
        rid = RequestId(f"local:{self._next}")
        self._next += 1
        observed = ObservedRequest(id=rid, method=method, origin=origin, url_template=_path_template(url),
                                   url_digest=_digest(url), status=None, body_keys=_body_keys(request))
        if method in SAFE_METHODS:
            self._log.append(observed)
            await route.continue_()
            return
        held = self._held[rid] = _Held(request, asyncio.get_running_loop().create_future())
        try:
            disposition = await asyncio.wait_for(asyncio.shield(held.decided), self.hold_seconds)
        except TimeoutError:
            disposition = Disposition.DENY
        finally:
            self._held.pop(rid, None)
        if disposition is Disposition.ALLOW:
            self._log.append(observed)
            await route.continue_()
        else:
            await route.abort("blockedbyclient")

    @staticmethod
    def _frame_of(request):
        try:
            return request.frame
        except _driver.ERRORS:
            return None

    def _outside(self, url: str) -> bool:
        try:
            return not self._allows(_origin(url))
        except AdapterError:
            return True

    def _on_tab(self, page) -> None:
        task = asyncio.ensure_future(self._close_tab(page))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _close_tab(self, page) -> None:
        with contextlib.suppress(*_driver.ERRORS):
            if await page.opener() is self.page:
                await page.close()

    def _on_document(self, event: dict) -> None:
        task = asyncio.ensure_future(self._check_document(event))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _check_document(self, event: dict) -> None:
        headers = {h["name"].lower(): h["value"] for h in event.get("responseHeaders") or []}
        status = event.get("responseStatusCode") or 0
        try:
            target = urllib.parse.urljoin(event["request"]["url"], headers.get("location", ""))
        except ValueError:
            target = "invalid:"
        leaving = (event.get("frameId") == self._main_frame and 300 <= status < 400 and "location" in headers
                   and self._outside(target))
        with contextlib.suppress(*_driver.ERRORS):
            if not leaving:
                await self._guard.send("Fetch.continueRequest", {"requestId": event["requestId"]})
                return
            self.blocked.append({"method": event["request"]["method"], "origin": _safe_origin(target),
                                 "path_template": _path_template(target), "why": "redirect off the app"})
            await self._guard.send("Fetch.fulfillRequest", {
                "requestId": event["requestId"], "responseCode": 204,
                "responseHeaders": [{"name": "content-length", "value": "0"}], "body": ""})

    async def _send(self, method: str, params: Mapping | None = None) -> dict:
        if method.split(".", 1)[0] not in ("DOM", "DOMSnapshot", "Accessibility"):
            raise AdapterError(f"forbidden page CDP command: {method}")
        if self._cdp is None or self._cdp_for is not self.page:
            self._cdp = await self.page.context.new_cdp_session(self.page)
            self._cdp_for = self.page
        return await self._cdp.send(method, dict(params or {}))

    def _on_page(self) -> bool:
        return self.page.url.startswith(("http://", "https://"))

    async def _elements(self) -> list[dict]:
        tree = await self._send("Accessibility.getFullAXTree")
        elements = []
        for node in tree.get("nodes") or []:
            role = (node.get("role") or {}).get("value")
            backend = node.get("backendDOMNodeId")
            if node.get("ignored") or role not in _INTERACTIVE_ROLES or backend is None:
                continue
            props = {item.get("name"): (item.get("value") or {}).get("value") for item in node.get("properties") or []}
            described = (await self._send("DOM.describeNode", {"backendNodeId": backend})).get("node") or {}
            flat = described.get("attributes") or []
            attributes = dict(zip(flat[::2], flat[1::2], strict=False))
            elements.append({
                "ref": f"n{backend}",
                "role": role,
                "name": str((node.get("name") or {}).get("value") or "")[:160],
                "tag": str(described.get("nodeName") or "").lower(),
                "input_type": attributes.get("type"),
                "field": attributes.get("name") or attributes.get("id"),
                "disabled": bool(props.get("disabled")),
                "constraints": {k: attributes[k] for k in _CONSTRAINT_ATTRIBUTES if k in attributes},
            })
            if len(elements) >= MAX_ELEMENTS:
                break
        return elements + (await self._clickables({int(e["ref"][1:]) for e in elements}))[:MAX_ELEMENTS - len(elements)]

    async def _clickables(self, controls: set[int]) -> list[dict]:
        """Controls the accessibility tree does not call controls: elements with their own click listeners, and
        the outermost element of a pointer-cursor region, where frameworks delegate handlers to the root. An
        element that wraps a real control, or sits inside one, is not counted."""
        snap = await self._send("DOMSnapshot.captureSnapshot", {"computedStyles": ["cursor", "visibility"]})
        strings, doc = snap["strings"], snap["documents"][0]
        nodes, layout = doc["nodes"], doc["layout"]
        parents, backends = nodes["parentIndex"], nodes["backendNodeId"]
        listening = set((nodes.get("isClickable") or {}).get("index") or ())
        pointer, shown = {}, set()
        for i, n in enumerate(layout["nodeIndex"]):
            if n in pointer:
                continue
            cursor, visibility = ([strings[k] if k >= 0 else "" for k in layout["styles"][i]] + ["", ""])[:2]
            pointer[n] = cursor == "pointer"
            _, _, width, height = layout["bounds"][i]
            if width > 0 and height > 0 and visibility != "hidden":
                shown.add(n)
        children: dict[int, list[int]] = {}
        for n, parent in enumerate(parents):
            children.setdefault(parent, []).append(n)
        wraps, inside = set(), set()
        for n, backend in enumerate(backends):
            if backend in controls:
                inside.add(n)
                parent = parents[n]
                while parent >= 0 and parent not in wraps:
                    wraps.add(parent)
                    parent = parents[parent]

        def text(n: int) -> str:
            out, stack = [], [n]
            while stack and sum(map(len, out)) < 160:
                node = stack.pop()
                if nodes["nodeType"][node] == 3 and nodes["nodeValue"][node] >= 0:
                    out.append(strings[nodes["nodeValue"][node]])
                stack.extend(reversed(children.get(node, ())))
            return " ".join(" ".join(out).split())[:160]

        found, chosen = [], set()
        for n in sorted(shown):
            tag = strings[nodes["nodeName"][n]].lower()
            if nodes["nodeType"][n] != 1 or tag in _NOT_CONTROLS or tag.startswith(":") or n in wraps:
                continue
            if not (n in listening or (pointer[n] and not pointer.get(parents[n], False))):
                continue
            ancestor = parents[n]
            while ancestor >= 0 and ancestor not in inside and ancestor not in chosen:
                ancestor = parents[ancestor]
            if ancestor >= 0:
                continue
            flat = [strings[k] for k in (nodes["attributes"][n] or ())]
            attributes = dict(zip(flat[::2], flat[1::2], strict=False))
            name = attributes.get("aria-label") or attributes.get("title") or text(n)
            chosen.add(n)
            found.append({
                "ref": f"n{backends[n]}", "role": "clickable", "name": name, "tag": tag, "input_type": None,
                "field": attributes.get("id"), "disabled": False, "constraints": {},
                "listeners": ("click",) if n in listening else None,
            })
            if len(found) >= MAX_CLICKABLES:
                break
        return found

    async def _text(self) -> str:
        root = (await self._send("DOM.getDocument", {"depth": 0}))["root"]["backendNodeId"]
        parser = _VisibleTextParser()
        parser.feed((await self._send("DOM.getOuterHTML", {"backendNodeId": root}))["outerHTML"])
        return parser.rendered()[0]

    async def _settle(self) -> None:
        with contextlib.suppress(*_driver.TIMEOUTS):
            await self.page.wait_for_load_state("domcontentloaded", timeout=5000)

    async def observe_surface(self) -> SurfaceSnapshot:
        for _ in range(3):
            await self._settle()
            if self.page.url.startswith("chrome-error://") and self._return:
                await self._goto(self._checkpoints[self._return])
            if not self._on_page():
                return SurfaceSnapshot(origin="about:blank", url_template="", url_digest="", elements=())
            url = self.page.url
            try:
                found = await self._elements()
                text = await self._text() if self.canaries else ""
            except FAILURES:
                continue
            if self.page.url == url:
                break
        else:
            raise AdapterError("the page kept navigating during observation")
        elements = tuple(
            Element(ref=ElementRef(e["ref"]), role=e["role"], name_template=name_template(e["name"]),
                    css_path=f"{e['tag']}[{e['field'] or ''}]", disabled=e["disabled"],
                    input_type=e["input_type"], constraints=dict(e["constraints"]), listeners=e.get("listeners"))
            for e in found)
        seen = tuple(h for h, value in self.canaries.items() if value in text)
        return SurfaceSnapshot(origin=_origin(url), url_template=_path_template(url), url_digest=_digest(url),
                               elements=elements, canaries_seen=seen)

    @staticmethod
    def _backend(ref: str) -> int:
        if not isinstance(ref, str) or not ref.startswith("n") or not ref[1:].isdigit():
            raise AdapterError("invalid element ref")
        return int(ref[1:])

    async def _click(self, ref: str) -> None:
        backend = self._backend(ref)
        await self._send("DOM.scrollIntoViewIfNeeded", {"backendNodeId": backend})
        quads = (await self._send("DOM.getContentQuads", {"backendNodeId": backend})).get("quads") or []
        if not quads:
            raise AdapterError("element has no clickable box")
        await self.page.mouse.click(sum(quads[0][0::2]) / 4, sum(quads[0][1::2]) / 4)
        await asyncio.sleep(self.settle_ms / 1000)

    async def _fill(self, ref: str, value: str) -> None:
        backend = self._backend(ref)
        await self._send("DOM.focus", {"backendNodeId": backend})
        node = (await self._send("DOM.describeNode", {"backendNodeId": backend})).get("node") or {}
        if node.get("nodeName") == "SELECT":
            await self.page.keyboard.press("ArrowDown")
            await asyncio.sleep(self.settle_ms / 1000)
            return
        await self.page.keyboard.press("ControlOrMeta+A")
        await self.page.keyboard.press("Backspace")
        if value:
            await self.page.keyboard.insert_text(value)

    def _remember(self) -> str:
        url = self.page.url
        token = hashlib.sha256(url.encode()).hexdigest()[:32]
        self._checkpoints[token] = url
        if len(self._checkpoints) > MAX_CHECKPOINTS:
            self._checkpoints.pop(next(iter(self._checkpoints)))
        return token

    async def _goto(self, url: str) -> None:
        if self._allows is not None and not self._allows(_origin(url)):
            raise AdapterError("checkpoint origin is no longer allowed")
        try:
            await self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except _driver.TIMEOUTS:
            if self.page.url != url:
                raise AdapterError("the page did not come back within 60s") from None

    async def perform(self, action: ExplorerAction) -> ActionOutcome:
        before = self.page.url
        if self._on_page():
            self._return = self._remember()
        try:
            if isinstance(action, Click):
                await self._click(action.element)
            elif isinstance(action, Fill):
                await self._fill(action.element, await self.resolver.resolve(action.value))
            else:
                return ActionOutcome(action=action, ok=False, navigated=False, error="navigate is not supported")
        except FAILURES as exc:
            return ActionOutcome(action=action, ok=False, navigated=False, error=type(exc).__name__)
        if isinstance(action, Click):
            for _ in range(self.hold_wait_ms // 100):
                if self._held:
                    break
                await asyncio.sleep(0.1)
        fresh, self._seen = tuple(self._log[self._seen:]), len(self._log)
        return ActionOutcome(action=action, ok=True, navigated=self.page.url != before, requests=fresh,
                             held=tuple(self._held))

    async def pending_requests(self) -> tuple[HeldRequest, ...]:
        out = []
        for rid, held in self._held.items():
            if held.decided.done():
                continue
            url = held.request.url
            out.append(HeldRequest(id=rid, method=held.request.method.upper(), origin=_origin(url),
                                   url_template=_path_template(url), url_digest=_digest(url),
                                   body_keys=_body_keys(held.request)))
        return tuple(out)

    async def resolve_request(self, request_id: RequestId, disposition: Disposition, *,
                              proposed_class: RequestClass = RequestClass.UNKNOWN) -> RequestOutcome:
        held = self._held.get(request_id)
        if held is None or held.decided.done():
            return RequestOutcome(id=request_id, asked=disposition, applied=Disposition.DENY,
                                  reason="no longer held")
        applied = Disposition.DENY if self.writes == "none" else disposition
        held.decided.set_result(applied)
        self.resolved.append((request_id, applied, proposed_class))
        if applied is Disposition.ALLOW:
            await asyncio.sleep(self.settle_ms / 1000)
        return RequestOutcome(id=request_id, asked=disposition, applied=applied,
                              reason="writes=none" if applied is not disposition else "")

    async def checkpoint(self) -> Checkpoint:
        if not self._on_page():
            raise AdapterError("nothing to checkpoint")
        token = self._remember()
        snapshot = await self.observe_surface()
        return Checkpoint(token=token, state=StateKey(state_key(snapshot, self.role)))

    async def restore(self, checkpoint: Checkpoint) -> SurfaceSnapshot:
        url = self._checkpoints.get(checkpoint.token)
        if url is None:
            raise AdapterError("unknown checkpoint")
        await self._goto(url)
        return await self.observe_surface()
