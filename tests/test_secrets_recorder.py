import http.server
import json
import os
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest
import pytest_asyncio

from hutch import browser, secrets

_LOGIN = b"""<title>login</title>
<form action="/home" method="get">
  <label>Email <input name=email></label>
  <label>Password <input name=pw type=password></label>
  <label><input type=checkbox name=remember> Remember me</label>
  <select name=plan><option>free</option><option>pro</option></select>
  <button>Sign in</button>
</form>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        if self.path.startswith("/home"):
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            self.wfile.write(f"<title>home</title><pre id=got>{json.dumps(q)}</pre>".encode())
        else:
            self.wfile.write(_LOGIN)


@pytest.fixture(scope="module")
def site():
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


@pytest.fixture(autouse=True)
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("HUTCH_SECRETS", str(tmp_path / "secrets.json"))
    yield tmp_path / "secrets.json"


@pytest_asyncio.fixture
async def base(tmp_path):
    yield str(tmp_path / "profiles")
    for name in os.listdir(tmp_path / "profiles") if (tmp_path / "profiles").exists() else []:
        await browser.stop(str(tmp_path / "profiles" / name))


def test_vault_file_resolve_domains_and_redaction(vault):
    secrets.set_secret("pw", 'hunter"2', ["Example.com"])
    secrets.set_secret("token", "tok-123456")
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(vault).st_mode) == 0o600
    assert secrets.listing() == [{"name": "pw", "domains": ["example.com"], "kind": "secret"},
                                 {"name": "token", "domains": [], "kind": "secret"}]
    assert secrets.resolve("{{pw}}", "https://login.example.com/x") == 'hunter"2'
    assert secrets.resolve("Bearer {{ token }}", "http://anything") == "Bearer tok-123456"
    with pytest.raises(secrets.SecretError, match="not allowed on evil.com"):
        secrets.resolve("{{pw}}", "https://evil.com/example.com")
    with pytest.raises(secrets.SecretError, match="hutch secret set nope"):
        secrets.resolve("{{nope}}", "https://example.com")
    assert secrets.resolve("plain {text}", "x") == "plain {text}"
    out = secrets.redact(json.dumps({"a": 'pw is hunter"2', "b": "tok-123456"}))
    assert "hunter" not in out and "tok-123456" not in out and out.count("{{") == 2
    assert secrets.placeholder_for("tok-123456") == "{{token}}"
    secrets.remove("token")
    with pytest.raises(secrets.SecretError):
        secrets.remove("token")


def test_cli_secret_commands(tmp_path):
    env = {**os.environ, "HUTCH_SECRETS": str(tmp_path / "v.json")}
    run = lambda *a, input=None: subprocess.run([sys.executable, "-m", "hutch.cli", *a], input=input,
                                                capture_output=True, text=True, env=env, timeout=30)
    assert run("secret", "set", "gh", "--domain", "github.com", input="tok\n").stdout.startswith("Saved gh.")
    assert "gh" in run("secret", "list").stdout and "github.com" in run("secret", "list").stdout
    assert "tok" not in run("secret", "list").stdout
    assert run("secret", "rm", "gh").returncode == 0
    assert run("secret", "rm", "gh").stderr.startswith("hutch: no secret")


def test_totp_secret_matches_rfc6238_and_resolves_to_the_current_code():
    secrets.set_totp("site", "otpauth://totp/Example:alice?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ&digits=8",
                     ["example.com"])
    entry = json.load(open(secrets.path()))["site"]
    assert entry["kind"] == "totp" and entry["label"] == "Example:alice"
    assert secrets.totp(entry, 59) == "94287082" and secrets.totp(entry, 1111111109) == "07081804"
    before = time.time()
    code, left = secrets.code("site")
    assert len(code) == 8 and 0 < left <= 30
    assert secrets.resolve("{{site}}", "https://example.com/auth") in (code, secrets.totp(entry, before + 30))
    assert secrets.placeholder_for(code) == "{{site}}"
    assert secrets.listing()[0]["kind"] == "totp"
    with pytest.raises(secrets.SecretError, match="base32"):
        secrets.set_totp("bad", "not base32!")


_OTP = b"""<title>otp</title>
<form action="/check"><input name=code autocomplete=one-time-code><button>Verify</button></form>"""


class _TwoStep(http.server.BaseHTTPRequestHandler):
    """Password page, then a code page under /auth/totp/, then the dashboard: a common two-step shape."""
    def log_message(self, *a):
        pass

    def _page(self, body, cookie=None, location=None):
        self.send_response(302 if location else 200)
        if location:
            self.send_header("Location", location)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/auth/login"):
            return self._page(b"<form method=post action=/auth/login><input type=email name=email>"
                              b"<input type=password name=password><button type=submit>Log in</button></form>")
        if self.path.startswith("/auth/totp"):
            return self._page(b"<form method=post action=/auth/totp/check><input autocomplete=one-time-code name=c>"
                              b"<button type=submit>Verify</button></form>")
        if "sid=ok" in self.headers.get("Cookie", ""):
            return self._page(b"<h1>Welcome alice</h1>")
        return self._page(b"", location="/auth/login")

    def do_POST(self):
        body = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if self.path == "/auth/login":
            ok = body.get("email") == ["me@example.test"] and body.get("password") == ["pw-1234"]
            return self._page(b"", location="/auth/totp/abc" if ok else "/auth/login?bad")
        code = body.get("c", [""])[0]
        entry = json.load(open(secrets.path()))["site-otp"]
        if code in (secrets.totp(entry), secrets.totp(entry, time.time() - 30)):
            return self._page(b"", cookie="sid=ok; Path=/", location="/")
        return self._page(b"invalid code")


