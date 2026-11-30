import http.server
import os
import tempfile
import threading

import pytest
import pytest_asyncio

from hutch import secrets as secrets_mod
from hutch.pool import Pool

# localhost is a secure context, so navigator.credentials is available and "localhost" is a valid rpId
_CREATE = r"""
(async () => {
  const c = await navigator.credentials.create({publicKey: {
    challenge: new Uint8Array([1,2,3,4]),
    rp: {name: "Test", id: "localhost"},
    user: {id: new Uint8Array([5,6,7,8]), name: "u@test", displayName: "U"},
    pubKeyCredParams: [{type: "public-key", alg: -7}],
    authenticatorSelection: {authenticatorAttachment: "platform", residentKey: "required",
                             userVerification: "required"},
    timeout: 20000, attestation: "none"
  }});
  return c ? c.id : null;
})()
"""

_GET = r"""
(async () => {
  const a = await navigator.credentials.get({publicKey: {
    challenge: new Uint8Array([9,10,11,12]), rpId: "localhost",
    userVerification: "required", timeout: 20000
  }});
  return a ? a.id : null;
})()
"""

_UVPAA = "PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable()"


@pytest_asyncio.fixture
async def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("content-type", "text/html")
            self.end_headers()
            self.wfile.write(b"<title>pk</title>")

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_port}/"
    srv.shutdown()


@pytest_asyncio.fixture
async def base(tmp_path, monkeypatch):
    monkeypatch.setenv("HUTCH_SECRETS", str(tmp_path / "secrets.json"))
    yield str(tmp_path / "profiles")


@pytest.mark.asyncio
async def test_passkey_create_export_then_restore_and_log_in(base, site):
    async with Pool(base_dir=base) as pool:
        a = await pool.create("pk", headless=True)
        await a.goto(site)
        await a.add_virtual_authenticator()
        created = await a.evaluate(_CREATE)
        assert created, "passkey creation should succeed with a virtual authenticator"
        exported = await a.export_credentials()
        assert exported["saved"] == 1 and exported["rp_ids"] == ["localhost"]
        # the metadata that comes back must never carry the private key
        assert "privateKey" not in exported["credentials"][0]

    assert secrets_mod.has_passkeys("pk")

    # a fresh attach to the same profile restores the passkey on its own, so the account logs in again
    async with Pool(base_dir=base) as pool:
        b = await pool.get("pk", launch=True)
        await b.goto(site)
        got = await b.evaluate(_GET)
        assert got, "a restored passkey should satisfy navigator.credentials.get"


@pytest.mark.asyncio
async def test_ordinary_session_never_enables_webauthn(base, site):
    async with Pool(base_dir=base) as pool:
        s = await pool.create("plain", headless=True)
        await s.goto(site)
        # no stored passkeys for this profile, so nothing should have touched the WebAuthn domain
        assert s._webauthn_cdp is None
        assert await s.evaluate(_UVPAA) is False
