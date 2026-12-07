"""Rote for reCAPTCHA v2 image challenges.

Reads the open challenge frame (prompt, grid size, tiles, which are selected, error banners), answers a 3x3 board on
the CPU when both image towers agree on every tile, and asks the solver otherwise (a numbered grid, ``vendor``
recaptcha). Tiles are clicked like a person at the hCaptcha pace. A board that says "click verify once there are none
left" replaces each clicked tile, so the board is solved again until nothing matches. Success is the host page's
``g-recaptcha-response`` token, never the DOM. The audio challenge is never used.
"""

import asyncio
import base64
import functools
import io
import os
import re
import time
import uuid
from urllib.parse import urlparse

from hutch import challenge as _challenge
from hutch import hcaptcha as _hc
from hutch import hcaptcha_fsm as _fsm
from hutch.vision import corpus

DESC = ".rc-imageselect-desc-wrapper"
TABLE = "table[class*='rc-imageselect-table-']"
TILE = "td.rc-imageselect-tile"
VERIFY = "#recaptcha-verify-button"
ERRORS = {"select-more": ".rc-imageselect-error-select-more", "dynamic-more": ".rc-imageselect-error-dynamic-more",
          "select-something": ".rc-imageselect-error-select-something",
          "incorrect": ".rc-imageselect-incorrect-response"}
TARGETS = {"Bicycle": r"bicycles?", "Bridge": r"bridges?", "Bus": r"bus(es)?", "Car": r"cars?",
           "Chimney": r"chimneys?", "Crosswalk": r"crosswalks?", "Hydrant": r"(fire )?hydrants?",
           "Motorcycle": r"motorcycles?", "Mountain": r"mountains?( or hills)?", "Palm": r"palm trees?",
           "Stairs": r"stairs", "Traffic Light": r"traffic lights?"}
PROBE = os.path.join(os.path.dirname(__file__), "recaptcha_probe.npz")
TOWERS = ("clip-b32", "openclip-b32-laion2b")
LOCAL = frozenset()
MARGIN = 0.1
ROOT = os.path.expanduser("~/.hutch/recaptcha/corpus")
_TAGS = re.compile(r"<[^>]+>")


def target(prompt):
    """The probe class a prompt asks for, or None (taxis, boats, tractors... go to the solver)."""
    m = re.search(r"\bwith\s+(?:an?\s+)?(.+?)(?:\.|$|\s+click|\s+if\s)", prompt or "", re.I)
    words = m.group(1).strip().lower() if m else ""
    return next((name for name, rx in TARGETS.items() if re.fullmatch(rx, words)), None)


async def find(surf):
    """The open image-challenge frame and its box in page coordinates, or ``(None, None)``."""
    return await _challenge._grid_box(surf)


async def _shown(dom, node):
    try:
        box = await dom.box(node)
    except Exception:
        return False
    return box["width"] > 0 and box["height"] > 0


async def read(surf, frame, outer):
    """One board: ``prompt``, ``rows``/``cols``, tile boxes and ``selected`` flags, tile ``srcs`` (to see dynamic
    replacements), ``dynamic``, visible ``errors``, the ``verify`` box and the frame ``image``. The grid size and the
    tiles come from the last visible table: while one board gives way to the next, both tables sit in the frame, and
    ``tables`` counts them."""
    dom = await _hc.dom_for(surf, frame, outer)
    page = {"prompt": "", "rows": 0, "cols": 0, "tiles": [], "selected": [], "srcs": [], "errors": [],
            "verify": None, "dynamic": False, "tables": 0}
    if node := await dom.query(DESC):
        page["prompt"] = " ".join(_TAGS.sub(" ", await dom.html(node[0])).split())
    tables = [node for node in await dom.query(TABLE, many=True) if await _shown(dom, node)]
    page["tables"], tiles = len(tables), []
    if tables:
        if size := re.search(r"rc-imageselect-table-(\d)(\d)", await dom.html(tables[-1])):
            page["rows"], page["cols"] = int(size.group(1)), int(size.group(2))
        tiles = (await dom.send("DOM.querySelectorAll", {"nodeId": tables[-1], "selector": TILE})).get("nodeIds") or []
    for node in tiles:
        html = await dom.html(node)
        page["tiles"].append(_hc._rect(await dom.box(node)))
        page["selected"].append("rc-imageselect-tileselected" in html)
        src = re.search(r'<img[^>]*\ssrc="([^"]*)"', html)
        page["srcs"].append(src.group(1) if src else "")
    for name, sel in ERRORS.items():
        if (node := await dom.query(sel)) and await _shown(dom, node[0]):
            page["errors"].append(name)
    if node := await dom.query(VERIFY):
        page["verify"] = _hc._rect(await dom.box(node[0]))
    page["dynamic"] = "none left" in page["prompt"].lower()
    page["image"] = await _hc._shot(surf, outer)
    return page


def _grid(page):
    xs = [t[0] for t in page["tiles"]] + [t[0] + t[2] for t in page["tiles"]]
    ys = [t[1] for t in page["tiles"]] + [t[1] + t[3] for t in page["tiles"]]
    return min(xs), min(ys), max(xs), max(ys)


def numbered(page):
    """The tile grid alone with each tile's number in its corner, 1..n row by row, for the solver."""
    from PIL import ImageDraw, ImageFont

    x0, y0, x1, y1 = _grid(page)
    img = page["image"].crop((x0, y0, x1, y1)).convert("RGB")
    draw, font = ImageDraw.Draw(img), ImageFont.load_default(size=13)
    for n, (x, y, _, _) in enumerate(page["tiles"], 1):
        label = str(n)
        draw.rectangle([x - x0, y - y0, x - x0 + draw.textlength(label, font=font) + 5, y - y0 + 15], fill=(0, 0, 0))
        draw.text((x - x0 + 2, y - y0), label, fill=(255, 255, 255), font=font)
    return img


@functools.cache
def _probes():
    import numpy as np

    data = np.load(PROBE)
    classes = [str(c) for c in data["classes"]]
    return classes, {t: (data[f"{t}:w"], data[f"{t}:b"]) for t in TOWERS}


def _local(page):
    """``{"cells": [...]}`` from the CPU for a 3x3 board whose target the probe knows, when both towers call every
    tile by at least ``MARGIN`` and agree; otherwise None. It answers a board only for a target in ``LOCAL``; for
    every other target it is recorded beside the solver's answer, so live boards decide what joins ``LOCAL``."""
    want = target(page["prompt"])
    if want is None or (page["rows"], page["cols"]) != (3, 3) or len(page["tiles"]) != 9:
        return None
    try:
        import numpy as np

        from hutch.vision import embed

        classes, probes = _probes()
        if not embed.ready(models=TOWERS):
            return None
        t = classes.index(want)
        crops = [page["image"].crop((x, y, x + w, y + h)) for x, y, w, h in page["tiles"]]
        votes = []
        for tower in TOWERS:
            w, b = probes[tower]
            z = embed.embedder(tower).images(crops) @ w + b
            p = np.exp(z - z.max(1, keepdims=True))
            p /= p.sum(1, keepdims=True)
            calls = []
            for row in p:
                top = int(row.argmax())
                gap = row[top] - np.partition(row, -2)[-2] if top == t else row[top] - row[t]
                calls.append(None if gap < MARGIN else top == t)
            votes.append(calls)
    except Exception:
        return None
    if None in votes[0] or votes[0] != votes[1]:
        return None
    return {"cells": [n for n, hit in enumerate(votes[0], 1) if hit]}


async def _fallback(solver, page, url):
    rows, cols = page["rows"] or 3, page["cols"] or 3
    task = {"kind": "image", "vendor": "recaptcha", "mode": "grid", "url": url, "image": _hc._png(numbered(page)),
            "prompt": page["prompt"], "instructions": page["prompt"], "cropped": True, "rows": rows, "cols": cols,
            "numbered": True}
    try:
        answer = await solver(task)
    except Exception as e:
        return None, f"solver failed: {e}"
    if not isinstance(answer, dict) or answer.get("error"):
        return None, (answer or {}).get("error", "no answer") if isinstance(answer, dict) else "no answer"
    cells = answer.get("cells")
    if not isinstance(cells, list) or not all(isinstance(c, int) and 1 <= c <= rows * cols for c in cells):
        return None, "answer out of range"
    return {"cells": sorted(set(cells))}, None


async def _token(surf):
    try:
        return bool(await surf.evaluate(
            "Array.from(document.querySelectorAll('[name=g-recaptcha-response], textarea[id^=g-recaptcha-response]'))"
            ".some(e => e.value && e.value.length > 20)"))
    except Exception:
        return None


async def _click(surf, pointer, outer, box, pacer, kind):
    x, y, w, h = box
    await pacer.hold(kind)
    await pointer.click(outer["x"] + x + w / 2, outer["y"] + y + h / 2, min(w, h))


async def _replaced(surf, frame, outer, page, cells, wait=8.0):
    """A dynamic board after its clicked tiles faded and new pictures arrived (their src changed and they are no
    longer marked selected); the last read when the wait runs out."""
    end, last = time.monotonic() + wait, page
    while time.monotonic() < end:
        await asyncio.sleep(0.7)
        try:
            last = await read(surf, frame, outer)
        except Exception:
            continue
        if len(last["srcs"]) == len(page["srcs"]) and all(
                last["srcs"][c - 1] != page["srcs"][c - 1] and not last["selected"][c - 1] for c in cells):
            await asyncio.sleep(0.6)
            return await read(surf, frame, outer)
    return last


async def _settled(surf, before, wait=12.0):
    """After Verify: ``gone`` (frame closed), ``next`` (a new board), ``error`` (a banner on the same board) or
    ``same``. A new board counts only once it stands alone and whole: one sized table holding rows times cols tiles. Taken
    any sooner, a 4x4 that followed a 4x4 was read as 32 tiles and its answer numbered past 16 (practice 3,
    2026-12-07)."""
    end = time.monotonic() + wait
    while time.monotonic() < end:
        await asyncio.sleep(0.7)
        frame, outer = await find(surf)
        if frame is None:
            return "gone", None, None, None
        try:
            page = await read(surf, frame, outer)
        except Exception:
            continue
        if page["prompt"] != before["prompt"] or page["srcs"] != before["srcs"]:
            if page["tables"] == 1 and page["rows"] * page["cols"] == len(page["tiles"]) > 0:
                return "next", frame, outer, page
            continue
        if page["errors"]:
            return "error", frame, outer, page
    return "same", None, None, None


def _origin(page_url):
    """``live`` for our own key on a page served from this machine, ``field`` anywhere else."""
    host = urlparse(page_url or "").hostname or ""
    return "live" if host != "accounts.hcaptcha.com" and _hc._origin(page_url) == "live" else "field"


def _record(root, session, served, outcome, page_url):
    origin, host = _origin(page_url), urlparse(page_url or "").hostname
    for step, rec in enumerate(served, 1):
        page = rec["page"]
        meta = {"id": f"{origin}-{session}-{step:02d}", "vendor": "recaptcha", "session": session, "step": step,
                "prompt": page["prompt"], "family": target(page["prompt"]), "type": "grid",
                "rows": page["rows"], "cols": page["cols"], "tiles": page["tiles"], "dynamic": page["dynamic"],
                "answer": rec["answer"], "source": rec["source"], "local": rec["local"], "outcome": outcome,
                "origin": origin, "host": host}
        corpus.write(meta, base64.b64decode(_hc._png(page["image"])), root)


async def solve(surf, pointer, solver, page_url="", *, boards=8, fallbacks=8, root=ROOT, record=True):
    """Clear the open reCAPTCHA image challenge. Returns ``{"solved", "boards", "local", "fallbacks", ...}``."""
    try:
        import PIL  # noqa: F401
    except ImportError:
        return {"solved": False, "reason": "vision extra not installed", "via": "recaptcha", "boards": 0,
                "local": 0, "fallbacks": 0}
    pacer = _fsm.Pacer(rng=getattr(pointer, "rng", None))
    session = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
    served, local, used, rounds = [], 0, 0, 0
    outcome = {"solved": False, "reason": "board budget exhausted"}
    frame, outer = await find(surf)
    page = None
    while rounds < boards:
        if frame is None:
            token = await _token(surf)
            outcome = ({"solved": True} if token else {"solved": False, "reason": "no challenge on screen",
                                                       "token": token})
            break
        rounds += 1
        if page is None:
            try:
                page = await read(surf, frame, outer)
            except Exception:
                outcome = {"solved": False, "reason": "challenge unreadable"}
                break
        if not page["tiles"]:
            outcome = {"solved": False, "reason": "no tiles on the board"}
            break
        rec = {"page": page, "answer": None, "source": "local", "local": None}
        served.append(rec)
        shadow = asyncio.ensure_future(asyncio.to_thread(_local, page))
        answer = await shadow if target(page["prompt"]) in LOCAL else None
        why = "no local answer and no fallback left"
        if answer is not None:
            local += 1
        elif solver and used < fallbacks:
            used += 1
            rec["source"] = "llm"
            answer, why = await _fallback(solver, page, page_url)
        else:
            rec["source"] = "none"
        rec["local"] = await shadow
        if answer is None:
            outcome = {"solved": False, "reason": why}
            break
        rec["answer"] = answer
        await surf.send("Page.bringToFront")
        want = set(answer["cells"])
        cells = [n for n in range(1, len(page["tiles"]) + 1)
                 if (n in want) != page["selected"][n - 1] and not (page["dynamic"] and n not in want)]
        for c in cells:
            await _click(surf, pointer, outer, page["tiles"][c - 1], pacer, "tile")
        if page["dynamic"] and cells:
            page = await _replaced(surf, frame, outer, page, cells)
            continue
        if not page["verify"]:
            outcome = {"solved": False, "reason": "no verify button"}
            break
        await asyncio.sleep(0.4)
        before = await read(surf, frame, outer)
        await _click(surf, pointer, outer, page["verify"], pacer, "btn")
        state, frame, outer, page = await _settled(surf, before)
        if state == "gone":
            token = await _hc_token_after(surf)
            outcome = {"solved": True} if token is not False else {"solved": False,
                                                                    "reason": "challenge closed without a token"}
            break
        if state == "same":
            frame, outer = await find(surf)
            page = None
    if record and served:
        _record(root, session, served, "pass" if outcome["solved"] else "unknown", page_url)
    return {**outcome, "via": "recaptcha", "boards": len(served), "local": local, "fallbacks": used}


async def _hc_token_after(surf, wait=4.0):
    end = time.monotonic() + wait
    token = await _token(surf)
    while token is False and time.monotonic() < end:
        await asyncio.sleep(0.5)
        token = await _token(surf)
    return token
