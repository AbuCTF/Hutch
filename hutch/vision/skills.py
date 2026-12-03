"""Family handlers: ``(page, family) -> answer`` with a ``confidence`` in [0, 1], or None to fall back.

A page is its corpus meta plus, live, an ``image`` (the challenge view as a PIL image); offline the view is
read from ``dir``. :func:`solve` applies the family's ``threshold`` so a low-confidence page goes to the
fallback instead of being guessed.
"""

import glob

import numpy as np
from PIL import Image

from hutch import vision
from hutch.vision import cv, embed


def view(page):
    return page.get("image") or Image.open(f"{page['dir']}/view.png").convert("RGB")


def frames(page):
    """The animation burst: live, the captured frames; offline, the page's ``frames/`` directory."""
    if page.get("frames") or not page.get("dir"):
        return page.get("frames")
    paths = sorted(glob.glob(f"{page['dir']}/frames/*.png"))
    return [Image.open(p).convert("RGB") for p in paths] or None


def cells(page, img):
    """The page's tiles in view pixels: the DOM tiles of a binary page, else a photo grid on its canvas."""
    if page.get("tiles"):
        return page["tiles"]
    x, y, w, h = page["canvas"]
    found = cv.grid(img.crop((x, y, x + w, y + h)))
    return [[cx + x, cy + y, cw, ch] for cx, cy, cw, ch in found] if found else None


def labels(page, family):
    """Zero-shot: a tile is chosen when its probability mass on the family's positive labels passes 1/2.
    Confidence is the smallest distance from 1/2 over all tiles, doubled, and 0 when the count is off."""
    img = view(page)
    boxes = cells(page, img)
    if not boxes:
        return None
    pos, neg = family["positive"], family["negative"]
    e = embed.embedder()
    logits = 100 * e.images([img.crop((x, y, x + w, y + h)) for x, y, w, h in boxes]) @ e.texts(pos + neg).T
    probs = np.exp(logits - logits.max(1, keepdims=True))
    p = (probs[:, :len(pos)].sum(1) / probs.sum(1))
    chosen = [i for i, v in enumerate(p) if v > 0.5]
    k = vision.count(page["prompt"], family)
    confidence = float(np.min(np.abs(p - 0.5)) * 2) if chosen and (k is None or len(chosen) == k) else 0.0
    if page.get("tiles"):
        return {"cells": [i + 1 for i in chosen], "confidence": confidence}
    return {"points": [[boxes[i][0] + boxes[i][2] / 2, boxes[i][1] + boxes[i][3] / 2] for i in chosen],
            "confidence": confidence}


def untouched(page, family, margin=14):
    """Animated 'the flower the bee never lands on': flowers are the static coloured blobs of the median frame,
    the bee is what moves. Answers only when exactly one of at least three flowers was never visited."""
    burst = frames(page)
    if not burst:
        return None
    x, y, w, h = page["canvas"]
    crops = [f.crop((x, y, x + w, y + h)) for f in burst]
    flowers = cv.blobs(Image.fromarray(np.median(np.stack([np.asarray(c) for c in crops]), axis=0).astype("uint8")))
    spots = [s for frame in cv.motion(crops) for s in frame]
    seen = [b for b in flowers if any(b[0] - margin <= sx <= b[0] + b[2] + margin
                                      and b[1] - margin <= sy <= b[1] + b[3] + margin for sx, sy in spots)]
    left = [b for b in flowers if b not in seen]
    if len(flowers) < 3 or len(left) != 1 or not seen:
        return None
    bx, by, bw, bh = left[0]
    return {"points": [[x + bx + bw / 2, y + by + bh * 0.35]], "confidence": 0.9}


HANDLERS = {"labels": labels, "untouched": untouched}


def answer(page):
    """The handler's raw answer, ignoring the threshold (for calibration)."""
    family = vision.route(page["prompt"])
    handler = family and HANDLERS.get(family["handler"])
    return handler(page, family) if handler and (handler is untouched or embed.ready()) else None


def solve(page):
    """A local answer the family trusts, or None for the fallback."""
    family = vision.route(page["prompt"])
    got = answer(page)
    return got if got and got["confidence"] >= family.get("threshold", 1.0) else None
