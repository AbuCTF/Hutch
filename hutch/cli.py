import argparse
import asyncio
import contextlib
import json
import os
import re
import shutil
import sys
import time

from . import __version__, browser
from . import selftest as _selftest
from .driver import DRIVERS
from .pool import _DEFAULT_BASE_DIR, Pool
from .session import ProxyConfig, Session

_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
_CAIDO_DEFAULT_PORT = 8080


def _validate_name(name):
    if not name or not _NAME_RE.match(name):
        raise SystemExit(
            f"hutch: invalid session name '{name}', use letters, digits, '-', '_' or '.'"
        )
    return name


def _parse_tag(value):
    if "=" not in value:
        raise SystemExit(f"hutch: invalid tag '{value}', expected key=value")
    k, _, v = value.partition("=")
    return k, v


def _resolve_proxy(args):
    if getattr(args, "caido", None) is not None:
        port = args.caido
        if getattr(args, "proxy", None) and not args.proxy.endswith(f":{port}"):
            raise SystemExit("hutch: --caido and --proxy are mutually exclusive")
        args.proxy = f"http://127.0.0.1:{port}"
        args.ignore_https_errors = True
    proxy = ProxyConfig(server=args.proxy, bypass=getattr(args, "bypass", None)) if getattr(args, "proxy", None) else None
    return proxy


def _base_dir(args):
    return args.base_dir or _DEFAULT_BASE_DIR


def _profiles(args):
    base = _base_dir(args)
    if not os.path.isdir(base):
        return {}
    out = {}
    for name in sorted(os.listdir(base)):
        d = os.path.join(base, name)
        if os.path.isfile(os.path.join(d, "hutch_meta.json")):
            try:
                out[name] = Session.from_profile_dir(d)
            except Exception:
                continue
    return out


def _load(args, name, *, create=False):
    """Load a profile, creating it (no browser launch) when allowed."""
    _validate_name(name)
    sessions = _profiles(args)
    if name in sessions:
        s = sessions[name]
        changed = False
        if getattr(args, "browser", None) and args.browser != s.browser:
            if not getattr(args, "force", False):
                raise SystemExit(
                    f"hutch: {name} uses {s.browser}, switching can corrupt the profile. "
                    "Use --force or hutch clone")
            s.browser, changed = args.browser, True
        if getattr(args, "proxy", None) or getattr(args, "caido", None) is not None:
            s.proxy = _resolve_proxy(args)
            s.ignore_https_errors = s.ignore_https_errors or args.ignore_https_errors
            changed = True
        if getattr(args, "block_private", None) is not None and args.block_private != s.block_private:
            s.block_private, changed = args.block_private, True
        if getattr(args, "driver", None) and args.driver != s.driver:
            s.driver, changed = args.driver, True
        if getattr(args, "nav_timeout", None) and args.nav_timeout != s.nav_timeout:
            s.nav_timeout, changed = args.nav_timeout, True
        if getattr(args, "humanize", None) is not None and args.humanize != s.humanize:
            s.humanize, changed = args.humanize, True
        if getattr(args, "observe_responses", None) is not None \
                and args.observe_responses != s.observe_responses:
            s.observe_responses, changed = args.observe_responses, True
        if getattr(args, "effects", None) and args.effects != s.effects:
            s.effects, changed = args.effects, True
        if getattr(args, "auto_clear", None) is not None and args.auto_clear != s.auto_clear:
            s.auto_clear, changed = args.auto_clear, True
        if changed:
            s._save_meta()
        return s
    if not create:
        raise SystemExit(f"hutch: no session named '{name}'")
    tags = {}
    for t in getattr(args, "tag", None) or []:
        k, v = _parse_tag(t)
        tags[k] = v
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
    print(f"created: {name}")
    return s


def _launch(s, *, headless=None, url=None, debug=True):
    if headless is not None and headless != s.headless:
        s.headless = headless
        s._save_meta()
    kw = s.spawn_options()
    try:
        return browser.spawn(s.profile_dir, debug=debug, url=url, **kw)
    except browser.BrowserError as e:
        raise SystemExit(f"hutch: {e}")


async def _open_tab(st, url):
    await browser.cdp_call(st["ws"], "Target.createTarget", {"url": url or "about:blank"})


def _mode(st):
    if st.get("headless") is None:
        return "?"
    return "headless" if st["headless"] else "headed"


async def cmd_browse(_pool, args):
    s = _load(args, args.name, create=True)
    st = browser.status(s.profile_dir)
    if st:
        if not st["ws"]:
            raise SystemExit(f"hutch: {s.name} is open in login mode, close that window first")
        if args.url:
            await _open_tab(st, args.url)
            print(f"{s.name}: opened {args.url}")
        else:
            print(f"{s.name}: already running {_mode(st)}")
        return
    st = _launch(s, headless=args.headless, url=args.url)
    where = "" if st.get("headless") else os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") or ""
    print(f"{s.name}: running {_mode(st)}{f' on display {where}' if where else ''}, pid {st['pid']}")
    if args.wait:
        await browser.wait_exit(s.profile_dir, st["pid"], timeout=float("inf"))


async def cmd_login(_pool, args):
    s = _load(args, args.name, create=True)
    if browser.status(s.profile_dir):
        raise SystemExit(f"hutch: {s.name} is running, stop it first")
    st = _launch(s, headless=False, url=args.url, debug=False)
    print(f"{s.name}: sign in, then close the window to save")
    try:
        st["process"].wait()
    except KeyboardInterrupt:
        st["process"].terminate()
        st["process"].wait()
    print(f"saved: {s.name}")


async def cmd_stop(_pool, args):
    names = list(_profiles(args)) if args.all else [args.name]
    if not args.all and not args.name:
        raise SystemExit("hutch: give a session name or --all")
    stopped = 0
    for name in names:
        s = _load(args, name)
        if await browser.stop(s.profile_dir):
            stopped += 1
            print(f"stopped: {name}")
    if not stopped:
        print("nothing running")


async def cmd_ps(_pool, args):
    rows = []
    for name, s in _profiles(args).items():
        st = browser.status(s.profile_dir)
        if st:
            mem = browser.memory_mb(st["pid"])
            rows.append((name, str(st["pid"] or "?"), _mode(st), s.browser,
                         str(st["port"] or "-"), f"{mem} MB" if mem is not None else "?"))
    if not rows:
        print("no running browsers")
        return
    fmt = "{:<20} {:<8} {:<9} {:<9} {:<7} {}"
    print(fmt.format("NAME", "PID", "MODE", "BROWSER", "PORT", "MEMORY"))
    for r in rows:
        print(fmt.format(_truncate(r[0], 20), *r[1:]))
    from . import handoff
    for name, s in _profiles(args).items():
        waiting = handoff.live_request(s.profile_dir)
        if waiting:
            print(f"\n{name} is waiting for a person ({waiting.get('reason')}): {waiting.get('how')}")


async def _switch_mode(args, headless):
    s = _load(args, args.name)
    st = browser.status(s.profile_dir)
    if st and not st["ws"]:
        raise SystemExit(f"hutch: {s.name} is open in login mode, close that window first")
    if st and st.get("headless") == headless:
        print(f"{s.name}: already {_mode(st)}")
        return
    if st:
        await browser.stop(s.profile_dir)
    st = _launch(s, headless=headless)
    print(f"{s.name}: running {_mode(st)}, pid {st['pid']}")


async def cmd_headed(_pool, args):
    await _switch_mode(args, False)


async def cmd_headless(_pool, args):
    await _switch_mode(args, True)


async def cmd_clone(_pool, args):
    src = _load(args, args.src)
    _validate_name(args.dst)
    dst_dir = os.path.join(_base_dir(args), args.dst)
    try:
        browser.clone_profile(src.profile_dir, dst_dir)
    except browser.BrowserError as e:
        raise SystemExit(f"hutch: {e}")
    s = Session.from_profile_dir(dst_dir)
    s.name = args.dst
    s._save_meta()
    print(f"cloned: {args.src} -> {args.dst}")


async def cmd_resume(_pool, args):
    from . import handoff
    s = _load(args, args.name)
    waiting = handoff.live_request(s.profile_dir)
    if not waiting:
        print(f"{s.name}: not waiting for a person")
        return
    handoff.request_resume(s.profile_dir)
    print(f"{s.name}: resuming ({waiting.get('reason')})")


async def cmd_profile(_pool, args):
    if args.action == "export":
        s = _load(args, args.name)
        path = os.path.abspath(args.file)
        try:
            browser.export_profile(s.profile_dir, path)
        except browser.BrowserError as e:
            raise SystemExit(f"hutch: {e}")
        print(f"exported: {s.name} -> {path}")
        print("it holds that profile's sign-ins: keep it private")
        return
    path = os.path.abspath(args.file)
    if not os.path.isfile(path):
        raise SystemExit(f"hutch: no such file: {args.file}")
    import tempfile
    base = _base_dir(args)
    os.makedirs(base, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".import-", dir=base)
    try:
        unpacked = os.path.join(staging, "profile")
        try:
            browser.import_profile(path, unpacked)
        except browser.BrowserError as e:
            raise SystemExit(f"hutch: {e}")
        s = Session.from_profile_dir(unpacked)
        name = _validate_name(args.name or s.name)
        dst = os.path.join(base, name)
        if os.path.exists(dst):
            raise SystemExit(f"hutch: {name} exists, give another name: hutch profile import FILE NAME")
        os.replace(unpacked, dst)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    s = Session.from_profile_dir(dst)
    s.name = name
    s._save_meta()
    print(f"imported: {path} -> {name}")


async def cmd_tabs(_pool, args):
    if args.name in _profiles(args):
        st = browser.status(_load(args, args.name).profile_dir)
        ws = st and st["ws"]
    else:
        try:
            ws = browser.resolve_endpoint(args.name)
        except browser.BrowserError as e:
            raise SystemExit(f"hutch: {e}")
    if not ws:
        raise SystemExit(f"hutch: {args.name} is not running")
    pages = await _page_targets(ws)
    held = _holders(_load(args, args.name).profile_dir) if args.name in _profiles(args) else {}
    if args.close:
        if bad := [i for i in args.close if not 0 <= i < len(pages)]:
            raise SystemExit(f"hutch: no tab {bad[0]} (there are {len(pages)})")
        for i in sorted(set(args.close)):
            await browser.cdp_call(ws, "Target.closeTarget", {"targetId": pages[i]["targetId"]})
            print(f"closed [{i}] {pages[i]['url']}")
        return
    for i, t in enumerate(pages):
        lease = held.get(t["targetId"])
        by = f"  (agent: {lease.get('session')}, pid {lease.get('pid')})" if lease else ""
        print(f"[{i}] {_truncate(t.get('title') or '-', 40):<40} {t['url']}{by}")
    if not pages:
        print("no tabs")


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
        raise SystemExit(f"hutch: {s.name} is not running")
    pages = await _page_targets(ws)
    if tab != "agent":
        if not tab.isdigit() or int(tab) >= len(pages):
            raise SystemExit(f"hutch: no tab {tab} (there are {len(pages)}; see hutch tabs {s.name})")
        return pages[int(tab)]["targetId"]
    open_ids = [t["targetId"] for t in pages]
    held = [tid for tid, lease in _holders(s.profile_dir).items() if tid in open_ids and lease.get("owner") != s._owner]
    if len(held) != 1:
        raise SystemExit(f"hutch: {'no agent holds a tab' if not held else 'several agents hold tabs'} on {s.name}; "
                         f"pick one by number from hutch tabs {s.name}")
    return held[0]


async def cmd_attach(_pool, args):
    try:
        ws = browser.resolve_endpoint(args.target)
    except browser.BrowserError as e:
        raise SystemExit(f"hutch: {e}")
    targets = (await browser.cdp_call(ws, "Target.getTargets"))["targetInfos"]
    pages = [t for t in targets if t["type"] == "page"]
    print(f"{args.target}: {len(pages)} tabs, {ws}")
    if args.name:
        _validate_name(args.name)
        Session(args.name, os.path.join(_base_dir(args), args.name), endpoint=args.target)
        print(f"registered: {args.name}")


async def cmd_create(_pool, args):
    s = _load(args, args.name, create=True)
    if s.proxy:
        label = "caido" if getattr(args, "caido", None) is not None else "proxy"
        print(f"  {label}: {s.proxy.server}")
    if args.url or args.headed:
        st = _launch(s, headless=not args.headed, url=args.url)
        print(f"  running: {_mode(st)} pid {st['pid']}")


def _truncate(s, width):
    if len(s) <= width:
        return s
    return s[:width - 1] + "…"


async def cmd_list(_pool, args):
    sessions = _profiles(args)
    rows = []
    for name, s in sessions.items():
        st = None if s.endpoint else browser.status(s.profile_dir)
        if args.alive and not st:
            continue
        rows.append((name, _mode(st) if st else "stopped", s.browser if not s.endpoint else "external",
                     s.proxy.server if s.proxy else "direct", s.driver))
    if not rows:
        print("no sessions")
        return
    fmt = "{:<20} {:<9} {:<9} {:<20} {}"
    print(fmt.format("NAME", "STATUS", "BROWSER", "PROXY", "IDENTITY"))
    for r in rows:
        print(fmt.format(_truncate(r[0], 20), r[1], r[2], _truncate(r[3], 20), r[4]))


async def cmd_status(_pool, args):
    s = _load(args, args.name)
    info = s.status()
    st = None if s.endpoint else browser.status(s.profile_dir)
    if st:
        info.update(alive=True, pid=st["pid"], port=st["port"], headless=st.get("headless"),
                    memory_mb=browser.memory_mb(st["pid"]))
        if info["state"] == "hibernated":
            info["state"] = "active"  # running, just not connected to this process
    info.pop("owned", None)
    print(json.dumps(info, indent=2))


async def cmd_open(_pool, args):
    args.headless = False
    args.wait = False
    await cmd_browse(None, args)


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


async def cmd_call(pool, args):
    from . import commands
    if args.name == "help" or args.cmd in (None, "help"):
        for row in commands.describe(args.cmd if args.cmd not in (None, "help") else None):
            print(f"{row['signature']}  {row['doc']}".rstrip())
        return
    known = commands.parameters(args.cmd)
    positional, kw = [], {}
    for token in args.args:
        key, eq, value = token.partition("=")
        if eq and key.endswith(":") and key[:-1] in known:
            kw[key[:-1]] = json.loads(value)
        elif eq and key in known:
            kw[key] = _arg(value)
        else:
            positional.append(_pos_arg(token))
    from . import daemon
    handled, result = False, None
    if daemon.enabled():
        verdict, value = await daemon.call(args.base_dir, args.name, args.cmd, kw, positional, tab=args.tab)
        if verdict == "ok":
            result, handled = value, True
        elif verdict == "error":
            raise RuntimeError(str(value))  # a real command error -- surface it like the direct path
        # "fallback" -> the daemon was unreachable (already logged); run this call in-process
    if not handled:
        s = _load(args, args.name)
        if not s.endpoint and not browser.status(s.profile_dir):
            _launch(s, headless=True)
        s = await pool.get(args.name, launch=True)
        if args.tab is not None:
            await s.use_tab(await _tab_target(s, args.tab))
        result = await commands.call(s, args.cmd, kw, positional)
    if isinstance(result, dict) and "dom" in result:
        print(f"{result.get('url', '')}  {result.get('title', '')}")
        if result.get("changes") is not None:
            print(result["changes"] or "no changes")
        elif result.get("dom"):
            print(result["dom"])
    elif isinstance(result, str):
        print(result)
    elif result is not None:
        print(json.dumps(result, indent=2))


async def cmd_secret(_pool, args):
    from . import secrets
    try:
        if args.action == "set":
            if not args.name:
                raise SystemExit("hutch: give a secret name")
            if sys.stdin.isatty():
                import getpass
                prompt = "otpauth:// uri or base32 secret" if args.totp else args.name
                value = getpass.getpass(f"{prompt}: ")
            else:
                value = sys.stdin.read().strip()
            if not value:
                raise SystemExit("hutch: empty value")
            if args.totp:
                secrets.set_totp(args.name, value, args.domain)
                code, left = secrets.code(args.name)
                print(f"saved: {args.name}, current code {code} ({left}s)")
            else:
                secrets.set_secret(args.name, value, args.domain)
                print(f"saved: {args.name}")
        elif args.action == "import":
            if not args.name or not args.map:
                raise SystemExit("hutch: give the json file and --map field=name[:totp]")
            mapping = dict(m.split("=", 1) for m in args.map)
            stored = secrets.import_json(args.name, mapping, key=args.key, domains=args.domain)
            print("saved: " + ", ".join(stored))
        elif args.action == "code":
            code, left = secrets.code(args.name)
            print(f"{code}  {left}s")
        elif args.action == "rm":
            secrets.remove(args.name)
            print(f"removed: {args.name}")
        else:
            rows = secrets.listing()
            for r in rows:
                kind = "totp " if r["kind"] == "totp" else ""
                print(f"{r['name']:<24} {kind}{', '.join(r['domains']) or 'any site'}")
            if not rows:
                print("no secrets")
    except secrets.SecretError as e:
        raise SystemExit(f"hutch: {e}")


async def cmd_config(_pool, args):
    from . import config
    if args.action == "set":
        if not args.key:
            raise SystemExit("hutch: give a config key")
        value = args.value if args.value is not None else sys.stdin.read().strip()
        if not value:
            raise SystemExit("hutch: empty value")
        config.set(args.key, value)
        print(f"set: {args.key}")
    elif args.action == "unset":
        if not args.key:
            raise SystemExit("hutch: give a config key")
        config.unset(args.key)
        print(f"unset: {args.key}")
    elif args.action == "get" and args.key:
        value = config.get(args.key)
        print(value if value is not None else "")
    else:
        rows = config.data()
        for k, v in sorted(rows.items()):
            print(f"{k} = {v}")
        if not rows:
            print("no config")


def _running(args, headless):
    s = _load(args, args.name)
    st = s.endpoint or browser.status(s.profile_dir)
    if st and not s.endpoint and not st["ws"]:
        raise SystemExit(f"hutch: {s.name} is open in login mode, close that window first")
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
            raise SystemExit(f"hutch: no caido request {args.caido}")
        request = authz.parse_raw(raw, "https" if found.get("isTls", True) else "http")
    elif args.url:
        headers = dict(h.split(":", 1) for h in args.header)
        request = {"method": args.method.upper(), "url": args.url,
                   "headers": {k.strip(): v.strip() for k, v in headers.items()}, "body": args.data}
    else:
        raise SystemExit("hutch: give --url or --caido")
    for name in [args.owner] + args.identities:
        _running(argparse.Namespace(**{**vars(args), "name": name}), headless=True)
    report = await pool.authz(args.owner, args.identities, request,
                              anonymous=not args.no_anon, unsafe=args.unsafe)
    print(json.dumps(report, indent=2) if args.json else authz.format_reports([report]))


async def cmd_auth(pool, args):
    if args.find:
        if not args.name:
            raise SystemExit("hutch: give a session name")
        _running(args, headless=True)
        s = await pool.get(args.name, launch=True)
        found = await s.find_probe()
        if not found:
            raise SystemExit(f"hutch: no probe found in {args.name}'s traffic, browse while logged in first")
        print(f"{s.name}: probe {found['probe']}, {found['why']}")
        return
    if args.probe:
        s = _load(args, args.name)
        s.set_auth(args.probe, expect=args.expect)
        print(f"{s.name}: probe {args.probe}")
        return
    names = [args.name] if args.name else [n for n, s in _profiles(args).items() if s.auth]
    if not names:
        print("no login probes, set one: hutch auth <name> --probe URL")
        return
    rows = []
    for name in names:
        s = _load(args, name)
        if not s.auth:
            raise SystemExit(f"hutch: no login probe for {name}, set one with --probe")
        if args.name or browser.status(s.profile_dir):
            if args.name:
                _running(args, headless=True)
            s = await pool.get(name, launch=True)
            result = await s.auth_check()
            if result.get("relogin"):
                ok = result["relogin"]["ok"]
                result["reason"] += ", relogged in" if ok else f", relogin failed: {result['relogin']['error']}"
        else:
            result = s.auth.get("last") or {"state": "unknown", "reason": "not running", "at": None}
        ago = f"{int(time.time() - result['at'])}s ago" if result.get("at") else "-"
        rows.append((name, result["state"], ago, result["reason"]))
    fmt = "{:<20} {:<8} {:<10} {}"
    print(fmt.format("NAME", "LOGIN", "CHECKED", "DETAIL"))
    for r in rows:
        print(fmt.format(_truncate(r[0], 20), *r[1:]))


async def cmd_screenshot(pool, args):
    s = await pool.get(args.name, launch=True)
    if args.url:
        page = await s.new_page()
        await page.goto(args.url)
    elif not s._active_page():
        raise SystemExit(f"hutch: {args.name} has no drivable tab to shoot; pass --url, or see "
                         f"`hutch tabs {args.name}` (prune stray tabs with `hutch call {args.name} close_other_tabs`)")
    await s.screenshot(path=args.output, full_page=args.full_page,
                       mask_secrets=not args.reveal_secrets)
    print(f"saved: {args.output}")


async def cmd_close(_pool, args):
    args.all = False
    await cmd_stop(None, args)


async def cmd_destroy(_pool, args):
    s = _load(args, args.name)
    if not s.endpoint and browser.status(s.profile_dir):
        await browser.stop(s.profile_dir)
    shutil.rmtree(s.profile_dir)
    print(f"destroyed: {args.name}")


async def cmd_gc(_pool, args):
    from . import gc
    from .artifacts import _DEFAULT_ARTIFACTS_DIR
    gc.run(_base_dir(args), _DEFAULT_ARTIFACTS_DIR, days=args.days, caches=args.caches,
           dry_run=args.dry_run)


async def cmd_selftest(_pool, args):
    await _selftest.main(args)


async def cmd_doctor(_pool, args):
    from . import doctor
    sys.exit(doctor.run(_base_dir(args)))


async def cmd_caido(_pool, args):
    from .caido import CaidoClient, CaidoConfig, CaidoError
    sub = args.caido_sub
    if not sub:
        print("usage: hutch caido <subcommand>")
        print("subcommands: status, projects, scopes, history, findings, scope-check")
        return
    port = getattr(args, "port", _CAIDO_DEFAULT_PORT) or _CAIDO_DEFAULT_PORT
    config = CaidoConfig(url=f"http://127.0.0.1:{port}")
    try:
        async with CaidoClient(config) as caido:

            if sub == "status":
                info = await caido.instance_info()
                projects = await caido.list_projects()
                scopes = await caido.list_scopes()
                print(f"caido: {info.get('version', '?')} ({info.get('platform', '?')})")
                print(f"  url: {config.url}")
                print(f"  projects: {len(projects)}/2")
                for p in projects:
                    print(f"    {p['name']} ({p.get('status', '?')})")
                print(f"  scopes: {len(scopes)}")
                for s in scopes:
                    print(f"    {s['name']}: {', '.join(s.get('allowlist', []))}")

            elif sub == "projects":
                projects = await caido.list_projects()
                if not projects:
                    print("no projects")
                    return
                for p in projects:
                    size = p.get("size", 0)
                    size_mb = f"{size / 1024 / 1024:.1f}MB" if size else "?"
                    print(f"  {p['name']}  {p.get('status', '?')}  {size_mb}")

            elif sub == "scopes":
                scopes = await caido.list_scopes()
                if not scopes:
                    print("no scopes")
                    return
                for s in scopes:
                    allow = ", ".join(s.get("allowlist", []))
                    deny = ", ".join(s.get("denylist", []))
                    print(f"  {s['name']}")
                    print(f"    allow: {allow or '(none)'}")
                    if deny:
                        print(f"    deny:  {deny}")

            elif sub == "history":
                httpql = args.filter or None
                result = await caido.list_requests(httpql=httpql, first=args.count)
                if not result["items"]:
                    print("no requests")
                    return
                fmt = "{:<6} {:<6} {:<30} {:<40} {}"
                print(fmt.format("ID", "CODE", "HOST", "PATH", "METHOD"))
                for r in result["items"]:
                    code = str(r.get("response", {}).get("statusCode", "")) if r.get("response") else ""
                    print(fmt.format(
                        str(r["id"])[:6],
                        code,
                        r["host"][:30],
                        r["path"][:40],
                        r["method"],
                    ))

            elif sub == "findings":
                findings = await caido.list_findings()
                if not findings:
                    print("no findings")
                    return
                for f in findings:
                    req = f.get("request", {})
                    print(f"  [{f['id'][:8]}] {f['title']}")
                    print(f"    {req.get('method', '?')} {req.get('host', '?')}{req.get('path', '?')}")
                    print(f"    reporter: {f.get('reporter', '?')}")

            elif sub == "scope-check":
                result = await caido.is_in_scope(args.url)
                print(f"{'in scope' if result else 'OUT OF SCOPE'}: {args.url}")

            else:
                print(f"hutch caido: unknown subcommand '{sub}'")

    except CaidoError as e:
        print(f"hutch caido: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        if "Cannot connect" in str(e) or "Connection refused" in str(e):
            print(f"hutch caido: cannot connect to Caido at {config.url}", file=sys.stderr)
            print(f"  is Caido running?", file=sys.stderr)
            sys.exit(1)
        raise


async def cmd_mcp(_pool, _args):
    from .mcp import main as mcp_main
    mcp_main()


async def cmd_daemon(_pool, args):
    from . import daemon
    await daemon.serve(base_dir=args.base_dir)


async def cmd_models(_pool, args):
    try:
        from .vision import embed
    except ImportError:
        print("hutch: the vision extra is needed first -- pip install 'hutch[vision]'", file=sys.stderr)
        sys.exit(1)
    if args.action == "status":
        print("ready" if embed.ready() else "not pulled (run: hutch models pull)")
        return
    for path in embed.pull():   # HF-pinned, sha256-verified, into ~/.cache/hutch/models
        print(path)


async def cmd_mcp_install(_pool, args):
    from . import clients
    if args.list:
        for name in clients.detect():
            print(name)
        return
    targets = list(args.client or [])
    if args.all:
        targets = clients.detect()
    if not targets:
        detected = clients.detect()
        print("detected: " + (", ".join(detected) or "none"))
        print("run: hutch mcp install --all   (or --client " + "|".join(clients.CLIENTS) + ")")
        return
    rc = 0
    for name in targets:
        try:
            print(clients.install(name, dry_run=args.dry_run))
        except clients.ClientError as e:
            print(f"hutch: {name}: {e}", file=sys.stderr)
            rc = 1
    if rc:
        sys.exit(rc)


async def _run(args):
    if args.command in ("mcp", "caido", "daemon") or args.command not in _POOL_COMMANDS:
        await args.func(None, args)
        return
    try:
        async with Pool(base_dir=args.base_dir, max_sessions=args.max_sessions) as pool:
            await args.func(pool, args)
    except Exception as e:
        message = e.args[0] if isinstance(e, KeyError) and e.args else str(e)
        print(f"hutch: {message.splitlines()[0] if message else type(e).__name__}", file=sys.stderr)
        sys.exit(1)


_POOL_COMMANDS = {"screenshot", "call", "authz", "auth"}


def main():
    class _Parser(argparse.ArgumentParser):
        def error(self, message):
            if "invalid choice" in message:
                cmd = message.split("'")[1] if "'" in message else ""
                self.exit(1, f"hutch: unknown command '{cmd}'\n"
                             f"run 'hutch --help' for usage\n")
            super().error(message)

    p = _Parser(
        prog="hutch",
        usage="hutch [options] <command> [<args>]",
        description="real Chrome, driven: persistent profiles, MCP, CLI and Python API",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "browser:\n"
            "  browse <name> [url]   open a persistent browser\n"
            "  login <name> [url]    sign in to Google or SSO\n"
            "  headed <name>         show a headless browser\n"
            "  headless <name>       hide a browser\n"
            "  call <name> <cmd> ... run any session command: hutch call help\n"
            "  authz <owner> <as...> replay a request as other accounts and logged out\n"
            "  auth [name]           is each identity still logged in\n"
            "  secret set|list|rm|code  values agents type as {{name}} but never see, totp codes\n"
            "  tabs <name|target>    list open tabs (--close N ... closes them)\n"
            "  ps                    running browsers and memory\n"
            "  stop <name>|--all     close a browser, keep the profile\n"
            "  clone <src> <dst>     copy a profile with its logins\n"
            "  profile export|import carry a profile to another machine as a .tar.gz\n"
            "  resume <name>         a person is done: let a waiting session carry on\n"
            "  attach <target>       connect to your chrome, brave or edge\n"
            "\n"
            "sessions:\n"
            "  create          create a session\n"
            "  list            list sessions\n"
            "  status          show session details\n"
            "  open            open a URL in a session\n"
            "  drive           browse and wait until the window closes\n"
            "  screenshot      take a screenshot\n"
            "  close           same as stop\n"
            "  destroy         stop and delete a profile\n"
            "  doctor          check browsers, libraries, display and networking\n"
            "  gc              free disk: old artifacts, downloads, stale state, --caches\n"
            "  selftest        a fresh profile through bot detectors and challenge demos\n"
            "\n"
            "mcp:\n"
            "  mcp             start MCP server over stdio\n"
            "  mcp install     wire hutch into an agent client (claude|codex|cursor|vscode)\n"
            "\n"
            "caido:\n"
            "  caido status    show caido connection info\n"
            "  caido projects  list caido projects\n"
            "  caido scopes    list scope definitions\n"
            "  caido history   query captured requests\n"
            "  caido findings  list findings\n"
            "  caido scope-check <url>  check if URL is in scope"
        ),
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--base-dir", default=None, metavar="DIR",
                   help="profile directory, default ~/.hutch/profiles")
    p.add_argument("--max-sessions", type=int, default=5, metavar="N",
                   help="max concurrent sessions, default 5")

    sub = p.add_subparsers(dest="command")
    for g in p._action_groups:
        for a in g._group_actions:
            if isinstance(a, argparse._SubParsersAction):
                a.help = argparse.SUPPRESS

    def _sub(name, **kw):
        return sub.add_parser(name, prog=f"hutch {name}", **kw)

    def _common(c, *, tags=False):
        c.add_argument("--browser", metavar="NAME",
                       help="chrome (default), chromium, brave, edge or a binary path")
        c.add_argument("--force", action="store_true", help="allow changing a profile's browser")
        c.add_argument("--proxy", metavar="URL", help="proxy server (http/socks5)")
        c.add_argument("--caido", type=int, nargs="?", const=_CAIDO_DEFAULT_PORT,
                       metavar="PORT", help="route through Caido, default port 8080")
        c.add_argument("--bypass", metavar="HOSTS", help="proxy bypass list")
        c.add_argument("--ignore-https-errors", action="store_true", help="ignore TLS errors")
        c.add_argument("--block-private", action=argparse.BooleanOptionalAction, default=None,
                       help="refuse requests to loopback, private and other internal addresses through a local "
                            "guard proxy; --no-block-private turns it off (sticks to the profile)")
        c.add_argument("--driver", choices=DRIVERS,
                       help="automation driver; patchright (default) leaves no CDP traces for bot "
                            "detectors (sticks to the profile)")
        c.add_argument("--nav-timeout", type=int, metavar="MS",
                       help="how long a navigation waits for the page to load, default 60000 "
                            "(sticks to the profile)")
        c.add_argument("--humanize", action=argparse.BooleanOptionalAction, default=None,
                       help="move, click, type and scroll with a person's timing; --no-humanize turns it off "
                            "(sticks to the profile)")
        c.add_argument("--observe-responses", metavar="PROGRAM_ID",
                       help="send observed text responses to the configured hook for this program")
        c.add_argument("--effects", choices=("standard", "full"),
                       help="action effects detail; full also compares storage (sticks to the profile)")
        c.add_argument("--auto-clear", action=argparse.BooleanOptionalAction, default=None,
                       help="after each action, clear a challenge that appears, or pause the session for a "
                            "person; --no-auto-clear turns it off (sticks to the profile)")
        if tags:
            c.add_argument("--tag", action="append", metavar="K=V", help="attach metadata tag")

    c = _sub("browse")
    c.add_argument("name", help="session name")
    c.add_argument("url", nargs="?", help="URL to open")
    c.add_argument("--headless", action="store_true", help="run without a window")
    c.add_argument("--wait", action="store_true", help="block until the browser exits")
    _common(c, tags=True)
    c.set_defaults(func=cmd_browse)

    c = _sub("login")
    c.add_argument("name", help="session name")
    c.add_argument("url", nargs="?", default="https://accounts.google.com/",
                   help="sign-in page, default Google")
    _common(c)
    c.set_defaults(func=cmd_login)

    c = _sub("headed")
    c.add_argument("name", help="session name")
    c.set_defaults(func=cmd_headed)

    c = _sub("headless")
    c.add_argument("name", help="session name")
    c.set_defaults(func=cmd_headless)

    c = _sub("stop")
    c.add_argument("name", nargs="?", help="session name")
    c.add_argument("--all", action="store_true", help="stop every running browser")
    c.set_defaults(func=cmd_stop)

    c = _sub("ps")
    c.set_defaults(func=cmd_ps)

    c = _sub("tabs")
    c.add_argument("name", help="session name or attach target (brave, chrome, edge, port)")
    c.add_argument("--close", type=int, nargs="+", metavar="N", help="close these tabs (numbers as listed)")
    c.set_defaults(func=cmd_tabs)

    c = _sub("secret")
    c.add_argument("action", choices=["set", "list", "rm", "code", "import"])
    c.add_argument("name", nargs="?", help="secret name, typed as {{name}}; for import, the json file")
    c.add_argument("--domain", action="append", metavar="HOST", help="only type it on this site, repeatable")
    c.add_argument("--totp", action="store_true", help="an authenticator secret; {{name}} types the current code")
    c.add_argument("--key", help="import: the object inside the file, e.g. example")
    c.add_argument("--map", action="append", metavar="FIELD=NAME[:totp]", help="import: field to secret, repeatable")
    c.set_defaults(func=cmd_secret)

    c = _sub("config")
    c.add_argument("action", nargs="?", choices=["set", "get", "unset", "list"], default="list")
    c.add_argument("key", nargs="?", help="config key, e.g. solver")
    c.add_argument("value", nargs="?", help="value for set; omit to read it from stdin")
    c.set_defaults(func=cmd_config)

    c = _sub("auth")
    c.add_argument("name", nargs="?", help="session; omit to check every running one with a probe")
    c.add_argument("--probe", metavar="URL", help="a url only a logged-in user gets, e.g. /api/me")
    c.add_argument("--expect", metavar="TEXT", help="text the probe answer must contain")
    c.add_argument("--find", action="store_true", help="pick a probe from this session's captured traffic")
    c.set_defaults(func=cmd_auth)

    c = _sub("authz")
    c.add_argument("owner", help="session the request belongs to")
    c.add_argument("identities", nargs="*", help="other logged-in sessions to replay it as")
    c.add_argument("--url", help="request url")
    c.add_argument("-X", "--method", default="GET")
    c.add_argument("-H", "--header", action="append", default=[], metavar="'K: V'")
    c.add_argument("-d", "--data", help="request body")
    c.add_argument("--caido", metavar="ID", help="replay this request from caido history")
    c.add_argument("--no-anon", action="store_true", help="skip the logged-out replay")
    c.add_argument("--unsafe", action="store_true", help="allow methods that change state")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_authz)

    c = _sub("call")
    c.add_argument("name", help="session name, or help")
    c.add_argument("--tab", help="drive this tab: its number in hutch tabs, or 'agent' for the tab another agent "
                                 "(an MCP server) holds; put it before the command")
    c.add_argument("cmd", nargs="?", help="command, or help")
    c.add_argument("args", nargs=argparse.REMAINDER, help="values, key=value strings, key:=json")
    c.set_defaults(func=cmd_call)

    c = _sub("daemon", help="run the opt-in session daemon (HUTCH_DAEMON=1 routes hutch call through it)")
    c.set_defaults(func=cmd_daemon)

    c = _sub("models", help="fetch the local vision models for the hCaptcha solver (hutch models pull|status)")
    c.add_argument("action", nargs="?", default="pull", choices=["pull", "status"])
    c.set_defaults(func=cmd_models)

    c = _sub("clone")
    c.add_argument("src", help="existing session")
    c.add_argument("dst", help="new session name")
    c.set_defaults(func=cmd_clone)

    c = _sub("resume")
    c.add_argument("name", help="session waiting for a person (see hutch ps)")
    c.set_defaults(func=cmd_resume)

    c = _sub("profile")
    psub = c.add_subparsers(dest="action", required=True)
    pe = psub.add_parser("export", prog="hutch profile export",
                         help="write a profile with its logins to a .tar.gz")
    pe.add_argument("name", help="session name")
    pe.add_argument("file", help="archive to write, e.g. acct1.tar.gz")
    pi = psub.add_parser("import", prog="hutch profile import",
                         help="unpack an exported profile as a new session")
    pi.add_argument("file", help="archive from hutch profile export")
    pi.add_argument("name", nargs="?", help="session name, default the exported one")
    c.set_defaults(func=cmd_profile)

    c = _sub("attach")
    c.add_argument("target", help="chrome | brave | edge | port | http://host:port | ws://...")
    c.add_argument("--name", help="register as a session for agents")
    c.set_defaults(func=cmd_attach)

    c = _sub("create")
    c.add_argument("name", help="session name")
    c.add_argument("--headed", action="store_true", help="launch with a window now")
    c.add_argument("--url", metavar="URL", help="launch and navigate")
    _common(c, tags=True)
    c.set_defaults(func=cmd_create)

    c = _sub("list")
    c.add_argument("--alive", action="store_true", help="only show running sessions")
    c.set_defaults(func=cmd_list)

    c = _sub("status")
    c.add_argument("name", help="session name")
    c.set_defaults(func=cmd_status)

    c = _sub("open")
    c.add_argument("name", help="session name")
    c.add_argument("url", help="URL to navigate to")
    _common(c)
    c.set_defaults(func=cmd_open)

    c = _sub("drive")
    c.add_argument("name", help="session name")
    c.add_argument("--url", metavar="URL", help="navigate to URL")
    _common(c, tags=True)
    c.set_defaults(func=cmd_browse, headless=False, wait=True)

    c = _sub("screenshot")
    c.add_argument("name", help="session name")
    c.add_argument("output", nargs="?", default="screenshot.png", metavar="FILE",
                   help="output file, default screenshot.png")
    c.add_argument("--url", metavar="URL", help="navigate to URL before capturing")
    c.add_argument("--full-page", action="store_true", help="capture full scrollable page")
    c.add_argument("--reveal-secrets", action="store_true",
                   help="do not mask password/secret fields in the image (off by default)")
    c.set_defaults(func=cmd_screenshot)

    c = _sub("close")
    c.add_argument("name", help="session name")
    c.set_defaults(func=cmd_close)

    c = _sub("destroy")
    c.add_argument("name", help="session name")
    c.set_defaults(func=cmd_destroy)

    c = _sub("gc")
    c.add_argument("--days", type=float, default=30, help="remove artifacts and downloads older than this, default 30")
    c.add_argument("--caches", action="store_true", help="also clear browser caches of stopped profiles")
    c.add_argument("--dry-run", action="store_true", help="show what would be removed")
    c.set_defaults(func=cmd_gc)

    c = _sub("doctor")
    c.set_defaults(func=cmd_doctor)

    c = _sub("selftest", help="a fresh profile through bot detectors and challenge demos")
    _selftest.parser(c)
    c.set_defaults(func=cmd_selftest)

    c = _sub("mcp", help="start MCP server over stdio, or 'mcp install' to wire a client")
    c.set_defaults(func=cmd_mcp)
    mcp_sub = c.add_subparsers(dest="mcp_sub")
    mi = mcp_sub.add_parser("install", prog="hutch mcp install",
                            help="wire hutch's MCP server into an agent client")
    mi.add_argument("--client", action="append", metavar="NAME",
                    help="claude, codex, cursor, vscode or claude-desktop (repeatable)")
    mi.add_argument("--all", action="store_true", help="every detected client")
    mi.add_argument("--list", action="store_true", help="print detected clients and exit")
    mi.add_argument("--dry-run", action="store_true", help="show what would change")
    mi.set_defaults(func=cmd_mcp_install)

    c = _sub("caido", help="manage caido proxy integration")
    c.add_argument("--port", type=int, default=_CAIDO_DEFAULT_PORT,
                   help="caido port, default 8080")
    caido_sub = c.add_subparsers(dest="caido_sub")
    cs = caido_sub.add_parser("status", help="show caido connection info")
    cs = caido_sub.add_parser("projects", help="list caido projects")
    cs = caido_sub.add_parser("scopes", help="list caido scopes")
    cs = caido_sub.add_parser("history", help="query captured requests")
    cs.add_argument("--filter", metavar="HTTPQL", help="HTTPQL filter query")
    cs.add_argument("--count", type=int, default=20, help="max results, default 20")
    cs = caido_sub.add_parser("findings", help="list caido findings")
    cs = caido_sub.add_parser("scope-check", help="check if URL is in scope")
    cs.add_argument("url", help="URL to check")
    c.set_defaults(func=cmd_caido)

    args = p.parse_args()
    if not args.command:
        p.print_help()
        sys.exit(1)

    try:
        asyncio.run(_run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
