"""Family handlers: ``(page, family) -> answer`` with a ``confidence`` in [0, 1], or None to fall back.

A page is its corpus meta plus, live, an ``image`` (the challenge view as a PIL image); offline the view is
read from ``dir``. :func:`solve` applies the family's ``threshold`` so a low-confidence page goes to the
fallback instead of being guessed.
"""

import glob
import os
import re

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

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


def cells(page, img, split=None):
    """The page's tiles in view pixels: the DOM tiles of a binary page, else a photo grid on its canvas (or below its
    banner), found by ``split`` (default :func:`cv.grid`)."""
    if page.get("tiles"):
        return page["tiles"]
    split = split or cv.grid
    x, y, w, h = page["canvas"]
    canvas = img.crop((x, y, x + w, y + h))
    found, ox, oy = split(canvas), 0, 0
    banner = None if found else cv.header(canvas)[0]
    if banner:
        ox, oy = 12, banner[1] + banner[3] + 26
        found = split(canvas.crop((ox, oy, w - 12, h - 12)))
    return [[cx + x + ox, cy + y + oy, cw, ch] for cx, cy, cw, ch in found] if found else None


def _log_odds(e, crops, labels, positives):
    logits = 100 * (e.images(crops) @ e.texts(labels).T).astype(np.float64)
    p = np.exp(logits - logits.max(1, keepdims=True))
    yes = np.clip(p[:, :positives].sum(1) / p.sum(1), 1e-12, 1 - 1e-12)
    return np.log(yes / (1 - yes))


def labels(page, family):
    """Zero-shot over independently trained towers: a tile is chosen by a tower when the log-odds of its probability
    mass on the family's positive labels pass that tower's cut (``cuts`` in families.json, fitted on reviewed pages).
    Confidence is 1 when every tower chooses the same tiles and the count fits, else 0. A family with ``cells``
    answers only when the grid splits into exactly that many tiles; when the whole-board split does not, each row and
    then each column is split on its own (:func:`cv.bands`), the first that fits winning."""
    img = view(page)
    boxes, n = cells(page, img), family.get("cells")
    for axis in (0, 1):
        if not n or len(boxes or []) == n:
            break
        boxes = cells(page, img, lambda canvas: cv.bands(canvas, axis))
    if not boxes or len(boxes) != family.get("cells", len(boxes)):
        return None
    crops = [img.crop((x, y, x + w, y + h)) for x, y, w, h in boxes]
    pos, neg = family["positive"], family["negative"]
    picks = [[i for i, v in enumerate(_log_odds(embed.embedder(model), crops, pos + neg, len(pos))) if v > cut]
             for model, cut in family["cuts"].items()]
    chosen = picks[0]
    k = vision.count(page["prompt"], family)
    confidence = 1.0 if chosen and all(p == chosen for p in picks) and (k is None or len(chosen) == k) else 0.0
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


def _thumb(img, box, inset=8, size=12):
    x, y, w, h = box
    return np.asarray(img.crop((x + inset, y + inset, x + w - inset, y + h - inset)).resize((size, size), Image.BOX),
                      float)


def _layout(canvas, handler):
    """Piece boxes (under each Move pill) and drop-target boxes (spiral: the stroke drawings left of the pills,
    below the banner; pattern: the 4x4 lattice cells; letter: the hatched glyphs on the whole board below the
    banner, minus any under a pill) in canvas pixels, or None when either is missing."""
    pills = cv.badges(canvas)
    banner = cv.header(canvas)[0]
    if not pills:
        return None
    if handler == "letter":
        if not banner:
            return None
        top = banner[1] + banner[3] + 30
        free = lambda cx, cy: not any(px - 16 <= cx <= px + pw + 16 and py <= cy <= py + ph + 82 for px, py, pw, ph in pills)
        found = cv.glyphs(canvas.crop((12, top, canvas.width - 12, canvas.height - 12)))
        targets = [[bx + 12, by + top, bw, bh] for bx, by, bw, bh in found if free(bx + 12 + bw / 2, by + top + bh / 2)]
        pieces = [[px + pw / 2 - 36, py + ph + 1, 72, 72] for px, py, pw, ph in pills]
    elif handler == "spiral":
        if not banner:
            return None
        top = banner[1] + banner[3] + 12
        drawn = cv.shapes(canvas.crop((8, top, pills[0][0] - 20, canvas.height - 8)))
        targets = [[bx + 8, by + top, bw, bh] for bx, by, bw, bh in drawn]
        pieces = [[px - 6, py + ph + 2, pw + 12, 70] for px, py, pw, ph in pills]
    else:
        targets = cv.lattice(canvas.crop((0, 0, pills[0][0] - 20, canvas.height)), banner[1] + banner[3] if banner else 0)
        pieces = [[px + pw // 2 - 36, py + ph - 8, 72, 72] for px, py, pw, ph in pills]
    return (pieces, targets) if targets else None


def anchors(page):
    """The puzzle with every piece lettered (blue A, B...) and every drop target numbered (red 1, 2...), so a model
    answers by id and geometry supplies the pixels. Returns the canvas image and the centre of each piece and
    target in canvas pixels (the fallback's work area for drag pages), or None outside the spiral, pattern and
    letter families or when their geometry is not found."""
    found = _marked(page)
    if not found:
        return None
    canvas, pieces, targets = found
    _draw(canvas, targets, (220, 30, 30))
    _draw(canvas, pieces, (30, 90, 230))
    centres = lambda marks: {k: [bx + bw / 2, by + bh / 2] for k, (bx, by, bw, bh) in marks.items()}
    return canvas, centres(pieces), centres(targets)


def hatch_board(page):
    """The letter board as :func:`cv.hatch` draws it (hatched strokes bright, the striped backdrop dark) with the
    same red numbered drop targets as :func:`anchors` and no pieces, so a model reads faint letters as solid ones.
    None outside the letter family or when its geometry is not found."""
    found = _marked(page, ("letter",))
    if not found:
        return None
    canvas, _, targets = found
    board = cv.hatch(canvas).convert("RGB")
    _draw(board, targets, (220, 30, 30))
    return board


def _marked(page, handlers=("spiral", "pattern", "letter")):
    handler = (vision.route(page.get("prompt") or "") or {}).get("handler")
    if handler not in handlers or not page.get("canvas"):
        return None
    x, y, w, h = page["canvas"]
    canvas = view(page).crop((x, y, x + w, y + h)).convert("RGB")
    found = _layout(canvas, handler)
    if not found:
        return None
    return canvas, {chr(65 + i): box for i, box in enumerate(found[0])}, {str(i + 1): box for i, box in enumerate(found[1])}


def _draw(img, marks, colour):
    draw, font = ImageDraw.Draw(img), ImageFont.load_default(size=14)
    for name, (bx, by, bw, bh) in marks.items():
        draw.rectangle([bx, by, bx + bw, by + bh], outline=colour, width=2)
        draw.rectangle([bx, by, bx + draw.textlength(name, font=font) + 6, by + 17], fill=colour)
        draw.text((bx + 3, by), name, fill=(255, 255, 255), font=font)


def pattern(page, family, flat=20):
    """'Place the icon that fits the grid pattern': the empty cell is the one flat cell of the 4x4 lattice, and the
    piece to drop there is the one closest to its row or column mates. Confidence is the margin over the runner-up."""
    img = view(page)
    x, y, w, h = page["canvas"]
    canvas = img.crop((x, y, x + w, y + h))
    found = _layout(canvas, "pattern")
    if not found:
        return None
    pieces, grid = found
    thumbs = [_thumb(canvas, box) for box in grid]
    empty = [i for i, t in enumerate(thumbs) if t.std(axis=(0, 1)).mean() < flat]
    if len(empty) != 1:
        return None
    r, c = divmod(empty[0], 4)
    mates = [[j for j in range(r * 4, r * 4 + 4) if j != empty[0]], [j for j in range(c, 16, 4) if j != empty[0]]]
    costs = sorted((min(np.median([np.abs(_thumb(canvas, box) - thumbs[j]).mean() for j in m]) for m in mates), i)
                   for i, box in enumerate(pieces))
    gx, gy, gw, gh = grid[empty[0]]
    px, py, pw, ph = pieces[costs[0][1]]
    return {"drags": [[x + px + pw / 2, y + py + ph / 2, x + gx + gw / 2, y + gy + gh / 2]],
            "confidence": round(1 - costs[0][0] / costs[1][0], 2) if len(costs) > 1 else 0.0}


def _style(img, box):
    """Hue (weighted by saturation), saturation, brightness and solidity of the strokes in ``box``: what tells one
    spiral's line from another's."""
    x, y, w, h = box
    crop = img.crop((x, y, x + w, y + h))
    mask = cv.strokes(crop)
    if mask.sum() < 30:
        return None
    hsv = np.asarray(crop.convert("HSV"), float)[mask]
    hue = np.histogram(hsv[:, 0], 12, (0, 256), weights=hsv[:, 1])[0]
    grown = np.asarray(Image.fromarray(mask.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(5))) > 0
    return np.concatenate([2 * hue / max(hue.sum(), 1), [hsv[:, 1].mean() / 128,
                           np.asarray(crop.convert("RGB"), float)[mask].mean() / 128, 2 * mask.mean() / grown.mean()]])


def spiral(page, family):
    """'Drag the missing spiral piece to its gap': the piece goes to the spiral drawn in the same line style. The
    drop is the spiral's centre; confidence is the margin over the runner-up."""
    img = view(page)
    x, y, w, h = page["canvas"]
    canvas = img.crop((x, y, x + w, y + h))
    layout = _layout(canvas, "spiral")
    if not layout or len(layout[0]) != 1:
        return None
    (piece,), found = layout
    want = _style(canvas, piece)
    styles = [_style(canvas, box) for box in found]
    costs = sorted((np.abs(s - want).sum(), i) for i, s in enumerate(styles) if s is not None)
    if want is None or len(costs) < 2:
        return None
    bx, by, bw, bh = found[costs[0][1]]
    return {"drags": [[x + piece[0] + piece[2] / 2, y + piece[1] + piece[3] / 2, x + bx + bw / 2, y + by + bh / 2]],
            "confidence": round(1 - costs[0][0] / costs[1][0], 2)}


def _reads(model, crops, bank):
    return _log_odds(embed.embedder(model), crops, bank["positive"] + bank["negative"], len(bank["positive"]))


def spot(page, family, size=110, apart=80):
    """'Select the vehicle with as many wheels as the example': photos pasted on a blurred backdrop, one of them the
    family's target. The example must read as the ``reference`` to every tower; the first tower ranks windows on the
    most contrasted spots and the others confirm its best. The click is the score-weighted middle of the best photo's
    windows, pulled into the photo. Confidence is 1 when every tower's read of it passes that tower's cut."""
    img = view(page)
    x, y, w, h = page["canvas"]
    canvas = img.crop((x, y, x + w, y + h))
    banner, ex = cv.header(canvas)[0], cv.example(canvas)
    if not banner or not ex:
        return None
    example = canvas.crop((ex[0], ex[1], ex[0] + ex[2], ex[1] + ex[3]))
    if not all(_reads(m, [example], family["reference"])[0] > 0 for m in family["cuts"]):
        return None
    top = banner[1] + banner[3] + 26
    ox, oy = x + 12, y + top
    spread = cv.spread(canvas.crop((12, top, w - 12, h - 12)))
    spots = np.array(cv.peaks(spread), float).reshape(-1, 2)
    if not len(spots):
        return None
    half = size // 2
    crops = [img.crop((int(ox + sx) - half, int(oy + sy) - half, int(ox + sx) + half, int(oy + sy) + half))
             for sx, sy in spots]
    (first, cut), *others = family["cuts"].items()
    ranked = _reads(first, crops, family)
    best = int(ranked.argmax())
    near = np.abs(spots - spots[best]).max(1) <= apart
    weight = np.exp(ranked[near] - ranked[best])
    cx, cy = cv.pull(spread, *(spots[near] * weight[:, None]).sum(0) / weight.sum())
    sure = ranked[best] > cut and all(_reads(m, [crops[best]], family)[0] > c for m, c in others)
    return {"points": [[round(ox + cx), round(oy + cy)]], "confidence": 1.0 if sure else 0.0}


def kinds(page, family):
    """'Select animals that move like the example': each tower sorts the example and every tile into the family's
    ``kinds`` (fly, swim, walk) by their labels' probability mass, and the tiles of the example's kind are chosen.
    Confidence is 1 when every tower is at least its cut sure of the example's kind and all choose the same tiles."""
    img = view(page)
    boxes, ex = cells(page, img), page.get("example")
    if not boxes or not ex:
        return None
    crops = [img.crop((x, y, x + w, y + h)) for x, y, w, h in boxes + [ex]]
    groups = list(family["kinds"].values())
    owner = np.repeat(np.arange(len(groups)), [len(g) for g in groups])
    picks, sure = [], True
    for model, cut in family["cuts"].items():
        e = embed.embedder(model)
        logits = 100 * (e.images(crops) @ e.texts([t for g in groups for t in g]).T).astype(np.float64)
        p = np.exp(logits - logits.max(1, keepdims=True))
        mass = np.stack([p[:, owner == k].sum(1) for k in range(len(groups))], 1) / p.sum(1, keepdims=True)
        kind = mass.argmax(1)
        sure = sure and mass[-1, kind[-1]] >= cut
        picks.append([i for i in range(len(boxes)) if kind[i] == kind[-1]])
    chosen = picks[0]
    confidence = 1.0 if sure and chosen and all(q == chosen for q in picks) else 0.0
    if page.get("tiles"):
        return {"cells": [i + 1 for i in chosen], "confidence": confidence}
    return {"points": [[boxes[i][0] + boxes[i][2] / 2, boxes[i][1] + boxes[i][3] / 2] for i in chosen],
            "confidence": confidence}


OPEN = {"openclip-b32-laion2b": 3.0, "clip-b32": 1.0}
_LEAD = re.compile(r"^(please\s+)?(identify\s+and\s+)?(click|tap|select|choose|pick|find)\s+(on\s+)?(the\s+|an?\s+)?", re.I)


def open_prompt(page):
    """A prompt no family knows, on a photo grid: each tower ranks the tiles against the prompt's own words, and the
    tile every tower puts first, by at least its ``OPEN`` margin over the runner-up, is clicked. Answers only area
    pages with a grid, so motion prompts (no grid, or binary tiles) stay with the fallback."""
    if page.get("type") != "area" or page.get("tiles") or not page.get("canvas") or not embed.ready(models=list(OPEN)):
        return None
    img = view(page)
    boxes = cells(page, img)
    if not boxes or len(boxes) < 4:
        return None
    crops = [img.crop((x, y, x + w, y + h)) for x, y, w, h in boxes]
    text = "a photo of " + _LEAD.sub("", page["prompt"]).strip().rstrip(".")
    picks = set()
    for model, margin in OPEN.items():
        e = embed.embedder(model)
        score = 100 * (e.images(crops) @ e.texts([text]).T)[:, 0]
        first, second = np.argsort(-score)[:2]
        if score[first] - score[second] < margin:
            return None
        picks.add(int(first))
    if len(picks) != 1:
        return None
    x, y, w, h = boxes[picks.pop()]
    return {"points": [[x + w / 2, y + h / 2]], "confidence": 1.0}


LETTER_TOWERS = ("openclip-b32-laion2b", "clip-b32")
_LETTERS = [f'the capital letter "{chr(65 + i)}"' for i in range(26)]


def _biggest(mask):
    comps = cv.components(mask)
    if not comps:
        return mask
    x0, y0, x1, y1, _ = max(comps, key=lambda c: c[4])
    out = np.zeros_like(mask)
    out[y0:y1, x0:x1] = mask[y0:y1, x0:x1]
    return out


def _glyph(mask, pad=0.25):
    """The mask's strokes black on a white square, or None when it is empty."""
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return None
    m = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    s = int(max(m.shape) * (1 + 2 * pad))
    out = np.full((s, s), 255, np.uint8)
    oy, ox = (s - m.shape[0]) // 2, (s - m.shape[1]) // 2
    out[oy:oy + m.shape[0], ox:ox + m.shape[1]][m] = 0
    return Image.fromarray(out).convert("RGB")


def letter(page, family, pieces=5):
    """'Drag the letter to the place where it fits': each tower reads the piece under the Move badge as one of the
    first ``pieces`` letters and every hatched target over all 26, and picks the target likeliest to be the piece's
    letter. Answers only when both towers read the same letter and pick the same target, and always with confidence
    0: the pick checks the solver's answer and never answers alone."""
    if not page.get("canvas") or not embed.ready(models=list(LETTER_TOWERS)):
        return None
    x, y, w, h = page["canvas"]
    c = view(page).crop((x, y, x + w, y + h)).convert("RGB")
    banner, pills = cv.header(c)[0], cv.badges(c)
    if not banner or not pills:
        return None
    top = banner[1] + banner[3] + 30
    px, py, pw, ph = pills[0]
    board = c.crop((12, top, w - 12, h - 12))
    boxes = [b for b in ([bx + 12, by + top, bw, bh] for bx, by, bw, bh in cv.glyphs(board))
             if not (px - 16 <= b[0] + b[2] / 2 <= px + pw + 16 and py <= b[1] + b[3] / 2 <= py + ph + 82)]
    r = cv.ratio(board)
    targets = [_glyph(_biggest(r[by - top:by - top + bh, bx - 12:bx - 12 + bw] > 0.65)) for bx, by, bw, bh in boxes]
    keep = [i for i, t in enumerate(targets) if t is not None]
    crop = np.asarray(c.crop((int(px + pw / 2 - 55), py + ph + 2, int(px + pw / 2 + 55), py + ph + 112)), float)
    edge = np.concatenate([crop[:4].reshape(-1, 3), crop[-4:].reshape(-1, 3), crop[:, :4].reshape(-1, 3),
                           crop[:, -4:].reshape(-1, 3)])
    piece = _glyph(_biggest(np.abs(crop - np.median(edge, 0)).max(2) > 50))
    if not keep or piece is None:
        return None
    colour = c.crop((int(px + pw / 2 - 50), py + ph + 2, int(px + pw / 2 + 50), py + ph + 102))
    crops = [colour, piece] + [targets[i] for i in keep]
    picks = set()
    for model in LETTER_TOWERS:
        e = embed.embedder(model)
        logits = 100 * (e.images(crops) @ e.texts(_LETTERS).T).astype(np.float64)
        prob = np.exp(logits - logits.max(1, keepdims=True))
        prob /= prob.sum(1, keepdims=True)
        read = int(prob[:2].sum(0)[:pieces].argmax())
        picks.add((read, keep[int(prob[2:, read].argmax())]))
    if len(picks) != 1:
        return None
    bx, by, bw, bh = boxes[picks.pop()[1]]
    drag = [round(x + px + pw / 2), round(y + py + ph + 37), round(x + bx + bw / 2), round(y + by + bh / 2)]
    return {"drags": [drag], "confidence": 0.0}


def _movers(a, still, floor=22, scale=2, min_area=80):
    diff = np.abs(a - still).max(2) > floor
    grown = Image.fromarray((diff[::scale, ::scale] * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(5))
    out = []
    for x0, y0, x1, y1, _ in cv.components(np.asarray(grown) > 0):
        x0, y0, x1, y1 = x0 * scale, y0 * scale, x1 * scale, y1 * scale
        hit = diff[y0:y1, x0:x1]
        if (x1 - x0) * (y1 - y0) >= min_area and hit.sum() >= min_area // 4:
            out.append(((x0 + x1) / 2, (y0 + y1) / 2, a[y0:y1, x0:x1][hit].mean(0)))
    return out


def _baskets(still, scale=2):
    r, g, b = still[..., 0], still[..., 1], still[..., 2]
    mask = (r > 120) & (r < 210) & (g > 80) & (g < 160) & (b > 30) & (b < 120) & (r - b > 55)
    grown = Image.fromarray((mask[::scale, ::scale] * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(5))
    found = sorted(cv.components(np.asarray(grown) > 0), key=lambda c: -c[4])
    return [[x0 * scale, y0 * scale, (x1 - x0) * scale, (y1 - y0) * scale]
            for x0, y0, x1, y1, area in found if area >= found[0][4] * 0.4] if found else []


def _period(crops, lo=12, hi=45):
    small = [np.asarray(Image.fromarray(c.astype(np.uint8)).convert("L").resize((60, 56)), float) for c in crops]
    lags = range(lo, min(hi, len(crops) - 8))
    return min(lags, key=lambda lag: np.mean([np.abs(small[t] - small[t + lag]).mean()
                                               for t in range(len(crops) - lag)]), default=None)


def eggs(page, family, ring=45, pad=4, link=30, tol=30):
    """Animated 'the basket that receives the most eggs': lanes cross, so each mover is counted where it enters the
    ring around a basket, not by where it was thrown from. Decoys are the movers whose colour differs from the
    largest group. Counted over every window one loop long; the confidence is the share of windows that agree."""
    burst = frames(page)
    if not burst:
        return None
    x, y, w, h = page["canvas"]
    crops = [np.asarray(f.convert("RGB").crop((x, y, x + w, y + h)), int) for f in burst]
    still = np.median(np.stack(crops), axis=0)
    boxes, loop = _baskets(still), _period(crops)
    if len(boxes) < 2 or not loop:
        return None
    hits, prev = [], [[] for _ in boxes]
    for t, a in enumerate(crops):
        found = _movers(a, still)
        for k, (bx, by, bw, bh) in enumerate(boxes):
            near = lambda mx, my, m: bx - m <= mx <= bx + bw + m and by - m <= my <= by + bh + m
            here = [(mx, my, c) for mx, my, c in found if near(mx, my, ring) and not near(mx, my, pad)]
            hits += [(k, t, c) for mx, my, c in here if all(np.hypot(mx - px, my - py) >= link for px, py, _ in prev[k])]
            prev[k] = here
    groups = []
    for i, (_, _, c) in enumerate(hits):
        for grp in groups:
            if np.abs(hits[grp[0]][2] - c).max() < tol:
                grp.append(i)
                break
        else:
            groups.append([i])
    real = [hits[i] for i in max(groups, key=len)] if groups else []
    picks = []
    for start in range(len(crops) - loop + 1):
        tally = [sum(1 for k, t, _ in real if k == n and start <= t < start + loop) for n in range(len(boxes))]
        top = sorted(tally)
        picks.append(tally.index(top[-1]) if top[-1] > top[-2] else None)
    best = max(set(picks), key=picks.count)
    if best is None:
        return None
    bx, by, bw, bh = boxes[best]
    return {"points": [[x + bx + bw / 2, y + by + bh / 2]], "confidence": picks.count(best) / len(picks)}


HANDLERS = {"labels": labels, "untouched": untouched, "pattern": pattern, "spiral": spiral, "spot": spot,
            "kinds": kinds, "letter": letter, "eggs": eggs}


def answer(page):
    """The handler's raw answer, ignoring the threshold (for calibration)."""
    family = vision.route(page["prompt"])
    handler = family and HANDLERS.get(family["handler"])
    models = list(family.get("cuts") or {})
    return handler(page, family) if handler and (not models or embed.ready(models=models)) else None


def trial():
    """True only when ``HUTCH_VISION_TRIAL`` is exactly "1", so "0" or "false" keep trial families out of the field."""
    return os.environ.get("HUTCH_VISION_TRIAL") == "1"


def solve(page):
    """A local answer the family trusts, or None for the fallback. A ``trial`` family answers only when
    ``HUTCH_VISION_TRIAL`` is "1", so a handler can be measured on our own sitekey before it reaches the field."""
    family = vision.route(page["prompt"])
    if not family:
        return open_prompt(page) if trial() else None
    if family.get("trial") and not trial():
        return None
    got = answer(page)
    return got if got and got["confidence"] >= family.get("threshold", 1.0) else None
