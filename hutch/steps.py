"""Several steps on a page in one call, written one a line, and what the page shows afterwards.

    type "Full name" "Mira Vogt"
    select "Country" "Switzerland"
    click "Create account" => "Welcome"

An element is named by its ref (e12), by its ref and name (e12 "Save", checked before anything is done), or by its name
alone when only one element has it. A step waits for its element, so a line can name what an earlier line brings up.
The first line that cannot be done as written ends the run, and the answer says which."""

import asyncio
import contextlib
import difflib
import functools
import inspect
import json
import os
import re
import time
from uuid import uuid4

from . import driver as _driver
from . import news as _news
from . import reader
from . import routes as _routes
from ._tasks import cancel_and_drain, drain
from .errors import NotFound, NotReady, UsageError

HELP = '''One step a line. TARGET is a ref (e12), a ref with its name (e12 "Save") or a name ("Save", button "Save",
"Delete" in "INV-12" for the one in that row or card).
open URL | back | forward | reload
look | look TARGET | look 40-200 (lines of a long page)
find "words" (the lines that hold them) | news [TARGET] (only what is new since the last news)
read EXPRESSION (JavaScript that can't change anything, such as document.links.length)
click TARGET | doubleclick TARGET | rightclick TARGET | hover TARGET
type TARGET "text" [enter] (replaces the text; dates as 2027-03-01)
replace TARGET "old words" "new words" (changes only that part)
select TARGET "option" | check TARGET | uncheck TARGET
press Enter | press TARGET Control+a (a key has no quotes)
scroll [up] [2] | scroll [up] [TARGET] until "text"
drag TARGET to TARGET | upload TARGET "/path"
wait "text" [seconds] | wait gone "text"
dialog accept ["text"] (before the step that opens it; confirm and prompt are dismissed otherwise)
tab | tab 1 | tab close
route NAME word="value" (a job kept with save_route)
Any step can end in => "text": it must then show within 10 s.'''

STEPS_MAX = 40
FIND_WAIT = 5.0       # s a step waits for the element it names
EXPECT_WAIT = 10.0
READ_MAX = 12_000     # characters of what read gives
RUN_MAX = 150.0
_TOKEN = re.compile(r'\s*(?:"((?:[^"\\]|\\.)*)"|(=>)|(\S+))')
_REF = re.compile(r"^(?:f\d+)?e\d+$")
_RANGE = re.compile(r"^(\d+)-(\d+)$")
_VERBS = frozenset({"open", "back", "forward", "reload", "look", "find", "news", "read", "click", "doubleclick", "rightclick", "hover",
                    "type", "replace", "select", "check", "uncheck", "press", "scroll", "drag", "upload", "wait", "dialog", "tab"})
_ALSO = {"set": "type", "key": "press", "toggle": "check"}   # understood as well, for agents that know them from programs
_READS = frozenset({"look", "find", "news", "read", "dialog"})
_EDITS = frozenset({"type", "replace", "select", "check", "uncheck"})

# A wheel affects the scrollable ancestor beneath the pointer. Keep the shortest
# visible window and the positions of its ancestors across same-origin frames.
_SCROLL_PORT_JS = """() => {
    const offsets = [];
    let height = innerHeight;
    for (let root = document; root;) {
        if (root.nodeType === 9) {
            const win = root.defaultView;
            height = Math.min(height, win.innerHeight);
            offsets.push(win.scrollY, (root.scrollingElement || root.documentElement).scrollHeight);
        }
        const path = root.querySelectorAll(':hover');
        for (const el of path) {
            if (el.clientHeight > 0 && el.scrollHeight > el.clientHeight &&
                ['scroll', 'auto', 'overlay'].includes(getComputedStyle(el).overflowY)) {
                height = Math.min(height, el.clientHeight);
                offsets.push(el.scrollTop, el.scrollHeight);
            }
        }
        const leaf = path[path.length - 1];
        root = leaf?.shadowRoot || (leaf?.localName === 'iframe' && leaf.contentDocument);
    }
    return [Math.max(1, height), offsets];
}"""

_KIND_JS = """e => ({tag: e.tagName, type: (e.type || '').toLowerCase(),
    suggests: e.getAttribute('role') === 'combobox' || e.type === 'search' || !!e.getAttribute('aria-autocomplete')
        || !!e.getAttribute('list') || e.getAttribute('role') === 'searchbox'})"""
# Changes the one place where ``old`` stands. Everything up to the change happens without a pause for the page, apart
# from a moment in which an editor learns what is marked, and is checked again after it.
_REPLACE_JS = r"""async (e, [old, next]) => {
    const plain = n => n.matches('textarea, input') || n.isContentEditable;
    if (!plain(e)) {
        const inside = [...e.querySelectorAll('textarea, input, [contenteditable=""], [contenteditable=true]')];
        if (inside.length !== 1) return {no: 'it is not a field with text'};
        e = inside[0];
    }
    const box = 'value' in e, sleep = ms => new Promise(done => setTimeout(done, ms));
    if (e.type === 'password') return {no: 'a password is typed whole, with type'};
    if (box && (e.readOnly || e.disabled || /^(checkbox|radio|file|button|submit|range|color|date|time|month|week|datetime-local)$/.test(e.type)))
        return {no: 'its text can\'t be changed'};
    const read = () => {
        if (box) return {text: e.value.replace(/\u00a0/g, ' ')};
        const at = [], block = n => { while (n !== e && getComputedStyle(n).display.startsWith('inline')) n = n.parentElement; return n; };
        let text = '', last = null;
        const put = (c, n, i) => { text += c; at.push([n, i]); };
        const walk = document.createTreeWalker(e, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
        for (let n = walk.nextNode(); n; n = walk.nextNode()) {
            if (n.nodeType === 1) { if (n.tagName === 'BR') put('\n'); continue; }
            const p = n.parentElement;
            if (!p.isContentEditable || (p.checkVisibility && !p.checkVisibility())) { put('\ufffc'); continue; }
            const own = block(p), keep = /pre|break-spaces/.test(getComputedStyle(p).whiteSpace);
            if (last && own !== last) put('\n');
            last = own;
            for (let i = 0; i < n.data.length; i++) {
                const c = n.data[i];
                if (keep ? c === '\u00a0' : /\s/.test(c)) { if (keep || c === '\u00a0' || !/\s$/.test(text)) put(' ', n, i); }
                else put(c, n, i);
            }
        }
        return {text, at};
    };
    const word = c => !!c && /[\p{L}\p{N}\p{M}_]/u.test(c), last = s => [...s.slice(-2)].pop(), first = s => String.fromCodePoint(s.codePointAt(0));
    old = old.replace(/\u00a0/g, ' ');
    const places = text => {
        const whole = []; let any = 0;
        for (let i = text.indexOf(old); i >= 0; i = text.indexOf(old, i + 1)) {
            any++;
            const before = text.slice(0, i), after = text.slice(i + old.length);
            if (!(before && word(last(before)) && word(first(old))) && !(after && word(first(after)) && word(last(old)))) whole.push(i);
        }
        return [whole, any];
    };
    const was = read(), [whole, any] = places(was.text);
    if (whole.length !== 1) return {no: whole.length ? `OLD is in it ${whole.length} times; give more of the words around it`
        : any ? 'OLD is in it only as a part of longer words' : 'OLD is not in it'};
    const from = whole[0], to = from + old.length, wanted = was.text.slice(0, from) + next + was.text.slice(to);
    const root = e.getRootNode(), marked = () => root.getSelection ? root.getSelection() : getSelection();
    const mark = now => {
        e.focus();
        if (box) {
            try { e.setSelectionRange(from, to); return true; } catch { e.select(); return false; }  // an e-mail address, say
        }
        const range = document.createRange(), [a, i] = now.at[from], [b, j] = now.at[to - 1];
        range.setStart(a, i); range.setEnd(b, j + 1);
        const s = marked(); s.removeAllRanges(); s.addRange(range);
        return true;
    };
    let part = mark(was);
    await sleep(box ? 0 : 40);
    const now = read();
    if (now.text !== was.text || root.activeElement !== e && !e.contains(root.activeElement)) return {no: 'the page changed it at the same moment'};
    part = mark(now);
    const write = part ? next : e.value.slice(0, from) + next + e.value.slice(to);
    document.execCommand(write ? 'insertText' : 'delete', false, write);
    await sleep(100);
    const solid = t => t.replace(/\s/g, ''), holds = read().text;
    if (solid(holds) === solid(was.text) && solid(wanted) !== solid(was.text)) return {no: 'the page did not take the change'};
    return {kept: solid(holds) === solid(wanted)};
}"""
_COVER_JS = r"""e => {
    const r = e.getBoundingClientRect();
    const top = e.getRootNode().elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    if (!top || e === top || e.contains(top) || top.contains(e)) return '';
    if ([...(e.labels || []), e.closest('label')].some(l => l && l.contains(top))) return '';
    const box = top.closest('dialog,[role=dialog],[role=alertdialog],[aria-modal=true]') || top;
    const name = box.getAttribute('aria-label') || (box.innerText || '').replace(/\s+/g, ' ').trim() || box.id || '';
    return `${box.getAttribute('role') || box.tagName.toLowerCase()} "${name.slice(0, 60)}"`;
}"""


# Shared by the approval check and the last focus check before a keypress.
_SUBMISSION_JS = r"""
    const up = n => n.assignedSlot || n.parentNode || n.host;
    const near = (n, css) => { for (; n && n !== document; n = up(n)) if (n.matches && n.matches(css)) return n; return null; };
    const text = n => (n.getAttribute('aria-label') || n.value || n.innerText || n.title || n.alt || '').replace(/\s+/g, ' ').trim();
    const sends = n => n && !n.disabled && n.form && (n.tagName === 'BUTTON' ? n.type === 'submit'
        : n.tagName === 'INPUT' && (n.type === 'submit' || n.type === 'image'));
    let button = null;
    const pressed = near(e, 'button, input');
    const labelled = near(e, 'label')?.control;
    if (does === 'click' || does === 'space') button = sends(pressed) ? pressed : sends(labelled) ? labelled : null;
    if (does === 'enter') {
        if (sends(pressed)) button = pressed;
        else if (e.tagName === 'INPUT' && e.form && !['button', 'reset', 'file', 'color'].includes(e.type)) {
            const first = [...e.getRootNode().querySelectorAll('button, input')].find(n => n.form === e.form
                && (n.type === 'submit' || n.type === 'image'));
            button = first ? (first.disabled ? null : first) : '';
        }
    }
    const form_button = button === '' ? '' : button ? text(button) || 'unnamed button' : null;
    let submission = null;
    const form = button === '' ? e.form : button?.form;
    if (form) {
        // A field named "action" can hide form.action. Read the native properties.
        const value = key => Reflect.get(HTMLFormElement.prototype, key, form);
        const effective = (key, override) => button && button.hasAttribute('form' + key) ? button[override] : value(key);
        const target = button && button.hasAttribute('formtarget') ? button.formTarget
            : Element.prototype.getAttribute.call(form, 'target') ?? document.querySelector('base[target]')?.target ?? '';
        submission = [form_button, effective('action', 'formAction'), effective('method', 'formMethod'),
            effective('enctype', 'formEnctype'), target, value('noValidate') || !!button.formNoValidate];
    }
"""

# ``values`` are the texts typed into fields that the element's name could have been made from.
_FACTS_JS = """(e, [does, focused]) => {
    if (focused && (e === document.body || e === document.documentElement)) return null;
""" + _SUBMISSION_JS + r"""
    const input = 'input:not([type=button]):not([type=submit]):not([type=reset]):not([type=image]):not([type=checkbox]):not([type=radio])';
    const fields = [], seen = new Set();
    const collect = n => { if (!n || seen.has(n)) return; seen.add(n);
        if (n.matches && (n.matches(input) || n.matches('textarea'))) fields.push(n.value);
        else if (n.isContentEditable) fields.push(n.innerText);
        if (n.shadowRoot) collect(n.shadowRoot);
        for (const kid of n.children || []) collect(kid); };
    collect(e);
    const refs = (e.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean).map(id => e.getRootNode().getElementById?.(id));
    for (const label of [...(e.labels || []), near(e, 'label'), ...refs]) collect(label);
    return {tag: e.tagName.toLowerCase(), type: (e.type || '').toString().toLowerCase(), link: near(e, 'a[href]')?.href || null,
        editable: e.isContentEditable || (!e.readOnly && !e.disabled && (e.matches(input) || e.tagName === 'TEXTAREA')),
        form_button, submission, values: fields.filter(Boolean)};
}"""
# What a click on the middle of an element would press instead of it: a control of its own inside it.
_INSIDE_JS = r"""e => {
    const r = e.getBoundingClientRect();
    let top = e.getRootNode().elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    while (top && top.shadowRoot && top !== e) { const deeper = top.shadowRoot.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        if (!deeper || deeper === top) break; top = deeper; }
    if (!top || !e.contains(top)) return '';
    for (; top && top !== e; top = top.parentNode || top.host)
        if (top.matches && top.matches('a[href], button, input, select, textarea, summary, [role=button], [role=link], [role=menuitem], [role=checkbox], [role=switch]'))
            return (top.getAttribute('aria-label') || top.innerText || top.tagName).replace(/\s+/g, ' ').trim().slice(0, 60);
    return '';
}"""
_ACTIVE_JS = """() => { let e = document.activeElement; while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
    return e; }"""
_STILL_ACTIVE_JS = "e => e.isConnected && e === (" + _ACTIVE_JS + ")()"
_FOCUSED_JS = "e => e.getRootNode().activeElement === e || (e.isContentEditable && document.activeElement?.contains(e))"
_FOCUSED_FORM_JS = "(e, does) => {" + _SUBMISSION_JS + "return {focused: (" + _FOCUSED_JS + ")(e), submission}; }"


class StepError(Exception):
    """Written for the agent: why a step was not done."""


class _UnstablePage(StepError):
    """Navigation invalidated both attempts to read the same tab."""


_FINAL_CHANGED = "the final view changed while reading. Check the tab and use look again."


class _BeforeDispatch(StepError):
    """The selected page changed before the step handler could start."""


class _ElementChanged(StepError):
    """An earlier edit changed the intended control before dispatch."""


class _ClipboardCallbackError(StepError):
    """The caller failed after the keyboard action returned."""


class _TargetChanged(StepError):
    """Element lookup finished on a different page."""


def _quote(text):
    return json.dumps(text, ensure_ascii=False)


class Target:
    def __init__(self, ref=None, name=None, role=None, beside=None):
        self.ref, self.name, self.role, self.beside = ref, name, role, beside

    def __str__(self):
        said = [self.ref, self.role, self.name and _quote(self.name), self.beside and "in " + _quote(self.beside)]
        return " ".join(filter(None, said))


class Step:
    def __init__(self, line, verb, target=None, args=(), to=None, expect=None):
        self.line, self.verb, self.target, self.args, self.to, self.expect = line, verb, target, list(args), to, expect
        self.index = 0
        self.route, self.number = None, 0   # the saved route it comes from, and which of its steps it is

    def where(self):
        return f"step {self.number} of the route {self.route['name']}" if self.route else f"line {self.index + 1}"

    def told(self):
        """The step for whoever approves it: without the text it types, which can be a password."""
        line, args = self.line, list(self.args)
        if self.verb == "type":
            line, args = f'type {self.target} "…"' + (" enter" if self.args[1] else ""), []
        elif self.verb == "replace":
            line, args = f'replace {self.target} "…" "…"', []
        elif self.verb == "dialog" and self.args[1] is not None:
            line, args = 'dialog accept "…"', self.args[:1]
        return {"index": self.index, "line": line, "verb": self.verb, "args": args,
                "types": self.verb in ("type", "replace") or (self.verb == "dialog" and self.args[1] is not None),
                "enter": self.verb == "type" and self.args[1], "expect": self.expect}


def _tokens(line):
    out, at = [], 0
    line = line.rstrip()
    while at < len(line):
        m = _TOKEN.match(line, at)
        if m[1] is not None:
            try:
                text = json.loads(f'"{m[1]}"', strict=False)
            except ValueError:
                text = re.sub(r'\\(["\\])', r"\1", m[1])  # a path such as C:\Users is meant as written
            out.append(("text", text))
        else:
            out.append(("arrow", "=>") if m[2] else ("word", m[3]))
        at = m.end()
    return out


def _target(tokens, texts_after=0):
    """Takes a target from the front of the tokens, leaving ``texts_after`` quoted texts that belong to the step."""
    if not tokens:
        raise StepError("it names no element")
    kind, value = tokens[0]
    quoted = sum(1 for t in tokens if t[0] == "text")
    if kind == "word" and _REF.match(value):
        tokens.pop(0)
        name = tokens.pop(0)[1] if tokens and tokens[0][0] == "text" and quoted > texts_after else None
        return Target(ref=value, name=name)
    role = None
    if kind == "word" and len(tokens) > 1 and tokens[1][0] == "text":
        role = tokens.pop(0)[1].lower()
        kind, value = tokens[0]
    if kind == "text":
        tokens.pop(0)
        beside = None
        if len(tokens) > 1 and tokens[0][0] == "word" and tokens[0][1].lower() == "in" and tokens[1][0] == "text":
            beside = tokens[1][1]
            if not beside.strip():
                raise StepError("in requires a non-empty label in quotes")
            del tokens[:2]
        return Target(name=value, role=role, beside=beside)
    raise StepError(f'{value!r} is neither a ref like e12 nor a name in quotes')


def _is_element(tokens):
    """Whether what ``press`` was given is an element to click: a key has no quotes. After an element's name a key in
    quotes is understood too, and so is one that no element can be called, such as " "."""
    if not tokens:
        return False
    kind, value = tokens[-1]
    if kind == "word":
        return bool(_REF.match(value))
    return bool(value.strip()) and (sum(kind == "text" for kind, _ in tokens) == 1 or tokens[-2] == ("word", "in"))


def parse(text, most=STEPS_MAX):
    """The steps of a run. Raises StepError for the first line that makes no sense, before anything is done."""
    steps = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            steps.append(_parse(line))
        except StepError as exc:
            raise StepError(f"line {len(steps) + 1} ({line[:120]}): {exc}. Nothing was done.") from None
    if not steps:
        raise StepError(f"there is no step. Nothing was done.\n{HELP}")
    if len(steps) > most:
        raise StepError(f"at most {most} steps in one call. Nothing was done.")
    return steps


def prepare(profile_dir, text):
    """The steps of a run, with those of a saved route in the place of the line that calls it."""
    lines, origins = [], []
    for line in map(str.strip, text.splitlines()):
        if line.split(None, 1)[:1] in (["route"], ["Route"]):
            try:
                name, first, given = _routes.call(line)
                route = _routes.load(profile_dir, name)
                kept = _routes.filled(route, given)
            except (UsageError, NotFound) as exc:
                raise StepError(f"{exc}. Nothing was done.") from None
            if first > len(kept):
                raise StepError(f"the route {name} has {len(kept)} steps. Nothing was done.")
            lines += kept[first - 1:]
            origins += [(route, number) for number in range(first, len(kept) + 1)]
        elif line and not line.startswith("#"):
            lines.append(line)
            origins.append((None, 0))
    own = sum(route is None for route, _ in origins)
    steps = parse("\n".join(lines), len(lines) if own <= STEPS_MAX else STEPS_MAX)
    for i, (step, (step.route, step.number)) in enumerate(zip(steps, origins)):
        step.index = i
    return steps


def _parse(line):
    if line.split(None, 1)[0].lower() == "read":
        expression = line[4:].strip()
        if expression[:1] == expression[-1:] == '"':
            with contextlib.suppress(ValueError):  # else it only starts and ends with a text
                expression = json.loads(expression, strict=False)
        if not expression:
            raise StepError("read takes a JavaScript expression")
        return Step(line, "read", args=[expression])
    tokens = _tokens(line)
    kind, said = tokens.pop(0)
    said = said.lower()
    verb = _ALSO.get(said, said)
    if kind != "word" or verb not in _VERBS:
        near = difflib.get_close_matches(said, _VERBS, 2)
        raise StepError(f"{said[:40]!r} is not a step, " + (f"there is {' and '.join(near)}" if near else
                                                            f"the steps are {', '.join(sorted(_VERBS))}"))
    expect = None
    if ("arrow", "=>") in tokens:
        at = tokens.index(("arrow", "=>"))
        rest = tokens[at + 1:]
        if len(rest) != 1 or rest[0][0] != "text":
            raise StepError('=> takes one text in quotes')
        expect, tokens = rest[0][1], tokens[:at]
    if said == "toggle":
        state = tokens.pop()[1].lower() if tokens else ""
        if state not in ("on", "off"):
            raise StepError("toggle takes an element and then on or off")
        verb = "check" if state == "on" else "uncheck"
    elif said == "press" and _is_element(tokens):
        verb = "click"
    step = Step(line, verb, expect=expect)

    def texts(least, most=None):
        got = [value for kind, value in tokens if kind == "text"]
        if len(got) != len(tokens) or not least <= len(got) <= (most or least):
            raise StepError(f"{verb} takes {'a text' if least else 'at most one text'} in quotes here")
        return got

    if verb == "open":
        if len(tokens) != 1:
            raise StepError("open takes one address")
        step.args = [tokens[0][1]]
    elif verb in ("back", "forward", "reload"):
        if tokens:
            raise StepError(f"{verb} takes nothing more")
    elif verb == "look":
        if tokens and _RANGE.match(tokens[0][1]):
            first, last = _RANGE.match(tokens.pop(0)[1]).groups()
            step.args = [int(first), int(last)]
        elif tokens:
            step.target = _target(tokens)
        if tokens:
            raise StepError("look takes one element or one range of lines")
    elif verb == "news":
        step.target = _target(tokens) if tokens else None
        if tokens:
            raise StepError("news takes at most one element")
    elif verb == "find":
        step.args = texts(1)
    elif verb in ("click", "doubleclick", "rightclick", "hover", "check", "uncheck"):
        step.target = _target(tokens)
        if tokens:
            raise StepError(f"there is more after the element: {tokens[0][1]!r}")
    elif verb == "type":
        enter = bool(tokens) and tokens[-1][0] == "word" and tokens[-1][1].lower() == "enter"
        if enter:
            tokens.pop()
        step.target = _target(tokens, 1)
        step.args = [texts(1)[0], enter]
    elif verb == "replace":
        step.target = _target(tokens, 2)
        step.args = texts(2)
        if not step.args[0].strip() or "\n" in step.args[0]:
            raise StepError("replace takes the words to change, all of one line, and then the new ones")
    elif verb == "select":
        step.target = _target(tokens, 1)
        step.args = texts(1)
    elif verb == "press":
        if not tokens:
            raise StepError("press takes a key, such as Enter or Control+a")
        step.args = [tokens.pop()[1]]
        if tokens:
            step.target = _target(tokens)
    elif verb == "scroll":
        step.args = [1, 1.0, None]
        words = []
        while tokens:
            kind, value = tokens.pop(0)
            low = value.lower() if kind == "word" else ""
            if low in ("up", "down"):
                step.args[0] = -1 if low == "up" else 1
            elif kind == "word" and re.fullmatch(r"\d+(\.\d+)?", value):
                step.args[1] = float(value)
            elif low == "until":
                step.args[2] = texts(1)[0]
                tokens.clear()
            else:
                words.append((kind, value))
        if words:
            step.target = _target(words)
    elif verb == "drag":
        at = next((i for i, t in enumerate(tokens) if t[0] == "word" and t[1].lower() == "to" and i), None)
        if at is None:
            raise StepError("drag takes two elements with the word to between them")
        source, goal = tokens[:at], tokens[at + 1:]
        step.target, step.to = _target(source), _target(goal)
        if source or goal:
            raise StepError("drag takes two elements with the word to between them")
    elif verb == "upload":
        step.target = _target(tokens, 1)
        step.args = [value for _, value in tokens]
        if not step.args:
            raise StepError("upload takes the path of a file")
    elif verb == "wait":
        gone = bool(tokens) and tokens[0] == ("word", "gone")
        if gone:
            tokens.pop(0)
        seconds = EXPECT_WAIT
        if tokens and tokens[-1][0] == "word":
            with contextlib.suppress(ValueError):
                seconds = min(60.0, float(tokens[-1][1]))
                tokens.pop()
        step.args = [texts(1)[0], seconds, gone]
    elif verb == "dialog":
        answer = tokens.pop(0)[1].lower() if tokens else ""
        if answer not in ("accept", "dismiss"):
            raise StepError("dialog takes accept or dismiss")
        step.args = [answer == "accept", (texts(0, 1) or [None])[0]]
    elif verb == "tab":
        step.args = [tokens.pop(0)[1].lower()] if tokens else []
        if tokens or (step.args and step.args[0] != "close" and not step.args[0].isdigit()):
            raise StepError("tab takes a number, or close")
    return step


class Run:
    def __init__(self, session, before=None, raw=False, retype=True, on_clipboard_shortcut=None):
        self.s = session
        self.before = before
        self.on_clipboard_shortcut = on_clipboard_shortcut
        self.clipboard_shortcut = None
        self.raw, self.retype = raw, retype
        self.now = session._clock     # stands still while a caller decides
        self.said = []        # what reading steps found, and notes
        self.acted = False    # whether the page may differ from what was last shown
        self.dismissals = 0   # dialogs that the steps want dismissed
        self.whole = False    # whether to show all of the page and not only its changes
        self._page = None     # the last snapshot's lines, until a step may have changed them
        self._before_edit = None
        self._first_edit = None
        self._raw = None
        self._pending_view = None
        self._step_page = None
        self._followed_tab = session._followed_tab
        self._typed = []
        self._used = []       # snapshots in which this step found its elements
        self._named_targets = {}  # ref -> selector and nearby text for this step's rechecks

    # --- the page ---

    async def page(self, fresh=False):
        """The active tab as reader lines."""
        if self._page is None or fresh:
            tab = self.s._require_page()
            for _ in range(2):
                url, generation = tab.url, self.s._dom_generation.get(tab)
                taken = time.monotonic()
                tree = await self.s._aria(tab)
                if url == tab.url and generation is self.s._dom_generation.get(tab):
                    self._raw = (tab, url, tree, taken)
                    self._page = reader.lines(tree)
                    break
            else:
                self._page = self._raw = None
                raise _UnstablePage("navigation interrupted the page read twice. Use look when the page settles.")
        return self._page

    async def recall(self):
        """Starts from the page as the agent last saw it when nothing has touched it since, which saves reading a big
        page again. A name that is not in it is looked up afresh, and an element is checked before it is used."""
        tab = self.s._active_page()
        seen = self.s._seen.get(tab) if tab else None
        read = self.s._read_at.get(tab) if tab else None
        if self.before is None and read and seen and seen[1] is not None and seen[0] == tab.url:
            with contextlib.suppress(Exception):
                if not await tab.evaluate(_unread_js(), read):
                    self._raw = (tab, *seen)
                    self._page = reader.lines(seen[1])

    async def _holds(self, text):
        page = await self.page(fresh=True)
        return reader.contains(page, text)

    async def resolve(self, target, wait=FIND_WAIT):
        """The node a target means. Waits for one that is not there yet."""
        node = await self._resolve(target, wait)
        page = self.s._active_page()
        if self._step_page is not None and page is not self._step_page:
            raise _TargetChanged("the target changed during lookup. Select the intended tab and look again")
        seen = self.s._seen.get(page)
        self._used += [raw for raw in (self._raw and self._raw[2], seen and seen[1]) if raw]
        return node

    async def _resolve(self, target, wait):
        if target.name is None and self.before is None:
            if await self.s.missing_refs([target.ref]):
                raise StepError(f"{target.ref} is no longer on the page")
            return reader.Node("element", "", target.ref)
        deadline = self.now() + (0 if target.name is None else wait)
        fresh = False
        while True:
            page = await self.page(fresh)
            nodes = {n.ref: n for n in reader.controls(page)}
            if target.ref in nodes:
                node = nodes[target.ref]
                if target.name is None or self._named(node, target.name):
                    return node
                raise StepError(f"{target.ref} is now {reader.describe(node)}")
            if target.ref:
                if target.name is not None:  # the name checks this ref, never selects a replacement
                    raise StepError(f"{target.ref} is no longer available. Use look or find for new refs.")
                # a ref of something that is not printed, such as a box taken from hutch_observe
                if not await self.s.missing_refs([target.ref]):
                    return reader.Node("element", "", target.ref)
                raise StepError(f"{target.ref} is no longer on the page")
            found = reader.match(page, target.name, target.role)
            labels = {}
            if target.beside and found:
                alike = found
                found, labels = reader.beside_labels(self._raw[2], page, alike, target.beside)
                if not found and self.now() >= deadline:
                    raise StepError(f"none of the {len(alike)} elements that match {reader.describe(alike[0]).split(' ', 1)[1]} "
                                    f"is with {_quote(target.beside)}, or it is with more than one of them")
            if len(found) == 1:
                self._named_targets[found[0].ref] = (target, labels.get(found[0].ref))
                return found[0]
            if len(found) > 1:
                shown = "\n".join("  " + reader.describe(n) for n in found[:8])
                more = f"\n  … {len(found) - 8} more" if len(found) > 8 else ""
                raise StepError(f"{len(found)} elements match {target}, use a ref"
                                + ("" if target.beside else ' or add in "words next to it"') + f":\n{shown}{more}")
            if self.now() >= deadline:
                near, count = reader.find(page, target.name, 5)
                close = [] if count else reader.near(page, target.name)
                raise StepError(f"nothing to use is called {target}"
                                + (f"; the page has this text:\n{near}" if count else "")
                                + ("; closest:\n" + "\n".join("  " + reader.describe(n) for n in close) if close else ""))
            await self._stir(0.25)
            fresh = True

    @staticmethod
    def _named(node, name):
        wanted, label = " ".join(name.split()).casefold(), " ".join(reader.label(node).split()).casefold()
        return wanted == label or (len(wanted) > 2 and wanted in label)

    # --- the steps ---

    def _batch_page(self, *, allow_popup):
        tab = self.s._active_page()
        followed = self.s._followed_tab
        if self._step_page is not None:
            if self._step_page.is_closed():
                raise _BeforeDispatch("closed")
            popup = followed and followed is not self._followed_tab and followed() is tab
            if tab is not self._step_page and not (allow_popup and popup):
                raise _BeforeDispatch("changed")
        self._step_page, self._followed_tab = tab, followed
        return tab

    @staticmethod
    def _candidates(target, page, raw):
        if target.ref:
            return [n for n in reader.controls(page) if n.ref == target.ref], {}
        matches = reader.match(page, target.name, target.role)
        if target.beside and matches:
            return reader.beside_labels(raw, page, matches, target.beside)
        return matches, {}

    async def _after_edit(self, step, tab):
        """An input handler can relabel, replace or duplicate a later control."""
        previous, (old_tab, url, raw, _), generation = self._before_edit
        self._before_edit = None
        if tab is not old_tab or tab.url != url or generation is not self.s._dom_generation.get(tab):
            raise _ElementChanged
        current = await self.page(fresh=True)
        self._batch_page(allow_popup=False)
        if tab.url != url or generation is not self.s._dom_generation.get(tab):
            raise _ElementChanged
        # An intervening field must not legitimize a relabelled submit.
        # Keep only the first and latest pre-edit views, even on long forms.
        views = [(previous, raw)]
        if self._first_edit and self._first_edit[0] is not previous:
            views.append(self._first_edit)
        for target in (step.target, step.to):
            if target is None:
                continue
            new, labels = self._candidates(target, current, self._raw[2])
            for view in views:
                old, prior = self._candidates(target, *view)
                if len(old) != 1:
                    continue
                if (len(new) != 1 or labels != prior
                        or (old[0].ref, old[0].role, old[0].name) != (new[0].ref, new[0].role, new[0].name)):
                    raise _ElementChanged

    async def step(self, step, last):
        self._named_targets.clear()
        tab = self._batch_page(allow_popup=True)
        # A tab number can change meaning even while the current tab stays put.
        selection = self._tab_choice(step, tab) if step.verb == "tab" and step.args else None
        if step.verb != "type":
            # before the step and never after it: a page empties a field on purpose once its text is sent
            await self._keep_typed()
        before = {"kind": "click", "started": time.time()}
        if step.verb not in _READS and tab is not None:
            with contextlib.suppress(Exception):
                await tab.evaluate(_arm_js())
        shown_before = step.expect is not None and self._page is not None and reader.contains(self._page, step.expect)
        if step.verb not in _READS:
            self.acted = True
        self.s._step = step.index
        if step.verb not in _READS:
            await self._note_masked(tab)
        # A popup can arrive while the next wait is arming. Only a wait can
        # adopt it here, before route checks and without redirecting input.
        tab = self._batch_page(allow_popup=step.verb == "wait")
        note = {"step": step, "url": tab.url if tab else "", "pages": self._used}
        self._used = []
        if step.route and step.verb != "open" and step.route["hosts"] and _routes.host_of(note["url"]) not in step.route["hosts"]:
            raise StepError(f"this route was never on {_routes.host_of(note['url']) or 'this page'}, only on "
                            + ", ".join(step.route["hosts"]))
        note["pages"] = self._used
        if self._before_edit and step.target and step.verb not in _READS:
            await self._after_edit(step, tab)
        generation = self.s._dom_generation.get(tab) if step.verb in _EDITS and tab else None
        if step.verb == "tab":
            settle = await self._tab(step, selection)
        else:
            settle = await getattr(self, f"_{step.verb}")(step)
        if step.verb not in _READS:
            if step.verb in _EDITS and self._page is not None:
                # An expectation can replace _page before the next action.
                self._before_edit = (self._page, self._raw, generation)
                if self._first_edit is None:
                    self._first_edit = (self._page, self._raw[2])
            else:
                if step.verb != "wait":
                    self._before_edit = None
                    self._first_edit = None
                self._page = None
        if last:
            await self._keep_typed()
        if step.expect is not None:
            await self._wait_text(step.expect, EXPECT_WAIT, False)
            if shown_before:
                self.said.append(f'note: "{step.expect}" was on the page before {step.verb} too')
        elif settle and (last or settle is not _TYPED):
            stirred, idle = settle if last else _BETWEEN
            tab = self.s._active_page()
            if tab is not None:
                await self.s._quick_settle(tab, "networkidle", before, stirred, idle)
        if step.verb not in ("look", "find"):  # those are for whoever thinks, a route does not
            tab = self.s._active_page()
            self.s._journal.append({**note, "after": tab.url if tab else ""})

    async def _ref(self, step, does="", target=None):
        """The ref a step may act on, once ``before`` agreed."""
        ref, _ = await self._approved_ref(step, does, target)
        return ref

    async def _approved_ref(self, step, does, target=None):
        self.s._guard_action_host(self.s._require_page())
        node = await self.resolve(target or step.target)
        return node.ref, await self.ask(step, node, does=does)

    async def ask(self, step, node=None, to=None, does="", focused=None, tab_target=None):
        """Has the caller's ``before(step, element)`` agree to a step, right before it acts. Does nothing without one.

        step: {index, line, verb, args, types, enter, expect, url, tab, to}. ``args`` and ``line`` leave out a typed text;
        ``url`` is the page's address; ``to`` is where a drag ends.
        A tab switch or close also gives ``tab_target`` with index, stream_id and target_id.
        element, or None when the step uses none: {ref, role, name, tag, type, link, editable, frame_url, form_button}.
        ``name`` never holds what is typed into a field. ``form_button`` is the button this step sends a form with, ""
        for a form without one, None when it sends none. A list the page draws itself is asked about twice, for the
        control and for the option.

        True goes on. False, a text (the reason), an exception or a cancelled callback ends the run with nothing done
        for the line, and so does a page address or an element that is no longer as it was shown."""
        if self.before is None:
            return
        tab = self.s._require_page() if node or focused else self.s._active_page()
        told = step.told()
        if tab_target is not None:
            told["tab_target"] = tab_target
        element = await self._facts(tab, node, does, focused[-1] if focused else None)
        goal = await self._facts(tab, to, "")
        told.update(url=tab.url if tab else "", tab=self.s._tab(tab) if tab else None, to=goal[0])
        with self.s.held():
            answer = asyncio.ensure_future(self._answer(told, element[0]))
            try:
                await asyncio.wait({answer})
            except asyncio.CancelledError:
                # A late yes or a cleanup error must never replace cancellation.
                await cancel_and_drain(answer)
                raise
        if answer.cancelled() or answer.exception():
            why = "it was cancelled" if answer.cancelled() else type(answer.exception()).__name__
            raise StepError(f"nobody approved it ({why})")
        if answer.result() is not True:
            raise StepError("it was not approved" + (f": {answer.result()}" if isinstance(answer.result(), str) else ""))
        self.s._require_active()
        if node is None and focused is None:
            same = tab is self.s._active_page() and (tab.url if tab else "") == told["url"]
        else:
            same = not tab.is_closed() and tab is self.s._active_page() and tab.url == told["url"]
            for known, was, how in ((node, element, does), (to, goal, "")):
                if same and known is not None:
                    try:
                        again = await self._again(known)
                        same = again is not None and await self._facts(tab, again, how) == was
                    except StepError:
                        same = False
            if same and focused is not None:
                same = await self._facts(tab, None, does, focused[-1]) == element
                for handle in focused:
                    if not same or not await handle.evaluate(_STILL_ACTIVE_JS):
                        same = False
                        break
                same = same and tab is self.s._active_page() and tab.url == told["url"]
        if not same:
            if tab_target is not None:
                raise _BeforeDispatch("changed")
            raise StepError("the page changed while it was being approved")
        return element[1]

    async def _answer(self, told, element):
        self.s._approval_task = asyncio.current_task()
        try:
            answer = self.before(told, element)
            return await answer if inspect.isawaitable(answer) else answer
        finally:
            self.s._approval_task = None

    async def _again(self, node, *, fresh=True):
        """Look for the same element. A caller that just read the page can reuse that view."""
        page = await self.page(fresh=fresh)
        if node.ref in self._named_targets:
            # A virtualized row can reuse the exact button for a different record.
            target, label = self._named_targets[node.ref]
            matches, labels = self._candidates(target, page, self._raw[2])
            if len(matches) != 1 or matches[0].ref != node.ref or labels.get(node.ref) != label:
                return None
            return matches[0]
        found = next((n for n in reader.controls(page) if n.ref == node.ref), None)
        if found is None and node.role == "element" and not await self.s.missing_refs([node.ref]):
            return node
        return found

    async def _facts(self, tab, node, does, focused=None):
        """Public approval fields and a private comparison of native submission settings."""
        if node is None and focused is None:
            return None, None
        handle = focused or await self.s._handle(tab, self.s._at(node.ref))
        try:
            facts = await handle.evaluate(_FACTS_JS, [does, focused is not None])
            if facts is None:
                return None, None
            frame = await handle.owner_frame()
            if node is None:
                role, name = await handle.evaluate("""e => [e.getAttribute('role') || '', (e.getAttribute('aria-label')
                    || [...(e.labels || [])].map(l => l.innerText).join(' ')
                    || (e.matches('button, a, summary') ? e.innerText : '') || e.title || '').replace(/\\s+/g, ' ').trim()]""")
            else:
                field = facts["editable"] or node.role in ("textbox", "searchbox", "combobox", "spinbutton")
                role, name = node.role, node.name if field and node.role != "generic" else "" if field else reader.label(node)
        finally:
            if focused is None:
                with contextlib.suppress(Exception):
                    await handle.dispose()
        for value in facts.pop("values"):
            value = " ".join(value.split())
            if value:
                name = name.replace(value, "…")
                if facts["form_button"]:
                    facts["form_button"] = facts["form_button"].replace(value, "…")
        submission = facts.pop("submission")
        public = self.s.redact({"ref": node.ref if node else None, "role": role, "name": name, **facts,
                                "frame_url": frame.url if frame else tab.url})
        return public, submission

    @contextlib.asynccontextmanager
    async def _focus(self, tab):
        """Keep the exact frame chain and key recipient until dispatch, even for the body."""
        frame, path = tab.main_frame, []
        try:
            while True:
                handle = await frame.evaluate_handle(_ACTIVE_JS)
                path.append(handle)
                element = handle.as_element()
                if element is None:
                    raise StepError("the page has no focused document. Check the tab before pressing a key.")
                frame = await element.content_frame()
                if frame is None:
                    yield path
                    return
        finally:
            for handle in reversed(path):
                with contextlib.suppress(Exception):
                    await handle.dispose()

    async def _open(self, step):
        url = step.args[0]
        if "://" not in url and not url.startswith(("about:", "data:")):
            url = ("http://" if re.match(r"(localhost|127\.|\[::1\])", url) else "https://") + url
        step.args = [url]
        await self.ask(step)
        self.whole = True
        tab = self._step_page = await self.s._goto_tab()
        await self.s._load(tab, url)
        return _LOADED

    async def _history(self, step, move):
        tab = self.s._require_page()
        await self.ask(step)
        self.whole = True
        await self.s._through_history(tab, move)
        return _LOADED

    async def _back(self, step):
        return await self._history(step, "go_back")

    async def _forward(self, step):
        return await self._history(step, "go_forward")

    async def _reload(self, step):
        tab = self.s._require_page()
        await self.ask(step)
        self.whole = True
        await self.s._navigate(functools.partial(tab.reload, wait_until="load"))
        return _LOADED

    async def _look(self, step):
        page = await self.page(fresh=True)
        if step.args:
            self.said.append(reader.between(page, *step.args))
        elif step.target is None:
            self.said.append(reader.shorten(page) or "(the page is empty)")
            self._shown()
        else:
            node = await self.resolve(step.target)
            self.said.append(reader.shorten(reader.lines(reader.part(self._raw[2], node.ref)), reader.PART))

    async def _news(self, step):
        page = await self.page(fresh=True)
        where = str(step.target) if step.target else ""
        if step.target is not None:
            node = await self.resolve(step.target)
            where = f"{node.role} {node.name}"
            page = reader.lines(reader.part(self._raw[2], node.ref))
        fresh, since = _news.update(self.s.profile_dir, self._raw[1], where, page)
        if since is None:
            self.said.append(f"first look: {len(page)} lines noted, the next news says what is new since now")
        elif not fresh:
            self.said.append(f"nothing new since {since}")
        else:
            self.said.append(f"{len(fresh)} new since {since}:\n" + reader.shorten(fresh, numbered=False))

    async def _read(self, step):
        found = await self.s.evaluate(step.args[0], read_only=True)
        said = found if isinstance(found, str) else json.dumps(found, ensure_ascii=False, separators=(",", ":"), default=str)
        self.said.append(said if len(said) <= READ_MAX else said[:READ_MAX] + f"… {len(said) - READ_MAX} more characters")

    async def _find(self, step):
        found, count = reader.find(await self.page(fresh=True), step.args[0])
        self.said.append(found if count else f'"{step.args[0]}" is not on the page now')

    async def _click(self, step):
        tab = self.s._require_page()
        self.s._guard_action_host(tab)
        try:
            node = await self.resolve(step.target)
        except StepError as exc:
            if step.line[:5].lower() == "press":
                raise StepError(f"{exc}\n(a key is written without quotes, such as press Enter)") from None
            raise
        await self._press_it(step, tab, node)
        return _CLICKED

    async def _press_it(self, step, tab, node):
        """Clicks an element that lies free, once ``before`` agreed to just that."""
        spot = await self._uncovered(tab, node)
        if self.before is not None:
            await self.ask(step, node, does="click")
            spot = await self._uncovered(tab, node)
            inside = await self.s._on(tab, self.s._at(node.ref), _INSIDE_JS)
            if inside:
                raise StepError(f"a click on it would press {json.dumps(inside, ensure_ascii=False)} inside it; name that instead")
        self.s._expire_file_chooser(tab)
        await self.s._click(tab, node.ref, spot)

    async def _uncovered(self, tab, node):
        """Waits a moment for what lies over an element to pass, then says what it is. Returns where to click."""
        deadline = self.now() + 1.5
        ref, generation = node.ref, self.s._dom_generation.get(tab)
        checked = node.role != "element"  # a bare ref has no promised name
        while True:
            spot = await self.s._click_point(tab, self.s._at(ref))
            if checked and spot.get("scrolled"):
                if self.now() >= deadline:
                    raise StepError("the control kept moving while scrolling. Look again before clicking.")
                await self._stir(0.15)
            elif spot["hit"] or not spot["clickable"]:
                return spot
            else:
                cover = await self.s._on(tab, self.s._at(ref), _COVER_JS)
                if not cover:
                    return spot
                if self.now() > deadline:
                    raise StepError(f"it is covered by {cover}")
                await asyncio.sleep(0.15)
            if checked:
                # Scrolling or waiting for a cover can recycle the row while
                # preserving the button. Re-check before getting its new point.
                self.s._require_active()
                if tab is not self.s._shown_page() or generation is not self.s._dom_generation.get(tab):
                    raise _TargetChanged("the page changed before the click. Look again.")
                again = await self._again(node)
                if again is None or (again.role, again.name) != (node.role, node.name):
                    during = "scrolling" if spot.get("scrolled") else "waiting for the cover to clear"
                    raise StepError(f"the control or record changed while {during}. Look again before clicking.")

    async def _doubleclick(self, step):
        ref = await self._ref(step, "click")
        await self.s._carried_out(self.s._require_page().dblclick(self.s._at(ref), timeout=5000))
        return _CLICKED

    async def _rightclick(self, step):
        ref = await self._ref(step)
        await self.s._carried_out(self.s._require_page().click(self.s._at(ref), button="right", timeout=5000))
        return _CLICKED

    async def _hover(self, step):
        ref = await self._ref(step)
        await self.s._carried_out(self.s._require_page().hover(self.s._at(ref), timeout=5000))
        return _CLICKED

    async def _type(self, step):
        text, enter = step.args
        ref, submission = await self._approved_ref(step, "enter" if enter else "")
        tab = self.s._require_page()
        kind = await self.s._on(tab, self.s._at(ref), _KIND_JS)
        if kind["tag"] == "SELECT":
            return await self._pick(tab, ref, text)
        if kind["type"] == "file":
            raise StepError("it takes a file; use upload")
        if kind["type"] in ("date", "time", "datetime-local", "month", "week"):
            try:
                await tab.fill(self.s._at(ref), text, timeout=4000)
            except Exception:
                example = {"date": "2027-03-01", "time": "14:30", "datetime-local": "2027-03-01T14:30",
                           "month": "2027-03", "week": "2027-W09"}[kind["type"]]
                raise StepError(f"this field takes a value written like {example}") from None
        else:
            if not self.retype:
                held = await self.s._fill_once(tab, ref, text, raw=self.raw)
                if held != "given":
                    if enter:
                        raise StepError(f"the field is {held} after typing, so Enter was not pressed")
                    self.said.append(f"note: {step.target} is {held} after typing; the page may have taken the text")
            else:
                length = await self.s._fill(tab, ref, text, pause=0, raw=self.raw)
                self._typed.append((tab, ref, text, length, time.monotonic()))
                if self.before is not None:
                    await self._keep_typed()  # within the step that was agreed to
        if enter:
            await self._keep_typed()
            await self._note_masked(tab)
            await self._still_focused(tab, ref, "enter", submission)
            await tab.keyboard.press("Enter")
            self._page = None
            return _CLICKED
        return _SUGGESTS if kind["suggests"] else _TYPED

    async def _replace(self, step):
        """Changes a part of a field's text the way a person does it: marks it and writes over it, so that everything
        around it keeps its format and the page's own undo works."""
        ref = await self._ref(step)
        tab = self.s._require_page()
        old, new = step.args
        await self.s._fillable_gate(tab, self.s._at(ref), ref)
        r = await self.s._on(tab, self.s._at(ref), _REPLACE_JS, [old, new if self.raw else self.s._secret(new, tab)])
        if r.get("no"):
            raise StepError(r["no"].replace("OLD", json.dumps(old, ensure_ascii=False)) + ", so nothing was changed")
        if not r["kept"]:
            self.said.append(f"note: {step.target} holds something else than expected after the change; look at it")
        return _TYPED

    async def _note_masked(self, tab):
        """While what a page sends is held: reads what its masked fields hold before a step that may send them, since a
        form that waits for its answer lets nobody read its page."""
        if self.s._write_rule and tab is not None:
            with contextlib.suppress(Exception):
                await self.s._remember_masked(tab)

    async def _keep_typed(self):
        """A page can clear a field a moment after it was filled. Looks at every field typed into since the last look
        once, and types again what did not stay."""
        typed, self._typed = self._typed, []
        if not typed:
            return
        await asyncio.sleep(max(0.0, 0.15 - (time.monotonic() - typed[-1][4])))
        for tab, ref, text, length, _ in typed:
            if not tab.is_closed() and not await self.s._took_value(tab, self.s._at(ref), length):
                await self.s._fill(tab, ref, text, raw=self.raw)

    async def _still_focused(self, tab, ref, does, submission):
        """A key addressed to a particular element must still go to that element."""
        if self.before is not None and does:
            check = await self.s._on(tab, self.s._at(ref), _FOCUSED_FORM_JS, does)
            if check["submission"] != submission:
                raise StepError("the form changed after approval, so the key was not pressed. Check the field before continuing.")
            focused = check["focused"]
        else:
            focused = await self.s._on(tab, self.s._at(ref), _FOCUSED_JS)
        if focused:
            return
        raise StepError("the page moved the focus to something else, so the key was not pressed")

    async def _select(self, step):
        tab = self.s._require_page()
        self.s._guard_action_host(tab)
        node = await self.resolve(step.target)
        option = step.args[0]
        if (await self.s._on(tab, self.s._at(node.ref), _KIND_JS))["tag"] == "SELECT":
            await self.ask(step, node)
            return await self._pick(tab, node.ref, option)
        # Opening a custom menu can itself replace the submit control.
        prior = self._page, self._raw
        await self._press_it(step, tab, node)
        deadline = self.now() + FIND_WAIT
        while True:
            page = await self.page(fresh=True)
            found = [n for role in ("option", "menuitem", "menuitemradio", "treeitem", "clickable")
                     for n in reader.match(page, option, role)]
            if found:
                await self._press_it(step, tab, found[0])
                self._page, self._raw = prior
                return _CLICKED
            if self.now() > deadline:
                raise StepError(f'the list has no "{option}"')
            await self._stir(0.25)

    async def _pick(self, tab, ref, option):
        try:
            await self.s._carried_out(tab.select_option(self.s._at(ref), label=option, timeout=1500))
        except Exception:
            try:
                await self.s._carried_out(tab.select_option(self.s._at(ref), option, timeout=500))
            except Exception:
                names = await self.s._on(tab, self.s._at(ref), "e => [...e.options].map(o => o.label.trim())")
                same = [n for n in names if n.casefold() == option.casefold()]
                if len(same) != 1:
                    raise StepError(f'the list has no "{option}", only: {" | ".join(names[:40])}') from None
                await self.s._carried_out(tab.select_option(self.s._at(ref), label=same[0], timeout=1500))
        return _CLICKED

    async def _check(self, step, want=True):
        tab = self.s._require_page()
        self.s._guard_action_host(tab)
        node = await self.resolve(step.target)
        ref = node.ref
        url, generation = tab.url, self.s._dom_generation.get(tab)

        async def needs_click():
            checked = await self.s._control_checked(tab, self.s._at(ref))
            self._batch_page(allow_popup=False)
            if tab.url != url or generation is not self.s._dom_generation.get(tab):
                raise _ElementChanged
            return checked != want

        if await needs_click():
            # The state read already resolved this exact ref with an action
            # deadline. A shorter presence probe can misreport it as missing.
            self.s._guard_action_host(tab)
            await self.ask(step, node, does="click")
            if self.before is not None and not await needs_click():
                return _CLICKED
            await self.s._click(tab, ref)
            if await self.s._control_checked(tab, self.s._at(ref)) != want:
                await asyncio.sleep(0.2)
                if await self.s._control_checked(tab, self.s._at(ref)) != want:
                    raise StepError(f"it was clicked and did not become {'checked' if want else 'unchecked'}")
        return _CLICKED

    async def _uncheck(self, step):
        return await self._check(step, False)

    async def _press(self, step):
        tab = self.s._require_page()
        self.s._guard_action_host(tab)
        last = "+" if step.args[0].endswith("+") else step.args[0].rsplit("+", 1)[-1]
        does = "enter" if last in ("Enter", "NumpadEnter", "\r", "\n") else "space" if last in (" ", "Space") else ""
        if step.target is not None:
            ref, submission = await self._approved_ref(step, does)
            await tab.focus(self.s._at(ref), timeout=5000)
            await self._still_focused(tab, ref, does, submission)
        elif self.before is not None:
            async with self._focus(tab) as path:
                if tab is not self.s._active_page():
                    raise _TargetChanged("the target changed while checking focus. Select the intended tab and look again")
                await self.ask(step, does=does, focused=path)
                return await self._send_key(tab, step)
        return await self._send_key(tab, step)

    async def _send_key(self, tab, step):
        try:
            await tab.keyboard.press(step.args[0])
        except Exception as exc:
            if "Unknown key" in str(exc):
                raise StepError(f"{step.args[0]!r} is not a key; keys are written like Enter, Escape, ArrowDown, "
                                "Control+a") from None
            raise
        modifier, _, key = step.args[0].partition("+")
        if modifier in ("Control", "Meta", "ControlOrMeta"):
            operation = {"c": "copy", "KeyC": "copy", "x": "cut", "KeyX": "cut"}.get(key)
            self.clipboard_shortcut = operation
            if operation and self.on_clipboard_shortcut is not None:
                try:
                    answer = self.on_clipboard_shortcut(step.index, operation)
                    if inspect.isawaitable(answer):
                        await answer
                except Exception:
                    raise _ClipboardCallbackError(
                        "clipboard callback failed after key dispatch. Check the result before retrying."
                    ) from None
        return _CLICKED

    async def _scroll(self, step):
        sign, screens, until = step.args
        tab = self.s._require_page()
        generation = self.s._dom_generation.get(tab)

        def current():
            if (tab.is_closed() or tab is not self.s._active_page()
                    or generation is not self.s._dom_generation.get(tab)):
                raise _TargetChanged("the page changed while scrolling. Look again before continuing.")

        anchor = None
        if step.target is not None:
            self.s._guard_action_host(tab)
            anchor = await self.resolve(step.target)
            await self.ask(step, anchor)
            current()
            await tab.hover(self.s._at(anchor.ref), timeout=5000)
        else:
            await self.ask(step)
        if step.target is None or until is None:
            width, height = await tab.evaluate("[innerWidth, innerHeight]")
            if step.target is None:
                current()
                await tab.mouse.move(width / 2, height / 2)
        if until is None:
            current()
            await tab.mouse.wheel(0, sign * height * 0.9 * screens)
            return _CLICKED

        still, last, deadline = 0, None, self.now() + 40
        while True:
            current()
            found = await self._holds(until)
            if anchor is not None:
                again = await self._again(anchor, fresh=False)
                if again is None or (anchor.role != "element" and (again.role, again.name) != (anchor.role, anchor.name)):
                    raise _TargetChanged("the scroll target changed. Look again before continuing.")
            current()
            if found:
                break
            port = await tab.evaluate(_SCROLL_PORT_JS)
            current()
            # Recycled rows often have identical heights and text lengths.
            state = self._raw[2], port
            still = still + 1 if state == last else 0
            last = state
            if self.now() >= deadline:
                raise StepError(f'"{until}" did not come up within the scroll time limit')
            if still >= 3 and (self.s.context is None or not self.s.context.busy()):
                raise StepError(f'"{until}" did not come up; scrolling stopped making progress')
            # Overlap successive windows so recycled rows have a chance to appear.
            await tab.mouse.wheel(0, sign * port[0] * 0.8)
            await self._stir(0.15 if not still else 0.35)
        self.said.append(reader.find(self._page, until)[0])
        self._shown()
        return None

    async def _drag(self, step):
        self.s._guard_action_host(self.s._require_page())
        source, goal = await self.resolve(step.target), await self.resolve(step.to)
        await self.ask(step, source, goal)
        await self.s._drag_to(self.s._require_page(), source.ref, goal.ref)
        return _CLICKED

    async def _upload(self, step):
        missing = [path for path in step.args if not os.path.isfile(path)]
        if missing:
            raise StepError("there is no file at the selected path")
        tab = self.s._require_page()
        target = self.s._upload_target(tab)
        ref = await self._ref(step)
        selector = self.s._at(ref, tab)
        kind = await self.s._on(tab, selector, _KIND_JS)
        self.s._check_upload(tab, target)
        if kind["type"] == "file":
            await tab.set_input_files(selector, step.args, timeout=5000)
            return _CLICKED
        self.s._claim(tab)  # its file chooser comes to us and opens no window
        stream = self.s.events
        cursor = stream.last
        await self.s._click(tab, ref)
        requests = await stream.read(after=cursor, types=["filechooser"], timeout=3)
        if not requests.items and not requests.missed and not requests.terminal:
            raise StepError("clicking it asked for no file")
        chooser = self.s._file_chooser
        if (stream is not self.s.events or requests.missed or requests.terminal or len(requests.items) != 1
                or chooser is None or chooser.page is not tab):
            raise StepError("the file chooser changed. Check the tab and request before trying again.")
        self.s._check_upload(tab, target)
        await self.s.set_files(step.args)
        return _CLICKED

    async def _wait(self, step):
        await self._wait_text(*step.args)

    async def _wait_text(self, text, seconds, gone):
        deadline = self.now() + seconds
        while await self._holds(text) == gone:
            if self.now() > deadline:
                raise StepError(f'"{text}" {"was still there" if gone else "did not show"} after {seconds:g} s')
            await self._stir(0.25)

    async def _stir(self, most):
        """Waits until the page changes, for ``most`` seconds at the longest, since frames and shadow roots change
        without a word, and for a moment at least, since some pages never stop changing."""
        tab, started = self.s._active_page(), time.monotonic()
        if tab is not None:
            key = "__hutchWait_" + uuid4().hex
            try:
                # Leave part of the budget for the response on a quiet page.
                await asyncio.wait_for(tab.evaluate(_next_change_js(), [key, most * 900]), most)
            except (Exception, asyncio.CancelledError) as exc:
                # Page timers may be suspended in background tabs. Address only
                # this wait, even if another has started on the same document.
                if not tab.is_closed():
                    release = tab.evaluate("key => { globalThis[key]?.(); }", key)
                    await drain(asyncio.create_task(asyncio.wait_for(release, 0.25)))
                if isinstance(exc, asyncio.CancelledError):
                    raise
        await asyncio.sleep(max(0.03, most - (time.monotonic() - started) if tab is None or tab.is_closed() else 0))

    async def _dialog(self, step):
        await self.ask(step)
        self.s.arm_dialog(*step.args)
        self.dismissals += not step.args[0]

    def _tab_choice(self, step, active):
        try:
            page = active if step.args[0] == "close" else self.s._indexed_tab(step.args[0])
        except (NotReady, UsageError):
            raise _BeforeDispatch("changed") from None
        if page is None or page.is_closed():
            raise _BeforeDispatch("closed")
        index, tid = self.s._tab(page), self.s._target_ids.get(page)
        if index is None or not tid or self.s.events.terminal:
            raise _BeforeDispatch("changed")
        return index, self.s.events, tid, page, page.url, self.s._dom_generation.get(page)

    async def _tab(self, step, selection):
        if not step.args:
            self.said.append("\n".join(
                f"tab {i}: {p.url}" + (" (this one)" if p is self.s._active_page() else "")
                for i, p in enumerate(p for p in self.s._pages if not p.is_closed())))
            return None
        def check():
            if self._tab_choice(step, self.s._shown_page()) != selection:
                raise _BeforeDispatch("changed")

        check()
        index, stream, tid = selection[:3]
        await self.ask(step, tab_target={"index": index, "stream_id": stream.stream_id, "target_id": tid})
        check()
        if step.args[0] == "close":
            self._step_page = await self.s._close_tab(index)
            if self._step_page is not self.s._shown_page():
                raise _TargetChanged("the selection changed during close. Check the open tabs")
        else:
            self._step_page = await self.s._activate_tab(index)
        self.whole = True
        return _CLICKED

    # --- the answer ---

    def _shown(self):
        """What was read just now is what the agent has seen of this tab."""
        tab, url, raw, taken = self._raw
        self.s._remember_snapshot(tab, url, raw, taken)
        self.whole = self.acted = False

    async def show(self, *, defer=False):
        """The page as it is now, or what changed on it since the agent last saw it."""
        tab = self.s._active_page()
        if tab is None:
            return ""
        stream, generation = self.s.events, self.s._dom_generation.get(tab)
        read = await _quietly(tab.evaluate(_read_js()))
        if self.s.events is not stream or stream.terminal or tab is not self.s._active_page():
            raise _UnstablePage(_FINAL_CHANGED)
        seen = self.s._seen.get(tab)
        page = await self.page(fresh=True)
        if tab is not self._raw[0] or tab is not self.s._active_page():
            raise _UnstablePage(_FINAL_CHANGED)
        if generation is not self.s._dom_generation.get(tab):
            read = None  # the tree read retried after navigation
        self._pending_view = (stream, self.s._dom_generation.get(tab), seen, read)
        if self.whole or not seen or seen[1] is None:
            text = reader.shorten(page)
        elif seen[1] == self._raw[2]:
            text = "(nothing changed)"
        else:
            changed = reader.changes(reader.lines(seen[1]), page)
            text = reader.shorten(changed, numbered=False)
            if not changed:
                text = "(nothing changed)"
            elif len(changed) > 6 or seen[0] != tab.url:
                full = reader.shorten(page)
                if len(text) > 0.7 * len(full):
                    text = full
        if not defer:
            self.publish_view()
        return text

    def publish_view(self):
        """Advance the cache only once the rest of the final report is ready."""
        stream, generation, seen, read = self._pending_view
        tab, url, _, taken = self._raw
        if (stream is not self.s.events or stream.terminal or tab is not self.s._active_page()
                or generation is not self.s._dom_generation.get(tab) or tab.url != url):
            raise _UnstablePage(_FINAL_CHANGED)
        self.s._previous_snapshot(tab, seen, taken, "final view")
        self._shown()
        self.s._read_at[tab] = read
        self._pending_view = None


# (s without a change once the step changed something, s when it changed nothing)
_BETWEEN = (0.08, 0.05)
_LOADED = (0.12, 0.12)
_CLICKED = (0.1, 0.1)
_TYPED = (0.25, 0.25)
_SUGGESTS = (0.45, 0.45)


def _arm_js():
    from .session import _DOM_QUIET_ARM_JS
    return _DOM_QUIET_ARM_JS


async def _quietly(awaitable):
    try:
        return await awaitable
    except Exception:
        return None


def _next_change_js():
    from .session import _NEXT_CHANGE_JS
    return _NEXT_CHANGE_JS


def _read_js():
    from .session import _READ_JS
    return _READ_JS


def _unread_js():
    from .session import _UNREAD_JS
    return _UNREAD_JS


def _reason(exc):
    text = str(exc)
    if isinstance(exc, asyncio.TimeoutError) and not text:
        return "it took too long"
    lines = [line.strip(" -") for line in text.splitlines() if line.strip()]
    cover = next((line for line in lines if "intercepts pointer events" in line), "")
    return (cover or (lines[0] if lines else type(exc).__name__))[:300]


async def _closed(session, exc):
    """Whether a step failed because the browser went away; the news of that can come a moment later."""
    from .session import _is_disconnect
    if session._context is not None and _is_disconnect(exc):
        await asyncio.sleep(0.2)
    return session._context is None


async def within(now, work, deadline):
    """Awaits ``work`` until the clock ``now()`` passes ``deadline``. A session's stands still while a caller decides."""
    task = asyncio.ensure_future(work)
    try:
        while not task.done():
            left = deadline - now()
            if left <= 0:
                raise asyncio.TimeoutError
            await asyncio.wait({task}, timeout=max(0.05, left))
    except BaseException:
        # A second cancellation must not release the session while the
        # step is still unwinding an approval, input or clipboard callback.
        await cancel_and_drain(task)
        raise
    return task.result()


def _boundary(session):
    """A read-only view of the target and stream. Never acquire a tab lease for a report."""
    page = session._shown_page()
    return {"stream_id": session.events.stream_id, "cursor": session.events.last,
            "target_id": session._target_ids.get(page) if page is not None else None}


async def _steps(session, r, steps, limit, report=None):
    """Carries the steps out in order: how many were done, and why it stopped."""
    done, error, deadline = 0, None, r.now() + limit
    for i, step in enumerate(steps):
        r.clipboard_shortcut = None
        start = _boundary(session) if report is not None else None

        def record(status, reason=None):
            if report is not None:
                report.append({"index": i, "verb": step.verb, "status": status, "reason": reason,
                               "start": start, "end": _boundary(session)})
                if r.clipboard_shortcut:
                    report[-1]["clipboard_shortcut"] = r.clipboard_shortcut

        if r.now() >= deadline:
            record("not_started", "deadline")
            error = f"{step.where()} was not started because the {limit:.0f} s for one run were over"
            break
        seq = session.events.last
        try:
            await within(r.now, r.step(step, i == len(steps) - 1), deadline)
        except _ElementChanged:
            record("not_started", "element_changed")
            error = f"{step.where()} was not started because the control changed after editing. Use look and check the target."
            break
        except _BeforeDispatch as exc:
            record("not_started", f"target_{exc}")
            error = f"{step.where()} was not started because the target {exc}. Select a tab and check its state first."
            break
        except Exception as exc:
            if step.verb not in _READS:
                r.acted, r._page = True, None
            why = str(exc) if isinstance(exc, StepError) else _reason(exc)
            closed_browser = await _closed(session, exc)
            if closed_browser:
                why = "the browser was closed"
            elif isinstance(exc, asyncio.TimeoutError) and r.now() >= deadline:
                why = f"the {limit:.0f} s for one run were over"
            if isinstance(exc, asyncio.TimeoutError):
                record("uncertain", "timeout")
                error = f"{step.where()} timed out ({why}). The action may have taken effect. Check the page before retrying."
            else:
                reason = "target_changed" if isinstance(exc, _TargetChanged) else "step_error"
                if isinstance(exc, _ClipboardCallbackError):
                    reason = "clipboard_callback"
                record("uncertain", "browser_closed" if closed_browser else reason)
                line = "upload" if step.verb == "upload" else step.told()["line"][:120]
                error = f"{step.where()} ({line}) stopped: {why}"
            break
        done += 1
        refused = [e for e in session.events.since(seq, {"dialog"})
                   if e["kind"] in ("confirm", "prompt") and e["handled"] == "dismissed"]
        r.dismissals -= len(refused)
        if refused and r.dismissals < 0:
            record("stopped", "dialog_dismissed")
            error = (f"{step.where()} opened a {refused[-1]['kind']} dialog, which was dismissed"
                     + (" by whoever answers for this session" if refused[-1].get("by") == "caller"
                        else ". To accept it, write the line dialog accept before that step"))
            break
        await session._loads_over()
        if session._load_hold and await session._load_hold.answered(1.5) and (tab := session._active_page()) is not None:
            await session._quick_settle(tab, "networkidle", {"kind": "click", "started": time.time()}, *_CLICKED)
            r._page = None
        if session.events.since(seq, {"hold_lost"}):
            record("stopped", "hold_lost")
            error = f"{step.where()}: the connection that asks before anything leaves was lost, so nothing more was done"
            break
        if session._context is None:
            record("stopped", "browser_closed")
            error = f"{step.where()}: the browser was closed"
            break
        closed = [e for e in session.events.since(seq, {"load_refused"}) if e["agent"]]
        if closed:
            record("stopped", "load_refused")
            error = f"{step.where()} would have opened {closed[-1]['url'][:200]}, which was refused: {closed[-1]['reason']}"
            break
        kept = [e for e in session.events.since(seq, {"write_refused"}) if e["agent"] and e["reason"]]
        if kept:
            record("stopped", "write_refused")
            error = f"{step.where()} would have sent {kept[-1]['told']}, which was refused: {kept[-1]['reason']}"
            break
        record("completed")
    return done, error


async def run(session, text, before=None, raw=False, retype=True, limit=None, report=False, on_clipboard_shortcut=None):
    """Carries out the steps in ``text`` and says how far it got and what the page shows.

    Returns {ok, done, steps, error, url, title, said, page, notes}: ``said`` is what look and find read, ``page`` the
    page or its changes when a step may have changed it."""
    if before is not None and not callable(before):
        raise ValueError("before must be an async function")
    if on_clipboard_shortcut is not None and not callable(on_clipboard_shortcut):
        raise ValueError("on_clipboard_shortcut must be a function")
    if not isinstance(report, bool):
        raise ValueError("report must be a boolean")
    rows = [] if report else None
    steps = prepare(session.profile_dir, text)
    session._require_active()
    session._last_activity = time.time()
    r = Run(session, before, raw, retype, on_clipboard_shortcut)
    tab = r._step_page = session._active_page()
    plans, started = len(session._dialog_plans), session.events.last
    cursor = session.context.cursor if session.context else 0
    bare = [t.ref for s in steps for t in (s.target, s.to) if t is not None and t.ref and t.name is None]
    if bare and steps[0].verb != "open":
        gone = await session.missing_refs(bare)
        if gone:
            raise StepError(f"{', '.join(gone)} is no longer on the page. Nothing was done; use look or find for new refs.")
    first = steps[0]
    if first.verb != "open" and (first.expect is not None or first.verb not in {"look", "find", "news", "wait"}):
        await r.recall()
    frames = {f.url for f in tab.frames} if tab else set()
    try:
        done, error = await _steps(session, r, steps, limit or RUN_MAX, rows)
    finally:  # also when the run was cancelled: an answer must not wait for somebody else's dialog
        session._step = None
        while len(session._dialog_plans) > plans:
            session._dialog_plans.pop()
            r.said.append("note: no dialog came, so the answer for it was dropped")
    notes = []
    if session.state.value == "paused":
        # A reviewer can keep control after an approval timeout. Do not
        # inspect the page or discard the report trying to read it.
        return session.redact({
            **({"report": rows} if report else {}),
            "ok": False, "done": done, "steps": len(steps),
            "error": error or "the session is paused. Check the page after manual review.",
            "url": "", "title": "", "said": r.said, "page": "", "notes": notes, "since": started, "routes": []})
    if session.auto_clear and r.acted:
        challenge = await session._intercept_challenge()
        if challenge:
            notes.append(f"challenge: {json.dumps(challenge, default=str)[:300]}")
            r._page = None
    # a check for people comes with a new page or a new frame, or keeps a step from being done
    now = session._active_page()
    new = now is not tab or r.whole or error or (now and not {f.url for f in now.frames} <= frames)
    looking = asyncio.create_task(session.blocking_challenge()) if r.acted and new and not session.auto_clear else None
    seen = session._seen.get(now) if now else None
    view_error = None
    shown = ""
    try:
        if r.acted:
            shown = await r.show(defer=True)
    except _UnstablePage as exc:
        view_error = str(exc)
    except (*_driver.ERRORS, NotReady, asyncio.TimeoutError):
        view_error = "the final view could not be read. Check the tab and use look again."
    finally:
        held = await looking if looking else None
    if held:
        notes.append(f"a check for people holds this page ({held})")
    tab = session._active_page()
    title = ""
    if tab is not now:
        view_error = _FINAL_CHANGED
    if tab is not None and not view_error:
        stream, generation, url = session.events, session._dom_generation.get(tab), tab.url
        with contextlib.suppress(Exception):
            title = await tab.title()
        if r._pending_view is not None:
            try:
                r.publish_view()
            except (_UnstablePage, NotReady):
                view_error = _FINAL_CHANGED
        elif (tab is not session._active_page() or stream is not session.events or stream.terminal
              or generation is not session._dom_generation.get(tab) or tab.url != url):
            view_error = _FINAL_CHANGED
    if view_error:
        notes.append(view_error)
        shown = title = ""
        tab = None
    if done and session._journal and session._journal[-1]["step"] is steps[done - 1] and shown:
        session._journal[-1]["outcome"] = (seen and seen[1], r._raw[2])
    if session.context:
        failed = [e for e in session.context.network.since(cursor)
                  if e.resource_type in ("document", "xhr", "fetch") and (e.status == 0 or (e.status or 0) >= 400)
                  and "ABORTED" not in str((e.response_headers or {}).get("x-failure", ""))]
        notes += [f"failed request: {e.method} {e.url[:160]} {e.status or (e.response_headers or {}).get('x-failure', '')}"
                  for e in failed[:3]]
        notes += [f"page error: {e.message[:200]}" for e in session.context.errors.since(cursor)[:2]]
    return session.redact({
        **({"report": rows} if report else {}),
        **({"view_status": "unavailable"} if report and view_error else {}),
        "ok": error is None, "done": done, "steps": len(steps), "error": error, "url": tab.url if tab else "",
        "title": title, "said": r.said, "page": shown, "notes": notes, "since": started,
        "routes": _hints(session, steps[done] if error and done < len(steps) else None, tab)})


def _hints(session, failed, tab):
    """What the agent should know about saved routes: how to go on from one that stopped, and which there are for a site
    it comes to."""
    host = _routes.host_of(tab.url) if tab else ""
    if failed is not None and failed.route:
        route, number = failed.route, failed.number
        words = _routes.usage(route).split(" ", 2)
        on = " ".join([*words[:2], f"from={number + 1}", *words[2:]])
        return [f"Do step {number} of the route in another way" + (f", go on with {on}" if number < len(route["steps"]) else "")
                + f" and put it right with change_route {json.dumps({'name': route['name'], 'step': number, 'to': '…'}, ensure_ascii=False)}"]
    if not host or host in session._routes_told:
        return []
    session._routes_told.add(host)
    known = [r for r in map(functools.partial(_routes.load, session.profile_dir), _routes.names(session.profile_dir))
             if host in r["hosts"]]
    return [f"saved for this site: {_routes.usage(r)}" + (f"  {r['about']}" if r["about"] else "") for r in known[:5]] + (
        [f"and {len(known) - 5} more, see routes"] if len(known) > 5 else [])
