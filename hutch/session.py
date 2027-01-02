import asyncio
import contextlib
import fnmatch
import functools
import json
import logging
import os
import random
import re
import shlex
import shutil
import stat
import time
import urllib.parse
import weakref
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from . import _document_wait, _network_wait
from . import browser as _browser
from . import challenge as _challenge
from . import devtools as _devtools
from . import driver as _driver
from . import hold as _hold
from . import human as _human
from . import pipe as _pipe
from . import config as _config
from . import reader as _reader
from . import routes as _routes
from . import secrets as _secrets
from . import snapshot as _snapshot
from . import solver as _solver
from . import steps as _steps
from . import watch as _watch
from . import writes as _writes
from ._tasks import cancel_and_drain, drain
from .context import Context, Snapshot
from .errors import NotReady, UsageError
from .events import DownloadEvent, EventLog, FileRequest, ObservationBatch, _Subscribers
from .response_hook import ResponseHook

# both drivers' error classes, so isinstance() and except clauses work under either
PlaywrightError = _driver.ERRORS
TargetClosedError = _driver.TARGET_CLOSED

_log = logging.getLogger(__name__)

# a page that is slow to answer is not a page that is down: wait a minute per attempt, not Playwright's 30s
DEFAULT_NAV_TIMEOUT = 60000

# a redirect Location that means "signed out": a bounce to sign-in/out. 'auth' counts only as an endpoint
# (/auth/, /oauth2/, /authorize), never a bare substring, so an authenticated url (?authuser=0,
# /authorized-apps) is not mistaken for a login page.
_LOGIN_REDIRECT = re.compile(r"login|logout|sign[-_]?(?:in|out)|/sso(?:/|\b)|/o?auth2?/|/authorize(?:[/?]|$)", re.I)

# a tab just attached over CDP may not have its document ready; settle it before the first read (use_tab)
_ATTACH_READY_TIMEOUT = 10
# an evaluate() that never returns means the tab is navigating or its handle detached; fail loud, don't hang
_EVAL_TIMEOUT = 60
# per-frame secret scan/mask runs before many calls: cap it so one busy frame can't stall the whole command
_FRAME_EVAL_TIMEOUT = 5


def load_state():
    """1-minute load average, core count and the per-core ratio; empty where getloadavg is unavailable.

    Cloudflare Turnstile and other behavioural challenges degrade when the box is saturated, so health
    output and the optional challenge pacing read this to tell a quiet moment from a busy one.
    """
    try:
        one = os.getloadavg()[0]
    except (OSError, AttributeError):
        return {}
    cores = os.cpu_count() or 1
    load1 = round(one, 2)
    return {"load1": load1, "cores": cores, "ratio": round(load1 / cores, 2)}


_REQUEST_JS = """async ([url, method, headers, body, credentials, max]) => {
    const started = performance.now();
    try {
        const r = await fetch(url, {method, headers, body: body === null ? undefined : body, credentials,
                                    redirect: 'manual', cache: 'no-store'});
        const opaque = r.type === 'opaqueredirect';
        const text = opaque ? '' : await r.text();
        return {status: opaque ? null : r.status, url: r.url, redirected: r.redirected, headers: [...r.headers],
                size: text.length, body: text.slice(0, max), ms: Math.round(performance.now() - started)};
    } catch (e) {
        return {error: String(e), ms: Math.round(performance.now() - started)};
    }
}"""
_UNSETTABLE = frozenset({
    "accept-charset", "accept-encoding", "access-control-request-headers", "access-control-request-method",
    "connection", "content-length", "cookie", "cookie2", "date", "dnt", "expect", "host", "keep-alive", "origin",
    "referer", "te", "trailer", "transfer-encoding", "upgrade", "via", "user-agent",
})


# Element refs that hold for every program on this page. The driver numbers elements from 1 in each program that
# connects and keeps the number on the element, so a second program gives a new element a number an older one has.
# Here the page counts: the driver finds no number and assigns one, and what it assigns becomes the page's own.
# ``name`` is what the document is called in front of its refs ("" or f2), the same for every program.
_REFS_JS = """() => {
  const key = Symbol.for('hutch.refs');
  if (!globalThis[key]) {
    const s = globalThis[key] = {last: 0, name: null, of: new WeakMap()};
    const adopt = root => { for (const e of root.querySelectorAll('*')) {
      const own = Object.getOwnPropertyDescriptor(e, '_ariaRef'), was = own && own.value;
      if (was) {
        const n = +was.ref.slice(was.ref.lastIndexOf('e') + 1);
        s.of.set(e, {role: was.role, name: was.name, n: n});
        s.last = Math.max(s.last, n);
        delete e._ariaRef;
      }
      if (e.shadowRoot) adopt(e.shadowRoot);
    } };
    adopt(document);
    Object.defineProperty(Element.prototype, '_ariaRef', {configurable: true, get() {}, set(v) {
      let mine = s.of.get(this);
      if (!mine || mine.role !== v.role || mine.name !== v.name)
        s.of.set(this, mine = {role: v.role, name: v.name, n: ++s.last});
      v.ref = v.ref.slice(0, v.ref.lastIndexOf('e') + 1) + mine.n;
    }});
  }
  return globalThis[key].name;
}"""
# Another program may already have named this document.
_NAME_JS = "candidate => { (" + _REFS_JS + """)();
  const s = globalThis[Symbol.for('hutch.refs')];
  if (s.name === null) s.name = candidate;
  return s.name;
}"""
_DOCUMENT_JS = f"(e, given) => ({_NAME_JS})(given)"

_ANNOTATE_JS = """items => {
  const root = document.createElement("div");
  root.style.cssText = "position:fixed;inset:0;pointer-events:none;z-index:2147483647";
  const colors = ["#e5484d", "#3e63dd", "#30a46c", "#f76b15", "#8e4ec6", "#0090ff", "#d6409f"];
  items.forEach((b, i) => {
    const c = colors[i % colors.length];
    const box = document.createElement("div");
    box.style.cssText = `position:fixed;left:${b.x}px;top:${b.y}px;width:${b.w}px;height:${b.h}px;` +
      `outline:2px solid ${c};outline-offset:-1px`;
    const tag = document.createElement("div");
    tag.textContent = b.ref;
    tag.style.cssText = `position:fixed;left:${b.x}px;top:${Math.max(0, b.y - 15)}px;background:${c};` +
      "color:#fff;font:bold 11px/14px monospace;padding:0 3px;border-radius:2px";
    root.append(box, tag);
  });
  return root;
}"""


class ChallengeBlocked(NotReady):
    """An action on a session that a challenge paused, before a person has cleared it."""


class SessionState(Enum):
    ACTIVE = "active"
    PAUSED = "paused"
    HIBERNATED = "hibernated"


@dataclass(slots=True)
class _FileQuestion:
    chooser: object
    target: tuple
    row: dict
    seq: int
    tab: int | None
    multiple: bool
    offered: FileRequest | None = None


@dataclass
class ProxyConfig:
    server: str = ""
    username: Optional[str] = None
    password: Optional[str] = None
    bypass: Optional[str] = None


_META_FILE = "hutch_meta.json"

_DISCONNECT_PATTERNS = (
    "browser has been closed",
    "browser closed",
    "connection closed",
    "target closed",
    "page crashed",
    "execution context was destroyed",
    "frame was detached",
    "navigation failed because page crashed",
)

_SENTINEL = object()

_WS_FRAME_CAP = 200    # max frames stored per WebSocket connection
_WS_PAYLOAD_MAX = 4096  # truncation limit for individual frame payloads
_WS_CONN_CAP = 100    # connections kept; reconnecting SPAs open many
_MANY_TABS = 15       # more open tabs than this make an attach slow; say so
_OPENING = 30         # seconds after which a tab that was said to be on its way is no longer waited for
_QUIET_MAX = 10_000   # ms; a page holding a connection open (a listen channel, a chat widget) never goes quiet
_DOM_QUIET_MS = 400
_DOM_QUIET_MAX = 2_000
_SETTLE_QUIET = 0.4       # s with no DOM change and no network event, once the action stirred the page
_SETTLE_QUIET_IDLE = 0.15  # s after an action that changed nothing and sent nothing
_SETTLE_NET_QUIET = 0.05   # s after the last answer from the network: what a page then sends shows within 20 ms
_SETTLE_CAP = 2.0
_SETTLE_NAV_CAP = 5.0      # s once a document is loading
_NAV_KINDS = frozenset({"goto", "reload", "back", "forward", "set_content"})
_CLICK_KINDS = frozenset({"click", "dblclick", "tap", "frame_click", "right_click"})
_EFFECT_LIST_MAX = 50
_EFFECT_DOM_MAX = 30_000
_HEADLESS_SCREEN = (1920, 1080)  # headless Chrome otherwise reports an 800x600 window


_REF_RE = re.compile(r"^(?:f\d+)?e\d+$")
# the ref at the head of a snapshot's line, and not one that the page's own text spells
_SNAP_REF = re.compile(r"""^(\s*- '?[\w-]+(?: "(?:[^"\\]|\\.)*")?(?: \[(?!ref=)[^\]]*\])* \[ref=)(f\d+)?(e\d+)(?=\])""", re.M)


_DOM_QUIET_ARM_JS = """() => {
    const key = Symbol.for("hutch.domQuiet");
    const old = globalThis[key];
    if (old && old.observer) old.observer.disconnect();
    const state = {last: performance.now()};
    state.armed = state.last;
    state.observer = new MutationObserver(() => { state.last = performance.now(); });
    state.observer.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
    globalThis[key] = state;
    return old && old.observer ? state.last - old.last : -1;
}"""


_DOM_QUIET_WAIT_JS = """async ({quiet, limit}) => {
    const key = Symbol.for("hutch.domQuiet");
    let state = globalThis[key];
    if (!state) {
        state = {last: performance.now()};
        state.observer = new MutationObserver(() => { state.last = performance.now(); });
        state.observer.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
        globalThis[key] = state;
    }
    const started = performance.now();
    while (performance.now() - started < limit) {
        const remaining = quiet - (performance.now() - state.last);
        if (remaining <= 0) {
            state.observer.disconnect();
            delete globalThis[key];
            return true;
        }
        await new Promise(resolve => setTimeout(resolve, Math.min(remaining, 50)));
    }
    state.observer.disconnect();
    delete globalThis[key];
    return false;
}"""


# When the page was read, by the clock of this very document, or null where changes can go unseen (frames, shadow roots).
_READ_JS = """() => {
    const key = Symbol.for("hutch.domQuiet");
    let state = globalThis[key];
    if (!state || !state.observer) {
        state = {last: performance.now(), armed: -1};
        state.observer = new MutationObserver(() => { state.last = performance.now(); });
        state.observer.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
        globalThis[key] = state;
    }
    const all = document.getElementsByTagName('*');
    if (all.length > 20000 || frames.length) return null;
    for (const e of all) if (e.shadowRoot) return null;
    return [performance.timeOrigin, performance.now()];
}"""
# Both the page and the caller can end this wait. Cancelling evaluate alone
# leaves the observer alive on a quiet document.
_NEXT_CHANGE_JS = """([key, ms]) => new Promise(done => {
    const observer = new MutationObserver(finish);
    const timer = setTimeout(finish, ms);
    function finish() {
        observer.disconnect();
        clearTimeout(timer);
        delete globalThis[key];
        done();
    }
    Object.defineProperty(globalThis, key, {value: finish, configurable: true});
    observer.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
})"""
_UNREAD_JS = """([origin, read]) => { const s = globalThis[Symbol.for("hutch.domQuiet")];
    return !s || origin !== performance.timeOrigin || s.last >= read || frames.length > 0; }"""

_SETTLE_PROBE_JS = """() => {
    const key = Symbol.for("hutch.domQuiet");
    let state = globalThis[key];
    if (!state) {
        state = {last: performance.now(), armed: -1};
        state.observer = new MutationObserver(() => { state.last = performance.now(); });
        state.observer.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
        globalThis[key] = state;
    }
    return [document.readyState, performance.now() - state.last, state.last > state.armed];
}"""


_HANDOFF_ARM_JS = """() => {
    const n = window.__hutchHandoff || (window.__hutchHandoff = {pointer: 0, keys: 0, scroll: 0});
    if (!n.armed) {
        n.armed = true;
        addEventListener('pointerdown', e => { if (e.isTrusted) n.pointer++; }, true);
        addEventListener('keydown', e => { if (e.isTrusted) n.keys++; }, true);
        addEventListener('wheel', e => { if (e.isTrusted) n.scroll++; }, {capture: true, passive: true});
    }
    n.pointer = n.keys = n.scroll = 0;
}"""

_HANDOFF_READ_JS = "() => window.__hutchHandoff || null"

_FIELD_VALUES_JS = """() => Array.from(document.querySelectorAll('input, textarea'))
    .filter(e => !['hidden', 'checkbox', 'radio', 'submit', 'button', 'reset', 'file', 'image', 'range',
                   'color'].includes(e.type))
    .map(e => e.value).filter(v => v && v.length >= 6)"""


_MASKED_JS = """(arg) => {
    const out = [];
    const mode = typeof arg === 'string' ? arg : (arg && arg.mode);
    const secrets = (arg && arg.secrets) || [];
    const mask = mode === 'mask';
    const hit = (e, value, field) => {
        if (!mask) { out.push(value); return; }
        if (field) {
            e.setAttribute('data-hutch-mask-ts', e.style.getPropertyValue('-webkit-text-security'));
            e.style.setProperty('-webkit-text-security', 'disc', 'important');
        } else {
            e.setAttribute('data-hutch-mask-f', e.style.getPropertyValue('filter'));
            e.style.setProperty('filter', 'blur(8px)', 'important');
        }
        out.push(1);
    };
    const digits = s => (s || '').replace(/\\D/g, '');
    const phoney = s => /^[\\d\\s()+.\\-]+$/.test(s);
    const secretHit = val => !!val && secrets.some(sv => {
        if (val === sv) return true;
        if (!phoney(sv)) return false;  // only fuzzy-match numeric secrets; a phone reformats as you type
        const sd = digits(sv), vd = digits(val);  // compare digits-only, and the local form (country code off)
        return sd.length >= 7 && vd.length >= 7 && (sd === vd || sd.endsWith(vd) || vd.endsWith(sd));
    });
    const hint = /passw|passcode|passphrase|secret|token|api.?key|access.?key|otp|one.?time|mfa|2fa|private.?key|bearer|credential/i;
    const keyword = /\\bkeys?\\b/i;
    const verbs = /^(rotate|regenerate|roll|revoke|reveal|show|hide)\\b/i;
    const fields = 'input:not([type=hidden]),textarea,select';
    const text = n => (n.nodeType === 1 ? n.innerText || n.textContent || '' : n.nodeType === 3 ? n.textContent : '').trim();
    const keyish = v => v.length >= 16 && v.length <= 512 && !/[\\s@]/.test(v) && /[a-z]/i.test(v) && /\\d/.test(v);
    const before = e => {
        for (let n = e, depth = 0; n.parentElement && depth < 4; n = n.parentElement, depth++)
            for (let s = n.previousSibling; s; s = s.previousSibling) {
                if (s.nodeType === 1 && (s.matches(fields) || s.querySelector(fields))) return '';
                const t = text(s);
                if (t) return t.slice(-60);
            }
        return '';
    };
    const managed = e => {
        for (let n = e.parentElement, depth = 0; n && depth < 3; n = n.parentElement, depth++) {
            if (n.querySelectorAll(fields).length > (e.matches(fields) ? 1 : 0)) return false;
            for (const b of n.querySelectorAll('button,[role=button]'))
                if (verbs.test(b.getAttribute('aria-label') || b.title || text(b))) return true;
        }
        return false;
    };
    const labelled = e => [e.getAttribute('aria-label'), e.placeholder, e.title, ...[...(e.labels || [])].map(text),
        ...(e.getAttribute('aria-labelledby') || '').split(/\\s+/).map(id => {
            const l = id && e.getRootNode().getElementById(id);
            return l ? text(l) : '';
        })].join(' ').trim();
    const walk = root => {
        for (const e of root.querySelectorAll('*')) {
            if (e.shadowRoot) walk(e.shadowRoot);
            if (e.tagName === 'TEXTAREA'
                || (e.tagName === 'INPUT' && !/^(hidden|submit|button|reset|image|checkbox|radio|file|range|color)$/.test(e.type))) {
                if (!e.value) continue;
                const auto = e.getAttribute('autocomplete') || '';
                const css = getComputedStyle(e).webkitTextSecurity;
                const named = labelled(e);
                if (secretHit(e.value) || e.type === 'password' || (css && css !== 'none') || /password|one-time-code|cc-number|cc-csc/i.test(auto)
                    || hint.test([e.name, e.id, auto, named].join(' ')) || (!named && hint.test(before(e)))
                    || (keyish(e.value) && (keyword.test(named || before(e)) || managed(e)))) hit(e, e.value, true);
            } else if (!e.childElementCount && !/^(SCRIPT|STYLE|TEMPLATE|NOSCRIPT|TITLE|OPTION|TEXTAREA)$/.test(e.tagName)) {
                const v = e.textContent.trim();
                if (secretHit(v)) { hit(e, v, false); continue; }
                if (!keyish(v)) continue;
                const label = before(e);
                if (hint.test(label) || keyword.test(label) || managed(e)) hit(e, v, false);
            }
        }
    };
    walk(document);
    return mask ? out.length : out;
}"""

_UNMASK_JS = """() => {
    const walk = root => {
        for (const e of root.querySelectorAll('[data-hutch-mask-ts],[data-hutch-mask-f]')) {
            if (e.hasAttribute('data-hutch-mask-ts')) {
                const prev = e.getAttribute('data-hutch-mask-ts');
                if (prev) e.style.setProperty('-webkit-text-security', prev);
                else e.style.removeProperty('-webkit-text-security');
                e.removeAttribute('data-hutch-mask-ts');
            }
            if (e.hasAttribute('data-hutch-mask-f')) {
                const prev = e.getAttribute('data-hutch-mask-f');
                if (prev) e.style.setProperty('filter', prev);
                else e.style.removeProperty('filter');
                e.removeAttribute('data-hutch-mask-f');
            }
        }
        for (const e of root.querySelectorAll('*')) if (e.shadowRoot) walk(e.shadowRoot);
    };
    walk(document);
}"""

_UNNAMED = re.compile(r'^- (?P<role>button|link|menuitem|tab|option) \[ref=(?P<ref>[\w]+)\](?P<rest>.*)$')


WARM_SITES = (
    "https://www.google.com/",
    "https://en.wikipedia.org/wiki/Web_browser",
    "https://www.youtube.com/",
    "https://www.bbc.com/news",
    "https://www.theguardian.com/international",
    "https://stackoverflow.com/questions",
)


def _with_program(solver, program):
    """Stamp the session's program onto every challenge task before the solver sees it.

    A session tagged for a program (``tags["program"] = "h1:example"``) routes its solves to that program,
    so the gated adapter can scope-check and ledger against it. No program tag means no field, which the
    adapter treats as a refusal, so a solve never leaves without a program behind it.
    """
    async def run(task):
        return await solver({**task, "program": program})

    return run


def _command_solver():
    """The solver command -- env HUTCH_SOLVER, else the ``solver`` config key (so a CLI- or daemon-driven
    session reads it off disk when the env did not reach the process) -- reads one challenge as JSON on
    stdin and prints {"token": ...}."""
    command = os.environ.get("HUTCH_SOLVER") or _config.get("solver")
    if not command:
        return None

    async def run(task):
        proc = await asyncio.create_subprocess_exec(
            *shlex.split(command), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(json.dumps(task).encode()), 300)
        try:
            return json.loads(out.decode().strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"error": err.decode(errors="replace")[-200:] or "the solver printed no json"}

    return run


def _loaded(wait_until):
    """What a navigation itself waits for; networkidle is waited for after it, with a limit."""
    return "load" if wait_until == "networkidle" else wait_until


def _effect_list(items):
    return items[:_EFFECT_LIST_MAX], len(items) > _EFFECT_LIST_MAX


def _effect_text(value, limit):
    if value is None or len(value) <= limit:
        return value, False
    return value[:limit], True


def _effect_changes(added, removed, changed):
    result = {}
    for name, items in (("added", added), ("removed", removed), ("changed", changed)):
        result[name], result[f"{name}_truncated"] = _effect_list(sorted(items))
    return result


def _cleared_via(result):
    if result.get("via") == "hcaptcha":
        return "solver" if result.get("fallbacks") else "local" if result.get("pages") else "passive"
    if result.get("via") in ("solver", "image"):
        return "solver"
    return "local" if result.get("clicks") else "passive"


def _cookie_changes(before, after):
    def keyed(cookies):
        return {(item.get("name"), item.get("domain"), item.get("path")):
                tuple(item.get(k) for k in ("value", "httpOnly", "secure", "sameSite")) for item in cookies}

    old = keyed(before)
    new = keyed(after)
    added = {key[0] for key in new.keys() - old.keys()}
    removed = {key[0] for key in old.keys() - new.keys()}
    changed = {key[0] for key in old.keys() & new.keys() if old[key] != new[key]}
    return _effect_changes(added, removed, changed)


def _storage_changes(before, after):
    def change(old, new):
        old = old or {}
        new = new or {}
        return _effect_changes(
            new.keys() - old.keys(),
            old.keys() - new.keys(),
            (key for key in old.keys() & new.keys() if old[key] != new[key]),
        )

    before = before or {}
    after = after or {}
    return {
        "local": change(before.get("localStorage"), after.get("localStorage")),
        "session": change(before.get("sessionStorage"), after.get("sessionStorage")),
    }


def _is_web(page):
    """A real web page, not about:blank, a new tab page or a browser-internal page."""
    return page.url.startswith(("http://", "https://"))


def _label_glob(host, base, subdomains):
    """A dotted pattern with a ``*`` inside a label (scope-gate semantics): a ``*`` is ``[a-z0-9-]*``
    within one label and never crosses a dot, a ``*`` is never allowed in the last two labels (the
    registrable domain and TLD stay literal), and ``subdomains`` prefixes one or more subdomain labels."""
    labels = base.split(".")
    if len(labels) < 3 or any("*" in x for x in labels[-2:]):
        return False
    pat = r"\.".join(re.escape(x).replace(r"\*", "[a-z0-9-]*") for x in labels)
    return re.fullmatch((r"(?:[a-z0-9-]+\.)+" if subdomains else "") + pat, host) is not None


def _host_in_allowlist(host, allow):
    """Scope-gate host matching for the document guard, matching the scope gate host-for-host. An entry
    with no ``*`` is an exact host. A ``*.domain`` entry matches the subdomains of ``domain`` only, not the
    apex (list the apex as its own exact entry). A ``*`` inside a label is ``[a-z0-9-]*`` within that label
    (never crossing a dot), and a ``*`` is never allowed in the last two labels, so ``www.amazon.*`` is
    refused."""
    host = (host or "").lower().rstrip(".")
    if not host:
        return False
    for entry in allow:
        entry = (entry or "").lower().rstrip(".")
        if not entry:
            continue
        if "*" not in entry:
            if host == entry:
                return True
            continue
        base = entry[2:] if entry.startswith("*.") else entry
        if "*" in base:
            if _label_glob(host, base, entry.startswith("*.")):
                return True
        elif host.endswith("." + base):
            return True
    return False


async def _quietly(awaitable, default):
    """``awaitable``'s result, or ``default`` when it raises."""
    try:
        return await awaitable
    except Exception:
        return default


def _ref(selector):
    """Accept aria snapshot refs (e12, f1e3) anywhere a selector is expected."""
    if isinstance(selector, str) and _REF_RE.match(selector):
        return f"aria-ref={selector}"
    return selector


def _find_frame(page, name, url):
    """A child frame by exact name, or by URL SUBSTRING -- so a caller can pass e.g. 'bframe' to reach the
    reCAPTCHA image frame without its full query string. ``page.frame(url=...)`` matches a glob/exact URL,
    not a substring, which is why a substring came back 'frame not found'. None when nothing matches."""
    if name:
        return page.frame(name=name)
    if url:
        return next((f for f in page.frames if url in (f.url or "")), None)
    return None


# The target's centre for a CDP mouse click. A hidden input may have a
# real label or an adjacent visible toggle. Its accessible name alone
# does not say what clicking the naming element would activate.
_PROXY_POINT_JS = r"""(e) => {
  const vis = (n) => { if (!n || n.nodeType !== 1) return false;
    const r = n.getBoundingClientRect(); const s = getComputedStyle(n);
    return r.width > 1 && r.height > 1 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
  const pick = e => {
    if (vis(e)) return e;
    const label = [...(e.labels || [])].find(n => n.control === e && vis(n));
    if (label) return label;
    // A Radix-style control pairs its hidden form input with a visible
    // button in the same wrapper. Never guess between multiple controls.
    if (e.tagName !== 'INPUT' || e.getAttribute('aria-hidden') !== 'true' ||
        !['checkbox', 'radio'].includes(e.type) || !e.parentElement) return e;
    const siblings = [...e.parentElement.children].filter(n => n !== e &&
      n.matches('button,input,[role=checkbox],[role=switch],[role=radio]') && vis(n));
    const [toggle] = siblings;
    if (siblings.length !== 1 || (toggle !== e.previousElementSibling && toggle !== e.nextElementSibling) ||
        (toggle.form ?? null) !== e.form || (toggle.form && toggle.type === 'submit') ||
        !['true','false','mixed'].includes(toggle.getAttribute('aria-checked'))) return e;
    for (const name of ['aria-label', 'aria-labelledby']) {
      if (e.hasAttribute(name) && e.getAttribute(name) !== toggle.getAttribute(name)) return e;
    }
    const role = toggle.getAttribute('role');
    const same = role === e.type || (role === 'switch' && e.type === 'checkbox');
    return same ? toggle : e;
  };
  const t = pick(e);
  const centre = () => {
    const r = t.getBoundingClientRect();
    return [r.left + r.width / 2, r.top + r.height / 2];
  };
  let [x, y] = centre(), scrolled = false;
  let top = document.elementFromPoint(x, y);
  const root = t.getRootNode();
  const local = root === document ? top : root.elementFromPoint?.(x, y);
  // Centring a reachable button can recycle its entire row.
  if (!local || !(local === t || t.contains(local))) {
    t.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
    const [cx, cy] = centre();
    scrolled = cx !== x || cy !== y;
    x = cx; y = cy;
    top = document.elementFromPoint(x, y);
  }
  let hit = !!top && (t === top || t.contains(top));
  const s = getComputedStyle(e), b = e.getBoundingClientRect();
  const clickable = b.width >= 4 && b.height >= 4 && s.visibility !== 'hidden' && s.display !== 'none'
    && parseFloat(s.opacity || '1') > 0.05 && s.pointerEvents !== 'none';
  if (!clickable) {
    const at = root === document ? top : root.elementFromPoint?.(x, y);
    hit = !!at && t.contains(at) && vis(t) && !e.matches(':disabled,[aria-disabled=true]') &&
      !t.matches(':disabled,[aria-disabled=true]');
    // A label may itself contain a different action. Check the actual
    // recipient and every shadow boundary before sending raw coordinates.
    const action = at?.closest('a[href],button,input,select,textarea,summary,[role=button],[role=link],' +
      '[role=menuitem],[role=checkbox],[role=switch],[role=radio]');
    if (action && action !== t && action !== e && t.contains(action)) hit = false;
    for (let r = root; hit && r.host; r = r.host.getRootNode()) {
      hit = r.host.getRootNode().elementFromPoint(x, y) === r.host;
    }
  }
  return {x, y, hit, clickable, scrolled};
}"""

# A point inside a frame, as the document around the frame sees it: past the border and padding, and scaled as the
# frame is. Scrolls the point into view there first.
_FRAME_POINT_JS = r"""(f, [x, y]) => {
  const at = () => { const r = f.getBoundingClientRect(), s = getComputedStyle(f);
    const kx = f.offsetWidth ? r.width / f.offsetWidth : 1, ky = f.offsetHeight ? r.height / f.offsetHeight : 1;
    return [r.left + (f.clientLeft + parseFloat(s.paddingLeft) + x) * kx,
            r.top + (f.clientTop + parseFloat(s.paddingTop) + y) * ky]; };
  let [px, py] = at(), scrolled = false;
  if (px < 0 || py < 0 || px >= innerWidth || py >= innerHeight) {
    scrollBy({left: px - innerWidth / 2, top: py - innerHeight / 2, behavior: 'instant'});
    const oldX = px, oldY = py;
    [px, py] = at();
    scrolled = px !== oldX || py !== oldY;
  }
  return {x: px, y: py, hit: f.getRootNode().elementFromPoint(px, py) === f, scrolled};
}"""

# Whether the mouse arrives in a frame: armed before the move, asked after it, in a world the page has no part in.
_MOVE_ARM_JS = """() => { window.__hutch_moved = new Promise(done =>
  addEventListener('mousemove', () => done(true), {capture: true, once: true})); }"""
_MOVE_SEEN_JS = "(ms) => Promise.race([window.__hutch_moved, new Promise(done => setTimeout(done, ms, false))])"

# Whether a click would actually reach this element. is_visible() is not enough: an sr-only control is
# 1px with opacity 0 and pointer-events:none, which Playwright still calls visible, yet a click lands behind it.
# Whether a fill can reach this field. A field revealed only after a click (display:none / zero box) or a
# type=hidden field silently swallows a fill, so a hidden target must fail loud, not no-op. Unlike a click,
# a working controlled input can be opacity:0, so opacity is deliberately not part of this gate.
_FILLABLE_JS = ("e => { const s = getComputedStyle(e), r = e.getBoundingClientRect();"
                " return r.width >= 4 && r.height >= 4 && s.visibility !== 'hidden' && s.display !== 'none'; }")

# set a controlled input's value through the native prototype setter (not the React-overridden instance setter)
# and fire input + change, which is how React's value tracker commits the new state
_NATIVE_SET_JS = (
    "(e, v) => { const p = e instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
    " const d = Object.getOwnPropertyDescriptor(p, 'value'); (d && d.set ? d.set.call(e, v) : (e.value = v));"
    " e.dispatchEvent(new Event('input', { bubbles: true })); e.dispatchEvent(new Event('change', { bubbles: true })); }"
)



def _solid(text):
    return len(re.sub(r"[\s\ufeff]", "", text))


# visible toast / inline-error text, for diagnosing why a signup step failed
_TOAST_JS = """() => {
  const sel = '[data-sonner-toast],[role="alert"],[role="status"],.Toastify__toast,.toast,[class*="toast" i]';
  const seen = new Set(), out = [];
  for (const n of document.querySelectorAll(sel)) {
    const t = ((n.innerText || n.textContent) || '').trim();
    if (t && t.length <= 300 && !seen.has(t)) { seen.add(t); out.push(t); }
    if (out.length >= 5) break;
  }
  return out;
}"""

# a diagnostic bundle must never carry a credential: drop these headers and any token-like-named one
_BUNDLE_HEADER_DENY = ("cookie", "set-cookie", "authorization", "proxy-authorization")
_BUNDLE_TOKENISH_HEADER = re.compile(r"(?i)(token|auth|bearer|api[-_]?key|secret|credential|csrf|xsrf|session)")
# mask the value of a sensitive-named form field whether or not it is a stored secret
_BUNDLE_SECRET_JSON = re.compile(r'(?i)("(?:password|passwd|pwd|otp|token|secret|cvv|code)"\s*:\s*)"[^"]*"')
_BUNDLE_SECRET_FORM = re.compile(r'(?i)(\b(?:password|passwd|pwd|otp|token|secret|cvv|code)=)[^&\s"]*')
# response headers that name a challenge vendor -- surfaced as a short signal, never a raw token
_BUNDLE_VENDORS = {
    "x-amzn-waf-action": "awswaf", "cf-mitigated": "cloudflare", "cf-chl-bypass": "turnstile",
    "x-datadome": "datadome", "x-dd-b": "datadome", "x-kpsdk-ct": "kasada", "x-kpsdk-cd": "kasada",
}


def _bundle_safe_headers(h):
    """Drop cookies, auth and any token-like-named header before a header map enters a diagnostic bundle."""
    out = {}
    for k, v in (h or {}).items():
        kl = str(k).lower()
        if kl in _BUNDLE_HEADER_DENY or _BUNDLE_TOKENISH_HEADER.search(kl):
            continue
        out[k] = str(v)[:200]
    return out


def _bundle_mask_fields(body):
    """Mask the values of sensitive-named fields (password/otp/code/token/...) in a urlencoded or JSON body,
    whether or not they are stored secrets. Works on the raw string so it covers both encodings."""
    if not body:
        return body
    return _BUNDLE_SECRET_FORM.sub(r"\1[masked]", _BUNDLE_SECRET_JSON.sub(r'\1"[masked]"', body))


def _is_disconnect(exc):
    """Return True if exc signals a dead page/context/browser."""
    if isinstance(exc, TargetClosedError):
        return True
    if isinstance(exc, PlaywrightError):
        msg = str(exc).lower()
        if re.fullmatch(r"(?:\w+\.\w+: )?target crashed", msg.strip()):
            return True
        return any(p in msg for p in _DISCONNECT_PATTERNS)
    return False


@contextlib.contextmanager
def _allow_input_fallback():
    """Keep controlled-field workarounds local to a live target."""
    try:
        yield
    except Exception as exc:
        if _is_disconnect(exc):
            raise


def _retry_on_disconnect(method=None, *, fallback=_SENTINEL, retry=True):
    """Decorator: catch disconnect errors, recover the page, and (by default) retry once.

    ``retry=False`` for a NON-IDEMPOTENT action (a click, a submit, a keystroke): on a disconnect the page
    connection is recovered so the session stays usable, but the action is NOT re-run -- re-dispatching a
    click or submit whose first attempt may already have fired creates duplicates (e.g. stray accounts).
    If *fallback* is given and recovery (plus a retry, when enabled) still fails, return *fallback* instead
    of raising.
    """
    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(self, *args, **kwargs):
            stream = getattr(self, "events", None)
            focus = getattr(self, "_focus", None)
            try:
                return await fn(self, *args, **kwargs)
            except Exception as exc:
                if (not _is_disconnect(exc) or stream is not getattr(self, "events", None)
                        or focus is not getattr(self, "_focus", None)):
                    raise
                _log.warning(
                    "session '%s': %s in %s, %s",
                    self.name, type(exc).__name__, fn.__name__,
                    "recovering + retrying" if retry else "recovering connection, NOT retrying (non-idempotent)",
                )
                recovered = await self._recover_page()
                if retry and recovered:
                    try:
                        return await fn(self, *args, **kwargs)
                    except Exception:
                        if fallback is not _SENTINEL:
                            return fallback() if callable(fallback) else fallback
                        raise
                if fallback is not _SENTINEL:
                    return fallback() if callable(fallback) else fallback
                raise
        return wrapper

    if method is not None:
        # bare @_retry_on_disconnect without parens
        return decorator(method)
    return decorator


def _one_batch(fn):
    """Reserve this session through cleanup and recovery. Never queue stale input."""
    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        if self._batch_active:
            raise NotReady("another batch is active. This batch did not start. Check the page after the first batch ends.")
        if self._handoff_active:
            raise NotReady("a handoff is active. This batch did not start. Check the page after the handoff ends.")
        self._batch_active = True
        try:
            return await fn(self, *args, **kwargs)
        finally:
            self._batch_active = False
    return wrapper


def _takes_its_loads(fn):
    """A step that is stopped takes the loads it caused with it, also when that happens between its press and its wait."""
    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        with self._with_its_loads():
            return await fn(self, *args, **kwargs)
    return wrapper


class Session:
    """One persistent Chrome profile: Hutch starts real Chrome on it as a normal process and attaches.

    Nothing about the browser is emulated or patched. Headed is the default; ``headless=True`` is for
    readers that render pages without a window.
    """

    def __init__(self, name, profile_dir, *,
                 proxy=None, headless=False, ignore_https_errors=False, tags=None,
                 capture=True, browser=None, endpoint=None, strict_proxy=True, require_proxy=False,
                 block_private=False, driver="patchright", humanize=False, nav_timeout=None, restore=False,
                 observe_responses=None, effects="standard", auto_clear=False, chrome_args=None, private=False,
                 _loading=False):
        self.name = name
        self.chrome_args = _browser.check_extra_args(chrome_args)
        # no other program can drive the browser, and it ends with this one; sticks to the profile (hutch/pipe.py)
        self.private = bool(private)
        self._relay = None
        # how long goto() waits for a page to load before it gives up (milliseconds); sticks to the profile
        self.nav_timeout = int(nav_timeout or DEFAULT_NAV_TIMEOUT)
        # move, click, type and scroll with a person's timing instead of teleporting; sticks to the profile
        self.humanize = humanize
        # reopen the last session's tabs on launch; off by default so a relaunch never loads a page on its
        # own, before anyone can check where it points (cookies survive either way); sticks to the profile
        self.restore = restore
        self.driver = _driver.check(driver or "patchright")
        # opt-in: refuse every request to loopback, private, link-local and other internal addresses
        self.block_private = block_private
        self._net_guard = None
        self._net_guard_on = None  # the context the guard's routes are installed on
        self._doc_guard_on = None  # the context the document-scope guard's route is installed on
        self._redirect_guarded = weakref.WeakSet()  # pages whose CDP redirect guard is installed
        self._scope_blocks = []  # recent {from,to,host} top-level navigations the allowlist refused
        self._net_proxy = None  # the local proxy that enforces the block where connections are made
        self._deny = None  # callable(host) -> True for hosts never to contact (deny_hosts)
        if _browser.is_wsl():
            _browser.wsl_path(profile_dir)
        self.profile_dir = profile_dir
        if proxy and proxy.username:
            raise ValueError("Chrome takes no proxy credentials on its command line; use a proxy without them")
        self.proxy = proxy
        # with a proxy: loopback through it, never start without it
        self.strict_proxy = strict_proxy
        self.require_proxy = require_proxy
        self.noise = None
        self.headless = headless
        self.browser = browser or _browser.DEFAULT_BROWSER
        self.endpoint = endpoint
        self.launcher = "external" if endpoint else "native"
        self.ignore_https_errors = ignore_https_errors
        self.tags = tags or {}
        self._allow = list(self.tags.get("allow", []))  # document-scope allowlist, restored from meta
        self.capture = capture
        self.context = Context() if capture else None
        self.observe_responses = observe_responses
        if effects not in ("standard", "full"):
            raise ValueError("effects must be 'standard' or 'full'")
        self.effects = effects
        # after every action, clear a challenge that appeared, or pause the session for a person; sticks to the profile
        self.auto_clear = auto_clear
        self._intercepting = False
        self._blocked = None  # the challenge that paused the session, until it is resumed
        self._response_hook = None
        self.state = SessionState.ACTIVE
        self.pause_reason = None
        self.handoff_request = None  # what await_human is waiting on, while it waits
        self._handoff_active = False

        self._context = None
        self._browser = None
        self._pages = []
        self._launched_at = None
        self._created_at = time.time()
        self._last_activity = time.time()
        self._snapshot_cursor = 0
        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._pause_callbacks = _Subscribers()
        self._intercept_rules = []
        self.events = EventLog()
        self._dialog_policy = None
        self._dialog_plans = deque()
        self._dialog_answerer = None    # (callback, seconds) once answer_dialogs was called
        self._dialog_frames = weakref.WeakKeyDictionary()   # tab -> addresses of the frames whose dialogs are open
        self._held = [0.0, 0, 0.0]      # s spent waiting for a caller's answer, answers open now, when that began
        self._agent_pages = weakref.WeakSet()
        self._target_ids = weakref.WeakKeyDictionary()
        self._target_jobs = weakref.WeakKeyDictionary()
        self._watched = weakref.WeakSet()
        self._mine = weakref.WeakSet()  # tabs this session opened or was told to take, and those its own browser started with
        self._openers = weakref.WeakKeyDictionary()  # a tab that a page opened -> the tab of that page
        self._dom_cursors = weakref.WeakKeyDictionary()
        self._dom_generation = weakref.WeakKeyDictionary()
        self._capture_locks = weakref.WeakKeyDictionary()
        self._seen = weakref.WeakKeyDictionary()
        self._load_rule = None    # (callback, frames) of hold_loads
        self._write_rule = None   # (callback, what goes without a question) of hold_writes
        self._batch_active = False
        self._switching = False
        self._approval_task = None
        self._step = None         # the number of the step of do() that is being carried out
        self._load_hold = None
        self._unheld = False      # the hold broke: nothing may load until it is back
        self._loads = 0           # loads of the active tab that somebody is deciding about
        self._loads_decided = asyncio.Event()
        self._load_askers = set()
        self._load_drop = 0.0     # until when a load is refused because the step that caused it was stopped
        self._views = set()       # live views, see watch()
        self._journal = deque(maxlen=80)  # the steps that were carried out, for save_route()
        self._routes_told = set()  # hosts whose saved routes the agent has heard of
        self._ws = None           # the browser's DevTools address
        self._read_at = weakref.WeakKeyDictionary()  # page: when hutch_do last read it, by the page's own clock
        self._documents = weakref.WeakKeyDictionary()  # page: {the driver's name of a document: the page's own}
        self._brisk = False
        self._masked = set()
        self.last_explore = None
        self._front = None
        self._hosts = {}
        self._owner = f"{os.getpid()}-{os.urandom(3).hex()}"
        self._opening_count = 0
        self._leased = {}
        self._pending_file = None
        self._chooser_cleanups = set()
        self._downloads = {}
        self._popup_waiters = {}
        self._popup_reports = set()
        self._disconnect_waiters = set()
        self._browser_cdp = None
        self._cdp_lock = asyncio.Lock()
        self._cdp_session = self._cdp_page = None
        self._webauthn_cdp = None       # a page CDP session with the WebAuthn domain enabled; off unless used
        self._authenticator_id = None   # the virtual authenticator added for this session, if any
        self._solver_key = None         # random store key when the quiet challenge hook is armed; off unless used
        # re-add a stored passkey authenticator on attach, but only for profiles that already have one; opt
        # out with HUTCH_PASSKEY_RESTORE=0 or session.restore_passkeys = False
        self.restore_passkeys = os.environ.get("HUTCH_PASSKEY_RESTORE", "1") != "0"
        self._watchdog_task = None
        self._websockets = deque(maxlen=_WS_CONN_CAP)
        self._owned = False
        self._closing = False
        self._close_task = None
        self._pid = None
        self._child_exit = None
        self._playwright = None
        self._focus = None
        self._follow_new_tab_until = 0.0
        self._followed_tab = None
        self._close_callbacks = _Subscribers()
        self.auth = None
        self.challenge = None  # the last clear_challenge() result: "grid-required" waits for a solver

        if not _loading:
            os.makedirs(profile_dir, exist_ok=True)
            self._save_meta()

    def _save_meta(self):
        meta = {
            "name": self.name,
            "created_at": self._created_at,
            "proxy": {"server": self.proxy.server, "bypass": self.proxy.bypass} if self.proxy else None,
            "browser": self.browser,
            "endpoint": self.endpoint,
            "headless": self.headless,
            "ignore_https_errors": self.ignore_https_errors,
            "tags": self.tags,
            "auth": self.auth,
            "strict_proxy": self.strict_proxy,
            "require_proxy": self.require_proxy,
            "noise": self.noise,
            "block_private": self.block_private,
            "private": self.private,
            "restore": self.restore,
            "driver": self.driver,
            "humanize": self.humanize,
            "nav_timeout": self.nav_timeout,
            "observe_responses": self.observe_responses,
            "effects": self.effects,
            "auto_clear": self.auto_clear,
            "chrome_args": self.chrome_args,
        }
        _browser._write_profile_json(self.profile_dir, _META_FILE, meta, indent=2)

    @classmethod
    def from_profile_dir(cls, profile_dir):
        """Read a saved profile. Only retired settings or drivers require a migration write."""
        meta_path = os.path.join(profile_dir, _META_FILE)
        if not os.path.exists(meta_path):
            return None
        with open(meta_path) as f:
            meta = json.load(f)
        proxy = None
        if meta.get("proxy"):
            proxy = ProxyConfig(server=meta["proxy"]["server"], bypass=meta["proxy"].get("bypass"))
        browser = meta.get("browser") or _browser.DEFAULT_BROWSER
        s = cls(
            name=meta["name"],
            profile_dir=profile_dir,
            _loading=True,
            proxy=proxy,
            headless=meta.get("headless", False),
            ignore_https_errors=meta.get("ignore_https_errors", False),
            tags=meta.get("tags", {}),
            browser=browser,
            endpoint=meta.get("endpoint"),
            strict_proxy=meta.get("strict_proxy", True),
            require_proxy=meta.get("require_proxy", False),
            block_private=meta.get("block_private", False),
            private=meta.get("private", False),
            driver=meta.get("driver") or "patchright",
            humanize=meta.get("humanize", False),
            nav_timeout=meta.get("nav_timeout"),
            restore=meta.get("restore", False),
            observe_responses=meta.get("observe_responses"),
            effects=meta.get("effects", "standard"),
            auto_clear=meta.get("auto_clear", False),
            chrome_args=meta.get("chrome_args"),
        )
        s._created_at = meta.get("created_at", time.time())
        s.state = SessionState.HIBERNATED
        s.auth, s.noise = meta.get("auth"), meta.get("noise")
        retired = {"fingerprint", "persona", "stealth", "display", "launcher"}
        if retired.intersection(meta) or (meta.get("driver") and meta["driver"] != s.driver):
            s._save_meta()
        return s

    def _window_class(self):
        suffix = re.sub(r"[^a-z0-9-]+", "-", self.name.lower()).strip("-")
        return f"hutch-browser-{suffix[:48]}" if suffix else "hutch-browser"

    async def launch(self, playwright):
        if self._context:
            return self._context
        self._playwright = playwright
        if self.require_proxy and not self.proxy and not self.endpoint:
            raise RuntimeError(f"session '{self.name}' requires a proxy and has none")
        if self.endpoint:
            ws = await asyncio.to_thread(_browser.resolve_endpoint, self.endpoint)
            await self._connect(playwright, {"ws": ws}, owned=False)
        else:
            async with _browser.starting(self.profile_dir):
                await self._join_or_spawn(playwright)
        self._launched_at = time.time()
        self._last_activity = time.time()
        self.state = SessionState.ACTIVE
        await self._install_routes()
        self._start_response_hook()
        self._pages = self._context.pages[:]
        if len(self._pages) > _MANY_TABS:
            _log.warning("session '%s': %d tabs open; attaching sets up every one, so it slows as tabs pile up "
                         "(close spare ones with: hutch tabs %s --close N ...)", self.name, len(self._pages), self.name)
        for page in self._pages:
            self._setup_page(page)
        await asyncio.gather(*(self._target_jobs[p] for p in self._pages))
        await self._forget_closed_tabs()

        def _on_new_page(page):
            if page not in self._pages:
                self._pages.append(page)
            self._setup_page(page)
            self._maybe_follow_new_tab(page)
        self._context.on("page", self._current_listener(_on_new_page))
        await self._find_front()
        self._start_watchdog()
        await self._maybe_restore_passkeys()
        return self._context

    async def _join_or_spawn(self, playwright):
        running, deadline = _browser.status(self.profile_dir), time.monotonic() + 20
        while running and running["changing"]:
            if time.monotonic() > deadline:
                raise NotReady(f"the browser of session '{self.name}' runs (pid {running['pid']}) and does not answer; "
                                   f"end it with: hutch stop {self.name}")
            await asyncio.sleep(0.1)
            running = _browser.status(self.profile_dir)
        if running and running["owner"]:
            raise NotReady(f"the browser of session '{self.name}' is private to the program that started it "
                           f"(pid {running['owner']})")
        if running and self.private:
            raise NotReady(f"session '{self.name}' is private and its browser is open to other programs; close it first")
        if running and self.proxy and running.get("proxy") != self.proxy.server:
            raise NotReady(f"session '{self.name}' is open without its proxy {self.proxy.server} "
                               f"(running with {running.get('proxy') or 'none'}); stop it first")
        if self.block_private and not self.proxy:
            await self._start_net_proxy(running)
        if running and running["ws"]:
            if running.get("headless") is not None:
                self.headless = running["headless"]
            await self._connect(playwright, running, owned=False)
        elif running:
            raise NotReady(
                f"session '{self.name}' is open in login mode, close that window first")
        else:
            await self._spawn(playwright)

    async def _maybe_restore_passkeys(self):
        # bring a passkey-bound profile back to life on attach, but never touch WebAuthn on a profile that
        # has none: a stray authenticator would flip isUserVerifyingPlatformAuthenticatorAvailable and raise
        # passkey prompts on ordinary sessions
        if not self.restore_passkeys or not _secrets.has_passkeys(self.name):
            return
        try:
            await self.import_credentials()
        except Exception as exc:
            _log.warning("session '%s': could not restore passkeys: %s", self.name, exc)

    def spawn_options(self, *, restore=True):
        """Keyword arguments for browser.spawn() that reproduce this session's setup."""
        kw = {"browser": self.browser, "headless": self.headless, "restore": restore}
        if self.headless:
            kw["window_size"] = _HEADLESS_SCREEN
            kw["screen"] = _HEADLESS_SCREEN
        else:
            kw["window_class"] = self._window_class()
        if self.proxy:
            kw["proxy"] = self.proxy.server
            kw["proxy_bypass"] = self.proxy.bypass
            kw["strict_proxy"] = self.strict_proxy
        elif self._net_proxy:
            kw["proxy"] = self._net_proxy.url
            kw["strict_proxy"] = True  # loopback through it too
        if self.chrome_args:
            kw["extra"] = tuple(self.chrome_args)
        return kw

    async def _spawn(self, playwright):
        # --restore-last-session stays on: it is what keeps session cookies (logins) across a relaunch;
        # the tabs it would reopen are forgotten first unless the profile asked for them
        if not self.restore or self._holds:  # tabs would load before anyone can be asked about them
            await asyncio.to_thread(_browser.forget_tabs, self.profile_dir)
        kw = await asyncio.to_thread(self.spawn_options, restore=True)
        ahead = await asyncio.to_thread(_hold.Hold.turn_off_ahead, self.profile_dir) if self._load_rule else None
        if not self.restore or self._holds:
            kw["url"] = "about:blank"  # instead of Chrome's New Tab page, which nobody asked for
        # headed browsers outlive their launcher; headless ones die with it
        info = await asyncio.to_thread(_browser.spawn, self.profile_dir,
                                       tie_to_parent=self.headless, pipe=self.private, **kw)
        if self.private:
            if "pipe" not in info:
                raise NotReady(f"the browser of session '{self.name}' was started by another program just now")
            self._relay = _pipe.Relay(*info.pop("pipe"))
            try:
                info["ws"] = (await self._relay.start()).url
                await self._tabs_settled(self._relay, info)
            except BaseException:
                await self._relay.stop()
                raise
        await self._connect(playwright, info, owned=True, ahead=ahead)

    async def _tabs_settled(self, relay, info):
        """Waits until a private browser answers and has opened its tabs; attaching earlier misses some."""
        last, same = 0, 0
        while same < (3 if self.restore else 1):
            try:
                found = await relay.call("Target.getTargets", timeout=20)
            except (ConnectionError, asyncio.TimeoutError):
                raise _browser.BrowserError(f"the browser did not start (exit code {info['process'].poll()}), see "
                                            f"{os.path.join(self.profile_dir, 'hutch_browser.log')}") from None
            count = sum(t["type"] == "page" for t in found["targetInfos"])
            same = same + 1 if count and count == last else 0
            last = count
            await asyncio.sleep(0.05)

    async def _connect(self, playwright, info, *, owned, ahead=None):
        self._ws = info["ws"]
        if self._holds:
            await self._start_hold(ahead)
        self._browser = await playwright.chromium.connect_over_cdp(info["ws"], no_defaults=True)
        self._context = self._browser.contexts[0]
        self._owned = owned
        if owned:  # nobody else is in yet: the start of a browser is one program's at a time
            self._mine.update(self._context.pages)
        self._pid = info.get("pid")
        self._child_exit = info.get("child_exit") if owned else None
        if info.get("headless") is not None:
            self.headless = info["headless"]
        if self.events.terminal is not None:
            self.events = EventLog(start=self.events.last)
        self._browser.on("disconnected", lambda source: self._on_browser_gone() if source is self._browser else None)
        await self._watch_downloads()
        if self.ignore_https_errors:
            await self._browser_cdp_send("Security.setIgnoreCertificateErrors", {"ignore": True})

    async def _browser_cdp_send(self, method, params=None):
        """A browser-level DevTools command on the session's kept browser CDP session."""
        if self._browser_cdp is None:
            self._browser_cdp = await self._browser.new_browser_cdp_session()
        return await self._browser_cdp.send(method, params or {})

    @property
    def download_dir(self):
        path = os.path.join(self.profile_dir, "downloads")
        return _browser.wsl_path(path) if _browser.is_wsl() else path

    async def _watch_downloads(self):
        """Report downloads; a headless browser saves into the profile, a visible one where the human expects."""
        params = {"behavior": "default", "eventsEnabled": True}
        if self.headless:
            os.makedirs(self.download_dir, exist_ok=True)
            params = {"behavior": "allow", "downloadPath": self.download_dir, "eventsEnabled": True}
        try:
            cdp = await self._browser.new_browser_cdp_session()
            cdp.on("Browser.downloadWillBegin", self._current_listener(self._on_download_begin))
            cdp.on("Browser.downloadProgress", self._current_listener(self._on_download_progress))
            await cdp.send("Browser.setDownloadBehavior", params)
            self._browser_cdp = cdp
        except Exception as exc:
            _log.warning("session '%s': download events unavailable: %s", self.name, exc)

    def _page_for_target(self, target_id):
        for page, tid in list(self._target_ids.items()):
            if tid == target_id and not page.is_closed():
                return page
        return None

    def _on_download_begin(self, p):
        page = self._page_for_target(p.get("frameId"))
        info = {"source": "cdp", "download_id": "cdp:" + p["guid"],
                "url": p["url"], "filename": p["suggestedFilename"],
                "tab": self._tab(page) if page else None,
                "target_id": self._target_ids.get(page) if page else None}
        self._downloads[p["guid"]] = info
        self.events.emit("download", state="started", **info)

    def _on_download_progress(self, p):
        if p["state"] == "inProgress":
            return
        info = self._downloads.pop(p["guid"], {"source": "cdp", "download_id": "cdp:" + p["guid"]})
        extra = {"path": p.get("filePath"), "bytes": p.get("receivedBytes")}
        if not extra["path"] and p["state"] == "completed" and self.headless and info.get("filename"):
            extra["path"] = os.path.join(self.download_dir, info["filename"])
        self.events.emit("download", state=p["state"], **info, **extra)

    async def _on_pw_download(self, page, download, stream):
        if stream is not self.events or stream.terminal:
            return
        info = {"source": "playwright", "download_id": f"playwright:{self.events.last + 1}",
                "url": download.url, "filename": download.suggested_filename, "tab": self._tab(page),
                "target_id": self._target_ids.get(page)}
        stream.emit("download", state="started", **info)
        os.makedirs(self.download_dir, exist_ok=True)
        dest = os.path.join(self.download_dir, download.suggested_filename)
        try:
            await download.save_as(dest)
            stream.emit("download", state="completed", path=dest,
                             bytes=os.path.getsize(dest), **info)
        except Exception as exc:
            stream.emit("download", state="canceled", error=str(exc), **info)


    def _forget_pages(self):
        """A disconnect can precede (or replace) every per-page close event."""
        self._release_all()
        self._focus = self._front = self._followed_tab = None
        self._pages = []
        for table in (self._agent_pages, self._target_ids, self._target_jobs, self._watched, self._mine,
                      self._openers, self._dom_cursors, self._dom_generation, self._seen, self._read_at,
                      self._documents, self._dialog_frames):
            table.clear()

    def _on_browser_gone(self):
        """Window closed / browser exited outside our control: drop refs, keep the profile."""
        if self._closing or self._browser is None:
            return
        self._end_stream("disconnected")
        self._downloads.clear()
        self._browser_cdp = None
        _log.info("session '%s': browser gone, hibernating", self.name)
        self._stop_watchdog()
        hold, self._load_hold, self._unheld = self._load_hold, None, False
        relay, self._relay = self._relay, None
        for part in (hold, relay, *self._views):
            if part:
                asyncio.ensure_future(part.stop())
        hook = self._response_hook
        self._response_hook = None
        if self.context:
            self.context.set_response_observer(None)
        if hook:
            asyncio.ensure_future(hook.stop())
        self._context = None
        self._browser = None
        self._forget_pages()
        self._cdp_session = self._cdp_page = None
        self._webauthn_cdp = None
        self._authenticator_id = None
        self._solver_key = None  # the init-script hook lives on a context we just lost; re-arm on relaunch
        self._launched_at = None
        if self.state != SessionState.PAUSED:
            self.state = SessionState.HIBERNATED
        for cb in self._close_callbacks:
            try:
                cb(self.name)
            except Exception:
                pass

    def _start_response_hook(self):
        if self._response_hook or not self.observe_responses or not self.context:
            return
        hook = ResponseHook(
            self.observe_responses,
            _config.get("response_hook_url"),
            _config.get("response_hook_token_file"),
        )
        if hook.start():
            self._response_hook = hook
            self.context.set_response_observer(hook)

    async def _stop_response_hook(self):
        hook = self._response_hook
        self._response_hook = None
        if self.context:
            self.context.set_response_observer(None)
        if hook:
            await hook.stop()

    async def _watch_log(self, page, stream):
        """Chrome's browser log (Log domain): seen without touching the page's JavaScript, so it leaves no trace."""
        try:
            if stream is not self.events or stream.terminal is not None:
                return
            cdp = await page.context.new_cdp_session(page)
            if stream is not self.events or stream.terminal is not None or page.is_closed():
                await cdp.detach()
                return
            self.context._listen(cdp, "Log.entryAdded", self.context.log_entry)
            await cdp.send("Log.enable")
        except Exception:
            pass

    def on_close(self, callback):
        return self._close_callbacks.add(callback)

    def _current_listener(self, callback):
        """Ignore driver notifications queued on a previous connection."""
        stream = self.events

        def receive(value):
            if stream is self.events and stream.terminal is None:
                return callback(value)
        return receive

    def _setup_page(self, page):
        if page in self._target_jobs:
            return
        stream = self.events
        listen = self._current_listener
        # A listener stops automatic dismissal on human tabs.
        page.on("dialog", listen(lambda d: asyncio.ensure_future(self._on_dialog(page, d, stream))))
        page.on("download", listen(lambda d: asyncio.ensure_future(self._on_pw_download(page, d, stream))))
        page.on("popup", listen(lambda popup: self._follow_popup(page, popup)))

        def crashed(p):
            self._expire_file_chooser(p)
            self._notify_popup(p, None)
            stream.emit("crash", tab=self._tab(p), url=p.url, target_id=self._target_ids.get(p))

        page.on("crash", listen(crashed))
        page.on("close", listen(self._on_page_closed))
        self._target_jobs[page] = asyncio.ensure_future(self._remember_target(page, stream))
        if self.headless:
            self._claim(page)
        elif self._owned:
            self._watch(page)
        if self._allow:  # re-arm the CDP redirect guard on every tab, including on a fresh attach
            asyncio.ensure_future(self._guard_redirects(page))

    def _watch(self, page):
        """Capture a tab's network, log, websockets and hosts. Every tab of a browser this session owns; on one
        it attached to, only the tabs it drives, since each watched tab costs several driver calls per request."""
        if page in self._watched:
            return
        self._watched.add(page)
        if self.context:
            self.context.hook_page(page)
            asyncio.ensure_future(self._watch_log(page, self.events))
        page.on("request", self._current_listener(self._saw_host))
        self._track_websockets(page)

        def record(kind, state=None):
            if not page.is_closed():
                self.events._record(kind, target_id=self._target_ids.get(page), tab=self._tab(page), state=state)

        def changed(kind, state=None):
            self._expire_file_chooser(page)
            self._dom_cursors.pop(page, None)
            self._dom_generation[page] = object()
            record(kind, state)

        def navigated(frame):
            if frame == page.main_frame:
                changed("navigation", "navigated")
            else:
                changed("frame_navigated")

        page.on("framenavigated", self._current_listener(navigated))
        page.on("frameattached", self._current_listener(lambda _: changed("frame_attached")))
        page.on("framedetached", self._current_listener(lambda _: changed("frame_detached")))
        page.on("load", self._current_listener(lambda _: record("navigation", "loaded")))


    def _track_websockets(self, page):
        """Hook WebSocket events on a page for protocol analysis.

        Captures connection URLs and frame messages -- critical for mobile
        apps and SPAs that communicate via WebSocket APIs. Each connection
        stores up to _WS_FRAME_CAP frames with payloads truncated at
        _WS_PAYLOAD_MAX bytes.
        """
        def _on_ws_created(ws):
            frames = deque(maxlen=_WS_FRAME_CAP)
            entry = {
                "url": ws.url,
                "page_url": page.url,
                "opened_at": time.time(),
                "closed_at": None,
                "frames": frames,
            }
            self._websockets.append(entry)
            self.events._record("websocket", state="opened", target_id=self._target_ids.get(page), tab=self._tab(page))
            _log.debug("session '%s': ws opened %s", self.name, ws.url)

            def _on_sent(data):
                if entry["closed_at"] is not None:
                    return
                payload = data.get("payload", "") if isinstance(data, dict) else str(data)
                if isinstance(payload, bytes):
                    payload = payload.hex()
                if len(payload) > _WS_PAYLOAD_MAX:
                    payload = payload[:_WS_PAYLOAD_MAX]
                frames.append({"dir": "out", "data": payload, "ts": time.time()})
                if self.context:
                    self.context._emit("websocket_frame", {
                        "url": ws.url, "dir": "out", "data": payload,
                    })

            def _on_received(data):
                if entry["closed_at"] is not None:
                    return
                payload = data.get("payload", "") if isinstance(data, dict) else str(data)
                if isinstance(payload, bytes):
                    payload = payload.hex()
                if len(payload) > _WS_PAYLOAD_MAX:
                    payload = payload[:_WS_PAYLOAD_MAX]
                frames.append({"dir": "in", "data": payload, "ts": time.time()})
                if self.context:
                    self.context._emit("websocket_frame", {
                        "url": ws.url, "dir": "in", "data": payload,
                    })

            def _on_ws_close(_):
                if entry["closed_at"] is not None:
                    return
                entry["closed_at"] = time.time()
                self.events._record("websocket", state="closed", target_id=self._target_ids.get(page), tab=self._tab(page))
                _log.debug("session '%s': ws closed %s", self.name, ws.url)

            ws.on("framesent", self._current_listener(_on_sent))
            ws.on("framereceived", self._current_listener(_on_received))
            ws.on("close", self._current_listener(_on_ws_close))

        page.on("websocket", self._current_listener(_on_ws_created))

    def websocket_log(self):
        """Return collected WebSocket connection data.

        Each entry: url, page_url, opened_at, closed_at,
        frame_count, and frames (list of {dir, data, ts}).
        """
        result = []
        for entry in self._websockets:
            result.append({
                "url": entry["url"],
                "page_url": entry["page_url"],
                "opened_at": entry["opened_at"],
                "closed_at": entry["closed_at"],
                "frame_count": len(entry["frames"]),
                "frames": list(entry["frames"]),
            })
        return result

    # --- crash recovery ---

    async def _recover_page(self):
        """Restore a page only on the connection that began recovery."""
        if not self._context:
            _log.error("session '%s': no context, cannot recover", self.name)
            self.state = SessionState.HIBERNATED
            return False

        context, stream, focus = self._context, self.events, self._focus
        source = focus or self._shown_page()
        if source is None or not self._is_agent_page(source) or self._held_elsewhere(source):
            return False
        last_url = source.url
        if last_url != "about:blank" and not last_url.startswith(("http://", "https://", "file:", "data:")):
            return False

        def current():
            return (self._context is context and self.events is stream
                    and not self._closing and stream.terminal is None)

        if not current():
            return False

        page = None
        restored = False
        try:
            with self._opening():
                # Creating the tab also tests the connection.
                try:
                    page = await context.new_page()
                except Exception:
                    if not current():
                        return False
                    _log.error("session '%s': cannot open page, context broken", self.name)
                    self._end_stream("context_lost")
                    self._cdp_session = self._cdp_page = None
                    self._context = None
                    self._forget_pages()
                    self.state = SessionState.HIBERNATED
                    self._stop_watchdog()
                    return False

                def selected():
                    return current() and (self._focus is focus or self._focus is page)

                if not selected():
                    return False
                if job := self._target_jobs.get(page):
                    try:
                        await _steps.within(time.monotonic, asyncio.shield(job), time.monotonic() + 5.0)
                    except asyncio.TimeoutError:
                        return False
                    if not selected() or page not in self._target_ids:
                        return False
                self._take(page)
                if not self._lease(page):
                    page = None  # another owner decides when to close it
                    return False
            if last_url and last_url != "about:blank":
                try:
                    await page.goto(last_url, wait_until="load", timeout=15000)
                except Exception:
                    _log.debug("session '%s': recovery navigation failed", self.name)
                    return False

            if not selected() or page.is_closed():
                return False
            self._focus = page
            restored = True
            _log.info("session '%s': page recovered", self.name)
            return True
        finally:
            if page is not None and not restored:
                with contextlib.suppress(Exception):
                    await _steps.within(time.monotonic, page.close(), time.monotonic() + 1.0)

    # --- connection watchdog ---

    def _start_watchdog(self):
        """Launch background browser-connectivity check (every 30s)."""
        if self._watchdog_task and not self._watchdog_task.done():
            return
        self._watchdog_task = asyncio.ensure_future(self._watchdog_loop())

    def _stop_watchdog(self):
        if self._watchdog_task:
            self._watchdog_task.cancel()
            self._watchdog_task = None

    async def _watchdog_loop(self):
        try:
            while True:
                await asyncio.sleep(30)
                if self.state != SessionState.ACTIVE or not self._context:
                    break
                # The browser's disconnected listener also covers sessions
                # where a browser-level CDP channel isn't available.
                if self._browser_cdp is None:
                    continue
                stream = self.events
                try:
                    await self._browser_cdp.send("Browser.getVersion")
                except Exception as exc:
                    if stream is not self.events or stream.terminal is not None:
                        break
                    if _is_disconnect(exc):
                        _log.warning(
                            "session '%s': watchdog detected disconnect",
                            self.name,
                        )
                        recovered = await self._recover_page()
                        if not recovered:
                            break
                    else:
                        break
        except asyncio.CancelledError:
            pass

    async def new_page(self):
        """Open one tab and confirm its identity before selecting it. Recheck pages after interruption."""
        self._require_active()
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")
        context, stream = self._context, self.events

        def check(page=None):
            if (context is not self._context or stream is not self.events or stream.terminal
                    or self._closing or (page is not None and page.is_closed())):
                raise NotReady("the connection or tab changed while opening. Check the open tabs before retrying.")
            if page is not None:
                self._require_active()

        check()
        # Chrome announces a tab before new_page returns. Keep an implicit
        # selection from drifting to that tab if the caller is interrupted.
        prior = self._shown_page() if self._focus is None and self._front is None else None
        if prior is not None and self._is_agent_page(prior):
            self._front = prior
        # _on_new_page handler (registered in launch()) appends the page
        # to self._pages and calls _setup_page -- no explicit append here
        with self._opening():
            deadline = time.monotonic() + self.nav_timeout / 1000
            try:
                page = await _steps.within(time.monotonic, context.new_page(), deadline)
            except asyncio.TimeoutError:
                raise NotReady("opening a tab timed out. Check the open tabs before retrying.") from None
            check(page)
            job = self._target_jobs.get(page)
            if job and not job.done():
                # Other readers share this lookup. Cancelling this wait must leave it running.
                await asyncio.wait({job}, timeout=max(0, deadline - time.monotonic()))
                check(page)
            tid = self._target_ids.get(page)
            if not tid or (job and not job.done()):
                raise NotReady("the new tab has no confirmed target id. Check the open tabs before retrying.")
            if self._holder(tid) not in (None, "me"):
                raise NotReady("the new tab is held by another agent. Check the open tabs.")
            self._take(page)
            if not self._lease(page):
                raise NotReady("the new tab is held by another agent. Check the open tabs.")
            self._focus = page
            if self._front is prior:
                self._front = None
        self._mark_opened(tid)
        self._last_activity = time.time()
        return page

    def _take(self, page):
        """A tab that is this session's by more than being there: it opened it or was told to drive it."""
        self._mine.add(page)
        self._claim(page)

    def _opening_dir(self):
        return os.path.join(self.profile_dir, "hutch_opening")

    @contextlib.contextmanager
    def _opening(self):
        """Tells the other agents in this browser that a tab is on its way. A new tab has no lease until its
        opener knows its id, and the others see it before that."""
        mark = os.path.join(self._opening_dir(), self._owner)
        with contextlib.suppress(OSError):
            os.makedirs(self._opening_dir(), exist_ok=True)
            open(mark, "w").close()
        self._opening_count += 1
        try:
            yield
        finally:
            self._opening_count -= 1
            if not self._opening_count:
                with contextlib.suppress(OSError):
                    os.remove(mark)

    def _another_opens(self):
        """Whether another agent is opening a tab in this browser right now."""
        try:
            marks = os.listdir(self._opening_dir())
        except OSError:
            return False
        found = False
        for mark in marks:
            if mark == self._owner:
                continue
            path, pid = os.path.join(self._opening_dir(), mark), mark.partition("-")[0]
            with contextlib.suppress(OSError):
                if pid.isdigit() and _browser._pid_alive(int(pid)) and time.time() - os.path.getmtime(path) < _OPENING:
                    found = True
                else:  # left by a program that ended in the middle
                    os.remove(path)
        return found

    def _opened_dir(self):
        return os.path.join(self.profile_dir, "hutch_tabs")

    def _mark_opened(self, tid):
        if tid:
            with contextlib.suppress(OSError):
                os.makedirs(self._opened_dir(), exist_ok=True)
                open(os.path.join(self._opened_dir(), tid), "w").close()

    def _spare_tab(self):
        """A tab an agent opened here earlier that no live agent holds now, so repeated runs reuse it."""
        try:
            opened = set(os.listdir(self._opened_dir()))
        except OSError:
            return None
        for page in [p for p in self._pages if not p.is_closed()][::-1]:
            tid = self._target_ids.get(page)
            if tid in opened and self._holder(tid) in (None, "me"):
                self._take(page)
                if self._lease(page):
                    self._focus = page
                    return page
        return None

    async def _forget_closed_tabs(self):
        """Drop the opened-tab marks of tabs that are gone (closed, or from an earlier browser)."""
        try:
            marks = os.listdir(self._opened_dir())
        except OSError:
            return
        with contextlib.suppress(*_driver.ERRORS):
            live = {t["targetId"] for t in (await self._browser_cdp_send("Target.getTargets"))["targetInfos"]}
            for tid in set(marks) - live:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(self._opened_dir(), tid))

    def _on_page_closed(self, page):
        self._expire_file_chooser(page)
        self._notify_popup(page, None)
        if self._target_jobs.pop(page, None) is None:
            return
        tid = self._target_ids.get(page)
        self.events._record("target_closed", target_id=tid)
        # A script or a caller holding the driver page can close it directly.
        with contextlib.suppress(ValueError):
            self._pages.remove(page)
        if self._focus is page:
            self._focus = None
        if self._front is page:
            self._front = None
        if self._cdp_page is page:
            self._cdp_page = self._cdp_session = None
        for table in (self._seen, self._read_at, self._documents, self._dom_cursors, self._dom_generation, self._openers):
            table.pop(page, None)
        for child, opener in list(self._openers.items()):
            if opener is page:
                del self._openers[child]
        if tid:
            self._release(tid)

    def _notify_popup(self, opener, popup):
        for waiter in self._popup_waiters.pop(opener, ()):
            if not waiter.done():
                waiter.set_result(popup)

    def _follow_popup(self, opener, popup):
        self._openers[popup] = opener
        if self._held_elsewhere(opener):  # what another agent's tab opens is that agent's
            self._notify_popup(opener, None)
            return
        self._notify_popup(opener, popup)
        if self._focus is None or self._focus is opener:
            self._focus = popup
            self._followed_tab = weakref.ref(popup)
        if self._is_agent_page(opener):
            (self._take if opener in self._mine or self._target_ids.get(opener) in self._leased else self._claim)(popup)
        elif opener in self._watched:
            self._watch(popup)
        report = asyncio.create_task(self._report_popup(opener, popup, self.events))
        self._popup_reports.add(report)
        report.add_done_callback(self._popup_reports.discard)

    def _maybe_follow_new_tab(self, page):
        """Follow a tab opened as a direct result of an agent action -- a verify link's target=_blank, which
        with rel=noopener fires the context 'page' event but not the opener's 'popup' event, so _follow_popup
        never sees it. Only within the brief window an agent click arms, and only the first such tab, so a
        human or background tab never steals the agent's focus."""
        if not self._follow_new_tab_until or time.time() >= self._follow_new_tab_until:
            return
        if page.url.startswith(_hold.SETTINGS):  # the hold's own, there for a moment
            return
        self._follow_new_tab_until = 0.0  # consume: just the first tab this action opened
        self._take(page)
        self._focus = page
        self._followed_tab = weakref.ref(page)

        async def _bring_front():
            with contextlib.suppress(Exception):
                await page.bring_to_front()
        asyncio.ensure_future(_bring_front())

    async def _report_popup(self, opener, popup, stream):
        if stream.terminal or stream is not self.events:
            return
        try:
            with self._until_disconnect() as lost:
                await _document_wait.wait(popup, lost, "commit", 5000)
        except Exception:
            pass
        stream.emit("popup", target_id=self._target_ids.get(popup), tab=self._tab(popup), opener=self._tab(opener),
                         url=popup.url, agent=self._is_agent_page(popup))

    def _saw_host(self, request):
        from urllib.parse import urlparse
        host = urlparse(request.url).hostname
        if host and host not in self._hosts:
            self._hosts[host] = time.time()
            self.events.emit("host", host=host, url=request.url[:200])

    def hosts(self):
        """Every host this session's tabs contacted, first seen first (a gate checks containment)."""
        return [{"host": h, "first_seen": t} for h, t in sorted(self._hosts.items(), key=lambda kv: kv[1])]

    def _claim(self, page):
        """Mark a tab as the agent's: its dialogs are answered and file choosers intercepted."""
        if page in self._agent_pages:
            return
        self._agent_pages.add(page)
        self._watch(page)
        if not self._by_hand():
            page.on("filechooser", self._on_file_chooser)
        if self._dialog_answerer:
            asyncio.ensure_future(self._watch_dialog_frames(page))

    def _is_agent_page(self, page):
        return self.headless or page in self._agent_pages

    def _tab(self, page):
        pages = [p for p in self._pages if not p.is_closed()]
        return pages.index(page) if page in pages else None

    async def _remember_target(self, page, stream):
        if stream.terminal or stream is not self.events:
            return
        try:
            tid = await self.target_id(page)
        except Exception:
            return
        if stream is self.events and not stream.terminal and not page.is_closed():
            self._target_ids[page] = tid
            stream._record("target_opened", target_id=tid, tab=self._tab(page))

    async def _on_dialog(self, page, dialog, stream):
        if stream is not self.events or stream.terminal:
            return
        info = {"kind": dialog.type, "message": dialog.message, "url": page.url, "tab": self._tab(page)}
        if dialog.type == "prompt":
            info["default"] = dialog.default_value
        if not self._is_agent_page(page) or (self._by_hand() and not self._dialog_answerer):
            stream.emit("dialog", target_id=self._target_ids.get(page), handled="human", **info)
            return
        planned = self._dialog_plans.popleft() if self._dialog_plans else None
        if self._dialog_answerer:
            accept, text = await self._ask_about_dialog(page, info, planned)
        elif planned:
            accept, text = planned
        elif self._dialog_policy:
            accept, text = self._dialog_policy
        else:
            accept, text = dialog.type in ("alert", "beforeunload"), None
        handled = "accepted" if accept else "dismissed"
        try:
            if accept:
                await (dialog.accept(text) if text is not None and dialog.type == "prompt"
                       else dialog.accept())
            else:
                await dialog.dismiss()
        except Exception:
            handled = "answered elsewhere"
        if accept and text is not None and dialog.type == "prompt":
            info["text"] = text
        stream.emit("dialog", target_id=self._target_ids.get(page), handled=handled, **info)

    async def answer_dialogs(self, callback, *, timeout=30.0):
        """Have ``callback`` answer every dialog of an agent tab; None goes back to the policy.

        It is awaited with {kind, message, url, frame_url, tab, planned, default} and returns True or a text (accept),
        or False or None (dismiss). ``frame_url`` is the frame that asks, None when Chrome did not say in time;
        ``planned`` is what a ``dialog`` step or arm_dialog asked for ("accept", "dismiss" or None), and only a hint.
        No answer within ``timeout`` seconds, or an exception, dismisses. Time spent waiting counts towards no limit
        of ``do``."""
        if callback is not None and not callable(callback):
            raise ValueError("callback must be an async function, or None")
        self._dialog_answerer = (callback, timeout) if callback is not None else None
        if self._dialog_answerer:
            await asyncio.gather(*(self._watch_dialog_frames(p) for p in self._pages
                                   if not p.is_closed() and self._is_agent_page(p)))

    async def _watch_dialog_frames(self, page):
        if page in self._dialog_frames:
            return
        opened = self._dialog_frames[page] = asyncio.Queue()
        try:
            cdp = await page.context.new_cdp_session(page)
            cdp.on("Page.javascriptDialogOpening", lambda e: opened.put_nowait((e["message"], e.get("url"))))
            await cdp.send("Page.enable")
        except Exception:
            self._dialog_frames.pop(page, None)

    async def _ask_about_dialog(self, page, info, planned):
        callback, timeout = self._dialog_answerer
        info["frame_url"] = None
        opened = self._dialog_frames.get(page)
        with self.held():
            with contextlib.suppress(asyncio.TimeoutError):
                while opened is not None and info["frame_url"] is None:
                    message, url = await asyncio.wait_for(opened.get(), 0.5)
                    if message == info["message"]:
                        info["frame_url"] = url
            plan = None if planned is None else "accept" if planned[0] else "dismiss"
            try:
                answer = await asyncio.wait_for(callback({**info, "planned": plan}), timeout)
            except (Exception, asyncio.CancelledError) as exc:
                info["unanswered"] = "no answer in time" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__
                answer = None
        info["by"] = "caller"
        return answer is not None and answer is not False, answer if isinstance(answer, str) else None

    async def watch(self, on_frame, on_page=None, *, width=None, height=None, scale=1, quality=70, fps=30, bars=True):
        """Show the tab this session drives to a person, live. Returns a View with send(), resize(), pause(), resume()
        and stop().

        ``on_frame`` is awaited with {jpeg, width, height, scale, scroll_x, scroll_y, url, title, tab} whenever the page
        looks different or is another one, at most ``fps`` times a second and never before it has returned from the
        last picture, so the newest picture always says where the page is.
        ``width`` and ``height`` are CSS pixels, ``scale`` the picture's pixels for each of them. ``on_page`` is awaited
        with {url, title, tab, loading, back, forward, menu} when one of these changes: ``back`` and ``forward`` say
        whether there is a page to go to, ``menu`` is a list box the person opened, which no picture shows.

        ``width``, ``height`` and ``scale`` give a headless browser a window of that size, which it keeps afterwards,
        and ``bars=False`` shows its pages without scrollbars, as a phone does. A browser with a window on a screen
        keeps its own. The view follows the session to another tab, and goes on
        while a page load waits for an answer. ``View.send`` is for the person's own hands: it asks nobody."""
        for callback in (on_frame, on_page):
            if callback is not None and not callable(callback):
                raise ValueError("on_frame and on_page must be async functions")
        self._require_active()
        view = _watch.View(self, on_frame, on_page, width=width, height=height, scale=scale, quality=quality, fps=fps,
                           bars=bars)
        self._views.add(view)
        try:
            return await view.start()
        except BaseException:
            self._views.discard(view)
            raise

    async def hold_loads(self, callback, *, frames=False):
        """Have ``callback`` decide about every page load in this browser before it leaves; None stops that.

        It is awaited with {url, method, tab, target, top, new, opener, redirected_from}, for every hop of a redirect
        again, whoever started the load, in every tab. Only True loads. Anything else, an exception too, refuses, and a
        text is given to the agent as the reason. A refused load leaves the page as it was, and closes a new tab that
        has shown nothing. ``target`` and ``opener`` are Chrome's ids of tabs, for tabs not listed yet too; ``new``
        is a tab that has shown nothing. The callback is cancelled when its load no longer matters: the tab closed,
        another load took its place, or it was stopped. So is a load whose ``goto`` or ``do`` was cancelled, which then
        does not happen. Loads of frames inside a page (``top`` False) are asked about only with
        ``frames``. Time spent deciding counts towards no limit; until then the page itself can't be read.

        Not asked: back and forward to a page Chrome kept in memory, about:blank, data: and blob: pages. Chrome's
        setting "Preload pages" is off while this holds, since pages fetched ahead can't be asked about. If the
        connection that holds the loads breaks, the browser is ended, and one that Hutch only joined refuses every
        action until the hold is back."""
        if callback is not None and not callable(callback):
            raise ValueError("callback must be an async function, or None")
        self._load_rule = (callback, frames) if callback is not None else None
        await self._renew_hold()

    async def hold_writes(self, callback, *, let=()):
        """Have ``callback`` decide about everything a page sends before it leaves the browser; None stops that.

        It is awaited for every request that may change something, which is each one but GET, HEAD and OPTIONS: forms,
        what scripts, frames, workers and service workers send, and what a page sends while it closes. It gets
        {url, method, kind, tab, target, page, frame_url, other_host, agent, step, fields, body, size, type, cut, reads,
        opener, redirected_from}:

        - ``kind`` is form, script (fetch and XMLHttpRequest, which Chrome does not tell apart), beacon, worker or other.
        - ``page`` is the address of the tab, ``frame_url`` that of the frame that sends, ``other_host`` whether it goes
          to another host than the page's. A service worker has no tab.
        - ``agent`` says that the tab is the one this session drives, or one it opened; ``step`` is then the ``index``
          that ``before`` was given for the step of do() that is being carried out, None outside one. A page also sends
          on its own, so this is where it comes from and not always why.
        - ``fields`` is {name: value} of a form or of JSON, with a file as "a.pdf (31 kB)" and never its content, and "…"
          for what is named like a password, a token or a card's code. A value that stands in a password field of the
          page, under whatever name, is "[masked]", wherever it occurs; in a form a person filled in by hand that is known
          only as far as the page was read since. None when there are no fields; ``body`` is then the text, ``type`` the
          content type, ``cut`` whether something was shortened. ``reads`` is True for a GraphQL query.

        ``hutch.writes.told(it, it["page"])`` makes a line for a person, such as POST /order item=3.

        Only True sends. False drops the request quietly, for trackers and the like. Anything else refuses it, and ends
        the run of the agent that caused it: a text is the reason it is given. Either way the page gets a network error
        and can show its own message. ``let`` names what is sent without a question, since pages send all the time: kinds
        ("beacon") and hosts ("*.sentry.io"). Callbacks run side by side and are cancelled when their tab is gone. Time
        spent deciding counts towards no limit, and the page stays usable meanwhile.

        Not asked: messages over a WebSocket or WebRTC, and a GET that changes something. If the connection that holds
        them breaks, the browser is ended as with hold_loads."""
        if callback is not None and not callable(callback):
            raise ValueError("callback must be an async function, or None")
        self._write_rule = (callback, tuple([let] if isinstance(let, str) else let)) if callback is not None else None
        await self._renew_hold()

    @property
    def _holds(self):
        return bool(self._load_rule or self._write_rule)

    async def _renew_hold(self):
        before, self._load_hold = self._load_hold, None
        if self._holds and self._browser:
            await self._start_hold()
            if before and self._load_rule and before._ahead is not None:  # it keeps knowing what the setting was
                self._load_hold._ahead, before._ahead = before._ahead, None
        self._unheld = False
        if before:
            await before.stop()

    async def _start_hold(self, ahead=None):
        callback, frames = self._load_rule or (None, False)
        self._load_hold = await _hold.Hold(
            self._ws, functools.partial(self._ask_about, "load", callback) if self._load_rule else None,
            functools.partial(self._ask_about, "write", self._write_rule[0]) if self._write_rule else None,
            frames=frames, lost=self._on_hold_lost, aside=self._settings_tab, ahead=ahead).start()

    async def _settings_tab(self, close):
        """Closes the tab the hold needed for a moment, once the driver has seen it, so that nothing drives it."""
        page = None
        for _ in range(50 if self._browser else 0):
            page = next((p for p in self._pages if not p.is_closed() and p.url.startswith(_hold.SETTINGS)), None)
            if page:
                break
            await asyncio.sleep(0.02)
        await close()
        for _ in range(50 if page else 0):
            if page.is_closed():
                break
            await asyncio.sleep(0.02)

    async def _ask_about(self, what, callback, about):
        """Has the caller decide about a "load" or a "write"."""
        page, opener = (self._page_for_target(about[k]) if about[k] else None for k in ("target", "opener"))
        active = self._active_page()
        mine = active is not None and active in (page, opener)
        if what == "write":
            host = urllib.parse.urlsplit(about["url"]).hostname or ""
            if self._write_rule and any(
                    about["kind"] == rule or fnmatch.fnmatch(host, rule.lower()) for rule in self._write_rule[1]):
                return True
            if page is not None and about["kind"] != "form":  # while a form waits, Chrome lets nobody read its page
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._remember_masked(page), 0.5)
            about.update(page=page.url if page else "", agent=mine, step=self._step if mine else None,
                         other_host=page is not None and host != (urllib.parse.urlsplit(page.url).hostname or ""))
        about = self.redact({**about, "tab": self._tab(page) if page else None})
        refused = functools.partial(self.events.emit, f"{what}_refused", tab=about["tab"], url=about["url"], agent=mine,
                                    **({"told": _writes.told(about, about["page"])} if what == "write" else {}))
        if mine and time.monotonic() < self._load_drop:
            refused(reason="the step that caused it was stopped")
            return False
        try:
            with self.held() if mine else contextlib.nullcontext():
                self._loads += mine
                self._loads_decided.clear()
                asker = asyncio.current_task()
                if mine:
                    self._load_askers.add(asker)
                try:
                    answer = await callback(about)
                finally:
                    self._load_askers.discard(asker)
                    self._loads -= mine
                    if not self._loads:
                        self._loads_decided.set()
            if answer is True:
                return True
            if answer is False and what == "write":
                reason = ""
            else:
                reason = answer.strip() if isinstance(answer, str) and answer.strip() else (
                    "whoever decides about loads said no" if what == "load" else "whoever decides about what is sent said no")
        except Exception as exc:
            _log.warning("session '%s': deciding about a %s failed (%s)", self.name, what, exc)
            reason = f"nobody could be asked ({type(exc).__name__})"
        refused(reason=reason)
        return False

    @contextlib.contextmanager
    def _with_its_loads(self):
        """What happens in here takes the loads it caused with it when it is cancelled."""
        self._load_drop = 0.0
        try:
            yield
        except asyncio.CancelledError:
            if self._holds:
                self._load_drop = time.monotonic() + 5.5  # the driver goes on with a click for up to 5 s
                for asker in list(self._load_askers):
                    asker.cancel()
            raise

    def _on_hold_lost(self):
        if self._closing or not self._holds or self._browser is None:
            return
        _log.error("session '%s': the connection that holds page loads ended", self.name)
        self._load_hold, self._unheld = None, True
        self.events.emit("hold_lost", ended=not self.endpoint)
        self._unheld_job = asyncio.ensure_future(self._after_hold_lost())

    async def _after_hold_lost(self):
        if not self.endpoint:
            if self._pid:
                await _browser._end(self._pid)
            return
        for pause in (0, 0.5, 2, 5):
            await asyncio.sleep(pause)
            if self._closing or not self._holds or self._load_hold:
                return
            with contextlib.suppress(Exception):
                await self._start_hold()
                self._unheld = False
                return

    async def _loads_over(self):
        """Waits until nothing the active tab wants to load, in itself or in a tab it opens, waits for a decision."""
        if self._load_hold:
            tab = self._target_ids.get(self._active_page())
            while self._load_hold and self._load_hold.opening(tab):
                await asyncio.sleep(0.02)
        while self._loads:
            await self._loads_decided.wait()

    async def _past_loads(self, read):
        """What ``read()`` returns, asked again if a load that waits for a decision kept Chrome from answering."""
        while True:
            await self._loads_over()
            held = self._held[0]
            try:
                return await read()
            except _driver.ERRORS + _driver.TIMEOUTS:
                if self._held[0] == held and not self._held[1]:
                    raise

    async def _carried_out(self, action):
        """Awaits an action of the driver's. One that opened a dialog or a page can run out of time while somebody
        decides about it, and has then been carried out: trying it again would do it twice."""
        held = self._held[0]
        try:
            return await action
        except Exception:
            if self._held[0] == held and not self._held[1]:
                raise

    @contextlib.contextmanager
    def held(self):
        """Time in here is a caller making up its mind, and not the page's or the run's."""
        if not self._held[1]:
            self._held[2] = time.monotonic()
        self._held[1] += 1
        try:
            yield
        finally:
            self._held[1] -= 1
            if not self._held[1]:
                self._held[0] += time.monotonic() - self._held[2]

    def _clock(self):
        """Seconds that go on only while nobody is deciding."""
        now = self._held[2] if self._held[1] else time.monotonic()
        return now - self._held[0]

    def _by_hand(self):
        """Whether a person has the window for now: the page's questions and file windows are theirs then."""
        return self.state == SessionState.PAUSED and not self.headless

    @property
    def _file_chooser(self):
        return self._pending_file.chooser if self._pending_file else None

    def _on_file_chooser(self, chooser):
        page = chooser.page
        if (page.context is not self._context or self.events.terminal or page.is_closed()
                or chooser is self._file_chooser):
            return
        if self.state == SessionState.PAUSED:
            # A headless page stays subscribed during a handoff.
            self._release_chooser(chooser)
            return
        self._expire_file_chooser()
        tab, multiple = self._tab(page), chooser.is_multiple()
        row = self.events.emit("filechooser", tab=tab, url=page.url,
                               target_id=self._target_ids.get(page), multiple=multiple)
        # The compatibility event is mutable. Keep its identity and constraints independently.
        self._pending_file = _FileQuestion(chooser, self._upload_target(page), row, self.events.last, tab, multiple)

    def _expire_file_chooser(self, page=None):
        chooser = self._file_chooser
        if chooser is not None and (page is None or page is chooser.page):
            self._pending_file.row["status"] = "expired"
            self._pending_file = None
            self._release_chooser(chooser)

    def _release_chooser(self, chooser):
        """The driver retains the input handle until navigation unless we release it."""
        async def dispose():
            # A navigating frame or a lost browser can already have disposed it.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(chooser.element.dispose(), 1)

        task = asyncio.create_task(dispose())
        self._chooser_cleanups.add(task)
        task.add_done_callback(self._chooser_cleanups.discard)
        return task

    def _upload_target(self, page):
        return self.events, self._target_ids.get(page), self._dom_generation.get(page)

    def _check_upload(self, page, target):
        self._require_active()
        stream, identity, generation = target
        if (stream is not self.events or stream.terminal or page.is_closed() or page.context is not self._context
                or self._shown_page() is not page or self._dom_generation.get(page) is not generation
                or (identity is not None and self._target_ids.get(page) != identity)):
            raise NotReady("the upload target changed. Check the tab and choose the file again.")
        self._guard_action_host(page)

    async def file_request(self) -> FileRequest | None:
        """Inspect the pending file chooser. Treat its accept hint as untrusted page text."""
        pending = self._pending_file
        if pending is None:
            return None
        chooser = pending.chooser
        changed = "the file chooser changed or is unavailable. Check the tab and request again."
        try:
            self._check_upload(chooser.page, pending.target)
            facts = await _steps.within(time.monotonic, chooser.element.evaluate("""e =>
                e.isConnected && e.type === 'file' && !e.matches(':disabled') && e.accept.length <= 1024
                  ? [e.accept, e.multiple, !!e.webkitdirectory] : null"""),
                time.monotonic() + min(5, self.nav_timeout / 1000))
            if self._pending_file is not pending:
                raise NotReady(changed)
            self._check_upload(chooser.page, pending.target)
            if (not isinstance(facts, list) or len(facts) != 3 or not isinstance(facts[0], str)
                    or len(facts[0]) > 1024 or facts[1] is not pending.multiple or type(facts[2]) is not bool):
                raise NotReady(changed)
            stream, tid, _ = pending.target
            current = FileRequest(request_id=f"file-{stream.stream_id}-{pending.seq}", stream_id=stream.stream_id,
                                  seq=pending.seq, target_id=tid, tab=pending.tab, multiple=pending.multiple,
                                  directory=facts[2], accept=facts[0])
            if pending.offered is not None and current != pending.offered:
                raise NotReady(changed)
            pending.offered = current
            return current
        except _driver.ERRORS + (RuntimeError, asyncio.TimeoutError, TimeoutError):
            if self._pending_file is pending:
                self._expire_file_chooser()
            raise NotReady(changed) from None

    def _reviewed_chooser(self, request_id):
        if not isinstance(request_id, str) or not request_id.strip():
            raise UsageError("request_id must be a nonempty string from file_request()")
        pending = self._pending_file
        if pending is None or pending.offered is None or pending.offered.request_id != request_id:
            raise NotReady("that file chooser is no longer pending. Review the current request.")
        return pending

    async def dismiss_file_chooser(self, request_id: str):
        """Retire a reviewed file request without changing any files already selected."""
        pending = self._reviewed_chooser(request_id)
        self._pending_file = None
        pending.row["status"] = "dismissed"
        await drain(self._release_chooser(pending.chooser))
        return {"request_id": request_id, "status": "dismissed"}

    async def set_files(self, files, *, request_id=...):
        """Answer a file chooser. Pass the request_id from file_request() to bind a reviewed answer."""
        # Only omission selects the latest chooser for legacy clients. A missing JSON value is never consent.
        reviewed = request_id is not ...
        pending = self._reviewed_chooser(request_id) if reviewed else self._pending_file
        if pending is None:
            raise NotReady("no file chooser is open")
        chooser, question = pending.chooser, pending.row
        count = len(files) if isinstance(files, (list, tuple)) else 1
        if pending.offered is not None:
            await self.file_request()
            if count > 1 and not pending.multiple:
                raise UsageError("this file chooser accepts only one file")
        else:
            try:
                self._check_upload(chooser.page, pending.target)
            except RuntimeError:
                self._expire_file_chooser()
                raise
        # Another question may arrive before the driver returns. Reserve and
        # update only this one, even on cancellation or an interrupted reply.
        self._pending_file = None
        question["status"] = "answering"
        try:
            await chooser.set_files(files)
        except BaseException as exc:
            question["status"] = "uncertain"
            if reviewed and isinstance(exc, Exception):
                raise NotReady("file chooser answer interrupted. Check the selection before retrying.") from None
            raise
        else:
            question.update(answered=True, status="answered")
        finally:
            await drain(self._release_chooser(chooser))
        if reviewed:
            return {"request_id": request_id, "status": "answered", "count": count}
        return {"files": files if isinstance(files, list) else [files]}

    def _secret(self, value, page):
        resolved = _secrets.resolve(value, page.url)
        # a {{placeholder}} that resolved to a real secret: remember the value so a screenshot blurs the
        # field it is typed into (a plain tel/text field matches no masking heuristic) and text output
        # redacts it -- redact already covers text/snapshots, this closes the pixel gap
        if isinstance(value, str) and isinstance(resolved, str) and resolved and resolved != value:
            self._masked.add(resolved)
        return resolved


    # --- login health ---

    def set_auth(self, probe, *, expect=None):
        """How to tell this identity is logged in: probe is a url only a logged-in user gets
        (e.g. /api/me), expect optional text it must contain."""
        self.auth = {"probe": probe, "expect": expect, "last": None}
        self._save_meta()
        return self.auth

    async def auth_check(self):
        """'in', 'out' or 'unknown', from one request with this identity's cookies; tabs are not touched."""
        if not self.auth or not self.auth.get("probe"):
            raise RuntimeError(f"no login probe for '{self.name}', set one with set_auth")
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")
        from .authz import _send
        probe = self.auth["probe"]
        r = await _send(self._playwright, self, {"method": "GET", "url": probe, "headers": {}})
        expect, location = self.auth.get("expect"), (r.get("location") or "").lower()
        if r.get("error"):
            state, reason = "unknown", r["error"]
        elif r["status"] in (401, 403, 419, 440):
            state, reason = "out", f"{r['status']} from the probe"
        elif 300 <= r["status"] < 400:
            # a bounce to sign-in/out is logged out; a bounce to an authenticated page (it merely carries
            # 'auth', like ?authuser=0) is not, so it stays 'unknown' rather than being read as 'out'
            state = "out" if _LOGIN_REDIRECT.search(location) else "unknown"
            reason = f"{r['status']} to {location or '?'}"
        elif r["status"] >= 400:
            state, reason = "unknown", f"{r['status']} from the probe"
        elif expect and expect not in r["body"]:
            state, reason = "out", f"'{expect}' missing from the probe"
        else:
            state, reason = "in", f"{r['status']} from the probe"
        self.auth["last"] = {"state": state, "reason": reason, "at": time.time()}
        self._save_meta()
        self.events.emit("auth", state=state, reason=reason)
        return self.auth["last"]

    def set_noise(self, *, headers=(), keys=(), patterns=()):
        """Extra things that change without meaning anything on this target (header names, body/query
        keys, regexes), on top of hutch.noise defaults; used by authz and response diffs."""
        self.noise = {"headers": list(headers), "keys": list(keys), "patterns": list(patterns)}
        self._save_meta()
        return self.noise

    async def find_probe(self, *, tries=8, save=True):
        """Pick a login probe from captured traffic: a GET that answers this session and refuses
        nobody (401/403, or a redirect to a login page). Saved as the probe unless save=False."""
        from urllib.parse import urlparse

        from .authz import _STATIC, _send
        if not self.context:
            raise RuntimeError(f"session '{self.name}' has no traffic capture")
        hint = re.compile(r"/(?:api/)?(?:v\d+/)?(?:me|whoami|self|account|profile|user|users/me|session|settings)\b", re.I)
        seen, found = set(), []
        for e in reversed(self.context.network.all()):
            if (e.method != "GET" or e.status != 200 or e.url in seen or not e.url.startswith("http")
                    or _STATIC.search(e.url) or e.resource_type not in ("xhr", "fetch", "document")):
                continue
            seen.add(e.url)
            found.append((0 if hint.search(urlparse(e.url).path) else 1,
                          0 if e.resource_type != "document" else 1, e.size or 0, e))
        found.sort(key=lambda x: x[:3])
        for *_rank, e in found[:tries]:
            request = {"method": "GET", "url": e.url, "headers": e.request_headers or {}}
            mine = await _send(self._playwright, self, request)
            if not 200 <= mine["status"] < 300:
                continue
            nobody = await _send(self._playwright, None, {**request, "_proxy": self.proxy})
            location = (nobody.get("location") or "").lower()
            refused = nobody["status"] in (401, 403) or (
                300 <= nobody["status"] < 400 and any(w in location for w in ("login", "signin", "sign-in", "auth")))
            if refused:
                why = f"{mine['status']} with this session, {nobody['status']} without"
                if save:
                    self.set_auth(e.url)
                return {"probe": e.url, "why": why}
        return None


    def arm_dialog(self, accept=True, text=None):
        """Answer the next dialog on an agent tab this way (once), instead of the policy."""
        self._dialog_plans.append((bool(accept), text))
        return {"queued": len(self._dialog_plans)}

    def _sync_pages(self):
        """Adopt any live context tab we are not tracking yet (a 'page' event we missed, e.g. a tab the
        site opened across a multi-step transition), so an existing tab is drivable instead of looking
        like zero pages and making the next goto spawn a duplicate."""
        if not self._context:
            return
        known = set(self._pages)
        try:
            current = list(self._context.pages)
        except Exception:
            return
        for page in current:
            if page not in known and not page.is_closed():
                self._pages.append(page)
                self._setup_page(page)

    def _active_page(self):
        """The tab this session drives: its focus, else the tab in front when it joined, else the newest.

        On a browser the human is using, tabs they open never steal the agent's focus.
        """
        if not self._context:
            return None
        self._sync_pages()
        for page in self._by_rank():
            if self._lease(page):
                self._watch(page)
                if self._focus is None and self._owned and not self.headless and _is_web(page):
                    self._focus = page  # a tab somebody else opens in this window later is not ours
                return page
        return None

    def _by_rank(self):
        pages = [p for p in self._pages if not p.is_closed()]
        newest = [p for p in pages[::-1] if _is_web(p)] + [p for p in pages[::-1] if not _is_web(p)]
        return [p for p in [self._focus, self._front] + newest if p is not None and not p.is_closed()]

    def _shown_page(self):
        """The tab a viewer sees: the one this session drives, without taking a free one for that."""
        if not self._context:
            return None
        for page in self._by_rank():
            tid = self._target_ids.get(page)
            if tid is None or tid in self._leased or self._holder(tid) in (None, "me"):
                return page
        return None

    # --- tab leases: one agent drives a tab at a time, across processes ---

    def _lease_file(self, tid):
        return os.path.join(self.profile_dir, "hutch_leases", tid)

    def _holder(self, tid):
        """'me', another live owner's lease, or None when the tab is free."""
        try:
            with open(self._lease_file(tid), encoding="utf-8") as f:
                return self._lease_owner(f)
        except (OSError, ValueError):
            return None

    def _lease_owner(self, file):
        lease = json.load(file)
        if (not isinstance(lease, dict) or type(lease.get("pid")) is not int or not 0 < lease["pid"] < 2**31
                or not isinstance(lease.get("session"), str) or not isinstance(lease.get("owner"), str)):
            raise ValueError("invalid tab ownership record")
        if lease.get("owner") == self._owner:
            return "me"
        return lease if _browser._pid_alive(lease.get("pid")) else None

    def _held_elsewhere(self, page):
        tid = self._target_ids.get(page) if page is not None and not page.is_closed() else None
        return bool(tid) and tid not in self._leased and self._holder(tid) not in (None, "me")

    def _lease(self, page, *, selecting=False):
        """Take the tab unless another agent holds it. In a browser this session started, what it drives is its own;
        in a person's browser their tabs are read without a lease."""
        tid = self._target_ids.get(page)
        if tid in self._leased:
            return True
        holder = self._holder(tid) if tid else None
        if holder and holder != "me":
            return False
        if holder is None and page not in self._mine and (self._held_elsewhere(self._openers.get(page)) or self._another_opens()):
            return False  # another agent's tab opened it, or it may be the one such an agent is opening right now
        if tid is None:
            return True
        # An explicit switch reserves the tab before activation. Install
        # its agent listeners only once activation actually succeeds.
        if not selecting and not self._is_agent_page(page):
            if not self._owned:
                return True
            self._claim(page)
        if holder is None and not self._reserve_tab(tid):
            return False
        self._leased[tid] = page
        return True

    def _reserve_tab(self, tid):
        """Recheck ownership under a per-tab lock. A free slot can change after the first read."""
        path = self._lease_file(tid)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = json.dumps({"owner": self._owner, "pid": os.getpid(), "session": self.name,
                              "since": time.time()}).encode("utf-8")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags, 0o600), "r+b", buffering=0) as file:
            if not _browser._lock(file):
                return False
            try:
                # The previous owner may have released and unlinked the record during open.
                info = os.fstat(file.fileno())
                try:
                    current = os.lstat(path)
                except FileNotFoundError:
                    return False
                if not stat.S_ISREG(current.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, current):
                    return False
                if info.st_size:
                    try:
                        holder = self._lease_owner(file)
                    except ValueError:
                        return False
                    if holder is not None:
                        return holder == "me"
                # No buffered data may reach the record after unlocking. Only
                # undo our own interrupted write, never an unknown record.
                file.seek(0)
                try:
                    if os.write(file.fileno(), payload) != len(payload):
                        raise OSError("incomplete tab ownership write")
                    file.truncate(len(payload))
                except OSError:
                    with contextlib.suppress(OSError):
                        file.truncate(0)
                    raise
                return True
            finally:
                _browser._unlock(file)

    def _release(self, tid):
        self._leased.pop(tid, None)
        if self._holder(tid) == "me":
            with contextlib.suppress(OSError):
                os.remove(self._lease_file(tid))

    def _release_all(self):
        for tid in list(self._leased):
            self._release(tid)


    def _require_connected(self):
        if not self._context or self.events.terminal or self._closing:
            raise NotReady("the session is disconnected. Reconnect and check the open tabs.")

    @contextlib.contextmanager
    def _until_disconnect(self):
        self._require_connected()
        lost = asyncio.get_running_loop().create_future()
        self._disconnect_waiters.add(lost)
        try:
            yield lost
        finally:
            self._disconnect_waiters.discard(lost)
            lost.cancel()

    async def _find_target(self, pages, target_id, lost, deadline=None):
        jobs = None
        while not lost.done():
            page = next((p for p in pages if not p.is_closed() and self._target_ids.get(p) == target_id), None)
            if page is not None:
                return page
            if jobs is None:
                jobs = {self._target_jobs[p] for p in pages if p in self._target_jobs and not p.is_closed()}
            if not jobs:
                return None
            # Other tab readers share these lookups. Do not cancel them or wait for unrelated targets.
            remaining = None if deadline is None else max(0, deadline - time.monotonic())
            done, _ = await asyncio.wait(jobs | {lost}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                break
            jobs.difference_update(done)
        raise NotReady("could not confirm the target id. Check the open tabs.")

    @staticmethod
    async def _settle_tab(page, lost, deadline):
        """Give an attached tab the rest of the selection budget to load."""
        remaining = deadline - time.monotonic()
        if remaining > 0:
            with contextlib.suppress(*_driver.TIMEOUTS):
                await _document_wait.wait(page, lost, "domcontentloaded", remaining * 1000)

    async def use_tab(self, target_id):
        """Drive the tab with this target id from now on, even one another agent holds: asked for by name."""
        if not isinstance(target_id, str) or not target_id.strip():
            raise ValueError("target_id must be a nonempty string. Use switch_page for an index.")
        context, stream, focus = self._context, self.events, self._focus
        deadline = time.monotonic() + _ATTACH_READY_TIMEOUT
        changed = "the tab or connection changed during selection. Check the open tabs."
        with self._until_disconnect() as lost:
            page = await self._find_target(tuple(self._pages), target_id, lost, deadline)
            if page is None:
                raise NotReady("unknown or closed target id. Check the open tabs.")

            def check():
                if (lost.done() or self.events is not stream or stream.terminal or self._context is not context
                        or self._focus is not focus or page.is_closed() or page not in self._pages
                        or self._target_ids.get(page) != target_id):
                    raise NotReady(changed)

            check()
            try:
                await self._settle_tab(page, lost, deadline)
            except _driver.ERRORS:
                raise NotReady(changed) from None
            check()
        self._take(page)
        if not self._lease(page):
            self._leased[target_id] = page
        self._focus = page
        return page

    def _indexed_tab(self, index, *, target_id=..., stream_id=...):
        """Resolve a current zero-based index. A positional argument from the CLI may be text."""
        # Only omission selects by position. Explicit JSON null must fail closed.
        guarded = target_id is not ... or stream_id is not ...
        if guarded and (index is None or not all(isinstance(v, str) and v.strip() for v in (target_id, stream_id))):
            raise UsageError("supply index, target_id and stream_id together from pages(identify=True)")
        if isinstance(index, str) and index.isascii() and index.isdecimal():
            with contextlib.suppress(ValueError):
                index = int(index)
        if type(index) is not int:
            raise UsageError("page index must be an integer from pages()")
        pages = [p for p in self._pages if not p.is_closed()]
        if not 0 <= index < len(pages):
            raise NotReady("page index out of range. Refresh pages().")
        page = pages[index]
        if guarded and (stream_id != self.events.stream_id or self.events.terminal
                        or target_id != self._target_ids.get(page)):
            raise NotReady("the tab or connection changed. Refresh pages(identify=True).")
        return page

    def release_tab(self, index=None, *, target_id=..., stream_id=...):
        """Let other agents drive this tab. Use all three fields of tab_target to guard a listed index."""
        if index is None and target_id is ... and stream_id is ...:
            page = self._shown_page()
        else:
            page = self._indexed_tab(index, target_id=target_id, stream_id=stream_id)
        tid = self._target_ids.get(page) if page else None
        if not tid or self._leased.get(tid) is not page:
            return {"released": False}
        self._release(tid)
        if self._focus is page:
            self._focus = None
        return {"released": True}

    def _reserve_close(self, page):
        if not self._owned and not self._is_agent_page(page):
            raise NotReady("cannot close a personal tab. Choose an agent tab from pages().")
        tid = self._target_ids.get(page)
        if not tid:
            raise NotReady("the tab has no confirmed target id. Refresh pages().")
        if not self._lease(page) or self._holder(tid) != "me":
            raise NotReady("the tab is held by another agent or its ownership is unavailable. Refresh pages().")
        return tid

    async def close_other_tabs(self):
        """Close every tab but the active one, to clear tabs a restart restored or earlier steps left open,
        so the next read or screenshot is unambiguous. Tabs another agent works in stay, and on a browser
        someone else is using the person's own tabs do too."""
        self._require_active()
        self._require_connected()
        keep = self._active_page()
        context, stream = self._context, self.events
        closed = 0
        for page in list(self._pages):
            if keep is None or page is keep or page.is_closed():
                continue
            self._require_active()
            self._require_connected()
            if self._context is not context or self.events is not stream or self._shown_page() is not keep:
                raise NotReady("the active tab changed. Some tabs may have closed. Refresh pages().")
            try:
                tid = self._reserve_close(page)
            except NotReady:
                continue
            with contextlib.suppress(*_driver.ERRORS):
                await page.close()
                closed += 1
                if self._leased.get(tid) is page:
                    self._release(tid)
        self._sync_pages()
        return {"closed": closed, "pages": len([p for p in self._pages if not p.is_closed()])}

    async def _last_shown(self, pages):
        """The one of ``pages`` that was brought to the front last, by Chrome's own list, or None."""
        try:
            port = int(self._ws.split("//", 1)[1].split("/", 1)[0].rsplit(":", 1)[1])
            listed = await asyncio.to_thread(_browser._http_json, port, "/json/list")
            ids = {await self.target_id(page): page for page in pages if _is_web(page)}
        except Exception:
            return None
        return next((ids[t["id"]] for t in listed if t.get("id") in ids), None)

    async def _find_front(self):
        """Remember the tab in front (restored sessions do not list it last)."""
        async def visible(page):
            try:
                return await asyncio.wait_for(
                    page.evaluate("[document.visibilityState === 'visible', document.hasFocus()]"), 2)
            except Exception:
                return [False, False]
        pages = [p for p in self._pages if not p.is_closed()]
        if len(pages) < 2:
            return
        states = await asyncio.gather(*(visible(p) for p in pages))
        if sum(state[0] for state in states) > 1:  # another program may tell every tab that it is in front
            recent = await self._last_shown(pages)
            if recent is not None:
                self._front = recent
                return
        ranked = sorted(zip(states, range(len(pages))),
                        key=lambda x: (_is_web(pages[x[1]]), x[0][1], x[0][0], x[1]))
        best = ranked[-1]
        self._front = pages[best[1]] if best[0][0] or _is_web(pages[best[1]]) else None

    def cdp_endpoint(self):
        """The browser-level CDP websocket URL, or None when the browser is not running. The one of a private browser
        lets everybody in who knows it, so keep it out of logs and files; other programs get None."""
        if self._relay and not self._relay.gone:
            return self._relay.url
        if self.endpoint:
            return _browser.resolve_endpoint(self.endpoint)
        ep = _browser.read_endpoint(self.profile_dir)
        return ep[1] if ep else None

    async def target_id(self, page=None):
        page = page or self._active_page()
        if page is None:
            return None
        cdp = await self._context.new_cdp_session(page)
        try:
            return (await cdp.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
        finally:
            await cdp.detach()

    def _detached_error(self):
        """A loud, actionable error for 'no drivable tab' so a command never returns silently empty."""
        live = len([p for p in self._pages if not p.is_closed()])
        return RuntimeError(
            f"session '{self.name}': page detached — no drivable tab ({live} tracked live). The tab handle "
            f"dropped, often across a cross-origin or multi-step SPA transition. See `hutch tabs {self.name}`; "
            f"reattach with `hutch call {self.name} use_tab <target-id>` or reload the flow.")

    def _require_page(self):
        self._require_active()
        page = self._active_page()
        if not page:
            raise self._detached_error()
        self._last_activity = time.time()
        return page

    def _capture_guard(self, page, operation):
        """Keep all parts of one capture on the originally selected document."""
        stream = self.events
        generation = self._dom_generation.get(page) if page else None
        url = page.url if page else None

        def check():
            if (self.events is not stream or stream.terminal or self._active_page() is not page
                    or (page and (page.url != url or self._dom_generation.get(page) is not generation))):
                raise NotReady(f"{operation} target changed. Select the intended tab and check the page.")

        return check

    @_retry_on_disconnect
    async def snapshot(self, *, screenshot=False, storage=False, full=False):
        if not self.context:
            raise RuntimeError("context capture not enabled")
        self._last_activity = time.time()
        page = self._active_page()
        check = self._capture_guard(page, "Snapshot")
        url = ""
        title = ""
        cookies = []
        dom = None
        shot = None
        store = None

        if page:
            url = page.url
            title = await page.title()
            check()
            try:
                dom = await self._aria(page)
            except Exception:
                pass
            check()
            if screenshot:
                shot = await self._shoot(page, {}, True)
                check()
            if storage:
                store = await page.evaluate("""() => {
                    const ls = {}; const ss = {};
                    try { for (let i = 0; i < localStorage.length; i++) {
                        const k = localStorage.key(i); ls[k] = localStorage.getItem(k);
                    }} catch(e) {}
                    try { for (let i = 0; i < sessionStorage.length; i++) {
                        const k = sessionStorage.key(i); ss[k] = sessionStorage.getItem(k);
                    }} catch(e) {}
                    return {localStorage: ls, sessionStorage: ss};
                }""")
                check()

        if self._context:
            cookies = await self._context.cookies()

        # A rejected read must not consume the caller's pending changes.
        check()
        since = 0 if full else self._snapshot_cursor
        snap = Snapshot(
            url=url,
            title=title,
            cursor=self.context.cursor,
            timestamp=time.time(),
            cookies=cookies,
            dom=dom,
            screenshot=shot,
            network=self.context.network.since(since),
            console=self.context.console.since(since),
            errors=self.context.errors.since(since),
            navigations=self.context.navigations.since(since),
            storage=store,
        )
        self.context._last_cookies = list(cookies)
        self._snapshot_cursor = self.context.cursor
        return self.redact(snap)

    async def diff(self, since=None):
        if not self.context:
            raise RuntimeError("context capture not enabled")
        self._last_activity = time.time()
        cursor = since if since is not None else self._snapshot_cursor
        cookies = []
        if self._context:
            cookies = await self._context.cookies()
        d = self.context.diff(since=cursor, current_cookies=cookies)
        self._snapshot_cursor = self.context.cursor
        return d

    async def _effect_start(self, kind, page, target=None):
        if self._blocked:
            self._require_active()
        idle = await _quietly(page.evaluate(_DOM_QUIET_ARM_JS), -1)
        seen = self._seen.get(page)
        reuse = (self.effects != "full" and seen is not None and seen[0] == page.url
                 and idle / 1000 > time.monotonic() - seen[2] + 0.02)
        cookies, storage, before_title, before_dom = await asyncio.gather(
            self._effect_cookies(),
            self.storage() if self.effects == "full" else asyncio.sleep(0),
            _quietly(page.title(), ""),
            self._remember_masked(page) if reuse else _quietly(self._aria(page), None))
        if reuse:
            before_dom = seen[1]
        tabs = await self._effect_tabs()
        return {
            "kind": kind,
            "target": target,
            "started": time.time(),
            "page": page,
            "url": page.url,
            "title": before_title,
            "dom": before_dom,
            "cursor": self.context.cursor if self.context else 0,
            "event_cursor": self.events.last,
            "cookies": cookies,
            "storage": storage,
            "tabs": tabs,
        }

    async def _effect_result(self, before, *, wait_after="networkidle", timeout=_DOM_QUIET_MAX,
                             timeout_note=False):
        with self._with_its_loads():
            return await self._effect_outcome(before, wait_after, timeout, timeout_note)

    async def _effect_outcome(self, before, wait_after, timeout, timeout_note):
        settle_page = before["page"] if not before["page"].is_closed() else self._active_page()
        host = urllib.parse.urlsplit(settle_page.url).hostname
        careful = (timeout_note or os.environ.get("HUTCH_SETTLE") == "full" or wait_after not in ("networkidle", None)
                   or self._hosts.get(host, 0) >= before["started"])
        if careful:
            settle = await self._effect_settle(settle_page, wait_after, timeout)
        else:
            settle = await self._quick_settle(settle_page, wait_after, before)
        await asyncio.sleep(0)
        challenge = await self._intercept_challenge() if self.auto_clear else None
        if challenge and challenge["status"] != "blocked":
            settle = await self._effect_settle(self._active_page() or settle_page, wait_after, timeout)
        opener = before["page"] if before["kind"] in _CLICK_KINDS else None
        state = await self._read_page_state(popup_from=opener)
        effects = await self._effect_report(before, state, settle, challenge)
        result = {**state, "effects": effects}
        if timeout_note and not settle["network_idle"]:
            limit = timeout or self.nav_timeout
            result["note"] = (f"loaded, but the network was still busy after {limit // 1000} s (the page holds "
                              "a connection open); this is the page as it stands")
        return result

    async def _effect_settle(self, page, wait_after, timeout):
        started = time.monotonic()

        async def network_idle():
            if not wait_after:
                return None, None
            try:
                with self._until_disconnect() as lost:
                    await _document_wait.wait(page, lost, wait_after, timeout)
                return (True if wait_after == "networkidle" else None), None
            except _driver.TIMEOUTS:
                return False, "network_idle_timeout" if wait_after == "networkidle" else "load_state_timeout"
            except Exception as exc:
                return False, f"network_idle_error: {type(exc).__name__}"

        async def dom_quiet():
            for attempt in (0, 1):
                try:
                    quiet = await page.evaluate(
                        _DOM_QUIET_WAIT_JS, {"quiet": _DOM_QUIET_MS, "limit": _DOM_QUIET_MAX})
                    return bool(quiet), None if quiet else "dom_quiet_timeout"
                except Exception as exc:
                    if attempt or page.is_closed():
                        return False, f"dom_quiet_error: {type(exc).__name__}"
                    with contextlib.suppress(Exception), self._until_disconnect() as lost:
                        await _document_wait.wait(page, lost, "domcontentloaded", _DOM_QUIET_MAX)

        checks = (asyncio.create_task(network_idle()), asyncio.create_task(dom_quiet()))
        try:
            (network_ok, network_reason), (dom_ok, dom_reason) = await asyncio.gather(*checks)
        finally:
            # gather can return when only the first cancelled check has finished.
            await cancel_and_drain(*checks)
        reasons = [reason for reason in (network_reason, dom_reason) if reason]
        return {
            "network_idle": network_ok,
            "dom_quiet": dom_ok,
            "waited_ms": round((time.monotonic() - started) * 1000),
            "timed_out": any(reason.endswith("_timeout") for reason in reasons),
            "reason": ", ".join(reasons) if reasons else None,
        }

    async def _quick_settle(self, page, wait_after, before, stirred_for=_SETTLE_QUIET, idle_for=_SETTLE_QUIET_IDLE):
        """Wait until nothing has changed in the DOM for ``_SETTLE_QUIET``, with no request younger than 1.5 s still
        open (a long poll ages out). Quiet counts from the last change the action caused, or from its end when it
        caused none, since a debounce stays silent. A click that changed nothing and sent nothing, or any step inside
        ``brisk()``, needs only ``_SETTLE_QUIET_IDLE``. ``do`` passes shorter times. After the network's last answer
        ``_SETTLE_NET_QUIET`` is enough: what the page changes on it starts the quiet again, and what it sends on it
        shows as an open request."""
        started = self._clock()
        since = before["started"]
        cap = _SETTLE_NAV_CAP if before["kind"] in _NAV_KINDS else _SETTLE_CAP
        brief = before["kind"] in _CLICK_KINDS
        net = self.context if wait_after and self.context else None
        dom_ok = net_ok = False
        error = None
        while True:
            try:
                ready, idle, stirred = await page.evaluate(_SETTLE_PROBE_JS)
                error = None
            except Exception as exc:
                ready, idle, stirred, error = "loading", 0, True, f"dom_quiet_error: {type(exc).__name__}"
                if page.is_closed():
                    break
            elapsed = self._clock() - started
            if ready == "loading":
                cap = max(cap, _SETTLE_NAV_CAP)
            sent = net is not None and net.last_activity >= since
            need = idle_for if (brief or self._brisk) and not (stirred or sent) else stirred_for
            quiet = idle / 1000 if stirred else min(idle / 1000, elapsed)
            dom_ok = ready != "loading" and quiet >= need
            busy = net is not None and net.busy()
            calm, calm_for = (time.time() - net.last_activity, min(need, _SETTLE_NET_QUIET)) if sent else (elapsed, need)
            net_ok = not busy and calm >= calm_for
            if (dom_ok and net_ok) or elapsed >= cap:
                break
            if busy or ready == "loading":
                left = 0.03  # until something ends
            else:
                left = max(need - quiet if not dom_ok else 0, calm_for - calm if not net_ok else 0)
            await asyncio.sleep(max(0.005, min(0.1, left)))
        reasons = [error] if error else []
        if not error and not dom_ok:
            reasons.append("dom_quiet_timeout")
        if not net_ok and not page.is_closed():
            reasons.append("network_idle_timeout")
        return {
            "network_idle": net_ok if net else None,
            "dom_quiet": dom_ok,
            "waited_ms": round((self._clock() - started) * 1000),
            "timed_out": any(reason.endswith("_timeout") for reason in reasons),
            "reason": ", ".join(reasons) if reasons else None,
        }

    @contextlib.contextmanager
    def brisk(self):
        """Settle actions briefly when they stir nothing, for steps another action follows at once."""
        self._brisk = True
        try:
            yield
        finally:
            self._brisk = False

    async def blocking_challenge(self):
        """The kind of challenge holding the active tab right now, or None."""
        page = self._active_page()
        if not page:
            return None
        surf = _challenge.surface(page)
        try:
            return await _challenge.blocking(surf)
        except (*_driver.ERRORS, RuntimeError):
            return None
        finally:
            await surf.close()

    async def _intercept_challenge(self):
        """Clear a challenge the last action brought up, so the caller only sees the outcome.

        What clear_challenge cannot clear, or a program that forbids bypass, pauses the session for a
        person and comes back as status "blocked"; actions then raise ChallengeBlocked until it resumes.
        """
        if self._intercepting or not self._active_page():
            return None
        self._intercepting = True
        try:
            kind = await self.blocking_challenge()
            if not kind:
                return None
            self.events.emit("challenge", status="detected", kind=kind)
            forbids = str(self.tags.get("forbids_bypass", "")).lower() in ("1", "true", "yes")
            if forbids and kind != "interstitial":
                result = {"status": "hitl", "kind": kind, "seconds": 0.0}
            else:
                try:
                    result = await self.clear_challenge()
                except (*_driver.ERRORS, RuntimeError):
                    result = {"status": "error", "kind": kind, "seconds": None}
        finally:
            self._intercepting = False
        outcome = {"status": result["status"], "kind": result.get("kind") or kind,
                   "seconds": result.get("seconds"), "via": _cleared_via(result)}
        if result["status"] in ("clear", "passed", "solved"):
            return outcome
        outcome.update(status="blocked", cause=result["status"], via=None)
        self.events.emit("challenge", status="blocked", kind=outcome["kind"], cause=outcome["cause"])
        self.pause("challenge")
        self._blocked = outcome
        return outcome

    async def _effect_report(self, before, state, settle, challenge=None):
        after_url = state.get("url", "")
        url_changed = before["url"] != after_url
        after_dom = state.get("dom")
        dom = after_dom if url_changed else (
            _snapshot.diff(before["dom"], after_dom)
            if before["dom"] is not None and after_dom is not None else None)
        dom, dom_truncated = _effect_text(dom, _EFFECT_DOM_MAX)
        network = self.context.network.since(before["cursor"]) if self.context else []
        console = self.context.console.since(before["cursor"]) if self.context else []
        errors = self.context.errors.since(before["cursor"]) if self.context else []
        navigations = self.context.navigations.since(before["cursor"]) if self.context else []
        requests = [{"method": item.method, "url": item.url, "status": item.status,
                     "resource_type": item.resource_type} for item in network]
        failed = [item for item in network if item.status == 0]
        failed = [{"method": item.method, "url": item.url,
                   "error": (item.response_headers or {}).get("x-failure", "unknown"),
                   "resource_type": item.resource_type} for item in failed]
        scripts = [{"url": item.url, "status": item.status, "size": item.size}
                   for item in network if item.resource_type == "script"]
        console = [{"level": item.level, "text": item.text, "source": item.source, "line": item.line}
                   for item in console if item.level in ("error", "assert")]
        errors = [{"message": item.message, "stack": item.stack} for item in errors]
        events = self.events.since(before["event_cursor"], {"dialog", "download", "filechooser", "popup"})
        after_tabs = await self._effect_tabs()
        before_tabs = before["tabs"]
        after_cookies, after_storage = await asyncio.gather(
            self._effect_cookies(), self.storage() if self.effects == "full" else asyncio.sleep(0))
        cookies = _cookie_changes(before["cookies"], after_cookies)
        storage = _storage_changes(before["storage"], after_storage) if self.effects == "full" else None
        request_items, requests_truncated = _effect_list(requests)
        failed_items, failed_truncated = _effect_list(failed)
        script_items, scripts_truncated = _effect_list(scripts)
        console_items, console_truncated = _effect_list(console)
        error_items, errors_truncated = _effect_list(errors)
        event_items, events_truncated = _effect_list(events)
        opened, opened_truncated = _effect_list(
            [tab for key, tab in after_tabs.items() if key not in before_tabs and key != "active"])
        closed, closed_truncated = _effect_list(
            [tab for key, tab in before_tabs.items() if key not in after_tabs and key != "active"])
        report = {
            "action": {
                "kind": before["kind"],
                "target": before["target"],
                "started": round(before["started"], 3),
                "duration_ms": round((time.time() - before["started"]) * 1000),
            },
            "settle": settle,
            "page": {
                "before": {"url": before["url"], "title": before["title"]},
                "after": {"url": after_url, "title": state.get("title", "")},
                "history_changed": url_changed or bool(navigations),
            },
            "dom": {
                "changed": bool(dom),
                "diff": dom,
                "full": url_changed,
                "truncated": dom_truncated,
            },
            "network": {
                "requests": request_items,
                "requests_truncated": requests_truncated,
                "failed": failed_items,
                "failed_truncated": failed_truncated,
                "new_scripts": script_items,
                "new_scripts_truncated": scripts_truncated,
            },
            "console": console_items,
            "console_truncated": console_truncated,
            "errors": error_items,
            "errors_truncated": errors_truncated,
            "events": event_items,
            "events_truncated": events_truncated,
            "tabs": {
                "opened": opened,
                "opened_truncated": opened_truncated,
                "closed": closed,
                "closed_truncated": closed_truncated,
                "active_before": before_tabs.get("active", {}).get("index"),
                "active_after": after_tabs.get("active", {}).get("index"),
            },
            "cookies": cookies,
            "storage": storage,
            "challenge": challenge,
        }
        return self.redact(report)

    async def _effect_cookies(self):
        if not self._context:
            return []
        try:
            return await self._context.cookies()
        except Exception:
            return []

    async def _effect_tabs(self):
        tabs = {}
        live = [page for page in self._pages if not page.is_closed()]
        active = self._active_page()
        for index, page in enumerate(live):
            key = id(page)
            tabs[key] = {"id": self._target_ids.get(page), "index": index, "url": page.url}
            if page is active:
                tabs["active"] = tabs[key]
        return tabs

    async def _goto_tab(self):
        """The tab a goto may use, opened if there is none."""
        # attached to someone's visible browser: work in our own tab, never theirs
        shared = self._browser is not None and not self._owned and not self.headless and self._focus is None
        page = self._spare_tab() if shared else self._active_page()
        # with set_allow on, never drive an off-list active tab (e.g. a restored warm google tab): open our
        # own tab, so this navigation and any later fill/keystroke stay on scope
        off_list = False
        # only a real WEB page can be off-list; about:blank, chrome://newtab, a data: page or a chrome-error
        # page is the agent's own blank/working tab -- navigate it, never open a duplicate
        if page is not None and self._allow and not shared and _is_web(page):
            host = (urllib.parse.urlparse(page.url).hostname or "").lower()
            off_list = bool(host) and not _host_in_allowlist(host, self._allow)
            if off_list:
                page = None
        if page and shared:
            with contextlib.suppress(*_driver.ERRORS):
                await page.bring_to_front()
        if not page:
            page = await self.new_page()
            if off_list:
                self._focus = page  # drive our own tab, not the restored/front one
                self._claim(page)
        elif self._owned and not self.headless:
            self._focus = page
        return page

    async def _navigate(self, go, timeout=None):
        """Awaits ``go(timeout=...)``, a navigation of the driver's. Its limit stands still while somebody decides
        about the load, and a refused one says so."""
        seen, limit = self.events.last, timeout or self.nav_timeout
        try:
            if not self._holds:
                return await go(timeout=limit)
            try:
                with self._with_its_loads():
                    return await _steps.within(self._clock, go(timeout=0), self._clock() + limit / 1000)
            except asyncio.TimeoutError:
                raise TimeoutError(f"not loaded within {limit / 1000:g} s") from None
        except _driver.TIMEOUTS:
            raise
        except _driver.ERRORS:
            refused = self.events.since(seen, {"load_refused"})
            if refused:
                raise _hold.LoadRefused(refused[-1]["url"], refused[-1]["reason"]) from None
            raise

    async def _load(self, page, url, wait_until="load", timeout=None, retries=1):
        self._last_activity = time.time()
        for attempt in range(max(0, retries) + 1):
            try:
                await self._navigate(functools.partial(page.goto, url, wait_until=_loaded(wait_until)), timeout)
                break
            except _driver.TIMEOUTS as exc:
                if attempt >= retries:
                    raise
                _log.warning("session '%s': %s did not load (%s), trying again", self.name, url, exc)

    @_retry_on_disconnect
    async def goto(self, url, *, wait_until="load", timeout=None, retries=1):
        """Open ``url`` and wait for ``wait_until``.

        ``timeout`` (milliseconds, default the session's ``nav_timeout``) bounds each attempt. A page
        that does not get there in time is loaded again up to ``retries`` times, since a stalled first
        response is often a one-off, and only then is the timeout raised.
        """
        self._require_active()
        page = await self._goto_tab()
        before = await self._effect_start("goto", page, url)
        await self._load(page, url, wait_until, timeout, retries)
        explicit_idle = wait_until == "networkidle"
        limit = min(timeout or self.nav_timeout, _QUIET_MAX) if explicit_idle else _DOM_QUIET_MAX
        return await self._effect_result(
            before, timeout=limit, timeout_note=explicit_idle)

    @_one_batch
    @_retry_on_disconnect(retry=False)
    async def do(self, steps, *, before=None, raw=False, retype=True, limit=None, report=False, on_clipboard_shortcut=None):
        """Run steps written one a line (click "Save" => "Saved") and return how far they got and what changed.
        See hutch/steps.py for the language, and its Run.ask for ``before``, which is awaited right before every step
        that acts and may refuse it. ``raw`` and ``retype`` are fill's, for the ``type`` steps. ``limit`` is how many
        seconds the steps share. Set report=True for per-step status, target IDs and observation cursors.
        With reporting, view_status="unavailable" means the final read failed. Check the tab with look.
        A sync or async on_clipboard_shortcut(index, operation) runs after copy/cut key dispatch.
        An overlapping do() on this Session raises NotReady before any step runs."""
        with self._with_its_loads():
            return await _steps.run(self, steps, before=before, raw=raw, retype=retype, limit=limit, report=report,
                                    on_clipboard_shortcut=on_clipboard_shortcut)

    async def save_route(self, name, about="", steps=None, last=None):
        """Keep a job that was just done as a route, which ``route NAME word="value"`` in do() runs again without a model.

        Takes the steps since the last ``open``, or the ``last`` so many, with elements by name and a {word} in place of
        everything that was typed. Or give the ``steps`` yourself, one a line: the ``text`` that routes(name) gives in
        another profile or on another machine brings its description and its sites along. Returns the route: read it
        through."""
        if steps is None:
            done = list(self._journal)
            if last is None:
                opened = [i for i, note in enumerate(done) if note["step"].verb == "open"]
                done = done[opened[-1]:] if opened else done
            else:
                done = done[-int(last):]
            if not done:
                raise UsageError("nothing was done with do() yet that could be kept")
            written, hosts = _routes.compose(done)
        else:
            noted, hosts, written = _routes.parts(steps)
            about = about or noted
            if hosts is None:
                page = self._active_page()
                hosts = [_routes.host_of(line.split()[1]) for line in written if line.startswith("open ")] + [
                    _routes.host_of(page.url) if page else ""]
            bare = [str(t) for line in written for s in _steps.parse(line) for t in (s.target, s.to) if t and t.ref]
            if bare:
                raise UsageError(f"{bare[0]} is a ref, which is gone by the next visit; name the element instead")
        route = _routes.store(self.profile_dir, name, about, list(dict.fromkeys(filter(None, hosts))), written)
        return {**route, "run": _routes.usage(route)}

    def routes(self, name=None):
        """The saved routes of this profile, or one with its steps, and as the ``text`` that save_route takes elsewhere."""
        if name:
            route = _routes.load(self.profile_dir, name)
            return {**route, "run": _routes.usage(route), "text": _routes.text(route)}
        return [{"run": _routes.usage(r), "about": r["about"], "hosts": r["hosts"], "steps": len(r["steps"])}
                for r in map(functools.partial(_routes.load, self.profile_dir), _routes.names(self.profile_dir))]

    def change_route(self, name, step, to):
        """Put another step, or several lines, in the place of one step of a route; an empty ``to`` takes it out."""
        route = _routes.load(self.profile_dir, name)
        if not 1 <= int(step) <= len(route["steps"]):
            raise UsageError(f"the route {name} has steps 1 to {len(route['steps'])}")
        route["steps"][int(step) - 1:int(step)] = [line.strip() for line in str(to).splitlines() if line.strip()]
        kept = _routes.store(self.profile_dir, name, route["about"], route["hosts"], route["steps"])
        return {**kept, "run": _routes.usage(kept)}

    def delete_route(self, name):
        """Forget a saved route."""
        _routes.delete(self.profile_dir, name)

    async def view(self, target=None):
        """The active tab, or the part of it under a ref, as short text: {url, title, text, whole}."""
        page = self._require_page()
        snap = await self._aria(page)
        lines = _reader.lines(_reader.part(snap, target.removeprefix("aria-ref=")) if target else snap)
        if target and not lines:
            raise RuntimeError(f"{target} is not on the page, or nothing is in it")
        text = _reader.shorten(lines, _reader.PART if target else _reader.FULL)
        return {"url": page.url, "title": await page.title(), "text": text,
                "whole": len(text) >= sum(len(line.text) + 1 for line in lines) - 1}

    async def find(self, text):
        """The lines of the active tab that hold ``text``, with refs: {text, count}."""
        found, count = _reader.find(_reader.lines(await self._aria(self._require_page())), text)
        return {"text": found, "count": count}

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def click(self, selector, *, wait_after="networkidle", timeout=5000):
        self._require_active()
        page = self._active_page()
        if not page:
            raise RuntimeError(f"session '{self.name}' has no open page")
        self._last_activity = time.time()
        self._guard_action_host(page)
        before = await self._effect_start("click", page, selector)
        await self._click(page, selector)
        return await self._effect_result(before, wait_after=wait_after, timeout=timeout)

    async def _click(self, page, selector, spot=None):
        self._follow_new_tab_until = time.time() + 2.0  # follow a tab this click opens (e.g. a verify link)
        ref = self._at(selector)
        loc = page.locator(ref).first
        try:
            spot = spot or await self._click_point(page, ref)
        except _driver.ERRORS:
            spot = {"clickable": True, "hit": False}  # a missing or odd target: the normal click path reports it
        if not spot["clickable"]:
            await self._click_proxy(page, ref, spot)
        else:
            await self._coord_click(page, ref, loc, spot)

    async def missing_refs(self, selectors):
        """Probe each ref once on this tab. Keep missing selectors in input order, including duplicates."""
        page = self._require_page()
        refs = [s for s in selectors if isinstance(s, str) and _REF_RE.match(s)]
        if not refs:
            return []
        unique = dict.fromkeys(refs)
        probes = [asyncio.create_task(self._probe_ref(page, self._at(r, page))) for r in unique]
        try:
            found = await asyncio.gather(*probes)
        except BaseException:
            # A cancelled child does not cancel its siblings in gather().
            await cancel_and_drain(*probes)
            raise
        if None in found:
            raise NotReady("the reference check timed out. Check the active tab and read it again.")
        missing = {r for r, there in zip(unique, found) if not there}
        return [r for r in refs if r in missing]

    async def _probe_ref(self, page, ref):
        # Counting an attached ref avoids creating and disposing a handle.
        # A busy renderer can take longer to answer than the stale-ref grace period.
        try:
            read = self._past_loads(page.locator(ref).count)
            count = await _steps.within(self._clock, read, self._clock() + 1.5)
        except _driver.TIMEOUTS + (asyncio.TimeoutError,):
            return None
        except _driver.ERRORS:  # e.g. a ref in a frame that no longer exists
            return False
        return count == 1 if count else await self._there(page, ref)

    async def _there(self, page, ref):
        try:
            await (await self._handle(page, ref, ref_timeout=300)).dispose()
            return True
        except Exception:
            return False

    async def _handle(self, root, ref, *, ref_timeout=1500):
        """The element of a ref or selector. Patchright's other lookups first read the whole document for closed
        shadow roots, 70 ms on a page of 600 rows. Presence probes can use a shorter deadline than actions."""
        return await self._past_loads(lambda: root.wait_for_selector(
            ref, state="attached", timeout=ref_timeout if ref.startswith("aria-ref=") else 5000))

    async def _on(self, root, ref, script, arg=None):
        """Runs ``script`` on the element of a ref or selector."""
        handle = await self._handle(root, ref)
        try:
            return await handle.evaluate(script, arg)
        finally:
            await _quietly(handle.dispose(), None)

    async def _click_proxy(self, page, ref, spot=None):
        """Click a hidden control through a verified visible recipient."""
        pt = spot or await self._click_point(page, ref)
        if not pt["hit"] or not await self._reaches(page, pt):
            raise NotReady("cannot confirm where this click would land. Look again and choose the visible control.")
        await page.mouse.click(pt["x"], pt["y"])

    async def _click_point(self, page, ref):
        """_PROXY_POINT_JS's point in the page's own viewport. Inside a frame the script only knows the frame's
        coordinates, so the offset is added, and ``hit`` also needs every frame around it to be uncovered there.
        ``clickable`` says whether a click could land on ``ref`` itself: an sr-only control reads as visible but is not.
        ``frame`` is the frame the point is in, when that is not the page itself."""
        # A busy renderer can take longer than a presence probe to return
        # an attached element. Spend the time here, before any input.
        handle = await self._handle(page, ref)
        try:
            pt = await handle.evaluate(_PROXY_POINT_JS)
            frame = await handle.owner_frame()
        finally:
            await _quietly(handle.dispose(), None)
        if frame is not None and frame.parent_frame is not None:
            pt["frame"] = frame
        while frame is not None and frame.parent_frame is not None:
            owner = await frame.frame_element()
            try:
                around = await owner.evaluate(_FRAME_POINT_JS, [pt["x"], pt["y"]])
            finally:
                await _quietly(owner.dispose(), None)
            pt = {**pt, "x": around["x"], "y": around["y"], "hit": pt["hit"] and around["hit"],
                  "scrolled": pt["scrolled"] or around["scrolled"]}
            frame = frame.parent_frame
        return pt

    async def _reaches(self, page, pt):
        """Moves the mouse to a point in a frame until the frame sees it there. Chrome sends what the mouse does to
        the frame that lay under it in the last picture it drew, so a click right after a scroll can go to the page
        around a frame of another site, which drops it. False when the frame never saw the mouse."""
        frame = pt.get("frame")
        if frame is None:
            return True
        try:
            for near in (1, 0) * 4:  # a mouse that is moved to where it is tells the page nothing
                await frame.evaluate(_MOVE_ARM_JS)
                await page.mouse.move(pt["x"] + near, pt["y"] + near)
                if await frame.evaluate(_MOVE_SEEN_JS, 120):
                    return True
        except _driver.ERRORS:  # a missing frame cannot confirm raw coordinates
            return False
        return False

    async def _coord_click(self, page, ref, loc, pt):
        """Primary click: one raw pointer click at the element's elementFromPoint-confirmed centre -- the point
        a React/overlay submit handler accepts where Playwright's own dispatch is swallowed (vendasta, twilio,
        tines, front). 'Confirmed' means the centre actually lands on the target or a descendant, so an overlay
        is never mis-clicked; a covered or off-screen target defers to the actionability-aware path. ONE dispatch
        only -- never re-clicked (a second submit once made duplicate accounts)."""
        if not pt.get("hit"):  # centre covered/off-screen: let the actionability path wait + report
            if self.humanize:
                await asyncio.wait_for(_human.click(page, loc), 10)
            else:
                await page.click(ref, timeout=5000)
            return
        if self.humanize:
            await _human.move(page, pt["x"], pt["y"])  # move like a hand, then press-hold-release dead-centre
            await asyncio.sleep(random.uniform(0.04, 0.12))
            await page.mouse.down()
            await asyncio.sleep(random.uniform(0.055, 0.13))  # a human press-hold, not an instant bot click
            await page.mouse.up()
        elif await self._reaches(page, pt):
            await page.mouse.click(pt["x"], pt["y"])
        else:
            await page.click(ref, timeout=5000)

    async def _took_value(self, root, ref, min_len=1):
        """Whether a field holds at least ``min_len`` chars that are not white space: a React controlled input can
        drop a programmatic set (ends empty), and a locator op cut short mid-type leaves a partial value -- both fall
        short. White space doesn't count, since a page may trim it and an editor keeps line breaks as elements.
        ``root`` is a page or a frame (both resolve ``ref`` the same way)."""
        with _allow_input_fallback():
            return bool(await self._on(
                root, ref, "(e, n) => (('value' in e ? e.value : e.textContent) || '').replace(/\\s/g, '').length >= n", min_len))
        return True  # an odd target we cannot read: do not force a retype

    async def _focus_field(self, root, ref, *, select=False):
        """Check the recipient after synchronous focus and selection handlers have run."""
        tag = await self._on(root, ref, """(e, select) => {
            e.focus();
            if (select) {
                if (e.select) e.select(); else getSelection().selectAllChildren(e);
            }
            return e.getRootNode().activeElement === e ||
                (e.isContentEditable && document.activeElement?.contains(e)) ? e.tagName : null;
        }""", select)
        if not tag:
            raise RuntimeError("the field lost focus. Check the target before sending more keys.")
        return tag

    async def _type_into(self, root, ref, value, keyboard):
        """Retype into a controlled field only after confirming the keyboard recipient."""
        tag = await self._focus_field(root, ref, select=True)
        await self._type_lines(keyboard, value, keyboard.type, tag == "INPUT")

    @staticmethod
    async def _type_lines(keyboard, value, type_line, one_line=False):
        """Types text without ever pressing Enter or Tab, which would send a message or leave the field: line breaks
        and tabs go in as text, and as spaces in a field of one line."""
        for piece in re.split(r"(\r\n|[\r\n\t])", value):
            if piece and piece in "\r\n\t":
                await keyboard.insert_text(" " if one_line else "\t" if piece == "\t" else "\n")
            elif piece:
                await type_line(piece)

    async def _fillable_gate(self, root, ref, selector):
        """Fail loud instead of silently no-op'ing on a fill target that cannot take text: a selector that
        matches nothing, or a field that is not rendered -- revealed only after a click, or ``type=hidden``.
        A visible but React-controlled field that merely drops a programmatic set passes the gate and is
        handled by the retype path."""
        try:
            el = await (self._handle(root, ref) if ref.startswith("aria-ref=") else root.query_selector(ref))
        except _driver.TIMEOUTS:
            raise RuntimeError("field lookup timed out before filling. Check the page and field again.") from None
        except Exception as exc:
            if _is_disconnect(exc):
                raise
            return  # odd selector engine: let the fill path try and report
        if el is None:
            raise RuntimeError(f"no element matches '{selector}'")
        try:
            ok = bool(await el.evaluate(_FILLABLE_JS))
        except Exception as exc:
            if _is_disconnect(exc):
                raise
            return  # cannot evaluate an odd target: do not block a legitimate fill
        finally:
            await _quietly(el.dispose(), None)
        if not ok:
            raise RuntimeError(f"'{selector}' is hidden; reveal it first")

    async def _native_set(self, root, ref, value):
        """Last-resort fill for a controlled input the keyboard cannot reach: set the value through the native
        prototype setter and fire input + change, which React's value tracker commits. ``value`` is the already
        domain-resolved string (same path as fill) -- never a {{placeholder}}."""
        with _allow_input_fallback():
            await self._on(root, ref, _NATIVE_SET_JS, value)

    async def _ensure_filled(self, root, ref, val, keyboard, pause=0.15):
        """After a fill, make sure the value actually stuck, and fail loud if it never does -- a silent empty
        fill is the worst failure mode. A React controlled input can drop a programmatic set outright or clear
        it a tick later. Re-check (by length, never by content) after a settle; if the field falls short,
        retype real keystrokes, then the native setter + input/change; if it is still empty, raise."""
        if not val:
            return
        need = _solid(val)
        if await self._took_value(root, ref, need):
            if not pause:
                return
            await asyncio.sleep(pause)  # a controlled input can clear a programmatic set a tick later
            if await self._took_value(root, ref, need):
                return
        await self._type_into(root, ref, val, keyboard)  # real keystrokes a controlled input keeps
        if await self._took_value(root, ref, need):
            return
        await self._native_set(root, ref, val)  # native setter + events for a field the keyboard can't reach
        if await self._took_value(root, ref, need):
            return
        if not await self._took_value(root, ref, 1):  # truly empty after every strategy -- never echo the value
            raise RuntimeError(f"fill: '{ref}' is still empty after programmatic, keyboard and native-set")

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def fill(self, selector, value, *, press_enter=False, raw=False, retype=True):
        """Replace a field's text. ``raw`` types {{name}} as it is written, instead of the stored secret of that name.
        ``retype=False`` sets the field once, for a page that takes the text at once and empties the field: the result
        then has ``held``, "given", "empty" or "different" (white space aside), and Enter is pressed only on "given"."""
        self._require_active()
        page = self._active_page()
        if not page:
            raise RuntimeError(f"session '{self.name}' has no open page")
        self._last_activity = time.time()
        self._guard_action_host(page)
        before = await self._effect_start("fill", page, selector)
        if retype:
            await self._fill(page, selector, value, press_enter, raw=raw)
            return await self._effect_result(before)
        held = await self._fill_once(page, selector, value, press_enter, raw)
        return {**await self._effect_result(before), "held": held}

    async def _fill_once(self, page, selector, value, press_enter=False, raw=False):
        """Fills a field without a second try, and says what it holds 150 ms later."""
        ref = self._at(selector)
        val = value if raw else self._secret(value, page)
        await self._fillable_gate(page, ref, selector)
        with _allow_input_fallback():
            await self._put(page, ref, val)
        await asyncio.sleep(0.15)
        held = await self._on(page, ref, """(e, given) => {
            const solid = t => (t || '').replace(/\\s/g, ''), has = solid('value' in e ? e.value : e.textContent);
            return has === solid(given) ? 'given' : has ? 'different' : 'empty'; }""", val)
        if press_enter and held == "given":
            await self._focus_field(page, ref)
            await page.keyboard.press("Enter")
        return held

    async def _put(self, page, ref, val):
        """The first way of filling: once, and in at most 8 s, since some pages stall a locator op for 30 s."""
        async def _primary():
            if self.humanize:
                field = page.locator(ref).first
                await _human.click(page, field)
                with _allow_input_fallback():
                    await self._on(
                        page, ref, "e => { if (e.select) e.select(); else getSelection().selectAllChildren(e); }")
                one_line = await self._on(page, ref, "e => e.tagName === 'INPUT'")
                await self._type_lines(page.keyboard, val, functools.partial(_human.type_text, page), one_line)
            else:
                await page.fill(ref, val, timeout=4000)

        await asyncio.wait_for(_primary(), 8)

    async def _fill(self, page, selector, value, press_enter=False, pause=0.15, raw=False):
        """Fills a field and returns how many characters, white space aside, it should hold."""
        ref = self._at(selector)
        val = value if raw else self._secret(value, page)
        await self._fillable_gate(page, ref, selector)
        with _allow_input_fallback():
            await self._put(page, ref, val)
        # make sure the value stuck -- a React controlled input can drop it or clear it a tick later; the
        # retype (evaluate focus + keyboard) succeeds even where locator actionability stalls
        await self._ensure_filled(page, ref, val, page.keyboard, pause)
        if press_enter:
            await self._focus_field(page, ref)
            await page.keyboard.press("Enter")
        return _solid(val)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def type_text(self, selector, text, *, delay=50):
        self._require_active()
        page = self._active_page()
        if not page:
            raise RuntimeError(f"session '{self.name}' has no open page")
        self._last_activity = time.time()
        self._guard_action_host(page)
        before = await self._effect_start("type", page, selector)
        if self.humanize:
            await _human.click(page, page.locator(self._at(selector)).first)
            await _human.type_text(page, self._secret(text, page))
        else:
            await page.type(self._at(selector), self._secret(text, page), delay=delay)
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def press(self, selector, key):
        self._require_active()
        page = self._active_page()
        if not page:
            raise RuntimeError(f"session '{self.name}' has no open page")
        self._last_activity = time.time()
        before = await self._effect_start("press", page, selector)
        await self._carried_out(page.press(self._at(selector), key))
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def select_option(self, selector, value):
        self._require_active()
        page = self._active_page()
        if not page:
            raise RuntimeError(f"session '{self.name}' has no open page")
        self._last_activity = time.time()
        self._guard_action_host(page)
        before = await self._effect_start("select", page, selector)
        await self._carried_out(page.select_option(self._at(selector), value))
        return await self._effect_result(before)

    async def request(self, url=None, *, method=None, headers=None, body=None, seq=None, follow=True,
                      hosts=(), credentials="include", limit=100_000, timeout=30000):
        """Send one request from the tab on its origin, like a repeater: real Chrome, its cookies, its CORS.

        ``seq`` starts from a captured request (method, url, headers, body); the other arguments override it,
        headers merging by name (a None value removes one). Headers a page may not set (cookie, host, origin,
        sec-*, ...) are left to the browser and listed under ``dropped``. Returns status, headers and body, plus
        the ``seq`` of the request's own captured entry, whose raw view has what fetch hides (set-cookie names).
        The browser never follows a redirect on its own: with ``follow`` Hutch follows one only while it stays on
        the request's host (or one in ``hosts``), and a redirect anywhere else comes back unfollowed with its
        status and location, so a request never reaches a host it was not sent to.
        """
        _refuse_masked(url, headers, body)
        base = None
        if seq is not None:
            base = next((e for e in (self.context.network.all() if self.context else []) if e.seq == seq), None)
            if base is None:
                raise ValueError(f"no captured request with seq {seq}")
        url = url or (base.url if base else None)
        if not url or not url.startswith(("http://", "https://")):
            raise ValueError("request needs an http(s) url or the seq of a captured request")
        method = (method or (base.method if base else "GET")).upper()
        merged = {k.lower(): v for k, v in ((base.request_headers if base else None) or {}).items()}
        merged.update({k.lower(): v for k, v in (headers or {}).items()})
        dropped = sorted(k for k, v in merged.items()
                         if v is not None and (k in _UNSETTABLE or k.startswith(("sec-", "proxy-", ":"))))
        sendable = {k: v for k, v in merged.items() if v is not None and k not in dropped}
        if body is None and base is not None and method not in ("GET", "HEAD"):
            body = base.request_body
        target = urllib.parse.urlsplit(url)
        allowed = {(target.scheme, target.netloc), *(("https", h) for h in hosts), *(("http", h) for h in hosts)}
        pages = [p for p in (self._context.pages if self._context else []) if p.url.startswith(("http://", "https://"))]
        same = [p for p in pages if urllib.parse.urlsplit(p.url)[:2] == target[:2]]
        page = same[-1] if same else self._require_page()
        self._last_activity = time.time()
        await self._remember_masked(page)
        result = {"sent": {"method": method, "url": url, "headers": sendable, "body": body}, "dropped": dropped,
                  "from_tab": page.url}
        hops, here, verb, payload = [], url, method, body
        for _ in range(11):
            got, entry = await self._fetch_once(page, here, verb, sendable, payload, credentials, limit, timeout)
            status = got.get("status") or (entry.status if entry else None)
            location = (entry.response_headers or {}).get("location") if entry else None
            if got.get("status") is not None or not location:
                break
            nxt = urllib.parse.urljoin(here, location)
            if not follow or urllib.parse.urlsplit(nxt)[:2] not in allowed:
                got = {**got, "status": status, "location": nxt}
                if follow:
                    got["note"] = f"redirect to {urllib.parse.urlsplit(nxt).netloc} not followed: another host"
                break
            hops.append({"status": status, "from": here, "to": nxt})
            if status == 303 or (status in (301, 302) and verb not in ("GET", "HEAD")):
                verb, payload = "GET", None
            here = nxt
        result.update(got)
        if hops:
            result["redirects"], result["url"] = hops, here
        if "headers" in got:
            result["headers"] = dict(got["headers"])
            result["truncated"] = got["size"] > limit
        if entry is not None:
            result["seq"] = entry.seq
        if not same:
            result["note"] = result.get("note") or "sent from a tab on another origin, so the browser applied CORS"
        return self.redact(result)

    async def _fetch_once(self, page, url, method, headers, body, credentials, limit, timeout):
        start = max((e.seq for e in self.context.network.all()), default=0) if self.context else 0
        try:
            got = await asyncio.wait_for(page.evaluate(
                _REQUEST_JS, [url, method, headers, body, credentials, limit]), timeout / 1000)
        except asyncio.TimeoutError:
            return {"error": f"no response within {timeout} ms"}, None
        entry = None
        for _ in range(30 if "error" not in got else 0):
            entry = next((e for e in (self.context.network.since(start) if self.context else [])
                          if e.method.upper() == method and e.url == url), None)
            if entry is not None and entry.status is not None:
                break
            await asyncio.sleep(0.1)
        return got, entry

    @_retry_on_disconnect(retry=False)
    async def evaluate(self, expression, *, read_only=False):
        """Run JavaScript in the page and return its result. With ``read_only`` V8 stops it at the first thing that
        could change the page, its storage or a server, so it needs nobody's yes; it can't wait for promises then."""
        page = self._active_page()
        if not page:
            raise self._detached_error()
        self._last_activity = time.time()
        _refuse_masked(expression)
        await self._remember_masked(page)
        try:
            result = await asyncio.wait_for(
                self._look_up(page, expression) if read_only else page.evaluate(expression, **_driver.main_world(page)),
                _EVAL_TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"session '{self.name}': evaluate did not return after {_EVAL_TIMEOUT}s; the tab is likely "
                f"navigating or its handle detached. Check `hutch tabs {self.name}` and reattach or reload."
            ) from None
        return self.redact(result)

    async def _look_up(self, page, expression):
        cdp = await page.context.new_cdp_session(page)
        try:
            for script in (expression, f"({expression})()"):
                found = await cdp.send("Runtime.evaluate", {
                    "expression": script, "throwOnSideEffect": True, "returnByValue": True, "timeout": 5000})
                wrong = found.get("exceptionDetails")
                if wrong:
                    said = str((wrong.get("exception") or {}).get("description") or wrong.get("text")).splitlines()[0][:300]
                    if "side-effect" in said:
                        said = ("Chrome could not rule out a change, so the read was stopped before it did anything "
                                "that might change the page. Some browser versions refuse ordinary DOM reads. "
                                "Try look or find.")
                    raise UsageError(said)
                if found["result"].get("type") != "function":
                    return found["result"].get("value", found["result"].get("unserializableValue"))
        finally:
            with contextlib.suppress(Exception):
                await cdp.detach()

    async def read_challenge(self):
        """The challenge parameters an external solver needs, or None when no challenge is present.

        Hutch does not solve: a gated adapter takes this descriptor, solves it (scope gate + ledger),
        and hands back {token, user_agent} for apply_token. Kinds: turnstile, recaptcha_v2,
        recaptcha_v3 (enterprise flagged), arkose. A v3 action is present only when the session was
        armed with arm_solver before the page called grecaptcha.execute.
        """
        page = self._active_page()
        if not page:
            raise self._detached_error()
        self._last_activity = time.time()
        key = json.dumps(self._solver_key) if self._solver_key else "null"
        return await page.evaluate(f"({_solver.READ_JS})({key})", **_driver.main_world(page))

    async def apply_token(self, kind, token, *, user_agent=None):
        """Inject a solver's answer for a challenge kind; returns {applied, field, callback_fired}.

        Turnstile applies user_agent (CDP) before firing the callback so the verify request carries the
        user agent the solver used; recaptcha_v3 stashes the token so the next grecaptcha.execute
        resolves to it (single use, so the caller solves then applies at once).
        """
        if kind not in _solver.KINDS:
            raise ValueError(f"apply_token: unknown kind {kind!r}; one of {', '.join(_solver.KINDS)}")
        if not isinstance(token, str) or not token:
            raise ValueError("apply_token: token must be a non-empty string")
        page = self._active_page()
        if not page:
            raise self._detached_error()
        self._last_activity = time.time()
        self._guard_action_host(page)
        if user_agent:
            await self.cdp_send("Emulation.setUserAgentOverride", {"userAgent": user_agent})
        args = {"kind": kind, "token": token, "key": self._solver_key}
        return await page.evaluate(f"({_solver.APPLY_JS})({json.dumps(args)})", **_driver.main_world(page))

    async def arm_solver(self):
        """Opt this session into the quiet challenge hook (the factory arms signup sessions only).

        Adds the init script to the context so it runs on every future document, and injects it into
        the page already open. It captures only a reCAPTCHA (sitekey, action) and a Turnstile render's
        parameters, under a random non-enumerable key, adding no identifiable global. Idempotent.
        """
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")
        if not self._solver_key:
            self._solver_key = "k" + os.urandom(8).hex()
            await self._context.add_init_script(_solver.hook_js(self._solver_key))
            page = self._active_page()
            if page:
                await page.evaluate(_solver.hook_js(self._solver_key), **_driver.main_world(page))
        return {"armed": True, "key": self._solver_key}

    @staticmethod
    async def _release_wait_result(handle):
        # The caller gets a snapshot. A vanished document may have already
        # discarded the handle. Never keep the driver waiting indefinitely.
        if handle is not None:
            await drain(asyncio.create_task(asyncio.wait_for(handle.dispose(), 1)))

    async def _wait_for_condition(self, page, condition):
        """Return the view of the tab that satisfied the condition, including through cleanup."""
        stream = self.events
        target = self._target_ids.get(page)

        def check(document=None):
            self._require_active()
            if (stream is not self.events or stream.terminal or page.is_closed() or self._shown_page() is not page
                    or (target is not None and self._target_ids.get(page) != target)):
                raise NotReady("the tab changed during the wait. Check the open tabs.")
            if document is not None and (self._dom_generation.get(page) is not document[0] or page.url != document[1]):
                raise NotReady("the document changed while reading the result. Check the tab and wait again.")

        async def read(lost):
            check()
            handle = await condition(lost)
            document = self._dom_generation.get(page), page.url
            await self._release_wait_result(handle)
            check(document)
            return document, await self.page_state()

        with self._until_disconnect() as lost:
            reading = asyncio.create_task(read(lost))
            try:
                await asyncio.wait({reading, lost}, return_when=asyncio.FIRST_COMPLETED)
                if lost.done():
                    raise NotReady("the tab or connection ended during the wait. Check the open tabs.")
                document, result = reading.result()
                check(document)
                return result
            finally:
                await cancel_and_drain(reading)

    @_retry_on_disconnect(retry=False)
    async def wait_for(self, selector=None, *, state="visible",
                       url=None, timeout=30000):
        self._require_active()
        page = self._active_page()
        if not page:
            raise RuntimeError(f"session '{self.name}' has no open page")
        self._last_activity = time.time()
        if url:
            return await self._wait_for_condition(page, lambda lost: _document_wait.wait(
                page, lost, "load", timeout, url=url))
        elif selector:
            ref = self._at(selector, page)
            return await self._wait_for_condition(page, lambda _: page.wait_for_selector(
                ref, state=state, timeout=timeout))
        return await self.page_state()

    async def cookies(self, urls=None):
        if not self._context:
            return []
        if urls:
            return await self._context.cookies(urls)
        return await self._context.cookies()

    async def set_cookie(self, **cookie):
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")
        await self._context.add_cookies([cookie])

    async def set_cookies(self, cookies):
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")
        await self._context.add_cookies(cookies)

    async def delete_cookies(self):
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")
        await self._context.clear_cookies()

    async def storage(self):
        page = self._active_page()
        if not page:
            return {"localStorage": {}, "sessionStorage": {}}
        return await page.evaluate("""() => {
            const ls = {}; const ss = {};
            try { for (let i = 0; i < localStorage.length; i++) {
                const k = localStorage.key(i); ls[k] = localStorage.getItem(k);
            }} catch(e) {}
            try { for (let i = 0; i < sessionStorage.length; i++) {
                const k = sessionStorage.key(i); ss[k] = sessionStorage.getItem(k);
            }} catch(e) {}
            return {localStorage: ls, sessionStorage: ss};
        }""")

    async def devtools(self, panel, *, selector=None, url=None, path=None, limit=None, maps=False, hosts=()):
        """A DevTools panel, read without touching the page's JavaScript world.

        elements: one element (selector or ref) with attributes, box, computed styles and HTML.
        sources: scripts the page loaded, or with ``url`` the captured text of one.
        routes: API paths, same-site URLs, GraphQL operations and source maps the page's scripts name, each
            marked with whether the app has requested it yet; ``maps=True`` also reads the source maps on the
            page's host (and ``hosts``) and searches the original files they carry.
        application: cookies, local and session storage, IndexedDB, CacheStorage, service workers.
        performance: navigation and paint timings, resource totals by type.
        websockets: sockets with their frames.
        har: every captured request as a HAR 1.2 file at ``path`` (or the artifacts dir).
        """
        if panel not in _devtools.PANELS:
            raise ValueError(f"panel must be one of {', '.join(_devtools.PANELS)}")
        if panel == "har":
            from hutch import __version__
            from hutch.artifacts import ArtifactStore
            entries = self.context.network.all() if self.context else []
            data = self.redact(_devtools.har(entries, version=__version__))
            where = _devtools.write_har(data, path) if path else ArtifactStore().save_har(self.name, data).path
            return {"path": where, "entries": len(entries)}
        if panel == "websockets":
            return self.redact(_devtools.websockets(self.context, limit or 200))
        page = self._require_page()
        await self._remember_masked(page)
        return self.redact(await self._panel(page, panel, selector, url, limit, maps, hosts))

    async def _panel(self, page, panel, selector, url, limit, maps=False, hosts=()):
        if panel == "elements":
            if not selector:
                raise ValueError("elements needs a selector or a ref")
            return await _devtools.elements(page, self._at(selector))
        if panel == "sources":
            return await _devtools.sources(page, self.context, url=url, limit=limit or _devtools.SOURCE_MAX)
        if panel == "routes":
            return await _devtools.routes(page, self.context, limit=limit or 500, maps=maps, hosts=tuple(hosts or ()))
        if panel == "application":
            return await _devtools.application(page, self._context)
        return await _devtools.performance(page)

    async def set_storage(self, key, value, *, session_storage=False):
        page = self._active_page()
        if not page:
            raise RuntimeError(f"session '{self.name}' has no open page")
        store = "sessionStorage" if session_storage else "localStorage"
        await page.evaluate(
            f"{store}.setItem({json.dumps(key)}, {json.dumps(value)})")

    async def _mask_secrets(self, page):
        """Hide secret field values (passwords, tokens, keys) in the rendered page before a capture.

        Masks exactly the fields and displayed values the text redaction hides, so an evidence image never
        leaks a secret even on a site that shows its password field (a 'show password' toggle). Reversed by
        ``_unmask_secrets``; the pair wraps every screenshot unless the caller opts out.
        """
        values = set(v for v in self._masked if v)
        with contextlib.suppress(Exception):
            # load secrets bound to this page from the on-disk store, so a screenshot in a different process
            # from the fill still blurs the field (self._masked does not cross hutch call processes)
            values.update(v for v in _secrets.values_for(page.url) if v)
        arg = {"mode": "mask", "secrets": list(values)}
        for frame in page.frames[:20]:
            with contextlib.suppress(*_driver.ERRORS, asyncio.TimeoutError):
                await asyncio.wait_for(frame.evaluate(_MASKED_JS, arg), _FRAME_EVAL_TIMEOUT)

    async def _unmask_secrets(self, page):
        for frame in page.frames[:20]:
            with contextlib.suppress(*_driver.ERRORS, asyncio.TimeoutError):
                await asyncio.wait_for(frame.evaluate(_UNMASK_JS), _FRAME_EVAL_TIMEOUT)

    async def _shoot(self, page, kwargs, mask_secrets, *, annotate=False):
        # An overlay and the field masks are shared DOM state. Own both
        # until the last cleanup finishes, even for a plain capture.
        lock = self._capture_locks.get(page)
        if lock is None:
            lock = self._capture_locks[page] = asyncio.Lock()
        check = self._capture_guard(page, "Screenshot")
        async with lock:
            check()
            if annotate:
                return await self._annotated_capture(page, kwargs, mask_secrets, check)
            return await self._capture_image(page, kwargs, mask_secrets, check)

    async def _capture_image(self, page, kwargs, mask_secrets, check):
        if not mask_secrets:
            return await page.screenshot(**kwargs)
        try:
            await self._mask_secrets(page)
            check()
            return await page.screenshot(**kwargs)
        finally:
            # A cancellation can arrive after only some frames were masked.
            cleanup = asyncio.create_task(self._unmask_secrets(page))
            await drain(cleanup)
            cleanup.result()

    async def screenshot(self, *, full_page=False, path=None, mask_secrets=True):
        kwargs = {"full_page": full_page, "scale": "css"}  # a place in the picture is that place for a click, on any screen
        if path:
            kwargs["path"] = path

        page = self._active_page()
        if not page:
            raise self._detached_error()
        # Retrying after recovery could write another tab's pixels to path.
        return await self._shoot(page, kwargs, mask_secrets)

    async def page_state(self, *, dom_cursor=None, dom_patch=False):
        """Pass a dom_cursor to omit identical trees. True enables range edits, 'sparse' also allows row edits."""
        return await self._read_page_state(dom_cursor=dom_cursor, dom_patch=dom_patch)

    @_retry_on_disconnect(fallback=lambda: {"url": "", "title": "", "dom": None})
    async def _read_page_state(self, *, dom_cursor=None, dom_patch=False, popup_from=None):
        if dom_cursor is not None and not isinstance(dom_cursor, str):
            raise ValueError("dom_cursor must be a string")
        sparse = type(dom_patch) is str and dom_patch == "sparse"
        if (type(dom_patch) is not bool and not sparse) or (dom_patch and dom_cursor is None):
            raise ValueError("dom_patch must be a boolean or 'sparse' and requires dom_cursor when enabled")
        page = self._active_page()
        if not page:
            raise self._detached_error()
        self._last_activity = time.time()
        stream = self.events
        followed = self._followed_tab
        for attempt in range(2):
            generation, url = self._dom_generation.get(page), page.url
            initial = self._seen.get(page)
            taken = time.monotonic()
            reading = asyncio.create_task(self._aria(page))
            try:
                title = await page.title()
                dom = await _quietly(asyncio.shield(reading), None)
            except BaseException:
                await cancel_and_drain(reading)
                raise
            current = self._active_page() if self.events is stream and not stream.terminal else None
            if current is not page:
                # A popup's first response can arrive during the post-click read.
                # Discard the opener's view and read its newly followed child once.
                child = self._followed_tab
                if (popup_from is page and current is not None and child is not None and child is not followed
                        and child() is current and self._openers.get(current) is page and not page.is_closed()):
                    return await self.page_state()
                raise RuntimeError("page_state target changed while reading. Select a tab and request a fresh tree.")
            if generation is self._dom_generation.get(page) and page.url == url:
                break
            if dom_cursor is not None or attempt:
                raise RuntimeError("page_state navigation or frame change during read. Request a fresh tree with dom_cursor=''.")
        previous = self._previous_snapshot(page, initial, taken, "page_state")
        if dom_cursor is not None:
            validator = self._dom_cursors.get(page)
        if dom is None:
            self._dom_cursors.pop(page, None)
        result = {
            "url": url,
            "title": title,
            "dom": dom,
            "changes": self._delta(page, url, dom, taken) if dom is not None else None,
        }
        if dom_cursor is not None:
            # A summary can omit focus changes. Compare the complete redacted
            # snapshot, including refs, before allowing the caller to reuse it.
            valid = bool(dom_cursor and validator == (stream.stream_id, dom_cursor)
                         and previous and previous[0] == url and previous[1] is not None and dom is not None)
            reuse = valid and previous[1] == dom
            cursor = None
            if dom is not None:
                cursor = dom_cursor if reuse else "d" + os.urandom(16).hex()
                self._dom_cursors[page] = (self.events.stream_id, cursor)
            result.update(dom_cursor=cursor, dom_reused=reuse)
            if reuse:
                result["dom"] = None
            elif dom_patch and valid:
                patch = _snapshot.line_patch(previous[1], dom, dom_cursor, sparse=sparse)
                if patch is not None:
                    result.update(dom=None, dom_patch=patch)
        return result

    def _previous_snapshot(self, page, initial, taken, operation):
        previous = self._seen.get(page)
        # Two reads can start in the same monotonic clock tick.
        if previous is not initial and previous and previous[2] >= taken:
            raise NotReady(f"{operation} superseded by a newer observation. Use the latest tree or read again.")
        return previous

    def _remember_snapshot(self, page, url, snap, taken):
        self._dom_cursors.pop(page, None)
        self._seen[page] = (url, snap, taken)

    def _delta(self, page, url, snap, taken):
        """What changed since the agent last saw this tab; None after a navigation or first look. ``taken`` is
        when the snapshot began, so a change that landed while it was read never counts as seen."""
        prev = self._seen.get(page)
        self._remember_snapshot(page, url, snap, taken)
        if not prev or prev[0] != url:
            return None
        return _snapshot.diff(prev[1], snap)

    @_retry_on_disconnect
    async def aria_snapshot(self, *, selector=None, interactive=False, diff=False):
        """Accessibility tree with refs (e12) usable as selectors in every action.

        interactive: only elements an agent can act on (plus headings).
        diff: only what changed since this tab was last snapshotted; the full tree after a navigation.
        """
        page = self._require_page()
        stream, url, generation = self.events, page.url, self._dom_generation.get(page)
        initial, taken = self._seen.get(page), time.monotonic()

        def check():
            if self.events is not stream or stream.terminal or self._active_page() is not page:
                raise NotReady("aria_snapshot target changed while reading. Select a tab and request a fresh tree.")
            if page.url != url or generation is not self._dom_generation.get(page):
                raise NotReady("aria_snapshot navigation or frame change during read. Request a fresh tree.")
            return self._previous_snapshot(page, initial, taken, "aria_snapshot")

        if selector:
            snap = await self._aria(page, page.locator(self._at(selector)))
            check()
            await _quietly(page.aria_snapshot(mode="ai"), None)  # a part's snapshot drops every ref outside it
        else:
            snap = await self._aria(page)
        previous = check()
        if not selector and diff and previous and previous[0] == url:
            return self._delta(page, url, snap, taken) or "no changes"
        result = snap
        if interactive:
            result = await self._name_unnamed(page, _snapshot.interactive(snap))
            check()
        if not selector:
            self._remember_snapshot(page, url, snap, taken)
        return result

    async def _aria(self, page, target=None, **kwargs):
        named = await self._past_loads(lambda: self._remember_masked(page))
        snap = await self._past_loads(lambda: (target or page).aria_snapshot(mode="ai", **kwargs))
        if self.driver == "patchright":  # the other driver keeps its refs where the next program can't see them
            snap = await self._name_documents(page, snap, named, whole=target is None)
        return self.redact(snap)

    async def _name_documents(self, page, snap, named, whole=False):
        """``snap`` with each ref as every program on this page knows it: the driver names a document by how many it
        has met itself, so the f2e3 of one program is the f1e3 of another. The first ref of a ``whole`` page is of the
        page's own document, which can be asked without finding an element in it first: 3 ms and not 40."""
        names = self._documents.setdefault(page, {})
        first = {}
        for m in _SNAP_REF.finditer(snap):
            first.setdefault(m[2] or "", (m[2] or "") + m[3])
        own = next(iter(first), None) if whole else None
        for mine in [d for d in first if d not in names]:
            # Choose locally. Sending the history to every new document
            # costs quadratic wire bytes over a long series of navigations.
            candidate = mine
            if mine in named or mine in names.values():
                taken = set(names.values()).union(named)
                n = 1
                while f"f{n}" in taken:
                    n += 1
                candidate = f"f{n}"
            with contextlib.suppress(*_driver.ERRORS):  # that document has just gone: its refs with it
                if mine == own:
                    names[mine] = await page.main_frame.evaluate(_NAME_JS, candidate)
                else:
                    names[mine] = await self._on(page, f"aria-ref={first[mine]}", _DOCUMENT_JS, candidate)
        if any(names.get(d, d) != d for d in first):
            snap = _SNAP_REF.sub(lambda m: m[1] + names.get(m[2] or "", m[2] or "") + m[3], snap)
        return snap

    def _at(self, selector, page=None):
        """A selector for the driver, from a ref (e12, f1e3) or any other selector."""
        if not (isinstance(selector, str) and _REF_RE.match(selector)):
            return selector
        page = page or self._active_page()
        names = self._documents.get(page) if page else None
        at = selector.index("e")
        name = selector[:at]
        # the newest document of that name, since another program names what it opened without knowing ours
        mine = next((d for d in reversed(names) if names[d] == name), None) if names else name
        if mine is None:
            mine = "gone-" + name if name in names else name
        return f"aria-ref={mine}{selector[at:]}"

    async def _remember_masked(self, page):
        """Values in password, one-time-code, CSS-masked and credential-named fields, read in an isolated world.

        A field with no label of its own counts when the text a person would read as its label (API Key, Client
        secret) names a secret, and so does a key-shaped value, in a field or as text, under such a label or beside
        a rotate, regenerate or reveal button.

        Runs before every snapshot, so it also has each document count its own refs. Returns the documents' names.
        """
        named, script = [], _MASKED_JS
        if self.driver == "patchright":
            script = f"() => [({_REFS_JS})(), ({_MASKED_JS})()]"
        for frame in page.frames[:20]:
            with contextlib.suppress(*_driver.ERRORS, asyncio.TimeoutError):
                found = await asyncio.wait_for(frame.evaluate(script), _FRAME_EVAL_TIMEOUT)
                if self.driver == "patchright":
                    name, found = found
                    named.append(name)
                self._masked.update(v for v in found if len(v) >= 4)
        return named

    def redact(self, value):
        """Output as an agent may see it: stored secrets as {{name}}, values seen in masked fields as [masked]."""
        return _secrets.redact(value, self._masked, learn=self._masked)

    async def _name_unnamed(self, page, listing):
        """Give icon-and-text buttons and links the visible text the accessibility name missed."""
        lines = listing.splitlines()
        hits = [(i, m) for i, m in enumerate(map(_UNNAMED.match, lines[:401])) if m]
        texts = await asyncio.gather(*(_quietly(page.locator(self._at(m["ref"])).inner_text(timeout=800), "")
                                       for _, m in hits))
        for (i, m), text in zip(hits, texts):
            text = " ".join(text.split())
            if text:
                lines[i] = f'- {m["role"]} "{text[:80]}" [ref={m["ref"]}]{m["rest"].split(" near ", 1)[0]}'
        return self.redact("\n".join(lines))

    async def annotated_screenshot(self, *, path=None, mask_secrets=True):
        """Viewport screenshot with every actionable element boxed and labelled by its ref."""
        page = self._require_page()
        return await self._shoot(page, {"path": path, "scale": "css"}, mask_secrets, annotate=True)

    async def _annotated_capture(self, page, kwargs, mask_secrets, check):
        snap = await self._aria(page, boxes=True)
        check()
        size = await page.evaluate("[innerWidth, innerHeight]")
        check()
        items = [b for b in _snapshot.boxes(snap)
                 if b["x"] < size[0] and b["y"] < size[1] and b["x"] + b["w"] > 0 and b["y"] + b["h"] > 0]
        # Acquire the detached node first. A cancelled append can still reach
        # the renderer, and an ID lookup could remove a page-owned replacement.
        overlay = await page.evaluate_handle(_ANNOTATE_JS, items)
        try:
            check()
            await overlay.evaluate("root => document.documentElement.append(root)")
            check()
            image = await self._capture_image(page, kwargs, mask_secrets, check)
        finally:
            try:
                remove = asyncio.create_task(asyncio.wait_for(overlay.evaluate("root => root.remove()"),
                                                              _FRAME_EVAL_TIMEOUT))
                await drain(remove)
            finally:
                await self._release_wait_result(overlay)
        remove.result()
        legend = "\n".join(f'{b["ref"]} {b["role"]} "{b["name"]}"'.replace(' ""', "") for b in items)
        return image, legend

    @_retry_on_disconnect(fallback=[])
    async def observe(self):
        self._require_active()
        page = self._active_page()
        if not page:
            raise self._detached_error()
        self._last_activity = time.time()
        return await page.evaluate("""() => {
            const results = [];
            let idx = 0;
            const walk = (el) => {
                const tag = el.tagName?.toLowerCase();
                if (!tag) return;
                const interactive = (
                    tag === 'a' || tag === 'button' || tag === 'input' ||
                    tag === 'select' || tag === 'textarea' ||
                    el.getAttribute('role') === 'button' ||
                    el.getAttribute('role') === 'link' ||
                    el.getAttribute('role') === 'tab' ||
                    el.getAttribute('role') === 'menuitem' ||
                    el.getAttribute('contenteditable') === 'true' ||
                    el.onclick !== null ||
                    el.hasAttribute('tabindex')
                );
                if (interactive && el.offsetParent !== null) {
                    const rect = el.getBoundingClientRect();
                    if (rect.width > 0 && rect.height > 0) {
                        const entry = {
                            idx: idx++,
                            tag: tag,
                            type: el.type || null,
                            role: el.getAttribute('role') || null,
                            text: (el.innerText || el.value || el.placeholder || el.title || el.alt || '').slice(0, 100).trim(),
                            name: el.name || null,
                            id: el.id || null,
                            href: el.href || null,
                            selector: _selector(el),
                        };
                        if (tag === 'input') entry.inputType = el.type;
                        if (tag === 'select') {
                            entry.options = Array.from(el.options).slice(0, 20).map(o => o.text.trim());
                        }
                        if (tag === 'form' || el.closest('form')) {
                            const form = tag === 'form' ? el : el.closest('form');
                            entry.formAction = form?.getAttribute('action') || null;
                            entry.formMethod = form?.getAttribute('method') || null;
                        }
                        results.push(entry);
                    }
                }
                for (const child of el.children) walk(child);
            };
            const _selector = (el) => {
                if (el.id) return '#' + el.id;
                const tag = el.tagName.toLowerCase();
                const cls = el.className?.split?.(' ')?.filter(c => c && c.length < 30)?.slice(0, 2)?.join('.') || '';
                const base = cls ? tag + '.' + cls : tag;
                const text = (el.innerText || '').slice(0, 30).trim();
                if (text) return base + ':has-text("' + text.replace(/"/g, '\\\\"') + '")';
                return base;
            };
            walk(document.body);
            return results;
        }""")

    # --- navigation ---

    async def history(self, *, tab_index=None, target_id=None, timeout=10.0):
        """Read navigation history without switching tabs. Choose an index or a stable target ID."""
        if tab_index is not None and target_id is not None:
            raise ValueError("choose tab_index or target_id, not both")
        if target_id is not None and (not isinstance(target_id, str) or not target_id.strip()):
            raise ValueError("target_id must be a nonempty string from history(); use tab_index for numbers")
        self._require_active()
        pages = [p for p in self._pages if not p.is_closed()]
        if tab_index is not None and (type(tab_index) is not int or not 0 <= tab_index < len(pages)):
            raise ValueError("tab_index must be a current zero-based index from pages()")
        context, stream = self._context, self.events
        if context is None:
            raise NotReady("session is closed; launch it before reading history")

        def check(page, expected=target_id):
            self._require_active()
            if (page.is_closed() or context is not self._context or self.events is not stream or stream.terminal
                    or page not in self._pages or (expected is not None and self._target_ids.get(page) != expected)):
                raise NotReady("target closed or session changed; refresh pages")
            if self._held_elsewhere(page):
                raise NotReady("target is held by another agent; refresh pages")
            if not self._owned and not self._is_agent_page(page):
                raise NotReady("history is unavailable on a personal tab; open an agent tab")

        async def read():
            if target_id is not None:
                with self._until_disconnect() as lost:
                    page = await self._find_target(pages, target_id, lost)
                if page is None:
                    raise ValueError("unknown or closed target_id; refresh pages and read history again")
            else:
                page = pages[tab_index] if tab_index is not None else self._require_page()
            check(page)
            identity = self._target_ids.get(page)
            cdp = await context.new_cdp_session(page)
            try:
                check(page, identity)
                if not identity:
                    identity = (await cdp.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
                    check(page)
                    if not identity or self._target_ids.get(page, identity) != identity:
                        raise NotReady("target changed during identification; refresh pages")
                    self._target_ids[page] = identity
                data = await cdp.send("Page.getNavigationHistory")
            finally:
                with contextlib.suppress(*_driver.ERRORS, asyncio.TimeoutError):
                    await asyncio.wait_for(cdp.detach(), 1)
            check(page, identity)
            return {"target_id": identity, "current_index": data["currentIndex"],
                    "entries": [{k: entry[k] for k in ("id", "url", "title")} for entry in data["entries"]]}

        try:
            return await asyncio.wait_for(read(), timeout)
        except asyncio.TimeoutError:
            raise TimeoutError("history deadline exceeded; refresh pages and retry") from None
        except _driver.ERRORS:
            raise NotReady("cannot read target history; refresh pages and retry") from None

    async def _through_history(self, page, move, wait_until="load"):
        """Goes one page back or forward. Chrome may show that page as it was left instead of loading it, and then no
        load event ever comes, so this asks the document how far it is."""
        await self._navigate(functools.partial(getattr(page, move), wait_until="commit"))
        enough = {"commit": 0, "domcontentloaded": 1}.get(wait_until, 2)
        if enough:
            handle = await page.wait_for_function(
                "enough => ['loading', 'interactive', 'complete'].indexOf(document.readyState) >= enough",
                arg=enough, timeout=self.nav_timeout, polling=50)
            await self._release_wait_result(handle)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def go_back(self, *, wait_until="load"):
        page = self._require_page()
        before = await self._effect_start("back", page)
        await self._through_history(page, "go_back", wait_until)
        limit = _QUIET_MAX if wait_until == "networkidle" else _DOM_QUIET_MAX
        return await self._effect_result(
            before, timeout=limit, timeout_note=wait_until == "networkidle")

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def go_forward(self, *, wait_until="load"):
        page = self._require_page()
        before = await self._effect_start("forward", page)
        await self._through_history(page, "go_forward", wait_until)
        limit = _QUIET_MAX if wait_until == "networkidle" else _DOM_QUIET_MAX
        return await self._effect_result(
            before, timeout=limit, timeout_note=wait_until == "networkidle")

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def reload(self, *, wait_until="load"):
        page = self._require_page()
        before = await self._effect_start("reload", page)
        await self._navigate(functools.partial(page.reload, wait_until=_loaded(wait_until)))
        limit = _QUIET_MAX if wait_until == "networkidle" else _DOM_QUIET_MAX
        return await self._effect_result(
            before, timeout=limit, timeout_note=wait_until == "networkidle")

    # --- interaction ---

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def hover(self, selector):
        page = self._require_page()
        before = await self._effect_start("hover", page, selector)
        await page.hover(self._at(selector))
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def dblclick(self, selector, *, wait_after="networkidle", timeout=5000):
        page = self._require_page()
        before = await self._effect_start("dblclick", page, selector)
        await self._carried_out(page.dblclick(self._at(selector)))
        return await self._effect_result(before, wait_after=wait_after, timeout=timeout)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def right_click(self, selector):
        page = self._require_page()
        before = await self._effect_start("right_click", page, selector)
        await self._carried_out(page.click(self._at(selector), button="right"))
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def scroll(self, *, direction="down", amount=500, selector=None):
        page = self._require_page()
        before = await self._effect_start("scroll", page, selector or direction)
        if selector:
            loc = page.locator(self._at(selector))
            await loc.scroll_into_view_if_needed()
        else:
            delta_x, delta_y = 0, 0
            if direction == "down":
                delta_y = amount
            elif direction == "up":
                delta_y = -amount
            elif direction == "right":
                delta_x = amount
            elif direction == "left":
                delta_x = -amount
            if self.humanize and delta_y:
                await _human.scroll(page, delta_y)
            else:
                await page.mouse.wheel(delta_x, delta_y)
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    async def focus(self, selector):
        page = self._require_page()
        await page.focus(self._at(selector))

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def check(self, selector):
        page = self._require_page()
        self._guard_action_host(page)
        before = await self._effect_start("check", page, selector)
        ref = self._at(selector)
        try:
            await page.check(ref, timeout=3000)
        except Exception as exc:
            if _is_disconnect(exc):
                raise
        else:
            return await self._effect_result(before)
        # a Radix-style checkbox hides the real input and toggles a visible button; click it, but only
        # when it is not already checked (a click would toggle it back off)
        if not await self._control_checked(page, ref):
            await self._click_proxy(page, ref)
        return await self._effect_result(before)

    async def _control_checked(self, page, ref):
        # An unreadable state is not evidence that a toggle needs a click.
        return bool(await self._on(
            page, ref, "e => !!e.checked || e.getAttribute('aria-checked') === 'true'"))

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def uncheck(self, selector):
        page = self._require_page()
        before = await self._effect_start("uncheck", page, selector)
        await self._carried_out(page.uncheck(self._at(selector)))
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def set_checked(self, selector, checked):
        page = self._require_page()
        before = await self._effect_start("check" if checked else "uncheck", page, selector)
        await self._carried_out(page.set_checked(self._at(selector), checked))
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def set_input_files(self, selector, files):
        page = self._require_page()
        self._guard_action_host(page)
        target = self._upload_target(page)
        before = await self._effect_start("set_input_files", page, selector)
        self._check_upload(page, target)
        await page.set_input_files(self._at(selector, page), files)
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def drag_and_drop(self, source, target):
        page = self._require_page()
        before = await self._effect_start("drag", page, f"{source} -> {target}")
        await self._drag_to(page, source, target)
        return await self._effect_result(before)

    async def _drag_to(self, page, source, target):
        # several moves on the way: a board that starts a drag after some distance never sees a single jump
        await page.hover(self._at(source))
        await page.mouse.down()
        try:
            await page.locator(self._at(target)).first.scroll_into_view_if_needed(timeout=5000)
            box = await page.locator(self._at(target)).first.bounding_box(timeout=5000)
            if not box:
                raise RuntimeError(f"'{target}' is not visible, so nothing was dropped")
            x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            await page.mouse.move(x, y, steps=8)
            await page.mouse.move(x, y)
        finally:
            await page.mouse.up()

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def tap(self, selector):
        page = self._require_page()
        before = await self._effect_start("tap", page, selector)
        await self._carried_out(page.tap(self._at(selector)))
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    async def dispatch_event(self, selector, event_type, event_init=None):
        page = self._require_page()
        await page.dispatch_event(self._at(selector), event_type, event_init)

    # --- content extraction ---

    @_retry_on_disconnect
    async def content(self):
        page = self._require_page()
        await self._remember_masked(page)
        return self.redact(await page.content())

    @_retry_on_disconnect
    async def inner_text(self, selector):
        page = self._require_page()
        await self._remember_masked(page)
        return self.redact(await page.inner_text(self._at(selector)))

    @_retry_on_disconnect
    async def inner_html(self, selector):
        page = self._require_page()
        await self._remember_masked(page)
        return self.redact(await page.inner_html(self._at(selector)))

    @_retry_on_disconnect
    async def text_content(self, selector):
        page = self._require_page()
        await self._remember_masked(page)
        return self.redact(await page.text_content(self._at(selector)))

    @_retry_on_disconnect
    async def get_attribute(self, selector, name):
        page = self._require_page()
        await self._remember_masked(page)
        return self.redact(await page.get_attribute(self._at(selector), name))

    @_retry_on_disconnect
    async def input_value(self, selector):
        page = self._require_page()
        return await page.input_value(self._at(selector))

    # --- element state ---

    @_retry_on_disconnect
    async def is_visible(self, selector):
        page = self._require_page()
        return await page.is_visible(self._at(selector))

    @_retry_on_disconnect
    async def is_checked(self, selector):
        page = self._require_page()
        return await page.is_checked(self._at(selector))

    @_retry_on_disconnect
    async def is_enabled(self, selector):
        page = self._require_page()
        return await page.is_enabled(self._at(selector))

    @_retry_on_disconnect
    async def is_hidden(self, selector):
        page = self._require_page()
        return await page.is_hidden(self._at(selector))

    @_retry_on_disconnect
    async def is_editable(self, selector):
        page = self._require_page()
        return await page.is_editable(self._at(selector))

    # --- frame support ---

    async def frames(self):
        page = self._require_page()
        result = []
        for f in page.frames:
            result.append({
                "name": f.name,
                "url": f.url,
                "is_detached": f.is_detached(),
            })
        return result

    async def set_tag(self, key, value):
        """Set a metadata tag on the session and persist it, so later ``hutch call`` processes read it
        (the pool restores tags from session.json). The program tag (``set_tag program h1:example``) routes
        a session's captcha solves to that program, which the gated solver adapter requires."""
        self.tags[str(key)] = value
        self._save_meta()
        return {"tags": dict(self.tags)}

    @_retry_on_disconnect(retry=False)
    async def frame_evaluate(self, expression, *, name=None, url=None):
        page = self._require_page()
        frame = _find_frame(page, name, url)
        if not frame:
            raise RuntimeError("frame not found")
        return await frame.evaluate(expression, **_driver.main_world(frame))

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def frame_click(self, selector, *, name=None, url=None, nth=0):
        page = self._require_page()
        self._guard_action_host(page)
        if not (name or url):
            raise RuntimeError("specify frame name or url")
        frame = _find_frame(page, name, url)
        if not frame:
            raise RuntimeError("frame not found")
        before = await self._effect_start("frame_click", page, selector)
        # nth picks among several matches in the frame; frame.click is strict and would raise on >1
        await frame.locator(self._at(selector)).nth(nth).click()
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def frame_fill(self, selector, value, *, name=None, url=None):
        page = self._require_page()
        self._guard_action_host(page)
        if not (name or url):
            raise RuntimeError("specify frame name or url")
        frame = _find_frame(page, name, url)
        if not frame:
            raise RuntimeError("frame not found")
        before = await self._effect_start("frame_fill", page, selector)
        ref = self._at(selector)
        val = self._secret(value, frame)
        await self._fillable_gate(frame, ref, selector)
        with _allow_input_fallback():
            await asyncio.wait_for(frame.fill(ref, val, timeout=4000), 8)
        # same robustness as fill(): a controlled input in the frame can drop or async-clear the set
        await self._ensure_filled(frame, ref, val, page.keyboard)
        return await self._effect_result(before)

    @_retry_on_disconnect
    async def frame_rect(self, selector, *, name=None, url=None, nth=0):
        """The element's rectangle ``{x, y, width, height}`` in page-viewport coordinates, resolved across
        frame boundaries including a cross-origin OOPIF, so a point inside it can be clicked with
        ``mouse_click``: a tile centre (x + width/2, y + height/2), or a chosen point (x + dx, y + dy) in a
        single-image challenge. With ``name``/``url`` the element is looked up in that child frame (``url`` is
        a substring match), else on the active page. ``nth`` picks among several matches (default the first).
        ``None`` when the element has no box (not rendered)."""
        page = self._require_page()
        frame = _find_frame(page, name, url) if (name or url) else page
        if not frame:
            raise RuntimeError("frame not found")
        return await frame.locator(self._at(selector)).nth(nth).bounding_box()

    @_retry_on_disconnect
    async def is_native(self):
        """Verify this browser is bare host Chrome with no fingerprint spoofing, read from the current page:
        a real ``navigator.webdriver`` false, a userAgent / platform / userAgentData that agree on the host
        OS, and a userAgent Chrome version that matches userAgentData's brand (a ``--user-agent`` override
        would not), plus the live GPU renderer, timezone and languages for the record. Returns the reading
        with ``native`` and ``reasons``. A standalone gate; ``hutch selftest`` also runs the detector suite,
        which is what judges GPU/timezone coherence."""
        from . import selftest
        page = self._require_page()
        self._last_activity = time.time()
        reading = await selftest.probe_native(page)
        return {**reading, **selftest.native_verdict(reading)}

    @_retry_on_disconnect
    async def frame_content(self, *, name=None, url=None):
        page = self._require_page()
        if not (name or url):
            raise RuntimeError("specify frame name or url")
        frame = _find_frame(page, name, url)
        if not frame:
            raise RuntimeError("frame not found")
        return await frame.content()

    # --- locator helpers ---

    @staticmethod
    def _by(page, *, text=None, role=None, name=None, label=None, placeholder=None, exact=False):
        """Build a human-readable locator and return (locator, term). ``term`` is the text being matched,
        used in an ambiguity message; ``None`` when there is no text to be exact about (a bare role)."""
        if role:
            return (page.get_by_role(role, name=name, exact=exact) if name else page.get_by_role(role)), name
        if label:
            return page.get_by_label(label, exact=exact), label
        if placeholder:
            return page.get_by_placeholder(placeholder, exact=exact), placeholder
        if text:
            return page.get_by_text(text, exact=exact), text
        return None, None

    async def _resolve_one(self, page, *, nth=None, exact=False, **by):
        """Resolve a text/role/label locator to ONE element. With ``nth`` the caller picks that index. Else
        a lone match is returned; a substring that matches several is first narrowed to a single EXACT
        match, and if that is still not unique the call is refused -- never click an arbitrary first, which
        once followed 'Devam Et' into 'Google ile devam et' (an SSO button) and navigated off-scope."""
        loc, term = self._by(page, exact=exact, **by)
        if loc is None:
            return None
        if nth is not None:
            return loc.nth(nth)
        count = await loc.count()
        if count <= 1 or exact or term is None:
            return loc.first
        exact_loc, _ = self._by(page, exact=True, **by)
        if await exact_loc.count() == 1:
            return exact_loc.first
        raise RuntimeError(f"'{term}' matched {count} elements; use exact=true or nth=")

    @_retry_on_disconnect
    async def query(self, selector, *, text=None, role=None, label=None, placeholder=None,
                    alt_text=None, title=None, test_id=None, exact=False):
        page = self._require_page()
        if role:
            loc = page.get_by_role(role, name=text, exact=exact) if text else page.get_by_role(role)
        elif label:
            loc = page.get_by_label(label, exact=exact)
        elif placeholder:
            loc = page.get_by_placeholder(placeholder, exact=exact)
        elif alt_text:
            loc = page.get_by_alt_text(alt_text, exact=exact)
        elif title:
            loc = page.get_by_title(title, exact=exact)
        elif test_id:
            loc = page.get_by_test_id(test_id)
        elif text:
            loc = page.get_by_text(text, exact=exact)
        elif selector:
            loc = page.locator(self._at(selector))
        else:
            raise RuntimeError("specify at least one locator parameter")
        count = await loc.count()
        results = []
        for i in range(min(count, 50)):
            el = loc.nth(i)
            results.append({
                "index": i,
                "visible": await el.is_visible(),
                "text": (await el.text_content() or "")[:200],
                "tag": await el.evaluate("el => el.tagName.toLowerCase()"),
            })
        return results

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def locator_click(self, *, text=None, role=None, name=None,
                            label=None, nth=None, exact=False):
        page = self._require_page()
        self._guard_action_host(page)
        target = await self._resolve_one(page, text=text, role=role, name=name, label=label,
                                         nth=nth, exact=exact)
        if target is None:
            raise RuntimeError("specify text, role, or label")
        before = await self._effect_start("click", page, text or name or label or role)
        self._follow_new_tab_until = time.time() + 2.0  # follow a tab this click opens (e.g. a verify link)
        await target.click()
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def locator_fill(self, value, *, label=None, placeholder=None,
                           role=None, name=None, nth=None, exact=False):
        page = self._require_page()
        self._guard_action_host(page)
        target = await self._resolve_one(page, label=label, placeholder=placeholder,
                                         role=role, name=name, nth=nth, exact=exact)
        if target is None:
            raise RuntimeError("specify label, placeholder, or role")
        before = await self._effect_start("fill", page, label or placeholder or name or role)
        await target.fill(self._secret(value, page))
        return await self._effect_result(before)

    # --- advanced waits ---

    @_retry_on_disconnect(retry=False)
    async def wait_for_function(self, expression, *, timeout=30000):
        page = self._require_page()
        return await self._wait_for_condition(page, lambda _: page.wait_for_function(expression, timeout=timeout))

    async def wait_for_load_state(self, state="load", *, timeout=30000):
        """Wait on the selected tab for the given load state. Timeout in milliseconds."""
        page = self._require_page()
        return await self._wait_for_condition(page, lambda lost: _document_wait.wait(page, lost, state, timeout))

    async def wait_for_response(self, url_glob, *, timeout=30000, body=0):
        """Wait on this tab for the first matching response. The timeout in milliseconds
        includes the optional redacted body prefix (True for 8192 bytes). If only the
        headers arrive, return them with body_error. A timeout of zero disables the timer."""
        page = self._require_page()
        limit = 8192 if body is True else max(0, int(body or 0))
        with self._until_disconnect() as lost:
            out = await _network_wait.wait(page, lost, "response", url_glob, timeout, limit)
        if "body" in out:
            out["body"] = self.redact(out["body"])
        return out

    async def wait_for_request(self, url_glob, *, timeout=30000):
        """Wait on this tab for a matching request. Timeout in milliseconds, zero disables the timer."""
        page = self._require_page()
        with self._until_disconnect() as lost:
            return await _network_wait.wait(page, lost, "request", url_glob, timeout)

    async def capture_failure(self, *, limit=4096):
        """A compact, redacted diagnostic for a failed signup step -- enough to tell a captcha from a score
        gate, a validation error, a rate limit or a vendor block, and cheap in a worker's context (capped
        ~``limit`` bytes). Returns the current url/title, any visible toast text, the most recent app submit
        (status + masked req/resp bodies, with no cookie/auth/token headers), and challenge-vendor signals.
        Never carries a credential: sensitive headers are dropped, password/otp/code/token fields are masked
        whether or not they are stored secrets, and every string goes through redact()."""
        page = self._active_page()
        if page is None:
            return {}
        out = {}
        try:
            out["url"] = page.url
            out["title"] = self.redact((await page.title())[:120])
        except Exception:
            pass
        try:
            out["toasts"] = [self.redact(t) for t in (await page.evaluate(_TOAST_JS))[:5]]
        except Exception:
            out["toasts"] = []
        entries = list(self.context.network.all()) if self.context else []
        submit = next((e for e in reversed(entries)
                       if e.resource_type in ("xhr", "fetch") and e.method in ("POST", "PUT", "PATCH")), None)
        if submit is None:
            submit = next((e for e in reversed(entries)
                           if e.resource_type in ("xhr", "fetch") and (e.status or 0) >= 400), None)
        if submit is not None:
            out["submit"] = {
                "url": submit.url,
                "method": submit.method,
                "status": submit.status,
                "req_headers": _bundle_safe_headers(submit.request_headers),
                "resp_headers": _bundle_safe_headers(submit.response_headers),
                "req_body": self.redact(_bundle_mask_fields((submit.request_body or "")[:1024])),
                "resp_body": self.redact(_bundle_mask_fields((submit.response_body or "")[:1024])),
            }
        vendor = {}
        for e in entries[-40:]:
            for k, v in (e.response_headers or {}).items():
                label = _BUNDLE_VENDORS.get(str(k).lower())
                if label and label not in vendor:
                    vendor[label] = (str(v)[:40] or "present")
        if vendor:
            out["vendor"] = vendor
        return self._clamp_bundle(out, limit)

    @staticmethod
    def _clamp_bundle(out, limit):
        """Keep the bundle under ``limit`` bytes: trim the response then request body, then drop headers,
        then shorten the toast list -- the heaviest, least-essential parts go first."""
        if len(json.dumps(out, default=str)) <= limit:
            return out
        sub = out.get("submit") or {}
        for key in ("resp_body", "req_body"):
            if sub.get(key):
                sub[key] = sub[key][:256]
                if len(json.dumps(out, default=str)) <= limit:
                    return out
        sub.pop("req_headers", None)
        sub.pop("resp_headers", None)
        if len(json.dumps(out, default=str)) > limit:
            out["toasts"] = out.get("toasts", [])[:2]
        return out

    # --- popup / new tab handling ---

    async def expect_popup(self, action_selector, *, click_action=True):
        """Observe the next popup from this tab, optionally clicking once to open it."""
        page = self._require_page()
        stream = self.events
        lost = "the popup or its opener was lost. Check the open tabs before acting again."
        if stream.terminal or page.is_closed():
            raise NotReady(lost)
        if click_action:
            self._guard_action_host(page)
        opened = asyncio.get_running_loop().create_future()
        pending = self._popup_waiters.setdefault(page, set())
        pending.add(opened)
        deadline = self._clock() + self.nav_timeout / 1000
        try:
            if click_action:
                with self._with_its_loads():
                    await page.click(self._at(action_selector, page), timeout=self.nav_timeout)
            popup = await _steps.within(self._clock, opened, deadline)
            if popup is None or stream is not self.events or stream.terminal or popup.is_closed():
                raise NotReady(lost)
            url = popup.url
            title = await _steps.within(self._clock, popup.title(), deadline)
            index = self._tab(popup)
            if stream is not self.events or stream.terminal or index is None:
                raise NotReady(lost)
            if popup.url != url:
                raise NotReady("the popup navigated while reading its title. Check the open tabs before acting again.")
            return {"url": url, "title": title, "page_index": index}
        except _driver.TIMEOUTS + (asyncio.TimeoutError,):
            raise TimeoutError("popup wait timed out. Check the open tabs before clicking again.") from None
        except _driver.TARGET_CLOSED:
            raise NotReady(lost) from None
        finally:
            opened.cancel()
            pending.discard(opened)
            if not pending and self._popup_waiters.get(page) is pending:
                self._popup_waiters.pop(page)

    async def _activate_tab(self, index, *, target_id=..., stream_id=...):
        self._require_active()
        self._require_connected()
        if self._switching:
            raise NotReady("another tab switch is in progress. Check the open tabs when it finishes.")
        target = self._indexed_tab(index, target_id=target_id, stream_id=stream_id)
        tid = self._target_ids.get(target)
        if not tid:
            raise NotReady("the tab has no confirmed target id. Refresh pages().")
        holder = self._holder(tid)
        if holder and holder != "me":
            raise NotReady(f"tab {index} is held by agent {holder['session']} (pid {holder['pid']})")
        context, stream, focus = self._context, self.events, self._focus
        url, generation = target.url, self._dom_generation.get(target)
        prior = self._leased.get(tid) is target
        if not self._lease(target, selecting=True):
            raise NotReady("cannot confirm tab ownership. Refresh pages().")

        def check():
            self._require_active()
            if (self._context is not context or self.events is not stream or stream.terminal or self._closing
                    or self._focus is not focus or target.is_closed() or target not in self._pages
                    or self._target_ids.get(target) != tid or self._leased.get(tid) is not target
                    or target.url != url or self._dom_generation.get(target) is not generation
                    or self._holder(tid) != "me"):
                raise NotReady("the tab or connection changed during activation. Refresh pages().")

        async def activate():
            check()
            await target.bring_to_front()

        self._switching = True
        try:
            with self._until_disconnect() as lost:
                pending = asyncio.create_task(activate())
                try:
                    done, _ = await asyncio.wait({pending, lost}, timeout=self.nav_timeout / 1000,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if lost.done() or not done:
                        raise NotReady("tab activation was interrupted or timed out. Refresh pages().")
                    pending.result()
                except _driver.ERRORS:
                    raise NotReady("could not confirm tab activation. Refresh pages().") from None
                finally:
                    await cancel_and_drain(pending)
                check()
        except BaseException:
            selected_elsewhere = self._focus is target and focus is not target
            if not prior and not selected_elsewhere and self._leased.get(tid) is target:
                self._release(tid)
            raise
        finally:
            self._switching = False
        self._take(target)
        self._pages.remove(target)
        self._pages.append(target)
        self._focus = target
        return target

    async def switch_page(self, index, *, target_id=..., stream_id=...):
        """Select a tab and return its view. Use all three fields of tab_target to guard a listed index."""
        target = await self._activate_tab(index, target_id=target_id, stream_id=stream_id)
        context, stream, tid = self._context, self.events, self._target_ids[target]
        result = await self.page_state()
        self._require_active()
        if (self._context is not context or self.events is not stream or stream.terminal or self._closing
                or self._focus is not target or target.is_closed() or self._target_ids.get(target) != tid
                or self._leased.get(tid) is not target):
            raise NotReady("the tab or connection changed while reading the selected tab. Refresh pages().")
        return result

    async def pages(self, *, identify=False):
        """List tabs. With identify=True pass a row's tab_target to switch_page, close_page or release_tab."""
        if type(identify) is not bool:
            raise UsageError("identify must be a boolean")
        if not self._context:
            return []
        context, stream = self._context, self.events
        tabs = [p for p in self._pages if not p.is_closed()]
        documents = [(p.url, self._dom_generation.get(p), self._target_ids.get(p)) for p in tabs]
        changed = "the open tabs changed while reading titles. Refresh pages before using an index."
        try:
            titles = [await p.title() for p in tabs]
        except _driver.TARGET_CLOSED:
            raise NotReady(changed) from None
        if (context is not self._context or stream is not self.events or stream.terminal
                or tabs != [p for p in self._pages if not p.is_closed()]):
            raise NotReady(changed)
        result = []
        for index, p in enumerate(tabs):
            url, generation, known = documents[index]
            tid = self._target_ids.get(p)
            if (p.url != url or self._dom_generation.get(p) is not generation
                    or (known is not None and tid != known)):
                raise NotReady(changed)
            holder = self._holder(tid) if tid else None
            row = {
                "index": index,
                "url": url,
                "title": titles[index],
                "held": "me" if holder == "me" else (f"agent {holder['session']} (pid {holder['pid']})"
                                                     if holder else None),
            }
            if identify:
                available = holder in (None, "me") and (self._owned or self._is_agent_page(p))
                row["tab_target"] = {"index": index, "stream_id": stream.stream_id,
                                     "target_id": tid if available else None}
            result.append(row)
        return result

    async def close_page(self, index=None, *, target_id=..., stream_id=...):
        """Close an agent tab. Use all three fields of tab_target to guard a listed index."""
        context, stream = self._context, self.events
        remaining = await self._close_tab(index, target_id=target_id, stream_id=stream_id)
        if remaining is None:
            return None
        result = await self.page_state()
        if (self._shown_page() is remaining and context is self._context and stream is self.events
                and not stream.terminal and not self._closing):
            return result
        return None

    async def _close_tab(self, index, *, target_id=..., stream_id=...):
        """Return the remaining agent tab without reading a view the action layer will discard."""
        self._require_active()
        self._require_connected()
        if index is None and target_id is ... and stream_id is ...:
            target = self._focus
            if target is None and (self._owned or self.headless):
                target = self._active_page()
            if target is None or target.is_closed():
                return None
        else:
            target = self._indexed_tab(index, target_id=target_id, stream_id=stream_id)
        tid = self._reserve_close(target)
        context, stream = self._context, self.events
        expected_focus = None if self._focus is target else self._focus
        await target.close()
        if self._leased.get(tid) is target:
            self._release(tid)
        if context is not self._context or stream is not self.events or stream.terminal or self._closing:
            return None
        if self._focus is target:
            self._focus = None
        with contextlib.suppress(ValueError):
            self._pages.remove(target)
        if self._focus is not expected_focus:
            return None
        remaining = self._shown_page()
        if (remaining is None or (not self._owned and not self._is_agent_page(remaining))
                or not self._target_ids.get(remaining) or not self._lease(remaining)):
            return None
        return remaining

    # --- download handling ---

    async def observations(self, *, after=0, stream_id=None, types=None, timeout=0.0) -> ObservationBatch:
        """Read ordered metadata, cursor, missed count and terminal state for this connection."""
        return await self.events.read(after=after, stream_id=stream_id, types=types, timeout=timeout)

    async def download_events(self, *, after=0, timeout=0.0) -> list[DownloadEvent]:
        """Read retained download observations after a session cursor, optionally waiting in seconds."""
        if type(after) is not int or after < 0:
            raise ValueError("after must be a nonnegative session event sequence number")
        if type(timeout) not in (int, float) or not 0 <= timeout < float("inf"):
            raise ValueError("timeout must be a finite nonnegative number of seconds")
        events = await self.events.wait(after, {"download"}, timeout)
        return [DownloadEvent(seq=e["seq"], time=e["time"], download_id=e["download_id"],
                              source=e["source"], state=e["state"], tab=e.get("tab"),
                              filename=e.get("filename"), url=e.get("url"), received_bytes=e.get("bytes"),
                              path=e.get("path")) for e in events]

    async def expect_download(self, action_selector, *, save_path=None, timeout=60.0):
        if save_path and _browser.is_wsl():
            _browser.wsl_path(save_path)
        page = self._require_page()
        seq = self.events.last
        await page.click(self._at(action_selector))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            found = await self.events.wait(seq, {"download"}, max(0.0, deadline - loop.time()))
            if not found:
                raise TimeoutError(f"no download finished within {timeout:g}s")
            seq = found[-1]["seq"]
            done = [e for e in found if e["state"] != "started"]
            if done:
                break
        event = done[0]
        if event["state"] != "completed":
            raise RuntimeError(f"download {event['state']}: {event.get('filename')}")
        result = {"suggested_filename": event.get("filename"), "url": event.get("url"),
                  "path": event.get("path")}
        if save_path and event.get("path"):
            shutil.copyfile(event["path"], save_path)
            result["saved_to"] = save_path
        return result

    # --- dialog handling ---

    def handle_dialog(self, action="dismiss", prompt_text=None):
        """Answer every agent-tab dialog this way; action 'auto' restores the default
        (accept alerts and beforeunload, dismiss confirm and prompt)."""
        self._dialog_policy = None if action == "auto" else (action == "accept", prompt_text)

    # --- page manipulation ---

    @_takes_its_loads
    async def set_content(self, html, *, wait_until="load"):
        page = self._require_page()
        before = await self._effect_start("set_content", page)
        await page.set_content(html, wait_until=wait_until)
        return await self._effect_result(before)


    async def bring_to_front(self):
        page = self._require_page()
        await page.bring_to_front()

    async def add_script(self, *, url=None, content=None):
        page = self._require_page()
        kwargs = {}
        if url:
            kwargs["url"] = url
        if content:
            kwargs["content"] = content
        await page.add_script_tag(**kwargs)

    async def add_style(self, *, url=None, content=None):
        page = self._require_page()
        kwargs = {}
        if url:
            kwargs["url"] = url
        if content:
            kwargs["content"] = content
        await page.add_style_tag(**kwargs)


    # --- context-level ---


    # --- tracing ---

    async def start_tracing(self, *, screenshots=True, snapshots=True,
                            sources=False):
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")
        await self._context.tracing.start(
            screenshots=screenshots, snapshots=snapshots, sources=sources)

    async def stop_tracing(self, *, path=None):
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")
        trace_path = path or os.path.join(self.profile_dir, "trace.zip")
        await self._context.tracing.stop(path=trace_path)
        return trace_path

    # --- pdf ---

    async def pdf(self, *, path=None, format=None, landscape=False,
                  print_background=True):
        page = self._require_page()
        kwargs = {"print_background": print_background}
        if path:
            kwargs["path"] = path
        if format:
            kwargs["format"] = format
        if landscape:
            kwargs["landscape"] = landscape
        return await page.pdf(**kwargs)

    # --- response mocking ---

    async def mock_response(self, pattern, *, status=200, headers=None,
                            body="", content_type="text/plain"):
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")
        mock_headers = {"content-type": content_type}
        if headers:
            mock_headers.update(headers)

        async def handler(route):
            await route.fulfill(
                status=status,
                headers=mock_headers,
                body=body,
            )

        await self.intercept(pattern, handler)

    async def route_from_har(self, har_path, *, url=None, update=False,
                             not_found="abort"):
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")
        kwargs = {"not_found": not_found}
        if url:
            kwargs["url"] = url
        if update:
            kwargs["update"] = update
        await self._context.route_from_har(har_path, **kwargs)

    # --- request body modification ---

    async def modify_request(self, pattern, *, headers=None, post_data=None,
                             method=None):
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")

        async def handler(route):
            kwargs = {}
            if headers:
                kwargs["headers"] = {**route.request.headers, **headers}
            if post_data is not None:
                kwargs["post_data"] = post_data
            if method:
                kwargs["method"] = method
            await route.continue_(**kwargs)

        await self.intercept(pattern, handler)

    # --- mouse / keyboard ---

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def mouse_click(self, x, y, *, button="left", click_count=1, delay=0):
        page = self._require_page()
        self._guard_action_host(page)
        before = await self._effect_start("click", page, f"{x},{y}")
        x, y = float(x), float(y)
        if self.humanize:
            await _human.move(page, x, y)
            await page.mouse.click(x, y, button=button, click_count=click_count,
                                   delay=delay or random.uniform(55, 130))
        else:
            await page.mouse.click(x, y, button=button, click_count=click_count,
                                   delay=delay)
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def mouse_dblclick(self, x, y, *, button="left", delay=0):
        page = self._require_page()
        self._guard_action_host(page)
        before = await self._effect_start("dblclick", page, f"{x},{y}")
        x, y = float(x), float(y)
        await page.mouse.dblclick(x, y, button=button, delay=delay)
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    async def mouse_move(self, x, y, *, steps=1):
        page = self._require_page()
        x, y = float(x), float(y)
        if self.humanize:
            await _human.move(page, x, y)
        else:
            await page.mouse.move(x, y, steps=steps)

    @_retry_on_disconnect(retry=False)
    async def mouse_down(self, *, button="left"):
        page = self._require_page()
        self._guard_action_host(page)
        await page.mouse.down(button=button)

    @_retry_on_disconnect(retry=False)
    async def mouse_up(self, *, button="left"):
        page = self._require_page()
        self._guard_action_host(page)
        await page.mouse.up(button=button)

    @_retry_on_disconnect(retry=False)
    async def mouse_wheel(self, delta_x, delta_y):
        page = self._require_page()
        await page.mouse.wheel(delta_x, delta_y)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def drag(self, x1, y1, x2, y2, *, steps=25, button="left"):
        """Press at (x1,y1), move to (x2,y2) along an eased path, release -- the whole gesture in one call,
        for a slider / jigsaw captcha. Split across ``hutch call`` processes a drag loses the mouse position
        between calls and fires pointerdown at 0,0; one call keeps it. Coordinates are page-viewport pixels
        (e.g. from ``frame_rect``). ``steps`` sets the interpolation granularity of the non-humanized path."""
        page = self._require_page()
        self._guard_action_host(page)
        before = await self._effect_start("drag", page, f"{x1},{y1} -> {x2},{y2}")
        x1, y1, x2, y2 = float(x1), float(y1), float(x2), float(y2)
        if self.humanize:
            await _human.move(page, x1, y1)
            await page.mouse.down(button=button)
            await _human.move(page, x2, y2)
            await page.mouse.up(button=button)
        else:
            await page.mouse.move(x1, y1)
            await page.mouse.down(button=button)
            steps = max(1, int(steps))
            for i in range(1, steps + 1):
                t = i / steps
                e = t * t * (3 - 2 * t)  # smoothstep: the slow-fast-slow velocity a slider check expects
                await page.mouse.move(x1 + (x2 - x1) * e, y1 + (y2 - y1) * e)
            await page.mouse.up(button=button)
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def keyboard_press(self, key):
        page = self._require_page()
        self._guard_action_host(page)
        before = await self._effect_start("press", page, key)
        await page.keyboard.press(key)
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    @_takes_its_loads
    async def keyboard_type(self, text, *, delay=0):
        page = self._require_page()
        self._guard_action_host(page)
        before = await self._effect_start("type", page)
        await page.keyboard.type(self._secret(text, page), delay=delay)
        return await self._effect_result(before)

    @_retry_on_disconnect(retry=False)
    async def keyboard_down(self, key):
        page = self._require_page()
        await page.keyboard.down(key)

    @_retry_on_disconnect(retry=False)
    async def keyboard_up(self, key):
        page = self._require_page()
        await page.keyboard.up(key)

    @_retry_on_disconnect(retry=False)
    async def keyboard_insert_text(self, text):
        page = self._require_page()
        await page.keyboard.insert_text(self._secret(text, page))

    # --- cdp ---

    async def cdp_send(self, method, params=None):
        # a JSON object handed in as a positional reaches here as a string (the cli keeps positionals
        # string-typed for otp/postcode safety); parse it, and reject a non-object rather than passing a
        # bad type to the driver, which crashes it instead of erroring
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except ValueError:
                raise ValueError(f"cdp_send: params must be a JSON object, could not parse {params!r}") from None
        if params is not None and not isinstance(params, dict):
            raise TypeError(f"cdp_send: params must be a JSON object, got {type(params).__name__}")
        page, context = self._require_page(), self._context

        def check_target():
            if self._closing or context is not self._context or page is not self._require_page():
                raise RuntimeError("CDP target changed before dispatch. Select the intended tab and check its state.")

        # Serialize channel setup only. A pending command (e.g. Page.crash)
        # must not block other commands or prevent the channel from closing.
        async with self._cdp_lock:
            check_target()
            if self._cdp_session is not None and self._cdp_page is not page:
                await self._drop_cdp()
                check_target()
            if self._cdp_session is None:
                channel = await context.new_cdp_session(page)
                try:
                    check_target()
                except Exception:
                    await self._detach_cdp(channel)
                    raise
                self._cdp_session, self._cdp_page = channel, page
            channel = self._cdp_session
        return await channel.send(method, params or {})

    @staticmethod
    async def _detach_cdp(channel):
        # A crashed renderer may never acknowledge detachment. wait_for
        # can lose cancellation on Python 3.10 during a target switch.
        with contextlib.suppress(Exception):
            await _steps.within(time.monotonic, channel.detach(), time.monotonic() + 1.0)

    async def _drop_cdp(self):
        channel = self._cdp_session
        self._cdp_session = self._cdp_page = None
        if channel is not None:
            await self._detach_cdp(channel)

    async def cdp_close(self):
        async with self._cdp_lock:
            if self._cdp_session is not None:
                channel = self._cdp_session
                self._cdp_session = self._cdp_page = None
                await _steps.within(time.monotonic, channel.detach(), time.monotonic() + 1.0)

    async def _webauthn_cdp_session(self):
        """A page CDP session with the WebAuthn domain enabled, created on first use and kept for the session."""
        page = self._require_page()
        if self._webauthn_cdp is None:
            cdp = await self._context.new_cdp_session(page)
            await cdp.send("WebAuthn.enable", {"enableUI": False})
            self._webauthn_cdp = cdp
        return self._webauthn_cdp

    async def add_virtual_authenticator(self, platform=True, resident_key=True, user_verified=True):
        """Attach a virtual WebAuthn authenticator so passkey create and get complete without a device prompt.

        platform makes it an internal authenticator, the kind a passkey binds to; resident_key keeps
        discoverable credentials; user_verified answers the verification gesture automatically. It lasts for
        the session's lifetime. The domain is only enabled when this is called, or when a profile that
        already has passkeys is restored on attach, never on an ordinary session.
        """
        cdp = await self._webauthn_cdp_session()
        options = {
            "protocol": "ctap2",
            "transport": "internal" if platform else "usb",
            "hasResidentKey": bool(resident_key),
            "hasUserVerification": True,
            "isUserVerified": bool(user_verified),
            "automaticPresenceSimulation": True,
        }
        res = await cdp.send("WebAuthn.addVirtualAuthenticator", {"options": options})
        self._authenticator_id = res["authenticatorId"]
        return {"authenticator_id": self._authenticator_id, **options}

    async def export_credentials(self, rp_id=None):
        """Save this session's passkeys to the secrets store, bound to the profile and each rpId, so the
        account can sign in again later. Returns credential metadata only; private keys never leave the store.
        """
        if not self._authenticator_id:
            raise RuntimeError("no virtual authenticator; call add_virtual_authenticator first")
        cdp = await self._webauthn_cdp_session()
        res = await cdp.send("WebAuthn.getCredentials", {"authenticatorId": self._authenticator_id})
        creds = [c for c in res.get("credentials", []) if rp_id is None or c.get("rpId") == rp_id]
        by_rp = {}
        for c in creds:
            by_rp.setdefault(c["rpId"], []).append(c)
        for rp, items in by_rp.items():
            _secrets.save_passkeys(self.name, rp, items)
        return {"saved": len(creds), "rp_ids": sorted(by_rp),
                "credentials": [{"credentialId": c.get("credentialId"), "rpId": c.get("rpId"),
                                 "userHandle": c.get("userHandle"), "signCount": c.get("signCount"),
                                 "resident": c.get("isResidentCredential")} for c in creds]}

    async def import_credentials(self, rp_id=None):
        """Load the profile's stored passkeys back into a virtual authenticator, adding one if needed, so a
        passkey-bound account can log in. Called automatically on attach for a profile that has passkeys.
        """
        stored = _secrets.load_passkeys(self.name, rp_id)
        creds = stored if rp_id is not None else [c for items in stored.values() for c in items]
        if not creds:
            return {"imported": 0, "rp_ids": []}
        if not self._authenticator_id:
            await self.add_virtual_authenticator()
        cdp = await self._webauthn_cdp_session()
        fields = ("credentialId", "isResidentCredential", "rpId", "privateKey", "signCount", "userHandle")
        for c in creds:
            credential = {k: c[k] for k in fields if c.get(k) is not None}
            await cdp.send("WebAuthn.addCredential",
                           {"authenticatorId": self._authenticator_id, "credential": credential})
        return {"imported": len(creds), "rp_ids": sorted({c["rpId"] for c in creds})}

    async def remove_virtual_authenticator(self):
        """Remove the virtual authenticator and turn the WebAuthn domain back off for this session."""
        if self._webauthn_cdp is None:
            return {"removed": False}
        with contextlib.suppress(*_driver.ERRORS):
            if self._authenticator_id:
                await self._webauthn_cdp.send("WebAuthn.removeVirtualAuthenticator",
                                              {"authenticatorId": self._authenticator_id})
            await self._webauthn_cdp.send("WebAuthn.disable")
            await self._webauthn_cdp.detach()
        self._webauthn_cdp = None
        self._authenticator_id = None
        return {"removed": True}

    def pause(self, reason="manual"):
        if self.state == SessionState.PAUSED:
            return
        self._pause(reason)

    def _pause(self, reason):
        self._expire_file_chooser()
        self.state = SessionState.PAUSED
        self.pause_reason = reason
        # Capture this pause even when an on_pause callback resumes and pauses again.
        signal = self._resume_event = asyncio.Event()
        self._load_drop = 0.0
        if not self.headless:
            for page in list(self._agent_pages):
                with contextlib.suppress(KeyError):  # with nobody listening Chrome shows its own window again
                    page.remove_listener("filechooser", self._on_file_chooser)
        for cb in self._pause_callbacks:
            try:
                cb(self.name, reason)
            except Exception:
                pass
        return signal

    def resume(self):
        if self.state != SessionState.PAUSED:
            return
        self.state = SessionState.ACTIVE
        self.pause_reason = None
        self._blocked = None
        self._resume_event.set()
        self._last_activity = time.time()
        if not self.headless:
            for page in [p for p in self._agent_pages if not p.is_closed()]:
                page.on("filechooser", self._on_file_chooser)

    def on_pause(self, callback):
        return self._pause_callbacks.add(callback)

    def handoff_state(self):
        """(state, pause_reason, waiting) as anyone looking at this profile should see them.

        The process running await_human holds the pause; another process (the CLI, the daemon,
        an MCP server) sees it through the request that waiter keeps in the profile.
        """
        waiting = self.handoff_request
        if waiting is None and self.profile_dir:
            from hutch import handoff as _handoff
            waiting = _handoff.live_request(self.profile_dir)
        state, reason = self.state.value, self.pause_reason
        if waiting and state != SessionState.PAUSED.value:
            state, reason = SessionState.PAUSED.value, waiting.get("reason")
        return state, reason, waiting

    async def explore(self, *, origins=None, actions=60, writes="none", role="user", plateau=12, seconds=300):
        """Map the app on the active tab the way a tester would, and say what it does.

        Every control is clicked and every field filled with a unique marker; each write the page makes is
        held in the browser and classified before it may leave. writes="none" (default) refuses them all, so
        the app is mapped without being changed; writes="own" lets creates and updates of your own data
        through and still refuses deletes, sign-outs, password and email changes and anything unrecognised.
        origins is the app's edge (default: the tab's origin), one origin or a list (from the cli:
        origins=https://app.example or origins:='["https://app.example", "https://api.example"]'): links
        leaving it are not followed and writes to other origins are not sent; pages, scripts and images still
        load from anywhere.
        Stops at `actions` actions or `seconds` seconds, whichever comes first. Each action is an "explore"
        event (hutch_events) with the running counts, and the latest report is kept as `last_explore`, so an
        interrupted run still leaves what it found.
        Returns states, actions, coverage, every endpoint seen (with whether it ran), the held writes with
        their class and outcome, the external links, where a marker typed in one place showed up again, and the
        API paths and GraphQL operations the page's scripts name that the app never requested (panel=routes).
        """
        from .explore.core import Budget, CanaryBook, Explorer
        from .explore.local import LocalAdapter
        from .explore.types import Role

        page = self._require_page()
        here = urllib.parse.urlsplit(page.url)
        if here.scheme not in ("http", "https"):
            raise RuntimeError("open the app on the active tab first")
        if isinstance(origins, str):
            origins = json.loads(origins) if origins.lstrip().startswith("[") else [origins]
        book = CanaryBook()
        adapter = LocalAdapter(page, Role(role), book.resolver(),
                               allowed_origins=origins or [f"{here.scheme}://{here.netloc}"],
                               canaries=book.issued(), writes=writes)
        started = time.time()

        def summary(report):
            return {
                "stop": report.stop, "actions": report.actions, "states": report.states,
                "seconds": round(time.time() - started), "coverage": report.coverage, "writes": writes,
                "endpoints": [{"method": e.method, "origin": e.origin, "path": e.url_template, "ran": e.executed,
                               "params": sorted(e.param_names), "body_keys": sorted(e.body_keys),
                               "triggers": sorted(e.triggers)[:5]} for e in report.endpoints],
                "held": [{"class": c.value, "outcome": d.value} for _, c, d in report.held],
                "external": list(adapter.blocked),
                "marker_flows": [{"typed_into": f.source.element_template, "seen_on": f.seen_in}
                                 for f in report.flows],
                "untested": len(report.untested),
            }

        def step(explorer):
            self.last_explore = summary(explorer.report("running"))
            self.events.emit("explore", actions=explorer.actions, states=len(explorer.states),
                             endpoints=len(explorer.endpoints), held=len(explorer.held), url=page.url)

        explorer = Explorer(adapter, book=book, budget=Budget(actions=actions, plateau=plateau, seconds=seconds),
                            on_step=step)
        await adapter.start()
        try:
            self.last_explore = summary(await explorer.run())
        except BaseException:
            self.last_explore = summary(explorer.report("interrupted"))
            raise
        finally:
            await adapter.stop()
        with contextlib.suppress(*_driver.ERRORS):
            named = await _devtools.routes(page, self.context, limit=500)
            self.last_explore["unrequested_routes"] = [r["path"] for r in named["routes"] if not r["requested"]][:40]
            self.last_explore["graphql"] = named["graphql"]
        self.events.emit("explore", stop=self.last_explore["stop"], actions=explorer.actions)
        return self.redact(self.last_explore)

    async def warm(self, *, sites=None, dwell=(5.0, 12.0)):
        """Browse a few everyday sites the way a person would: open, read, scroll.

        A profile that has been used carries the cookies, history and cache an aged browser has, which
        reCAPTCHA and Cloudflare score better than a fresh one. Runs in a tab of its own and closes it.
        The default sites are general ones that run no bug bounty program we test; every visit is also
        recorded as a "warm" event, so warming is never unlogged traffic.
        Returns {"visited": [{url, title} or {url, error}], "seconds"}.
        """
        self._require_active()
        started = time.time()
        page = await self.new_page()
        visited = []
        try:
            for url in sites or WARM_SITES:
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    for _ in range(random.randint(2, 5)):
                        await page.mouse.wheel(0, random.randint(250, 900))
                        await asyncio.sleep(random.uniform(0.8, 2.4))
                    await asyncio.sleep(random.uniform(*dwell))
                    visited.append({"url": url, "title": (await page.title())[:80]})
                except PlaywrightError as exc:
                    visited.append({"url": url, "error": type(exc).__name__})
                self.events.emit("warm", **visited[-1])
        finally:
            with contextlib.suppress(*PlaywrightError):
                await page.close()
        return {"visited": visited, "seconds": round(time.time() - started)}

    async def _await_quiet(self, max_load, budget=20.0):
        """Wait, up to ``budget`` seconds, for the per-core load to fall to ``max_load`` before a challenge,
        since a saturated box makes a behavioural check (Turnstile) more likely to fail. Opt-in: no-op
        unless ``max_load`` is set, and never blocks longer than the budget."""
        if not max_load:
            return
        deadline = time.monotonic() + budget
        while True:
            st = load_state()
            ratio = st.get("ratio")
            if ratio is None or ratio <= max_load:
                return
            if time.monotonic() >= deadline:
                self.events.emit("challenge", status="load-wait-timeout", load=st, target=max_load)
                return
            self.events.emit("challenge", status="load-wait", load=st, target=max_load)
            await asyncio.sleep(2.0)

    async def clear_challenge(self, *, timeout=60.0, forbids_bypass=None, solver=None, max_load=None):
        """Click the "verify you are human" checkbox on the active tab the way a person would.

        For accounts a site's rules let you create. Handles a Cloudflare Turnstile checkbox
        (managed, or the full-page check) and a reCAPTCHA v2 box; waits for the widget to settle and
        returns {"status": "clear" | "passed" | "grid-required" | "hitl" | "timeout" | "load-failed" |
        "unsupported", "kind", "seconds", "clicks"}. ``clear`` means the page loaded and showed no challenge;
        ``unsupported`` that another vendor's challenge is on screen (hCaptcha, DataDome, HUMAN
        press-and-hold, GeeTest, AWS WAF, ...; Arkose too without a solver), named in ``kind`` and left
        untouched for a person. With a solver, an Arkose FunCaptcha is solved like a grid (status "solved").
        When the session is tagged with a program, each solve task carries it so the adapter can scope it. Both carry
        ``vendors``, every challenge vendor the page shows signs of, when there are any;
        ``load-failed`` means it never loaded (an error page, or still loading when the time ran out),
        so nothing could be judged. An image grid is not attempted: the status is "grid-required" and the page is left
        as it is, unless a ``solver`` is given (or ``HUTCH_SOLVER`` names a command): then a grid, or a widget
        that never settles, goes to the solver and its token is put in the page, status "solved". With the
        ``forbids_bypass`` tag on the session (or ``forbids_bypass=True``) nothing is clicked and the status is
        "hitl", for a site that does not allow bypassing its checks. ``max_load`` (per-core 1-min load, e.g.
        1.5) waits up to 20s for the box to quiet down first, since a saturated box fails behavioural checks
        more often; off by default.
        """
        self._require_active()
        page = self._active_page()
        if not page:
            raise RuntimeError(f"session '{self.name}' has no open page")
        self._last_activity = time.time()
        if forbids_bypass is None:
            forbids_bypass = str(self.tags.get("forbids_bypass", "")).lower() in ("1", "true", "yes")
        if not forbids_bypass:
            await self._await_quiet(max_load)
        surf = _challenge.surface(page)
        active_solver = solver or _command_solver()
        program = str(self.tags.get("program", "")).strip()
        if active_solver and program:
            active_solver = _with_program(active_solver, program)
        try:
            result = await _challenge.clear(
                surf, timeout=timeout, forbids_bypass=forbids_bypass, solver=active_solver,
                on_event=lambda _kind, **data: self.events.emit("challenge", **data))
        finally:
            await surf.close()
        self.challenge = {**result, "at": round(time.time())}
        return result


    async def await_human(self, reason="challenge", *, until=None, timeout=600, poll=2.0,
                          screenshot=True, artifacts=None, stay_paused=False):
        """Hand the browser to a person and wait until they are done.

        The session pauses, so agent actions raise until it carries on. Hutch saves a screenshot,
        notes the request in the profile (``hutch ps`` shows it), and emits a ``handoff`` event.
        on_pause callbacks fire, so a caller can send its own alert from there.

        It returns when one of these happens:
        - someone calls ``resume()`` here, over the daemon, or with ``hutch resume NAME`` from
          any shell;
        - ``until`` holds;
        - ``timeout`` seconds pass.

        With ``stay_paused`` a timeout or cancellation during the wait leaves an unreleased pause
        in place. Otherwise it is resumed. The deadline covers the wait including asynchronous
        conditions. Allow extra time for setup, cooperative cancellation and reporting. ``outcome``
        says which of resumed, cleared, timeout or closed it was. The result also says what the person did:
        ``input`` counts their presses, keys and scrolls (counts only, read in an isolated world; None under
        the playwright driver or when every counted page navigated away), ``url_changed``, ``challenge``
        before and after, ``person_acted`` when any of those moved, and ``skipped`` for a resume with nothing
        done. Values of six or more characters the person typed into fields are masked from later reads
        (``typed_masked`` counts them).
        ``until`` is a callable(session) returning a
        bool (or an awaitable of one), or "challenge" (no challenge page and no unanswered
        widget left on the tab), or {"gone": selector}, {"visible": selector} or
        {"url": substring}.

        Nothing here answers a challenge. A person does that in the window, or in
        ``hutch show NAME`` when the browser is headless.
        Only one handoff can own this Session, including setup and final reporting.
        """
        if self._handoff_active:
            raise NotReady("a handoff is already active. Wait for its result before starting another.")
        if self._batch_active and self._approval_task is not asyncio.current_task():
            raise NotReady("a batch is active. Wait for it to finish before starting a handoff.")
        self._handoff_active = True
        try:
            return await self._await_human(reason, until, timeout, poll, screenshot, artifacts, stay_paused)
        finally:
            self._handoff_active = False

    async def _await_human(self, reason, until, timeout, poll, screenshot, artifacts, stay_paused):
        from hutch import handoff as _handoff
        check, needed = _handoff.condition(until)
        for name, value in (("timeout", timeout), ("poll", poll)):
            if type(value) not in (int, float) or not 0 <= value < float("inf"):
                raise ValueError(f"{name} must be a finite, nonnegative number of seconds")
        stream = self.events
        if not self.is_alive:
            raise RuntimeError(f"session '{self.name}' not launched")
        page = self._active_page()
        shot = None
        if screenshot:
            try:
                png = await self.screenshot()
                if png:
                    if artifacts is None:
                        from hutch.artifacts import ArtifactStore
                        artifacts = ArtifactStore()
                    shot = artifacts.save_screenshot(self.name, png, label="handoff").path
            except Exception as exc:
                _log.warning("session '%s': handoff screenshot failed: %s", self.name, exc)
        before = await self._handoff_marks(page)
        if stream is not self.events or stream.terminal or not self.is_alive:
            raise NotReady("the browser closed during handoff setup. Check the session before trying again.")
        started = time.time()
        self.handoff_request = {
            "session": self.name,
            "reason": reason,
            "url": page.url if page else None,
            "screenshot": shot,
            "started": round(started, 3),
            "timeout": timeout,
            "headless": self.headless,
            "how": (f"hutch show {self.name}" if self.headless else "the browser window")
                   + f", then hutch resume {self.name} (or let it notice)",
            "pid": os.getpid(),
        }
        if self.profile_dir:
            _handoff.clear_request(self.profile_dir)
            _handoff.write_request(self.profile_dir, self.handoff_request)
        self.events.emit("handoff", **{k: v for k, v in self.handoff_request.items()
                                       if k != "session"})
        if self.state == SessionState.PAUSED:
            self.pause_reason = reason  # already paused by a health alert: callbacks have fired
            signal = self._resume_event
        else:
            signal = self._pause(reason)

        began = time.monotonic()
        outcome = "cancelled"
        try:
            try:
                outcome = await _handoff.wait_for_review(
                    self, stream, signal, check, needed, started, timeout, poll)
            finally:
                if self.profile_dir:
                    _handoff.clear_request(self.profile_dir)
                self.handoff_request = None
                if self.events is stream and signal is self._resume_event:
                    if self.is_alive and not stream.terminal:
                        if not (stay_paused and outcome in ("timeout", "cancelled")):
                            self.resume()
                    elif self.state == SessionState.PAUSED:
                        self.state = SessionState.HIBERNATED
                        self.pause_reason = None
                        signal.set()
            waited = round(time.monotonic() - began, 2)
            current = self.events is stream and signal is self._resume_event and not stream.terminal
            page = self._active_page() if current and self.is_alive else None
            url = page.url if page else None
            report = await self._handoff_report(page, before, outcome)
        except asyncio.CancelledError:
            stream.emit("handoff_end", outcome="cancelled", state="cancelled", reason=reason,
                        waited_s=round(time.monotonic() - began, 2), url=None, person_acted=None)
            raise
        stream.emit("handoff_end", outcome=outcome, state=outcome, reason=reason, waited_s=waited, url=url,
                    person_acted=report["person_acted"])
        return {"outcome": outcome, "reason": reason, "waited_s": waited, "screenshot": shot,
                "url": url, **report}

    async def _frames_eval(self, page, js):
        out = []
        for frame in (page.frames[:20] if page else []):
            with contextlib.suppress(*_driver.ERRORS, asyncio.TimeoutError):
                out.append(await asyncio.wait_for(frame.evaluate(js), _FRAME_EVAL_TIMEOUT))
        return out

    async def _handoff_marks(self, page):
        """What a handoff report is measured against: the URL, the challenge, the field values already there, and
        input counters armed in an isolated world (patchright only, so the page never sees them)."""
        from hutch import handoff as _handoff
        if page is None:
            return None
        counting = _driver.name_of(page) == "patchright"
        if counting:
            await self._frames_eval(page, _HANDOFF_ARM_JS)
        challenge = None
        with contextlib.suppress(Exception):
            challenge = await _handoff.challenge_state(page)
        return {"url": page.url, "counting": counting, "challenge": challenge,
                "fields": {v for found in await self._frames_eval(page, _FIELD_VALUES_JS) for v in found or []}}

    async def _handoff_report(self, page, before, outcome):
        from hutch import handoff as _handoff
        if page is None or before is None:
            return {"person_acted": None, "skipped": False, "input": None, "url_changed": None,
                    "challenge": None, "typed_masked": 0}
        counts = None
        if before["counting"]:
            found = [c for c in await self._frames_eval(page, _HANDOFF_READ_JS) if c]
            counts = {k: sum(c.get(k, 0) for c in found) for k in ("pointer", "keys", "scroll")} if found else None
        typed = {v for found in await self._frames_eval(page, _FIELD_VALUES_JS) for v in found or []} - before["fields"]
        self._masked.update(typed)
        after = None
        with contextlib.suppress(Exception):
            after = await _handoff.challenge_state(page)
        kind = lambda state: state["kind"] if state and state["present"] else None
        moved = page.url != before["url"]
        cleared = kind(before["challenge"]) is not None and after is not None and kind(after) is None
        acted = bool(moved or typed or cleared or (counts and any(counts.values())))
        return {"person_acted": acted, "skipped": outcome == "resumed" and not acted, "input": counts,
                "url_changed": moved, "challenge": {"before": kind(before["challenge"]), "after": kind(after)},
                "typed_masked": len(typed)}

    def _require_active(self):
        if self.state == SessionState.PAUSED and self._blocked:
            raise ChallengeBlocked(
                f"session '{self.name}' is paused: a {self._blocked['kind']} challenge Hutch did not clear "
                f"({self._blocked['cause']}). A person solves it in the browser, then the session is resumed "
                "(resume(), await_human, or hutch_handoff)")
        if self.state == SessionState.PAUSED:
            raise NotReady(
                f"session '{self.name}' is paused ({self.pause_reason}) "
                "— finish the manual review and call resume()")
        if self.state == SessionState.HIBERNATED:
            raise NotReady(f"session '{self.name}' is hibernated — relaunch first")
        if self._unheld:
            raise NotReady(f"session '{self.name}' lost the connection that asks before a page loads, so it does "
                               "nothing until that is back")

    async def intercept(self, pattern, handler):
        """Route matching requests of every tab, including popups from their first request."""
        if not self._context:
            raise NotReady(f"session '{self.name}' not launched")
        await self._context.route(pattern, handler)
        self._intercept_rules.append((pattern, handler))
        await self._raise_net_guard()

    async def _install_routes(self):
        """Routes live on the browser context, so a fresh context (launch, relaunch, reattach) needs
        them again: intercept rules first, the private-network guard last so it runs first."""
        for pattern, handler in self._intercept_rules:
            await self._context.route(pattern, handler)
        if self.block_private:
            await self.block_private_networks()
        if self._allow:
            await self._install_doc_guard()

    async def _start_net_proxy(self, running):
        """Start the private-network proxy. A browser that is already open must be using it."""
        from .netproxy import PrivateNetworkProxy
        port = 0
        if running:
            server = running.get("proxy") or ""
            host, _, tail = server.rpartition("://")[2].partition(":")
            if host != "127.0.0.1" or not tail.isdigit():
                raise NotReady(f"session '{self.name}' is open without its private-network proxy; "
                                   "stop it first")
            port = int(tail)
        if self._net_proxy and (not port or self._net_proxy.port == port):
            return self._net_proxy
        await self._stop_net_proxy()
        self._net_proxy = await PrivateNetworkProxy().start(port)
        self._net_proxy.deny = self._deny
        return self._net_proxy

    async def _stop_net_proxy(self):
        if self._net_proxy:
            proxy, self._net_proxy = self._net_proxy, None
            await proxy.stop()

    async def _raise_net_guard(self):
        # playwright runs the newest matching route first; keep the guard newest
        if self._net_guard is not None and self._net_guard_on is self._context:
            await self._context.unroute("**/*", self._net_guard.route)
            await self._context.route("**/*", self._net_guard.route)

    async def block_private_networks(self, resolver=None):
        """Refuse every request and WebSocket to loopback, private, link-local and other internal
        addresses, for sessions that open URLs from untrusted sources. Covers every tab, including
        ones opened later. Idempotent."""
        from .netguard import PrivateNetworkGuard
        self.block_private = True
        if not self._context:
            return {"block_private": True, "active": False}
        if self._net_guard is None:
            self._net_guard = PrivateNetworkGuard(resolver)
            self._net_guard.deny = self._deny
        if self._net_guard_on is not self._context:  # first time, or the browser was relaunched
            patchright = self.driver == "patchright"
            if patchright and not self._net_proxy:
                # patchright cannot route WebSockets, so only the proxy can hold the line for them
                raise NotReady(f"session '{self.name}': the private-network block on patchright needs "
                                   "hutch's own proxy, which a session with an upstream proxy or an "
                                   "attached browser cannot use")
            await self._context.route("**/*", self._net_guard.route)
            if not patchright:
                await self._context.route_web_socket("**", self._net_guard.websocket)
            self._net_guard_on = self._context
        blocked = self._net_guard.blocked + (self._net_proxy.blocked if self._net_proxy else [])
        return {"block_private": True, "active": True, "proxy": self._net_proxy is not None,
                "blocked": blocked[-10:]}

    async def set_allow(self, hosts=""):
        """Restrict TOP-LEVEL document navigations to an explicit host allowlist -- a browser-level scope
        gate. An off-allowlist top-level load (including a redirect hop, which arrives as its own navigation
        request) is blocked at the browser; subresources and iframes are untouched, so a reCAPTCHA or SSO
        iframe still loads. ``hosts`` is a comma/space list of exact hosts and ``*.domain`` wildcards
        (subdomains only, not the apex); empty clears the guard. The list is EXPLICIT -- Hutch does not
        resolve a program to its hosts; the caller (the scope gate) owns it. Persisted in the session meta,
        so it survives across ``hutch call`` processes."""
        items = [h.rstrip(".") for h in re.split(r"[,\s]+", (hosts or "").lower()) if h]
        self._allow = items
        self.tags["allow"] = items
        self._save_meta()
        if self._context and items:
            await self._install_doc_guard()
        return {"allow": items, "active": bool(items and self._context)}

    def scope_blocks(self):
        """The recent top-level navigations the allowlist refused, each ``{from, to, host, at}`` -- the
        scope gate's refusal log, persisted on disk so a later ``hutch call`` process reads what was blocked
        (the block happens in one process, the worker reads it in another)."""
        try:
            with open(self._blocks_file()) as f:
                return json.load(f)
        except Exception:
            return list(self._scope_blocks)

    def _blocks_file(self):
        return os.path.join(self.profile_dir, "hutch_scope_blocks.json")

    def _record_block(self, src, to, host):
        """Record a guard refusal (request route, redirect, or popup/new-tab) with the full target URL,
        in memory and on disk, and emit the event."""
        entry = {"from": src or "", "to": to, "host": host, "at": time.time()}
        self._scope_blocks = (self._scope_blocks + [entry])[-100:]
        self.events.emit("navigation_blocked", **{"from": entry["from"], "to": to, "host": host})
        with contextlib.suppress(Exception):
            log = []
            with contextlib.suppress(Exception):
                with open(self._blocks_file()) as f:
                    log = json.load(f)
            log = (log + [entry])[-100:]
            tmp = self._blocks_file() + ".tmp"
            with open(tmp, "w") as f:
                json.dump(log, f)
            os.replace(tmp, self._blocks_file())

    def _guard_action_host(self, page):
        """With set_allow active, refuse an action on a page whose host is off the allowlist -- so a secret,
        OTP, keystroke, click or coordinate meant for the target can never land on a restored off-scope tab
        (e.g. the warm google account). Frame and coordinate actions check the main page host too."""
        if not self._allow or page is None:
            return
        host = (urllib.parse.urlparse(page.url).hostname or "").lower()
        if host and not _host_in_allowlist(host, self._allow):
            raise RuntimeError(f"refusing to act on '{host}': off the set_allow allowlist")

    async def _install_doc_guard(self):
        if self._doc_guard_on is not self._context:
            await self._context.route("**/*", self._doc_guard_route)
            self._doc_guard_on = self._context
        for page in list(self._pages):
            if not page.is_closed():
                await self._guard_redirects(page)

    async def _guard_redirects(self, page):
        if not self._allow or page in self._redirect_guarded:
            return
        self._redirect_guarded.add(page)
        await self._watch_doc_redirects(page)

    async def _watch_doc_redirects(self, page):
        """A CDP Fetch guard (Response stage) that neutralises a SERVER redirect whose Location leaves the
        allowlist. The route guard catches a direct or scripted off-list navigation at the request, but the
        browser follows a 3xx without re-firing the route; this sees the 3xx on the main frame and replaces
        it with an empty 204, so the off-scope redirect target is never requested."""
        try:
            cdp = await page.context.new_cdp_session(page)
            main_frame = (await cdp.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
        except Exception:
            self._redirect_guarded.discard(page)
            return

        async def on_paused(event):
            rid = event.get("requestId")
            try:
                headers = {h["name"].lower(): h["value"] for h in event.get("responseHeaders") or []}
                status = event.get("responseStatusCode") or 0
                loc = headers.get("location", "")
                if self._allow and event.get("frameId") == main_frame and 300 <= status < 400 and loc:
                    target = urllib.parse.urljoin(event["request"]["url"], loc)
                    host = (urllib.parse.urlparse(target).hostname or "").lower()
                    if not _host_in_allowlist(host, self._allow):
                        self._record_block(event["request"]["url"], target, host)
                        with contextlib.suppress(*_driver.ERRORS):
                            await cdp.send("Fetch.fulfillRequest", {
                                "requestId": rid, "responseCode": 204,
                                "responseHeaders": [{"name": "content-length", "value": "0"}], "body": ""})
                        return
            except Exception:
                pass
            with contextlib.suppress(*_driver.ERRORS):
                await cdp.send("Fetch.continueRequest", {"requestId": rid})

        cdp.on("Fetch.requestPaused", lambda e: asyncio.ensure_future(on_paused(e)))
        with contextlib.suppress(*_driver.ERRORS):
            await cdp.send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Response"}]})

    async def _doc_guard_route(self, route):
        from urllib.parse import urlparse
        req = route.request
        if not self._allow or req.resource_type != "document":
            await route.fallback()
            return
        try:
            frame = req.frame
            if frame is not None and frame.parent_frame is not None:  # an iframe document, not top-level
                await route.fallback()
                return
            src = frame.url if frame else ""
        except Exception:
            src = ""
        host = (urlparse(req.url).hostname or "").lower()
        if _host_in_allowlist(host, self._allow):
            await route.fallback()
            return
        self._record_block(src, req.url, host)
        await route.abort("blockedbyclient")

    def deny_hosts(self, check):
        """Never contact hosts for which ``check(host)`` is true, from any tab, worker or socket.

        For callers with hosts that are off limits, such as a crawler that must never touch
        certain sites. Checked by the request guard and, for sessions with the private-network block, by
        the proxy where connections are made, so service-worker requests and WebSockets are
        covered as well. Runtime only: the check is code, so it is not saved with the profile.
        Pass None to clear it.
        """
        self._deny = check
        if self._net_guard is not None:
            self._net_guard.deny = check
        if self._net_proxy is not None:
            self._net_proxy.deny = check
        return {"deny": check is not None, "guard": self._net_guard is not None,
                "proxy": self._net_proxy is not None}

    async def set_extra_headers(self, headers):
        if not self._context:
            raise RuntimeError(f"session '{self.name}' not launched")
        await self._context.set_extra_http_headers(headers)


    async def clear_intercepts(self):
        if self._context:
            for pattern, handler in self._intercept_rules:
                try:
                    await self._context.unroute(pattern, handler)
                except Exception as exc:
                    if not _is_disconnect(exc):
                        raise
        self._intercept_rules.clear()

    async def save_state(self):
        if not self._context:
            return
        path = os.path.join(self.profile_dir, "storage_state.json")
        await self._context.storage_state(path=path)

    async def _shutdown_browser(self):
        """Graceful Browser.close so chromium writes its session for --restore-last-session."""
        try:
            cdp = await self._browser.new_browser_cdp_session()
            await cdp.send("Browser.close")
        except Exception:
            pass
        if self._child_exit is not None:
            # A zombie can already look absent to a PID probe. Wait for our
            # exact child without polling or allocating a second wait thread.
            exited = asyncio.wrap_future(self._child_exit)
            await asyncio.wait({exited}, timeout=15.0)
            if not exited.done():
                _log.warning("private browser exit unconfirmed after 15 seconds")
                return
            if exited.result():
                return
        await _browser.wait_closed(self.profile_dir, self._pid, linger=15.0 if self._relay else 3.0)

    async def _teardown(self, *, keep_browser=False, clear_capture=True):
        self._closing = True
        self._release_all()
        try:
            self._stop_watchdog()
            await drain(*self._chooser_cleanups, *self._popup_reports)
            await self._stop_response_hook()
            await self._drop_cdp()
            if self._browser:
                if not keep_browser:
                    await self._shutdown_browser()
                try:
                    await self._browser.close()
                except Exception:
                    pass
            elif self._context and not keep_browser:
                try:
                    await self._context.close()
                except Exception:
                    pass
            self._context = None
            self._browser = None
            self._child_exit = None
            self._forget_pages()
            self._downloads = {}
            self._websockets = deque(maxlen=_WS_CONN_CAP)
            self._browser_cdp = None
            for view in list(self._views):
                await view.stop()
            hold, self._load_hold, self._unheld = self._load_hold, None, False
            if hold:
                await hold.stop()
                await hold.put_back(self.profile_dir)
            relay, self._relay = self._relay, None
            if relay:
                await relay.stop()
            self._launched_at = None
            if clear_capture and self.context:
                self.context.clear()
            if self.state != SessionState.PAUSED:
                self.state = SessionState.HIBERNATED
            if not keep_browser:
                await self._stop_net_proxy()
        finally:
            self._closing = False

    async def _finish(self, keep_browser):
        if self._close_task is None or self._close_task.done():
            if not self._context:
                await drain(*self._chooser_cleanups, *self._popup_reports)
                await self._stop_response_hook()
                return
            self._close_task = asyncio.create_task(self._teardown(keep_browser=keep_browser))
        await asyncio.shield(self._close_task)

    def _end_stream(self, reason):
        self._expire_file_chooser()
        self.events.finish(reason)
        for lost in self._disconnect_waiters:
            if not lost.done():
                lost.set_result(None)
        self._disconnect_waiters.clear()
        if self.context:
            self.context._disconnect()
        for opener in list(self._popup_waiters):
            self._notify_popup(opener, None)
        if self._handoff_active:
            self._resume_event.set()

    async def close(self):
        """Close an owned browser or detach. Concurrent callers share the first shutdown."""
        self._end_stream("closed")
        await self._finish(keep_browser=not self._owned)

    async def detach(self):
        """Disconnect while leaving the browser running. The first shutdown request wins."""
        self._end_stream("detached")
        await self._finish(keep_browser=True)

    @property
    def is_alive(self):
        return self._context is not None

    @property
    def running(self):
        """A browser holds this profile, connected to this process or not."""
        if self.is_alive:
            return True
        return False if self.endpoint else bool(_browser.status(self.profile_dir))

    @property
    def page_count(self):
        return len([p for p in self._pages if not p.is_closed()]) if self._context else 0

    @property
    def uptime(self):
        if self._launched_at:
            return time.time() - self._launched_at
        return 0

    def status(self):
        state, reason, waiting = self.handoff_state()
        return {
            "name": self.name,
            "alive": self.is_alive,
            "pages": self.page_count,
            "uptime_s": round(self.uptime),
            "proxy": self.proxy.server if self.proxy else "direct",
            "headless": self.headless,
            "profile_dir": self.profile_dir,
            "tags": self.tags,
            "state": state,
            "pause_reason": reason,
            "waiting": waiting,
            "launcher": self.launcher,
            "browser": self.browser,
            "driver": self.driver,
            "block_private": self.block_private,
            "private": self.private,
            "humanize": self.humanize,
            "nav_timeout": self.nav_timeout,
            "effects": self.effects,
            "challenge": self.challenge["status"] if self.challenge else None,
            "owned": self._owned if self.is_alive else None,
            "running": self.running,
            "pid": self._pid,
            "load": load_state(),
        }

    def __repr__(self):
        state = "alive" if self.is_alive else "closed"
        proxy = self.proxy.server if self.proxy else "direct"
        return f"<Session '{self.name}' {state} proxy={proxy}>"


def _refuse_masked(*values):
    if "[masked]" in json.dumps(values, default=str):
        raise ValueError("refusing to send '[masked]': that is a redaction marker, not the value. Read the "
                         "token in the page (evaluate a script that uses it there) or store it as a secret and "
                         "send its {{name}} placeholder")
