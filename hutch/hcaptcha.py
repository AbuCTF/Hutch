"""Clear an open hCaptcha challenge: read the page over DevTools, answer it locally, fall back to a solver.

Nothing runs inside the vendor frame. The prompt, tiles, canvas and buttons come from DOM reads
(``DOM.querySelector`` and box models) and the pixels from one clipped screenshot of the challenge frame.
Coordinates in a page dict are frame pixels, which are also the pixels of ``view``; the frame's owner box
turns them into page coordinates for the pointer. A challenge is a chain of pages (crumbs); each page is
answered by the local vision handler when its family trusts it, else by ``solver`` as an ``image`` task
(``mode`` grid | coordinates | drag) carrying the cropped view, the prompt and the family. Every page is
written to the corpus with the challenge's outcome so the bench keeps learning from live traffic.
"""

import asyncio
import base64
import contextlib
import io
import ipaddress
import logging
import os
import re
import time
import uuid
from urllib.parse import parse_qs, urlparse

from hutch import challenge as _challenge
from hutch import hcaptcha_fsm as _fsm
from hutch import human as _human
from hutch.vision import corpus

_log = logging.getLogger(__name__)
_warned_no_vision = False

FRAME = re.compile(r"hcaptcha\.com/captcha/v\d+/.*frame=challenge")
CHECKBOX_FRAME = re.compile(r"hcaptcha\.com/captcha/v\d+/.*frame=checkbox")
CHECKBOX = "#checkbox"
DEADLINE, CALL = 180.0, 10.0
LAB_SITEKEY = "cdf2245e-2014-4030-b622-7d0c8b70aade"
LAB_URL = f"https://accounts.hcaptcha.com/demo?sitekey={LAB_SITEKEY}"
PROMPT, TILE, CANVAS, SUBMIT, CRUMB = ".prompt-text", "div.task", "canvas", ".button-submit", ".Crumb"
_TAGS = re.compile(r"<[^>]+>")


class _Dom:
    """DOM reads inside one frame, with boxes in frame pixels. A frame with its own session is read through
    that session; a same-process frame (same-site embed) through the page's DOM, rooted at its content document."""

    def __init__(self, send, origin=None, owner=None):
        self.send, self.origin, self.owner, self._root = send, origin, owner, None

    async def root(self):
        if self._root is None:
            await self.send("DOM.enable")
            if self.owner is None:
                self._root = (await self.send("DOM.getDocument", {"depth": 0}))["root"]["nodeId"]
            else:
                await self.send("DOM.getDocument", {"depth": 0})
                node = (await self.send("DOM.describeNode", {"backendNodeId": self.owner, "depth": 1, "pierce": True}))["node"]
                doc = node["contentDocument"]["backendNodeId"]
                self._root = (await self.send("DOM.pushNodesByBackendIdsToFrontend", {"backendNodeIds": [doc]}))["nodeIds"][0]
        return self._root

    async def query(self, selector, *, many=False):
        root = await self.root()
        if many:
            return (await self.send("DOM.querySelectorAll", {"nodeId": root, "selector": selector})).get("nodeIds") or []
        node = (await self.send("DOM.querySelector", {"nodeId": root, "selector": selector})).get("nodeId")
        return [node] if node else []

    async def html(self, node):
        return (await self.send("DOM.getOuterHTML", {"nodeId": node})).get("outerHTML", "")

    async def box(self, node):
        box = await _challenge._quad_box(self.send, nodeId=node)
        if self.origin:
            box = {**box, "x": box["x"] - self.origin[0], "y": box["y"] - self.origin[1]}
        return box


async def frames(surf):
    """Every child frame: those with their own session first, then same-process ones with their URL fragment."""
    out = list(await surf.child_frames())
    seen = {f["id"] for f in out}
    try:
        tree = (await surf.send("Page.getFrameTree"))["frameTree"]
    except Exception:
        return out
    stack = list(tree.get("childFrames", []))
    while stack:
        node = stack.pop()
        frame = node["frame"]
        if frame["id"] not in seen:
            out.append({"id": frame["id"], "url": frame.get("url", "") + frame.get("urlFragment", ""), "local": True})
        stack += node.get("childFrames", [])
    return out


async def dom_for(surf, frame, outer):
    if frame.get("local"):
        owner = await surf.send("DOM.getFrameOwner", {"frameId": frame["id"]})
        return _Dom(surf.send, (outer["x"], outer["y"]), owner["backendNodeId"])
    return _Dom(await surf.frame_send(frame))


def _rect(box):
    return [round(box["x"]), round(box["y"]), round(box["width"]), round(box["height"])]


async def find(surf):
    """The on-screen challenge frame and its owner box in page coordinates, or ``(None, None)``."""
    for frame in await frames(surf):
        if not FRAME.search(frame.get("url", "")):
            continue
        try:
            owner = await surf.send("DOM.getFrameOwner", {"frameId": frame["id"]})
            box = await _challenge._quad_box(surf.send, backendNodeId=owner["backendNodeId"])
        except Exception:
            continue
        if box["width"] > 100 and box["height"] > 100 and box["x"] >= 0 and box["y"] >= 0:
            return frame, box
    return None, None


async def _boxes(surf):
    """Every challenge frame with its owner box, on screen or not."""
    out = []
    for frame in await frames(surf):
        if FRAME.search(frame.get("url", "")):
            try:
                owner = await surf.send("DOM.getFrameOwner", {"frameId": frame["id"]})
                out.append((frame, await _challenge._quad_box(surf.send, backendNodeId=owner["backendNodeId"])))
            except Exception:
                pass
    return out


async def _press_space(surf, rng):
    """Activate the focused checkbox from the keyboard, the way an assistive-technology user would."""
    key = {"key": " ", "code": "Space", "windowsVirtualKeyCode": 32, "text": " "}
    up = {"type": "keyUp", **{k: v for k, v in key.items() if k != "text"}}
    try:
        await surf.send("Input.dispatchKeyEvent", {"type": "keyDown", **key})
        await asyncio.sleep(rng.uniform(0.06, 0.14))
        await surf.send("Input.dispatchKeyEvent", up)
    except asyncio.CancelledError:
        try:
            await asyncio.wait_for(surf.send("Input.dispatchKeyEvent", up), 1)
        except Exception:
            pass
        raise


class _Hung(Exception):
    """A browser call on the checkbox path that did not come back within ``CALL`` seconds; carries its name."""


async def _within(call, aw):
    try:
        return await asyncio.wait_for(aw, CALL)
    except asyncio.TimeoutError:
        raise _Hung(call) from None


async def open_challenge(surf, pointer, wait=10.0, tries=2, trace=None, started=None):
    """Click the visible hCaptcha checkbox like a person and wait for its challenge frame; None if none opens.
    The checkbox is clicked again once when nothing opened; what it looked like each time goes to ``trace``, with
    ``t`` in seconds since ``started``. Each browser call here is bounded by ``CALL``."""
    started = started or time.monotonic()
    for frame in await _within("frames", frames(surf)):
        if not CHECKBOX_FRAME.search(frame.get("url", "")):
            continue
        for attempt in range(tries):
            try:
                owner = await surf.send("DOM.getFrameOwner", {"frameId": frame["id"]})
                outer = await _challenge._quad_box(surf.send, backendNodeId=owner["backendNodeId"])
                dom = await dom_for(surf, frame, outer)
                node = await dom.query(CHECKBOX)
                inner = await dom.box(node[0]) if node else {"x": 14, "y": outer["height"] / 2 - 14, "width": 28, "height": 28}
                attrs = (await dom.send("DOM.getAttributes", {"nodeId": node[0]})).get("attributes", []) if node else []
            except Exception:
                break
            if trace is not None:
                trace.append({"try": attempt, "path": "keyboard" if attempt else "pointer", "outer": _rect(outer), "found": bool(node),
                              "checked": dict(zip(attrs[::2], attrs[1::2])).get("aria-checked"),
                              "t": round(time.monotonic() - started, 1)})
            if outer["width"] < 50 or outer["y"] < 0:
                break
            x, y = _human.target_point({"x": outer["x"] + inner["x"], "y": outer["y"] + inner["y"],
                                        "width": inner["width"], "height": inner["height"]}, rng=pointer.rng)
            await _within("front", surf.send("Page.bringToFront"))
            await asyncio.sleep(pointer.rng.uniform(0.8, 1.8))
            if attempt:
                await _within("keyboard", _press_space(surf, pointer.rng))
            else:
                await _within("click", pointer.click(x, y, min(inner["width"], inner["height"])))
            end = time.monotonic() + wait
            while time.monotonic() < end:
                await asyncio.sleep(0.5)
                found = await _within("find", find(surf))
                if found[0] is not None:
                    return found
        return None
    return None


async def _shot(surf, outer):
    """The challenge frame as an image in frame pixels."""
    from PIL import Image

    shot = await surf.send("Page.captureScreenshot", {
        "format": "png", "captureBeyondViewport": False,
        "clip": {"x": outer["x"], "y": outer["y"], "width": outer["width"], "height": outer["height"], "scale": 1}})
    view = Image.open(io.BytesIO(base64.b64decode(shot["data"]))).convert("RGB")
    return view.resize((round(outer["width"]), round(outer["height"])))


async def burst(surf, outer, count=8, gap=0.5):
    """Frames of a scene that moves, ``gap`` seconds apart."""
    out = []
    for _ in range(count):
        out.append(await _shot(surf, outer))
        await asyncio.sleep(gap)
    return out


async def read(surf, frame, outer):
    """One challenge page: prompt, crumb count, tile and canvas boxes, submit button, and the view image."""
    dom = await dom_for(surf, frame, outer)
    page = {"prompt": "", "tiles": None, "canvas": None, "example": None, "submit": None, "crumbs": 0, "label": _fsm.OTHER}
    if node := await dom.query(PROMPT):
        page["prompt"] = " ".join(_TAGS.sub(" ", await dom.html(node[0])).split())
    tiles = await dom.query(TILE, many=True)
    if len(tiles) == 9:
        page["tiles"] = [_rect(await dom.box(n)) for n in tiles]
    if node := await dom.query(CANVAS):
        page["canvas"] = _rect(await dom.box(node[0]))
    if node := await dom.query(SUBMIT):
        page["submit"] = _rect(await dom.box(node[0]))
        page["label"] = await _button_label(dom, node[0])
    crumbs = await dom.query(CRUMB, many=True)
    page["crumbs"], page["crumb"] = len(crumbs), await _active_crumb(dom, crumbs)
    page["image"] = await _shot(surf, outer)
    page["canvas"] = page["canvas"] or _below_banner(page["image"])
    page["type"] = _kind(page)
    if "example" in page["prompt"].lower():
        from hutch.vision import cv
        page["example"] = cv.example(page["image"])
    return page


_WIDTH = re.compile(r"(?:^|;)\s*width:\s*([\d.]+)px")


async def _active_crumb(dom, nodes):
    """The 1-based index of the active breadcrumb, drawn 24 px wide against 8 px for the rest, or 0 when there are no
    crumbs or they are mid-transition (all one width for half a second)."""
    widths = []
    for node in nodes:
        attrs = _pairs((await dom.send("DOM.getAttributes", {"nodeId": node})).get("attributes", []))
        found = _WIDTH.search(attrs.get("style", ""))
        widths.append(float(found.group(1)) if found else 0.0)
    return widths.index(max(widths)) + 1 if widths and max(widths) > min(widths) else 0


async def read_stable(surf, frame, outer, tries=4):
    """:func:`read`, tried again when the frame redraws mid-read and a DOM node disappears."""
    for attempt in range(tries):
        try:
            return await read(surf, frame, outer)
        except Exception:
            if attempt == tries - 1:
                raise
            await asyncio.sleep(0.6)


def _pieceless(page):
    """A drag page whose movable pieces have not drawn yet: no "+ Move" pill anywhere."""
    from hutch.vision import cv
    return page["type"] == "drag" and not cv.badges(page["image"])


def _blank(page):
    """Whether the page has not drawn yet: a tile still on its loading placeholder (a small grey square on white), or
    a puzzle area of one shade inside its border (white, or grey behind a spinner). In the corpus a real tile keeps at
    most 76% of its pixels in one shade and a real puzzle area 91%; a placeholder tile 91% and an undrawn area 99%."""
    import numpy as np

    def share(x, y, w, h):
        a = np.asarray(page["image"].crop((x, y, x + max(w, 1), y + max(h, 1))).convert("L")) // 8
        return float(np.bincount(a.ravel(), minlength=32).max() / a.size)

    if page["tiles"]:
        return any(share(*t) >= 0.85 for t in page["tiles"])
    x, y, w, h = _below_banner(page["image"])
    return share(x + 12, y + 12, w - 24, h - 24) >= 0.98


_DRAG = re.compile(r"^\W*(please\s+)?(drag|move|place)\b", re.I)


def _below_banner(img, footer=85):
    """The puzzle area when the frame has no canvas element: everything between the banner and the footer."""
    from hutch.vision import cv
    box, _ = cv.header(img)
    top = box[1] + box[3] + 12 if box else 0
    return [0, top, img.width, max(img.height - top - footer, 1)]


def _kind(page):
    if page["tiles"]:
        return "binary"
    if _DRAG.match(page["prompt"]):
        return "drag"
    from hutch.vision import cv
    return "drag" if cv.badges(page["image"]) else "area"


def _local(page):
    try:
        from hutch.vision import skills
    except ImportError:
        return None
    return skills.solve(page)


def _anchors(page):
    """The canvas with lettered pieces and numbered drop targets, and their centres, or None."""
    try:
        from hutch.vision import skills
    except ImportError:
        return None
    return skills.anchors(page)


def _hatch(page):
    """The letter board as a hatch map with the same numbered drop targets, or None."""
    try:
        from hutch.vision import skills
    except ImportError:
        return None
    return skills.hatch_board(page)


_GATED = {"letter"}


def _raw(page):
    """The local handler's answer as the pick a solver's answer is checked against, or None. A family with a threshold
    sends its answer only at or above it: below, two candidates nearly tie (spiral: on 125 gold pages every wrong local
    pick is a wrong spiral, 3 at a cut of 0.3 and 1 at 0.5, so the cut is 0.5; Vision-4's cut replay, 2026-12-07). A
    handler in ``_GATED`` sends whatever it answers, because it answers
    only when both towers agree (letter: the same A-E letter and the same target, always with confidence 0). Any other
    family sends nothing. A page without a pick goes to the solver unchecked."""
    try:
        from hutch import vision
        from hutch.vision import skills
    except ImportError:
        return None
    family = vision.route(page["prompt"]) or {}
    got, cut = skills.answer(page), family.get("threshold")
    trusted = family.get("handler") in _GATED or cut is not None and got and got["confidence"] >= cut
    return got if got and trusted else None


def _png(img):
    out = io.BytesIO()
    img.save(out, "PNG")
    return base64.b64encode(out.getvalue()).decode()


def _inside(answer, size):
    """The answer with every coordinate inside the view, or None when any point falls outside it."""
    w, h = size
    for p in answer.get("points") or []:
        if not (len(p) == 2 and 0 <= p[0] <= w and 0 <= p[1] <= h):
            return None
    for d in answer.get("drags") or []:
        if not (len(d) == 4 and 0 <= d[0] <= w and 0 <= d[2] <= w and 0 <= d[1] <= h and 0 <= d[3] <= h):
            return None
    for c in answer.get("cells") or []:
        if not isinstance(c, int) or not 1 <= c <= 9:
            return None
    return answer if any(answer.get(k) for k in ("points", "drags", "cells")) else None


def _work_box(page):
    """The part of the view that holds the puzzle: the tile grid or the canvas, without banner and footer."""
    if page["tiles"]:
        xs = [t[0] for t in page["tiles"]] + [t[0] + t[2] for t in page["tiles"]]
        ys = [t[1] for t in page["tiles"]] + [t[1] + t[3] for t in page["tiles"]]
        return [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)]
    return page["canvas"]


def _shift(answer, dx, dy):
    out = dict(answer)
    if out.get("points"):
        out["points"] = [[p[0] + dx, p[1] + dy] for p in out["points"] if len(p) == 2]
    if out.get("drags"):
        out["drags"] = [[d[0] + dx, d[1] + dy, d[2] + dx, d[3] + dy] for d in out["drags"] if len(d) == 4]
    return out


async def _fallback(solver, page, fam, url, page_id=None):
    """Ask the solver with only the puzzle pixels: the prompt travels as text, so the banner and footer are not
    sent. ``image`` is the work area (answers come back in its pixels and are shifted to the view), ``example``
    the reference picture upscaled, when the page has one. A drag page whose pieces and drop targets are found goes
    with them lettered and numbered and their centres in ``anchors``, so the solver can answer by id, plus the
    local handler's pick (``local``) when :func:`_raw` gives one, for the solver to check its answer against. A letter
    page also carries ``hatch``: the same area as a hatch map with the same numbered targets, where faint hatched
    letters show solid. ``page_id`` names the corpus page this one is recorded as, so the solver's ledger row and
    the page join on one key."""
    mode = {"binary": "grid", "area": "coordinates", "drag": "drag"}[page["type"]]
    family = fam["name"] if fam else None
    x, y, w, h = _work_box(page)
    shown = page["image"].crop((x, y, x + w, y + h))
    note, marks, board = "", None, None
    if page.get("frames") and (fam or {}).get("trail", True):
        from hutch.vision import cv
        shown = cv.trail([f.crop((x, y, x + w, y + h)) for f in page["frames"]])[0]
        note = " Red rings mark every spot where something moved to over a few seconds (the bee's visits)."
    elif mode == "drag" and not page["tiles"] and (found := _anchors(page)):
        shown, pieces, targets = found
        marks = {"pieces": pieces, "targets": targets}
        if drags := (_raw(page) or {}).get("drags"):
            marks["local"] = [[a - x, b - y, c - x, d - y] for a, b, c, d in drags]
        board = _hatch(page)
    task = {"kind": "image", "mode": mode, "url": url, "image": _png(shown),
            "prompt": page["prompt"], "family": family, "cropped": True,
            "instructions": page["prompt"] or "Follow the instructions shown in the image.",
            "rows": 3 if mode == "grid" else None, "cols": 3 if mode == "grid" else None}
    if page_id:
        task["page_id"] = page_id
    if hint := (fam or {}).get("hint"):
        task["hint"] = hint + note
    if page["example"]:
        ex, ey, ew, eh = page["example"]
        task["example"] = _png(page["image"].crop((ex, ey, ex + ew, ey + eh)).resize((ew * 2, eh * 2)))
    if marks:
        task["anchors"] = marks
    if board:
        task["hatch"] = _png(board)
    answer = await solver(task) or {}
    return None if answer.get("error") else _inside(_shift(answer, x, y), page["image"].size)


def _pairs(attrs):
    return dict(zip(attrs[::2], attrs[1::2]))


async def _button_label(dom, node):
    """The submit button's label (text, title, aria-label) reduced to SKIP | NEXT | VERIFY | OTHER."""
    text = _TAGS.sub(" ", await dom.html(node))
    attrs = _pairs((await dom.send("DOM.getAttributes", {"nodeId": node})).get("attributes", []))
    return _fsm.label_of(text, attrs.get("title"), attrs.get("aria-label"))


async def _label(surf, frame, outer):
    """Re-read the submit button's label live, after an answer is placed; OTHER when it cannot be read."""
    try:
        dom = await dom_for(surf, frame, outer)
        node = await dom.query(SUBMIT)
        return await _button_label(dom, node[0]) if node else _fsm.OTHER
    except Exception:
        return _fsm.OTHER


async def _act(surf, pointer, outer, frame, page, answer, pacer, settle=0.8):
    """Place the answer at human pace (the Pacer absorbs move time into a >=1.25 s gap, since hCaptcha drops
    clicks under ~1 s apart), then press Submit ONLY when the FSM reports ANSWERED -- the button label flipped
    off Skip. A button still reading Skip means the clicks were dropped; we do not press it, because pressing a
    Skip button discards the panel. Returns True iff Submit was pressed (or there is no button to gate on)."""
    ox, oy = outer["x"], outer["y"]
    await surf.send("Page.bringToFront")
    for n in answer.get("cells") or []:
        x, y, w, h = page["tiles"][n - 1]
        await pacer.hold("tile")
        await pointer.click(ox + x + w / 2, oy + y + h / 2, min(w, h))
    for x, y in answer.get("points") or []:
        await pacer.hold("point")
        await pointer.click(ox + x, oy + y)
    for x1, y1, x2, y2 in answer.get("drags") or []:
        await pacer.hold("drag")
        await pointer.drag(ox + x1, oy + y1, ox + x2, oy + y2)
    if not page["submit"]:
        return True
    await asyncio.sleep(settle)
    obs = _fsm.Obs(challenge_frame=True, drawn=True, label=await _label(surf, frame, outer),
                   crumbs_n=page["crumbs"], crumb_k=page["crumbs"])
    if _fsm.next_action(_fsm.classify(obs)) != _fsm.SUBMIT:
        return False
    x, y, w, h = page["submit"]
    try:
        page["answered"] = await _shot(surf, outer)
    except Exception:
        pass
    await pacer.hold("btn")
    await pointer.click(ox + x + w / 2, oy + y + h / 2, min(w, h))
    return True


def _area(img, page):
    x, y, w, h = page["canvas"]
    return img.crop((x, y, x + w, y + h)).tobytes()


async def _settled(surf, before, wait=15.0):
    """After Submit: ``gone`` when the frame closed, ``next`` when a new page drew, else ``same``. Checking an answer
    can take ten seconds (a person's solve took 9.5 s from Verify to token), and the widget is not touched while it
    runs: a page read again too early is answered again, and a stray click cancels the challenge. A new page is a new
    prompt or a puzzle area unlike the one Submit was pressed on: the answer itself moves pieces and marks tiles, so
    the page as first read would look new straight away. A blank area is the answer still being checked (the frame
    sat white for 11 s before closing with a token on 2026-12-06) or the next page still drawing. The next panel of a
    multi-panel challenge opens on Next or Verify, and its active breadcrumb has moved on, so it is new at once. A page
    whose crumb has not moved and whose button reads Next or Verify is the old board with our answer still on it:
    after a wrong answer hCaptcha keeps that board under "Please try again" for a few seconds before drawing a new
    one, which starts on Skip (probes 14 to 16, 2026-12-07)."""
    end = time.monotonic() + wait
    shown = _area(before.get("answered") or before["image"], before)
    while time.monotonic() < end:
        await asyncio.sleep(0.6)
        frame, outer = await find(surf)
        if frame is None:
            return "gone"
        try:
            page = await asyncio.wait_for(read(surf, frame, outer), 4)
        except Exception:
            continue
        if _blank(page):
            continue
        if page.get("crumb", 0) > before.get("crumb", 0):
            return "next"
        if page["label"] in (_fsm.NEXT, _fsm.VERIFY):
            continue
        if page["prompt"] != before["prompt"] or _area(page["image"], before) != shown:
            return "next"
    return "same"


async def _token(surf):
    """Whether the host page's ``h-captcha-response`` field holds a token; None when it cannot be read."""
    try:
        return bool(await surf.evaluate("Array.from(document.querySelectorAll('[name=h-captcha-response]'))"
                                        ".some(e => e.value && e.value.length > 20)"))
    except Exception:
        return None


async def _token_after_close(surf, wait=4.0):
    """The host page's token state after the challenge frame closed; the field fills a moment after the close."""
    end = time.monotonic() + wait
    token = await _token(surf)
    while token is False and time.monotonic() < end:
        await asyncio.sleep(0.5)
        token = await _token(surf)
    return token


def _origin(page_url):
    """``live`` for our lab: hCaptcha's demo page with our sitekey, or a page served from this machine. ``field``
    anywhere else, so a site's real challenge is kept apart (its own id prefix, its host noted) and benches never
    send it to a model as lab data."""
    parts = urlparse(page_url or "")
    host = parts.hostname or ""
    with contextlib.suppress(ValueError):
        if ipaddress.ip_address(host).is_loopback:
            return "live"
    if host == "localhost" or host.endswith(".localhost"):
        return "live"
    lab = host == "accounts.hcaptcha.com" and parts.path.startswith("/demo")
    return "live" if lab and parse_qs(parts.query).get("sitekey") == [LAB_SITEKEY] else "field"


def _record(root, session, served, outcome, page_url=""):
    origin, host = _origin(page_url), urlparse(page_url or "").hostname
    for step, rec in enumerate(served, 1):
        page, answer, source, family = rec["page"], rec["answer"], rec["source"], rec["family"]
        meta = {"id": f"{origin}-{session}-{step:02d}", "session": session, "step": step, "prompt": page["prompt"],
                "family": family, "type": page["type"], "canvas": page["canvas"], "example": page["example"],
                "tiles": page["tiles"], "answer": answer, "source": source, "outcome": outcome,
                "origin": origin, "host": host}
        path = corpus.write(meta, base64.b64decode(_png(page["image"])), root)
        for n, frame in enumerate(page.get("frames") or []):
            os.makedirs(f"{path}/frames", exist_ok=True)
            frame.save(f"{path}/frames/{n:02d}.png")


async def solve(surf, pointer, solver, page_url="", *, pages=6, fallbacks=6, root=corpus.ROOT, record=True):
    """Clear the open hCaptcha challenge. Returns ``{"solved", "pages", "local", "fallbacks", ...}``. A solve that
    runs past ``DEADLINE``, or a browser call on the checkbox path that hangs past ``CALL``, comes back unsolved with
    reason ``deadline``, the ``phase`` it was in and, for a hung call, its name, keeping the pages it read. 180 s is
    above the slowest of 185 probe widgets (105 s) and past a challenge's 1 to 2 minute life; probe 19 run 1, the
    186th, hung 9 minutes on the checkbox path (2026-12-07)."""
    where = {"phase": "find", "started": time.monotonic()}
    try:
        return await asyncio.wait_for(_solve(surf, pointer, solver, page_url, pages, fallbacks, root, record, where),
                                      DEADLINE)
    except (asyncio.TimeoutError, _Hung) as e:
        hung = isinstance(e, _Hung)
        if not hung and time.monotonic() - where["started"] < DEADLINE:
            raise
        if record and where.get("served"):
            _record(root, where["session"], where["served"], "unknown", page_url)
        return {"solved": False, "reason": "deadline", "phase": where["phase"], **({"call": e.args[0]} if hung else {}),
                "via": "hcaptcha", "pages": len(where.get("history", [])), "local": where.get("local", 0),
                "fallbacks": where.get("fallbacks", 0), "fallbacks_by_family": dict(where.get("by_family", {})),
                "timing": list(where.get("timing", []))}


async def _solve(surf, pointer, solver, page_url, pages, fallbacks, root, record, where):
    def at():
        return round(time.monotonic() - where["started"], 1)

    try:
        import numpy  # noqa: F401
        import PIL  # noqa: F401
    except ImportError:
        global _warned_no_vision
        if not _warned_no_vision:
            _log.warning("hcaptcha: local vision solver unavailable -- install the 'vision' extra "
                         "(numpy, pillow, onnxruntime); challenges fall back to the cloud solver")
            _warned_no_vision = True
        return {"solved": False, "reason": "vision extra not installed", "via": "hcaptcha", "pages": 0,
                "local": 0, "fallbacks": 0, "fallbacks_by_family": {}}
    from hutch import vision

    history, used, local, trace, timing = [], 0, 0, [], []
    served, by_family = [], {}
    pacer = _fsm.Pacer(rng=getattr(pointer, "rng", None))
    session = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
    where.update(session=session, served=served, history=history, by_family=by_family, timing=timing)
    outcome = {"solved": False, "reason": "page budget exhausted"}
    for _ in range(pages):
        where["phase"] = "find"
        frame, outer = await _within("find", find(surf))
        if frame is None and not history:
            where["phase"] = "open"
            frame, outer = (await open_challenge(surf, pointer, trace=trace, started=where["started"])) or (None, None)
        if frame is None:
            outcome = {"solved": bool(history), "reason": "no challenge on screen"}
            if not history:
                where["phase"] = "no-challenge"
                token = await _within("token", _token(surf))
                steps = {"token": at()}
                if token:
                    outcome = {"solved": True, "reason": "passed passively"}
                elif trace:
                    outcome["checkbox"] = trace
                    outcome["token"] = token
                    outcome["frames"] = [(f["url"][-40:], _rect(b)) for f, b in await _within("frames", _boxes(surf))]
                    steps["frames"] = at()
                    if record:
                        x, y, w, h = trace[0]["outer"]
                        pad = {"x": max(x - 20, 0), "y": max(y - 20, 0), "width": w + 40, "height": h + 40}
                        os.makedirs(root, exist_ok=True)
                        _shot_png = await _within("screenshot", _shot(surf, pad))
                        _shot_png.save(os.path.join(root, f"diag-{session}.png"))
                        outcome["diag"] = f"diag-{session}.png"
                        steps["diag"] = at()
                    outcome["steps"] = steps
            break
        where["phase"] = "read"
        mark = time.monotonic()
        try:
            page = await read_stable(surf, frame, outer)
        except Exception:
            outcome = {"solved": False, "reason": "challenge page unreadable"}
            break
        for attempt in range(8):
            if not _blank(page) and not (attempt < 5 and _pieceless(page)):
                break
            await asyncio.sleep(0.7)
            page = await read_stable(surf, frame, outer)
        else:
            outcome = ({"solved": True} if history and await _token(surf) else
                       {"solved": False, "reason": "challenge never drew"})
            break
        rec = {"page": page, "answer": None, "source": None, "family": None}
        served.append(rec)
        fam = vision.route(page["prompt"])
        family = fam["name"] if fam else None
        rec["family"] = family
        if fam and fam.get("animated"):
            page["frames"] = await burst(surf, outer, *fam.get("burst", ()))
        where["phase"] = "answer"
        answer = _local(page)
        source = "local"
        step = {"read": round(time.monotonic() - mark, 1)}
        mark = time.monotonic()
        if answer:
            answer = _inside(answer, page["image"].size)
        if not answer:
            source = "llm"
            if not solver or used >= fallbacks:
                outcome = {"solved": False, "reason": "no local answer and no fallback left"}
                rec["source"] = "none"
                break
            used += 1
            where["fallbacks"] = used
            by_family[family] = by_family.get(family, 0) + 1
            page_id = f"{_origin(page_url)}-{session}-{len(served):02d}" if record else None
            answer = await _fallback(solver, page, fam, page_url, page_id)
            if not answer:
                outcome = {"solved": False, "reason": "solver gave no usable answer"}
                history.append((page, {}, "llm", family))
                rec["answer"], rec["source"] = {}, "llm"
                break
        local += source == "local"
        where["local"] = local
        rec["answer"], rec["source"] = {k: v for k, v in answer.items() if k != "confidence"}, source
        history.append((page, rec["answer"], source, family))
        step["answer"] = round(time.monotonic() - mark, 1)
        where["phase"] = "act"
        mark = time.monotonic()
        pressed = await _act(surf, pointer, outer, frame, page, answer, pacer)
        step["act"] = round(time.monotonic() - mark, 1)
        if not pressed:
            outcome = {"solved": False, "reason": "answer did not register; button stayed Skip"}
            timing.append(step)
            break
        where["phase"] = "settle"
        mark = time.monotonic()
        state = await _settled(surf, page)
        step["settle"] = round(time.monotonic() - mark, 1)
        timing.append(step)
        if state == "gone":
            where["phase"] = "close"
            token = await _token_after_close(surf)
            outcome = ({"solved": True} if token is not False else
                        {"solved": False, "reason": "challenge closed without a token"})
            break
    if record and served:
        _record(root, session, served, "pass" if outcome["solved"] else "unknown", page_url)
    return {**outcome, "via": "hcaptcha", "pages": len(history), "local": local, "fallbacks": used,
            "fallbacks_by_family": by_family, "timing": timing}
