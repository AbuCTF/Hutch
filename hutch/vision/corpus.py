"""The hCaptcha page corpus: one directory per challenge page, ``meta.json`` beside ``view.png``.

``meta.json`` keys: ``id``, ``session``, ``step``, ``prompt``, ``family``, ``type`` (binary | area | drag),
``canvas`` and ``example`` boxes, ``tiles`` (nine boxes on a binary page), ``answer``, ``source``
(local | llm | import), ``confidence``, ``outcome`` (pass | fail | unknown), ``origin``, ``hutch``.
Boxes are ``[x, y, w, h]`` and every coordinate is in ``view.png`` pixels. An answer is
``{"points": [[x, y]]}``, ``{"cells": [n]}`` (1-based, row-major) or ``{"drags": [[x1, y1, x2, y2]]}``.
"""

import hashlib
import itertools
import json
import math
import os

import hutch

ROOT = os.path.expanduser("~/.hutch/hcaptcha/corpus")


def write(meta, view_png, root=ROOT):
    """Store one page; returns its directory."""
    path = os.path.join(root, meta["id"])
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "view.png"), "wb") as f:
        f.write(view_png)
    with open(os.path.join(path, "meta.json"), "w") as f:
        json.dump({"hutch": hutch.__version__, **meta}, f, indent=1)
    return path


def pages(root=ROOT):
    """Every stored page's meta, with ``dir`` set to its directory."""
    for name in sorted(os.listdir(root)):
        meta = os.path.join(root, name, "meta.json")
        if os.path.isfile(meta):
            with open(meta) as f:
                yield {**json.load(f), "dir": os.path.dirname(meta)}


def _matched(pairs, tols):
    """True when the pairs can be matched one to one, each pair within its tolerances."""
    pred, gold = pairs
    if len(pred) != len(gold):
        return False
    return any(all(all(math.dist(p[i:i + 2], g[i:i + 2]) <= t for i, t in zip((0, 2), tols))
                   for p, g in zip(perm, gold))
               for perm in itertools.permutations(pred))


def label(page_dir, gold):
    """Attach a reviewed ``gold`` answer to a stored page; it outranks the recorded ``answer`` when benching.
    ``gold`` may use ``boxes`` (``[x, y, w, h]``, one click inside each) besides the answer keys."""
    path = os.path.join(page_dir, "meta.json")
    with open(path) as f:
        meta = json.load(f)
    meta["gold"] = gold
    with open(path, "w") as f:
        json.dump(meta, f, indent=1)


def _in_boxes(points, boxes):
    """True when the points can be matched one to one to the boxes, each point inside its box."""
    if len(points) != len(boxes):
        return False
    return any(all(b[0] <= p[0] <= b[0] + b[2] and b[1] <= p[1] <= b[1] + b[3] for p, b in zip(perm, boxes))
               for perm in itertools.permutations(points))


def correct(answer, gold, tol=30, end_tol=20):
    """Does ``answer`` solve the page ``gold`` solves? Points within ``tol`` (or inside the gold ``boxes``); a
    drag must pick up within ``tol`` of the gold start and drop within ``end_tol`` of the gold end."""
    if not answer:
        return False
    if "cells" in gold:
        return sorted(answer.get("cells") or []) == sorted(gold["cells"])
    if "boxes" in gold:
        return _in_boxes(answer.get("points") or [], gold["boxes"])
    if "points" in gold:
        return _matched((answer.get("points") or [], gold["points"]), (tol,))
    if "drags" in gold:
        return _matched((answer.get("drags") or [], gold["drags"]), (tol, end_tol))
    return False


def truth(page, weak=True):
    """The page's label: its reviewed ``gold``, else (when ``weak``) the recorded answer of a session that passed,
    else None. A pass says every page of the session was accepted, which is a weaker oracle than a review."""
    if page.get("gold"):
        return page["gold"]
    answer = page.get("answer") or {}
    if weak and page.get("outcome") == "pass" and any(answer.get(k) for k in ("points", "cells", "drags")):
        return answer
    return None


def _work_box(page):
    if page.get("tiles"):
        xs = [t[0] for t in page["tiles"]] + [t[0] + t[2] for t in page["tiles"]]
        ys = [t[1] for t in page["tiles"]] + [t[1] + t[3] for t in page["tiles"]]
        return min(xs), min(ys), max(xs), max(ys)
    x, y, w, h = page["canvas"]
    return x, y, x + w, y + h


def puzzle(page):
    """The puzzle area below the banner as a grey array, from ``view.png`` or else the first frame that drew; None
    when every picture of the page is flat or has a flat tile (it was captured before the challenge drew, so it
    cannot be labelled)."""
    import glob

    import numpy as np
    from PIL import Image

    from hutch.vision import cv
    x0, y0, x1, y1 = _work_box(page)
    for path in [os.path.join(page["dir"], "view.png")] + sorted(glob.glob(os.path.join(page["dir"], "frames", "*.png"))):
        img = Image.open(path).convert("RGB")
        box, _ = cv.header(img)
        top = max(y0, box[1] + box[3] + 8) if box else y0
        grey = img.convert("L")
        a = np.asarray(grey.crop((x0, top, x1, max(y1, top))), np.int16)
        tiles = [np.asarray(grey.crop((x, y, x + w, y + h)), float).std() for x, y, w, h in page.get("tiles") or []]
        if a.size and a.std() >= 4 and min(tiles, default=4) >= 4:
            return a
    return None


def dhash(page, size=16):
    """A difference hash of the puzzle area, so a picture hCaptcha serves twice is recognised; None when blank."""
    import numpy as np
    from PIL import Image
    a = puzzle(page)
    if a is None:
        return None
    a = np.asarray(Image.fromarray(a.astype(np.uint8)).resize((size + 1, size)), np.int16)
    return (a[:, 1:] > a[:, :-1]).flatten()


def splits(pages, held=3, near=28):
    """``{page id: "calib" | "held"}``. A session never straddles the split, and pages whose pictures nearly match
    (dhash distance <= ``near`` of 256 bits) go with each other, so a held-out page was never seen while
    calibrating. About one group in ``held`` is held out, chosen by a hash of its sessions."""
    pages = list(pages)
    parent = list(range(len(pages)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first, hashes = {}, [dhash(p) for p in pages]
    for i, page in enumerate(pages):
        j = first.setdefault(page.get("session") or page["id"], i)
        parent[root(i)] = root(j)
        for k in range(i):
            if hashes[i] is not None and hashes[k] is not None and int((hashes[i] != hashes[k]).sum()) <= near:
                parent[root(i)] = root(k)
    groups = {}
    for i, page in enumerate(pages):
        groups.setdefault(root(i), []).append(page.get("session") or page["id"])
    out = {}
    for i, page in enumerate(pages):
        key = ",".join(sorted(set(groups[root(i)])))
        out[page["id"]] = "held" if int(hashlib.sha1(key.encode()).hexdigest(), 16) % held == 0 else "calib"
    return out
