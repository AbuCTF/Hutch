"""A page as short text for an agent: what a person would read, in order, with a ref on everything that can be used.

Made from Chrome's accessibility tree as Session.aria_snapshot gives it. That tree spends most of its length on
wrappers and on refs of things nobody clicks; here a table row is one line, and a ref stands only where it helps:

    ## Invoices
    e4 textbox "Search" = "Nord"
    INV-0317 | Customer 118 | $2,739.00 | Open | e961 button "Approve"
"""

import difflib
import re
from dataclasses import dataclass, field

from .snapshot import INTERACTIVE, _parse

FULL = 6_000        # chars of a page shown whole; a longer one loses the middle of its longest lists first
PART = 24_000       # chars when a part was asked for by name
FOUND = 20
_KEEP = (8, 2)      # rows kept at the start and the end of a shortened list
_OPTIONS = 8
_REF = re.compile(r"\[ref=([^\]]+)\]")
_MARKS = re.compile(r"\[(checked|checked=mixed|disabled|expanded|expanded=false|pressed|pressed=mixed|selected|invalid[^\]]*)\]")
_CELLS = frozenset({"cell", "gridcell", "columnheader", "rowheader"})
# a named one of these says where things are, and can be dropped on or looked into
_PLACES = frozenset({"dialog", "alertdialog", "navigation", "group", "region", "form", "search", "main", "complementary",
                     "banner", "contentinfo", "article", "toolbar", "menu", "menubar", "tablist", "tabpanel", "list",
                     "table", "grid", "treegrid", "tree", "listbox", "radiogroup", "iframe", "alert", "status", "figure"})
_SPOKEN = frozenset({"alert", "status", "dialog", "alertdialog", "iframe", "tabpanel"})


@dataclass
class Node:
    role: str
    name: str = ""
    ref: str | None = None
    rest: str = ""
    text: str = ""
    url: str = ""
    kids: list = field(default_factory=list)

    @property
    def usable(self):
        # Chrome names a plain box only for what opens a <details>, or when the page labels it
        return bool(self.ref) and (self.role in INTERACTIVE or "[cursor=pointer]" in self.rest
                                   or (self.role == "generic" and bool(self.name)))


@dataclass
class Line:
    """One printed line. ``refs`` are the nodes printed in it, ``path`` the places it is in."""
    text: str
    refs: tuple = ()
    path: tuple = ()
    role: str = ""


def _unquote(text):
    """The value after a colon, which YAML quotes when it could be read as something else."""
    if len(text) > 1 and text[0] == text[-1] == '"':
        return re.sub(r"\\(.)", lambda m: {"n": " ", "t": " "}.get(m[1], m[1]), text[1:-1])
    return text


def _name(text):
    return re.sub(r"\\(.)", r"\1", text)


def tree(snapshot):
    """The snapshot's lines as nodes under one root."""
    root = Node("root")
    stack = [(-1, root)]
    for line in snapshot.splitlines():
        body = line.strip()
        indent = len(line) - len(line.lstrip())
        while stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1]
        if body.startswith("- /"):
            key, _, value = body[3:].partition(": ")
            if key == "url":
                parent.url = _unquote(value)
            continue
        if body.startswith("- text: "):
            parent.kids.append(Node("text", text=_unquote(body[len("- text: "):])))
            continue
        p = _parse(line)
        if not p:
            continue
        marks, colon, value = p["rest"].partition("]: ")
        node = Node(p["role"], _name(p["name"]), p["ref"], marks + ("]" if colon else ""), _unquote(value))
        if not colon and not p["ref"] and p["rest"].startswith(": "):
            node.text = _unquote(p["rest"][2:])
        parent.kids.append(node)
        stack.append((indent, node))
    return root


def part(snapshot, ref):
    """The lines of a snapshot from an element to the end of what is in it. Taking a snapshot of the element alone
    would make every other ref on the page useless."""
    whole = snapshot.splitlines()
    at = next((i for i, line in enumerate(whole) if f"[ref={ref}]" in line), None)
    if at is None:
        return ""
    depth = len(whole[at]) - len(whole[at].lstrip())
    end = next((i for i in range(at + 1, len(whole)) if len(whole[i]) - len(whole[i].lstrip()) <= depth), len(whole))
    return "\n".join(line[depth:] for line in whole[at:end])


def words(node):
    """All text of a node and what is in it, once."""
    own = [node.name or node.text]
    if not node.name:
        own += [words(kid) for kid in node.kids]
    return " ".join(" ".join(own).split())


def _quoted(text, limit=120):
    text = " ".join(text.split())
    return '"' + (text if len(text) <= limit else text[:limit] + "…").replace('"', '\\"') + '"'


def _control(node):
    """One usable element, as it is printed: ref, role, name, value and state."""
    name = node.name
    value = node.text
    options = [kid for kid in node.kids if kid.role == "option"] if node.role == "combobox" else []
    if node.role in ("textbox", "searchbox", "combobox", "spinbutton", "slider") and not options:
        value = value or " ".join(filter(None, (words(kid) for kid in node.kids)))
    elif not name:
        name, value = words(node), ""
    role = node.role if node.role in INTERACTIVE else "clickable"
    out = f"{node.ref} {role}" + (f" {_quoted(name)}" if name else "")
    if options:
        chosen = next((o.name for o in options if "[selected]" in o.rest), "")
        shown = " | ".join(o.name for o in options[:_OPTIONS])
        more = f" | … {len(options) - _OPTIONS} more" if len(options) > _OPTIONS else ""
        out += f" = {_quoted(chosen)} ({shown}{more})"
    elif value and value != name:
        out += f" = {_quoted(value, 200)}"
    states = [s.replace("expanded=false", "collapsed") for s in _MARKS.findall(node.rest)]
    return out + (f" [{', '.join(states)}]" if states else "")


def _is_wrapper(node):
    """A clickable box around controls of its own is a box, not one more control."""
    return node.role not in INTERACTIVE and any(_has_control(kid) for kid in node.kids)


def _has_control(node):
    return (node.usable and node.role in INTERACTIVE) or any(_has_control(kid) for kid in node.kids)


def _inline(node, said):
    """A node's content as pieces of one line, or None when it needs lines of its own."""
    if node.usable and not _is_wrapper(node):
        return [(_control(node), node)]
    if node.role == "text":
        return [(node.text, None)] if node.text and node.text != said else []
    if node.role in ("table", "grid", "list", "dialog", "iframe", "heading", "form"):
        return None
    held = any(_has_control(kid) for kid in node.kids)
    if held and node.name and node.role in _PLACES:
        return None
    out = []
    if node.name and not held:
        return [(node.name, None)]  # a cell with controls in it is named after them, so its content says it all
    if node.text:
        out.append((node.text, None))
    for kid in node.kids:
        part = _inline(kid, said)
        if part is None:
            return None
        out += part
    return out


def lines(snapshot):
    """The whole page as Lines."""
    out = []

    def add(depth, text, refs=(), path=(), role=""):
        out.append(Line("  " * depth + text, tuple(refs), path, role))

    def walk(node, depth, path):
        role = node.role
        if node.usable and not _is_wrapper(node):
            label = node.name.casefold()
            if label and out and not out[-1].refs and out[-1].text.strip().casefold() == label:
                out.pop()  # its label, which is its name
            add(depth, _control(node), [node], path, role)
            for kid in node.kids:
                if role not in ("textbox", "searchbox", "combobox") and _has_control(kid):
                    walk(kid, depth + 1, path)
            return
        if role == "text":
            text = " ".join(node.text.split())
            if text and not (out and any(text.casefold() == n.name.casefold() for n in out[-1].refs)):
                add(depth, text, path=path)
            return
        if role == "heading":
            add(depth, "## " + words(node), path=path, role=role)
            for kid in node.kids:
                if _has_control(kid):
                    walk(kid, depth, path)
            return
        if role in ("img", "image") and node.name:
            add(depth, f"image {_quoted(node.name)}", path=path, role=role)
            return
        if role == "row" or role in ("listitem", "paragraph", "option", "definition", "term"):
            cells = node.kids if role == "row" else [node]
            parts = [_inline(cell if role == "row" else Node("generic", node.name, None, "", node.text, "", node.kids), "")
                     for cell in cells]
            if all(part is not None for part in parts):
                shown = [" ".join(text for text, _ in part) for part in parts]
                text = " | ".join(shown) if role == "row" else shown[0]
                if text.strip(" |"):
                    add(depth, " ".join(text.split()), [n for part in parts for _, n in part if n], path, role)
                return
        place = role in _PLACES and (node.name or role in _SPOKEN) and node.ref
        if place:
            simple = node.text or (words(node) if not any(_has_control(k) for k in node.kids) and role in ("alert", "status") else "")
            if role in ("alert", "status"):
                if simple:
                    add(depth, f"{role}: {simple}", path=path, role=role)
                    return
                if not node.kids:
                    return
            add(depth, f"{node.ref} {role}" + (f" {_quoted(node.name)}" if node.name else "") + ":", [node], path, role)
            depth, path = depth + 1, (*path, node.name or role)
        elif node.name:
            add(depth, node.name, path=path, role=role)
        if node.text and node.role != "root":
            add(depth, node.text, path=path, role=role)
        for kid in node.kids:
            walk(kid, depth, path)

    walk(tree(snapshot), 0, ())
    return out


def _size(shown):
    return sum(len(line) + 1 for line in shown)


def shorten(page, limit=FULL, numbered=True):
    """The page's lines as text of about ``limit`` chars. The longest runs of like lines (rows, list items, cards)
    lose their middle first, then the middle of the page goes; every gap says which lines it left out, or how many when the lines are not ``numbered`` (a list of changes)."""
    def gap(start, end):
        if numbered:
            return f"… lines {start + 1}-{end} of {len(page)} not shown"
        return f"… {end - start} more changed lines"

    size = _size(line.text for line in page)
    if size <= limit:
        return "\n".join(line.text for line in page)
    keep = [True] * len(page)
    runs, start = [], 0
    for i in range(1, len(page) + 1):
        if i == len(page) or not _alike(page[i], page[start]):
            if i - start > sum(_KEEP) + 2:
                runs.append((sum(len(line.text) for line in page[start:i]), start, i))
            start = i
    for _, a, b in sorted(runs, reverse=True):
        lo, hi = a + _KEEP[0], b - _KEEP[1]
        saved = _size(page[i].text for i in range(lo, hi)) - len(gap(lo, hi)) - 1
        if saved <= 0:
            continue
        keep[lo:hi] = [False] * (hi - lo)
        size -= saved
        if size <= limit:
            break
    if size > limit:
        # Reserve the widest possible central gap. Charge other gaps only
        # when the next retained line makes them part of the head or tail.
        budget = limit - len(gap(len(page) - 1 if numbered else 0, len(page))) - 1
        left = [i for i, k in enumerate(keep) if k]
        size, head, tail = 0, 0, len(left)
        while head < tail:
            i = left[head]
            start = left[head - 1] + 1 if head else 0
            cost = len(page[i].text) + 1 + (len(gap(start, i)) + 1 if start < i else 0)
            if size + cost > budget * 0.75:
                break
            size += cost
            head += 1
        while tail > head:
            i = left[tail - 1]
            end = left[tail] if tail < len(left) else len(page)
            cost = len(page[i].text) + 1 + (len(gap(i + 1, end)) + 1 if i + 1 < end else 0)
            if size + cost > budget:
                break
            size += cost
            tail -= 1
        for i in left[head:tail]:
            keep[i] = False
    out, i = [], 0
    while i < len(page):
        if keep[i]:
            text = page[i].text
            out.append(text if len(text) <= limit else text[:limit] + "…")
            i += 1
            continue
        end = i
        while end < len(page) and not keep[end]:
            end += 1
        out.append(gap(i, end))
        i = end
    return "\n".join(out)


def _alike(a, b):
    return a.role == b.role and a.path == b.path and bool(a.refs) == bool(b.refs)


def between(page, first, last, limit=PART):
    """Lines ``first`` to ``last`` counted from 1, as the gaps of ``shorten`` count them."""
    part = page[max(0, first - 1):last]
    size = 0
    for i, line in enumerate(part):
        size += len(line.text) + 1
        if size > limit:
            return "\n".join(line.text for line in part[:i]) + f"\n… lines {first + i}-{min(last, len(page))} not shown"
    return "\n".join(line.text for line in part)


def contains(page, text):
    """For waits and expectations, a single hit suffices."""
    wanted = " ".join(text.split()).casefold()
    return any(wanted in line.text.replace('\\"', '"').casefold() for line in page)


def find(page, text, most=FOUND):
    """The lines that hold ``text``, each with the place it is in. Upper and lower case count as the same."""
    wanted = " ".join(text.split()).casefold()
    hits = [i for i, line in enumerate(page) if wanted in line.text.replace('\\"', '"').casefold()]
    out, place = [], None
    for i in hits[:most]:
        above = page[i].path[-1] if page[i].path else next(
            (page[j].text.strip("# ") for j in range(i - 1, -1, -1) if page[j].role == "heading"), "")
        if above != place and above:
            out.append(f"in {_quoted(above, 60)}:")
        place = above
        out.append(page[i].text.strip() if len(page[i].text) < 600 else _around(page[i].text, wanted))
    if len(hits) > most:
        out.append(f"… {len(hits) - most} more")
    return "\n".join(out), len(hits)


def _around(text, wanted):
    plain = text.replace('\\"', '"')
    folded = plain.casefold()
    at = folded.find(wanted)
    if len(plain) != len(text) or len(folded) != len(plain):
        # Search offsets count unescaped, case-folded characters. Keep the
        # excerpt in the original spelling, including quotes and refs.
        offset = 0
        for i, char in enumerate(text):
            if char == "\\" and text.startswith('\\"', i):
                continue
            offset += len(char.casefold())
            if offset > at:
                at = i
                break
    return "…" + text[max(0, at - 200):at + 300] + "…"


def changes(before, after):
    """What differs between two pages, as lines: ``+`` new, ``~`` the same element with another state, ``-`` gone."""
    a, b = [line.text for line in before], [line.text for line in after]
    head = 0
    while head < min(len(a), len(b)) and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    old, new = before[head:len(a) - tail], after[head:len(b) - tail]
    ops = difflib.SequenceMatcher(None, [l.text for l in old], [l.text for l in new],
                                  autojunk=len(old) + len(new) > 2_000).get_opcodes()
    known = {n.ref for l in old for n in l.refs}
    kept = {n.ref for l in new for n in l.refs}
    out = []
    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal":
            continue
        gone = [l.text.strip() for l in old[i1:i2] if not l.refs or not any(n.ref in kept for n in l.refs)]
        if len(gone) > 3:
            gone = [gone[0][:80], f"… and {len(gone) - 1} more lines gone"]
        out += ["- " + text[:120] for text in gone]
        for line in new[j1:j2]:
            same = line.refs and any(n.ref in known for n in line.refs)
            out.append(Line(("~ " if same else "+ ") + line.text.strip(), line.refs, line.path, line.role))
    return [line if isinstance(line, Line) else Line(line, role="gone") for line in out]


def controls(page):
    """Every node with a ref that is printed, in page order."""
    return [node for line in page for node in line.refs]


def label(node):
    return node.name or words(node)


def match(page, name, role=None):
    """The controls a name means: those named exactly so, else those that differ in case only, else those that hold
    it. A place (a dialog, a group) counts only when no control has the name."""
    wanted = " ".join(name.split())
    pool = [n for n in controls(page) if role is None or n.role == role or (role == "clickable" and n.role not in INTERACTIVE)]
    for nodes in ([n for n in pool if n.usable], [n for n in pool if not n.usable]):
        for same in (lambda t: t == wanted, lambda t: t.casefold() == wanted.casefold(),
                     lambda t: wanted.casefold() in t.casefold()):
            hits = [n for n in nodes if same(label(n))]
            if hits:
                # Chrome names a list after what is in it, so a list and its only option share a name
                return [n for n in hits if n.role != "listbox"] or hits
    return []


def beside(snapshot, page, nodes, text):
    """Those of ``nodes`` that ``text`` is next to: in a row, a card or a section with it that holds no other of them,
    or under a heading with it."""
    return beside_labels(snapshot, page, nodes, text)[0]


def beside_labels(snapshot, page, nodes, text):
    """Return the matches and the actual nearby text that identified each ref."""
    refs, wanted = {n.ref for n in nodes}, " ".join(text.split()).casefold()
    if not wanted:
        return [], {}
    root = tree(snapshot)
    word = re.compile(rf"(?<!\w){re.escape(wanted)}(?!\w)")
    checks = [lambda t: t == wanted, word.search]
    # A missing R-12 must not silently resolve to R-120.
    if not any(c.isdecimal() for c in wanted):
        checks.append(lambda t: wanted in t)

    def collect(same):
        # Printed lines flatten away the end of a row, so use the tree for headings too.
        found = {}
        under = None

        def walk(node):
            nonlocal under
            if node.role == "heading":
                title = words(node)
                under = title if same(title.casefold()) else None
            if node.ref in refs:
                if under:
                    found[node.ref] = under
                return None, {node.ref}
            previous = under
            labels = (" ".join(t.split()) for t in (node.name, node.text) if t)
            told = next((t for t in labels if same(t.casefold())), None)
            inside = set()
            for kid in node.kids:
                kid_told, kid_inside = walk(kid)
                told, inside = told or kid_told, inside | kid_inside
            if told and len(inside) == 1:
                # The innermost match is more specific than a section summary.
                found.setdefault(next(iter(inside)), told)
            if node.role in ("row", "listitem", "article"):
                # Neither nearby text nor an inner heading labels the next record.
                under = previous
                return None, inside
            if node.role == "heading":
                # Only controls under this heading can use its label.
                return None, inside
            return told, inside

        walk(root)
        return found

    for same in checks:
        found = collect(same)
        if found:
            return [n for n in nodes if n.ref in found], found
    return [], {}


def named(snapshot, ref):
    """(role, name, what it is next to or None) that means this element and no other on the page, or None."""
    page = lines(snapshot)
    node = next((n for n in controls(page) if n.ref == ref), None)
    name = " ".join(label(node).split()) if node else ""
    if not name:
        return None
    if len(name) > 80:
        name = name[:80].rsplit(" ", 1)[0]
    role = node.role if node.role in INTERACTIVE or not node.usable else "clickable"
    alike = match(page, name, role)
    if [n.ref for n in alike] == [ref]:
        return role, name, None
    refs = {n.ref for n in alike}

    def around(node):
        """The largest part of the page that holds this element and none like it: (the elements in it, that part)."""
        if node.ref in refs:
            return {node.ref}, node if node.ref == ref else None
        inside, best = set(), None
        for kid in node.kids:
            kid_inside, kid_best = around(kid)
            inside, best = inside | kid_inside, best or kid_best
        return inside, node if inside == {ref} else best

    def texts(node):
        if node.ref != ref:
            yield from filter(None, (" ".join(node.name.split()), " ".join(node.text.split())))
            for kid in node.kids:
                yield from texts(kid)

    heading = None
    for line in page:
        heading = line.text.strip("# ") if line.role == "heading" else heading
        if any(n.ref == ref for n in line.refs):
            break
    _, box = around(tree(snapshot))
    said = list(dict.fromkeys(texts(box) if box else ()))
    # the texts of the row's cells rather than the row's own name, which holds all of them
    for text in [t for t in said if 1 < len(t) <= 60 and name not in t][:15] + [heading]:
        if text and [n.ref for n in beside(snapshot, page, alike, text)] == [ref]:
            return role, name, text
    return None


def near(page, name, most=3):
    """The controls whose names come closest to one that nothing has."""
    wanted, scored = " ".join(name.split()).casefold(), []
    for node in controls(page):
        text = " ".join(label(node).split()).casefold()
        if node.usable and text:
            score = difflib.SequenceMatcher(None, wanted, text[:200]).ratio()
            shared = {w for w in wanted.split() if len(w) > 2} & set(text.split())
            scored.append((score + 0.3 * bool(shared), node))
    return [node for score, node in sorted(scored, key=lambda s: -s[0])[:most] if score >= 0.55]


def describe(node):
    return _control(node) if node.usable else f"{node.ref} {node.role} {_quoted(label(node))}"
