"""Shows a session's tab to a person as it changes, and passes their mouse and keyboard on.

The pictures come over a connection of their own, so they go on while the agent waits: for a page load someone has to
decide about, for a dialog, for its model. Chrome sends a picture only when the page changed and only after the last one
was taken, so a slow viewer gets fewer pictures and never old ones.

A headless browser gets a screen and a window as large and as fine as the viewer asks for. That is a real screen for the
page, so the stream itself is sharp. Emulating a finer screen instead would show the page blurred, and a sharp still of
such a page makes Chrome halve the coordinates of every click that comes meanwhile, the agent's too.
"""

import asyncio
import base64
import contextlib
import json
import logging
import sys
import time

from .wire import Wire

_log = logging.getLogger(__name__)

_AHEAD = 3        # pictures Chrome sends before it waits; what the page does then goes unseen
_MISSED = 0.1     # s without a picture after such a wait, before a new one is asked for
_LOOK = 0.1       # s between looks at which tab the session drives
_ASK = 0.7        # s between questions about a title; Chrome does not report those by itself
_POINTER = 0.03   # s that send() waits for the look of the pointer, before it gives the last one it knew
_RESIZED = 0.5    # s a window gets to take a new size
_PATIENCE = 0.3   # s for a question to the page
_MODIFIERS = {"alt": 1, "ctrl": 2, "meta": 4, "shift": 8}
_BUTTONS = {"none": 0, "left": 1, "right": 2, "middle": 4, "back": 8, "forward": 16}
_MOUSE = {"move": "mouseMoved", "down": "mousePressed", "up": "mouseReleased", "wheel": "mouseWheel"}
_CURSORS = frozenset("""alias all-scroll cell col-resize context-menu copy crosshair default e-resize ew-resize grab
    grabbing help move n-resize ne-resize nesw-resize no-drop none not-allowed ns-resize nw-resize nwse-resize pointer
    progress row-resize s-resize se-resize sw-resize text vertical-text w-resize wait zoom-in zoom-out""".split())
_KEYS = {"Backspace": 8, "Tab": 9, "Enter": 13, "Shift": 16, "Control": 17, "Alt": 18, "Pause": 19, "CapsLock": 20,
         "Escape": 27, " ": 32, "PageUp": 33, "PageDown": 34, "End": 35, "Home": 36, "ArrowLeft": 37, "ArrowUp": 38,
         "ArrowRight": 39, "ArrowDown": 40, "Insert": 45, "Delete": 46, "Meta": 91, "ContextMenu": 93,
         **{f"F{n}": 111 + n for n in range(1, 25)}}
_PLACES = {"Semicolon": 186, "Equal": 187, "Comma": 188, "Minus": 189, "Period": 190, "Slash": 191, "Backquote": 192,
           "BracketLeft": 219, "Backslash": 220, "BracketRight": 221, "Quote": 222}
_MAC_EDITS = {"a": "selectAll", "c": "copy", "v": "paste", "x": "cut", "z": "undo"}  # a Mac's menus do these, not Chrome

_AT_JS = """(x, y) => {
    let e = document.elementFromPoint(x, y);
    for (let inner; e; e = inner) {
        if (e.shadowRoot) inner = e.shadowRoot.elementFromPoint(x, y);
        else if (e.tagName === 'IFRAME' && e.contentDocument) {
            const r = e.getBoundingClientRect(); x -= r.left + e.clientLeft; y -= r.top + e.clientTop;
            inner = e.contentDocument.elementFromPoint(x, y);
        } else break;
        if (!inner || inner === e) break;
    }
    return e;
}"""
_CURSOR_JS = f"""(x, y) => {{
    const e = ({_AT_JS})(x, y);
    if (!e) return 'default';
    const cursor = getComputedStyle(e).cursor.split(',').pop().trim();
    return cursor !== 'auto' ? cursor : e.closest('a[href]') ? 'pointer'
        : e.closest('input:not([type=button], [type=submit], [type=reset], [type=checkbox], [type=radio], [type=range], [type=color], [type=file]), textarea')
            || e.isContentEditable ? 'text' : 'default';
}}"""
# A closed list opens as a window of the system, which is in no picture. The viewer shows it instead.
_MENU_JS = f"""(x, y) => {{
    let e = ({_AT_JS})(x, y);
    e = e && (e.closest('select') || (e.closest('label') || {{}}).control);
    if (!e || e.tagName !== 'SELECT' || e.disabled || e.multiple || e.size > 1 || getComputedStyle(e).appearance === 'base-select')
        return null;
    let r = e.getBoundingClientRect(), left = r.left, top = r.top;
    for (let w = e.ownerDocument.defaultView; w !== window && w.frameElement; w = w.parent) {{
        const f = w.frameElement.getBoundingClientRect();
        left += f.left + w.frameElement.clientLeft; top += f.top + w.frameElement.clientTop;
    }}
    e.focus();
    window.hutchMenu = e;
    return {{x: left, y: top, width: r.width, height: r.height, selected: e.selectedIndex, options: [...e.options].slice(0, 2000).map(o => ({{
        text: o.label.slice(0, 200), disabled: o.disabled || (o.parentElement.tagName === 'OPTGROUP' && o.parentElement.disabled),
        group: o.parentElement.tagName === 'OPTGROUP' ? o.parentElement.label.slice(0, 200) : null}}))}};
}}"""
_CHOOSE_JS = """(index) => {
    const e = window.hutchMenu, o = e && e.isConnected && e.options[index];
    if (!o || o.disabled) return false;
    if (e.selectedIndex !== index) {
        e.selectedIndex = index;
        for (const type of ['input', 'change']) e.dispatchEvent(new Event(type, {bubbles: true, composed: type === 'input'}));
    }
    return true;
}"""


class View:
    """What ``Session.watch`` returns. ``width``, ``height`` and ``scale`` are what the page has now."""

    def __init__(self, session, on_frame, on_page=None, *, width=None, height=None, scale=1, quality=70, fps=30, bars=True):
        self._s, self._on_frame, self._on_page = session, on_frame, on_page
        self._asked, self._bars = self._checked(width, height, scale), bool(bars)
        self.quality, self.fps = max(1, min(100, int(quality))), max(1, min(60, fps))
        self.width = self.height = None
        self.scale = 1
        self.info = {}          # what on_page was last told
        self._wire = Wire(session._ws, self._event, self._ended)
        self._page = None       # the driver's page that is shown
        self._target = self._on = None   # its id at Chrome, and the DevTools session on it
        self._casting = False
        self._hidden = False    # the shown tab is without scrollbars
        self._narrowed = False  # and Chrome was told to lay it out at another size than its window's
        self._least = 0         # a width below this is one the window does not get to
        self._paused = False
        self._stopped = False
        self._waiting = []      # pictures Chrome sent that nobody has looked at: (data, metadata, its number)
        self._run = 0           # counts the starts and stops of the stream, whose pictures are numbered anew each time
        self._sent = 0          # pictures Chrome has no answer for
        self._missed = False    # it sent so many that it left some out
        self._news, self._told = asyncio.Event(), asyncio.Event()
        self._world = None      # an isolated world of the shown page, for questions about the pointer
        self._pointer = "default"
        self._looking = None
        self._no_up = False     # the press was answered with a menu, so the page gets no release either
        self._shot = None       # the newest picture Chrome sent: (data, metadata)
        self._last = None       # what the viewer got last: that picture's data with the tab, address and title beside it
        self._turn = asyncio.Lock()
        self._work = set()

    @staticmethod
    def _checked(width, height, scale):
        if (width is None) != (height is None):
            raise ValueError("width and height go together")
        if width is not None and not (50 <= width <= 8000 and 50 <= height <= 8000):
            raise ValueError("width and height are 50 to 8000")
        if not 1 <= scale <= 4:
            raise ValueError("scale is 1 to 4")
        return (None if width is None else round(width)), (None if height is None else round(height)), scale

    @property
    def alive(self):
        return self._wire.alive

    async def start(self):
        await self._wire.open()
        try:
            await self._wire.send("Target.setDiscoverTargets", {"discover": True, "filter": [{"type": "page"}]})
            await self._follow()
        except BaseException:
            await self.stop()
            raise
        self._work |= {asyncio.ensure_future(self._quietly(work)) for work in (self._keep_up, self._deliver, self._tell)}
        return self

    async def stop(self):
        """Ends it. The page keeps the size it has, so that nothing moves under the agent."""
        self._stopped = True
        for task in list(self._work):
            if task is not asyncio.current_task():
                task.cancel()
        self._s._views.discard(self)
        await self._wire.close()

    async def pause(self):
        """Nothing is captured until resume()."""
        async with self._turn:
            self._paused = True
            await self._cast(False)

    async def resume(self):
        """Goes on, with a picture of the page as it is now."""
        async with self._turn:
            self._paused = False
            await self._cast(True)

    async def resize(self, width, height, scale=1, bars=None):
        """Gives the page another size, in CSS pixels, with ``scale`` real pixels for each, and with ``bars`` its
        scrollbars or none, as on a phone. A browser with a window on a screen keeps what its person gave it."""
        async with self._turn:
            self._asked = self._checked(width, height, scale)
            if bars is not None:
                self._bars = bool(bars)
            casting = self._casting  # a page that rests often sends no picture of its new size, so the stream starts anew
            await self._cast(False)
            try:
                await self._fit()
            finally:
                await self._cast(casting)

    async def _quietly(self, work):
        try:
            await work()
        except ConnectionError:  # the browser is gone
            pass
        except Exception:
            if not self._stopped:
                _log.exception("session '%s': the live view stopped", self._s.name)
                await self.stop()

    def _ended(self):
        """The browser is gone."""
        self._stopped = True
        for task in list(self._work):
            task.cancel()
        self._s._views.discard(self)

    # --- which tab, and how large ---

    async def _keep_up(self):
        asked = time.monotonic()
        while True:
            await asyncio.sleep(_LOOK)
            if self._s._shown_page() is not self._page or self._on is None:
                async with self._turn:
                    await self._follow()
            if time.monotonic() - asked > _ASK:
                asked = time.monotonic()
                await self._ask()

    async def _follow(self):
        """Turns to the tab the session drives now."""
        page = self._s._shown_page()
        target = self._s._target_ids.get(page) if page else None
        if page is not None and target is None:
            return  # just opened, Chrome's id of it is on its way
        if target != self._target or self._on is None:
            old, self._on, self._casting, self._world = self._on, None, False, None
            self._waiting.clear()
            if old:
                with contextlib.suppress(Exception):
                    await self._wire.send("Target.detachFromTarget", {"sessionId": old})
            if target is not None:
                try:
                    self._on = (await self._wire.send(
                        "Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
                    self._hidden = self._narrowed = False  # Chrome forgets both with the session they were set on
                    await self._wire.post("Page.enable", session=self._on)
                    await self._fit()
                    await self._cast(not self._paused)
                except RuntimeError:
                    self._on = None  # closed in the meantime
        self._page, self._target = page, target
        self._shot = self._last = None
        await self._ask()

    async def _fit(self):
        width, height, scale = self._asked
        if self._on is None or not self._s.headless:
            return
        if width is not None:
            await self._size(width, height, scale)
        if self._hidden == self._bars:
            with contextlib.suppress(RuntimeError):
                await self._show_bars(width, height)

    async def _show_bars(self, width, height):
        send = self._wire.send
        await send("Emulation.setScrollbarsHidden", {"hidden": not self._bars}, self._on)
        self._hidden = not self._bars
        # a page that is there already keeps its bars until it is laid out anew, which another width makes it do
        wide = (await send("Page.getLayoutMetrics", session=self._on))["cssLayoutViewport"]["clientWidth"]
        await self._lay_out(max(1, wide - 1), 0)
        if self._narrowed:
            await self._lay_out(width, height)
        else:
            await send("Emulation.clearDeviceMetricsOverride", session=self._on)

    async def _lay_out(self, width, height):
        """Lays the page out at a size that need not be its window's. The scale stays the screen's."""
        await self._wire.send("Emulation.setDeviceMetricsOverride",
                              {"width": width, "height": height, "deviceScaleFactor": 0, "mobile": False}, self._on)

    async def _size(self, width, height, scale):
        """Gives the window that size, or the page alone where the window can't have it."""
        send = self._wire.send
        if self._narrowed:
            await send("Emulation.clearDeviceMetricsOverride", session=self._on)
            self._narrowed = False
        try:
            screen = next(s for s in (await send("Emulation.getScreenInfos", session=self._on))["screenInfos"] if s["isPrimary"])
            wide, high = max(screen["width"], width), max(screen["height"], height)
            if (wide, high, scale) != (screen["width"], screen["height"], screen["devicePixelRatio"]):
                await send("Emulation.updateScreen", {"screenId": screen["id"], "width": round(wide * scale),
                                                      "height": round(high * scale), "devicePixelRatio": scale}, self._on)
            window = (await send("Browser.getWindowForTarget", session=self._on))["windowId"]
            await send("Browser.setContentsSize", {"windowId": window, "width": width, "height": height})
        except (RuntimeError, StopIteration):  # a Chrome that has no such screens
            await self._lay_out(width, height)
            self._narrowed = True
            return
        got, deadline = None, time.monotonic() + _RESIZED
        while width >= self._least and time.monotonic() < deadline:
            got = await self._in_page("() => innerWidth")
            if got == width:
                return
            await asyncio.sleep(0.02)
        if got is not None and got > width:  # on Windows and macOS a window has a least width, above a phone's
            self._least = got
        if width < self._least:
            await self._lay_out(width, height)
            self._narrowed = True

    async def _cast(self, on):
        if self._on is None or on == self._casting:
            return
        self._casting, self._sent, self._missed, self._run = on, 0, False, self._run + 1
        self._waiting.clear()
        with contextlib.suppress(RuntimeError):  # it closed
            if on:
                await self._wire.send("Page.startScreencast", {"format": "jpeg", "quality": self.quality}, self._on)
            else:
                await self._wire.send("Page.stopScreencast", session=self._on)

    # --- what Chrome says ---

    def _event(self, method, params, session):
        if method == "Page.screencastFrame":
            if session == self._on and self._casting:
                self._waiting.append((params["data"], params["metadata"], params["sessionId"]))
                self._sent += 1
                self._missed = self._sent >= _AHEAD
                self._news.set()
        elif method == "Target.targetInfoChanged":
            if params["targetInfo"]["targetId"] == self._target:
                self._note(url=params["targetInfo"]["url"], title=params["targetInfo"]["title"])
        elif method in ("Page.frameStartedLoading", "Page.frameStoppedLoading"):
            if session == self._on and params["frameId"] == self._target:
                self._note(loading=method.endswith("StartedLoading"))
        elif method in ("Page.frameNavigated", "Page.navigatedWithinDocument"):
            if session == self._on:
                if method == "Page.frameNavigated" and not params["frame"].get("parentId"):
                    self._world = None
                    self._note(menu=None)
                self._soon(self._ask())
        elif method == "Page.domContentEventFired" and session == self._on:
            self._soon(self._ask())
        elif method == "Target.detachedFromTarget" and params["sessionId"] == self._on:
            self._on = None

    def _soon(self, work):
        async def quiet():
            with contextlib.suppress(Exception):
                await work
        task = asyncio.ensure_future(quiet())
        self._work.add(task)
        task.add_done_callback(self._work.discard)

    def _note(self, **news):
        now = {**self.info, **news}
        if now != self.info:
            named = self._named()
            self.info = now
            self._told.set()
            if self._named() != named:  # the picture the viewer has says where the page was
                self._news.set()

    def _named(self):
        return tuple(self.info.get(key) for key in ("tab", "url", "title"))

    async def _ask(self):
        target = self._target
        if target is None:
            self._note(url="", title="", tab=None, loading=False, back=False, forward=False)
            return
        with contextlib.suppress(RuntimeError, asyncio.TimeoutError):
            info = (await self._wire.send("Target.getTargetInfo", {"targetId": target}))["targetInfo"]
            past = await self._wire.send("Page.getNavigationHistory", session=self._on) if self._on else None
            if target == self._target:
                news = {"back": past["currentIndex"] > 0, "forward": past["currentIndex"] + 1 < len(past["entries"])} if past else {}
                self._note(url=info["url"], title=info["title"], tab=self._s._tab(self._page) if self._page else None,
                           loading=self.info.get("loading", False), **news)

    # --- what the viewer gets ---

    async def _tell(self):
        while True:
            await self._told.wait()
            self._told.clear()
            if self._on_page:
                await self._call(self._on_page, dict(self.info))

    async def _call(self, callback, value):
        try:
            await callback(value)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("session '%s': the viewer failed", self._s.name)

    async def _deliver(self):
        last = 0.0
        while True:
            try:
                await asyncio.wait_for(self._news.wait(), _MISSED if self._missed else None)
            except asyncio.TimeoutError:  # the page rests, and how it looks now was never sent
                async with self._turn:
                    if self._casting:
                        await self._cast(False)
                        await self._cast(True)
                continue
            await asyncio.sleep(last + 1 / self.fps - time.monotonic())  # Chrome waits as well, once it has sent a few
            self._news.clear()
            taken, on, run = list(self._waiting), self._on, self._run
            self._waiting.clear()
            if taken:
                self._shot = taken[-1][:2]
            if self._shot and (self._shot[0], *self._named()) != self._last:
                last = time.monotonic()
                data, meta = self._shot
                self._last, jpeg = (data, *self._named()), base64.b64decode(data)
                wide = _width(jpeg)
                self.width, self.height = round(meta["deviceWidth"]), round(meta["deviceHeight"])
                self.scale = round(wide / self.width, 3) if wide and self.width else 1
                await self._call(self._on_frame, {
                    "jpeg": jpeg, "width": self.width, "height": self.height, "scale": self.scale,
                    "scroll_x": meta["scrollOffsetX"], "scroll_y": meta["scrollOffsetY"], "tab": self.info.get("tab"),
                    "url": self.info.get("url", ""), "title": self.info.get("title", "")})
            if run == self._run:
                for _, _, number in taken:
                    self._sent -= 1
                    await self._wire.post("Page.screencastFrameAck", {"sessionId": number}, on)

    # --- the person's hands ---

    async def send(self, event):
        """Passes on what the person did, without waiting for what the page makes of it. Returns the pointer's look, such
        as "pointer" or "text", after a mouse event, None after others.

        ``x`` and ``y`` are CSS pixels of the page, as ``width`` and ``height`` of a picture are. ``modifiers`` is a list
        of alt, ctrl, meta and shift.

        {type: "move" | "down" | "up", x, y, button, buttons, clicks, modifiers}; ``button`` is left, right or middle,
            ``buttons`` those that are held, ``clicks`` is 2 for the second click of a double click
        {type: "wheel", x, y, dx, dy, modifiers}
        {type: "keydown" | "keyup", key, code, location, repeat, modifiers}, as a browser's own events have them
        {type: "text", text}: what was pasted or composed; {type: "compose", text}: a word still being composed
        {type: "choose", index}: an option of the list that on_page showed as ``menu``; None closes it
        {type: "back" | "forward" | "reload"}, {type: "open", url}"""
        kind = event["type"]
        if self._on is None:
            raise RuntimeError("there is no page to pass that on to")
        on, post = self._on, self._wire.post
        modifiers = sum(_MODIFIERS[name] for name in event.get("modifiers") or ())
        if kind in _MOUSE:
            return await self._mouse(on, kind, event, modifiers)
        if kind in ("keydown", "keyup"):
            await post("Input.dispatchKeyEvent", _key(kind, event, modifiers), on)
        elif kind == "text":
            await post("Input.insertText", {"text": event["text"]}, on)
        elif kind == "compose":
            at = len(event["text"].encode("utf-16-le")) // 2
            await post("Input.imeSetComposition", {"text": event["text"], "selectionStart": at, "selectionEnd": at}, on)
        elif kind == "choose":
            if event.get("index") is not None:
                await self._in_page(_CHOOSE_JS, int(event["index"]), gesture=True)
            self._note(menu=None)
        elif kind == "reload":
            await post("Page.reload", session=on)
        elif kind in ("back", "forward"):
            past = await self._wire.send("Page.getNavigationHistory", session=on)
            at = past["currentIndex"] + (1 if kind == "forward" else -1)
            if 0 <= at < len(past["entries"]):
                await post("Page.navigateToHistoryEntry", {"entryId": past["entries"][at]["id"]}, on)
        elif kind == "open":
            url = event["url"]
            if not url.lower().startswith(("http://", "https://", "about:blank")):
                raise ValueError("an address starts with http:// or https://")
            await post("Page.navigate", {"url": url}, on)  # answers only once the load was decided about
        else:
            raise ValueError(f"unknown event {kind!r}")

    async def _mouse(self, on, kind, event, modifiers):
        x, y, button = event["x"], event["y"], event.get("button") or "none"
        held = event.get("buttons")
        held = (0 if kind == "up" else _BUTTONS[button]) if held is None else sum(_BUTTONS[b] for b in held)
        if self.info.get("menu") and kind in ("down", "wheel"):
            self._note(menu=None)
        if kind == "up" and self._no_up:
            self._no_up = False
            return self._pointer
        if kind == "down" and button == "left" and self._on_page and not modifiers:
            menu = await self._in_page(_MENU_JS, x, y)
            if isinstance(menu, dict):
                self._no_up = True
                self._note(menu=menu)
                return self._pointer
        params = {"type": _MOUSE[kind], "x": x, "y": y, "modifiers": modifiers, "button": button, "buttons": held,
                  "pointerType": "mouse"}
        if kind == "wheel":
            params.update(deltaX=event.get("dx", 0), deltaY=event.get("dy", 0))
        elif kind != "move":
            params["clickCount"] = event.get("clicks", 1)
        await self._wire.post("Input.dispatchMouseEvent", params, on)
        if self._looking is None or self._looking.done():
            self._looking = asyncio.ensure_future(self._look(x, y))
        await asyncio.wait({self._looking}, timeout=_POINTER)
        return self._pointer

    async def _look(self, x, y):
        look = await self._in_page(_CURSOR_JS, x, y)
        if isinstance(look, str):
            self._pointer = look if look in _CURSORS else "default"

    async def _in_page(self, js, *args, gesture=False):
        """Runs our own function in a world the page has no part in. None when the page does not answer at once: a load
        that waits for a decision, a dialog and a busy script all keep it from that."""
        with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError):
            return await asyncio.wait_for(self._ask_page(f"({js})({', '.join(map(json.dumps, args))})", gesture), _PATIENCE)
        return None

    async def _ask_page(self, script, gesture):
        if self._world is None:
            self._world = (await self._wire.send("Page.createIsolatedWorld", {
                "frameId": self._target, "worldName": "hutch-view"}, self._on))["executionContextId"]
        try:
            return (await self._wire.send("Runtime.evaluate", {"expression": script, "contextId": self._world,
                                                               "returnByValue": True, "userGesture": gesture}, self._on))["result"].get("value")
        except RuntimeError:  # another page is there now
            self._world = None
            raise


def _width(jpeg):
    """The width in a JPEG's header."""
    at = 2
    while at + 9 < len(jpeg) and jpeg[at] == 0xFF:
        if 0xC0 <= jpeg[at + 1] <= 0xC2:
            return int.from_bytes(jpeg[at + 7:at + 9], "big")
        at += 2 + int.from_bytes(jpeg[at + 2:at + 4], "big")
    return None


def _key(kind, event, modifiers):
    key, code = event["key"], event.get("code") or ""
    number = _KEYS.get(key) or _PLACES.get(code)
    if not number and code[:3] == "Key" or code[:5] == "Digit":
        number = ord(code[-1])
    elif not number and code[:6] == "Numpad" and code[6:].isdigit():
        number = 96 + int(code[6:])
    elif not number and len(key) == 1:
        number = ord(key.upper()) if key.upper().isascii() and key.isalnum() else 0
    params = {"type": "keyUp" if kind == "keyup" else "rawKeyDown", "key": key, "code": code, "modifiers": modifiers,
              "windowsVirtualKeyCode": number or 0, "location": min(int(event.get("location") or 0), 2),
              "isKeypad": event.get("location") == 3, "autoRepeat": bool(event.get("repeat"))}
    if kind == "keyup":
        return params
    ctrl, alt, meta = (modifiers & _MODIFIERS[name] for name in ("ctrl", "alt", "meta"))
    text = "\r" if key == "Enter" else key if len(key) == 1 else ""
    if text and not meta and (not ctrl or alt):
        params.update(type="keyDown", text=text, unmodifiedText=text)
        if ctrl:  # with alt it is AltGr, which writes characters such as @
            params["modifiers"] &= ~(ctrl | alt)
    elif sys.platform == "darwin" and meta and key.lower() in _MAC_EDITS:
        params["commands"] = ["redo" if key.lower() == "z" and modifiers & _MODIFIERS["shift"] else _MAC_EDITS[key.lower()]]
    return params
