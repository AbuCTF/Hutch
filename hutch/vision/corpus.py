"""The hCaptcha page corpus: one directory per challenge page, ``meta.json`` beside ``view.png``.

``meta.json`` keys: ``id``, ``session``, ``step``, ``prompt``, ``family``, ``type`` (binary | area | drag),
``canvas`` and ``example`` boxes, ``tiles`` (nine boxes on a binary page), ``answer``, ``source``
(local | llm | import), ``confidence``, ``outcome`` (pass | fail | unknown), ``origin``, ``hutch``.
Boxes are ``[x, y, w, h]`` and every coordinate is in ``view.png`` pixels. An answer is
``{"points": [[x, y]]}``, ``{"cells": [n]}`` (1-based, row-major) or ``{"drags": [[x1, y1, x2, y2]]}``.
"""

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
    return _matched((answer.get("drags") or [], gold["drags"]), (tol, end_tol))
