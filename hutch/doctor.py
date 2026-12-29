"""`hutch doctor`: look at everything Hutch needs, try it for real, and say how to fix what doesn't work."""

import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Literal, TypedDict

from . import __version__, browser, ui

_SYSTEMS = {"linux": "Linux", "darwin": "macOS", "win32": "Windows"}
_LABELS = {"chrome": "Google Chrome", "brave": "Brave", "edge": "Edge", "chromium": "Chromium"}


class Protocol(TypedDict):
    min: int
    max: int
    selected: int | None


class EmbeddedStatus(TypedDict):
    schema: Literal[1]
    version: str
    python: str
    driver: Literal["playwright"]
    driverVersion: str | None
    state: Literal["blocked", "unprobed"]
    code: str | None
    platform: str
    runtimeLocation: Literal["native", "wsl"]
    browserLocation: Literal["native", "wsl", "windows", "unknown"]
    mode: str
    supportedMode: bool
    prerequisites: list[str]
    blockers: list[str]
    protocol: Protocol


def embedded_status(*, browser: str | None = None, required_version: str | None = None,
                    protocol: int = 1, mode: str = "local") -> EmbeddedStatus:
    """Read-only Playwright preflight. Version pins are exact. Protocol 1 covers this API only."""
    from importlib.metadata import PackageNotFoundError, version
    from . import browser as runtime

    wsl = runtime.is_wsl()
    supported = sys.platform in _SYSTEMS and mode == "local"
    selected = 1 if type(protocol) is int and protocol == 1 else None
    result: EmbeddedStatus = {
        "schema": 1, "version": __version__, "python": sys.version.split()[0],
        "driver": "playwright", "driverVersion": None, "state": "blocked", "code": None,
        "platform": sys.platform, "runtimeLocation": "wsl" if wsl else "native",
        "browserLocation": "unknown", "mode": "local" if mode == "local" else "unsupported",
        "supportedMode": supported, "blockers": [],
        "prerequisites": ["python>=3.10", "playwright", "local_browser", "owned_profile_root"],
        "protocol": {"min": 1, "max": 1, "selected": selected},
    }

    def block(code: str) -> EmbeddedStatus:
        result["code"] = code
        result["blockers"] = [code]
        return result

    if sys.platform not in _SYSTEMS:
        return block("UNSUPPORTED_PLATFORM")
    if not supported:
        return block("UNSUPPORTED_MODE")
    if selected is None:
        return block("PROTOCOL_MISMATCH")
    if required_version is not None and required_version != __version__:
        return block("VERSION_MISMATCH")
    try:
        result["driverVersion"] = version("playwright")
    except PackageNotFoundError:
        return block("DRIVER_MISSING")
    except (OSError, ValueError):
        return block("DRIVER_UNREADABLE")
    try:
        path = runtime.find_executable(browser)
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            return block("BROWSER_NOT_EXECUTABLE")
    except runtime.UnsupportedLocation:
        result["supportedMode"] = False
        result["browserLocation"] = "windows"
        return block("BROWSER_OTHER_SIDE")
    except runtime.BrowserError:
        return block("BROWSER_MISSING")
    except (OSError, ValueError):
        return block("BROWSER_UNREADABLE")
    result["browserLocation"] = result["runtimeLocation"]
    result["state"] = "unprobed"
    return result


def open_test_page(name=None):
    """Start a browser on a throwaway profile, load a page and read it back, the way an agent does.
    Returns (seconds, name). Raises ui.Fail with the reason."""
    if name is None:
        try:
            browser.find_executable("chrome")
            name = "chrome"
        except browser.BrowserError:
            name = "chromium"
    folder = tempfile.mkdtemp(prefix="hutch-doctor-")
    started = time.monotonic()
    try:
        asyncio.run(asyncio.wait_for(_open(folder, name), 60))
    except asyncio.TimeoutError:
        raise ui.Fail("the browser started but showed no page within 60 s") from None
    except Exception as e:
        raise ui.Fail(_reason(e, folder, name)) from None
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return time.monotonic() - started, _LABELS[name]


async def _open(folder, name):
    from .pool import Pool
    async with Pool(base_dir=folder, max_sessions=1) as pool:
        session = await pool.create("doctor", headless=True, browser=name)
        page = await session.new_page()
        await page.goto("data:text/html,<title>hutch</title>")
        if await page.title() != "hutch":
            raise browser.BrowserError("the page it showed is not the one that was opened")


def _reason(e, folder, name):
    """The line of the browser's own log that says why it ended, when there is one."""
    text = str(e).splitlines()[0] if str(e) else type(e).__name__
    try:
        with open(os.path.join(folder, "doctor", "hutch_browser.log"), encoding="utf-8", errors="replace") as f:
            log = f.read()
    except OSError:
        log = ""
    if found := re.search(r"error while loading shared libraries: (\S+?):", log):
        return f"{_LABELS[name]} needs {found.group(1)}, which this system doesn't have"
    if "No usable sandbox" in log or "Running as root without --no-sandbox" in log:
        return f"{_LABELS[name]} can't start its sandbox on this system"
    return re.sub(r", see \S+$", "", text)


def _row(group, name, status, detail="", fix=None):
    return {"group": group, "name": name, "status": status, "detail": detail, "fix": fix}


def _program():
    from . import install
    how = {"installer": "from the installer", "uv": "installed with uv", "pipx": "installed with pipx",
           "checkout": "from a checkout", "pip": "installed with pip"}[install.method()]
    yield _row("Program", "Version", "ok", f"{__version__}, {how}, in {ui.path(os.path.abspath(sys.prefix))}")
    found, own = shutil.which("hutch"), os.path.join(os.path.dirname(sys.executable), "hutch" + install._EXE)
    if not found and install.method() == "installer" and install.on_path_in_new_terminals():
        yield _row("Program", "Command", "ok", "hutch, in new terminals")
    elif not found:
        yield _row("Program", "Command", "warn", "hutch is not on your PATH", "hutch setup adds it")
    elif install.method() == "installer" and os.name != "nt" and not install._same(found, own):
        yield _row("Program", "Command", "warn", f"typing hutch starts {ui.path(found)}, another program or version",
                   f"put {install.bin_dir()} first in your PATH")
    else:
        yield _row("Program", "Command", "ok", ui.path(found))
    for module, extra, why in (("patchright", "patchright", "the default driver"), ("mcp", "mcp", "the server for agents")):
        try:
            __import__(module)
        except ImportError:
            yield _row("Program", module, "warn", f"not installed, and it is {why}", f"install Hutch again with the {extra} part")


def _browsers():
    for name in ("chrome", "chromium", "brave", "edge"):
        label, default = _LABELS[name], name == browser.DEFAULT_BROWSER
        try:
            path = browser.find_executable(name)
        except browser.BrowserError as e:
            if default:
                chromium = _has("chromium")
                yield _row("Browsers", label, "warn" if chromium else "fail",
                           "not Google's own build" if "not stock" in str(e) else "not installed",
                           "hutch setup installs it" + (", or use --browser chromium" if chromium else ""))
            continue
        version = browser.browser_version(path)
        yield _row("Browsers", label, "ok", f"{version or 'found'}{', used by default' if default else ''}")


def _has(name):
    try:
        return bool(browser.find_executable(name))
    except browser.BrowserError:
        return False


def _test_page():
    if not (_has("chrome") or _has("chromium")):
        return
    try:
        seconds, name = open_test_page()
        yield _row("Browsers", "Test page", "ok", f"opened in {name} in {seconds:.1f} s")
    except ui.Fail as e:
        fix = None
        if "needs lib" in e.message:
            playwright = os.path.join(os.path.dirname(sys.executable), "playwright")
            fix = f"sudo {playwright} install-deps chromium" if shutil.which("apt-get") else "install that library with your package manager"
        elif "sandbox" in e.message:
            fix = "allow user namespaces for Chrome, or run Hutch as a normal user"
        yield _row("Browsers", "Test page", "fail", e.message, fix)


def _attachable():
    for name in ("chrome", "brave", "edge"):
        try:
            root = browser.default_user_data_dir(name)
        except browser.BrowserError:
            continue
        found = browser.read_endpoint(root) if os.path.isdir(root) else None
        if found:
            yield _row("Browsers", f"Your own {_LABELS[name].replace('Google ', '')}", "ok",
                       f"lets Hutch in, on port {found[0]}: hutch attach {name}")
        elif os.path.exists(os.path.join(root, "DevToolsActivePort")) and browser.is_wsl():
            yield _row("Browsers", f"Your own {_LABELS[name].replace('Google ', '')}", "warn",
                       "can't be reached from WSL", browser.attach_hint())


def _agents(check):
    from . import clients
    for r in clients.states(check=check):
        if r["problem"]:
            yield _row("Agents", r["label"], "fail" if r["connected"] else "warn", r["problem"],
                       f"hutch connect {r['agent']}" if r["connected"] else None)
        elif r["outdated"]:
            yield _row("Agents", r["label"], "warn", r["outdated"], f"hutch connect {r['agent']}")
        elif r["connected"]:
            detail = "connected" + (f", {ui.plural(r['tools'], 'tool')} in {r['seconds']} s" if r["tools"] else "")
            yield _row("Agents", r["label"], "ok", detail)
        else:
            yield _row("Agents", r["label"], "none", f"not connected: hutch connect {r['agent']}")


def _computer(base_dir):
    summary = browser.platform_summary()
    if summary["display"]:
        yield _row("This computer", "Screen", "ok", "through WSLg" if summary["wsl"] and os.path.isdir("/mnt/wslg") else "available")
    else:
        yield _row("This computer", "Screen", "none", "none, so browsers run without a window")
    if sys.platform.startswith("linux") and shutil.which("fc-list"):
        if not subprocess.run(["fc-list"], capture_output=True, text=True).stdout.strip():
            yield _row("This computer", "Fonts", "warn", "none, so pages show boxes instead of letters", "install a font package such as fonts-liberation")
    try:
        ratio = os.getloadavg()[0] / (os.cpu_count() or 1)
        if ratio > 2.0:
            yield _row("This computer", "Load", "warn", f"{ratio:.1f} programs waiting for each processor core; pages and challenges can time out")
    except (OSError, AttributeError):
        pass
    if summary["wsl"]:
        mode = _wsl_networking()
        yield _row("This computer", "WSL network", "ok" if mode == "mirrored" else "none",
                   mode + ("" if mode == "mirrored" else "; Windows browsers and proxies need networkingMode=mirrored"))
    names = [n for n in os.listdir(base_dir) if os.path.isfile(os.path.join(base_dir, n, "hutch_meta.json"))] \
        if os.path.isdir(base_dir) else []
    if names:
        running = [n for n in names if browser.status(os.path.join(base_dir, n))]
        from .gc import _size
        yield _row("This computer", "Profiles", "ok", f"{len(names)}, {len(running)} open, {ui.size(_size(base_dir))} in {ui.path(base_dir)}")
    else:
        yield _row("This computer", "Profiles", "none", "none yet")


def _wsl_networking():
    if shutil.which("wslinfo"):
        try:
            out = subprocess.run(["wslinfo", "--networking-mode"], capture_output=True, text=True, timeout=5).stdout.strip()
            if out:
                return out
        except (OSError, subprocess.TimeoutExpired):
            pass
    return "nat"


def rows(base_dir, *, launch=True):
    yield from _program()
    yield from _browsers()
    if launch:
        yield from _test_page()
    yield from _attachable()
    yield from _agents(check=launch)
    yield from _computer(base_dir)


def run(base_dir, *, as_json=False, launch=True):
    """Print the report. Returns the exit code: 1 when something that Hutch needs doesn't work."""
    found, group = [], None
    summary = browser.platform_summary()
    system = f"{_SYSTEMS.get(summary['os'], summary['os'])}{' in WSL' if summary['wsl'] else ''} on {summary['machine']}"
    if not as_json:
        ui.out(f"{ui.paint('Hutch', 'bold')} {__version__}, {system}")
    for r in rows(base_dir, launch=launch):
        found.append(r)
        if as_json:
            continue
        if r["group"] != group:
            group = r["group"]
            ui.out(f"\n{ui.paint(group, 'bold')}")
        ui.out(f"  {ui.mark(r['status'])} {r['name'].ljust(15)} {r['detail']}")
    failed = [r for r in found if r["status"] == "fail"]
    unsure = [r for r in found if r["status"] == "warn"]
    if as_json:
        ui.data({"version": __version__, "system": system, "ok": not failed, "checks": found})
        return 1 if failed else 0
    fixes = [r for r in failed + unsure if r["fix"]]
    if fixes:
        ui.out(f"\n{ui.paint('What to do', 'bold')}")
        for r in fixes:
            ui.out(f"  {r['name']}: {r['fix']}")
    ui.out()
    if failed:
        ui.out(f"{ui.plural(len(failed), 'thing')} {'does' if len(failed) == 1 else 'do'} not work: {ui.listing(r['name'] for r in failed)}.")
    elif not launch:
        ui.out("Nothing wrong found. No browser or server was started; hutch doctor without --quick does that.")
    else:
        ui.out("Everything works.")
    return 1 if failed else 0
