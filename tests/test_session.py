import json

import pytest

from hutch import browser
from hutch.session import ProxyConfig, Session

HEADED = ["--no-first-run", "--no-default-browser-check", "--password-store=basic", "--use-mock-keychain",
          "--remote-debugging-port=9333", "--restore-last-session"]


def test_headed_args_are_bare():
    args = browser.build_args("/p", port=9333, window_class="hutch-browser-a")
    assert args[0] == "--user-data-dir=/p"
    assert args[1:7] == HEADED
    assert args[7:] == (["--class=hutch-browser-a"] if browser.sys.platform.startswith("linux") else []) + \
        ["--start-maximized"]
    banned = ("--disable-blink-features", "--no-sandbox", "--test-type", "--enable-automation",
              "--ignore-certificate-errors", "--force-webrtc", "--disk-cache-size", "--user-agent", "--lang")
    assert not [a for a in args if a.startswith(banned)]


def test_debugging_port_is_never_zero(monkeypatch):
    monkeypatch.setattr(browser, "free_port", lambda: 41234)
    args = browser.build_args("/p")
    assert "--remote-debugging-port=41234" in args
    assert "--remote-debugging-port=0" not in args


def test_headless_is_opt_in_and_reports_a_real_window():
    args = browser.build_args("/p", port=9333, headless=True, screen=(1920, 1080), window_size=(1920, 1080),
                              user_agent="UA")
    assert "--headless=new" in args and "--user-agent=UA" in args
    assert any(a.startswith("--window-size=1920,") for a in args)
    assert not any(a.startswith(("--class", "--start-maximized")) for a in args)


def test_proxy_only_when_asked_and_loopback_goes_through_it():
    assert not any(a.startswith("--proxy") for a in browser.build_args("/p", port=9333))
    args = browser.build_args("/p", port=9333, proxy="http://127.0.0.1:8080")
    assert "--proxy-server=http://127.0.0.1:8080" in args and "--proxy-bypass-list=<-loopback>" in args


def test_session_defaults_to_headed_patchright(tmp_path):
    s = Session("a", str(tmp_path / "a"))
    assert s.headless is False and s.driver == "patchright" and s.launcher == "native"
    kw = s.spawn_options()
    assert kw["window_class"] == "hutch-browser-a" and "window_size" not in kw


def test_old_profiles_load_without_their_persona(tmp_path):
    profile = tmp_path / "old"
    profile.mkdir()
    (profile / "hutch_meta.json").write_text(json.dumps({
        "name": "old", "headless": True, "driver": "cdp", "launcher": "playwright", "persona": True,
        "stealth": True, "display": "virtual", "fingerprint": {"viewport": "1366x768", "timezone": "Asia/Tokyo"},
    }))
    s = Session.from_profile_dir(str(profile))
    assert s.driver == "patchright" and s.launcher == "native" and s.headless is True
    saved = json.loads((profile / "hutch_meta.json").read_text())
    assert not {"fingerprint", "persona", "stealth", "display", "launcher"} & set(saved)


def test_proxy_credentials_are_refused(tmp_path):
    with pytest.raises(ValueError):
        Session("a", str(tmp_path / "a"), proxy=ProxyConfig(server="http://h:1", username="u", password="p"))


def test_chrome_args_stick_to_the_profile(tmp_path):
    flags = ["--use-angle=swiftshader", "--ignore-gpu-blocklist"]
    Session("w", str(tmp_path / "w"), chrome_args=flags)
    s = Session.from_profile_dir(str(tmp_path / "w"))
    assert s.chrome_args == flags and s.spawn_options()["extra"] == tuple(flags)
    assert "extra" not in Session("p", str(tmp_path / "p")).spawn_options()
    with pytest.raises(ValueError):
        Session("x", str(tmp_path / "x"), chrome_args=["--proxy-server=http://h:1"])


@pytest.mark.parametrize("failure", ["serialize", "replace", "interrupt"])
def test_failed_metadata_write_preserves_previous_record(tmp_path, monkeypatch, failure):
    import os

    session = Session("synthetic", str(tmp_path))
    path = tmp_path / "hutch_meta.json"
    previous = path.read_bytes()
    session.tags["label"] = "next"
    if failure == "serialize":
        session.tags["invalid"] = object()
        error = TypeError
    elif failure == "replace":
        def deny(*args):
            raise PermissionError("busy")
        monkeypatch.setattr(os, "replace", deny)
        error = PermissionError
    else:
        def interrupt(record, f, **kwargs):
            f.write("{")
            f.flush()
            raise KeyboardInterrupt
        monkeypatch.setattr(json, "dump", interrupt)
        error = KeyboardInterrupt
    with pytest.raises(error):
        session._save_meta()
    assert path.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [path]


def test_reader_sees_previous_record_until_publish(tmp_path, monkeypatch):
    session = Session("synthetic", str(tmp_path))
    path = tmp_path / "hutch_meta.json"
    session.tags["label"] = "東京"
    dump = json.dump

    def observe(record, f, **kwargs):
        dump(record, f, **kwargs)
        f.flush()
        assert json.loads(path.read_text())["tags"] == {}

    monkeypatch.setattr(json, "dump", observe)
    session._save_meta()
    assert json.loads(path.read_text())["tags"] == {"label": "東京"}


def test_discovery_preserves_saved_record_without_writes(tmp_path, monkeypatch):
    from hutch import Pool

    directory = tmp_path / "generated"
    session = Session("generated", str(directory), private=True, tags={"label": "Δ"})
    path = directory / "hutch_meta.json"
    original = json.loads(path.read_text())
    original["future_setting"] = 1
    path.write_text(json.dumps(original))
    before = path.read_bytes()

    def reject_save(self):
        pytest.fail("loading a current profile attempted to rewrite its metadata")

    monkeypatch.setattr(Session, "_save_meta", reject_save)
    pool = Pool(base_dir=str(tmp_path))
    pool.discover()
    restored, = pool.list()
    assert restored._created_at == session._created_at and restored.tags == session.tags
    assert restored.private and path.read_bytes() == before


def test_legacy_migration_writes_once_after_restore(tmp_path, monkeypatch):
    path = tmp_path / "hutch_meta.json"
    path.write_text(json.dumps({"name": "legacy", "driver": "cdp", "created_at": 123,
                                "noise": {"patterns": ["synthetic"]}}))
    writes = []
    save = Session._save_meta

    def collect(self):
        writes.append(self._created_at)
        save(self)

    monkeypatch.setattr(Session, "_save_meta", collect)
    for _ in range(2):
        restored = Session.from_profile_dir(str(tmp_path))
        assert restored.driver == "patchright" and restored.noise == {"patterns": ["synthetic"]}
    assert writes == [123]
    assert json.loads(path.read_text())["created_at"] == 123
