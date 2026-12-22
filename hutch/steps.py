"""Several steps on a page in one call, written one a line, and what the page shows afterwards.

    type "Full name" "Mira Vogt"
    select "Country" "Switzerland"
    click "Create account" => "Welcome"

An element is named by its ref (e12), by its ref and name (e12 "Save", checked before anything is done), or by its name
alone when only one element has it. A step waits for its element, so a line can name what an earlier line brings up.
The first line that cannot be done as written ends the run, and the answer says which."""

import asyncio
import contextlib
import json
import os
import re
import time

from . import reader

HELP = '''One step a line. TARGET is a ref (e12), a ref with its name (e12 "Save") or a name alone ("Save", button "Save").
open URL | back | forward | reload
look | look TARGET | look 40-200 (lines of a long page)
find "words"   the lines of the page that hold them, with refs
click TARGET | doubleclick TARGET | rightclick TARGET | hover TARGET
type TARGET "text" [enter]   replaces the field's text; dates as 2027-03-01
select TARGET "option" | check TARGET | uncheck TARGET
press Enter | press TARGET Control+a
scroll [up] [2] | scroll until "text"
drag TARGET to TARGET | upload TARGET "/path"
wait "text" [seconds] | wait gone "text"
dialog accept ["text"]   goes before the step that opens the dialog; confirm and prompt are dismissed otherwise
tab | tab 1 | tab close
Any step can end in => "text": it must then show within 10 s.'''

STEPS_MAX = 40
FIND_WAIT = 5.0       # s a step waits for the element it names
EXPECT_WAIT = 10.0
RUN_MAX = 150.0
_TOKEN = re.compile(r'\s*(?:"((?:[^"\\]|\\.)*)"|(=>)|(\S+))')
_REF = re.compile(r"^(?:f\d+)?e\d+$")
_RANGE = re.compile(r"^(\d+)-(\d+)$")
_VERBS = frozenset({"open", "back", "forward", "reload", "look", "find", "click", "doubleclick", "rightclick", "hover",
                    "type", "select", "check", "uncheck", "press", "scroll", "drag", "upload", "wait", "dialog", "tab"})
_READS = frozenset({"look", "find", "dialog"})
_QUIET = frozenset({"type"})   # leaves names and refs as they were

_KIND_JS = """e => ({tag: e.tagName, type: (e.type || '').toLowerCase(),
    suggests: e.getAttribute('role') === 'combobox' || e.type === 'search' || !!e.getAttribute('aria-autocomplete')
        || !!e.getAttribute('list') || e.getAttribute('role') === 'searchbox'})"""
_COVER_JS = r"""e => {
    const r = e.getBoundingClientRect();
    const top = e.getRootNode().elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    if (!top || e === top || e.contains(top) || top.contains(e)) return '';
    if ([...(e.labels || []), e.closest('label')].some(l => l && l.contains(top))) return '';
    const box = top.closest('dialog,[role=dialog],[role=alertdialog],[aria-modal=true]') || top;
    const name = box.getAttribute('aria-label') || (box.innerText || '').replace(/\s+/g, ' ').trim() || box.id || '';
    return `${box.getAttribute('role') || box.tagName.toLowerCase()} "${name.slice(0, 60)}"`;
}"""


class StepError(Exception):
    """Written for the agent: why a step was not done."""


class Target:
    def __init__(self, ref=None, name=None, role=None):
        self.ref, self.name, self.role = ref, name, role

    def __str__(self):
        return " ".join(filter(None, (self.ref, self.role, self.name and json.dumps(self.name, ensure_ascii=False))))


class Step:
    def __init__(self, line, verb, target=None, args=(), to=None, expect=None):
        self.line, self.verb, self.target, self.args, self.to, self.expect = line, verb, target, list(args), to, expect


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
    if kind == "word" and len(tokens) > 1 and tokens[1][0] == "text":
        tokens.pop(0)
        return Target(role=value.lower(), name=tokens.pop(0)[1])
    if kind == "text":
        tokens.pop(0)
        return Target(name=value)
    raise StepError(f'{value!r} is neither a ref like e12 nor a name in quotes')


def parse(text):
    """The steps of a run. Raises StepError for the first line that makes no sense, before anything is done."""
    steps = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            steps.append(_parse(line))
        except StepError as exc:
            raise StepError(f"line {len(steps) + 1} ({line[:120]}): {exc}. Nothing was done.\n{HELP}") from None
    if not steps:
        raise StepError(f"there is no step. Nothing was done.\n{HELP}")
    if len(steps) > STEPS_MAX:
        raise StepError(f"at most {STEPS_MAX} steps in one call. Nothing was done.")
    return steps


def _parse(line):
    tokens = _tokens(line)
    kind, verb = tokens.pop(0)
    verb = verb.lower()
    if kind != "word" or verb not in _VERBS:
        raise StepError("it starts with no known step")
    expect = None
    if ("arrow", "=>") in tokens:
        at = tokens.index(("arrow", "=>"))
        rest = tokens[at + 1:]
        if len(rest) != 1 or rest[0][0] != "text":
            raise StepError('=> takes one text in quotes')
        expect, tokens = rest[0][1], tokens[:at]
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
    def __init__(self, session):
        self.s = session
        self.said = []        # what reading steps found, and notes
        self.acted = False    # whether the page may differ from what was last shown
        self.dismissals = 0   # dialogs that the steps want dismissed
        self.whole = False    # whether to show all of the page and not only its changes
        self._page = None     # the last snapshot's lines, until a step may have changed them
        self._raw = None
        self._typed = []

    # --- the page ---

    async def page(self, fresh=False):
        """The active tab as reader lines."""
        if self._page is None or fresh:
            tab = self.s._require_page()
            taken = time.monotonic()
            self._raw = (tab, tab.url, await self.s._aria(tab), taken)
            self._page = reader.lines(self._raw[2])
        return self._page

    async def _holds(self, text):
        page = await self.page(fresh=True)
        return reader.find(page, text, 1)[1] > 0

    async def resolve(self, target, wait=FIND_WAIT):
        """The node a target means. Waits for one that is not there yet."""
        deadline = time.monotonic() + (0 if target.name is None else wait)
        fresh = False
        while True:
            page = await self.page(fresh)
            nodes = {n.ref: n for n in reader.controls(page)}
            if target.ref in nodes:
                node = nodes[target.ref]
                if target.name is None or self._named(node, target.name):
                    return node
                raise StepError(f"{target.ref} is now {reader.describe(node)}")
            if target.ref and target.name is None:
                # a ref of something that is not printed, such as a box taken from hutch_observe
                if not await self.s.missing_refs([target.ref]):
                    return reader.Node("element", "", target.ref)
                raise StepError(f"{target.ref} is no longer on the page")
            found = reader.match(page, target.name, target.role)
            if len(found) == 1:
                return found[0]
            if len(found) > 1:
                shown = "\n".join("  " + reader.describe(n) for n in found[:8])
                more = f"\n  … {len(found) - 8} more" if len(found) > 8 else ""
                raise StepError(f"{len(found)} elements match {target}, use a ref:\n{shown}{more}")
            if time.monotonic() >= deadline:
                near, count = reader.find(page, target.name, 5)
                raise StepError(f"nothing to use is called {target}"
                                + (f"; the page has this text:\n{near}" if count else ""))
            await asyncio.sleep(0.12)
            fresh = True

    @staticmethod
    def _named(node, name):
        wanted, label = " ".join(name.split()).casefold(), " ".join(reader.label(node).split()).casefold()
        return wanted == label or (len(wanted) > 2 and wanted in label)

    # --- the steps ---

    async def step(self, step, last):
        tab = self.s._active_page()
        if step.verb != "type":
            # before the step and never after it: a page empties a field on purpose once its text is sent
            await self._keep_typed()
        before = {"kind": "click", "started": time.time()}
        if step.verb not in _READS and tab is not None:
            with contextlib.suppress(Exception):
                await tab.evaluate(_arm_js())
        shown_before = step.expect is not None and self._page is not None and reader.find(self._page, step.expect, 1)[1]
        if step.verb not in _READS:
            self.acted = True
        settle = await getattr(self, f"_{step.verb}")(step)
        if step.verb not in _READS | _QUIET:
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

    async def _ref(self, target):
        self.s._guard_action_host(self.s._require_page())
        return (await self.resolve(target)).ref

    async def _open(self, step):
        url = step.args[0]
        if "://" not in url and not url.startswith(("about:", "data:")):
            url = ("http://" if re.match(r"(localhost|127\.|\[::1\])", url) else "https://") + url
        self.whole = True
        tab = await self.s._goto_tab()
        await self.s._load(tab, url)
        return _LOADED

    async def _history(self, move):
        tab = self.s._require_page()
        self.whole = True
        await getattr(tab, move)(wait_until="load", timeout=self.s.nav_timeout)
        return _LOADED

    async def _back(self, step):
        return await self._history("go_back")

    async def _forward(self, step):
        return await self._history("go_forward")

    async def _reload(self, step):
        return await self._history("reload")

    async def _look(self, step):
        page = await self.page(fresh=True)
        if step.args:
            self.said.append(reader.between(page, *step.args))
        elif step.target is None:
            self.said.append(reader.shorten(page))
            self._shown()
        else:
            node = await self.resolve(step.target)
            self.said.append(reader.shorten(reader.lines(reader.part(self._raw[2], node.ref)), reader.PART))

    async def _find(self, step):
        found, count = reader.find(await self.page(fresh=True), step.args[0])
        self.said.append(found if count else f'"{step.args[0]}" is not on the page now')

    async def _click(self, step):
        ref = await self._ref(step.target)
        tab = self.s._require_page()
        clickable = await self._uncovered(tab, ref)
        self.s._file_chooser = None
        await self.s._click(tab, ref, clickable)
        return _CLICKED

    async def _uncovered(self, tab, ref):
        """Waits a moment for what lies over an element to pass, then says what it is. Returns whether the element
        itself can be clicked, and not only a control it stands behind."""
        deadline = time.monotonic() + 1.5
        while await self.s._clickable(tab, f"aria-ref={ref}"):
            if (await self.s._click_point(tab, f"aria-ref={ref}")).get("hit"):
                return True
            cover = await tab.eval_on_selector(f"aria-ref={ref}", _COVER_JS)
            if not cover:
                return True
            if time.monotonic() > deadline:
                raise StepError(f"it is covered by {cover}")
            await asyncio.sleep(0.15)
        return False

    async def _doubleclick(self, step):
        await self.s._require_page().dblclick(f"aria-ref={await self._ref(step.target)}", timeout=5000)
        return _CLICKED

    async def _rightclick(self, step):
        await self.s._require_page().click(f"aria-ref={await self._ref(step.target)}", button="right", timeout=5000)
        return _CLICKED

    async def _hover(self, step):
        await self.s._require_page().hover(f"aria-ref={await self._ref(step.target)}", timeout=5000)
        return _CLICKED

    async def _type(self, step):
        text, enter = step.args
        ref = await self._ref(step.target)
        tab = self.s._require_page()
        kind = await tab.eval_on_selector(f"aria-ref={ref}", _KIND_JS)
        if kind["tag"] == "SELECT":
            return await self._pick(tab, ref, text)
        if kind["type"] == "file":
            raise StepError("it takes a file; use upload")
        if kind["type"] in ("date", "time", "datetime-local", "month", "week"):
            try:
                await tab.fill(f"aria-ref={ref}", text, timeout=4000)
            except Exception:
                example = {"date": "2027-03-01", "time": "14:30", "datetime-local": "2027-03-01T14:30",
                           "month": "2027-03", "week": "2027-W09"}[kind["type"]]
                raise StepError(f"this field takes a value written like {example}") from None
        else:
            length = await self.s._fill(tab, ref, text, pause=0)
            self._typed.append((tab, ref, text, length, time.monotonic()))
        if enter:
            await self._keep_typed()
            await tab.keyboard.press("Enter")
            self._page = None
            return _CLICKED
        return _SUGGESTS if kind["suggests"] else _TYPED

    async def _keep_typed(self):
        """A page can clear a field a moment after it was filled. Looks at every field typed into since the last look
        once, and types again what did not stay."""
        typed, self._typed = self._typed, []
        if not typed:
            return
        await asyncio.sleep(max(0.0, 0.15 - (time.monotonic() - typed[-1][4])))
        for tab, ref, text, length, _ in typed:
            if not tab.is_closed() and not await self.s._took_value(tab, f"aria-ref={ref}", length):
                await self.s._fill(tab, ref, text)

    async def _select(self, step):
        ref = await self._ref(step.target)
        tab = self.s._require_page()
        option = step.args[0]
        if (await tab.eval_on_selector(f"aria-ref={ref}", _KIND_JS))["tag"] == "SELECT":
            return await self._pick(tab, ref, option)
        await self._uncovered(tab, ref)
        await self.s._click(tab, ref)
        deadline = time.monotonic() + FIND_WAIT
        while True:
            page = await self.page(fresh=True)
            found = [n for role in ("option", "menuitem", "menuitemradio", "treeitem", "clickable")
                     for n in reader.match(page, option, role)]
            if found:
                await self.s._click(tab, found[0].ref)
                return _CLICKED
            if time.monotonic() > deadline:
                raise StepError(f'the list has no "{option}"')
            await asyncio.sleep(0.12)

    async def _pick(self, tab, ref, option):
        try:
            await tab.select_option(f"aria-ref={ref}", label=option, timeout=1500)
        except Exception:
            try:
                await tab.select_option(f"aria-ref={ref}", option, timeout=500)
            except Exception:
                names = await tab.eval_on_selector(f"aria-ref={ref}", "e => [...e.options].map(o => o.label.trim())")
                same = [n for n in names if n.casefold() == option.casefold()]
                if len(same) != 1:
                    raise StepError(f'the list has no "{option}", only: {" | ".join(names[:40])}') from None
                await tab.select_option(f"aria-ref={ref}", label=same[0], timeout=1500)
        self._page = None
        return _CLICKED

    async def _check(self, step, want=True):
        ref = await self._ref(step.target)
        tab = self.s._require_page()
        if await self.s._control_checked(tab, f"aria-ref={ref}") != want:
            await self.s._click(tab, ref)
            if await self.s._control_checked(tab, f"aria-ref={ref}") != want:
                await asyncio.sleep(0.2)
                if await self.s._control_checked(tab, f"aria-ref={ref}") != want:
                    raise StepError(f"it was clicked and did not become {'checked' if want else 'unchecked'}")
        return _CLICKED

    async def _uncheck(self, step):
        return await self._check(step, False)

    async def _press(self, step):
        tab = self.s._require_page()
        self.s._guard_action_host(tab)
        if step.target is not None:
            await tab.focus(f"aria-ref={await self._ref(step.target)}", timeout=5000)
        try:
            await tab.keyboard.press(step.args[0])
        except Exception as exc:
            if "Unknown key" in str(exc):
                raise StepError(f"{step.args[0]!r} is not a key; keys are written like Enter, Escape, ArrowDown, "
                                "Control+a") from None
            raise
        return _CLICKED

    async def _scroll(self, step):
        sign, screens, until = step.args
        tab = self.s._require_page()
        if step.target is not None:
            await tab.hover(f"aria-ref={await self._ref(step.target)}", timeout=5000)
        width, height = await tab.evaluate("[innerWidth, innerHeight]")
        if step.target is None:
            await tab.mouse.move(width / 2, height / 2)
        if until is None:
            await tab.mouse.wheel(0, sign * height * 0.9 * screens)
            return _CLICKED
        still, last, deadline = 0, None, time.monotonic() + 40
        while not await self._holds(until):
            size = (len(self._raw[2]), await tab.evaluate("[scrollX, scrollY, document.documentElement.scrollHeight]"))
            still = still + 1 if size == last else 0
            last = size
            if (still >= 3 and not self.s.context.busy()) or time.monotonic() > deadline:
                raise StepError(f'"{until}" did not come up; this is as far as the page scrolls')
            await tab.mouse.wheel(0, sign * height * 2.5)
            await asyncio.sleep(0.15 if not still else 0.35)
        self.said.append(reader.find(self._page, until)[0])
        self._shown()
        return None

    async def _drag(self, step):
        source, goal = await self._ref(step.target), await self._ref(step.to)
        await self.s._drag_to(self.s._require_page(), source, goal)
        return _CLICKED

    async def _upload(self, step):
        missing = [path for path in step.args if not os.path.isfile(path)]
        if missing:
            raise StepError(f"there is no file {missing[0]}")
        tab = self.s._require_page()
        self.s._guard_action_host(tab)
        ref = await self._ref(step.target)
        if (await tab.eval_on_selector(f"aria-ref={ref}", _KIND_JS))["type"] == "file":
            await tab.set_input_files(f"aria-ref={ref}", step.args, timeout=5000)
            return _CLICKED
        self.s._claim(tab)  # its file chooser comes to us and opens no window
        self.s._file_chooser = None
        await self.s._click(tab, ref)
        deadline = time.monotonic() + 3
        while self.s._file_chooser is None:
            if time.monotonic() > deadline:
                raise StepError("clicking it asked for no file")
            await asyncio.sleep(0.03)
        await self.s.set_files(step.args)
        return _CLICKED

    async def _wait(self, step):
        await self._wait_text(*step.args)

    async def _wait_text(self, text, seconds, gone):
        deadline, pause = time.monotonic() + seconds, 0.08
        while await self._holds(text) == gone:
            if time.monotonic() > deadline:
                raise StepError(f'"{text}" {"was still there" if gone else "did not show"} after {seconds:g} s')
            await asyncio.sleep(pause)
            pause = min(0.25, pause * 1.4)

    async def _dialog(self, step):
        self.s.arm_dialog(*step.args)
        self.dismissals += not step.args[0]

    async def _tab(self, step):
        if not step.args:
            self.said.append("\n".join(
                f"tab {i}: {p.url}" + (" (this one)" if p is self.s._active_page() else "")
                for i, p in enumerate(p for p in self.s._pages if not p.is_closed())))
            return None
        if step.args[0] == "close":
            await self.s.close_page()
        else:
            await self.s.switch_page(int(step.args[0]))
        self.whole = True
        return _CLICKED

    # --- the answer ---

    def _shown(self):
        """What was read just now is what the agent has seen of this tab."""
        tab, url, raw, taken = self._raw
        self.s._seen[tab] = (url, raw, taken)
        self.whole = self.acted = False

    async def show(self):
        """The page as it is now, or what changed on it since the agent last saw it."""
        tab = self.s._active_page()
        if tab is None:
            return ""
        page = await self.page(fresh=True)
        seen = self.s._seen.get(tab)
        full = reader.shorten(page)
        text = full
        if seen and seen[1] is not None and not self.whole:
            changed = reader.changes(reader.lines(seen[1]), page)
            text = reader.shorten(changed, numbered=False)
            if len(text) > 0.7 * len(full) and (len(changed) > 6 or seen[0] != tab.url):
                text = full
            elif not changed:
                text = "(nothing changed)"
        self._shown()
        return text


# (s without a change once the step changed something, s when it changed nothing)
_BETWEEN = (0.08, 0.05)
_LOADED = (0.12, 0.12)
_CLICKED = (0.12, 0.1)
_TYPED = (0.25, 0.25)
_SUGGESTS = (0.45, 0.45)


def _arm_js():
    from .session import _DOM_QUIET_ARM_JS
    return _DOM_QUIET_ARM_JS


def _reason(exc):
    text = str(exc)
    if isinstance(exc, asyncio.TimeoutError) and not text:
        return "it took too long"
    lines = [line.strip(" -") for line in text.splitlines() if line.strip()]
    cover = next((line for line in lines if "intercepts pointer events" in line), "")
    return (cover or (lines[0] if lines else type(exc).__name__))[:300]


async def run(session, text):
    """Carries out the steps in ``text`` and says how far it got and what the page shows.

    Returns {ok, done, steps, error, url, title, said, page, notes}: ``said`` is what look and find read, ``page`` the
    page or its changes when a step may have changed it."""
    steps = parse(text)
    session._require_active()
    session._last_activity = time.time()
    r = Run(session)
    plans, started = len(session._dialog_plans), session.events.last
    cursor = session.context.cursor if session.context else 0
    bare = [t.ref for s in steps for t in (s.target, s.to) if t is not None and t.ref and t.name is None]
    if bare and steps[0].verb != "open":
        gone = await session.missing_refs(bare)
        if gone:
            raise StepError(f"{', '.join(gone)} is no longer on the page. Nothing was done; use look or find for new refs.")
    done, error, deadline = 0, None, time.monotonic() + RUN_MAX
    for i, step in enumerate(steps):
        seq = session.events.last
        try:
            await asyncio.wait_for(r.step(step, i == len(steps) - 1), max(1.0, deadline - time.monotonic()))
        except Exception as exc:
            if step.verb not in _READS:
                r.acted, r._page = True, None
            error = f"line {i + 1} ({step.line[:120]}) was not done: {_reason(exc) if not isinstance(exc, StepError) else exc}"
            break
        done += 1
        refused = [e for e in session.events.since(seq, {"dialog"})
                   if e["kind"] in ("confirm", "prompt") and e["handled"] == "dismissed"]
        r.dismissals -= len(refused)
        if refused and r.dismissals < 0:
            error = (f"line {i + 1} opened a {refused[-1]['kind']} dialog, which was dismissed. To accept it, write the line "
                     "dialog accept before that step")
            break
    while len(session._dialog_plans) > plans:
        session._dialog_plans.pop()
        r.said.append("note: no dialog came, so the answer for it was dropped")
    notes = []
    if session.auto_clear and r.acted:
        challenge = await session._intercept_challenge()
        if challenge:
            notes.append(f"challenge: {json.dumps(challenge, default=str)[:300]}")
            r._page = None
    looking = asyncio.create_task(session.blocking_challenge()) if r.acted and not session.auto_clear else None
    try:
        shown = await r.show() if r.acted else ""
    finally:
        held = await looking if looking else None
    if held:
        notes.append(f"a check for people holds this page ({held})")
    tab = session._active_page()
    title = ""
    if tab is not None:
        with contextlib.suppress(Exception):
            title = await tab.title()
    if session.context:
        failed = [e for e in session.context.network.since(cursor)
                  if e.resource_type in ("document", "xhr", "fetch") and (e.status == 0 or (e.status or 0) >= 400)
                  and "ABORTED" not in str((e.response_headers or {}).get("x-failure", ""))]
        notes += [f"failed request: {e.method} {e.url[:160]} {e.status or (e.response_headers or {}).get('x-failure', '')}"
                  for e in failed[:3]]
        notes += [f"page error: {e.message[:200]}" for e in session.context.errors.since(cursor)[:2]]
    return session.redact({
        "ok": error is None, "done": done, "steps": len(steps), "error": error, "url": tab.url if tab else "",
        "title": title, "said": r.said, "page": shown, "notes": notes, "since": started})
