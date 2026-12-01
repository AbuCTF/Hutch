import asyncio

from hutch import config
from hutch.session import Session, _command_solver, _find_frame


def test_config_set_get_unset(tmp_path, monkeypatch):
    monkeypatch.setenv("HUTCH_CONFIG", str(tmp_path / "config.json"))
    assert config.get("solver") is None
    config.set("solver", "my-cmd")
    assert config.get("solver") == "my-cmd"
    assert config.data() == {"solver": "my-cmd"}
    config.unset("solver")
    assert config.get("solver") is None


def test_command_solver_falls_back_to_config(tmp_path, monkeypatch):
    # the solver command reaches a CLI/daemon-driven session off disk even when the env did not propagate
    monkeypatch.setenv("HUTCH_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.delenv("HUTCH_SOLVER", raising=False)
    assert _command_solver() is None
    config.set("solver", "true")
    assert _command_solver() is not None
    monkeypatch.setenv("HUTCH_SOLVER", "env-cmd")  # env still works and takes precedence
    assert _command_solver() is not None


def test_find_frame_matches_by_url_substring():
    class F:
        def __init__(self, url):
            self.url = url

    class P:
        def __init__(self, frames):
            self.frames = frames

        def frame(self, name=None):
            return "named" if name else None

    p = P([F("https://x/anchor"), F("https://www.google.com/recaptcha/api2/bframe?k=1")])
    assert _find_frame(p, None, "bframe").url.endswith("bframe?k=1")
    assert _find_frame(p, None, "nomatch") is None
    assert _find_frame(p, "n", None) == "named"
    assert _find_frame(p, None, None) is None


def test_set_tag_persists_and_restores(tmp_path):
    pd = tmp_path / "sess"
    pd.mkdir()
    s = Session("sess", str(pd))
    asyncio.run(s.set_tag("program", "h1:plaid"))
    assert s.tags["program"] == "h1:plaid"
    # a later `hutch call` restores tags from session.json, so the program tag survives across processes
    restored = Session.from_profile_dir(str(pd))
    assert restored.tags.get("program") == "h1:plaid"
