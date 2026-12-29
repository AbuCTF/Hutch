#!/usr/bin/env python3
"""The installer as a stranger runs it: from a release, over HTTP, on a computer that has never seen Hutch.

Installs, opens a page, connects an agent, updates, survives a broken update, goes back a version and
uninstalls. The releases are built from this checkout and served on this computer; Python and the packages come
from the internet. It installs into the home folder and edits PATH, so it runs only where CI=true, on a machine
that is thrown away afterwards.

    python scripts/try_installer.py [powershell|pwsh]

Needs `pip install build` and Google Chrome.
"""

import functools
import hashlib
import http.server
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
WINDOWS = os.name == "nt"
HOME = pathlib.Path.home()
PROGRAM = HOME / ".hutch"
HUTCH = PROGRAM / "venv" / "bin" / "hutch.exe" if WINDOWS else HOME / ".local" / "bin" / "hutch"
SOURCES = ("hutch", "pyproject.toml", "README.md", "LICENSE", "NOTICE", "install.sh", "install.ps1")


class Releases(http.server.SimpleHTTPRequestHandler):
    latest = ""

    def translate_path(self, path):
        return super().translate_path(path.replace("/latest/download/", f"/download/v{self.latest}/"))

    def log_message(self, *args):
        pass


def release(folder, version, broken=False):
    source = folder / f"source-{version}"
    for name in SOURCES:
        item = ROOT / name
        if item.is_dir():
            shutil.copytree(item, source / name, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            source.mkdir(exist_ok=True)
            shutil.copy(item, source / name)
    project = source / "pyproject.toml"
    project.write_text(re.sub(r'(?m)^version = ".*"$', f'version = "{version}"', project.read_text("utf-8")), "utf-8")
    if broken:
        with open(source / "hutch" / "mcp.py", "a", encoding="utf-8") as f:
            f.write('\nraise RuntimeError("broken on purpose")\n')
    out = folder / "releases" / "download" / f"v{version}"
    subprocess.run([sys.executable, "-m", "build", "--wheel", "--outdir", str(out), str(source)], check=True,
                   stdout=subprocess.DEVNULL)
    for script in ("install.sh", "install.ps1"):
        shutil.copy(source / script, out)
    sums = "".join(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}\n" for f in sorted(out.iterdir()))
    (out / "SHA256SUMS").write_bytes(sums.encode())


def step(name):
    print(f"\n=== {name}", flush=True)


def hutch(*args, expect=0):
    print("$ hutch", *args, flush=True)
    done = subprocess.run([str(HUTCH), *args], stdout=subprocess.PIPE, encoding="utf-8", errors="replace", timeout=600)
    print(done.stdout, end="", flush=True)
    if done.returncode != expect:
        raise SystemExit(f"try_installer: hutch {' '.join(args)} exited with {done.returncode}, not {expect}")
    return done.stdout


def check(true, what):
    if not true:
        raise SystemExit(f"try_installer: {what}")


def on_path():
    if WINDOWS:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            try:
                return ".hutch" in winreg.QueryValueEx(key, "Path")[0]
            except FileNotFoundError:
                return False
    files = (HOME / n for n in (".profile", ".bash_profile", ".bashrc", ".zprofile", ".zshrc", ".zshenv"))
    return any("added by Hutch" in f.read_text("utf-8", "replace") for f in files if f.exists())


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    if os.environ.get("CI") != "true":
        raise SystemExit("try_installer: this installs into your home folder. It is meant for CI machines.")
    check(not PROGRAM.exists(), f"{PROGRAM} is there already")
    work = pathlib.Path(tempfile.mkdtemp(prefix="hutch-installer-"))
    step("Building three releases")
    release(work, "9.0.0")
    release(work, "9.1.0")
    release(work, "9.2.0", broken=True)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Releases, directory=str(work / "releases")))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    os.environ.update(HUTCH_RELEASES=url, HUTCH_YES="1")

    step("Refusing a different version before installation")
    wrong = work / "releases" / "download" / "v8.0.0"
    wrong.mkdir()
    shutil.copyfile(wrong.parent / "v9.0.0" / "SHA256SUMS", wrong / "SHA256SUMS")
    if WINDOWS:
        shell = sys.argv[1] if len(sys.argv) > 1 else "powershell"
        pinned = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "install.ps1")]
    else:
        pinned = ["sh", str(ROOT / "install.sh")]
    refused = subprocess.run(pinned, env={**os.environ, "HUTCH_REF": "8.0.0"}, timeout=60,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    check(refused.returncode == 1 and b"release metadata does not match" in refused.stdout,
          "a mismatched release must be refused")
    check(not PROGRAM.exists(), "a rejected release created an installation")

    step("Installing")
    (HOME / ".cursor").mkdir(exist_ok=True)
    settings = HOME / ".cursor" / "mcp.json"
    settings.write_text('{"mcpServers": {"other": {"command": "other"}}}\n', "utf-8")
    Releases.latest = "9.0.0"
    if WINDOWS:
        command = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                   f"$PSVersionTable.PSVersion.ToString(); irm {url}/latest/download/install.ps1 | iex; exit $LASTEXITCODE"]
    else:
        command = ["sh", "-c", f"curl -fsSL {url}/latest/download/install.sh | sh"]
    subprocess.run(command, timeout=900, check=True)
    check("9.0.0" in hutch("--version"), "9.0.0 is not installed")
    servers = json.loads(settings.read_text("utf-8"))["mcpServers"]
    check({"other", "hutch"} <= set(servers), f"Cursor's settings hold {set(servers)}")

    step("Using it")
    hutch("doctor")
    hutch("connect", "--check")
    page = work / "page.html"
    page.write_text("<title>It works</title><h1>It works</h1>", "utf-8")
    hutch("create", "kept")
    hutch("screenshot", "kept", str(work / "shot.png"), "--url", page.as_uri())
    check((work / "shot.png").read_bytes()[:4] == b"\x89PNG", "no picture was taken")
    hutch("close", "kept")

    step("Updating")
    Releases.latest = "9.1.0"
    hutch("update")
    check("9.1.0" in hutch("--version"), "9.1.0 is not in use")

    step("An update that is broken")
    Releases.latest = "9.2.0"
    hutch("update", expect=1)
    check("9.1.0" in hutch("--version"), "9.1.0 did not survive")
    versions = sorted(p.name for p in (PROGRAM / "versions").iterdir())
    check(versions == ["9.0.0", "9.1.0"], f"left over: {versions}")

    step("Going back")
    hutch("update", "--back")
    check("9.0.0" in hutch("--version"), "9.0.0 is not back")
    hutch("connect", "--check")

    step("Uninstalling")
    hutch("uninstall")
    for _ in range(60):
        left = [p for p in (HUTCH, PROGRAM / "venv", PROGRAM / "versions", PROGRAM / "python") if os.path.lexists(p)]
        if not left:
            break
        time.sleep(0.5)
    check(not left, f"still there: {left}")
    check((PROGRAM / "profiles" / "kept").is_dir(), "the profile is gone")
    check(not on_path(), "the PATH entry is still there")
    check(set(json.loads(settings.read_text("utf-8"))["mcpServers"]) == {"other"}, "Cursor's settings were not cleaned")
    print("\nINSTALLER OK", flush=True)


if __name__ == "__main__":
    main()
