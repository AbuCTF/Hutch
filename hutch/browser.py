import asyncio
import contextlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import warnings
from concurrent.futures import Future

from . import pipe as _pipe

# browsers are detached on purpose and outlive the Popen object that started them
warnings.filterwarnings("ignore", message="subprocess .* is still running", category=ResourceWarning)

_STATE_FILE = "hutch_browser.json"
_LOG_FILE = "hutch_browser.log"
_PORT_FILE = "DevToolsActivePort"
_START_FILE = "hutch_starting"

# same values the playwright launcher uses, so a profile decrypts its cookies under both
_COMPAT_ARGS = ["--password-store=basic", "--use-mock-keychain"]

_CLONE_SKIP = {
    "SingletonLock", "SingletonSocket", "SingletonCookie", "lockfile", _PORT_FILE, _STATE_FILE, _LOG_FILE, _START_FILE,
    "Cache", "Code Cache", "GPUCache", "DawnGraphiteCache", "DawnWebGPUCache", "GrShaderCache",
    "GraphiteDawnCache", "ShaderCache", "Crashpad", "BrowserMetrics", "component_crx_cache",
    "optimization_guide_model_store", "trace.zip", "downloads",
}


class BrowserError(RuntimeError):
    pass


# Hutch drives the browser people really use. Playwright's bundled chromium, Chrome for Testing and
# headless-shell builds are different binaries with different fingerprints, so "chrome" never
# resolves to one of them; ask for "chromium" by name to get the bundled build.
DEFAULT_BROWSER = "chrome"
_NOT_STOCK = re.compile(r"ms-playwright|chrome-for-testing|chromium|headless_shell", re.I)


def is_wsl():
    if not sys.platform.startswith("linux"):
        return False
    try:
        if "microsoft" in os.uname().release.lower():
            return True
        with open("/proc/version") as f:
            return "microsoft" in f.read().lower()
    except OSError:
        return False


class UnsupportedLocation(BrowserError):
    """The selected runtime cannot own this path or browser."""


def wsl_path(value):
    """Accept only absolute distribution paths, preserving their spelling. No drive mapping."""
    raw = os.fspath(value)
    error = "unsupported WSL path or Windows browser; use an absolute Linux path inside the distribution"

    def check(path):
        if (not path.startswith("/") or "//" in path or "\\" in path or "\0" in path
                or path != os.path.normpath(path) or path.lower().endswith(".exe")
                or re.match(r"^/mnt/[a-zA-Z](?:/|$)", path)):
            raise UnsupportedLocation(error)

    check(raw)
    # Check each link destination before any filesystem lookup under that destination.
    pending = raw.split("/")[1:]
    current = "/"
    links = 0
    while pending:
        current = os.path.join(current, pending.pop(0))
        check(current)
        if os.path.islink(current):
            links += 1
            if links > 40:
                raise UnsupportedLocation(error)
            dest = os.path.normpath(os.path.join(os.path.dirname(current), os.readlink(current)))
            check(dest)
            pending = dest.split("/")[1:] + pending
            current = "/"
    check(current)
    return raw


def _linux_search_path():
    folders = []
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        try:
            folders.append(wsl_path(folder))
        except (UnsupportedLocation, OSError):
            continue
    return os.pathsep.join(folders)


def _playwright_chromium():
    try:
        import playwright
        pkg = os.path.join(os.path.dirname(playwright.__file__), "driver", "package", "browsers.json")
        with open(pkg) as f:
            rev = next(b["revision"] for b in json.load(f)["browsers"] if b["name"] == "chromium")
    except Exception:
        return None
    root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or {
        "linux": "~/.cache/ms-playwright",
        "darwin": "~/Library/Caches/ms-playwright",
        "win32": os.path.join(os.environ.get("LOCALAPPDATA", ""), "ms-playwright"),
    }.get(sys.platform, "~/.cache/ms-playwright")
    base = os.path.join(os.path.expanduser(root), f"chromium-{rev}")
    if is_wsl():
        wsl_path(base)
    for rel in ("chrome-linux64/chrome", "chrome-linux/chrome",
                "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
                "chrome-mac-x64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
                "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
                "chrome-win64/chrome.exe", "chrome-win/chrome.exe"):
        path = os.path.join(base, rel)
        if is_wsl():
            wsl_path(path)
        if os.path.exists(path):
            return path
    return None


_CANDIDATES = {
    "chrome": {
        "linux": ["/opt/google/chrome/chrome", "google-chrome-stable", "google-chrome"],
        "darwin": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                   "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"],
        "win32": [r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
                  r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe",
                  r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"],
    },
    "brave": {
        "linux": ["brave-browser", "brave"],
        "darwin": ["/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"],
        "win32": [r"%PROGRAMFILES%\BraveSoftware\Brave-Browser\Application\brave.exe",
                  r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"],
    },
    "edge": {
        "linux": ["microsoft-edge", "microsoft-edge-stable"],
        "darwin": ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"],
        "win32": [r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe",
                  r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe"],
    },
}

_USER_DATA = {
    "chrome": {"linux": "~/.config/google-chrome",
               "darwin": "~/Library/Application Support/Google/Chrome",
               "win32": r"%LOCALAPPDATA%\Google\Chrome\User Data"},
    "brave": {"linux": "~/.config/BraveSoftware/Brave-Browser",
              "darwin": "~/Library/Application Support/BraveSoftware/Brave-Browser",
              "win32": r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data"},
    "edge": {"linux": "~/.config/microsoft-edge",
             "darwin": "~/Library/Application Support/Microsoft Edge",
             "win32": r"%LOCALAPPDATA%\Microsoft\Edge\User Data"},
}


def find_executable(browser=None):
    """Resolve chrome|chromium|brave|edge or an explicit path to an executable. Default: chrome."""
    browser = browser or DEFAULT_BROWSER
    wsl = is_wsl()
    if wsl and browser not in (*_CANDIDATES, "chromium"):
        wsl_path(browser)
    if os.sep in browser or browser.endswith(".exe"):
        if os.path.exists(browser):
            return browser
        raise BrowserError(f"browser executable not found: {browser}")
    if browser == "chromium":
        path = _playwright_chromium()
        if path:
            return path
        raise BrowserError("bundled chromium missing, run: playwright install chromium")
    if browser not in _CANDIDATES:
        raise BrowserError(f"unknown browser '{browser}', use chrome, chromium, brave, edge or a path")
    plat = "win32" if sys.platform == "win32" else sys.platform
    candidates = list(_CANDIDATES[browser].get(plat, []))
    if browser == "chrome" and os.environ.get("HUTCH_CHROME"):
        candidates.insert(0, os.environ["HUTCH_CHROME"])
    for cand in candidates:
        cand = os.path.expanduser(os.path.expandvars(cand))
        if wsl:
            if os.path.isabs(cand) or ":" in cand or "\\" in cand or cand.lower().endswith(".exe"):
                found = wsl_path(cand)
            else:
                search = _linux_search_path()
                found = shutil.which(cand, path=search) if search else None
                if found:
                    wsl_path(found)
        else:
            found = cand if os.path.isabs(cand) else shutil.which(cand)
        if found and os.path.exists(found):
            if browser == "chrome" and _NOT_STOCK.search(os.path.realpath(found)):
                raise BrowserError(f"{found} is not stock Google Chrome")
            return found
    hint = " (the Windows install is not usable from inside WSL; select a browser inside the Linux distribution)" \
        if is_wsl() else ""
    if browser == "chrome":
        hint += ", install google-chrome-stable or pass --browser chromium for the bundled build"
    raise BrowserError(f"{browser} not found{hint}")


def main_profile(path):
    """The everyday browser profile ``path`` is, or sits inside, else None.

    That directory holds a person's logins, history and sync. Hutch never launches a browser on it:
    use ``hutch attach`` to borrow that browser, or a profile of its own.
    """
    try:
        real = os.path.realpath(os.path.expanduser(str(path)))
    except (OSError, ValueError):
        return None
    for name in _USER_DATA:
        try:
            root = os.path.realpath(default_user_data_dir(name))
        except BrowserError:
            continue
        if real == root or real.startswith(root + os.sep):
            return name
    return None


def default_user_data_dir(browser):
    """The browser's everyday profile root on the current OS only."""
    if browser not in _USER_DATA:
        raise BrowserError(f"unknown browser '{browser}'")
    plat = "win32" if sys.platform == "win32" else sys.platform
    root = os.path.expanduser(os.path.expandvars(_USER_DATA[browser][plat]))
    return wsl_path(root) if is_wsl() else root


def browser_version(executable):
    if sys.platform == "win32":
        # chrome.exe --version opens a browser window on windows; read the file version instead
        return _file_version(executable)
    try:
        out = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return None
    for tok in out.split():
        if tok[:1].isdigit() and "." in tok:
            return tok
    return None


def _file_version(path):
    import ctypes
    from ctypes import wintypes
    ver = ctypes.windll.version
    size = ver.GetFileVersionInfoSizeW(path, None)
    if not size:
        return None
    data = ctypes.create_string_buffer(size)
    if not ver.GetFileVersionInfoW(path, 0, size, data):
        return None
    info, length = ctypes.c_void_p(), wintypes.UINT()
    if not ver.VerQueryValueW(data, "\\", ctypes.byref(info), ctypes.byref(length)):
        return None
    ms, ls = ctypes.cast(info, ctypes.POINTER(wintypes.DWORD * 13)).contents[2:4]
    return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"


def real_user_agent(version):
    major = (version or "0").split(".")[0]
    if sys.platform == "darwin":
        osinfo = "Macintosh; Intel Mac OS X 10_15_7"
    elif sys.platform == "win32":
        osinfo = "Windows NT 10.0; Win64; x64"
    else:
        osinfo = "X11; Linux x86_64"
    return (f"Mozilla/5.0 ({osinfo}) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36")


def _http_json(port, path, timeout=1.0):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
        return json.loads(r.read())


def read_endpoint(user_data_dir):
    """Return (port, ws_url) from DevToolsActivePort if that browser answers, else None."""
    try:
        with open(os.path.join(user_data_dir, _PORT_FILE)) as f:
            lines = f.read().split()
        port, path = int(lines[0]), lines[1]
    except (OSError, ValueError, IndexError):
        return None
    ws = f"ws://127.0.0.1:{port}{path}"
    try:
        info = _http_json(port, "/json/version", timeout=0.7)
    except Exception:
        # chrome 144+ consent-mode attach serves no /json endpoints; trust the file
        return (port, ws) if _port_open(port) else None
    if not info.get("webSocketDebuggerUrl", "").endswith(path):
        return None
    return port, ws


def free_port():
    """A loopback port nothing is listening on right now."""
    with contextlib.closing(socket.socket()) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def publish_endpoint(user_data_dir, port):
    """Write the DevToolsActivePort file for a browser started on a fixed debugging port.

    Chrome writes that file itself only for ``--remote-debugging-port=0``, the one value that also
    turns ``navigator.webdriver`` on, so a browser launched on a port of its own gets the same file
    from here and everything that reads it (``status``, ``read_endpoint``, other processes) is
    unchanged. Returns ``(port, ws_url)`` once the browser answers, else None.
    """
    try:
        ws = _http_json(port, "/json/version", timeout=0.7)["webSocketDebuggerUrl"]
    except Exception:
        return None
    with open(os.path.join(user_data_dir, _PORT_FILE), "w") as f:
        f.write(f"{port}\n{urllib.parse.urlsplit(ws).path}\n")
    return port, ws


def _port_open(port):
    with contextlib.closing(socket.socket()) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _pid_alive(pid):
    if not pid:
        return False
    if sys.platform == "win32":
        import ctypes
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        try:
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat") as f:
            if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                with contextlib.suppress(ChildProcessError, OSError):
                    os.waitpid(pid, os.WNOHANG)
                return False
    except (OSError, IndexError):
        pass
    return True


def lock_pid(user_data_dir):
    """Pid holding chromium's profile lock (SingletonLock -> host-pid), if alive."""
    if sys.platform == "win32":
        # windows locks 'lockfile' exclusively and records no pid; trust our state file while it is held
        lockfile = os.path.join(user_data_dir, "lockfile")
        if not os.path.exists(lockfile):
            return None
        try:
            os.remove(lockfile)
            return None
        except OSError:
            pid = read_state(user_data_dir).get("pid")
            return pid if _pid_alive(pid) else None
    try:
        target = os.readlink(os.path.join(user_data_dir, "SingletonLock"))
        pid = int(target.rsplit("-", 1)[1])
    except (OSError, ValueError, IndexError):
        return None
    return pid if _pid_alive(pid) else None


@contextlib.asynccontextmanager
async def starting(user_data_dir, timeout=60.0):
    """Held while a browser is started on the profile, so that a second program that wants it waits and then finds it
    running, instead of starting it again or taking a half-started one for a closed one. Ends with its process."""
    os.makedirs(user_data_dir, exist_ok=True)
    with open(os.path.join(user_data_dir, _START_FILE), "a+b") as f:
        deadline = time.monotonic() + timeout
        while not _lock(f):
            if time.monotonic() > deadline:
                raise BrowserError(f"another program has been starting the browser of {user_data_dir} for {timeout:.0f} s")
            await asyncio.sleep(0.05)
        try:
            yield
        finally:
            _unlock(f)


def _lock(f):
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(f):
    with contextlib.suppress(OSError):
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_UN)


_WRITE_PREFIX = ".hutch-write-"


def _write_profile_json(directory, name, record, *, indent=None):
    """Publish a complete record on the same filesystem, closing it before replacement on Windows."""
    fd, pending = tempfile.mkstemp(dir=directory, prefix=_WRITE_PREFIX, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(pending, os.path.join(directory, name))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(pending)
        raise


def _pending_write(name):
    return name.startswith(_WRITE_PREFIX) and name.endswith(".tmp")


def read_state(user_data_dir):
    try:
        with open(os.path.join(user_data_dir, _STATE_FILE)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def status(user_data_dir):
    """Describe the browser currently holding this profile, if any."""
    ep = read_endpoint(user_data_dir)
    state = read_state(user_data_dir)
    pid = lock_pid(user_data_dir) or (state.get("pid") if _pid_alive(state.get("pid")) else None)
    if not ep and not pid:
        return None
    return {
        "pid": pid,
        "port": ep[0] if ep else None,
        "ws": ep[1] if ep else None,
        "headless": state.get("headless") if state.get("pid") == pid else None,
        "browser": state.get("browser"),
        "proxy": state.get("proxy") if state.get("pid") == pid else None,
        "agent_access": bool(ep),
        # one for agents that does not answer is starting or closing; one without debugging is a person signing in
        "changing": not ep and state.get("pid") == pid and bool(state.get("debug")) and not state.get("owner"),
        # the program that holds its pipe, when no other can drive it
        "owner": state.get("owner") if state.get("pid") == pid else None,
    }


# the strip a maximised window leaves free on each desktop: taskbar, menu bar or top bar
_WORK_AREA = {"windows": ("workAreaBottom", 48), "mac": ("workAreaTop", 25), "linux": ("workAreaTop", 32)}
# blink's pointer and hover bitmasks: fine pointer + hover for a mouse, coarse + none for touch
_POINTER = {
    False: "--blink-settings=primaryPointerType=4,availablePointerTypes=4,primaryHoverType=2,availableHoverTypes=2",
    True: "--blink-settings=primaryPointerType=2,availablePointerTypes=2,primaryHoverType=1,availableHoverTypes=1",
}


def desktop_of(user_agent=None):
    """windows, mac or linux: from the user agent when there is one, else from this machine."""
    ua = user_agent or ""
    if "Windows" in ua:
        return "windows"
    if "Macintosh" in ua or "Mac OS X" in ua:
        return "mac"
    if "Linux" in ua or "X11" in ua or "CrOS" in ua:
        return "linux"
    return {"win32": "windows", "darwin": "mac"}.get(sys.platform, "linux")


def headless_display(screen, desktop, *, touch=False, window_size=None):
    """Flags that give headless chromium a real screen and pointer, and the window that fits it.

    Headless chromium reports an 800x600 screen behind a larger window and no pointing device,
    both well-known headless tells. These switches fix them inside the browser, so no page
    script is patched and nothing shows in workers or iframes.
    """
    width, height = screen
    edge, inset = _WORK_AREA.get(desktop, _WORK_AREA["linux"])
    work = (width, height - inset)
    window = (min(window_size[0], work[0]), min(window_size[1], work[1])) if window_size else work
    return [f"--screen-info={{0,0 {width}x{height} {edge}={inset}}}", _POINTER[bool(touch)]], window


def saved_tabs(user_data_dir):
    """The files Chrome would reopen tabs from.

    Chrome keeps them in Sessions/ and, when its encrypted-session field trial is on, in Sessions_Encrypted/ too;
    it restores from either, so every Sessions* folder counts.
    """
    found = []
    if not os.path.isdir(user_data_dir):
        return found
    for profile in ("Default", *(d for d in os.listdir(user_data_dir) if d.startswith("Profile "))):
        root = os.path.join(user_data_dir, profile)
        if not os.path.isdir(root):
            continue
        folders = [os.path.join(root, d) for d in os.listdir(root) if d.startswith("Sessions")]
        saved = [os.path.join(d, f) for d in folders if os.path.isdir(d) for f in os.listdir(d)]
        found += saved + [os.path.join(root, n) for n in ("Current Session", "Current Tabs", "Last Session", "Last Tabs")
                          if os.path.isfile(os.path.join(root, n))]
    return found


def forget_tabs(user_data_dir):
    """Delete the saved session so Chrome has no tabs to reopen, whatever its startup setting says."""
    for path in saved_tabs(user_data_dir):
        with contextlib.suppress(FileNotFoundError, IsADirectoryError):
            os.remove(path)


def build_args(user_data_dir, *, headless=False, debug=True, restore=True, url=None,
               proxy=None, proxy_bypass=None, strict_proxy=True, window_size=None, user_agent=None,
               window_class=None, maximize=True, screen=None, touch=False, port=None, pipe=False, extra=()):
    """Chrome's command line: the profile, a debugging port, and nothing that changes how it looks.

    Headed Chrome gets no flag a page can notice and none that paints a warning bar. Headless
    (opt-in, for readers like Angler) adds only what keeps it from reporting itself as headless.
    """
    args = [
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        *_COMPAT_ARGS,
    ]
    if pipe:
        args.append("--remote-debugging-pipe")
    elif debug:
        # never port 0: Chromium turns navigator.webdriver on for exactly that value
        args.append(f"--remote-debugging-port={port or free_port()}")
    if restore:
        args.append("--restore-last-session")
    if headless:
        args += ["--headless=new", "--mute-audio"]
        if screen:
            display, window_size = headless_display(screen, desktop_of(user_agent), touch=touch,
                                                    window_size=window_size)
            args += display
        if window_size:
            args.append(f"--window-size={window_size[0]},{window_size[1]}")
        if user_agent:
            args.append(f"--user-agent={user_agent}")
    else:
        if window_class and sys.platform.startswith("linux"):
            args.append(f"--class={window_class}")
        if maximize:
            args.append("--start-maximized")
    if proxy:
        args.append(f"--proxy-server={proxy}")
        if strict_proxy:
            # loopback goes through the proxy too, so a page cannot reach local services around it
            args.append("--proxy-bypass-list=" + ";".join(["<-loopback>"] + ([proxy_bypass] if proxy_bypass else [])))
        elif proxy_bypass:
            args.append(f"--proxy-bypass-list={proxy_bypass}")
    args += list(extra)
    if url:
        args.append(url)
    return args


_OWNED_FLAGS = ("--user-data-dir", "--remote-debugging", "--proxy", "--headless", "--host-resolver-rules",
                "--remote-allow-origins")


def check_extra_args(args):
    """Extra Chrome flags a profile asked for, refusing the ones Hutch sets itself (profile, debugging, proxy)."""
    args = [a for a in (args or []) if a]
    for a in args:
        if not isinstance(a, str) or not a.startswith("--"):
            raise ValueError(f"chrome flag {a!r} must start with --")
        if a.split("=", 1)[0].startswith(_OWNED_FLAGS):
            raise ValueError(f"chrome flag {a.split('=', 1)[0]} is set by Hutch and cannot be overridden")
    return args


def _pdeathsig():
    # owned headless browsers die with their owner instead of idling in the background
    try:
        import ctypes
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)
    except Exception:
        pass


def _require_proxy(proxy):
    """Fail closed: a session that has a proxy never starts while that proxy is unreachable."""
    from urllib.parse import urlparse
    u = urlparse(proxy if "://" in proxy else f"http://{proxy}")
    port = u.port or {"http": 80, "https": 443, "socks5": 1080, "socks4": 1080}.get(u.scheme, 8080)
    try:
        with socket.create_connection((u.hostname or "127.0.0.1", port), timeout=3):
            pass
    except OSError as exc:
        raise BrowserError(f"proxy {proxy} is unreachable ({exc.strerror or exc}), not starting without it") from None


_JOBS = []


def _kill_with_parent(proc):
    """Windows: put the browser in a job that is killed when this process exits."""
    import ctypes
    from ctypes import wintypes

    class _Limits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Limits), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel = ctypes.windll.kernel32
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    job = kernel.CreateJobObjectW(None, None)
    info = _Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    kernel.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info))
    if kernel.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(int(proc._handle))):
        _JOBS.append(job)


_EXTERNAL_EXTENSION_DIRS = (
    "/usr/share/google-chrome/extensions", "/opt/google/chrome/extensions", "/usr/share/chromium/extensions",
    "/Library/Application Support/Google/Chrome/External Extensions",
    os.path.expanduser("~/Library/Application Support/Google/Chrome/External Extensions"),
)


def external_extensions():
    """Extensions the system pushes into every Chrome profile (desktop integrations, vendor add-ons)."""
    found = set()
    for folder in _EXTERNAL_EXTENSION_DIRS:
        with contextlib.suppress(OSError):
            found.update(name[:-5] for name in os.listdir(folder)
                         if name.endswith(".json") and len(name) == 37)
    if sys.platform == "win32":
        import winreg

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for key in (r"Software\Google\Chrome\Extensions", r"Software\WOW6432Node\Google\Chrome\Extensions"):
                with contextlib.suppress(OSError), winreg.OpenKey(hive, key) as handle:
                    found.update(winreg.EnumKey(handle, i) for i in range(winreg.QueryInfoKey(handle)[0]))
    return found


def set_preference(user_data_dir, group, name, change):
    """Rewrite one setting in the file of a browser that is not running. ``change`` gets the value it has, or None, and
    returns the new one. Returns the value it had."""
    path = os.path.join(user_data_dir, "Default", "Preferences")
    try:
        with open(path, encoding="utf-8") as f:
            prefs = json.load(f)
    except (OSError, ValueError):
        prefs = {}
    before = prefs.setdefault(group, {}).get(name)
    after = change(before)
    if after != before:
        prefs[group][name] = after
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(prefs, f)
    return before


def refuse_external_extensions(user_data_dir):
    """Mark system-pushed extensions as uninstalled in the profile, so they never inject into pages."""
    ids = external_extensions()
    if ids:
        set_preference(user_data_dir, "extensions", "external_uninstalls",
                       lambda refused: refused if ids <= set(refused or []) else sorted(set(refused or []) | ids))


def _reap_private(proc, exited):
    """Report completion from the thread already collecting this child."""
    try:
        proc.wait()
    except OSError:
        exited.set_result(False)
    else:
        exited.set_result(True)


def spawn(user_data_dir, *, browser=None, headless=False, debug=True, tie_to_parent=False,
          env=None, timeout=20.0, pipe=False, **kw):
    """Start a detached browser on the profile. Returns status() once it is reachable, or with ``pipe`` at once, with
    the two descriptors for hutch.pipe.Relay under "pipe".

    If the profile is already open, chromium hands the request to the running instance
    (new window / url) and the existing browser is returned instead.
    """
    browser = browser or DEFAULT_BROWSER
    if is_wsl():
        wsl_path(user_data_dir)
        for key in ("HOME", "TMPDIR", "TEMP", "TMP", "HUTCH_HOME"):
            if value := (env or {}).get(key, os.environ.get(key)):
                wsl_path(value)
    if (taken := main_profile(user_data_dir)):
        raise BrowserError(f"{user_data_dir} is the everyday {taken} profile, hutch only launches a browser "
                           f"on a profile of its own (use 'hutch attach {taken}' to borrow that browser)")
    keep_private(user_data_dir)
    running = status(user_data_dir)
    if running:
        return running
    refuse_external_extensions(user_data_dir)
    if not kw.get("restore"):
        # a warm profile must not reopen its last tabs: a restored tab can load before set_allow and the
        # route guard arm -- an unguarded off-scope window. Clear the saved session and do not restore unless
        # a caller explicitly asks. Only tab/session state is cleared; cookies, storage and logins stay.
        forget_tabs(user_data_dir)
        kw["restore"] = False
        kw.setdefault("url", "about:blank")
    executable = find_executable(browser)
    if kw.get("proxy"):
        _require_proxy(kw["proxy"])
    if headless and not kw.get("user_agent"):
        kw["user_agent"] = real_user_agent(browser_version(executable))
    with contextlib.suppress(FileNotFoundError):
        os.unlink(os.path.join(user_data_dir, _PORT_FILE))
    if not kw.get("url") and not os.path.isdir(os.path.join(user_data_dir, "Default", "Sessions")):
        # first launch: blank tab instead of the new-tab page and its google fetches
        kw["url"] = "about:blank"
    port = free_port() if debug and not pipe else None
    args = [executable] + build_args(user_data_dir, headless=headless, debug=debug, port=port, pipe=pipe, **kw)
    log = open(os.path.join(user_data_dir, _LOG_FILE), "wb")
    popen = {"stdout": log, "stderr": log, "stdin": subprocess.DEVNULL, "env": {**os.environ, **(env or {})}}
    return _launch(user_data_dir, args, popen, log, headless=headless, debug=debug, browser=browser,
                   executable=executable, tie_to_parent=tie_to_parent, timeout=timeout, kw=kw, port=port, pipe=pipe)


def keep_private(user_data_dir):
    """Make the profile's folder, open to its user only: sign-ins are in it, and the address that controls the browser."""
    os.makedirs(user_data_dir, exist_ok=True)
    if sys.platform != "win32":
        with contextlib.suppress(OSError):  # somebody else's folder
            os.chmod(user_data_dir, 0o700)


def _pipes(args, popen, child, failed):
    """Release each pair even if allocating the next one fails."""
    def pair(left, right):
        if sys.platform == "win32":
            a, b = os.pipe()
        else:
            # Unlike a pipe, another program cannot open a socket through /proc/PID/fd.
            first, second = socket.socketpair()
            a, b = first.detach(), second.detach()
        left.callback(os.close, a)
        right.callback(os.close, b)
        return a, b

    take, commands = pair(child, failed)
    events, give = pair(failed, child)
    if sys.platform == "win32":
        import msvcrt
        handles = [msvcrt.get_osfhandle(fd) for fd in (take, give)]
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        popen["startupinfo"] = subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles})
        args = [args[0], f"--remote-debugging-io-pipes={handles[0]},{handles[1]}", *args[1:]]
    else:
        popen["pass_fds"] = (take, give)
        args = [sys.executable, "-I", "-S", "-c", _pipe.CHILD, str(take), str(give), *args]
    return args, (events, commands)


def _launch(user_data_dir, args, popen, log, *, headless, debug, browser, executable, tie_to_parent,
            timeout, kw, port=None, pipe=False):
    with contextlib.ExitStack() as failed:
        with log, contextlib.ExitStack() as child:
            tabs = saved_tabs(user_data_dir)
            if pipe:
                args, ours = _pipes(args, popen, child, failed)
            if sys.platform == "win32":
                popen["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                if not tie_to_parent:
                    popen["creationflags"] |= subprocess.CREATE_BREAKAWAY_FROM_JOB
            else:
                popen["start_new_session"] = True
                if tie_to_parent and sys.platform.startswith("linux"):
                    popen["preexec_fn"] = _pdeathsig
            try:
                proc = subprocess.Popen(args, **popen)
            except PermissionError:
                if sys.platform != "win32" or tie_to_parent:
                    raise
                # the parent's job forbids breakaway; the browser then shares its lifetime
                popen["creationflags"] &= ~subprocess.CREATE_BREAKAWAY_FROM_JOB
                proc = subprocess.Popen(args, **popen)
            failed.callback(_abort_launch, proc)
        if tie_to_parent and sys.platform == "win32":
            with contextlib.suppress(Exception):
                _kill_with_parent(proc)
        exited = None
        if os.name == "posix":
            # one that ended stays in the process table, and counts as running, until its starter has asked for its result
            if pipe:
                exited = Future()
                exited.set_running_or_notify_cancel()
            threading.Thread(target=_reap_private if pipe else proc.wait, args=(proc, exited) if pipe else (),
                             name=f"hutch-browser-{proc.pid}", daemon=True).start()
        _write_profile_json(user_data_dir, _STATE_FILE, {
            "pid": proc.pid, "headless": headless, "browser": browser, "executable": executable,
            "debug": debug, "proxy": kw.get("proxy"), "started": time.time(),
            **({"owner": os.getpid()} if pipe else {}),
        })
        if pipe:
            result = {"pid": proc.pid, "port": None, "ws": None, "headless": headless, "browser": browser,
                      "agent_access": False, "process": proc, "pipe": ours, "child_exit": exited}
        elif not debug:
            result = {"pid": proc.pid, "port": None, "ws": None, "headless": headless,
                      "browser": browser, "agent_access": False, "process": proc}
        else:
            result = _wait_for_browser(user_data_dir, proc, headless, browser, port, timeout, kw, tabs)
        failed.pop_all()
        return result


def _abort_launch(proc):
    """Only the new child belongs to this failed attempt. Preserve the startup error."""
    if proc.poll() is not None:
        return
    for stop in (proc.terminate, proc.kill):
        with contextlib.suppress(OSError):
            stop()
        try:
            proc.wait(timeout=2)
            return
        except (OSError, subprocess.TimeoutExpired):
            continue


def _wait_for_browser(user_data_dir, proc, headless, browser, port, timeout, kw, tabs):
    reopens = kw.get("restore") and bool(tabs)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ep = read_endpoint(user_data_dir) or (publish_endpoint(user_data_dir, port) if port else None)
        if ep:
            _settle(ep[0], 3 if reopens else 0)
            return {"pid": proc.pid, "port": ep[0], "ws": ep[1], "headless": headless,
                    "browser": browser, "agent_access": True, "process": proc}
        if proc.poll() is not None:
            other = status(user_data_dir)
            if other:
                return other
            raise BrowserError(f"browser exited with code {proc.returncode}, see "
                               f"{os.path.join(user_data_dir, _LOG_FILE)}")
        time.sleep(0.05)
    raise BrowserError(f"browser did not expose a debugging port within {timeout:.0f}s")


def _settle(port, rounds, timeout=3.0):
    """Wait for the first tab, and for session-restore to finish creating tabs: attaching earlier misses them."""
    last, stable, deadline = None, 0, time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            count = sum(1 for t in _http_json(port, "/json/list") if t.get("type") == "page")
        except Exception:
            return
        stable = stable + 1 if count == last and count > 0 else 0
        if stable >= rounds and count > 0:
            return
        last = count
        time.sleep(0.1 if rounds else 0.02)


async def cdp_call(ws_url, method, params=None, timeout=5.0):
    return await asyncio.wait_for(_cdp_call(ws_url, method, params), timeout)


async def _cdp_call(ws_url, method, params):
    import aiohttp
    async with aiohttp.ClientSession() as http:
        async with http.ws_connect(ws_url, max_msg_size=0) as ws:
            await ws.send_json({"id": 1, "method": method, "params": params or {}})
            async for msg in ws:
                data = json.loads(msg.data)
                if data.get("id") == 1:
                    if "error" in data:
                        raise BrowserError(data["error"].get("message", "cdp error"))
                    return data.get("result", {})
    return {}


async def wait_exit(user_data_dir, pid=None, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        alive = _pid_alive(pid) if pid else bool(status(user_data_dir))
        if not alive:
            return True
        await asyncio.sleep(0.05)
    return False


async def wait_closed(user_data_dir, pid, timeout=15.0, linger=3.0):
    """Wait for a browser told to close. One that has shut DevTools down but keeps its process
    (headless edge on windows never exits) is ended once its session is written."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    down = None
    while loop.time() < deadline:
        if not (_pid_alive(pid) if pid else status(user_data_dir)):
            return True
        if pid and read_endpoint(user_data_dir) is None:
            down = down or loop.time()
            if loop.time() - down >= linger:
                await _end(pid)
                return True
        await asyncio.sleep(0.1)
    return False


async def _end(pid):
    if sys.platform == "win32":
        await asyncio.to_thread(subprocess.run, ["taskkill", "/T", "/F", "/PID", str(pid)],
                                capture_output=True)
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        _signal_group(pid, sig)
        for _ in range(50):
            if not _pid_alive(pid):
                return
            await asyncio.sleep(0.1)


def _signal_group(pid, sig):
    """The browser runs in its own session, so its process group is its pid: end every helper with it."""
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, sig)


async def stop(user_data_dir, *, timeout=15.0):
    """Close gracefully (session saved for restore); kill only if it will not exit."""
    st = status(user_data_dir)
    if not st:
        return False
    if st["ws"]:
        with contextlib.suppress(Exception):
            await cdp_call(st["ws"], "Browser.close")
        if await wait_closed(user_data_dir, st["pid"], timeout):
            return True
    if st["pid"]:
        await _end(st["pid"])
    return True


def memory_mb(pid):
    """Memory of a browser's whole process tree: proportional on linux, private bytes on windows."""
    if pid and sys.platform == "win32":
        return _memory_mb_windows(pid)
    if not pid or not sys.platform.startswith("linux"):
        return None
    children = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(d))
    total, stack = 0, [pid]
    while stack:
        p = stack.pop()
        stack.extend(children.get(p, []))
        try:
            with open(f"/proc/{p}/smaps_rollup") as f:
                for line in f:
                    if line.startswith("Pss:"):
                        total += int(line.split()[1])
                        break
        except OSError:
            continue
    return round(total / 1024)


def _memory_mb_windows(pid):
    import ctypes
    from ctypes import wintypes

    class _Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_char * 260)]

    class _Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)]
        _fields_ += [(n, ctypes.c_size_t) for n in (
            "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
            "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage",
            "PeakPagefileUsage", "PrivateUsage")]

    kernel = ctypes.windll.kernel32
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snap = kernel.CreateToolhelp32Snapshot(0x2, 0)
    children, entry = {}, _Entry()
    entry.dwSize = ctypes.sizeof(_Entry)
    ok = kernel.Process32First(wintypes.HANDLE(snap), ctypes.byref(entry))
    while ok:
        children.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
        ok = kernel.Process32Next(wintypes.HANDLE(snap), ctypes.byref(entry))
    kernel.CloseHandle(wintypes.HANDLE(snap))
    psapi = ctypes.windll.psapi
    total, stack, seen = 0, [int(pid)], set()
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        stack.extend(children.get(p, []))
        handle = kernel.OpenProcess(0x1000, False, p)
        if not handle:
            continue
        counters = _Counters()
        counters.cb = ctypes.sizeof(_Counters)
        if psapi.GetProcessMemoryInfo(wintypes.HANDLE(handle), ctypes.byref(counters), counters.cb):
            total += counters.PrivateUsage
        kernel.CloseHandle(wintypes.HANDLE(handle))
    return total // 1048576 if total else None


def clone_profile(src, dst):
    """Copy a profile (logins, storage, settings) without caches or lock files."""
    if status(src):
        raise BrowserError("source profile is open, close it first")
    if os.path.exists(dst):
        raise BrowserError(f"destination exists: {dst}")

    def ignore(_dir, names):
        return [n for n in names if n in _CLONE_SKIP or (_dir == src and _pending_write(n))]

    shutil.copytree(src, dst, ignore=ignore, symlinks=True)
    for name in os.listdir(dst):
        if name.startswith("Singleton"):
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(dst, name))


_EXPORT_ROOT = "hutch-profile"
_EXPORT_SKIP = _CLONE_SKIP | {"hutch_handoff.json", "hutch_resume"}


def export_profile(src, path):
    """A profile (logins, storage, settings) as a .tar.gz, without caches or lock files.

    The archive holds live sign-ins, so it is written readable by its owner only. Cookies move
    between machines because hutch's browsers keep them under ``--password-store=basic``.
    """
    import tarfile
    if status(src):
        raise BrowserError("profile is open, close it first")
    if os.path.exists(path):
        raise BrowserError(f"file exists: {path}")

    def keep(info):
        parts = info.name.split("/")[1:]
        if parts and _pending_write(parts[0]):
            return None
        if any(p in _EXPORT_SKIP or p.startswith("Singleton") for p in parts):
            return None
        if not (info.isfile() or info.isdir()):
            return None  # symlinks, sockets, pipes
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        return info

    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f, tarfile.open(fileobj=f, mode="w:gz") as tar:
            tar.add(src, arcname=_EXPORT_ROOT, filter=keep)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


def import_profile(path, dst):
    """Unpack an archive from export_profile into a new profile directory.

    Only plain files and directories under the archive's root are accepted: no absolute paths,
    no "..", no links or devices, so an archive cannot write outside ``dst``.
    """
    import tarfile
    import tempfile
    if os.path.exists(dst):
        raise BrowserError(f"destination exists: {dst}")
    parent = os.path.dirname(os.path.abspath(dst))
    os.makedirs(parent, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=".import-", dir=parent)
    try:
        try:
            tar = tarfile.open(path, "r:gz")
        except (tarfile.TarError, OSError) as e:
            raise BrowserError(f"not a hutch profile archive: {e}") from e
        with tar:
            members = tar.getmembers()
            for m in members:
                parts = m.name.split("/")
                if (parts[0] != _EXPORT_ROOT or ".." in parts or m.name.startswith("/")
                        or "\\" in m.name or not (m.isfile() or m.isdir())):
                    raise BrowserError(f"not a hutch profile archive: unexpected entry {m.name!r}")
            extra = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
            tar.extractall(tmp, members=members, **extra)
        root = os.path.join(tmp, _EXPORT_ROOT)
        if not os.path.isfile(os.path.join(root, "hutch_meta.json")):
            raise BrowserError("not a hutch profile archive: no hutch_meta.json")
        os.chmod(root, 0o700)
        os.replace(root, dst)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return dst


def attach_hint():
    if is_wsl():
        return "Use a Linux browser inside this distribution. A Windows browser bridge is unsupported."
    return ""


def on_signal(callback, *signals):
    """Run callback on the event loop when a signal arrives; works where add_signal_handler does not."""
    loop = asyncio.get_running_loop()
    for sig in signals or (signal.SIGINT,):
        try:
            loop.add_signal_handler(sig, callback)
        except (NotImplementedError, RuntimeError):
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(callback))


def open_url(url):
    """Open in a native desktop browser. Never cross the WSL boundary implicitly."""
    if is_wsl():
        return False
    import webbrowser
    return webbrowser.open(url)


def platform_summary():
    return {"os": sys.platform, "machine": platform.machine(), "wsl": is_wsl(),
            "display": bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
            or sys.platform in ("win32", "darwin")}


def resolve_endpoint(target):
    """chrome|brave|edge (their everyday profile), a port, http://host:port or ws://... -> ws url."""
    target = str(target)
    if target in _USER_DATA:
        root = default_user_data_dir(target)
        ep = read_endpoint(root)
        if ep:
            return ep[1]
        hint = attach_hint()
        raise BrowserError(
            f"{target} has remote debugging off, enable it at {target}://inspect/#remote-debugging"
            + (f". {hint}" if hint else ""))
    if target.startswith("ws://") or target.startswith("wss://"):
        return target
    if target.isdigit():
        target = f"http://127.0.0.1:{target}"
    try:
        with urllib.request.urlopen(target.rstrip("/") + "/json/version", timeout=2) as r:
            return json.loads(r.read())["webSocketDebuggerUrl"]
    except Exception as exc:
        raise BrowserError(f"no CDP endpoint at {target}: {exc}") from None
