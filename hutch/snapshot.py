"""Shape aria snapshots for agents: changes only, interactive elements only, element boxes."""

import difflib
import itertools
import json
import re

INTERACTIVE = frozenset({
    "button", "link", "textbox", "searchbox", "checkbox", "radio", "combobox", "listbox",
    "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "switch", "slider", "spinbutton",
    "treeitem", "option",
})

_LINE = re.compile(r'^(?P<indent>\s*)- (?P<role>[\w-]+)(?: "(?P<name>(?:[^"\\]|\\.)*)")?(?P<rest>.*)$')
_QUOTED = re.compile(r"^(\s*)- '((?:[^']|'')*)'(:?.*)$")
_REF = re.compile(r"\[ref=([^\]]+)\]")
_BOX = re.compile(r" ?\[box=(-?\d+),(-?\d+),(\d+),(\d+)\]")
_NOISE = re.compile(r" \[(?:active|box=[^\]]*)\]")
_POINTER = " [cursor=pointer]"


def _plain(line):
    """A line whose name holds ": ", " #" and the like comes in YAML's single quotes; without them it reads as any other."""
    m = _QUOTED.match(line)
    return f"{m[1]}- {m[2].replace(chr(39) * 2, chr(39))}{m[3]}" if m else line


def _parse(line):
    m = _LINE.match(_plain(line))
    if not m:
        return None
    ref = _REF.search(m["rest"])
    return {"indent": len(m["indent"]), "role": m["role"], "name": m["name"] or "",
            "ref": ref.group(1) if ref else None, "rest": m["rest"]}


def _actionable(p):
    return p and p["ref"] and (p["role"] in INTERACTIVE or "[cursor=pointer]" in p["rest"])


def interactive(snapshot):
    """Flat list of elements an agent can act on, with headings for orientation."""
    lines = snapshot.splitlines()
    out = []
    near = ""
    for i, line in enumerate(lines):
        p = _parse(line)
        if not p:
            continue
        if p["ref"] and p["role"] == "heading":
            out.append(_NOISE.sub("", _plain(line).strip()))
        elif _actionable(p):
            entry = _NOISE.sub("", _plain(line).strip()).rstrip(":")
            if p["role"] in INTERACTIVE:
                entry = entry.replace(_POINTER, "")
            if not p["name"] and "]: " not in p["rest"] and near:
                entry += f' near "{near}"'
            nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
            if p["role"] == "link" and nxt.startswith("- /url:"):
                entry += " -> " + nxt[len("- /url:"):].strip()
            out.append(entry)
        text = p["name"] or (p["rest"].rsplit("]: ", 1)[1] if "]: " in p["rest"] else "")
        if p["role"] == "text":
            text = line.strip()[len("- text:"):].strip()
        if text and p["role"] not in INTERACTIVE:
            near = text[:60]
    return "\n".join(out)


def _bounds(before, after):
    """Keep identical ends aligned even when a list repeats the same text."""
    limit = min(len(before), len(after))
    start = 0
    while start < limit and before[start] == after[start]:
        start += 1
    tail = 0
    while tail < limit - start and before[-1 - tail] == after[-1 - tail]:
        tail += 1
    return start, len(before) - tail, len(after) - tail


def line_patch(old, new, cursor, *, sparse=False):
    """Choose a smaller LF line edit, optionally considering scattered replacements."""
    before, after = old.split("\n"), new.split("\n")
    start, stop, end = _bounds(before, after)

    def size(fields):
        return len(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    patch = None
    if start or end < len(after):
        patch = {"base_cursor": cursor, "start": start, "delete": stop - start, "insert": after[start:end]}
    if sparse and stop == end and stop - start >= 3:
        # Stop at the first excess row. Contiguous changes already fit one range.
        changes = ([i, after[i]] for i in range(start, stop) if before[i] != after[i])
        rows = list(itertools.islice(changes, 129))
        if len(rows) <= 128 and len(rows) < stop - start:
            candidate = {"base_cursor": cursor, "rows": rows}
            if patch is None or size(candidate) < size(patch):
                patch = candidate
    if patch is None:
        return None

    # Each character occupies at least one byte. Usually this avoids encoding
    # the entire tree just to decide whether to omit it.
    cost = size({"dom": None, "dom_patch": patch})
    if cost < len(new) or cost < size({"dom": new}):
        return patch
    return None


def _replacements(a, b, first, stop):
    start = first
    for i in range(first, stop):
        if a[i] == b[i]:
            if start < i:
                yield start, i, start, i
            start = i + 1
    if start < stop:
        yield start, stop, start, stop


def _edits(a, b, *, autojunk=False):
    first, stop, end = _bounds(a, b)
    changed = None
    if stop == end:
        # With no lines moving between changed positions, compare in place.
        # Repeated unchanged labels are poor anchors for SequenceMatcher.
        span = range(first, stop)
        gone = {a[i] for i in span if a[i] != b[i]}
        if gone.isdisjoint(b[i] for i in span if a[i] != b[i]):
            yield from _replacements(a, b, first, stop)
            return
        changed = sum(a[i] != b[i] for i in span)
        # With most rows already aligned, skip very common anchors.
        autojunk = autojunk or changed * 2 < stop - first
    matcher = difflib.SequenceMatcher(None, a[first:stop], b[first:end], autojunk=autojunk)
    ops = matcher.get_opcodes()
    if changed is not None:
        # A moved label can align hundreds of unchanged rows with the wrong
        # occurrence. Keep the move only when it costs no more than replacing.
        removed = sum(i2 - i1 for tag, i1, i2, _, _ in ops if tag != "equal")
        if removed > changed:
            yield from _replacements(a, b, first, stop)
            return
    for tag, i1, i2, j1, j2 in ops:
        if tag != "equal":
            yield first + i1, first + i2, first + j1, first + j2


def diff(old, new):
    """Changed lines between two snapshots of the same page; '' when nothing changed."""
    if old == new:
        return ""
    a = [_NOISE.sub("", l) for l in old.splitlines()]
    b = [_NOISE.sub("", l) for l in new.splitlines()]
    if a == b:
        return ""
    out, parents = [], {}
    for i1, i2, j1, j2 in _edits(a, b):
        parent = _parent(b, j1, parents) if j1 < len(b) else None
        if parent is not None and (not out or out[-1] != "  " + _bare(b[parent])):
            out.append("  " + _bare(b[parent]))
        out.extend("- " + _bare(l) for l in a[i1:i2])
        out.extend("+ " + _bare(l) for l in b[j1:j2])
    return "\n".join(out)


def _bare(line):
    line = line.strip()
    return line[2:] if line.startswith("- ") else line


def _parent(lines, j, parents):
    # Changes arrive in order. At the same depth we only need to check
    # for a newer parent since the previous change.
    depth = len(lines[j]) - len(lines[j].lstrip())
    previous, parent = parents.get(depth, (-1, None))
    for k in range(j - 1, previous, -1):
        d = len(lines[k]) - len(lines[k].lstrip())
        if d < depth and _REF.search(lines[k]):
            parent = k
            break
    parents[depth] = j, parent
    return parent


def boxes(snapshot):
    """Actionable elements with viewport boxes; iframe children are offset by their frame."""
    out, frames = [], []
    for line in snapshot.splitlines():
        p = _parse(line)
        if not p:
            continue
        while frames and frames[-1][0] >= p["indent"]:
            frames.pop()
        box = _BOX.search(p["rest"])
        if not box:
            continue
        x, y, w, h = (int(v) for v in box.groups())
        # Each stored origin already includes all its ancestors.
        ox, oy = frames[-1][1:] if frames else (0, 0)
        if p["role"] == "iframe":
            frames.append((p["indent"], ox + x, oy + y))
        elif _actionable(p) and w > 0 and h > 0:
            out.append({"ref": p["ref"], "role": p["role"], "name": p["name"],
                        "x": ox + x, "y": oy + y, "w": w, "h": h})
    return out
