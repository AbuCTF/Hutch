"""Classical object proposals on a challenge canvas, numpy and Pillow only.

Objects are what stands out from a median-filtered background estimate, measured at quarter scale so a pure
Python component walk stays cheap. A canvas that holds a photo grid instead of sprites is split by its
uniform gutters (:func:`grid`).
"""

from collections import deque

import numpy as np
from PIL import Image, ImageFilter


def runs(mask):
    """Inclusive (start, end) spans of True in a 1-d mask."""
    out, start = [], None
    for i, v in enumerate([*mask, False]):
        if v and start is None:
            start = i
        elif not v and start is not None:
            out.append((start, i - 1))
            start = None
    return out


def otsu(values, bins=64):
    hist, edges = np.histogram(values, bins)
    p = hist / max(hist.sum(), 1)
    centers = (edges[:-1] + edges[1:]) / 2
    best, cut = -1.0, edges[1]
    for i in range(1, bins):
        w0, w1 = p[:i].sum(), p[i:].sum()
        if w0 and w1:
            spread = w0 * w1 * ((p[:i] * centers[:i]).sum() / w0 - (p[i:] * centers[i:]).sum() / w1) ** 2
            if spread > best:
                best, cut = spread, edges[i]
    return cut


def components(mask):
    """Bounding boxes ``(x0, y0, x1, y1, area)`` of 4-connected True regions."""
    h, w = mask.shape
    seen = np.zeros(mask.shape, bool)
    out = []
    for y, x in zip(*np.nonzero(mask)):
        if seen[y, x]:
            continue
        seen[y, x] = True
        queue, area = deque([(y, x)]), 0
        x0, y0, x1, y1 = x, y, x, y
        while queue:
            cy, cx = queue.popleft()
            area += 1
            x0, y0, x1, y1 = min(x0, cx), min(y0, cy), max(x1, cx), max(y1, cy)
            for ny, nx in ((cy + 1, cx), (cy - 1, cx), (cy, cx + 1), (cy, cx - 1)):
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    queue.append((ny, nx))
        out.append((int(x0), int(y0), int(x1) + 1, int(y1) + 1, area))
    return out


def proposals(img, scale=4, floor=25, min_area=30):
    """Boxes ``[x, y, w, h]`` of objects on a canvas image, largest first."""
    small = img.convert("RGB").resize((max(img.width // scale, 1), max(img.height // scale, 1)), Image.BILINEAR)
    background = small.filter(ImageFilter.MedianFilter(31))
    diff = np.abs(np.asarray(small, float) - np.asarray(background, float)).max(2)
    mask = Image.fromarray(((diff > max(otsu(diff), floor)) * 255).astype(np.uint8))
    mask = mask.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.MinFilter(3))
    found = sorted((c for c in components(np.asarray(mask) > 0) if c[4] >= min_area), key=lambda c: -c[4])
    return [[x0 * scale, y0 * scale, (x1 - x0) * scale, (y1 - y0) * scale] for x0, y0, x1, y1, _ in found]


def grid(img, tol=10, gutter=0.9):
    """Cells ``[x, y, w, h]`` (row-major) of a photo grid laid out on a flat canvas colour, else None."""
    a = np.asarray(img.convert("RGB"), int)
    flat = np.abs(a - a[8, 8]).max(2) < tol
    cols = [c for c in runs(flat.mean(0) < gutter) if c[1] - c[0] > 20]
    rows = [r for r in runs(flat.mean(1) < gutter) if r[1] - r[0] > 20]
    if len(cols) < 2 or len(rows) < 2:
        return None
    return [[c[0], r[0], c[1] - c[0] + 1, r[1] - r[0] + 1] for r in rows for c in cols]


def bands(img, axis=0, tol=10, gutter=0.9, spread=0.15):
    """Cells ``[x, y, w, h]`` (row-major) of a photo grid whose tiles are shifted along one axis, so :func:`grid` finds no
    gutter across the whole board: split into rows (``axis`` 0) or columns (1) on flat gutters, then each band on its
    own. None unless every band holds the same number of cells, each within ``spread`` of the median width and height."""
    a = np.asarray(img.convert("RGB"), int)
    flat = np.abs(a - a[8, 8]).max(2) < tol
    flat = flat.T if axis else flat
    spans = lambda m: [s for s in runs(m < gutter) if s[1] - s[0] > 20]
    found = [[(c, b) for c in spans(flat[b[0]:b[1] + 1].mean(0))] for b in spans(flat.mean(1))]
    if len(found) < 2 or len({len(f) for f in found}) != 1 or len(found[0]) < 2:
        return None
    if axis:
        found = [[(b, c) for c, b in row] for row in zip(*found)]
    out = [[c[0], b[0], c[1] - c[0] + 1, b[1] - b[0] + 1] for row in found for c, b in row]
    w, h = np.median([c[2] for c in out]), np.median([c[3] for c in out])
    if any(abs(c[2] - w) > spread * w or abs(c[3] - h) > spread * h for c in out):
        return None
    return out


def _ridges(lum, axis, step=4, rise=12):
    a = np.moveaxis(lum, axis, 0)
    out = np.zeros(a.shape, bool)
    out[step:-step] = (a[step:-step] > a[:-2 * step] + rise) & (a[step:-step] > a[2 * step:] + rise)
    return np.moveaxis(out, 0, axis)


def _spaced(profile, n, floor=0.15, pitch=(55, 90), tol=3):
    """``n`` evenly spaced thin peaks of a line profile (one may be hidden), or None."""
    peaks = [(a + b) / 2 for a, b in runs(profile > floor) if b - a <= 5]
    best = None
    for i, s in enumerate(peaks):
        for t in peaks[i + 1:]:
            for k in range(1, n):
                d = (t - s) / k
                hits = sum(any(abs(s + j * d - p) <= tol for p in peaks) for j in range(n))
                if pitch[0] <= d <= pitch[1] and hits >= n - 1 and (best is None or hits > best[0]):
                    best = (hits, s, d)
    return [best[1] + j * best[2] for j in range(n)] if best else None


def lattice(img, top=0, n=4):
    """Cells ``[x, y, w, h]`` (row-major) of an ``n`` x ``n`` grid drawn in thin light lines below ``top``, or None.
    A line is a ridge: brighter than the pixels a few steps to either side, whatever the background."""
    lum = np.asarray(img.convert("L"), int)
    xs = _spaced(_ridges(lum[top:], 1).mean(0), n + 1)
    ys = _spaced(_ridges(lum[top:], 0).mean(1), n + 1)
    if not xs or not ys:
        return None
    return [[round(xs[c]), round(top + ys[r]), round(xs[c + 1] - xs[c]), round(ys[r + 1] - ys[r])]
            for r in range(n) for c in range(n)]


def strokes(img, rise=40, floor=110):
    """Mask of thin bright strokes: pixels well above their blurred neighbourhood, so a pastel line on a dark
    or a mid-grey background both count."""
    lum = np.asarray(img.convert("L"), int)
    local = np.asarray(Image.fromarray(lum.astype(np.uint8)).filter(ImageFilter.BoxBlur(12)), int)
    return (lum > local + rise) & (lum > floor)


def shapes(img, scale=2, size=(40, 160), min_area=300):
    """Boxes ``[x, y, w, h]`` of stroke drawings (a spiral, a loop) once their strokes are closed into blobs. The
    stroke cut sits below the default so a thin double-line spiral, faint once halved, is not lost."""
    small = img.resize((img.width // scale, img.height // scale), Image.BILINEAR)
    mask = Image.fromarray((strokes(small, rise=30, floor=90) * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(9))
    mask = mask.filter(ImageFilter.MinFilter(5))
    out = []
    for x0, y0, x1, y1, area in components(np.asarray(mask) > 0):
        w, h = (x1 - x0) * scale, (y1 - y0) * scale
        if size[0] <= w <= size[1] and size[0] <= h <= size[1] and area >= min_area:
            out.append([x0 * scale, y0 * scale, w, h])
    return out


def glyphs(img, r=8, cut=0.65, split=1.3, size=(28, 130), min_area=800):
    """Boxes ``[x, y, w, h]`` of hatched letters on a backdrop of horizontal stripes. Diagonal hatching has as much
    horizontal gradient as vertical and the backdrop almost none, so the ratio finds faint letters as well as bold
    ones. A blob too big for one letter is cut again higher, up to twice, to part letters that touch."""
    out, todo = [], [(0, 0, 0, ratio(img, r)[::2, ::2])]
    while todo:
        depth, ox, oy, part = todo.pop()
        for x0, y0, x1, y1, area in components(part > cut * split ** depth):
            w, h = 2 * (x1 - x0), 2 * (y1 - y0)
            if max(w, h) > size[1] and depth < 2:
                todo.append((depth + 1, ox + x0, oy + y0, part[y0:y1, x0:x1]))
            elif size[0] <= max(w, h) <= size[1] and min(w, h) >= 20 and 4 * area >= min_area:
                out.append([2 * (ox + x0), 2 * (oy + y0), w, h])
    return out


def hatch(img):
    """A grey picture the size of ``img`` where hatched strokes show bright and a striped backdrop dark (white at a
    gradient ratio of 1.5), so faint hatched letters read as solid ones."""
    m = np.pad(ratio(img), ((0, 1), (0, 1)), mode="edge")
    return Image.fromarray(np.clip(m / 1.5 * 255, 0, 255).astype(np.uint8))


def ratio(img, r=4):
    """Horizontal over vertical gradient per pixel, each a ``2r+1`` box mean, one pixel short of ``img`` each way:
    near 1 on diagonal hatching, near 0 on horizontal stripes."""
    a = np.asarray(img.convert("RGB"), float)
    gx = _box_mean(np.abs(np.diff(a, axis=1))[:-1].sum(2), r)
    gy = _box_mean(np.abs(np.diff(a, axis=0))[:, :-1].sum(2), r)
    return gx / (gy + 1)


def _box_mean(v, r):
    s = np.pad(v, ((r + 1, r), (r + 1, r)), mode="edge").cumsum(0).cumsum(1)
    k = 2 * r + 1
    return (s[k:, k:] - s[:-k, k:] - s[k:, :-k] + s[:-k, :-k]) / (k * k)


def spread(img, r=32):
    """Local colour spread per pixel over a ``2r+1`` square: photos pasted on a blurred backdrop stand out."""
    a = np.asarray(img.convert("RGB"), float)
    return np.sqrt(np.clip(sum(_box_mean(a[..., k] ** 2, r) - _box_mean(a[..., k], r) ** 2 for k in range(3)), 0, None))


def peaks(m, n=10, gap=55, edge=30):
    """Centres ``[x, y]`` of the ``n`` highest points of a map, each ``gap`` clear of the others and of the edges."""
    m = m.copy()
    m[:edge], m[-edge:], m[:, :edge], m[:, -edge:] = 0, 0, 0, 0
    out = []
    while len(out) < n and m.max() > 0:
        y, x = np.unravel_index(m.argmax(), m.shape)
        out.append([int(x), int(y)])
        m[max(0, y - gap):y + gap, max(0, x - gap):x + gap] = 0
    return out


def pull(m, x, y, r=40):
    """``(x, y)`` moved to the centre of mass of ``m`` squared within ``r``: from a photo's edge into its middle."""
    x0, y0 = int(max(0, x - r)), int(max(0, y - r))
    w = m[y0:int(y + r), x0:int(x + r)] ** 2
    if not w.any():
        return float(x), float(y)
    ys, xs = np.mgrid[y0:y0 + w.shape[0], x0:x0 + w.shape[1]]
    return float((xs * w).sum() / w.sum()), float((ys * w).sum() / w.sum())


BADGE = (38, 45, 56)
BADGES = (BADGE, (42, 49, 59))  # recorded captures, live frames


def badges(img, tol=4, scale=2):
    """Boxes ``[x, y, w, h]`` of the "+ Move" pills hCaptcha stamps on every draggable piece, left to right.
    The pill colour is fixed UI, so a colour mask closed over its white label finds it exactly."""
    a = np.asarray(img.convert("RGB"), int)
    hit = np.zeros(a.shape[:2], bool)
    for colour in BADGES:
        hit |= np.abs(a - colour).max(2) < tol
    mask = Image.fromarray(hit.astype(np.uint8) * 255)
    mask = mask.resize((mask.width // scale, mask.height // scale), Image.BILINEAR).point(lambda v: 255 * (v > 60))
    mask = mask.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))
    out = []
    for x0, y0, x1, y1, area in components(np.asarray(mask) > 0):
        w, h = (x1 - x0) * scale, (y1 - y0) * scale
        if 48 <= w <= 100 and 14 <= h <= 34 and area * scale * scale > 0.7 * w * h:
            out.append([x0 * scale, y0 * scale, w, h])
    return sorted(out)


def header(img):
    """The prompt banner of a challenge view: ``([x, y, w, h], colour)``, or ``(None, None)``. It is the first
    band of rows dominated by one flat colour; the frame border further down is not part of it."""
    a = np.asarray(img.convert("RGB"), int)
    top = a[:140:2, ::2].reshape(-1, 3) // 8
    keys, counts = np.unique(top[:, 0] * 1024 + top[:, 1] * 32 + top[:, 2], return_counts=True)
    key = int(keys[counts.argmax()])
    colour = np.array([key // 1024, key // 32 % 32, key % 32]) * 8 + 4
    hit = np.abs(a - colour).max(2) < 16
    bands = [r for r in runs(hit.mean(1) > 0.3) if r[1] - r[0] > 30]
    if not bands:
        return None, None
    y0, y1 = bands[0]
    cols = np.nonzero(hit[y0:y1 + 1].mean(0) > 0.3)[0]
    return [int(cols.min()), y0, int(cols.max() - cols.min() + 1), y1 - y0 + 1], colour


def example(img):
    """Box ``[x, y, w, h]`` of the reference picture on the banner's right, or None when there is none."""
    box, colour = header(img)
    if not box:
        return None
    x, y, w, h = box
    left = x + int(w * 0.6)
    a = np.asarray(img.convert("RGB"), int)[y + 2:y + h - 2, left:x + w - 2]
    hit = np.abs(a - colour).max(2) > 30
    cols, rows = np.nonzero(hit.mean(0) > 0.25)[0], np.nonzero(hit.mean(1) > 0.25)[0]
    if len(cols) < 20 or len(rows) < 20:
        return None
    return [int(left + cols.min()), int(y + 2 + rows.min()), int(cols.max() - cols.min() + 1),
            int(rows.max() - rows.min() + 1)]


def motion(frames, scale=4, floor=40, min_area=6):
    """Per frame, the centres ``[x, y]`` of what moved against the median of all frames, largest first.
    A scene of static sprites with one animated bee gives the bee's position in every frame."""
    small = [np.asarray(f.convert("RGB").resize((max(f.width // scale, 1), max(f.height // scale, 1)),
                                                Image.BILINEAR), float) for f in frames]
    median = np.median(np.stack(small), axis=0)
    out = []
    for a in small:
        found = components(np.abs(a - median).max(2) > floor)
        found = sorted((c for c in found if c[4] >= min_area), key=lambda c: -c[4])
        out.append([[(c[0] + c[2]) * scale // 2, (c[1] + c[3]) * scale // 2] for c in found])
    return out


def trail(frames, radius=22):
    """The median frame with a ring on every spot something moved to, for a model to read where the bee went. Every
    mover counts, not only each frame's largest: the bee on a flower can be smaller than the backdrop's ripple."""
    from PIL import ImageDraw
    base = Image.fromarray(np.median(np.stack([np.asarray(f.convert("RGB")) for f in frames]), axis=0).astype("uint8"))
    draw = ImageDraw.Draw(base)
    seen = []
    for spots in motion(frames):
        for x, y in spots:
            if all(abs(x - sx) + abs(y - sy) > radius for sx, sy in seen):
                seen.append((x, y))
                draw.ellipse([x - radius, y - radius, x + radius, y + radius], outline=(255, 0, 0), width=3)
    return base, seen


def blobs(img, sat=0.6, scale=2, min_area=40):
    """Boxes ``[x, y, w, h]`` of strongly coloured objects (flowers on a grey marble), largest first; regions that
    touch the image border (a coloured frame) are dropped."""
    hsv = np.asarray(img.convert("HSV"), float) / 255
    mask = (hsv[..., 1] > sat) & (hsv[..., 2] > 0.25)
    small = Image.fromarray(mask[::scale, ::scale].astype(np.uint8) * 255)
    small = small.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.MinFilter(3))
    out = []
    for x0, y0, x1, y1, area in components(np.asarray(small) > 0):
        if area >= min_area and x0 > 1 and y0 > 1 and x1 < small.width - 1 and y1 < small.height - 1:
            out.append((area, [x0 * scale, y0 * scale, (x1 - x0) * scale, (y1 - y0) * scale]))
    return [box for _, box in sorted(out, key=lambda o: -o[0])]
