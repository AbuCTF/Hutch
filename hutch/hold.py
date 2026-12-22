"""Holds every page load of a browser until a caller has decided about it.

Chrome asks one DevTools connection about each document it is about to request, in any tab, before the request leaves:
links, forms, redirects one hop at a time, new tabs, downloads, and what a person types into the address bar. The
connection is its own, so nothing else Hutch does can delay an answer or end it by mistake. If it breaks, Chrome lets
the waiting loads go, so whoever started the hold is told at once and has to end the browser.

What Chrome does not ask about: going back to a page it kept in memory, about:blank, and data: or blob: pages, since
none of them makes a request. A service worker could answer for the network, so it is left out of page loads. Pages a
site has Chrome fetch ahead (speculation rules) leave without a question and are then shown without one, from any site
to any site, and DevTools has no way to stop them; so Chrome's own setting for that, "Preload pages", is off for as long
as the hold lasts."""

import asyncio
import contextlib
import functools
import json
import logging

from . import browser as _browser

_log = logging.getLogger(__name__)

_ANSWER_TIMEOUT = 10.0
_AHEAD = "net.network_prediction_options"  # Chrome's setting "Preload pages"; 2 is off
SETTINGS = "chrome://settings/performance"
_OPENING = 1.0  # seconds a new tab has to start its load


class LoadRefused(RuntimeError):
    """A page load that whoever decides about them did not want."""

    def __init__(self, url, reason):
        super().__init__(f"{url} was not opened: {reason}")
        self.url, self.reason = url, reason


class LoadHold:
    """``decide`` is awaited with {url, method, target, top, new, opener, redirected_from} and answers True to load.
    It is cancelled when the load no longer matters: its tab closed, another load took its place, or it was stopped.
    ``lost`` is called once when the connection ends without stop(). ``aside`` is awaited with a function that closes
    the settings tab this opens for a moment, so that whoever watches the tabs can see it come and go."""

    def __init__(self, ws_url, decide, *, frames=False, lost=None, aside=None, ahead=None):
        self.ws_url, self.decide, self.frames, self.lost, self.aside = ws_url, decide, frames, lost, aside
        self._http = self._ws = self._reader = None
        self._answers = {}
        self._last = 0
        self._tabs = {}      # target: the DevTools session of that tab
        self._opening = {}   # a new tab whose first load has not come yet: the tab that opened it
        self._hops = {}      # Chrome's id of a load: the address it was last sent to
        self._asking = {}    # task: (frame, Chrome's id of the load) it is about, None for other work
        self._ahead = ahead  # what "Preload pages" was before
        self._off = ahead is not None  # it was turned off before the browser started
        self._stopped = False

    @property
    def alive(self):
        return self._ws is not None and not self._ws.closed and not self._stopped

    def opening(self, target):
        """Whether ``target`` has just opened a tab that has not started its load."""
        return target is not None and target in self._opening.values()

    async def start(self):
        import aiohttp
        self._http = aiohttp.ClientSession()
        try:
            self._ws = await self._http.ws_connect(self.ws_url, max_msg_size=0, autoping=True)
            self._reader = asyncio.ensure_future(self._read())
            await self._send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]})
            # a new tab waits until its service workers are out of the way
            await self._send("Target.setAutoAttach", {
                "autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True,
                "filter": [{"type": "page"}, {"exclude": True}]})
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
        if self._ahead is not None and self._ws is not None and not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._preload_pages(self._ahead)
                self._ahead = None
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._reader is not None and self._reader is not asyncio.current_task():
            self._reader.cancel()
            await asyncio.wait({self._reader})
        if self._http is not None:
            await self._http.close()

    # --- the connection ---

    async def _send(self, method, params=None, session=None):
        self._last += 1
        message = {"id": self._last, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        answer = self._answers[self._last] = asyncio.get_running_loop().create_future()
        try:
            await self._ws.send_json(message)
            return await asyncio.wait_for(answer, _ANSWER_TIMEOUT)
        finally:
            self._answers.pop(message["id"], None)

    async def _read(self):
        try:
            async for message in self._ws:
                data = json.loads(message.data)
                if "id" in data:
                    answer = self._answers.get(data["id"])
                    if answer is not None and not answer.done():
                        if "error" in data:
                            answer.set_exception(RuntimeError(data["error"].get("message", "cdp error")))
                        else:
                            answer.set_result(data.get("result", {}))
                    continue
                event = data["params"]
                if data["method"] == "Fetch.requestPaused":
                    load = event.get("networkId") or event["requestId"]
                    self._over(lambda frame, other: frame == event["frameId"] and other != load)
                    self._start(self._about(event), (event["frameId"], load))
                elif data["method"] == "Network.loadingFailed":
                    self._over(lambda frame, load: load == event["requestId"])
                elif data["method"] == "Target.attachedToTarget":
                    self._start(self._new_tab(event))
                elif data["method"] == "Target.detachedFromTarget":
                    for target in [t for t, s in self._tabs.items() if s == event["sessionId"]]:
                        del self._tabs[target]
                        self._over(lambda frame, load: frame == target)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("the connection that holds page loads failed")
        finally:
            for answer in self._answers.values():
                if not answer.done():
                    answer.set_exception(ConnectionError("the connection to the browser ended"))
            if not self._stopped:
                self._stopped = True
                self._over(lambda frame, load: True)
                with contextlib.suppress(Exception):
                    await self._http.close()
                if self.lost:
                    self.lost()

    def _start(self, work, about=None):
        task = asyncio.ensure_future(work)
        self._asking[task] = about
        task.add_done_callback(lambda task: self._asking.pop(task, None))

    def _over(self, is_it):
        """Nobody has to decide about these loads any more."""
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
        self._tabs[target] = session
        first = [self._send("Network.enable", {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0}, session),
                 self._send("Network.setBypassServiceWorker", {"bypass": True}, session)]
        if event.get("waitingForDebugger"):  # a tab in a process of its own answers nothing before this
            first.append(self._send("Runtime.runIfWaitingForDebugger", session=session))
            self._opening[target] = event["targetInfo"].get("openerId")
            asyncio.get_running_loop().call_later(_OPENING, self._opening.pop, target, None)
        await asyncio.gather(*first, return_exceptions=True)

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
            before = self._hops.pop(load, None)
            self._hops[load] = url
            while len(self._hops) > 200:
                self._hops.pop(next(iter(self._hops)))
            if not top and not self.frames:
                yes = True
            else:
                yes = await self.decide({
                    "url": url, "method": event["request"]["method"],
                    "target": event["frameId"] if top else await self._tab_of(event["frameId"], info),
                    "top": top, "new": top and not info.get("url"), "opener": info.get("openerId") if top else None,
                    "redirected_from": before if event.get("redirectedRequestId") else None}) is True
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
