"""Secrets agents can type but never read: {{name}} placeholders, bound to domains, redacted from output."""

import base64
import contextlib
import dataclasses
import functools
import hashlib
import hmac
import html
import json
import os
import re
import struct
import time
from urllib.parse import parse_qs, unquote, urlparse

_PLACEHOLDER = re.compile(r"\{\{\s*([\w.-]+)\s*\}\}")

# reserved top-level keys that hold nested namespaces, not typeable {{name}} secrets; the secret
# iteration (listing, placeholder matching) skips them
_RESERVED = {"__webauthn__"}


class SecretError(Exception):
    pass


def path():
    return os.environ.get("HUTCH_SECRETS") or os.path.expanduser("~/.hutch/secrets.json")


def _load():
    try:
        with open(path()) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _save(data):
    p = path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, p)


def set_secret(name, value, domains=None):
    if not re.fullmatch(r"[\w.-]+", name):
        raise SecretError(f"invalid secret name '{name}', use letters, digits, '-', '_' or '.'")
    data = _load()
    data[name] = {"value": value, "domains": sorted({d.lower().lstrip(".") for d in domains or []})}
    _save(data)


def set_totp(name, secret, domains=None):
    """Store an authenticator secret: base32, or an otpauth://totp/ URI from the QR code."""
    params = {"digits": 6, "period": 30, "algorithm": "SHA1"}
    if secret.startswith("otpauth://"):
        u = urlparse(secret)
        if u.netloc != "totp":
            raise SecretError("only otpauth://totp/ is supported")
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        secret = q.get("secret", "")
        params.update({"digits": int(q.get("digits", 6)), "period": int(q.get("period", 30)),
                       "algorithm": q.get("algorithm", "SHA1").upper(), "label": unquote(u.path.lstrip("/"))})
    secret = secret.replace(" ", "").upper()
    try:
        _b32(secret)
    except ValueError:
        raise SecretError("not a base32 secret or otpauth:// uri") from None
    if params["algorithm"] not in ("SHA1", "SHA256", "SHA512"):
        raise SecretError(f"unsupported algorithm {params['algorithm']}")
    set_secret(name, secret, domains)
    data = _load()
    data[name].update(kind="totp", **params)
    _save(data)


def _b32(secret):
    return base64.b32decode(secret + "=" * (-len(secret) % 8))


def totp(entry, at=None):
    """The current code for a totp entry (RFC 6238)."""
    period = entry.get("period", 30)
    counter = int((time.time() if at is None else at) // period)
    digest = hmac.new(_b32(entry["value"]), struct.pack(">Q", counter),
                      getattr(hashlib, entry.get("algorithm", "SHA1").lower())).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10 ** entry.get("digits", 6)).zfill(entry.get("digits", 6))


def code(name):
    """(code, seconds left) for a totp secret."""
    entry = _load().get(name)
    if not entry or entry.get("kind") != "totp":
        raise SecretError(f"no totp secret named '{name}'")
    period = entry.get("period", 30)
    return totp(entry), period - int(time.time()) % period


def _value(entry):
    if entry.get("kind") != "totp":
        return entry["value"]
    period = entry.get("period", 30)
    left = period - time.time() % period
    if left < 2:
        # a code about to roll over would be stale by the time the form is submitted
        time.sleep(left + 0.1)
    return totp(entry)


def import_json(path, mapping, *, key=None, domains=None):
    """Copy values from a JSON credentials file into the vault without anyone seeing them.

    mapping: {"field": "name"} or {"field": "name:totp"}; key picks a nested object (e.g. "example").
    Returns the names stored.
    """
    with open(path) as f:
        data = json.load(f)
    for part in (key or "").split(".") if key else ():
        data = data[part]
    stored = []
    for field, target in mapping.items():
        name, _, kind = target.partition(":")
        if field not in data or data[field] in (None, ""):
            raise SecretError(f"'{field}' is missing from {path}" + (f" [{key}]" if key else ""))
        (set_totp if kind == "totp" else set_secret)(name, str(data[field]), domains)
        stored.append(name)
    return stored


def remove(name):
    data = _load()
    if data.pop(name, None) is None:
        raise SecretError(f"no secret named '{name}'")
    _save(data)


def listing():
    return [{"name": k, "domains": v.get("domains", []), "kind": v.get("kind", "secret")}
            for k, v in sorted(_load().items()) if k not in _RESERVED]


# --- WebAuthn passkeys: credential blobs (incl. private keys) bound to a profile and rpId. These are never
#     typeable {{name}} secrets and are never returned to agent output; a session re-imports them on attach.

def save_passkeys(profile, rp_id, credentials):
    data = _load()
    data.setdefault("__webauthn__", {}).setdefault(profile, {})[rp_id] = credentials
    _save(data)


def load_passkeys(profile, rp_id=None):
    """All of a profile's passkeys as {rpId: [credential, ...]}, or the list for one rpId."""
    stored = _load().get("__webauthn__", {}).get(profile, {})
    return stored.get(rp_id, []) if rp_id is not None else stored


def has_passkeys(profile):
    return bool(_load().get("__webauthn__", {}).get(profile))


def remove_passkeys(profile, rp_id=None):
    data = _load()
    store = data.get("__webauthn__", {})
    if profile not in store:
        return
    if rp_id is None:
        store.pop(profile, None)
    else:
        store[profile].pop(rp_id, None)
        if not store[profile]:
            store.pop(profile, None)
    _save(data)


def _allowed(domains, url):
    if not domains:
        return True
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def resolve(text, url):
    """Replace {{name}} with secret values; refuses on a page outside the secret's domains."""
    if not isinstance(text, str) or "{{" not in text:
        return text
    data = _load()

    def sub(m):
        entry = data.get(m.group(1))
        if entry is None:
            raise SecretError(f"secret '{m.group(1)}' is not set, run: hutch secret set {m.group(1)}")
        if not _allowed(entry.get("domains"), url):
            host = urlparse(url).hostname or url
            raise SecretError(f"secret '{m.group(1)}' is not allowed on {host}")
        return _value(entry)
    return _PLACEHOLDER.sub(sub, text)


def placeholder_for(value):
    """The placeholder for a typed value: a stored secret, or the current code of a totp secret."""
    now = time.time()
    for name, entry in _load().items():
        if name in _RESERVED:
            continue
        if entry.get("kind") == "totp":
            period = entry.get("period", 30)
            if value and value in (totp(entry, now), totp(entry, now - period)):
                return "{{" + name + "}}"
        elif entry["value"] == value:
            return "{{" + name + "}}"
    return None


def values_for(url):
    """Sensitive strings to redact from a screenshot of ``url``: the stored value of each secret whose
    domains allow the page (a password, a phone, or a totp seed), plus a totp secret's current codes. Read
    fresh from disk each call, so a screenshot taken in a different process from the fill still masks the
    field -- the in-process masked set does not cross ``hutch call`` process boundaries."""
    out = []
    now = time.time()
    for name, entry in _load().items():
        if name in _RESERVED or not isinstance(entry, dict):
            continue
        if not _allowed(entry.get("domains"), url):
            continue
        val = entry.get("value")
        if val:
            out.append(val)
        if entry.get("kind") == "totp":
            period = entry.get("period", 30)
            for code in (totp(entry, now), totp(entry, now - period)):
                if code:
                    out.append(code)
    return out


_CREDENTIAL_KEY = re.compile(r"(?:api[_-]?key|apikey|secret|passw(?:or)?d|pwd|token|bearer|private[_-]?key|"
                             r"authorization|cookie|session[_-]?id|sessionid|sid)$", re.IGNORECASE)


_USERINFO = re.compile(r"[a-z][a-z0-9+.-]*://[^\s/?#@:'\"<>]*:([^\s/?#@'\"<>]+)@", re.IGNORECASE)


def credentials_in(value, found=None, depth=0):
    """Values held under credential-named keys anywhere in value: dicts, {name, value} header and cookie
    lists, JSON or form-encoded text inside strings, and the password in a URL's user:password@."""
    from urllib.parse import parse_qsl
    found = set() if found is None else found
    if depth > 12:
        return found
    if isinstance(value, dict):
        named = value.get("name") if isinstance(value.get("value"), str) else None
        if isinstance(named, str) and _CREDENTIAL_KEY.search(named):
            _keep(value["value"], found)
        for key, item in value.items():
            if isinstance(item, str) and _CREDENTIAL_KEY.search(str(key)):
                _keep(item, found)
            else:
                credentials_in(item, found, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            credentials_in(item, found, depth + 1)
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for f in dataclasses.fields(value):
            credentials_in(getattr(value, f.name), found, depth + 1)
    elif isinstance(value, str):
        text = value.strip()
        if "://" in text and "@" in text and len(text) < 5_000_000:
            for match in _USERINFO.finditer(text):
                _keep(match.group(1), found)
        if text[:1] in "{[" and len(text) < 5_000_000:
            with contextlib.suppress(ValueError):
                credentials_in(json.loads(text), found, depth + 1)
        elif "=" in text and " " not in text and len(text) < 100_000:
            for key, item in parse_qsl(text):
                if _CREDENTIAL_KEY.search(key):
                    _keep(item, found)
    return found


def _keep(value, found):
    if len(value) >= 8:
        found.add(value)
        scheme, _, token = value.partition(" ")
        if scheme.lower() in ("bearer", "basic", "token") and len(token) >= 8:
            found.add(token)
            if scheme.lower() == "basic":  # name:password in base64; the password is one wherever else it shows
                with contextlib.suppress(ValueError):
                    password = base64.b64decode(token + "=" * (-len(token) % 4)).decode().partition(":")[2]
                    if len(password) >= 8:
                        found.add(password)


def redact(value, masked=(), learn=None):
    """Output with each stored secret put back as its {{name}} and every masked value as [masked].

    Masked values are those passed in plus any held under credential-named keys in value itself (added to
    learn when given, so a caller can keep hiding them). value may be a string or any nest of containers.
    """
    found = credentials_in(value)
    if learn is not None:
        learn.update(found)
    pairs = {v: "[masked]" for v in (*masked, *found)}
    pairs.update({entry["value"]: "{{" + name + "}}" for name, entry in _load().items() if entry.get("value")})
    result = _deep(value, pairs) if pairs else value
    # a numeric secret (a phone) is often rendered reformatted (+91 98765-43210) and misses a literal match;
    # redact any digit run whose digits match one, the same matching as the screenshot blur
    numbers = {_digits(v) for v in (*masked, *found,
               *(e["value"] for e in _load().values() if e.get("value")))
               if _phoney(v) and len(_digits(v)) >= 7}
    return _deep_numbers(result, numbers) if numbers else result


_NON_DIGIT = re.compile(r"\D")
_PHONE_RUN = re.compile(r"\d[\d\s()+.\-]{4,16}\d")


def _digits(s):
    return _NON_DIGIT.sub("", s or "")


def _phoney(s):
    return bool(s) and re.fullmatch(r"[\d\s()+.\-]+", s) is not None


def _deep_numbers(value, numbers):
    if isinstance(value, str):
        def repl(m):
            rd = _digits(m.group(0))
            # require >= 7 digits even in the endswith branch, so a 6-digit OTP that happens to be a phone's
            # last digits stays VISIBLE to the worker
            if len(rd) >= 7 and any(rd == sd or sd.endswith(rd) or rd.endswith(sd) for sd in numbers):
                return "[masked]"
            return m.group(0)
        return _PHONE_RUN.sub(repl, value)
    if isinstance(value, dict):
        return {k: _deep_numbers(v, numbers) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_deep_numbers(v, numbers) for v in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.replace(value, **{f.name: _deep_numbers(getattr(value, f.name), numbers)
                                             for f in dataclasses.fields(value) if f.init})
    return value


def _deep(value, pairs):
    if isinstance(value, str):
        return scrub(value, pairs)
    if isinstance(value, dict):
        return {k: _deep(v, pairs) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_deep(v, pairs) for v in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.replace(value, **{f.name: _deep(getattr(value, f.name), pairs)
                                             for f in dataclasses.fields(value) if f.init})
    return value


def scrub(text, pairs):
    """Replace each value with its placeholder, however it is spelled: raw, JSON-escaped, URL-encoded the way Python,
    a form or JavaScript does it, HTML-escaped, or inside base64 (then the whole base64 text becomes [masked])."""
    from urllib.parse import quote, quote_plus
    for value, placeholder in sorted(pairs.items(), key=lambda kv: -len(kv[0])):
        if len(value) < 4:
            continue
        forms = {value, json.dumps(value)[1:-1], html.escape(value), html.escape(value, quote=False)}
        for encoded in (quote(value, safe=""), quote_plus(value), quote_plus(value, safe="*"), quote(value, safe="!'()*~")):
            forms |= {encoded, _PERCENT.sub(lambda m: m[0].lower(), encoded)}
        for form in forms:
            text = text.replace(form, placeholder)
        for core in _base64_cores(value):
            if core in text:
                text = re.sub(f"[{_BASE64}]*{re.escape(core)}[{_BASE64}]*=*", "[masked]", text)
    return text


_PERCENT = re.compile("%[0-9A-F]{2}")
_BASE64 = "A-Za-z0-9+/_-"


@functools.lru_cache(maxsize=512)
def _base64_cores(value):
    """The part of a value's base64 that is the same whatever stands before and after it, for each of the three ways
    it can fall on base64's groups of three bytes, in both alphabets. Values under 6 bytes give too little to tell."""
    raw = value.encode()
    if len(raw) < 6:
        return ()
    cores = set()
    for shift in range(3):
        coded = base64.b64encode(b"\0" * shift + raw).decode().rstrip("=")
        core = coded[(0, 2, 3)[shift]:len(coded) - bool((shift + len(raw)) % 3)]
        cores |= {core, core.replace("+", "-").replace("/", "_")}
    return tuple(cores)
