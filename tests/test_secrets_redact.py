from dataclasses import dataclass

from hutch import secrets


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
