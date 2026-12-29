"""Native Windows offline validation. Run with python -I -B, see WINDOWS_AGENT_PROMPT.md."""

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time

REPO = Path(__file__).resolve().parents[1]


def validate(value):
    p = Path(value)
    if (not p.is_absolute() or p.parent != REPO or not re.fullmatch(r"\.windows-test-[a-zA-Z0-9_-]+", p.name)
            or p == Path.home() or os.path.lexists(p) or p.resolve() != p or str(p).startswith("\\\\")):
        raise ValueError("use a new absolute .windows-test-NAME directly inside this checkout")
    return p


def linked(p):
    info = p.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def inventory(folder):
    if linked(folder):
        raise ValueError("redirected directory")
    for child in folder.iterdir():
        if linked(child):
            raise ValueError("redirected child")
        if child.is_dir():
            yield from inventory(child)
        else:
            yield child


def identity(path):
    st = path.stat()
    return st.st_dev, st.st_ino


class Run:
    def __init__(self, root):
        self.root = validate(root)
        self.root.mkdir(mode=0o700)
        self.marker = root / ".owner"
        self.token = secrets.token_hex(24)
        with self.marker.open("x") as marker:
            marker.write(self.token)
        self.work = root / "work"
        self.work.mkdir()
        self.original = identity(root), identity(self.work)

    def remove(self, path):
        if (path != self.work or path.parent != self.root or self.root.parent != REPO
                or any(linked(p) for p in (self.root, path, self.marker))
                or path.resolve() != path or self.original != (identity(self.root), identity(path))
                or self.marker.read_text() != self.token):
            raise ValueError("ownership changed")
        list(inventory(path))
        shutil.rmtree(path)

    def environment(self):
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT") if k in os.environ}
        env.update(PATH=os.pathsep.join([str(Path(sys.executable).parent), str(Path(env.get("SystemRoot", "/")) / "System32")]),
                   PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
                   PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", NO_PROXY="127.0.0.1,localhost")
        for group, name in [("HOME USERPROFILE", "home"), ("TEMP TMP TMPDIR", "temp"),
                            ("APPDATA", "roaming"), ("LOCALAPPDATA", "local"), ("PIP_CACHE_DIR", "cache"),
                            ("HUTCH_HOME", "hutch-home"), ("HUTCH_BASE_DIR", "profiles"),
                            ("PLAYWRIGHT_BROWSERS_PATH", "browsers"), ("XDG_CACHE_HOME", "xdg-cache"),
                            ("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data")]:
            folder = self.work / name
            folder.mkdir(exist_ok=True)
            env.update(dict.fromkeys(group.split(), str(folder)))
        return env


def job_counter():
    # Only this process and descendants are counted. Never enumerate other processes.
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.restype = ctypes.c_void_p
    job = ctypes.c_void_p(api.CreateJobObjectW(None, None))
    if not job or not api.AssignProcessToJobObject(job, ctypes.c_void_p(-1)):
        raise OSError("job unavailable")

    class Accounting(ctypes.Structure):
        _fields_ = [("times", ctypes.c_longlong * 4), ("faults", ctypes.c_uint32),
                    ("total", ctypes.c_uint32), ("active", ctypes.c_uint32), ("ended", ctypes.c_uint32)]

    def count():
        info = Accounting()
        if not api.QueryInformationJobObject(job, 1, ctypes.byref(info), ctypes.sizeof(info), None):
            raise OSError("job query failed")
        return info.active - 1
    return count


def find_chrome():
    for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if base := os.environ.get(key):
            path = Path(base) / "Google/Chrome/Application/chrome.exe"
            if path.is_absolute() and not str(path).startswith("\\\\") and path.is_file():
                return path


class Blocked(Exception):
    pass


def prepare(work, lock):
    cache = work / "wheels"
    cache.mkdir()
    source = REPO / ".windows-wheelhouse"
    for name, digest in lock.items():
        if not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", name):
            raise ValueError("invalid artifact")
        wheel = source / name
        if not wheel.is_file() or linked(source) or linked(wheel):
            raise Blocked("OFFLINE_CACHE_MISS")
        local = cache / name
        shutil.copyfile(wheel, local)
        if hashlib.sha256(local.read_bytes()).hexdigest() != digest:
            raise Blocked("UNTRUSTED_WHEEL")
    return cache


def execute(run, report, env):
    work = run.work
    cases = report["cases"]
    chrome = find_chrome()
    report["chromeFound"] = bool(chrome)
    if sys.version_info[:2] != (3, 14) or platform.machine().lower() not in ("amd64", "x86_64") or sys.maxsize < 2**32:
        raise Blocked("NEED_CPYTHON_314_X64")
    lock = json.loads((REPO / "scripts/windows_wheels.json").read_text())
    cache = prepare(work, lock)
    report["wheelBytes"] = sum(p.stat().st_size for p in cache.iterdir())
    source = work / "source"
    source.mkdir()
    for file in ("LICENSE", "NOTICE", "README.md", "pyproject.toml"):
        shutil.copyfile(REPO / file, source / file)
    for file in inventory(REPO / "hutch"):
        if "__pycache__" not in file.parts and file.suffix in (".py", ".npz", ".json"):
            dest = source / file.relative_to(REPO)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, dest)

    def command(case, *args, timeout=180):
        start = time.monotonic()
        result = subprocess.run(args, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=timeout)
        cases.append(dict(name=case, state="pass" if not result.returncode else "fail",
                          ms=round((time.monotonic()-start)*1000)))
        if result.returncode:
            raise RuntimeError(case)

    slot = work / "venv"
    python = slot / "Scripts/python.exe"
    command("venv", sys.executable, "-I", "-B", "-m", "venv", slot)
    pip = (python, "-I", "-B", "-m", "pip")
    offline = ("--no-index", "--find-links", cache, "--no-build-isolation", "--no-compile")
    command("build_tools", *pip, "install", *offline, "setuptools", "packaging")
    command("clean_install", *pip, "install", *offline, source)
    command("repeat_install", *pip, "install", *offline, "hutch")
    command("offline_repair", *pip, "install", *offline, "--force-reinstall", source)
    command("dependency_check", *pip, "check")
    report["venvBytes"] = sum(p.stat().st_size for p in inventory(slot))
    if chrome:
        env["HUTCH_CHROME"] = str(chrome)
    command("fixture_runner", python, "-I", "-B", REPO / "scripts/windows_fixtures.py", timeout=240)
    data = json.loads((work / "cases.json").read_text())
    cases.extend(data["cases"])
    report["versions"] = data["versions"]
    command("uninstall", *pip, "uninstall", "-y", "hutch")
    command("verify_removal", python, "-I", "-c",
            "import importlib.util,sys;sys.exit(importlib.util.find_spec('hutch') is not None)")


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        root = validate(args.root)
    except (ValueError, OSError):
        print('{"code":"INVALID_ROOT"}')
        return 2
    if args.dry_run:
        print(json.dumps({"dryRun": True, "root": str(root), "creates": ["work", "report.json", "summary.md"]}))
        return 0
    if (sys.platform != "win32" or hasattr(ctypes.windll.ntdll, "wine_get_version")
            or os.environ.get("WSL_INTEROP") or os.environ.get("WSL_DISTRO_NAME")):
        print('{"code":"NATIVE_WINDOWS_REQUIRED"}')
        return 2
    if ctypes.windll.shell32.IsUserAnAdmin():
        print('{"code":"USE_STANDARD_USER"}')
        return 2
    start = time.monotonic()
    run = Run(root)
    report = dict(schema=1, python=platform.python_version(), architecture=platform.machine(),
                  cases=[], root=str(root), paths={}, processLeaks=None, fileLeaks=None, cleanup="blocked")
    count = None
    try:
        count = job_counter()
        env = run.environment()
        report["paths"] = {k: env[k] for k in ("HOME", "TEMP", "HUTCH_BASE_DIR", "PIP_CACHE_DIR")}
        report["paths"]["venv"] = str(run.work / "venv")
        execute(run, report, env)
    except Blocked as exc:
        report["cases"].append(dict(name="prerequisite", state="block", code=str(exc)))
    except Exception as exc:
        report["cases"].append(dict(name="runner", state="fail", code=type(exc).__name__))
    try:
        if count:
            end = time.monotonic() + 10
            while count() and time.monotonic() < end:
                time.sleep(.1)
            report["processLeaks"] = count()
        if not report["processLeaks"]:
            run.remove(run.work)
            report.update(cleanup="pass", fileLeaks=0)
    except (ValueError, OSError):
        report["cleanup"] = "fail"
    if report["cleanup"] != "pass":
        try:
            report["fileLeaks"] = sum(1 for _ in inventory(run.work))
        except (ValueError, OSError):
            pass
    report["ms"] = round((time.monotonic()-start)*1000)
    states = [item["state"] for item in report["cases"]] + [report["cleanup"]]
    state = "fail" if "fail" in states or report["processLeaks"] else "block" if "block" in states else "pass"
    report["state"] = state
    with (root / "report.json").open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    with (root / "summary.md").open("x", encoding="utf-8") as f:
        f.write(f"# Windows validation · {state}\n\n")
        for key, value in report.items():
            if key != "cases":
                f.write(f"- {key} = {value}\n")
        for case in report["cases"]:
            f.write(f"- {case['name']} {case['state']} {case.get('ms', 'unknown')} ms {case.get('code', '')}\n")
    print(json.dumps({"state": state, "report": str(root / "report.json")}))
    return {"pass": 0, "fail": 1, "block": 3}[state]


if __name__ == "__main__":
    sys.exit(main())
