"""Clearing "verify you are human" checkboxes, driver-agnostic.

For the accounts a site's own rules let you create: when a sign-up or login page shows a
Cloudflare Turnstile checkbox or a reCAPTCHA v2 "I'm not a robot" box, click it the way a person does
and wait for the answer. Image grids are not attempted; the session is marked ``grid-required`` and
left for a solver or a person. A site that forbids bypassing its checks is never touched
(``forbids_bypass=True`` returns ``hitl`` and does nothing).

How a click is made to pass, from what the widgets are documented and observed to look at:

- the pointer arrives from somewhere else, over a curved path that slows into the target, so the
  widget sees mouse movement before the press instead of a press out of nowhere;
- it dwells on the box a moment (hover), then presses for a human-length hold and releases inside it;
- the page is scrolled so the widget is fully in view, and the window is focused;
- nothing is clicked while the widget is still "Verifying": managed Turnstile decides on its own
  whether to show a box at all, and often passes with no click. The checkbox is clicked only once it
  is on screen, and only once;
- after the click it waits for the widget to settle (a token appears, a grid opens or it resets).

It works over plain DevTools commands: ``hutch.challenge.surface()`` adapts a Playwright or patchright
page.
"""

import asyncio
import json
import random
import re
import time
from urllib.parse import parse_qs, urlparse

from . import driver as _driver
from . import human as _human

TURNSTILE = re.compile(r"https://challenges\.cloudflare\.com/cdn-cgi/challenge-platform/.*/turnstile/")
RECAPTCHA = re.compile(r"https://www\.(google|recaptcha)\.(com|net)/recaptcha/(api2|enterprise)/anchor")
RECAPTCHA_GRID = re.compile(r"https://www\.(google|recaptcha)\.(com|net)/recaptcha/(api2|enterprise)/bframe")

# Challenge vendors besides the two cleared here, from the 2026-11-27 catalog. Only signals that name the vendor:
# (vendor, interactive, frame url, script url, DOM selector, cookie name prefixes). An interactive vendor whose
# frame or element is on screen blocks the page; scripts and cookies alone only say it is present.
def _host(*names):
    return re.compile("|".join(re.escape(n) for n in names))


VENDORS = (
    ("hcaptcha", True, _host("hcaptcha.com"), _host("js.hcaptcha.com"),
     "div.h-captcha[data-sitekey], textarea[name=h-captcha-response]", ()),
    ("arkose", True, _host("arkoselabs.com", "funcaptcha.com"), _host("arkoselabs.com", "funcaptcha.com"),
     "input[name=fc-token]", ()),
    ("datadome", True, _host("captcha-delivery.com"), _host("js.datadome.co", "captcha-delivery.com"), None,
     ("datadome",)),
    ("human", True, None, _host("px-cloud.net", "px-cdn.net", "perimeterx.net"), "#px-captcha",
     ("_px3", "_pxhd", "_pxvid")),
    ("aws-waf", True, _host("awswaf.com"), _host("awswaf.com"), None, ("aws-waf-token",)),
    ("geetest", True, _host("geetest.com"), _host("geetest.com", "gcaptcha4.js"), None, ()),
    ("mtcaptcha", True, None, _host("mtcaptcha.com"), "div.mtcaptcha", ()),
    ("yandex-smartcaptcha", True, None, _host("captcha.yandexcloud.net"), "div.smart-captcha", ()),
    ("captchafox", True, None, _host("captchafox.com"), "div.captchafox", ()),
    ("procaptcha", True, None, _host("prosopo.io"), "div.procaptcha", ()),
    ("tencent", True, None, _host("captcha.qcloud.com", "captcha.qq.com"), None, ()),
    ("amazon", True, None, None, "form[action='/errors/validateCaptcha']", ()),
    ("vk", True, _host("not_robot_captcha"), _host("not_robot_captcha"), "#not-robot-captcha-checkbox", ()),
    ("friendly-captcha", False, None, _host("frcapi.com", "friendlycaptcha"),
     "div.frc-captcha, input[name=frc-captcha-response]", ()),
    ("altcha", False, None, None, "altcha-widget", ()),
    ("cap", False, None, _host("@cap.js/widget"), "cap-widget", ()),
    ("akamai", False, None, _host("/_bm/_orchestration_/"), None, ("_abck", "bm_sz", "sec_cpt")),
    ("kasada", False, None, re.compile(r"/[0-9a-f-]{36}/[0-9a-f-]{36}/(?:ips|p)\.js"), None, ("KP_UIDz",)),
    ("imperva", False, None, _host("_Incapsula_Resource"), None, ("visid_incap_", "incap_ses_", "nlbi_")),
)


_CDP_FAILURES = (*_driver.ERRORS, NotImplementedError, KeyError, TypeError)


async def detect(surf):
    """Every challenge vendor the page shows signs of, read over DevTools without scripting the page.

    ``[{vendor, interactive, visible, signals}]``; ``visible`` means its frame or element has a box on screen.
    """

    async def ask(method, params=None, default=None):
        try:
            return await surf.send(method, params)
        except _CDP_FAILURES:
            return default

    if await ask("DOM.enable", default=False) is False:
        return []
    root = ((await ask("DOM.getDocument", {"depth": 0}, {})).get("root") or {}).get("nodeId")
    if root is None:
        return []
    frames = [f.get("url", "") for f in [*await surf.child_frames(), *await surf.local_frames()]]

    async def select(selector):
        return (await ask("DOM.querySelectorAll", {"nodeId": root, "selector": selector}, {})).get("nodeIds") or []

    async def shown(node_id):
        try:
            box = await _quad_box(surf.send, nodeId=node_id)
        except _CDP_FAILURES:
            return False
        return box["width"] > 0 and box["height"] > 0

    scripts = []
    for node in (await select("script[src]"))[:200]:
        flat = (await ask("DOM.getAttributes", {"nodeId": node}, {})).get("attributes") or []
        scripts += [value for name, value in zip(flat[::2], flat[1::2], strict=False) if name == "src"]
    url = (await surf.info()).get("url", "")
    cookies = [c["name"] for c in (await ask("Network.getCookies", {"urls": [url]}, {})).get("cookies") or []]
    found = []
    for vendor, interactive, frame_re, script_re, selector, cookie_names in VENDORS:
        signals, visible = [], False
        for frame in frames:
            if frame_re and frame_re.search(frame):
                signals.append(f"frame {frame.split('?')[0][:120]}")
                visible = True
        if script_re:
            signals += [f"script {src.split('?')[0][:120]}" for src in scripts if script_re.search(src)][:3]
        if selector and (nodes := await select(selector)):
            signals.append(f"element {selector}")
            visible = visible or any([await shown(n) for n in nodes[:5]])
        signals += [f"cookie {name}" for name in cookies if cookie_names and name.startswith(cookie_names)]
        if signals:
            found.append({"vendor": vendor, "interactive": interactive, "visible": visible, "signals": signals})
    return found


async def _hcaptcha_params(surf):
    """What a solver needs for an hCaptcha, read over DevTools (no page scripting): the page url, the
    sitekey, enterprise ``rqdata`` and whether the widget is invisible. Any field the page does not expose
    comes back empty. The agent-as-vision-solver working the image grid is the primary path, since
    third-party solver services have measured unreliable on hCaptcha (ERROR_CAPTCHA_UNSOLVABLE); an external
    solver that does take websiteURL/sitekey/invisible/rqdata can use these too."""
    async def ask(method, params=None, default=None):
        try:
            return await surf.send(method, params)
        except _CDP_FAILURES:
            return default

    out = {"url": (await surf.info()).get("url", ""), "sitekey": "", "rqdata": "", "invisible": False}
    for frame in [*await surf.child_frames(), *await surf.local_frames()]:
        u = frame.get("url", "")
        if "hcaptcha.com" in u and ("sitekey=" in u or "rqdata=" in u or "/captcha/" in u):
            parsed = urlparse(u)
            q = parse_qs(parsed.query)
            q.update(parse_qs(parsed.fragment))  # hCaptcha puts frame params after the '#'
            out["sitekey"] = out["sitekey"] or (q.get("sitekey", [""])[0])
            out["rqdata"] = out["rqdata"] or (q.get("rqdata", [""])[0])
            out["invisible"] = out["invisible"] or q.get("size", [""])[0] == "invisible"
    if await ask("DOM.enable", default=False) is not False:
        root = ((await ask("DOM.getDocument", {"depth": 0}, {})).get("root") or {}).get("nodeId")
        selector = "div.h-captcha[data-sitekey],[data-hcaptcha-widget-id],[data-sitekey]"
        nodes = (await ask("DOM.querySelectorAll", {"nodeId": root, "selector": selector}, {})).get("nodeIds") or [] \
            if root is not None else []
        for node in nodes[:5]:
            flat = (await ask("DOM.getAttributes", {"nodeId": node}, {})).get("attributes") or []
            attrs = dict(zip(flat[::2], flat[1::2], strict=False))
            out["sitekey"] = out["sitekey"] or attrs.get("data-sitekey", "")
            out["rqdata"] = out["rqdata"] or attrs.get("data-rqdata", "")
            out["invisible"] = out["invisible"] or attrs.get("data-size") == "invisible"
    return out


# the answer a widget leaves in the page once it is passed
_TOKEN_JS = """(() => {
  const best = (sel) => Array.from(document.querySelectorAll(sel)).map(e => (e.value || '').length)
    .reduce((a, b) => Math.max(a, b), 0);
  return {turnstile: best('[name="cf-turnstile-response"]'), recaptcha: best('[name="g-recaptcha-response"]'),
          interstitial: !!document.querySelector('#challenge-form, #challenge-stage, #cf-challenge-running'),
          title: document.title || '', ready: document.readyState,
          errorPage: location.protocol === 'chrome-error:'};
})()"""
_SITEKEY_IN_URL = re.compile(r"[?&]k=([\w-]{20,})|/(0x[\w-]{18,})(?:/|$)")
_WIDGET_ATTRS_JS = """(() => Array.from(document.querySelectorAll('[data-sitekey]')).map(e => ({
  sitekey: e.getAttribute('data-sitekey') || '', callback: e.getAttribute('data-callback') || '',
  action: e.getAttribute('data-action') || '', data: e.getAttribute('data-cdata') || '',
  turnstile: e.classList.contains('cf-turnstile'), invisible: e.getAttribute('data-size') === 'invisible'})))()"""
_INJECT_JS = """((token, callback) => {
  for (const sel of ['[name="g-recaptcha-response"]', 'textarea[id^="g-recaptcha-response"]', '[name="cf-turnstile-response"]'])
    document.querySelectorAll(sel).forEach(e => { e.value = token; if (e.tagName === 'TEXTAREA') e.textContent = token; });
  if (callback && typeof window[callback] === 'function') { window[callback](token); return 'callback'; }
  return 'fields';
})(%s, %s)"""
_INTERSTITIAL_TITLE = re.compile(r"just a moment|attention required|checking your browser|verify you are", re.I)
# a document that has parsed (interactive) or finished (complete) can be judged; one still "loading" cannot
_LOADED = ("interactive", "complete")


class Surface:
    """What the solver needs from a driver: DevTools commands for the page, and for its child frames."""

    async def send(self, method, params=None):
        raise NotImplementedError

    async def child_frames(self):
        """The page's child frames that run in their own process: ``[{"id": frameId, "url": url}]``."""
        raise NotImplementedError

    async def frame_send(self, frame):
        """An async callable ``send(method, params)`` into one of ``child_frames()``."""
        raise NotImplementedError

    async def info(self):
        """{"title", "url"} of the page without running a script in it, else {}."""
        return {}

    async def local_frames(self):
        """Child frames that share the page's process: ``[{"id", "url", "local": True}]``. They have no
        session of their own; their documents are reached through the page's DOM."""
        try:
            tree = (await self.send("Page.getFrameTree"))["frameTree"]
        except Exception:
            return []
        out = []

        def walk(node):
            for child in node.get("childFrames", []):
                out.append({"id": child["frame"]["id"], "url": child["frame"].get("url", ""), "local": True})
                walk(child)

        walk(tree)
        return out

    async def close(self):
        """Release what this surface opened."""

    async def evaluate(self, expression):
        out = await self.send("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                                   "awaitPromise": True})
        if "exceptionDetails" in out:
            raise RuntimeError(out["exceptionDetails"].get("text", "evaluate failed"))
        return out.get("result", {}).get("value")


class PlaywrightSurface(Surface):
    """A Playwright or patchright page, through CDP sessions it opens for the page and its frames."""

    def __init__(self, page):
        self.page, self._cdp, self._frames = page, None, {}

    async def send(self, method, params=None):
        if self._cdp is None:
            self._cdp = await self.page.context.new_cdp_session(self.page)
        return await self._cdp.send(method, params or {})

    async def info(self):
        got = await self.send("Target.getTargetInfo")
        return {"title": got["targetInfo"].get("title", ""), "url": got["targetInfo"].get("url", "")}

    async def child_frames(self):
        out = []
        for f in self.page.frames:
            if f is self.page.main_frame:
                continue
            if id(f) not in self._frames:
                try:
                    session = await self.page.context.new_cdp_session(f)
                    own = (await session.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
                except Exception:
                    continue  # same process as the page: no session of its own
                self._frames[id(f)] = (session, own)
            out.append({"id": self._frames[id(f)][1], "url": f.url, "key": id(f)})
        return out

    async def frame_send(self, frame):
        return self._frames[frame["key"]][0].send

    async def close(self):
        sessions = [s for s, _ in self._frames.values()] + ([self._cdp] if self._cdp else [])
        self._frames, self._cdp = {}, None
        for session in sessions:
            try:
                await session.detach()
            except Exception:
                pass


def surface(page):
    """A Surface for a Playwright or patchright page."""
    return PlaywrightSurface(page)


def _find_all(node, pred, out=None):
    out = [] if out is None else out
    if pred(node):
        out.append(node)
    for key in ("children", "shadowRoots"):
        for child in node.get(key) or ():
            _find_all(child, pred, out)
    if node.get("contentDocument"):
        _find_all(node["contentDocument"], pred, out)
    return out


def _find(node, pred):
    """Depth-first over a DOM.getDocument(pierce) tree, including shadow roots and iframe documents."""
    if pred(node):
        return node
    for key in ("children", "shadowRoots"):
        for child in node.get(key) or ():
            hit = _find(child, pred)
            if hit:
                return hit
    if node.get("contentDocument"):
        return _find(node["contentDocument"], pred)
    return None


def _attrs(node):
    a = node.get("attributes") or []
    return dict(zip(a[::2], a[1::2]))


def _is_checkbox(node):
    if node.get("nodeName", "").upper() != "INPUT":
        return False
    return _attrs(node).get("type") == "checkbox"


async def _quad_box(send, **target):
    got = await send("DOM.getBoxModel", target)
    q = got["model"]["content"]
    xs, ys = q[0::2], q[1::2]
    return {"x": min(xs), "y": min(ys), "width": max(xs) - min(xs), "height": max(ys) - min(ys)}


async def widgets(surf):
    """Challenge widgets in the page right now: [{kind, frame, box, checkbox, interactive}].

    ``box`` is the widget's iframe in page coordinates; ``checkbox`` the checkbox's own box when the
    widget is showing one, else None (still verifying, already passed, or a grid).
    """
    try:
        await surf.send("DOM.enable")
    except Exception:
        return []
    found = []
    for frame in [*await surf.child_frames(), *await surf.local_frames()]:
        url = frame.get("url", "")
        kind = "turnstile" if TURNSTILE.search(url) else "recaptcha" if RECAPTCHA.search(url) else None
        if not kind or "size=invisible" in url:
            continue
        try:
            owner = await surf.send("DOM.getFrameOwner", {"frameId": frame["id"]})
            box = await _quad_box(surf.send, backendNodeId=owner["backendNodeId"])
        except Exception:
            continue
        if box["width"] < 20 or box["height"] < 20:
            continue
        found.append({"kind": kind, "frame": frame, "box": box, "checkbox": await _checkbox(surf, frame, box, kind)})
    return found


async def _checkbox(surf, frame, outer, kind):
    """The checkbox's box in page coordinates, or None while the widget shows none."""
    try:
        if frame.get("local"):
            send = surf.send
            root = (await send("DOM.getDocument", {"depth": -1, "pierce": True}))["root"]
            holder = _find(root, lambda n: n.get("nodeName") == "IFRAME" and n.get("frameId") == frame["id"])
            doc = (holder or {}).get("contentDocument")
            if not doc:
                return None
        else:
            send = await surf.frame_send(frame)
            if send is None:
                return None
            await send("DOM.enable")
            doc = (await send("DOM.getDocument", {"depth": -1, "pierce": True}))["root"]
        nodes = _find_all(doc, lambda n: n.get("nodeType") == 1 and (
            _is_checkbox(n) or "checkbox" in (_attrs(n).get("class", "") + " " + _attrs(n).get("role", ""))))
        boxes = []
        for node in nodes[:8]:
            try:
                box = await _quad_box(send, nodeId=node["nodeId"])
            except Exception:
                continue
            if box["width"] >= 12 and box["height"] >= 12:
                boxes.append(box)
        if not boxes:
            return None
        # the tightest match is the box itself; wrappers around it and its label are larger
        inner = min(boxes, key=lambda b: b["width"] * b["height"])
    except Exception:
        return None
    if inner["width"] < 6 or inner["height"] < 6:
        return None
    if inner["width"] > inner["height"] * 1.6:
        # a label spanning box and text: the box is the square at its left end
        inner["width"] = inner["height"]
    if frame.get("local"):
        return inner
    # a frame's own coordinates start at its top-left corner
    return {"x": outer["x"] + inner["x"], "y": outer["y"] + inner["y"],
            "width": inner["width"], "height": inner["height"]}


async def tokens(surf):
    try:
        return await surf.evaluate(_TOKEN_JS) or {}
    except Exception:
        return {}


async def grid_open(surf):
    """True when a reCAPTCHA image challenge is on screen."""
    try:
        for frame in [*await surf.child_frames(), *await surf.local_frames()]:
            if not RECAPTCHA_GRID.search(frame.get("url", "")):
                continue
            owner = await surf.send("DOM.getFrameOwner", {"frameId": frame["id"]})
            box = await _quad_box(surf.send, backendNodeId=owner["backendNodeId"])
            shown = await surf.evaluate(
                "Array.from(document.querySelectorAll('iframe[src*=\"recaptcha\"][src*=\"bframe\"]'))"
                ".some(f => { let e = f; while (e) { if (getComputedStyle(e).visibility === 'hidden' "
                "|| getComputedStyle(e).display === 'none') return false; e = e.parentElement; } "
                "return f.getBoundingClientRect().height > 100; })")
            if shown and box["height"] > 100:
                return True
    except Exception:
        pass
    return False


class Pointer:
    """The pointer's last position, so successive moves start where the previous one ended."""

    def __init__(self, surf, rng=None):
        self.surf, self.rng, self.pos = surf, rng or random.Random(), None

    async def _event(self, kind, x, y, **kw):
        await self.surf.send("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, **kw})

    async def start(self):
        if self.pos is None:
            size = await self.surf.evaluate("[innerWidth, innerHeight]") or [1280, 720]
            self.pos = (size[0] * self.rng.uniform(0.25, 0.7), size[1] * self.rng.uniform(0.2, 0.6))
        return self.pos

    async def move(self, x, y, width=40.0):
        for px, py, dt in _human.path(await self.start(), (x, y), target_width=width, rng=self.rng):
            await self._event("mouseMoved", px, py)
            await asyncio.sleep(dt)
        self.pos = (x, y)

    async def click(self, x, y, width=24.0):
        rng = self.rng
        await self.move(x, y, width)
        await asyncio.sleep(rng.uniform(0.25, 0.7))  # hover on the box before pressing
        await self._event("mousePressed", x, y, button="left", buttons=1, clickCount=1)
        await asyncio.sleep(rng.uniform(0.06, 0.14))
        await self._event("mouseReleased", x, y, button="left", buttons=0, clickCount=1)


def pointer_for(surf, rng=None):
    return Pointer(surf, rng)


async def click_checkbox(surf, widget, pointer):
    """Scroll the widget into view and click its checkbox like a person. Returns the point clicked."""
    box = widget["box"]
    view = await surf.evaluate("[innerWidth, innerHeight]") or [1280, 720]
    if box["y"] < 0 or box["y"] + box["height"] > view[1] or box["x"] < 0 or box["x"] + box["width"] > view[0]:
        await surf.send("Runtime.evaluate", {"expression":
                        f"window.scrollBy(0, {int(box['y'] + box['height'] / 2 - view[1] / 2)})"})
        await asyncio.sleep(0.5)
        fresh = [w for w in await widgets(surf) if w["kind"] == widget["kind"]]
        if fresh:
            widget = fresh[0]
    target = widget["checkbox"]
    if not target:
        raise RuntimeError("no checkbox on screen")
    x, y = _human.target_point(target, rng=pointer.rng)
    await surf.send("Page.bringToFront")
    await pointer.click(x, y, min(target["width"], target["height"]))
    return (x, y)


async def solve(surf, shown, solver, page_url):
    """Hand the widget to an outside solver and put its token where the page expects it.

    ``solver`` gets {kind, url, sitekey, enterprise, invisible, action, data} and returns {"token": ...};
    it is only reached when the widget could not be cleared in the browser itself.
    """
    frame_url = (shown[0]["frame"].get("url", "") if shown else "")
    try:
        attrs = await surf.evaluate(_WIDGET_ATTRS_JS) or []
    except (*_driver.ERRORS, RuntimeError):
        attrs = []
    match = _SITEKEY_IN_URL.search(frame_url)
    from_url = next((g for g in (match.groups() if match else ()) if g), "")
    widget = next((a for a in attrs if a["sitekey"] == from_url), attrs[0] if attrs else {})
    if shown:
        kind = shown[0]["kind"]
    else:
        kind = "turnstile" if widget.get("turnstile") or widget.get("sitekey", "").startswith("0x") else "recaptcha"
    task = {"kind": kind, "url": page_url, "sitekey": from_url or widget.get("sitekey", ""),
            "enterprise": "/enterprise/" in frame_url, "invisible": bool(widget.get("invisible")),
            "action": widget.get("action", ""), "data": widget.get("data", "")}
    if not task["sitekey"]:
        return {"solved": False, "reason": "no sitekey found"}
    answer = await solver(task)
    token = (answer or {}).get("token")
    if not token:
        return {"solved": False, "reason": (answer or {}).get("error", "solver returned no token")}
    how = await surf.evaluate(_INJECT_JS % (json.dumps(token), json.dumps(widget.get("callback", ""))))
    return {"solved": True, "via": "solver", "delivered": how, "sitekey": task["sitekey"]}


async def clear(surf, *, timeout=60.0, forbids_bypass=False, settle=4.0, rng=None, on_event=None, solver=None):
    """Clear the checkbox challenge on the page, if there is one.

    Returns ``{"status": ..., "kind": ..., "seconds": ..., "clicks": ...}``, where status is one of:

    ``clear``       the page loaded and no challenge was ever shown
    ``passed``      a token or a normal page was left behind (``clicked`` says whether a click did it)
    ``grid-required``  an image challenge opened; nothing was guessed
    ``hitl``        the session is tagged as forbidding bypass; the page was not touched
    ``timeout``     the widget never settled
    ``load-failed`` the page itself never loaded (an error page, or a document still loading when the
                    time ran out), so there was nothing to judge: not the same as ``clear``
    ``solved``      with ``solver``: the widget could not be cleared in the browser (a grid, or it never
                    settled) and the solver's token was put in the page
    ``unsupported`` another vendor's challenge is on screen (hCaptcha, Arkose, DataDome, HUMAN press-and-hold,
                    GeeTest, AWS WAF, ...); ``kind`` names it and nothing was touched

    ``clear`` and ``unsupported`` carry ``vendors``, every challenge vendor the page shows signs of (see
    :func:`detect`), when there are any. When ``kind`` is ``hcaptcha`` the result also carries
    ``hcaptcha`` ``{url, sitekey, rqdata, invisible}`` so the agent-as-vision-solver (the primary hCaptcha
    path; third-party solver services measure unreliable here) or another external solver can take it from there.

    ``solver`` is an async callable, see :func:`solve`. Without one, a grid stops at ``grid-required``.
    """
    started = time.monotonic()
    return await _clear(surf, pointer_for(surf, rng), started, timeout, forbids_bypass, settle, on_event, solver)


async def _clear(surf, pointer, started, timeout, forbids_bypass, settle, on_event, solver=None):
    emit = on_event or (lambda *a, **k: None)
    clicks, kind, last_seen, clicked_at, loaded = 0, None, 0.0, None, False

    def done(status, **extra):
        return {"status": status, "kind": kind, "seconds": round(time.monotonic() - started, 1),
                "clicks": clicks, **extra}

    while time.monotonic() - started < timeout:
        # A Cloudflare interstitial watches its own page: running a script in it every poll
        # (reading the token field) is what makes it distrust the visit, in measurements, while the
        # DevTools DOM reads below do not. So on an interstitial the page is only looked at, never
        # scripted, until it has been left.
        try:
            meta = await surf.info()
        except Exception:
            meta = {}
        if meta.get("url", "").startswith("chrome-error:"):
            emit("challenge", status="load-failed", url=meta.get("url"))
            return done("load-failed", reason="the browser could not load the page")
        on_interstitial = bool(_INTERSTITIAL_TITLE.search(meta.get("title", "")) or "__cf_chl" in meta.get("url", ""))
        info = {"interstitial": True, "title": meta.get("title", "")} if on_interstitial else await tokens(surf)
        if info.get("errorPage"):
            emit("challenge", status="load-failed", title=info.get("title"))
            return done("load-failed", reason="the browser could not load the page")
        loaded = loaded or on_interstitial or info.get("ready") in _LOADED
        shown = await widgets(surf)
        if shown:
            kind, last_seen = shown[0]["kind"], time.monotonic()
        if shown and forbids_bypass:
            emit("challenge", status="hitl", kind=kind)
            return done("hitl", reason="forbids_bypass")
        if any(info.get(k, 0) > 20 for k in ("turnstile", "recaptcha")):
            return done("passed", clicked=clicks > 0)
        if await grid_open(surf):
            if solver:
                outcome = await solve(surf, shown, solver, meta.get("url", ""))
                emit("challenge", status="solver", **outcome)
                return done("solved" if outcome.get("solved") else "grid-required", **outcome)
            emit("challenge", status="grid-required", kind="recaptcha")
            return done("grid-required", kind="recaptcha")
        if not shown:
            if info.get("interstitial") or _INTERSTITIAL_TITLE.search(info.get("title", "")):
                await asyncio.sleep(1.0)  # a full-page check that has not drawn its widget yet
                continue
            if last_seen and time.monotonic() - last_seen > settle:
                return done("passed", clicked=clicks > 0)
            if not last_seen and time.monotonic() - started > settle * 2 and loaded:
                found = await detect(surf)
                blocking = [v for v in found if v["interactive"] and v["visible"]]
                if blocking:
                    vendor = blocking[0]["vendor"]
                    extra = {"hcaptcha": await _hcaptcha_params(surf)} if vendor == "hcaptcha" else {}
                    emit("challenge", status="unsupported", vendor=vendor, **extra)
                    return done("unsupported", kind=vendor, vendors=found, **extra,
                                reason="a challenge Hutch does not clear; hand it to a solver or a person")
                return done("clear", **({"vendors": found} if found else {}))
            await asyncio.sleep(0.5)
            continue
        ready = [w for w in shown if w["checkbox"]]
        # one click per appearance of the box; a widget that resets itself gets another try later
        if ready and (clicked_at is None or time.monotonic() - clicked_at > 12) and clicks < 3:
            clicked_at = time.monotonic()
            try:
                at = await click_checkbox(surf, ready[0], pointer)
                clicks += 1
                emit("challenge", status="clicked", kind=ready[0]["kind"], at=[round(at[0]), round(at[1])],
                     box=ready[0]["checkbox"])
            except Exception as exc:
                emit("challenge", status="click-failed", error=str(exc)[:120])
            await asyncio.sleep(1.5)
            continue
        await asyncio.sleep(0.7)
    if not loaded and not kind:
        emit("challenge", status="load-failed")
        return done("load-failed", reason="the page never finished loading")
    if solver and kind:
        try:
            meta = await surf.info()
        except (*_driver.ERRORS, RuntimeError):
            meta = {}
        outcome = await solve(surf, await widgets(surf), solver, meta.get("url", ""))
        emit("challenge", status="solver", **outcome)
        if outcome.get("solved"):
            return done("solved", **outcome)
    return done("timeout")
