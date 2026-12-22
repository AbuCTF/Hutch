import base64
import html
import json
from dataclasses import dataclass
from urllib.parse import quote, quote_plus

import pytest

from hutch import secrets
from hutch.pool import Pool


@dataclass
class _Entry:
    url: str
    response_body: str | None = None


def test_masked_values_are_hidden_in_any_nesting_and_encoding(monkeypatch):
    monkeypatch.setattr(secrets, "_load", lambda: {"site-pw": {"value": "hunter2-long"}})
    out = secrets.redact({"dom": "textbox \"API Key\": rdme_abc123", "net": [_Entry("u", '{"k":"rdme_abc123"}')],
                          "body": "password=hunter2-long&x=1", "q": "token=rdme%2Fab%2B12"},
                         masked={"rdme_abc123", "rdme/ab+12", "abc"})
    assert out["dom"] == 'textbox "API Key": [masked]'
    assert out["net"][0].response_body == '{"k":"[masked]"}'
    assert out["body"] == "password={{site-pw}}&x=1"
    assert out["q"] == "token=[masked]"


def test_nothing_to_hide_returns_the_value_untouched(monkeypatch):
    monkeypatch.setattr(secrets, "_load", dict)
    value = {"a": ["b"]}
    assert secrets.redact(value) is value


def test_credential_named_fields_are_masked_in_bodies_headers_and_forms(monkeypatch):
    monkeypatch.setattr(secrets, "_load", dict)
    key = "rdme_" + "q" * 73
    har = {"log": {"entries": [
        {"request": {"headers": [{"name": "Authorization", "value": "Bearer eyJhbGciOi.payload.sig"},
                                 {"name": "Accept", "value": "application/json"}],
                     "postData": {"text": "user=abdur&password=correct-horse-9"}},
         "response": {"content": {"text": f'{{"project": {{"name": "Docs Site", "apiKey": "{key}", "tokenCount": 4}}}}'}}},
        {"response": {"content": {"text": f"<p>your key is {key}</p> and eyJhbGciOi.payload.sig"}}}]}}
    seen = set()
    out = secrets.redact(har, learn=seen)
    text = str(out)
    for value in (key, "eyJhbGciOi.payload.sig", "correct-horse-9"):
        assert value not in text
    assert "Docs Site" in text and "application/json" in text and '"tokenCount": 4' in text
    assert key in seen
    assert secrets.redact("later: " + key, masked=seen) == "later: [masked]"


def test_a_password_in_url_userinfo_is_masked_and_remembered():
    learn = set()
    out = secrets.redact({"urls": ["https://default:pk_live_abcdef123456@ampcode.com/actors"]}, (), learn=learn)
    assert out == {"urls": ["https://default:[masked]@ampcode.com/actors"]}
    assert secrets.redact("again: pk_live_abcdef123456", learn) == "again: [masked]"
    assert secrets.redact("mail user@host.test, http://host.test/a@b", ()) == "mail user@host.test, http://host.test/a@b"


def test_a_value_is_hidden_in_every_spelling_a_page_or_a_request_gives_it(monkeypatch):
    monkeypatch.setattr(secrets, "_load", lambda: {"site-pw": {"value": "hunter2-long"}})
    secret = "tea & 2'biscuits!+<b>"
    for before in ("", "m", "mira:", "a:b:"):
        for after in ("", "\n", "zz"):
            coded = base64.b64encode((before + secret + after).encode())
            for text in (coded.decode(), coded.decode().rstrip("="), coded.decode().replace("+", "-").replace("/", "_")):
                assert secrets.redact(f"Basic {text} next", {secret}) == "Basic [masked] next", (before, after)
    spelled = [quote(secret, safe="!'()*~"), quote_plus(secret, safe="*"), quote(secret, safe="").lower().replace("%2b", "%2B"),
               html.escape(secret), html.escape(secret, quote=False), json.dumps(secret)[1:-1]]
    assert [secrets.redact(f"<{text}>", {secret}) for text in spelled[:2] + spelled[3:]] == ["<[masked]>"] * 5
    assert secrets.redact("%74ea", {secret}) == "%74ea"
    # a stored secret keeps its name where it stands plainly; inside base64 nobody could type it back
    assert secrets.redact("a hunter2-long b " + base64.b64encode(b"me:hunter2-long").decode()) == "a {{site-pw}} b [masked]"
    # short values and ordinary text give no match in base64
    letters = base64.b64encode(bytes(range(256)) * 40).decode() + " The quick brown fox " * 50
    assert secrets.redact(letters, {"839201", "abcd", "fox-and-hound"}) == letters


def test_the_password_in_a_basic_header_is_one_wherever_else_it_shows(monkeypatch):
    monkeypatch.setattr(secrets, "_load", dict)
    seen = set()
    header = "Basic " + base64.b64encode(b"mira:correct-horse-9").decode()
    out = secrets.redact({"headers": [{"name": "Authorization", "value": header}], "body": "you typed correct-horse-9"}, learn=seen)
    assert out["body"] == "you typed [masked]" and "correct-horse-9" in seen and "[masked]" in out["headers"][0]["value"]
    assert secrets.redact({"headers": [{"name": "Authorization", "value": "Basic not base64 at all"}]}) is not None


@pytest.mark.asyncio
async def test_a_page_that_echoes_a_password_in_other_spellings_shows_none_of_them(tmp_path, monkeypatch):
    monkeypatch.setattr(secrets, "_load", dict)
    page = """<title>Echo</title><input type=password aria-label=Secret oninput="plain.textContent = value;
        coded.textContent = btoa('mira:' + value); link.textContent = '/next?p=' + encodeURIComponent(value)">
        <p id=plain></p><p id=coded></p><p id=link></p>"""
    async with Pool(base_dir=str(tmp_path)) as pool:
        session = await pool.create("echo", headless=True)
        await session.set_content(page)
        done = await session.do('type "Secret" "tea & 2\'biscuits!"\nread [plain, coded, link].map(p => p.textContent)\nlook')
        assert done["ok"], done["error"]
        shown = json.dumps([done, await session.view(), await session.inner_text("body")])
        assert await session.evaluate("coded.textContent.length") == 32
    assert "biscuits" not in shown and "dGVhICYgMidiaXNjdWl0cyE" not in shown and "tea%20%26" not in shown
    assert shown.count("[masked]") >= 6
