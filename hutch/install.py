"""Where Hutch lives on this computer: setup, update, going back a version, and removing it.

``~/.hutch/versions/<version>`` holds one self-contained installation each, and ``~/.hutch/venv`` is a link to
the one in use, so switching is one step and the version before stays ready. install.sh and install.ps1 fetch
a version; everything after that happens here: `python -m hutch.install finish` tries it, switches to it and
runs setup.
"""

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

from . import __version__, browser, ui
from .ui import Fail

REPO = "https://github.com/AbuCTF/Hutch"
RELEASES = os.environ.get("HUTCH_RELEASES") or f"{REPO}/releases"
_WINDOWS = os.name == "nt"
_SCRIPTS = "Scripts" if _WINDOWS else "bin"
_EXE = ".exe" if _WINDOWS else ""
_COMMANDS = ("hutch", "hutch-mcp")
_PATH_NOTE = "# added by Hutch"


# ------------------------------------------------------------------ the folders

def home():
    """The folder this Hutch was installed into, also when HUTCH_HOME is no longer set."""
    if os.environ.get("HUTCH_HOME"):
        return os.path.abspath(os.path.expanduser(os.environ["HUTCH_HOME"]))
    parent = os.path.dirname(os.path.abspath(sys.prefix))
    if os.path.basename(parent) == "versions":
        return os.path.dirname(parent)
    return os.path.join(os.path.expanduser("~"), ".hutch")


def _current():
    return os.path.join(home(), "venv")


def _versions():
    return os.path.join(home(), "versions")


def _python(folder):
    return os.path.join(folder, _SCRIPTS, "python" + _EXE)


def _same(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def stable_path(path):
    """The same file by a name that still holds after an update: through ~/.hutch/venv, not versions/0.48.2."""
    folder = os.path.abspath(sys.prefix)
    if os.path.dirname(folder) == _versions() and _same(_current(), folder) and path.startswith(folder + os.sep):
        return _current() + path[len(folder):]
    return path


def _receipt():
    try:
        with open(os.path.join(home(), "install.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_receipt(**changes):
    data = {**_receipt(), **changes}
    path = os.path.join(home(), "install.json")
    with open(path + ".new", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(path + ".new", path)


def bin_dir():
    """The folder on the PATH. Windows won't replace or rename a program that runs, so there each version has a
    folder with the commands and the PATH goes through ~/.hutch/venv: switching versions touches no file."""
    if _WINDOWS:
        return os.path.join(_current(), "bin")
    return os.path.abspath(os.path.expanduser(
        os.environ.get("HUTCH_BIN") or _receipt().get("bin") or os.path.join("~", ".local", "bin")))


def _facts(folder):
    """What finish() wrote about an installed version, or {}."""
    try:
        with open(os.path.join(folder, "hutch.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _version_of(folder):
    known = _facts(folder).get("version")
    if known:
        return known
    try:
        out = subprocess.run([_python(folder), "-I", "-m", "hutch", "--version"], capture_output=True, text=True,
                             timeout=60, stdin=subprocess.DEVNULL).stdout
        return out.split()[1]
    except (OSError, IndexError, subprocess.TimeoutExpired):
        return None


def method():
    """How this Hutch got here: installer, uv, pipx, checkout or pip."""
    prefix = os.path.abspath(sys.prefix)
    if os.path.dirname(prefix) == _versions() or prefix == _current():
        return "installer"
    parts = os.path.normcase(prefix).replace("\\", "/")
    if "/uv/tools/" in parts:
        return "uv"
    if "/pipx/" in parts:
        return "pipx"
    from importlib import metadata
    with contextlib.suppress(Exception):
        origin = json.loads(metadata.distribution("hutch").read_text("direct_url.json") or "{}")
        if origin.get("dir_info", {}).get("editable"):
            return "checkout"
    return "pip"


# ------------------------------------------------------------------ switching versions

def _is_link(path):
    if os.path.islink(path):
        return True
    if not _WINDOWS:
        return False
    try:
        return bool(os.lstat(path).st_file_attributes & 0x400)  # a junction; os.path.islink doesn't count it
    except OSError:
        return False


def _drop_link(path):
    if _is_link(path):
        os.rmdir(path) if _WINDOWS else os.unlink(path)


def _point_at(folder):
    """Make ~/.hutch/venv lead to this version."""
    link = _current()
    if _WINDOWS:
        import _winapi
        _drop_link(link)
        try:
            _winapi.CreateJunction(folder, link)
        except OSError:
            with contextlib.suppress(OSError):
                os.rmdir(link)  # it makes the folder first and turns it into a link after that
            raise Fail(f"{home()} can't hold a link to a folder", "put HUTCH_HOME on an NTFS disk") from None
        return
    fresh = link + ".new"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(fresh)
    os.symlink(os.path.relpath(folder, home()), fresh)
    os.replace(fresh, link)


def _switch(folder):
    """Use the version in `folder` from now on. Returns the folder of the one used until now, or None."""
    link, before = _current(), None
    if _is_link(link):
        before = os.path.realpath(link) if os.path.isdir(link) else None
        if before and _same(before, folder):
            return None
    elif os.path.isdir(link):
        # an installation from before there were versions: the folder itself becomes one
        name = _version_of(link) or "before"
        before = os.path.join(_versions(), name)
        while os.path.exists(before):
            before += "-old"
        try:
            os.rename(link, before)
        except OSError:
            raise Fail("Hutch is in use, so it can't be replaced",
                       "close the agents and browsers that use it, then try again") from None
    try:
        _point_at(folder)
    except (OSError, Fail) as e:
        if before and not os.path.exists(link):
            with contextlib.suppress(OSError, Fail):
                _point_at(before)
        raise e if isinstance(e, Fail) else Fail(f"can't switch to the new version: {e.strerror}") from None
    return before


def _prune(*keep):
    """Remove versions other than these. One that is still running on Windows can't be, and goes next time."""
    kept = [os.path.realpath(k) for k in keep if k]
    for name in os.listdir(_versions()):
        folder = os.path.join(_versions(), name)
        if os.path.realpath(folder) not in kept:
            _remove_version(folder)
    pythons = os.path.join(home(), "python")
    used = [_base_python(folder) for folder in kept]
    if not all(used):
        return  # better too many than the one that is needed
    for name in os.listdir(pythons) if os.path.isdir(pythons) else ():
        folder = os.path.realpath(os.path.join(pythons, name))
        if name.startswith("cpython-") and not any(p == folder or p.startswith(folder + os.sep) for p in used):
            _drop_link(os.path.join(pythons, name))
            shutil.rmtree(folder, ignore_errors=True)


def _remove_version(folder):
    if _WINDOWS:
        # renaming fails while a program in it runs, and then all of it stays, not just what is locked
        try:
            os.rename(folder, folder + ".old")
        except OSError:
            return
        folder += ".old"
    shutil.rmtree(folder, ignore_errors=True)


def _base_python(folder):
    """The folder of the Python an environment was made from. Its own python is a link to that only on POSIX."""
    try:
        with open(os.path.join(folder, "pyvenv.cfg"), encoding="utf-8") as f:
            return os.path.realpath(re.search(r"^home\s*=\s*(.+?)\s*$", f.read(), re.M).group(1))
    except (OSError, AttributeError):
        return None


def _previous():
    """The version to go back to: the newest of the others that are still here."""
    now = os.path.realpath(_current())
    others = [os.path.join(_versions(), n) for n in (os.listdir(_versions()) if os.path.isdir(_versions()) else ())]
    others = [o for o in others if os.path.exists(_python(o)) and os.path.realpath(o) != now]
    kept = _receipt().get("previous")
    if kept and any(_same(o, kept) for o in others):
        return kept
    return max(others, key=os.path.getmtime, default=None)


# ------------------------------------------------------------------ the commands

def _is_ours(path):
    """Whether a command in the bin folder was put there by an installation in this home."""
    if os.path.islink(path):
        target = os.path.join(os.path.dirname(path), os.readlink(path))
        return os.path.abspath(target).startswith(home() + os.sep)
    with contextlib.suppress(OSError):
        with open(path, encoding="utf-8", errors="replace") as f:
            return home().lower() in f.read(4096).lower()
    return False


def _link_commands(folder):
    """Put hutch and hutch-mcp into the bin folder. Returns the names somebody else's program already has."""
    if _WINDOWS:
        os.makedirs(os.path.join(folder, "bin"), exist_ok=True)
        for name in _COMMANDS:
            shutil.copyfile(os.path.join(folder, _SCRIPTS, name + ".exe"), os.path.join(folder, "bin", name + ".exe"))
        for place in _commands():
            _unlink(place)
        return []
    where, taken = bin_dir(), []
    os.makedirs(where, exist_ok=True)
    for name in _COMMANDS:
        place = os.path.join(where, name)
        if os.path.lexists(place) and not _is_ours(place):
            if not ui.ask(f"{ui.path(place)} belongs to another program. Replace it?", default=False):
                taken.append(place)
                continue
        with contextlib.suppress(FileNotFoundError):
            os.unlink(place + ".new")
        os.symlink(os.path.join(_current(), _SCRIPTS, name), place + ".new")
        os.replace(place + ".new", place)
    _save_receipt(bin=where)
    return taken


def _commands():
    """The commands outside ~/.hutch. On Windows only earlier installers made some."""
    folder, ending = (os.path.expanduser(os.path.join("~", ".local", "bin")), ".cmd") if _WINDOWS else (bin_dir(), "")
    places = [os.path.join(folder, name + ending) for name in _COMMANDS]
    return [p for p in places if os.path.lexists(p) and _is_ours(p)]


# ------------------------------------------------------------------ PATH

def _on_path(folder):
    return any(entry and _same(entry, folder) for entry in os.environ.get("PATH", "").split(os.pathsep))


def on_path_in_new_terminals():
    """Whether Hutch is on the PATH that the next terminal gets; this one may be older."""
    if _WINDOWS:
        return any(_same(os.path.expandvars(p), bin_dir()) for p in _windows_path()[0])
    file = _shell_file()
    with contextlib.suppress(OSError), open(file or "", encoding="utf-8", errors="replace") as f:
        return _PATH_NOTE in f.read()
    return False


def _shell_file():
    """The file this person's shell reads, or None for a shell Hutch doesn't know."""
    user, shell = os.path.expanduser("~"), os.path.basename(os.environ.get("SHELL") or "")
    if shell == "zsh":
        return os.path.join(os.environ.get("ZDOTDIR") or user, ".zshrc")
    if shell == "bash":
        if sys.platform != "darwin":
            return os.path.join(user, ".bashrc")
        # on a Mac every terminal opens a login shell, which reads the first of these and no other
        logins = [os.path.join(user, n) for n in (".bash_profile", ".bash_login", ".profile")]
        return next(filter(os.path.exists, logins), logins[0])
    if shell == "fish":
        return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(user, ".config"), "fish", "conf.d", "hutch.fish")
    if shell in ("sh", "dash", "ksh"):
        return os.path.join(user, ".profile")
    return None


def _path_line(file, folder):
    user = os.path.expanduser("~")
    shown = "$HOME" + folder[len(user):] if folder.startswith(user + os.sep) else folder
    return f'fish_add_path "{shown}"' if file.endswith(".fish") else f'export PATH="{shown}:$PATH"'


def _add_to_path(folder):
    """Returns the file that was changed, or 'registry'."""
    if _WINDOWS:
        _edit_windows_path(lambda parts: [folder, *parts])
        _save_receipt(path=["registry"])
        return "registry"
    file = _shell_file()
    os.makedirs(os.path.dirname(file), exist_ok=True)
    text = ""
    with contextlib.suppress(FileNotFoundError), open(file, encoding="utf-8", errors="surrogateescape") as f:
        text = f.read()
    line = _path_line(file, folder)
    if line not in text:
        gap = "" if not text else "\n" if text.endswith("\n") else "\n\n"
        with open(file, "a", encoding="utf-8", errors="surrogateescape") as f:
            f.write(f"{gap}{_PATH_NOTE}\n{line}\n")
    _save_receipt(path=sorted({*_receipt().get("path", ()), file}))
    return file


def _path_places():
    """Where Hutch put itself on the PATH and still is."""
    out = []
    for place in _receipt().get("path", ()):
        if place == "registry":
            out.append(place)
            continue
        with contextlib.suppress(OSError), open(place, encoding="utf-8", errors="surrogateescape") as f:
            if _PATH_NOTE in f.read():
                out.append(place)
    return out


def _take_off_path(place):
    if place == "registry":
        _edit_windows_path(lambda parts: [p for p in parts if not _same(os.path.expandvars(p), bin_dir())])
        return
    with open(place, encoding="utf-8", errors="surrogateescape") as f:
        text = f.read()
    text = re.sub(rf"\n?{re.escape(_PATH_NOTE)}\n(?:export PATH=|fish_add_path ).*\n?", "", text)
    if place.endswith("hutch.fish") and not text.strip():
        os.unlink(place)
        return
    with open(os.path.realpath(place), "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write(text)


def _windows_path():
    """(entries, registry type) of the person's own PATH."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
    return [p for p in value.split(";") if p], kind


def _edit_windows_path(change):
    """Edit the person's own PATH in the registry, keeping its type: rewriting it expanded would freeze every
    %VARIABLE% in it. Then tell the programs that are open."""
    import ctypes
    import winreg
    parts, kind = _windows_path()
    fresh = change(parts)
    if fresh != parts:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_WRITE) as key:
            winreg.SetValueEx(key, "Path", 0, kind, ";".join(fresh))
    with contextlib.suppress(Exception):
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x1A, 0, "Environment", 2, 5000, None)


# ------------------------------------------------------------------ Chrome

def _chrome():
    """(path, version) of the browser Hutch uses by default, or (None, reason)."""
    try:
        path = browser.find_executable("chrome")
    except browser.BrowserError as e:
        return None, str(e)
    return path, browser.browser_version(path) or ""


def _sudo():
    return [] if not hasattr(os, "geteuid") or os.geteuid() == 0 else ["sudo"]


def _chrome_ways():
    """How Chrome can be installed here: [(what the person is asked, commands)], best first. Empty means by hand."""
    google = "https://dl.google.com/linux/direct/google-chrome-stable_current_"
    arm = browser.platform_summary()["machine"].lower() in ("aarch64", "arm64")
    if _WINDOWS:
        ways = [[["powershell", "-NoProfile", "-Command", "exit 0"], [sys.executable, "-I", "-m", "playwright", "install", "chrome"]]]
        if shutil.which("winget"):
            ways.insert(0, [["winget", "install", "--exact", "--id", "Google.Chrome", "--source", "winget", "--silent",
                             "--accept-source-agreements", "--accept-package-agreements"]])
        return "Windows may ask for permission", ways
    if sys.platform == "darwin":
        if shutil.which("brew"):
            return "with Homebrew", [[["brew", "install", "--cask", "google-chrome"]]]
        return "from Google", [[[sys.executable, "-I", "-m", "playwright", "install", "chrome"]]]
    asks = "it needs your password" if _sudo() else "from Google"
    if shutil.which("apt-get"):
        file = os.path.join(tempfile.gettempdir(), f"google-chrome-{os.getpid()}.deb")
        return asks, [[["curl", "-fsSL", "-o", file, f"{google}{'arm64' if arm else 'amd64'}.deb"],
                       [*_sudo(), "apt-get", "install", "-y", file]]]
    if shutil.which("dnf"):
        return asks, [[[*_sudo(), "dnf", "install", "-y", f"{google}{'aarch64' if arm else 'x86_64'}.rpm"]]]
    return "", []


def _run_logged(command, *, terminal=False):
    """Run a command with its output in the log. With terminal=True the person sees it and can type a password."""
    os.makedirs(os.path.join(home(), "logs"), exist_ok=True)
    if terminal:
        return subprocess.run(command).returncode
    with open(os.path.join(home(), "logs", "setup.log"), "a", encoding="utf-8") as log:
        log.write(f"\n== {' '.join(command)}\n")
        log.flush()
        return subprocess.run(command, stdout=log, stderr=log, stdin=subprocess.DEVNULL).returncode


def _setup_browser(offer):
    """True when a browser is ready."""
    path, version = _chrome()
    if path:
        ui.note(f"  {ui.mark('ok', sys.stderr)} Google Chrome {version}")
        return True
    note, ways = _chrome_ways()
    where = " in this Linux, since the one in Windows can't be used from here" if browser.is_wsl() else ""
    ui.note(f"  {ui.mark('warn', sys.stderr)} Google Chrome isn't installed{where}")
    if offer and ways and ui.ask(f"    Install it? {note[0].upper()}{note[1:]}."):
        for commands in ways:
            if _try_install(commands):
                path, version = _chrome()
                if path:
                    ui.note(f"  {ui.mark('ok', sys.stderr)} Google Chrome {version}")
                    return True
        ui.note("    That didn't work. Get it from https://www.google.com/chrome and run hutch setup again.")
    elif offer and not ways:
        ui.note("    Install it from https://www.google.com/chrome, or as google-chrome from your package manager.")
    try:
        browser.find_executable("chromium")
    except browser.BrowserError:
        if not ui.ask("    Get Chromium, the open source version, to use until then? About 180 MB.", unattended=True):
            return False
        with contextlib.suppress(Fail), ui.progress("Downloading Chromium"):
            if _run_logged([sys.executable, "-I", "-m", "playwright", "install", "chromium", "--no-shell"]):
                raise Fail("the download failed") from None
    try:
        browser.find_executable("chromium")
    except browser.BrowserError:
        return False
    ui.note(f"  {ui.mark('ok', sys.stderr)} Chromium, for profiles made with --browser chromium")
    return True


def _try_install(commands):
    for command in commands:
        password = command[0] == "sudo" and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode
        if password and subprocess.run(["sudo", "-v"]).returncode:
            return False
        try:
            with ui.progress("Installing Google Chrome", done="Installed Google Chrome"):
                if _run_logged(command):
                    raise Fail("it failed")
        except (Fail, OSError):
            return False
    return True


# ------------------------------------------------------------------ setup

def cmd_setup(args):
    setup(offer_chrome=not args.no_chrome and os.environ.get("HUTCH_NO_CHROME") != "1", fresh=args.fresh)


def setup(*, offer_chrome=True, fresh=False):
    """Bring this computer to a working Hutch, asking before each change outside ~/.hutch."""
    from . import clients, doctor
    todo, works = [], False
    if not fresh:
        ui.note(ui.paint("Hutch", "bold", stream=sys.stderr) + f" {__version__}\n")
    if _setup_browser(offer_chrome):
        try:
            with ui.progress("Opening a test page") as step:
                seconds, name = doctor.open_test_page()
                step.done = f"{name} opened a test page in {seconds:.1f} s"
            works = True
        except Fail as e:
            ui.note(f"    {e.message}")
            todo.append("Find out why the browser doesn't start: hutch doctor")
    else:
        todo.append("Get a browser: install Google Chrome from https://www.google.com/chrome")
    if method() == "installer":
        _setup_path(todo)

    rows = clients.states()
    missing = [r["agent"] for r in rows if not r["connected"] or r["problem"] or r["outdated"]]
    fine = [r["label"] for r in rows if r["agent"] not in missing]
    if fine:
        ui.note(f"  {ui.mark('ok', sys.stderr)} {ui.listing(fine)} {'has' if len(fine) == 1 else 'have'} Hutch")
    if missing:
        labels = ui.listing(clients.AGENTS[n].label for n in missing)
        question = f"Connect Hutch to {labels}?" if len(missing) < 4 else f"Found {labels}.\n    Connect Hutch to them?"
        if ui.ask(f"  {ui.mark('warn', sys.stderr)} {question}"):
            try:
                todo += clients.connect(missing)
            except Fail as e:
                ui.note(ui.fail_text(e.message, e.hint))
                todo.append("Connect the rest: hutch connect")
        else:
            todo.append("Connect your agents: hutch connect")

    ui.note()
    if todo:
        ui.say("Left to do:")
        for line in todo:
            ui.say(f"  {line}")
        ui.say()
    if not works:
        raise SystemExit(1)
    extra = "" if _chrome()[0] else " --browser chromium"
    window = "" if browser.platform_summary()["display"] else " --headless"
    ui.say(f"Hutch is ready. Open a browser:\n\n  hutch open work https://example.com{window}{extra}\n")


def _setup_path(todo):
    where = bin_dir()
    if _on_path(where):
        first = shutil.which("hutch")
        if first and not _same(os.path.dirname(first), where):
            ui.note(f"  {ui.mark('warn', sys.stderr)} Typing hutch starts {ui.path(first)}, another program with that name")
            todo.append(f"Use this one by its full name, {ui.path(os.path.join(where, 'hutch'))}, or put {ui.path(where)} first in your PATH")
        else:
            ui.note(f"  {ui.mark('ok', sys.stderr)} The hutch command is on your PATH")
        return
    file = None if _WINDOWS else _shell_file()
    here = "to your PATH" if _WINDOWS else f"to your PATH, in {ui.path(file)}" if file else ""
    by_hand = f'Put it on your PATH: export PATH="{where}:$PATH"'
    if not here:
        ui.note(f"  {ui.mark('warn', sys.stderr)} {ui.path(where)} is not on your PATH, and Hutch doesn't know this shell")
        todo.append(by_hand)
    elif on_path_in_new_terminals():
        ui.note(f"  {ui.mark('ok', sys.stderr)} The hutch command is on your PATH in new terminals")
    elif ui.ask(f"  {ui.mark('warn', sys.stderr)} {ui.path(where)} holds the hutch command and is not on your PATH.\n    Add it {here}?"):
        _add_to_path(where)
        ui.note(f"  {ui.mark('ok', sys.stderr)} Added {ui.path(where)} {here}")
        todo.append("Open a new terminal, so that it finds the hutch command")
    else:
        todo.append(by_hand if not _WINDOWS else f"Add {where} to your PATH")


def _use_from_now_on(folder):
    """Switch to the version in `folder`, commands included. Returns (the folder used before, commands that
    belong to another program). When it fails, the version before is in use as if nothing had happened."""
    old = os.path.realpath(_current()) if _is_link(_current()) else None
    taken = _link_commands(folder)
    try:
        before = _switch(folder)
    except BaseException:
        if old and os.path.isdir(old):
            _link_commands(old)
        raise
    if before:
        _save_receipt(previous=before)
    return before, taken


def finish(ref, source, extras):
    """Called by the install scripts with the Python of the version they just fetched."""
    from . import clients
    folder, updating = os.path.abspath(sys.prefix), os.environ.get("HUTCH_UPDATE") == "1"
    os.environ["HUTCH_HOME"] = home()
    try:
        if "mcp" in extras or "all" in extras:
            with ui.progress("Trying it", done=f"Hutch {__version__} works"):
                seen = clients.probe(clients.Server(os.path.join(folder, _SCRIPTS, "hutch-mcp" + _EXE)), timeout=90)
                if not seen["ok"]:
                    raise Fail(f"the new version doesn't work here: {seen['error']}", "report it at " + REPO + "/issues")
        with open(os.path.join(folder, "hutch.json"), "w", encoding="utf-8") as f:
            json.dump({"version": __version__, "ref": ref, "source": source, "extras": extras}, f, indent=2)
        before, taken = _use_from_now_on(folder)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    _prune(folder, before)
    for place in taken:
        name = os.path.basename(place)
        ui.note(f"  {ui.mark('warn', sys.stderr)} {ui.path(place)} stays another program. Hutch's own is {ui.path(os.path.join(_current(), _SCRIPTS, name))}")
    if updating:
        _say_updated(before)
        return
    setup(offer_chrome=os.environ.get("HUTCH_NO_CHROME") != "1", fresh=True)


def _say_updated(before):
    was = _version_of(before) if before else None
    ui.say(f"\nHutch {__version__} is in use{f', instead of {was}' if was and was != __version__ else ''}.")
    if was:
        ui.say("Agents and browsers that are open keep the old version until you restart them.\n"
               "To return to it: hutch update --back")


# ------------------------------------------------------------------ update

def _fetch(url):
    """A small text file. curl knows the computer's proxy and certificates better than Python does."""
    if shutil.which("curl"):
        done = subprocess.run(["curl", "-fsSL", "--retry", "1", "--connect-timeout", "10", "--max-time", "60", url],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace")
        if done.returncode:
            raise OSError((done.stderr.strip().splitlines() or [f"curl stopped with {done.returncode}"])[-1])
        return done.stdout
    import urllib.request
    with urllib.request.urlopen(url, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def latest():
    """The version of the latest release."""
    try:
        found = re.search(r"hutch-([0-9][^-\s]*)-\S+\.whl", _fetch(f"{RELEASES}/latest/download/SHA256SUMS"))
    except OSError as e:
        raise Fail(f"can't look up the latest version: {e}", "check that this computer reaches github.com") from None
    if not found:
        raise Fail("the latest release doesn't say which version it is", f"see {RELEASES}")
    return found.group(1)


def _order(version):
    return [int(n) for n in re.findall(r"\d+", version or "")]


def _is_latest(newest):
    same = _order(newest) == _order(__version__)
    return f"Hutch {__version__} is " + ("the latest version." if same else f"newer than the latest release, {newest}.")


def cmd_update(args):
    how = method()
    if args.back:
        if how != "installer":
            raise Fail("going back works only for a Hutch from its own installer", _other_way(how))
        _go_back()
        return
    if args.check:
        newest = latest()
        newer = _order(newest) > _order(__version__)
        if args.json:
            ui.data({"version": __version__, "latest": newest, "update": newer})
        else:
            ui.out(f"Hutch {newest} is out, you have {__version__}. To get it: {'hutch update' if how == 'installer' else _other_way(how)}"
                   if newer else _is_latest(newest))
        return
    if how != "installer":
        raise Fail({"uv": "this Hutch was installed with uv", "pipx": "this Hutch was installed with pipx",
                    "checkout": "this Hutch runs from a checkout of its code"}.get(how, "this Hutch was installed with pip"),
                   f"update it with: {_other_way(how)}")
    wanted = args.version
    if not wanted and _facts(sys.prefix).get("ref") in ("master", "main"):
        wanted = "master"
    if not wanted:
        wanted = latest()
        if _order(wanted) <= _order(__version__):
            ui.say(_is_latest(wanted))
            return
    if re.match(r"v?\d+\.\d+", wanted):
        number = wanted.lstrip("v")
        if number == __version__:
            ui.say(f"Hutch {__version__} is already in use.")
            return
        for name in os.listdir(_versions()):
            folder = os.path.join(_versions(), name)
            if _facts(folder).get("version") == number and os.path.exists(_python(folder)):
                _use(folder)
                return
        ui.note(f"Hutch {__version__} to {number}\n" + ui.paint(f"What changed: {REPO}/releases/tag/v{number}", "dim", stream=sys.stderr) + "\n")
        wanted = "v" + number
    _run_installer(wanted)


def _other_way(how):
    package = f"hutch[all] @ {REPO}/archive/master.tar.gz"
    if how == "checkout":
        return f"git -C {os.path.dirname(os.path.dirname(os.path.abspath(__file__)))} pull"
    return {"uv": "uv tool upgrade hutch", "pipx": "pipx upgrade hutch"}.get(
        how, f'{sys.executable} -m pip install --upgrade "{package}"')


def _go_back():
    folder = _previous()
    if not folder:
        raise Fail("there is no earlier version on this computer", "get one by its number, for example: hutch update 0.47.20")
    _use(folder)


def _use(folder):
    """Switch to a version that is already here."""
    number = _version_of(folder)
    if not number:
        raise Fail(f"the version in {ui.path(folder)} doesn't start any more", "get one by its number, for example: hutch update 0.47.20")
    _use_from_now_on(folder)
    ui.say(f"Hutch {number} is in use, instead of {__version__}.")
    if os.path.exists(os.path.join(_site_packages(folder), "hutch", "install.py")):
        ui.say("To return: hutch update --back")
    else:
        ui.say("It is from before hutch update existed. To return: curl -fsSL https://hutch.abu.rocks | sh")


def _site_packages(folder):
    if _WINDOWS:
        return os.path.join(folder, "Lib", "site-packages")
    import glob
    return next(iter(glob.glob(os.path.join(folder, "lib", "python*", "site-packages"))), folder)


def _run_installer(ref):
    """The install script that belongs to the version that is wanted knows best how to install it. Older ones
    don't know about versions side by side, so those get the script of the latest release."""
    script = "install.ps1" if _WINDOWS else "install.sh"
    source = f"{RELEASES}/latest/download/{script}"
    if ref == "master":
        source = f"https://raw.githubusercontent.com/AbuCTF/Hutch/master/{script}"
    try:
        text = _fetch(source)
    except OSError as e:
        raise Fail(f"can't download the installer: {e}", "check that this computer reaches github.com") from None
    env = {**os.environ, "HUTCH_UPDATE": "1", "HUTCH_REF": ref, "HUTCH_HOME": home()}
    if not _WINDOWS:
        env["HUTCH_BIN"] = bin_dir()
    env.setdefault("HUTCH_EXTRAS", _facts(sys.prefix).get("extras") or "all")
    env.pop("HUTCH_SRC", None)
    env.pop("PSModulePath", None)  # PowerShell 7 leaves its own modules there, which Windows PowerShell can't load
    if ui.assume_yes:
        env["HUTCH_YES"] = "1"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = os.path.join(tmp, script)
        with open(path, "w", encoding="utf-8-sig" if _WINDOWS else "utf-8", newline="\n") as f:
            f.write(text)
        command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path] if _WINDOWS else ["sh", path]
        raise SystemExit(subprocess.run(command, env=env).returncode)


# ------------------------------------------------------------------ uninstall

def _size(paths):
    """Bytes these take on the disk. uv links files instead of copying them, so each counts once."""
    seen, total = set(), 0
    for path in paths:
        for folder, _dirs, files in os.walk(path) if os.path.isdir(path) and not _is_link(path) else [(os.path.dirname(path), (), [os.path.basename(path)])]:
            for name in files:
                with contextlib.suppress(OSError):
                    st = os.lstat(os.path.join(folder, name))
                    if (st.st_dev, st.st_ino) not in seen or not st.st_ino:
                        seen.add((st.st_dev, st.st_ino))
                        total += st.st_size
    return total


def _data():
    """What belongs to the person, as [(description, path)]: only --profiles deletes it."""
    from . import config, secrets
    from .artifacts import _DEFAULT_ARTIFACTS_DIR
    from .pool import default_base_dir
    count = len([n for n in os.listdir(default_base_dir()) if not n.startswith(".")]) if os.path.isdir(default_base_dir()) else 0
    places = [(ui.plural(count, "profile") + f" with {'its' if count == 1 else 'their'} sign-ins" if count else "", default_base_dir()),
              ("recordings", _DEFAULT_ARTIFACTS_DIR), ("secrets", secrets.path()), ("settings", config.path()),
              *(("collected challenges", os.path.join(home(), n)) for n in ("hcaptcha", "recaptcha"))]
    return [(what, path) for what, path in places if what and os.path.exists(path)]


def cmd_uninstall(args):
    from . import clients
    how = method()
    if how != "installer":
        raise Fail("this Hutch did not come from its own installer",
                   {"uv": "remove it with: uv tool uninstall hutch", "pipx": "remove it with: pipx uninstall hutch",
                    "checkout": "remove it by deleting the checkout"}.get(how, f"remove it with: {sys.executable} -m pip uninstall hutch"))
    program = [p for p in (_versions(), _current(), *(os.path.join(home(), n) for n in ("python", "uv", "logs", "install.json")),
                           os.path.expanduser("~/.cache/hutch")) if os.path.lexists(p)]
    commands = _commands()
    paths = _path_places()
    agents = [r for r in clients.states() if r["connected"] and _belongs_here(r.get("command"))]
    data = _data()

    ui.out("This removes:")
    rows = [("the program", f"{ui.path(home())}, {ui.size(_size(program))}")]
    if commands:
        rows.append(("the commands", f"{ui.listing(os.path.splitext(os.path.basename(c))[0] for c in commands)} in {ui.path(os.path.dirname(commands[0]))}"))
    if paths:
        rows.append(("the PATH entry", ui.listing("your user settings" if p == "registry" else ui.path(p) for p in paths)))
    if agents:
        rows.append(("the connection", f"to {ui.listing(r['label'] for r in agents)}"))
    if args.profiles:
        rows += [("your " + ("data" if "profile" in what else what), f"{what}, {ui.path(path)}" if "profile" in what else ui.path(path)) for what, path in data]
    for what, where in rows:
        ui.out(f"  {what.ljust(15)}  {where}")
    if data and not args.profiles:
        ui.out(f"\nIt keeps {ui.listing(what for what, _ in data)}, in {ui.path(home())}.\nTo delete those too: hutch uninstall --profiles")
    if args.dry_run:
        return
    ui.out()
    if args.profiles and data and not (ui.can_ask() or ui.assume_yes):
        raise Fail("deleting your profiles needs a yes", "add --yes")
    question = "Remove Hutch and delete all of this? The sign-ins can't be brought back." if args.profiles and data else "Remove Hutch?"
    if not ui.ask(question, default=not (args.profiles and data), unattended=True):
        ui.say("Nothing was removed.")
        return

    if agents:
        with contextlib.suppress(Fail):
            clients.disconnect([r["agent"] for r in agents])
    for place in paths:
        with contextlib.suppress(OSError):
            _take_off_path(place)
    if args.profiles:
        _close_browsers()
        for _what, path in data:
            shutil.rmtree(path, ignore_errors=True) if os.path.isdir(path) else _unlink(path)
    left = _delete_program([*commands, *program])
    ui.say()
    with contextlib.suppress(OSError):
        os.rmdir(home())
    if left:
        ui.say("Hutch is removed. The last files disappear in a few seconds.")
    else:
        ui.say("Hutch is removed.")
    if data and not args.profiles:
        ui.say(f"Your profiles are still in {ui.path(home())}. Installing Hutch again finds them.")


def _belongs_here(command):
    return bool(command) and (os.path.abspath(command).startswith(home() + os.sep) or
                              os.path.realpath(command).startswith(os.path.realpath(home()) + os.sep) or
                              os.path.dirname(os.path.abspath(command)) == bin_dir())


def _unlink(path):
    with contextlib.suppress(OSError):
        os.unlink(path)


def _close_browsers():
    import asyncio
    from .pool import default_base_dir
    for name in os.listdir(default_base_dir()) if os.path.isdir(default_base_dir()) else ():
        folder = os.path.join(default_base_dir(), name)
        if os.path.isdir(folder) and browser.status(folder):
            with contextlib.suppress(Exception):
                asyncio.run(browser.stop(folder))


def _delete_program(program):
    """Delete the program, itself last. Windows won't delete what is running, so there a small command does it
    once this process has ended. Returns what is left for that."""
    for path in program:
        if _is_link(path):
            _drop_link(path)
        elif os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            _unlink(path)
    left = [p for p in program if os.path.lexists(p)]
    if left and _WINDOWS:
        steps = " & ".join(f'rmdir /s /q "{p}"' if os.path.isdir(p) else f'del /f /q "{p}"' for p in left)
        subprocess.Popen(f'cmd /c "ping -n 4 127.0.0.1 >nul & {steps} & rmdir "{home()}""', cwd=os.environ.get("SystemRoot"),
                         creationflags=0x00000008 | 0x08000000, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return left


def main():
    p = argparse.ArgumentParser(prog="python -m hutch.install")
    sub = p.add_subparsers(dest="action", required=True)
    f = sub.add_parser("finish")
    for option in ("--ref", "--source", "--extras"):
        f.add_argument(option, default="")
    args = p.parse_args()
    ui.prepare_streams()
    ui.configure(yes=os.environ.get("HUTCH_YES") == "1")
    try:
        finish(args.ref, args.source, args.extras)
    except KeyboardInterrupt:
        sys.exit(130)
    except Fail as e:
        ui.note()
        ui.error(e)
        sys.exit(e.code)


if __name__ == "__main__":
    main()
