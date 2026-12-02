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
import io
import re
import time
import uuid

from hutch import challenge as _challenge
from hutch.vision import corpus

FRAME = re.compile(r"hcaptcha\.com/captcha/v\d+/.*frame=challenge")
PROMPT, TILE, CANVAS, SUBMIT, CRUMB = ".prompt-text", "div.task", "canvas", ".button-submit", ".Crumb"
_TAGS = re.compile(r"<[^>]+>")


async def _query(send, selector, *, many=False):
    root = (await send("DOM.getDocument", {"depth": 0}))["root"]["nodeId"]
    if many:
        return (await send("DOM.querySelectorAll", {"nodeId": root, "selector": selector})).get("nodeIds") or []
    node = (await send("DOM.querySelector", {"nodeId": root, "selector": selector})).get("nodeId")
    return [node] if node else []


def _rect(box):
    return [round(box["x"]), round(box["y"]), round(box["width"]), round(box["height"])]


async def find(surf):
    """The on-screen challenge frame and its owner box in page coordinates, or ``(None, None)``."""
    for frame in await surf.child_frames():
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


async def read(surf, frame, outer):
    """One challenge page: prompt, crumb count, tile and canvas boxes, submit button, and the view image."""
    from PIL import Image

    send = await surf.frame_send(frame)
    await send("DOM.enable")
    page = {"prompt": "", "tiles": None, "canvas": None, "example": None, "submit": None, "crumbs": 0}
    if node := await _query(send, PROMPT):
        html = (await send("DOM.getOuterHTML", {"nodeId": node[0]})).get("outerHTML", "")
        page["prompt"] = " ".join(_TAGS.sub(" ", html).split())
    tiles = await _query(send, TILE, many=True)
    if len(tiles) == 9:
        page["tiles"] = [_rect(await _challenge._quad_box(send, nodeId=n)) for n in tiles]
    if node := await _query(send, CANVAS):
        page["canvas"] = _rect(await _challenge._quad_box(send, nodeId=node[0]))
    if node := await _query(send, SUBMIT):
        page["submit"] = _rect(await _challenge._quad_box(send, nodeId=node[0]))
    page["crumbs"] = len(await _query(send, CRUMB, many=True))
    shot = await surf.send("Page.captureScreenshot", {
        "format": "png", "captureBeyondViewport": False,
        "clip": {"x": outer["x"], "y": outer["y"], "width": outer["width"], "height": outer["height"], "scale": 1}})
    view = Image.open(io.BytesIO(base64.b64decode(shot["data"]))).convert("RGB")
    page["image"] = view.resize((round(outer["width"]), round(outer["height"])))
    page["canvas"] = page["canvas"] or [0, 0, *page["image"].size]
    page["type"] = _kind(page)
    return page


def _kind(page):
    if page["tiles"]:
        return "binary"
    from hutch.vision import cv
    return "drag" if cv.badges(page["image"]) else "area"


def _local(page):
    try:
        from hutch.vision import skills
    except ImportError:
        return None
    return skills.solve(page)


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


async def _fallback(solver, page, family, url):
    mode = {"binary": "grid", "area": "coordinates", "drag": "drag"}[page["type"]]
    task = {"kind": "image", "mode": mode, "url": url, "image": _png(page["image"]), "prompt": page["prompt"],
            "family": family, "instructions": page["prompt"] or "Follow the instructions shown in the image.",
            "rows": 3 if mode == "grid" else None, "cols": 3 if mode == "grid" else None}
    answer = await solver(task) or {}
    return None if answer.get("error") else _inside(answer, page["image"].size)


async def _act(surf, pointer, outer, page, answer):
    ox, oy = outer["x"], outer["y"]
    await surf.send("Page.bringToFront")
    for n in answer.get("cells") or []:
        x, y, w, h = page["tiles"][n - 1]
        await pointer.click(ox + x + w / 2, oy + y + h / 2, min(w, h))
        await asyncio.sleep(0.3)
    for x, y in answer.get("points") or []:
        await pointer.click(ox + x, oy + y)
        await asyncio.sleep(0.4)
    for x1, y1, x2, y2 in answer.get("drags") or []:
        await pointer.drag(ox + x1, oy + y1, ox + x2, oy + y2)
        await asyncio.sleep(0.5)
    if page["submit"]:
        x, y, w, h = page["submit"]
        await pointer.click(ox + x + w / 2, oy + y + h / 2, min(w, h))


async def _settled(surf, before, wait=6.0):
    """After Submit: ``gone`` when the frame closed, ``next`` when a new page drew, else ``same``."""
    end = time.monotonic() + wait
    while time.monotonic() < end:
        await asyncio.sleep(0.6)
        frame, outer = await find(surf)
        if frame is None:
            return "gone"
        try:
            page = await read(surf, frame, outer)
        except Exception:
            continue
        if page["prompt"] != before["prompt"] or page["image"].tobytes() != before["image"].tobytes():
            return "next"
    return "same"


def _record(root, session, history, outcome):
    for step, (page, answer, source, family) in enumerate(history, 1):
        meta = {"id": f"live-{session}-{step:02d}", "session": session, "step": step, "prompt": page["prompt"],
                "family": family, "type": page["type"], "canvas": page["canvas"], "example": page["example"],
                "tiles": page["tiles"], "answer": answer, "source": source, "outcome": outcome,
                "origin": "live"}
        corpus.write(meta, base64.b64decode(_png(page["image"])), root)


async def solve(surf, pointer, solver, page_url="", *, pages=6, fallbacks=2, root=corpus.ROOT, record=True):
    """Clear the open hCaptcha challenge. Returns ``{"solved", "pages", "local", "fallbacks", ...}``."""
    from hutch import vision

    history, used, local = [], 0, 0
    session = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
    outcome = {"solved": False, "reason": "page budget exhausted"}
    for _ in range(pages):
        frame, outer = await find(surf)
        if frame is None:
            outcome = {"solved": bool(history), "reason": "no challenge on screen"}
            break
        page = await read(surf, frame, outer)
        fam = vision.route(page["prompt"])
        family = fam["name"] if fam else None
        answer = _local(page) if fam else None
        source = "local"
        if answer:
            answer = _inside(answer, page["image"].size)
        if not answer:
            source = "llm"
            if not solver or used >= fallbacks:
                outcome = {"solved": False, "reason": "no local answer and no fallback left"}
                break
            used += 1
            answer = await _fallback(solver, page, family, page_url)
            if not answer:
                outcome = {"solved": False, "reason": "solver gave no usable answer"}
                break
        local += source == "local"
        history.append((page, {k: v for k, v in answer.items() if k != "confidence"}, source, family))
        await _act(surf, pointer, outer, page, answer)
        state = await _settled(surf, page)
        if state == "gone":
            outcome = {"solved": True}
            break
    if record and history:
        _record(root, session, history, "pass" if outcome["solved"] else "unknown")
    return {**outcome, "via": "hcaptcha", "pages": len(history), "local": local, "fallbacks": used}
