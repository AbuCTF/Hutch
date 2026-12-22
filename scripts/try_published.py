#!/usr/bin/env python3
"""The newest release as someone with an older one gets it, and the way back.

Installs an older release with that release's own installer, signs in on a page of this computer, saves a secret
and connects an agent. Then the installer of the newest release runs over it, and `hutch update --back` returns.
After each of the three the sign-in, the secret and the agent's connection have to be there and to work.
Everything comes from GitHub's releases. It installs into the home folder, so it runs only where CI=true, on a
machine that is thrown away afterwards.

    python scripts/try_published.py [0.47.20]
"""

import hashlib
import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

WINDOWS = os.name == "nt"
HOME = pathlib.Path.home()
RELEASES = f"https://github.com/{os.environ.get('GITHUB_REPOSITORY') or 'AbuCTF/Hutch'}/releases"
SIGNED_IN = "signin=abc123 | t-777"
failed = []


class Site(http.server.BaseHTTPRequestHandler):
    """/login signs in, with a cookie and a stored token. Every other page shows both in its title."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        if self.path == "/login":
            self.send_header("Set-Cookie", "signin=abc123; Max-Age=31536000; Path=/")
            body = "<title>in</title><script>localStorage.setItem('token', 't-777')</script>"
        else:
            body = (f"<title>{self.headers.get('Cookie') or 'no cookie'}</title>"
                    "<script>document.title += ' | ' + localStorage.getItem('token')</script>")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


def latest():
    with urllib.request.urlopen(f"{RELEASES}/latest") as answer:  # GitHub sends it on to the tag's page
        return answer.url.rsplit("/v", 1)[1]


def install(version=None, **more):
    """Runs the installer of a release, as its README says to."""
    where = f"download/v{version}" if version else "latest/download"
    env = {**os.environ, "HUTCH_YES": "1", **more}
    if WINDOWS:
        command = ["pwsh", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                   f"irm {RELEASES}/{where}/install.ps1 | iex; exit $LASTEXITCODE"]
    else:
        with urllib.request.urlopen(f"{RELEASES}/{where}/install.sh") as answer:
            script = pathlib.Path(tempfile.mkdtemp()) / "install.sh"
            script.write_bytes(answer.read())
        command = ["sh", str(script)]
    subprocess.run(command, env=env, check=True, timeout=900)


def hutch(*args, text=None):
    places = [HOME / ".hutch/venv/bin/hutch.exe", HOME / ".hutch/venv/Scripts/hutch.exe"] if WINDOWS else [HOME / ".local/bin/hutch"]
    program = next(p for p in places if p.exists())
    done = subprocess.run([str(program), *args], input=text, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=300)
    if done.returncode:
        raise RuntimeError(f"hutch {' '.join(args)}: {done.stdout[-600:]}{done.stderr[-600:]}")
    return done.stdout


def last_line(text):
    return ([line for line in text.splitlines() if line.strip()] or [""])[-1].strip()


def sign_in_shown(site):
    hutch("browse", "work", "--headless")
    try:
        hutch("call", "work", "goto", f"{site}/who")  # in the tab it works in: an old release opens earlier tabs again
        return last_line(hutch("call", "work", "evaluate", "document.title")).strip('"')
    finally:
        time.sleep(1)
        hutch("stop", "work")


def server_of(settings):
    """Starts the server an agent's settings name and asks it what it is: (version, number of tools)."""
    entry = json.loads(settings.read_text("utf-8"))["mcpServers"]["hutch"]
    server = subprocess.Popen([entry["command"], *entry.get("args", [])], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
    threading.Timer(60, server.kill).start()

    def ask(number, method, params):
        server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}) + "\n")
        server.stdin.flush()
        while True:
            message = json.loads(server.stdout.readline())
            if message.get("id") == number:
                return message["result"]
    try:
        told = ask(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "try_published", "version": "0"}})
        server.stdin.write('{"jsonrpc": "2.0", "method": "notifications/initialized"}\n')
        return told["serverInfo"]["version"], len(ask(2, "tools/list", {})["tools"])
    finally:
        server.kill()


def check(what, got, wanted):
    ok = got == wanted if not callable(wanted) else wanted(got)
    print(f"  {'ok  ' if ok else 'FAIL'} {what}: {got}", flush=True)
    if not ok:
        failed.append(what)


def everything_is_there(title, version, site, settings, secrets):
    print(f"\n{title}", flush=True)
    check("version", last_line(hutch("--version")), f"hutch {version}")
    check("the sign-in in the profile", sign_in_shown(site), SIGNED_IN)
    check("the secret", hutch("secret", "list"), lambda text: "shop_password" in text)
    check("the secrets file is the same", hashlib.sha256(secrets.read_bytes()).hexdigest()[:12], everything_is_there.secrets)
    try:
        check("the agent's connection starts a server with tools", server_of(settings), lambda got: got[1] > 10)
    except Exception as error:
        check("the agent's connection starts a server with tools", repr(error), None)


def main():
    if os.environ.get("CI") != "true":
        sys.exit("this installs into your home folder; it runs only where CI=true")
    old = sys.argv[1] if len(sys.argv) > 1 else "0.47.20"
    new = latest()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    site = f"http://127.0.0.1:{server.server_port}"
    settings, secrets = HOME / ".cursor/mcp.json", HOME / ".hutch/secrets.json"

    print(f"Hutch {old}, with its own installer", flush=True)
    # without the old release's vision extra: on GitHub's Windows machine pip found no onnxruntime for the Python
    # that installer picks, and it then installs nothing
    install(old, HUTCH_REF=f"v{old}", HUTCH_SRC=f"{RELEASES}/download/v{old}/hutch-{old}.tar.gz",
            HUTCH_EXTRAS="mcp,patchright")
    hutch("create", "work", "--url", f"{site}/login")
    time.sleep(2)
    hutch("stop", "work")
    hutch("secret", "set", "shop_password", text="s3cret-value-12345")
    hutch("mcp", "install", "--client", "cursor")
    everything_is_there.secrets = hashlib.sha256(secrets.read_bytes()).hexdigest()[:12]
    everything_is_there(f"With Hutch {old}", old, site, settings, secrets)

    install()
    everything_is_there(f"After the installer of Hutch {new} ran over it", new, site, settings, secrets)

    print(hutch("update", "--back"), flush=True)
    everything_is_there(f"Back on Hutch {old}", old, site, settings, secrets)

    install()
    everything_is_there(f"And on Hutch {new} again", new, site, settings, secrets)
    if failed:
        sys.exit(f"\n{len(failed)} did not hold: {', '.join(failed)}")
    print("\nall of it held")


if __name__ == "__main__":
    main()
