"""The `hutch` command. Results go to stdout and errors to stderr; see ui.py for how it looks.

Every name a command had in an earlier version still works, it is only no longer listed.
"""

import argparse
import asyncio
import contextlib
import dataclasses
import inspect
import json
import os
import re
import shutil
import sys
import textwrap
import time

from . import __version__, browser, ui
from .driver import DRIVERS
from .ui import Fail

_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
_CAIDO_DEFAULT_PORT = 8080
ISSUES = "https://github.com/AbuCTF/Hutch/issues"


# ------------------------------------------------------------------ profiles

def _validate_name(name):
    if not name or not _NAME_RE.match(name):
        raise Fail(f"'{name}' can't be a profile name", "use letters, digits, '-', '_' and '.', starting with a letter or digit")
    return name


def _parse_tag(value):
    if "=" not in value:
        raise Fail(f"'{value}' is not a tag", "write it as key=value")
    k, _, v = value.partition("=")
    return k, v


def _resolve_proxy(args):
    from .session import ProxyConfig
    if getattr(args, "caido", None) is not None:
        port = args.caido
        if getattr(args, "proxy", None) and not args.proxy.endswith(f":{port}"):
            raise Fail("--caido and --proxy can't be used together")
        args.proxy = f"http://127.0.0.1:{port}"
        args.ignore_https_errors = True
    return ProxyConfig(server=args.proxy, bypass=getattr(args, "bypass", None)) if getattr(args, "proxy", None) else None


def _base_dir(args):
    from .pool import default_base_dir
    return args.base_dir or default_base_dir()


def _profile_names(args):
    base = _base_dir(args)
    if not os.path.isdir(base):
        return []
    return sorted(n for n in os.listdir(base) if os.path.isfile(os.path.join(base, n, "hutch_meta.json")))


def _profiles(args):
    """Every profile that can be read. One that can't is named, so it doesn't seem to have vanished."""
    from .session import Session
    out = {}
    for name in _profile_names(args):
        path = os.path.join(_base_dir(args), name)
        try:
            out[name] = Session.from_profile_dir(path)
        except Exception as e:
            ui.note(f"{ui.mark('warn', sys.stderr)} profile {name} can't be read: {path}/hutch_meta.json: {e}")
    return out


_STICKY = {"block_private": "block-private", "driver": "driver", "nav_timeout": "nav-timeout", "humanize": "humanize",
           "observe_responses": "observe-responses", "effects": "effects", "auto_clear": "auto-clear"}


def _load(args, name, *, create=False):
    """Load a profile, creating it (without starting a browser) when allowed. Options that stay with a profile
    are saved to one that exists."""
    from .session import Session
    _validate_name(name)
    if name in _profile_names(args):
        s = Session.from_profile_dir(os.path.join(_base_dir(args), name))
        changed = []
        if getattr(args, "browser", None) and args.browser != s.browser:
            if not getattr(args, "force", False):
                raise Fail(f"{name} belongs to {s.browser}, and another browser can damage it",
                           f"copy it first with hutch copy {name} NEW, or add --force")
            s.browser = args.browser
            changed.append("browser")
        if getattr(args, "proxy", None) or getattr(args, "caido", None) is not None:
            s.proxy = _resolve_proxy(args)
            s.ignore_https_errors = s.ignore_https_errors or args.ignore_https_errors
            changed.append("proxy")
        for field, option in _STICKY.items():
            value = getattr(args, field, None)
            if value is not None and value != getattr(s, field):
                setattr(s, field, value)
                changed.append(option)
        if changed:
            s._save_meta()
            ui.say(f"Changed for {name}: {', '.join(changed)}.")
        elif create == "only":
            ui.say(f"{name} already exists.")
        return s
    if not create:
        near = ui.nearest(name, _profile_names(args))
        raise Fail(f"no profile named '{name}'", f"did you mean {near}? hutch list shows them all" if near
                   else "hutch list shows your profiles")
    tags = dict(_parse_tag(t) for t in getattr(args, "tag", None) or [])
    s = Session(
        name, os.path.join(_base_dir(args), name),
        proxy=_resolve_proxy(args) if hasattr(args, "proxy") else None,
        headless=args.headless if getattr(args, "headless", None) is not None
        else not getattr(args, "headed", False),
        ignore_https_errors=getattr(args, "ignore_https_errors", False),
        tags=tags,
        browser=getattr(args, "browser", None),
        block_private=bool(getattr(args, "block_private", False)),
        driver=getattr(args, "driver", None) or "patchright",
        humanize=bool(getattr(args, "humanize", False)),
        nav_timeout=getattr(args, "nav_timeout", None),
        observe_responses=getattr(args, "observe_responses", None),
        effects=getattr(args, "effects", None) or "standard",
        auto_clear=bool(getattr(args, "auto_clear", False)),
    )
    ui.say(f"Created profile {name}.")
    return s


def _not_login(s, st):
    if st and not st["ws"]:
        raise Fail(f"{s.name} is open for signing in", "close that window first")


# ------------------------------------------------------------------ browsers

def _launch(s, *, headless=None, url=None, debug=True):
    if headless is not None and headless != s.headless:
        s.headless = headless
        s._save_meta()
    if not s.headless and not browser.platform_summary()["display"]:
        if not debug:
            raise Fail("this computer has no screen to sign in on",
                       "sign in on another one and move the profile: hutch export, then hutch import")
        ui.note(f"{ui.mark('warn', sys.stderr)} No screen here, so {s.name} runs without a window.")
        s.headless = True
    try:
        return browser.spawn(s.profile_dir, debug=debug and not s.private, url=url, **s.spawn_options())
    except browser.BrowserError as e:
        raise _browser_fail(e, s) from None


def _browser_fail(e, s=None):
    text = str(e)
    if "not found" in text and s is not None and s.browser == browser.DEFAULT_BROWSER:
        return Fail("Google Chrome is not installed", "hutch setup installs it, or add --browser chromium")
    if "playwright install chromium" in text:
        return Fail("the bundled Chromium is not installed",
                    f"run: {os.path.join(os.path.dirname(sys.executable), 'playwright')} install chromium")
    if "remote debugging off" in text:
        name, _, page = text.partition(" has remote debugging off, enable it at ")
        return Fail(f"{name} doesn't let other programs in yet", f"turn that on at {page} and try again")
    return Fail(text, "hutch doctor finds the cause" if "exited with code" in text else None)


def _mode(st):
    if st.get("headless") is None:
        return "?"
    return "headless" if st["headless"] else "headed"


async def cmd_open(args):
    s = _load(args, args.name, create=True)
    st = browser.status(s.profile_dir)
    if st:
        _not_login(s, st)
        if args.url:
            await browser.cdp_call(st["ws"], "Target.createTarget", {"url": args.url})
            ui.say(f"Opened {args.url} in {s.name}.")
        else:
            ui.say(f"{s.name} is already open{', without a window' if st.get('headless') else ''}.")
        return
    st = _launch(s, headless=bool(args.headless), url=args.url)
    ui.say(f"{s.name} is open{', without a window' if st.get('headless') else ''}.  "
           + ui.paint(f"process {st['pid']}, port {st['port']}", "dim"))
    if getattr(args, "wait", False):
        await browser.wait_exit(s.profile_dir, st["pid"], timeout=float("inf"))


async def cmd_login(args):
    s = _load(args, args.name, create=True)
    if browser.status(s.profile_dir):
        raise Fail(f"{s.name} is open", f"close it first: hutch close {s.name}")
    st = _launch(s, headless=False, url=args.url, debug=False)
    ui.say(f"Sign in in the window that opened, then close it. {s.name} remembers the sign-in.")
    process = st.get("process")
    if process:
        try:
            process.wait()
        except KeyboardInterrupt:
            process.terminate()
            process.wait()
    ui.say(f"Saved {s.name}.")


async def cmd_close(args):
    if not args.all and not args.name:
        raise Fail("which profile?", "give its name, or --all")
    names = _profile_names(args) if args.all else [args.name]
    closed = []
    for name in names:
        s = _load(args, name)
        if await browser.stop(s.profile_dir):
            closed.append(name)
    if closed:
        ui.say(f"Closed {ui.listing(closed)}.")
    else:
        ui.say("No browser is open." if args.all else f"{args.name} is not open.")


async def _switch_mode(args, headless):
    s = _load(args, args.name)
    st = browser.status(s.profile_dir)
    _not_login(s, st)
    if not headless and not browser.platform_summary()["display"]:
        raise Fail("this computer has no screen to show a window on")
    if st and st.get("headless") == headless:
        ui.say(f"{s.name} already {'runs without a window' if headless else 'has a window'}.")
        return
    if st:
        await browser.stop(s.profile_dir)
    _launch(s, headless=headless)
    ui.say(f"{s.name} now {'runs without a window' if headless else 'has a window'}.")


async def cmd_show(args):
    await _switch_mode(args, False)


async def cmd_hide(args):
    await _switch_mode(args, True)


def _last_used(profile_dir):
    times = []
    for name in ("hutch_browser.json", "Local State"):
        with contextlib.suppress(OSError):
            times.append(os.path.getmtime(os.path.join(profile_dir, name)))
    return max(times, default=None)


def _describe(name, s):
    st = None if s.endpoint else browser.status(s.profile_dir)
    return {
        "name": name,
        "state": "attached" if s.endpoint else "signing in" if st and not st["ws"] else _mode(st) if st else "closed",
        "open": bool(st), "browser": "external" if s.endpoint else s.browser,
        "proxy": s.proxy.server if s.proxy else None, "driver": s.driver,
        "pid": st["pid"] if st else None, "port": st["port"] if st else None,
        "memory_mb": browser.memory_mb(st["pid"]) if st else None,
        "last_used": _last_used(s.profile_dir), "path": s.profile_dir,
    }


async def cmd_list(args):
    rows = [_describe(name, s) for name, s in _profiles(args).items()]
    if args.alive:
        rows = [r for r in rows if r["open"]]
    waiting = _waiting(args)
    if args.json:
        ui.data([{**r, "waiting": waiting.get(r["name"])} for r in rows])
        return
    if not rows:
        ui.say("No browser is open." if args.alive else "No profiles yet. Make one: hutch open work https://example.com")
        return
    now = time.time()
    state = {"headed": "open", "headless": "open, no window"}
    proxied = any(r["proxy"] for r in rows)
    ui.table(("PROFILE", "STATE", "BROWSER", *(["PROXY"] if proxied else []), "MEMORY", "LAST USED"),
             [(r["name"], state.get(r["state"], r["state"]), r["browser"], *([r["proxy"] or "-"] if proxied else []),
               f"{r['memory_mb']} MB" if r["memory_mb"] is not None else "-",
               "now" if r["open"] else ui.ago(now - r["last_used"]) if r["last_used"] else "never") for r in rows],
             shrink=0)
    _say_waiting(waiting)


async def cmd_ps(args):
    rows = [r for r in (_describe(n, s) for n, s in _profiles(args).items()) if r["open"]]
    waiting = _waiting(args)
    if args.json:
        ui.data([{**r, "waiting": waiting.get(r["name"])} for r in rows])
        return
    if not rows:
        ui.say("No browser is open.")
        return
    ui.table(("NAME", "PID", "MODE", "BROWSER", "PORT", "MEMORY"),
             [(r["name"], r["pid"] or "?", r["state"], r["browser"], r["port"] or "-",
               f"{r['memory_mb']} MB" if r["memory_mb"] is not None else "?") for r in rows], shrink=0)
    _say_waiting(waiting)


def _waiting(args):
    from . import handoff
    found = {n: handoff.live_request(os.path.join(_base_dir(args), n)) for n in _profile_names(args)}
    return {n: w for n, w in found.items() if w}


def _say_waiting(waiting):
    for name, w in waiting.items():
        ui.out(f"\n{ui.mark('warn')} {name} is waiting for a person: {w.get('reason')}\n  {w.get('how')}")


async def cmd_status(args):
    s = _load(args, args.name)
    info = s.status()
    st = None if s.endpoint else browser.status(s.profile_dir)
    if st:
        info.update(alive=True, pid=st["pid"], port=st["port"], headless=st.get("headless"),
                    memory_mb=browser.memory_mb(st["pid"]))
        if info["state"] == "hibernated":
            info["state"] = "active"  # running, just not connected to this process
    info.pop("owned", None)
    if args.json or not ui.is_terminal():
        ui.data(info)
        return
    ui.out(ui.paint(s.name, "bold") + "  " + ("open" + (", no window" if st.get("headless") else "") if st else "closed"))
    shown = [("Browser", s.browser if not s.endpoint else f"attached to {s.endpoint}")]
    if st:
        shown += [("Process", f"{st['pid']}, port {st['port']}"), ("Memory", f"{info['memory_mb']} MB")]
    if s.proxy:
        shown.append(("Proxy", s.proxy.server))
    on = [o for f, o in (("humanize", "human timing"), ("block_private", "blocks private addresses"),
                         ("auto_clear", "clears challenges by itself")) if getattr(s, f)]
    if on:
        shown.append(("Settings", ", ".join(on)))
    if s.tags:
        shown.append(("Tags", ", ".join(f"{k}={v}" for k, v in s.tags.items())))
    if info["pause_reason"]:
        shown.append(("Paused", info["pause_reason"]))
    shown.append(("Folder", s.profile_dir))
    for label, value in shown:
        ui.out(f"  {ui.paint(label.ljust(9), 'dim')} {value}")


async def cmd_create(args):
    s = _load(args, args.name, create=True if args.url or args.headed else "only")
    if args.url or args.headed:
        st = _launch(s, headless=not args.headed, url=args.url)
        ui.say(f"{s.name} is open{', without a window' if st.get('headless') else ''}.  "
               + ui.paint(f"process {st['pid']}, port {st['port']}", "dim"))


async def cmd_copy(args):
    from .session import Session
    src = _load(args, args.src)
    _validate_name(args.dst)
    dst_dir = os.path.join(_base_dir(args), args.dst)
    if os.path.exists(dst_dir):
        raise Fail(f"{args.dst} already exists", "give the copy another name")
    try:
        browser.clone_profile(src.profile_dir, dst_dir)
    except browser.BrowserError as e:
        raise Fail(str(e)) from None
    s = Session.from_profile_dir(dst_dir)
    s.name = args.dst
    s._save_meta()
    ui.say(f"Copied {args.src} to {args.dst}, sign-ins included.")


async def cmd_delete(args):
    s = _load(args, args.name)
    if not ui.ask(f"Delete {args.name} and the sign-ins in it? This can't be undone.", default=False, unattended=True):
        ui.say("Nothing was deleted.")
        return
    if not s.endpoint and browser.status(s.profile_dir):
        await browser.stop(s.profile_dir)
    shutil.rmtree(s.profile_dir)
    ui.say(f"Deleted {args.name}.")


async def cmd_export(args):
    s = _load(args, args.name)
    path = os.path.abspath(args.file)
    try:
        browser.export_profile(s.profile_dir, path)
    except browser.BrowserError as e:
        raise Fail(str(e)) from None
    ui.say(f"Saved {s.name} to {path}. The file holds its sign-ins, so keep it private.")


async def cmd_import(args):
    from .session import Session
    path = os.path.abspath(args.file)
    if not os.path.isfile(path):
        raise Fail(f"there is no file {args.file}")
    import tempfile
    base = _base_dir(args)
    os.makedirs(base, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".import-", dir=base)
    try:
        unpacked = os.path.join(staging, "profile")
        try:
            browser.import_profile(path, unpacked)
        except browser.BrowserError as e:
            raise Fail(str(e)) from None
        s = Session.from_profile_dir(unpacked)
        name = _validate_name(args.name or s.name)
        dst = os.path.join(base, name)
        if os.path.exists(dst):
            raise Fail(f"{name} already exists", f"give another name: hutch import {args.file} NAME")
        os.replace(unpacked, dst)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    s = Session.from_profile_dir(dst)
    s.name = name
    s._save_meta()
    ui.say(f"Added profile {name} from {path}.")


async def cmd_resume(args):
    from . import handoff
    s = _load(args, args.name)
    waiting = handoff.live_request(s.profile_dir)
    if not waiting:
        ui.say(f"{s.name} is not waiting for anyone.")
        return
    handoff.request_resume(s.profile_dir)
    ui.say(f"{s.name} goes on ({waiting.get('reason')}).")


# ------------------------------------------------------------------ tabs

async def cmd_tabs(args):
    known = args.name in _profile_names(args)
    if known:
        st = browser.status(_load(args, args.name).profile_dir)
        ws = st and st["ws"]
    else:
        try:
            ws = browser.resolve_endpoint(args.name)
        except browser.BrowserError as e:
            raise _browser_fail(e) from None
    if not ws:
        raise Fail(f"{args.name} is not open", f"open it with hutch open {args.name}")
    pages = await _page_targets(ws)
    held = _holders(_load(args, args.name).profile_dir) if known else {}
    if args.close:
        if bad := [i for i in args.close if not 0 <= i < len(pages)]:
            raise Fail(f"no tab {bad[0]}", f"{args.name} has {ui.plural(len(pages), 'tab')}, counted from 0")
        for i in sorted(set(args.close)):
            await browser.cdp_call(ws, "Target.closeTarget", {"targetId": pages[i]["targetId"]})
            ui.say(f"Closed tab {i}, {pages[i]['url']}.")
        return
    rows = []
    for i, t in enumerate(pages):
        lease = held.get(t["targetId"])
        rows.append({"tab": i, "title": t.get("title") or "", "url": t["url"], "id": t["targetId"],
                     "agent": {"session": lease.get("session"), "pid": lease.get("pid")} if lease else None})
    if getattr(args, "json", False):
        ui.data(rows)
    elif not rows:
        ui.say("No tabs.")
    else:
        used = any(r["agent"] for r in rows)
        ui.table(("TAB", "TITLE", "ADDRESS", *(["USED BY"] if used else [])),
                 [(r["tab"], ui.clip(r["title"] or "-", 40), r["url"],
                   *([f"agent, process {r['agent']['pid']}" if r["agent"] else "-"] if used else [])) for r in rows],
                 shrink=2)


async def _page_targets(ws):
    # Target.getTargets order is not stable across calls, so tab N in `hutch tabs` could point at a
    # different tab by the time `hutch call --tab N` lists again; sort by target id for a fixed numbering.
    targets = (await browser.cdp_call(ws, "Target.getTargets"))["targetInfos"]
    return sorted((t for t in targets if t["type"] == "page"), key=lambda t: t["targetId"])


def _holders(profile_dir):
    """Tabs a live agent holds: target id to its lease (session, pid)."""
    held, root = {}, os.path.join(profile_dir, "hutch_leases")
    for tid in os.listdir(root) if os.path.isdir(root) else ():
        with contextlib.suppress(OSError, ValueError):
            with open(os.path.join(root, tid)) as f:
                lease = json.load(f)
            if browser._pid_alive(lease.get("pid")):
                held[tid] = lease
    return held


async def _tab_target(s, tab):
    """The target id of tab N as `hutch tabs` numbers it, or of the one tab another agent holds ('agent')."""
    st = browser.status(s.profile_dir)
    ws = st and st["ws"]
    if not ws:
        raise Fail(f"{s.name} is not open")
    pages = await _page_targets(ws)
    if tab != "agent":
        if not tab.isdigit() or int(tab) >= len(pages):
            raise Fail(f"no tab {tab}", f"{ui.plural(len(pages), 'tab')} open, see hutch tabs {s.name}")
        return pages[int(tab)]["targetId"]
    open_ids = [t["targetId"] for t in pages]
    held = [tid for tid, lease in _holders(s.profile_dir).items() if tid in open_ids and lease.get("owner") != s._owner]
    if len(held) != 1:
        raise Fail(f"{'no agent holds a tab' if not held else 'several agents hold tabs'} in {s.name}",
                   f"pick one by its number in hutch tabs {s.name}")
    return held[0]


async def cmd_attach(args):
    from .session import Session
    try:
        ws = browser.resolve_endpoint(args.target)
    except browser.BrowserError as e:
        raise _browser_fail(e) from None
    pages = await _page_targets(ws)
    ui.say(f"{args.target} answers, with {ui.plural(len(pages), 'tab')}.  " + ui.paint(ws, "dim"))
    if args.name:
        _validate_name(args.name)
        Session(args.name, os.path.join(_base_dir(args), args.name), endpoint=args.target)
        ui.say(f"Agents reach it as {args.name}.")


# ------------------------------------------------------------------ driving

def _arg(value):
    """Numbers, true, false and null become JSON values; everything else stays a string."""
    if value in ("true", "false", "null") or re.fullmatch(r"-?\d+(\.\d+)?", value):
        return json.loads(value)
    return value


def _pos_arg(value):
    """A bare positional value is taken as typed: a form value like a postcode, OTP or PIN stays a string
    (leading zeros and all), since that is almost always what it is. Only true/false/null are special.
    Numeric options are given as name=value, where _arg still coerces them."""
    return json.loads(value) if value in ("true", "false", "null") else value


async def _drive(pool, args, cmd, kw, positional):
    """One session command, through the daemon when it is on."""
    from . import commands, daemon
    commands.check_tab_selector(cmd, kw, args.tab)
    if daemon.enabled() and os.name != "nt":
        verdict, value = await daemon.call(args.base_dir, args.name, cmd, kw, positional, tab=args.tab)
        if verdict == "ok":
            return value
        if verdict == "error":
            raise RuntimeError(str(value))  # a real command error -- surface it like the direct path
        if verdict != "fallback":
            raise RuntimeError(daemon.OUTCOME_UNKNOWN)
        # "fallback" -> the daemon was unreachable (already logged); run this call in-process
    s = _load(args, args.name)
    if not s.endpoint and not browser.status(s.profile_dir):
        _launch(s, headless=True)
    s = await pool.get(args.name, launch=True)
    if args.tab is not None:
        await s.use_tab(await _tab_target(s, args.tab))
    return await commands.call(s, cmd, kw, positional)


async def cmd_call(pool, args):
    from . import commands
    if args.name == "help" or args.cmd in (None, "help"):
        for row in commands.describe(args.cmd if args.cmd not in (None, "help") else None):
            print(f"{row['signature']}  {row['doc']}".rstrip())
        return
    if not commands.exists(args.cmd):
        near = ui.nearest(args.cmd, commands.names())
        raise Fail(f"unknown command '{args.cmd}'", f"did you mean {near}? hutch call help lists them all" if near
                   else "hutch call help lists them all")
    known = commands.parameters(args.cmd)
    positional, kw = [], {}
    for token in args.args:
        key, eq, value = token.partition("=")
        if eq and key.endswith(":") and key[:-1] in known:
            try:
                kw[key[:-1]] = json.loads(value)
            except ValueError:
                raise Fail(f"{key}={value} is not valid JSON", f"for plain text write {key[:-1]}={value}") from None
        elif eq and key in known:
            kw[key] = _arg(value)
        else:
            positional.append(_pos_arg(token))
    result = await _drive(pool, args, args.cmd, kw, positional)
    if args.cmd == "page_state" and kw.get("dom_cursor") is not None:
        print(json.dumps(result, ensure_ascii=False))
    elif isinstance(result, dict) and "dom" in result:
        print(f"{result.get('url', '')}  {result.get('title', '')}")
        if result.get("changes") is not None:
            print(result["changes"] or "no changes")
        elif result.get("dom"):
            print(result["dom"])
    elif isinstance(result, str):
        print(result)
    elif result is not None or args.cmd == "file_request":
        print(json.dumps(result, indent=2))


async def cmd_do(pool, args):
    from .steps import HELP
    if args.name == "help":
        ui.out(HELP)
        return
    steps = "\n".join(args.steps)
    if steps in ("", "-"):
        if sys.stdin.isatty():
            raise Fail("which steps?", "for example: hutch do work 'open https://example.com'. hutch do help lists them")
        steps = sys.stdin.read()
    if not steps.strip():
        raise Fail("there are no steps to do", "hutch do help lists them")
    budget = args.max_chars
    if budget is not None and (budget < 256 or args.json):
        raise Fail("--max-chars needs at least 256 and cannot be combined with --json")
    result = await _drive(pool, args, "do", {"report": True} if budget is not None else {}, [steps])
    if args.json:
        ui.data(result)
    elif budget is not None:
        from .presentation import batch_text
        ui.out(batch_text(result, max_chars=budget))
    else:
        from .mcp import _do_text
        ui.out(_do_text(result))
    if not result.get("ok"):
        raise SystemExit(1)


async def cmd_screenshot(pool, args):
    _load(args, args.name)
    s = await pool.get(args.name, launch=True)
    if args.url:
        page = await s.new_page()
        await page.goto(args.url)
    elif not s._active_page():
        raise Fail(f"{args.name} has no page to take a picture of", "add --url ADDRESS")
    await s.screenshot(path=args.output, full_page=args.full_page,
                       mask_secrets=not args.reveal_secrets)
    ui.say(f"Saved {args.output}.")


# ------------------------------------------------------------------ secrets and sign-ins

def cmd_secret(args):
    from . import secrets
    try:
        if args.action in ("set", "rm", "code") and not args.name:
            raise Fail("which secret?", f"give its name: hutch secret {args.action} NAME")
        if args.action == "set":
            if sys.stdin.isatty():
                import getpass
                value = getpass.getpass("The otpauth:// address or the setup key (not shown): " if args.totp
                                        else f"Value for {args.name} (not shown): ")
            else:
                value = sys.stdin.read().strip()
            if not value:
                raise Fail("the value is empty, so nothing was saved")
            if args.totp:
                secrets.set_totp(args.name, value, args.domain)
                code, left = secrets.code(args.name)
                ui.say(f"Saved {args.name}. The code now is {code}, for {left} more seconds.")
            else:
                secrets.set_secret(args.name, value, args.domain)
                ui.say(f"Saved {args.name}. Agents type it as {{{{{args.name}}}}} and never see it.")
        elif args.action == "import":
            if not args.name or not args.map:
                raise Fail("what should be imported?", "give the JSON file, and --map field=name for each value")
            mapping = dict(m.split("=", 1) for m in args.map)
            stored = secrets.import_json(args.name, mapping, key=args.key, domains=args.domain)
            ui.say(f"Saved {ui.listing(stored)}.")
        elif args.action == "code":
            code, left = secrets.code(args.name)
            print(f"{code}  {left}s")
        elif args.action == "rm":
            secrets.remove(args.name)
            ui.say(f"Removed {args.name}.")
        else:
            rows = secrets.listing()
            if args.json:
                ui.data(rows)
            elif rows:
                ui.table(("NAME", "KIND", "TYPED ON"),
                         [(r["name"], "one-time code" if r["kind"] == "totp" else "text",
                           ", ".join(r["domains"]) or "any site") for r in rows])
            else:
                ui.say("No secrets yet. Add one: hutch secret set NAME --domain example.com")
    except secrets.SecretError as e:
        raise Fail(str(e)) from None


def cmd_config(args):
    from . import config
    if args.action in ("set", "unset") and not args.key:
        raise Fail("which setting?", f"hutch config {args.action} KEY")
    if args.action == "set":
        value = args.value if args.value is not None else sys.stdin.read().strip()
        if not value:
            raise Fail("the value is empty, so nothing was saved")
        config.set(args.key, value)
        ui.say(f"Set {args.key}.")
    elif args.action == "unset":
        config.unset(args.key)
        ui.say(f"Removed {args.key}.")
    elif args.action == "get" and args.key:
        value = config.get(args.key)
        print(value if value is not None else "")
    elif args.json:
        ui.data(config.data())
    else:
        rows = config.data()
        for k, v in sorted(rows.items()):
            print(f"{k} = {v}")
        if not rows:
            ui.say("No settings changed.")


def _running(args, headless):
    s = _load(args, args.name)
    st = s.endpoint or browser.status(s.profile_dir)
    if st and not s.endpoint:
        _not_login(s, st)
    if not st:
        _launch(s, headless=headless)
    return s


async def cmd_authz(pool, args):
    from . import authz
    if args.caido is not None:
        from .caido import CaidoClient, CaidoConfig
        async with CaidoClient(CaidoConfig()) as caido:
            found = await caido.get_request(args.caido) or {}
        raw = found.get("raw", "")
        if raw and not raw.lstrip().split(" ", 1)[0].isalpha():
            import base64
            raw = base64.b64decode(raw).decode("utf-8", "replace")
        if not raw:
            raise Fail(f"Caido has no request {args.caido}")
        request = authz.parse_raw(raw, "https" if found.get("isTls", True) else "http")
    elif args.url:
        headers = dict(h.split(":", 1) for h in args.header)
        request = {"method": args.method.upper(), "url": args.url,
                   "headers": {k.strip(): v.strip() for k, v in headers.items()}, "body": args.data}
    else:
        raise Fail("which request?", "give its address with --url")
    for name in [args.owner] + args.identities:
        _running(argparse.Namespace(**{**vars(args), "name": name}), headless=True)
    report = await pool.authz(args.owner, args.identities, request,
                              anonymous=not args.no_anon, unsafe=args.unsafe)
    print(json.dumps(report, indent=2) if args.json else authz.format_reports([report]))


async def cmd_auth(pool, args):
    if (args.find or args.probe) and not args.name:
        raise Fail("which profile?", "give its name")
    if args.find:
        _running(args, headless=True)
        s = await pool.get(args.name, launch=True)
        found = await s.find_probe()
        if not found:
            raise Fail(f"nothing in {args.name}'s traffic shows whether it is signed in",
                       "browse a page that needs the sign-in first, or give an address with --probe")
        ui.say(f"{s.name} is checked with {found['probe']}, {found['why']}.")
        return
    if args.probe:
        s = _load(args, args.name)
        s.set_auth(args.probe, expect=args.expect)
        ui.say(f"{s.name} is checked with {args.probe}.")
        return
    names = [args.name] if args.name else [n for n, s in _profiles(args).items() if s.auth]
    if not names:
        ui.say("No profile has a sign-in check yet. Add one: hutch auth PROFILE --find")
        return
    rows = []
    for name in names:
        s = _load(args, name)
        if not s.auth:
            raise Fail(f"{name} has no sign-in check", f"add one with hutch auth {name} --find, or --probe ADDRESS")
        if args.name or browser.status(s.profile_dir):
            if args.name:
                _running(args, headless=True)
            s = await pool.get(name, launch=True)
            result = await s.auth_check()
            if result.get("relogin"):
                ok = result["relogin"]["ok"]
                result["reason"] += ", relogged in" if ok else f", relogin failed: {result['relogin']['error']}"
        else:
            result = s.auth.get("last") or {"state": "unknown", "reason": "not open", "at": None}
        rows.append({"name": name, "state": result["state"], "checked_at": result.get("at"), "reason": result["reason"]})
    if args.json:
        ui.data(rows)
        return
    ui.table(("PROFILE", "SIGNED IN", "CHECKED", "DETAIL"),
             [(r["name"], r["state"], ui.ago(time.time() - r["checked_at"]) if r["checked_at"] else "-", r["reason"])
              for r in rows], shrink=3)


# ------------------------------------------------------------------ this computer

def cmd_clean(args):
    from . import gc
    from .artifacts import _DEFAULT_ARTIFACTS_DIR
    gc.run(_base_dir(args), _DEFAULT_ARTIFACTS_DIR, days=args.days, caches=args.caches,
           dry_run=args.dry_run, as_json=args.json)


async def cmd_selftest(args):
    from . import selftest
    await selftest.main(args)


def cmd_doctor(args):
    from . import doctor
    if args.embedded:
        result = doctor.embedded_status(browser=args.browser, protocol=args.protocol,
                                        required_version=args.require_version, mode=args.mode)
        print(json.dumps(result))
        raise SystemExit(1 if result["blockers"] else 0)
    if args.browser or args.require_version or args.protocol != 1 or args.mode != "local":
        raise Fail("browser and compatibility checks require doctor --embedded", code=2)
    raise SystemExit(doctor.run(_base_dir(args), as_json=args.json, launch=not args.quick))


def cmd_mcp(_args):
    if ui.is_terminal(sys.stdin):
        ui.note("This is the server your agent starts by itself, now waiting for an agent on this terminal.\n"
                "To add it to one, press Ctrl+C and run: hutch connect")
    from .mcp import main as mcp_main
    mcp_main()


async def cmd_daemon(args):
    if os.name == "nt":
        raise ui.Fail("the daemon doesn't work on Windows yet",
                      hint="Everything else does. Without it each hutch call starts by itself, a little slower.")
    from . import daemon
    await daemon.serve(base_dir=args.base_dir)


def cmd_models(args):
    try:
        from .vision import embed
    except ImportError:
        raise Fail("this installation came without the vision part", "it comes with the vision extra: install hutch[all]") from None
    if args.action == "status":
        ui.out("ready" if embed.ready() else "not downloaded, run: hutch models pull")
        return
    for path in embed.pull():   # HF-pinned, sha256-verified, into ~/.cache/hutch/models
        ui.out(path)


def cmd_completion(args):
    from . import clients, completion
    if ui.is_terminal():
        ui.note(f"To use it, {completion.INSTALL[args.shell] if args.shell in ('zsh', 'powershell') else 'run: ' + completion.INSTALL[args.shell]}\n")
    ui.out(completion.script(args.shell, {n: c.summary for n, c in COMMANDS.items() if not c.hidden},
                             [n for n, c in COMMANDS.items() if c.profile], clients.AGENTS))


def cmd_names(args):
    for name in _profile_names(args):
        print(name)


def _lazy(module, name):
    """A command that lives in another module, imported when it runs."""
    def call(args):
        import importlib
        return getattr(importlib.import_module(f".{module}", __package__), name)(args)
    return call


# ------------------------------------------------------------------ parser and help

@dataclasses.dataclass
class Command:
    group: str
    summary: str
    usage: str
    parser: argparse.ArgumentParser
    hidden: bool = False
    profile: bool = False  # its first word is a profile name, for Tab completion


COMMANDS: dict[str, Command] = {}
_GROUPS = ("Browsers", "Profiles", "Agents", "Secrets and sign-ins", "Testing", "This computer", "Extras")
_FRONT = (("Browsers", ("open", "login", "list", "close")), ("Agents", ("connect", "do", "call")),
          ("This computer", ("setup", "doctor", "update", "uninstall")))
_SHORT_USAGE = {"connect": "connect", "do": "do <profile> <steps>", "call": "call <profile> <command>", "setup": "setup",
                "doctor": "doctor", "update": "update", "uninstall": "uninstall", "list": "list", "close": "close <profile>"}
_POOL_COMMANDS = {cmd_screenshot, cmd_call, cmd_do, cmd_authz, cmd_auth}


class _Formatter(argparse.RawDescriptionHelpFormatter):
    def __init__(self, prog):
        super().__init__(prog, max_help_position=30, width=min(ui.width(), 110))

    def _fill_text(self, text, width, indent):
        """Prose fits the terminal; indented lines, which are commands, stay as they are."""
        lines, prose = [], []
        for line in [*text.split("\n"), ""]:
            if line and not line[0].isspace():
                prose.append(line)
                continue
            if prose:
                lines += textwrap.wrap(" ".join(prose), min(width, 96) - len(indent))
                prose = []
            lines.append(line)
        return "\n".join(indent + line for line in lines[:-1])

    def add_usage(self, usage, actions, groups, prefix=None):
        super().add_usage(usage, actions, groups, "Usage: ")

    def start_section(self, heading):
        super().start_section(heading and heading[0].upper() + heading[1:])


class _Parser(argparse.ArgumentParser):
    def __init__(self, **kw):
        kw.setdefault("formatter_class", _Formatter)
        if sys.version_info >= (3, 14):
            kw.setdefault("color", False)
        super().__init__(**kw)
        for group in (self._positionals, self._optionals):
            group.title = {"positional arguments": "arguments"}.get(group.title, group.title)

    def error(self, message):
        hint = f"hutch help {self.prog.partition(' ')[2]}".strip() + " explains it"
        if message.startswith("the following arguments are required: "):
            missing = message.partition(": ")[2].split(", ")
            message = f"{self.prog} needs {ui.listing(_WANTED.get(m, m) for m in missing)}"
            if self.usage:
                hint = "write it as: " + self.usage
        elif found := re.match(r"argument (\S+): invalid choice: '(.*?)' \(choose from (.+)\)", message):
            choices = found.group(3).replace("'", "").split(", ")
            message = f"'{found.group(2)}' is not one of {ui.listing(choices)}"
        elif found := re.match(r"argument (\S+): (.+)", message):
            value = re.match(r"invalid (?:int|float) value: (.+)", found.group(2))
            message = (f"{found.group(1)} needs a number, not {value.group(1)}" if value else
                       f"{found.group(1)} " + re.sub("^expected (one|at least one) argument$", "needs a value", found.group(2)))
        raise Fail(message, hint, code=2)


_WANTED = {"profile": "a profile name", "new": "a name for the copy", "file": "a file", "shell": "the name of a shell",
           "target": "a browser", "owner": "a profile name"}


def _usage_text(prog, usage):
    return f"{prog} {usage}".strip()


def build_parser():
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS,
                        help="print results and errors only")
    shared.add_argument("-y", "--yes", action="store_true", default=argparse.SUPPRESS, help="answer yes to every question")
    shared.add_argument("--no-color", action="store_true", default=argparse.SUPPRESS, help="no colour (NO_COLOR works too)")

    everywhere = argparse.ArgumentParser(add_help=False)  # the same on each command, left out of its help
    everywhere.add_argument("-h", "--help", action="help", help=argparse.SUPPRESS)
    for action in shared._actions:
        everywhere.add_argument(*action.option_strings, action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    p = _Parser(prog="hutch", usage="hutch <command> [options]", parents=[shared])
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--base-dir", default=None, metavar="DIR", help="profile folder, ~/.hutch/profiles by default")
    p.add_argument("--max-sessions", type=int, default=5, metavar="N", help="browsers at once, 5 by default")
    sub = p.add_subparsers(dest="command", metavar="command", parser_class=_Parser)

    def command(name, group, summary, func, usage="", *, examples=(), old=(), hidden=False, profile=False,
                detail=None):
        """`old` holds the names the command had before; they keep working."""
        epilog = "\n  ".join(["Examples:", *examples]) if examples else None
        c = sub.add_parser(name, prog=f"hutch {name}", usage=_usage_text(f"hutch {name}", usage), aliases=list(old),
                           description=f"{summary}." + (f"\n\n{detail}" if detail else ""), epilog=epilog,
                           parents=[everywhere], add_help=False)
        c.set_defaults(func=func)
        for word in (name, *old):
            COMMANDS[word] = Command(group, summary, usage, c, hidden=hidden or word != name, profile=profile)
        return c

    def name_arg(c, **kw):
        c.add_argument("name", metavar="profile", **{"help": "profile name", **kw})

    def json_arg(c):
        c.add_argument("--json", action="store_true", help="print JSON")

    def profile_options(c, *, tags=False):
        g = c.add_argument_group("the profile", "Saved with the profile, so they are needed only once.")
        g.add_argument("--browser", metavar="NAME", help="chrome (default), chromium, brave, edge, or a path")
        g.add_argument("--force", action="store_true", help="allow another browser for a profile that exists")
        g.add_argument("--humanize", action=argparse.BooleanOptionalAction, default=None,
                       help="move, click and type with a person's timing")
        g.add_argument("--auto-clear", action=argparse.BooleanOptionalAction, default=None,
                       help="after each action, clear a challenge that appears, or pause for a person")
        g.add_argument("--nav-timeout", type=int, metavar="MS", help="how long a page may take to load, 60000 by default")
        g.add_argument("--effects", choices=("standard", "full"), help="how much an action reports; full compares storage too")
        g.add_argument("--driver", choices=DRIVERS, help="automation driver, patchright by default")
        if tags:
            g.add_argument("--tag", action="append", metavar="KEY=VALUE", help="a note on the profile, repeatable")
        n = c.add_argument_group("network", "Saved with the profile too.")
        n.add_argument("--proxy", metavar="URL", help="send its traffic through this http or socks5 proxy")
        n.add_argument("--bypass", metavar="HOSTS", help="hosts that skip the proxy")
        n.add_argument("--block-private", action=argparse.BooleanOptionalAction, default=None,
                       help="refuse this computer's own and private network addresses")
        n.add_argument("--ignore-https-errors", action="store_true", help="accept bad certificates")
        n.add_argument("--caido", type=int, nargs="?", const=_CAIDO_DEFAULT_PORT, metavar="PORT",
                       help="send its traffic through Caido, port 8080 by default")
        n.add_argument("--observe-responses", metavar="PROGRAM_ID", help="send text responses to the configured hook")

    # browsers
    c = command("open", "Browsers", "Open a browser, on a new profile if the name is new", cmd_open, "<profile> [url]",
                old=("browse",), profile=True,
                examples=("hutch open work https://example.com", "hutch open work --headless"))
    name_arg(c)
    c.add_argument("url", nargs="?", help="address to open")
    c.add_argument("--headless", action="store_true", help="run without a window")
    c.add_argument("--wait", action="store_true", help="return only when the browser is closed")
    profile_options(c, tags=True)

    c = command("login", "Browsers", "Sign in yourself, in a window without automation", cmd_login, "<profile> [url]",
                profile=True, examples=("hutch login work https://github.com/login",),
                detail="Some sites refuse a sign-in in a browser that a program controls. This window has no\n"
                       "control attached. Close it when you are done; the profile stays signed in.")
    name_arg(c)
    c.add_argument("url", nargs="?", default="https://accounts.google.com/", help="sign-in page, Google's by default")
    profile_options(c)

    c = command("list", "Browsers", "Your profiles, and which are open", cmd_list, "[--open] [--json]")
    c.add_argument("--open", "--alive", dest="alive", action="store_true", help="only the open ones")
    json_arg(c)

    c = command("close", "Browsers", "Close a browser and keep the profile", cmd_close, "<profile> | --all",
                old=("stop",), profile=True)
    name_arg(c, nargs="?")
    c.add_argument("--all", action="store_true", help="close every open browser")

    c = command("show", "Browsers", "Give a browser its window back", cmd_show, "<profile>", old=("headed",), profile=True)
    name_arg(c)
    c = command("hide", "Browsers", "Run a browser without its window", cmd_hide, "<profile>", old=("headless",), profile=True)
    name_arg(c)

    c = command("tabs", "Browsers", "Tabs of an open browser", cmd_tabs, "<profile> [--close N ...]", profile=True,
                examples=("hutch tabs work", "hutch tabs chrome", "hutch tabs work --close 2 3"))
    c.add_argument("name", metavar="profile", help="profile name; or chrome, brave, edge or a port for a browser of your own")
    c.add_argument("--close", type=int, nargs="+", metavar="N", help="close these tabs, by their number")
    json_arg(c)

    c = command("screenshot", "Browsers", "Take a picture of a page", cmd_screenshot, "<profile> [file] [--url ADDRESS]",
                profile=True, examples=("hutch screenshot work page.png --url https://example.com --full-page",))
    name_arg(c)
    c.add_argument("output", nargs="?", default="screenshot.png", metavar="file", help="screenshot.png by default")
    c.add_argument("--url", metavar="ADDRESS", help="open this page first")
    c.add_argument("--full-page", action="store_true", help="the whole page, not only what fits in the window")
    c.add_argument("--reveal-secrets", action="store_true", help="show passwords and secret fields, normally covered")

    c = command("status", "Browsers", "One profile in detail", cmd_status, "<profile> [--json]", profile=True,
                detail="In a pipe it prints JSON, as it always has.")
    name_arg(c)
    json_arg(c)

    c = command("attach", "Browsers", "Use a browser you started yourself", cmd_attach, "<target> [--name PROFILE]",
                examples=("hutch attach chrome --name mine", "hutch attach 9222"))
    c.add_argument("target", help="chrome, brave, edge, a port, http://host:port or ws://...")
    c.add_argument("--name", metavar="PROFILE", help="the name agents use for it")

    c = command("resume", "Browsers", "Tell a waiting agent that you are done", cmd_resume, "<profile>", profile=True)
    name_arg(c)

    # profiles
    c = command("create", "Profiles", "Make a profile without opening it, or change its settings", cmd_create,
                "<profile> [options]", profile=True, examples=("hutch create work --proxy http://127.0.0.1:8080",))
    name_arg(c)
    c.add_argument("--headed", action="store_true", help="open it now, with a window")
    c.add_argument("--url", metavar="ADDRESS", help="open it now, on this page")
    profile_options(c, tags=True)

    c = command("copy", "Profiles", "Copy a profile with its sign-ins", cmd_copy, "<profile> <new name>", old=("clone",),
                profile=True)
    c.add_argument("src", metavar="profile", help="profile to copy")
    c.add_argument("dst", metavar="new", help="name of the copy")

    c = command("export", "Profiles", "Save a profile to a file, sign-ins included", cmd_export, "<profile> <file>",
                profile=True, examples=("hutch export work work.tar.gz",))
    name_arg(c)
    c.add_argument("file", help="file to write, such as work.tar.gz")

    c = command("import", "Profiles", "Add a profile from a file", cmd_import, "<file> [profile]")
    c.add_argument("file", help="file from hutch export")
    name_arg(c, nargs="?", help="its new name, the old one by default")

    c = command("delete", "Profiles", "Delete a profile and its sign-ins", cmd_delete, "<profile>", old=("destroy",),
                profile=True, detail="Asks first when a person runs it. --yes skips the question.")
    name_arg(c)

    # agents
    c = command("connect", "Agents", "Add Hutch to Claude Code, Codex, Cursor and others", _lazy("clients", "cmd_connect"),
                "[agent ...] [options]",
                examples=("hutch connect", "hutch connect claude codex", "hutch connect --check", "hutch connect --project .",
                          "hutch connect --print"),
                detail="Without a name it lists the agents on this computer and asks. It changes only Hutch's own\n"
                       "entry in an agent's settings, then starts the server once to see that it answers.")
    from . import clients
    c.add_argument("agents", nargs="*", metavar="agent", help=", ".join(clients.AGENTS))
    c.add_argument("--all", action="store_true", help="every agent found on this computer")
    c.add_argument("--check", action="store_true", help="only see whether the connections work")
    c.add_argument("--few-tools", "--lean", action="store_true", default=None,
                   help="offer 3 tools instead of the full list; costs the agent far fewer tokens")
    c.add_argument("--all-tools", dest="few_tools", action="store_false", default=None, help="offer the full list again")
    c.add_argument("--project", nargs="?", const=".", metavar="FOLDER",
                   help="connect everyone who works on this repository, cloud sessions included")
    c.add_argument("--print", action="store_true", dest="show", help="print the settings for any other agent")
    c.add_argument("--dry-run", action="store_true", help="say what would change, change nothing")
    json_arg(c)

    c = command("disconnect", "Agents", "Remove Hutch from an agent's settings", _lazy("clients", "cmd_disconnect"),
                "[agent ...] [--all]")
    c.add_argument("agents", nargs="*", metavar="agent", help=", ".join(clients.AGENTS))
    c.add_argument("--all", action="store_true", help="every agent that has it")
    c.add_argument("--dry-run", action="store_true", help="say what would change, change nothing")

    def tab_arg(c):
        c.add_argument("--tab", metavar="N", help="use this tab: its number in hutch tabs, or 'agent' for the one an agent holds")

    c = command("do", "Agents", "Do several steps and read what changed", cmd_do, "<profile> '<steps>'", profile=True,
                examples=("""hutch do work 'open https://example.com' 'click "More information"'""", "hutch do work < steps.txt",
                          "hutch do help"),
                detail="One step a line, or one per argument. The first that can't be done ends the run.")
    name_arg(c, help="profile name, or help for the list of steps")
    c.add_argument("steps", nargs="*", help="steps to do; without any they are read from standard input")
    c.add_argument("--max-chars", type=int, metavar="N", help="limit batch text to N characters (minimum 256, text only)")
    tab_arg(c)
    json_arg(c)

    c = command("call", "Agents", "Run one command; hutch call help lists them", cmd_call,
                "<profile> <command> [values]", profile=True,
                examples=("hutch call help", "hutch call help click", "hutch call work goto https://example.com",
                          """hutch call work evaluate document.title"""))
    name_arg(c, help="profile name, or help")
    c.add_argument("--tab", metavar="N", help="use this tab: its number in hutch tabs, or 'agent' for the one an agent "
                                              "holds; goes before the command")
    c.add_argument("cmd", nargs="?", metavar="command", help="command, or help")
    c.add_argument("args", nargs=argparse.REMAINDER, metavar="values", help="values, name=text or name:=json")

    c = command("mcp", "Agents", "The server agents start by themselves", cmd_mcp, "")
    old = c.add_subparsers(dest="mcp_sub", metavar="")
    mi = old.add_parser("install", prog="hutch mcp install", parents=[everywhere], add_help=False)
    mi.add_argument("--client", action="append", metavar="AGENT", help="agent to connect, repeatable")
    mi.add_argument("--all", action="store_true", help="every agent found")
    mi.add_argument("--list", action="store_true", help="print the agents found, one a line")
    mi.add_argument("--lean", action="store_true", default=None, help="offer 3 tools instead of the full list")
    mi.add_argument("--dry-run", action="store_true", help="say what would change, change nothing")
    mi.set_defaults(func=_lazy("clients", "cmd_mcp_install"))

    # secrets and sign-ins
    c = command("secret", "Secrets and sign-ins", "Passwords and codes that agents type but never see", cmd_secret,
                "set|list|rm|code|import [name]",
                examples=("hutch secret set work_password --domain example.com", "hutch secret set work_code --totp"))
    c.add_argument("action", nargs="?", default="list", choices=["set", "list", "rm", "code", "import"], metavar="action",
                   help="set, list, rm, import, or code to print the current one-time code; list by default")
    c.add_argument("name", nargs="?", help="secret name, typed as {{name}}; for import, the JSON file")
    c.add_argument("--domain", action="append", metavar="HOST", help="type it only on this site, repeatable")
    c.add_argument("--totp", action="store_true", help="an authenticator key: {{name}} types the current code")
    c.add_argument("--key", help="import: the object inside the file")
    c.add_argument("--map", action="append", metavar="FIELD=NAME[:totp]", help="import: which field becomes which secret")
    json_arg(c)

    c = command("auth", "Secrets and sign-ins", "Which profiles are still signed in", cmd_auth, "[profile] [--find]",
                profile=True)
    name_arg(c, nargs="?", help="profile; without one, every open profile that has a check")
    c.add_argument("--probe", metavar="URL", help="check with this address, one that only answers a signed-in user")
    c.add_argument("--expect", metavar="TEXT", help="text its answer must contain")
    c.add_argument("--find", action="store_true", help="pick the address from the profile's own traffic")
    json_arg(c)

    c = command("config", "Secrets and sign-ins", "Settings every session reads", cmd_config, "[list|get|set|unset] [key] [value]")
    c.add_argument("action", nargs="?", choices=["set", "get", "unset", "list"], default="list", metavar="action",
                   help="set, get, unset or list; list by default")
    c.add_argument("key", nargs="?", help="setting, such as solver")
    c.add_argument("value", nargs="?", help="value for set; read from standard input without one")
    json_arg(c)

    # testing
    c = command("selftest", "Testing", "See how a fresh profile looks to bot detectors", cmd_selftest, "[--json FILE]")
    from .selftest import parser as selftest_options
    selftest_options(c)

    c = command("authz", "Testing", "Send a request again as other accounts and signed out", cmd_authz,
                "<owner> [profile ...] --url ADDRESS", profile=True)
    c.add_argument("owner", help="profile the request belongs to")
    c.add_argument("identities", nargs="*", metavar="profile", help="other signed-in profiles to send it as")
    c.add_argument("--url", metavar="ADDRESS", help="address of the request")
    c.add_argument("-X", "--method", default="GET", help="GET by default")
    c.add_argument("-H", "--header", action="append", default=[], metavar="'K: V'", help="header, repeatable")
    c.add_argument("-d", "--data", help="request body")
    c.add_argument("--caido", metavar="ID", help="take the request from Caido's history")
    c.add_argument("--no-anon", action="store_true", help="skip sending it signed out")
    c.add_argument("--unsafe", action="store_true", help="allow methods that change something")
    json_arg(c)

    # this computer
    c = command("setup", "This computer", "Finish or repair the installation", _lazy("install", "cmd_setup"), "",
                detail="Looks for Chrome, puts hutch on your PATH and connects your agents. It asks before each\n"
                       "change and can be run again at any time.")
    c.add_argument("--fresh", action="store_true", help=argparse.SUPPRESS)
    c.add_argument("--no-chrome", action="store_true", help="don't offer to install Chrome")

    c = command("doctor", "This computer", "Check that everything works", cmd_doctor, "[--json]")
    c.add_argument("--quick", action="store_true", help="don't start a browser")
    c.add_argument("--embedded", action="store_true", help="read-only local Playwright preflight as JSON")
    c.add_argument("--browser", help="browser name or executable for --embedded")
    c.add_argument("--protocol", type=int, default=1, help="required embedded protocol")
    c.add_argument("--mode", default="local", help="embedded browser mode")
    c.add_argument("--require-version", help="exact required Hutch version for --embedded")
    json_arg(c)

    c = command("update", "This computer", "Get the latest version, or another one", _lazy("install", "cmd_update"),
                "[version] [--check] [--back]", examples=("hutch update", "hutch update --back", "hutch update 0.47.20"),
                detail="The new version is installed beside the current one and tried first. If anything fails,\n"
                       "the current version stays as it is.")
    c.add_argument("version", nargs="?", help="a version such as 0.47.20, or master for the newest code")
    c.add_argument("--check", action="store_true", help="only say whether there is a newer version")
    c.add_argument("--back", action="store_true", help="return to the version before this one")
    json_arg(c)

    c = command("uninstall", "This computer", "Remove Hutch; your profiles stay unless you say so",
                _lazy("install", "cmd_uninstall"), "[--profiles]")
    c.add_argument("--profiles", action="store_true", help="delete profiles, sign-ins, secrets and settings too")
    c.add_argument("--dry-run", action="store_true", help="say what would be removed, remove nothing")

    c = command("clean", "This computer", "Free disk space", cmd_clean, "[--caches] [--dry-run]", old=("gc",),
                detail="Removes old recordings and downloads, and what crashed browsers left behind. Sign-ins stay.")
    c.add_argument("--days", type=float, default=30, metavar="N", help="remove recordings and downloads older than this, 30 by default")
    c.add_argument("--caches", action="store_true", help="also empty the caches of closed profiles")
    c.add_argument("--dry-run", action="store_true", help="say what would be removed, remove nothing")
    json_arg(c)

    c = command("models", "This computer", "Download the local vision models", cmd_models, "[pull|status]")
    c.add_argument("action", nargs="?", default="pull", choices=["pull", "status"], metavar="action",
                   help="pull or status; pull by default")

    c = command("daemon", "This computer", "Keep sessions loaded between calls", cmd_daemon, "",
                detail="hutch call uses it when HUTCH_DAEMON=1 is set, and starts it by itself. Not on Windows yet.")

    from .completion import INSTALL
    c = command("completion", "This computer", "Complete commands and profile names with Tab", cmd_completion,
                "bash|zsh|fish|powershell",
                examples=tuple(f"{INSTALL[k]}" for k in ("bash", "zsh", "fish", "powershell")))
    c.add_argument("shell", choices=("bash", "zsh", "fish", "powershell"), metavar="shell", help="bash, zsh, fish or powershell")

    from . import caido_cli
    caido_cli.add_parser(lambda name, summary, examples: command(name, "Extras", summary, caido_cli.run,
                                                                 "<command> [--port PORT]", examples=examples))

    # names from earlier versions whose options differ from today's command
    c = command("ps", "Browsers", "Open browsers, with process and port", cmd_ps, "[--json]", hidden=True)
    json_arg(c)
    c = command("drive", "Browsers", "Open a browser and wait until it is closed", cmd_open, "<profile> [--url ADDRESS]",
                hidden=True)
    name_arg(c)
    c.add_argument("--url", metavar="ADDRESS", help="address to open")
    profile_options(c, tags=True)
    c.set_defaults(headless=False, wait=True)
    c = command("profile", "Profiles", "Save a profile to a file, or add one from a file", cmd_export,
                "export|import ...", hidden=True)
    s = c.add_subparsers(dest="action", required=True, metavar="export|import")
    e = s.add_parser("export", prog="hutch profile export")
    name_arg(e)
    e.add_argument("file")
    e.set_defaults(func=cmd_export)
    i = s.add_parser("import", prog="hutch profile import")
    i.add_argument("file")
    name_arg(i, nargs="?")
    i.set_defaults(func=cmd_import)
    command("_names", "Extras", "Profile names, for Tab completion", cmd_names, hidden=True)
    return p


def show_help():
    ui.out(f"{ui.paint('Hutch', 'bold')} {__version__}\nReal Chrome, driven by you or by your agents.")
    for title, names in _FRONT:
        ui.out(f"\n{ui.paint(title, 'bold')}")
        for name in names:
            c = COMMANDS[name]
            ui.out(f"  {_SHORT_USAGE.get(name, f'{name} {c.usage}').ljust(25)}  {c.summary}")
    ui.out(f"\nStart here:  hutch open work https://example.com\n"
           f"{ui.paint('hutch help <command> explains one command. hutch help all lists every command.', 'dim')}")



def show_all():
    ui.out(f"{ui.paint('Hutch', 'bold')} {__version__}")
    for group in _GROUPS:
        ui.out(f"\n{ui.paint(group, 'bold')}")
        for name, c in COMMANDS.items():
            if c.group == group and not c.hidden:
                ui.out(f"  {name.ljust(12)}  {c.summary}")
    ui.out(f"\n{ui.paint('Every command', 'bold')}\n"
           "  -q, --quiet   results and errors only\n"
           "  -y, --yes     answer yes to every question\n"
           "  --no-color    no colour; NO_COLOR=1 works too\n"
           f"\n{ui.paint('hutch help <command> explains one command.', 'dim')}")


def _help(words):
    if not words:
        show_help()
    elif words[0] == "all":
        show_all()
    elif words[0] in COMMANDS:
        COMMANDS[words[0]].parser.print_help()
    else:
        raise _unknown(words[0])


def _unknown(word):
    near = ui.nearest(word, COMMANDS)
    return Fail(f"there is no command '{word}'", f"did you mean hutch {near}?" if near else "hutch help lists them", code=2)


def _command_word(argv):
    """The first word that is not an option of `hutch` itself."""
    skip = False
    for word in argv:
        if skip:
            skip = False
        elif word in ("--base-dir", "--max-sessions"):
            skip = True
        elif not word.startswith("-"):
            return word
    return None


def _run(args):
    if args.func in _POOL_COMMANDS:
        asyncio.run(_with_pool(args))
    elif inspect.iscoroutinefunction(args.func):
        asyncio.run(args.func(args))
    else:
        args.func(args)


async def _with_pool(args):
    from .pool import Pool
    async with Pool(base_dir=args.base_dir, max_sessions=args.max_sessions) as pool:
        await args.func(pool, args)


def _explain(e):
    """One line for any failure. A mistake in Hutch itself says so."""
    if isinstance(e, Fail):
        return e
    text = str(e.args[0]) if isinstance(e, KeyError) and e.args else str(e)
    line = text.splitlines()[0] if text else type(e).__name__
    if isinstance(e, (TypeError, AttributeError, NameError, IndexError, AssertionError)):
        return Fail(f"something went wrong inside Hutch: {type(e).__name__}: {line}",
                    f"run it again with HUTCH_DEBUG=1 and report it at {ISSUES}")
    return Fail(line)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    ui.prepare_streams()
    ui.configure(colour=False if "--no-color" in argv else None)
    try:
        parser = build_parser()
        word = _command_word(argv)
        if word == "help" or (word is None and ({"-h", "--help"} & set(argv) or not argv)):
            _help([w for w in argv[argv.index("help") + 1:] if not w.startswith("-")] if word else [])
            return
        if word is not None and word not in COMMANDS:
            raise _unknown(word)
        args, unknown = parser.parse_known_args(argv)
        if unknown:
            known = COMMANDS[word].parser._option_string_actions if word else ()
            near = ui.nearest(unknown[0].partition("=")[0], known)
            raise Fail(f"hutch {word or ''} doesn't know {unknown[0]}".replace("  ", " "),
                       f"did you mean {near}?" if near else f"hutch help {word or ''}".strip() + " explains it", code=2)
        if not args.command:
            show_help()
            return
        ui.configure(colour=False if getattr(args, "no_color", False) else None,
                     is_quiet=getattr(args, "quiet", False), yes=getattr(args, "yes", False))
        _run(args)
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        # the reader (head, less) has seen enough; keep Python from complaining when it flushes at exit
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)
    except Exception as e:
        if os.environ.get("HUTCH_DEBUG"):
            raise
        failure = _explain(e)
        ui.error(failure)
        sys.exit(failure.code)


if __name__ == "__main__":
    main()
