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
