"""Import the gmxch hCaptcha capture set into a local corpus (internal evaluation only; it has no licence,
so it never ships and never leaves this machine).

    python bench/hcaptcha_import.py ~/.hutch/hcaptcha/raw/gmxch/dataset [--corpus DIR]

Reads ``by-challenge/*/*`` (pages from passed sessions only, so every stored answer is a strong label),
shifts page-coordinate answers into the 500x470 challenge view, and sets the canvas, example and tile
boxes the live reader takes from the frame DOM: fixed geometry here, except the example image, found in the
header pixels.
"""

import argparse
import glob
import json
import os
import sys

import numpy as np
from PIL import Image

from hutch import vision
from hutch.vision import corpus

TYPES = {"image_label_binary": "binary", "image_label_area_select": "area", "image_drag_drop": "drag"}


def _runs(mask):
    out, start = [], None
    for i, v in enumerate([*mask, False]):
        if v and start is None:
            start = i
        elif not v and start is not None:
            out.append((start, i - 1))
            start = None
    return out


def _box(span_x, span_y):
    return [int(span_x[0]), int(span_y[0]), int(span_x[1] - span_x[0] + 1), int(span_y[1] - span_y[0] + 1)]


CANVAS = [10, 130, 480, 330]
TILES = [[x, y, 120, 120] for y in (120, 250, 380) for x in (0, 130, 260)]


def example_box(rgb):
    """The example image inside the teal prompt header, found as the block of non-teal columns at its right."""
    a = rgb[5:100].astype(int)
    teal = (a[..., 0] < 40) & (abs(a[..., 1] - 130) < 30) & (abs(a[..., 2] - 140) < 30)
    cols = _runs(teal.mean(0) < 0.5)
    if not cols or cols[-1][1] - cols[-1][0] < 40:
        return None
    rows = _runs(teal[:, cols[-1][0]:cols[-1][1] + 1].mean(1) < 0.5)
    if not rows or rows[0][1] - rows[0][0] < 40:
        return None
    return _box(cols[-1], (rows[0][0] + 5, rows[0][1] + 5))


def answer(raw, bbox):
    dx, dy = (bbox["x"], bbox["y"]) if bbox else (0, 0)
    pt = lambda p: [round(p["x"] - dx), round(p["y"] - dy)]
    if "coordinates" in raw:
        return {"cells": sorted(r * 3 + c + 1 for r, c in (item["box_2d"] for item in raw["coordinates"]))}
    if "points" in raw:
        return {"points": [pt(p) for p in raw["points"]]}
    return {"drags": [pt(p["start_point"]) + pt(p["end_point"]) for p in raw["paths"]]}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("--corpus", default=corpus.ROOT)
    args = ap.parse_args(argv)
    done = 0
    for path in sorted(glob.glob(os.path.join(args.dataset, "by-challenge", "*", "*", "answer.json"))):
        src = os.path.dirname(path)
        with open(path) as f:
            raw = json.load(f)
        with open(os.path.join(src, "meta.json")) as f:
            info = json.load(f)
        prompt = open(os.path.join(src, "prompt.txt")).read().strip()
        view = os.path.join(src, "image_00.png")
        kind = TYPES[raw["request_type"]]
        rgb = np.asarray(Image.open(view).convert("RGB"))
        family = vision.route(prompt)
        corpus.write({
            "id": f"gmxch-{info['session_id']}-{info['step_index']:02d}",
            "session": info["session_id"], "step": info["step_index"], "prompt": prompt,
            "family": family["name"] if family else None, "type": kind,
            "canvas": None if kind == "binary" else CANVAS, "example": example_box(rgb),
            "tiles": TILES if kind == "binary" else None,
            "answer": answer(raw["answer"], raw["challenge_view_bbox"]),
            "source": "import", "confidence": None, "outcome": "pass", "origin": "gmxch",
            "llm_ms": info.get("ai_latency_ms"),
        }, open(view, "rb").read(), args.corpus)
        done += 1
    print(f"imported {done} pages into {args.corpus}", file=sys.stderr)


if __name__ == "__main__":
    main()
