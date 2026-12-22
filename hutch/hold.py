"""Holds every page load of a browser, and everything its pages send, until a caller has decided about it.

Chrome asks one DevTools connection about each document it is about to request, in any tab, before the request leaves:
links, forms, redirects one hop at a time, new tabs, downloads, and what a person types into the address bar. The
connection is its own, so nothing else Hutch does can delay an answer or end it by mistake. If it breaks, Chrome lets
the waiting loads go, so whoever started the hold is told at once and has to end the browser.

What Chrome does not ask about: going back to a page it kept in memory, about:blank, and data: or blob: pages, since
none of them makes a request. A service worker could answer for the network, so it is left out of page loads. Pages a
site has Chrome fetch ahead (speculation rules) leave without a question and are then shown without one, from any site
to any site, and DevTools has no way to stop them; so Chrome's own setting for that, "Preload pages", is off for as long
as the hold lasts.

Chrome also asks about what pages send on their own: fetch, XMLHttpRequest, beacons, workers and service workers. Not
about messages over a WebSocket or WebRTC that is open."""

import asyncio
import contextlib
import functools
import json
import logging

from . import browser as _browser
from . import writes as _writes
from .wire import Wire

_log = logging.getLogger(__name__)

_AHEAD = "net.network_prediction_options"  # Chrome's setting "Preload pages"; 2 is off
SETTINGS = "chrome://settings/performance"
_OPENING = 1.0  # seconds a new tab has to start its load
_SENT = {"XHR": "script", "Fetch": "script", "Ping": "beacon", "Other": "other"}  # Chrome's names for what scripts send


class LoadRefused(RuntimeError):
    """A page load that whoever decides about them did not want."""

    def __init__(self, url, reason):
        super().__init__(f"{url} was not opened: {reason}")
        self.url, self.reason = url, reason


class Hold:
    """``loads`` is awaited with {url, method, target, top, new, opener, redirected_from} and answers True to load,
    ``writes`` with {url, method, kind, target, frame_url, opener, redirected_from} and what writes.describe() gives, for
    each request that may change something, and answers True to send. ``kind`` is form, script, beacon, worker or other.
    Either can be None. They are cancelled when the request no longer matters: its tab closed, another load took its
    place, or it was stopped.
    ``lost`` is called once when the connection ends without stop(). ``aside`` is awaited with a function that closes
    the settings tab this opens for a moment, so that whoever watches the tabs can see it come and go."""

    def __init__(self, ws_url, loads=None, writes=None, *, frames=False, lost=None, aside=None, ahead=None):
        self.loads, self.writes, self.frames, self.lost, self.aside = loads, writes, frames, lost, aside
        self._wire = Wire(ws_url, self._event, self._ended)
        self._send = self._wire.send
        self._tabs = {}      # target: the DevTools session of that tab
        self._opening = {}   # a new tab whose first load has not come yet: the tab that opened it
        self._hops = {}      # Chrome's id of a load: the address it was last sent to
        self._asking = {}    # task: (frame, Chrome's id of the request, whether it is a load), None for other work
        self._sending = {}   # Chrome's id of a request that was let go: whether it got its answer
        self._renewing = set()   # targets that _catch_up attaches to for a moment
        self._ahead = ahead  # what "Preload pages" was before
        self._off = ahead is not None  # it was turned off before the browser started
        self._stopped = False

    @property
    def alive(self):
        return self._wire.alive and not self._stopped

    def opening(self, target):
        """Whether ``target`` has just opened a tab that has not started its load."""
        return target is not None and target in self._opening.values()

    async def start(self):
        try:
            await self._wire.open()
            await self._send("Fetch.enable", {"patterns": [
                {"resourceType": kind, "requestStage": "Request"} for kind in ("Document", *(_SENT if self.writes else ()))]})
            # a new tab waits until its service workers are out of the way
            await self._send("Target.setAutoAttach", {
                "autoAttach": True, "waitForDebuggerOnStart": bool(self.loads), "flatten": True,
                "filter": [{"type": "page"}, {"exclude": True}]})
            if self.writes:
                await self._catch_up()
            if self.loads:
                before = self._ahead if self._off else await self._preload_pages(2)
                self._ahead = before if before != 2 else None
        except BaseException:
            await self.stop()
            raise
        return self

    async def stop(self):
        """Lets go: loads that wait are refused first."""
        if self._stopped:
            return
        self._stopped = True
        asking = [t for t, about in self._asking.items() if about and t is not asyncio.current_task()]
        for task in asking:
            task.cancel()
        if asking:
            await asyncio.wait(asking, timeout=2)
        if self._ahead is not None and self._wire.alive:
            with contextlib.suppress(Exception):
                await self._preload_pages(self._ahead)
                self._ahead = None
        await self._wire.close()

    async def _catch_up(self):
        """What is open already keeps sending past a new hold until Chrome renews its way to the network, which turning
        Fetch on in it does."""
        async def renew(target):
            self._renewing.add(target)
            with contextlib.suppress(Exception):  # it has closed
                session = (await self._send("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
                await self._send("Fetch.enable", {"patterns": [{"urlPattern": "http://hutch.invalid/"}]}, session)
                await self._send("Fetch.disable", {}, session)
                await self._send("Target.detachFromTarget", {"sessionId": session})
            self._renewing.discard(target)
        found = await self._send("Target.getTargets", {"filter": [
            {"type": "page"}, {"type": "iframe"}, {"type": "service_worker"}, {"type": "shared_worker"}, {"exclude": True}]})
        await asyncio.gather(*(renew(t["targetId"]) for t in found["targetInfos"] if t["url"].startswith("http")))

    async def answered(self, limit):
        """Waits until what was let go since the last call has its answer, ``limit`` seconds at the longest. False when
        there was nothing."""
        waited, end = bool(self._sending), asyncio.get_running_loop().time() + limit
        while not all(self._sending.values()) and asyncio.get_running_loop().time() < end:
            await asyncio.sleep(0.02)
        self._sending.clear()
        return waited

    # --- the connection ---

    def _event(self, method, event, session):
        if method == "Fetch.requestPaused":
            frame, request = event.get("frameId"), event.get("networkId") or event["requestId"]
            if event["resourceType"] == "Document":
                self._over(lambda f, r, load: load and f == frame and r != request)
                self._start(self._about(event), (frame, request, True))
            elif event["request"]["method"] in _writes.SAFE:
                self._start(self._let_go(event["requestId"]))
            else:
                self._start(self._about_sent(event), (frame, request, False))
        elif method == "Network.loadingFailed":
            self._over(lambda f, r, load: r == event["requestId"])
            self._sending.update({r: True for r in self._sending if r == event["requestId"]})
        elif method == "Network.loadingFinished":
            self._sending.update({r: True for r in self._sending if r == event["requestId"]})
        elif method == "Target.attachedToTarget":
            target, kind = event["targetInfo"]["targetId"], event["targetInfo"]["type"]
            if target in self._renewing and (target in self._tabs or kind != "page"):
                return  # _catch_up's own, for a moment
            self._tabs[target] = event["sessionId"]
            self._start(self._new_tab(event))
        elif method == "Target.detachedFromTarget":
            for target in [t for t, s in self._tabs.items() if s == event["sessionId"]]:
                del self._tabs[target]
                self._over(lambda f, r, load: f == target)

    def _ended(self):
        if not self._stopped:
            self._stopped = True
            self._over(lambda f, r, load: True)
            if self.lost:
                self.lost()

    async def _let_go(self, request):
        with contextlib.suppress(Exception):
            await self._wire.post("Fetch.continueRequest", {"requestId": request})

    def _start(self, work, about=None):
        task = asyncio.ensure_future(work)
        self._asking[task] = about
        task.add_done_callback(lambda task: self._asking.pop(task, None))

    def _over(self, is_it):
        """Nobody has to decide about these requests any more."""
        for task, about in self._asking.items():
            if about and is_it(*about):
                task.cancel()

    @staticmethod
    def turn_off_ahead(user_data_dir):
        """Turns "Preload pages" off in a profile whose browser is not running, which needs no settings page. Returns
        what it was; 1 is Chrome's own choice."""
        before = _browser.set_preference(user_data_dir, *_AHEAD.split("."), lambda _: 2)
        return 1 if before is None else before

    async def put_back(self, user_data_dir):
        """Gives "Preload pages" its old value when the browser closed before that could be done in it."""
        if self._ahead is not None and _browser.status(user_data_dir) is None:
            _browser.set_preference(user_data_dir, *_AHEAD.split("."), lambda _: self._ahead)
            self._ahead = None

    async def _preload_pages(self, value):
        """Sets "Preload pages" on Chrome's own settings page, in a tab that is there for a moment, since that is the
        only way while the browser runs. Returns what it was."""
        tab = (await self._send("Target.createTarget", {"url": SETTINGS, "background": True}))["targetId"]
        try:
            for _ in range(100):
                session = self._tabs.get(tab)
                if session:
                    with contextlib.suppress(RuntimeError):  # the page is not there yet
                        found = await self._send("Runtime.evaluate", {
                            "awaitPromise": True, "returnByValue": True,
                            "expression": f"""window.chrome && chrome.settingsPrivate ? (async () => {{
                                const pref = {json.dumps(_AHEAD)}, now = () => new Promise(done => chrome.settingsPrivate.getPref(pref, done));
                                const before = (await now()).value;
                                await new Promise(done => chrome.settingsPrivate.setPref(pref, {int(value)}, '', done));
                                return [before, (await now()).value];
                            }})() : null"""}, session)
                        before, now = found["result"].get("value") or (None, None)
                        if now == value:
                            return before
                await asyncio.sleep(0.05)
            raise RuntimeError("this browser fetches pages ahead of time, and that could not be turned off")
        finally:
            with contextlib.suppress(Exception):
                close = functools.partial(self._send, "Target.closeTarget", {"targetId": tab})
                await (self.aside(close) if self.aside else close())

    # --- what Chrome reports ---

    async def _new_tab(self, event):
        session, target = event["sessionId"], event["targetInfo"]["targetId"]
        first = [self._send("Network.enable", {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0}, session)]
        if self.loads:
            first.append(self._send("Network.setBypassServiceWorker", {"bypass": True}, session))
        if event.get("waitingForDebugger"):  # a tab in a process of its own answers nothing before this
            first.append(self._send("Runtime.runIfWaitingForDebugger", session=session))
            self._opening[target] = event["targetInfo"].get("openerId")
            asyncio.get_running_loop().call_later(_OPENING, self._opening.pop, target, None)
        await asyncio.gather(*first, return_exceptions=True)

    def _hop(self, name, url):
        """Remembers where a request goes now. Returns where it went before."""
        before = self._hops.pop(name, None)
        self._hops[name] = url
        while len(self._hops) > 200:
            self._hops.pop(next(iter(self._hops)))
        return before

    async def _about(self, event):
        """Answers for one load. Everything that goes wrong on the way is a no."""
        request, url = event["requestId"], event["request"]["url"] + event["request"].get("urlFragment", "")
        info, yes = {}, False
        self._opening.pop(event["frameId"], None)
        try:
            with contextlib.suppress(RuntimeError):  # a frame inside a tab is no target
                info = (await self._send("Target.getTargetInfo", {"targetId": event["frameId"]}))["targetInfo"]
            top = info.get("type") == "page"
            load = event.get("networkId") or request
            before = self._hop(load, url)
            yes, sends = True, self.writes and event["request"]["method"] not in _writes.SAFE
            if sends or self.loads and (top or self.frames):
                about = {"url": url, "method": event["request"]["method"],
                         "target": event["frameId"] if top else await self._tab_of(event["frameId"], info),
                         "opener": info.get("openerId") if top else None,
                         "redirected_from": before if event.get("redirectedRequestId") else None}
                if self.loads and (top or self.frames):
                    yes = await self.loads({**about, "top": top, "new": top and not info.get("url")}) is True
                if yes and sends:
                    yes = await self.writes({**about, "kind": "form", "frame_url": info.get("url") or None,
                                             **_writes.describe(event["request"])}) is True
        except asyncio.CancelledError:
            yes = False
        except Exception:
            _log.exception("deciding about %s failed, so it was refused", url)
            yes = False
        with contextlib.suppress(Exception):
            if yes:
                await self._send("Fetch.continueRequest", {"requestId": request})
            else:
                # Aborted leaves the page that is there; BlockedByClient would put an error page in its place
                await self._send("Fetch.failRequest", {"requestId": request, "errorReason": "Aborted"})
                if info.get("type") == "page" and not info.get("url") and len(self._tabs) > 1:
                    await self._send("Target.closeTarget", {"targetId": event["frameId"]})

    async def _about_sent(self, event):
        """Answers for something a script sends."""
        request, name, yes = event["request"], event.get("networkId"), False
        try:
            tab, frame_url, worker = await self._place(event.get("frameId"))
            yes = await self.writes({
                "url": request["url"], "method": request["method"], "opener": None, "target": tab,
                "frame_url": None if worker else frame_url, "kind": "worker" if worker else _SENT[event["resourceType"]],
                "redirected_from": self._hop(name, request["url"]) if event.get("redirectedRequestId") else None,
                **_writes.describe(request)}) is True
        except asyncio.CancelledError:
            pass
        except Exception:
            _log.exception("deciding about %s failed, so it was not sent", request["url"])
        with contextlib.suppress(Exception):
            if yes:
                if name:
                    self._hop(name, request["url"])
                    self._sending[name] = False
                await self._send("Fetch.continueRequest", {"requestId": event["requestId"]})
            else:
                await self._send("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "Aborted"})

    async def _place(self, frame):
        """(the tab a frame is in, the frame's address, whether it is a worker without a tab); None for what Chrome does
        not say."""
        def find(tree):
            if tree["frame"]["id"] == frame:
                return tree["frame"]
            return next(filter(None, map(find, tree.get("childFrames") or ())), None)
        url, alone = None, not frame
        for _ in range(8 if frame else 0):  # a frame from another site is not in its tab's tree, but its parent is
            info = {}
            with contextlib.suppress(RuntimeError):
                info = (await self._send("Target.getTargetInfo", {"targetId": frame}))["targetInfo"]
            url = info.get("url") if url is None else url
            if info.get("type") == "page":
                return frame, url, False
            if "worker" in info.get("type", ""):
                return None, url, True
            for target, session in list(self._tabs.items()):
                with contextlib.suppress(Exception):
                    tree = await asyncio.wait_for(self._send("Page.getFrameTree", session=session), 1.0)
                    found = find(tree["frameTree"])
                    if found:
                        return target, found.get("url") if url is None else url, False
            frame = info.get("parentFrameId")
            if not frame:
                break
        return None, url, alone

    async def _tab_of(self, frame, info):
        """The tab a frame is in, None when Chrome does not say."""
        def holds(tree):
            return tree["frame"]["id"] in (frame, info.get("parentFrameId")) or any(
                holds(kid) for kid in tree.get("childFrames") or ())
        for target, session in list(self._tabs.items()):
            with contextlib.suppress(Exception):
                tree = await asyncio.wait_for(self._send("Page.getFrameTree", session=session), 1.0)
                if holds(tree["frameTree"]):
                    return target
        return None
