import os
import shutil
import subprocess
import sys

from . import browser

_OK, _WARN, _FAIL = "ok", "warn", "FAIL"


def _line(level, label, detail=""):
    print(f"  {level:<5} {label:<16} {detail}".rstrip())


def _du_mb(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total // (1024 * 1024)


def _wsl_networking():
    if shutil.which("wslinfo"):
        try:
            out = subprocess.run(["wslinfo", "--networking-mode"], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
            if out:
                return out
        except Exception:
            pass
    return "nat?"


def run(base_dir):
    failed = False
    plat = browser.platform_summary()
    print(f"hutch doctor: {plat['os']} {plat['machine']}{' WSL2' if plat['wsl'] else ''}")

    try:
        import importlib.metadata as md
        _line(_OK, "playwright", md.version("playwright"))
    except Exception:
        _line(_FAIL, "playwright", "not installed")
        return 1

    exe = None
    try:
        exe = browser.find_executable("chromium")
    except browser.BrowserError as e:
        try:
            browser.find_executable("chrome")
            _line("--", "chromium", "bundled build not installed, only needed for --browser chromium")
        except browser.BrowserError:
            _line(_FAIL, "chromium", f"{e}; or install google-chrome-stable, the default browser")
            failed = True
    if exe:
        version = browser.browser_version(exe)
        if version:
            _line(_OK, "chromium", version)
        else:
            failed = True
            missing = []
            if sys.platform.startswith("linux") and shutil.which("ldd"):
                out = subprocess.run(["ldd", exe], capture_output=True, text=True).stdout
                missing = [l.split()[0] for l in out.splitlines() if "not found" in l]
            hint = f"missing {', '.join(missing[:4])}{'...' if len(missing) > 4 else ''}, " if missing else ""
            pw = os.path.join(os.path.dirname(sys.executable), "playwright")
            _line(_FAIL, "chromium", f"does not start, {hint}run: sudo {pw} install-deps chromium")

    if sys.platform.startswith("linux"):
        fonts = 0
        if shutil.which("fc-list"):
            fonts = len(subprocess.run(["fc-list"], capture_output=True, text=True).stdout.splitlines())
        if fonts:
            _line(_OK, "fonts", str(fonts))
        else:
            _line(_WARN, "fonts", "none, run playwright install-deps chromium")

    if plat["display"]:
        _line(_OK, "display", "WSLg" if plat["wsl"] and os.path.isdir("/mnt/wslg") else "available")
    else:
        _line(_WARN, "display", "none, headless only")

    try:
        one = os.getloadavg()[0]
        cores = os.cpu_count() or 1
        ratio = one / cores
        _line(_WARN if ratio > 2.0 else _OK, "load",
              f"{one:.2f} over {cores} cores ({ratio:.2f}/core)"
              + ("; behavioural challenges degrade on a busy box" if ratio > 2.0 else ""))
    except (OSError, AttributeError):
        pass

    for name in ("chrome", "brave", "edge"):
        try:
            path = browser.find_executable(name)
            version = browser.browser_version(path)
            _line(_OK, name, f"{path} {version or ''}".strip() + (" (default)" if name == browser.DEFAULT_BROWSER else ""))
        except browser.BrowserError:
            if name == browser.DEFAULT_BROWSER:
                _line(_WARN, name, "not installed, the default browser. install google-chrome-stable, "
                      "or pass --browser chromium")
            else:
                _line("--", name, "not installed")

    for name in ("chrome", "brave", "edge"):
        try:
            root = browser.default_user_data_dir(name)
        except browser.BrowserError:
            continue
        if not os.path.isdir(root):
            continue
        ep = browser.read_endpoint(root)
        if ep:
            _line(_OK, f"attach {name}", f"port {ep[0]}")
        elif os.path.exists(os.path.join(root, "DevToolsActivePort")):
            _line(_WARN, f"attach {name}", "unreachable. " + browser.attach_hint())
        else:
            _line("--", f"attach {name}", f"enable {name}://inspect/#remote-debugging")

    if plat["wsl"]:
        mode = _wsl_networking()
        level = _OK if mode == "mirrored" else "--"
        _line(level, "wsl networking", mode + ("" if mode == "mirrored" else
              ", mirrored needed to reach Windows browsers and proxies"))

    if os.path.isdir(base_dir):
        names = [n for n in os.listdir(base_dir) if os.path.isdir(os.path.join(base_dir, n))]
        running = [n for n in names if browser.status(os.path.join(base_dir, n))]
        _line(_OK, "profiles", f"{len(names)}, {len(running)} running, {_du_mb(base_dir)} MB in {base_dir}")
    else:
        _line("--", "profiles", f"0 in {base_dir}")

    print("\nall good" if not failed else "\nfix the FAIL items above")
    return 1 if failed else 0
