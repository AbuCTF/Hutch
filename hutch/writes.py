"""What a request carries, in words a person can decide by."""

import base64
import json
import re
import urllib.parse

SAFE = frozenset({"GET", "HEAD", "OPTIONS"})
FIELDS_MAX = 40
VALUE_MAX = 200      # characters of one field
BODY_MAX = 2_000     # characters of a body without fields
# names of fields whose value nobody who decides has to read; anywhere in the name, as in user[password_confirmation]
_SECRET = re.compile(r"(?<![a-z])pass(?:w(?:or)?d|phrase|code)?(?![a-z])|pwd|secret|token|api[_-]?key|private[_-]?key|authori[sz]ation"
                     r"|bearer|session[_-]?id|(?<![a-z])(?:sid|cvv|cvc|cvn|pin|otp|ssn)(?![a-z])|card[_-]?(?:number|no)(?![a-z])",
                     re.IGNORECASE)
_CHANGES = re.compile(r"(?:^|[\s,}])(?:mutation|subscription)\b")


def describe(request):
    """{fields, body, size, type, cut, reads} of a request as DevTools reports it.

    ``fields`` is {name: value} with short texts, a file as "a.pdf (31 kB)" and never its content, and "…" for what is
    named like a password, a token or a card's code. It is None when the body has no fields; ``body`` is then its text,
    None for one that is no text. ``size`` is in bytes, None when Chrome does not say. ``type`` is the content type.
    ``cut`` says that a value, the body or the list of fields was shortened. ``reads`` is True for a request that says
    itself that it only reads: a GraphQL query."""
    kind = next((v for k, v in (request.get("headers") or {}).items() if k.lower() == "content-type"), "")
    parts = request.get("postDataEntries") or []
    raw = b"".join(base64.b64decode(part.get("bytes", "")) for part in parts) or (request.get("postData") or "").encode()
    known = bool(raw) or not request.get("hasPostData")
    fields, reads = None, False
    try:
        if "multipart/form-data" in kind:
            fields = _multipart(raw, kind)
        elif "x-www-form-urlencoded" in kind:
            fields = dict(_pairs(urllib.parse.parse_qsl(raw.decode(), keep_blank_values=True)))
        elif raw[:1] in (b"{", b"["):  # a beacon and a fetch without a type say text/plain
            data = json.loads(raw)
            reads = _only_reads(data)
            fields = dict(_flat(data["variables"] if reads and isinstance(data, dict) and data.get("variables") else data))
    except (ValueError, KeyError, RecursionError):
        fields = None
    body, cut = None, False
    if fields is None and raw:
        text = raw.decode("utf-8", "replace")
        if text.count("\ufffd") <= len(text) / 50 and "\0" not in text:
            body, cut = _short(text, BODY_MAX), len(text) > BODY_MAX
    if fields is not None:
        cut = len(fields) > FIELDS_MAX or any(len(value) > VALUE_MAX for value in fields.values())
        fields = {name: "…" if _SECRET.search(name) else value for name, value in list(fields.items())[:FIELDS_MAX]}
    return {"fields": fields, "body": body, "size": len(raw) if known else None, "type": kind.split(";")[0].strip().lower(),
            "cut": cut, "reads": reads}


def told(write, page_url=""):
    """One line about a request: POST /order item=3, note="by hand"."""
    url = urllib.parse.urlsplit(write["url"])
    where = (url.path or "/") + (f"?{url.query}" if url.query else "")
    if url.netloc != urllib.parse.urlsplit(page_url).netloc:
        where = url.netloc + where
    if write.get("fields"):
        carried = ", ".join(f"{name}={_said(value)}" for name, value in write["fields"].items())
    else:
        carried = _said(write["body"]) if write.get("body") else ""
    line = f"{write['method']} {where[:200]} {carried}".strip()
    return line if len(line) <= 600 else line[:600] + "…"


def _said(value):
    return value if re.fullmatch(r"[\w.:@/+-]+( \([\d.]+ k?B\))?", value) else json.dumps(value, ensure_ascii=False)


def _short(value, most=VALUE_MAX):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= most else text[:most] + "…"


def _pairs(pairs):
    """Names once each: a second value of the same name gets a number."""
    count = {}
    for name, value in pairs:
        count[name] = count.get(name, 0) + 1
        yield name if count[name] == 1 else f"{name}.{count[name]}", _short(value)


def _flat(data, at="", depth=0):
    if isinstance(data, (dict, list)) and data and depth < 6:
        for name, value in data.items() if isinstance(data, dict) else enumerate(data):
            yield from _flat(value, f"{at}.{name}" if at else str(name), depth + 1)
    else:
        yield at, _short(data)


def _only_reads(data):
    calls = data if isinstance(data, list) else [data]
    texts = [call.get("query") for call in calls if isinstance(call, dict)]
    return bool(texts) and len(texts) == len(calls) and all(
        isinstance(text, str) and re.match(r"\s*(?:query\b|fragment\b|\{|#)", text) and not _CHANGES.search(text) for text in texts)


def _multipart(raw, kind):
    edge = b"--" + re.search(r'boundary="?([^";]+)', kind)[1].encode()
    found = []
    for part in raw.split(edge)[1:]:
        head, gap, content = part.partition(b"\r\n\r\n")
        name = re.search(rb'name="([^"]*)"', head)
        if not gap or not name:
            continue
        file, content = re.search(rb'filename="([^"]*)"', head), content.removesuffix(b"\r\n")
        value = content.decode("utf-8", "replace")
        if file:
            size = f"{len(content) / 1000:.0f} kB" if len(content) >= 1000 else f"{len(content)} B"
            # a file from the disk is sent by Chrome itself, which only names it here
            value = f"{file[1].decode('utf-8', 'replace') or 'no file'}" + (f" ({size})" if content else "")
        found.append((name[1].decode("utf-8", "replace"), value))
    return dict(_pairs(found))
