import glob
import os
import sys

import pytest

from hutch import browser, Pool


@pytest.fixture
def wsl(monkeypatch, tmp_path):
    if sys.platform != "linux":
        pytest.skip("these path simulations require Linux semantics")
    monkeypatch.setattr(browser, "is_wsl", lambda: True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.delenv("HUTCH_BASE_DIR", raising=False)
    return tmp_path


def test_no_windows_profile_discovery(wsl, monkeypatch):
    monkeypatch.setattr(glob, "glob", lambda *_: pytest.fail("must not enumerate Windows profiles"))
    assert browser.default_user_data_dir("chrome") == str(wsl / ".config/google-chrome")


@pytest.mark.parametrize("path", [r"C:\Program Files\chrome.exe", "d:/Chrome", "Z:relative",
                                   r"\\host\share\browser", "//host/share", "/mnt/c/Users/example",
                                   "/mnt/D/tool", "/tmp/../mnt/c", "./browser", "/tmp/tool.EXE", "/a//b"])
def test_windows_and_ambiguous_paths_are_rejected(wsl, path):
    with pytest.raises(browser.UnsupportedLocation):
        browser.wsl_path(path)


def test_linux_unicode_and_links(wsl):
    path = wsl / "工作 tools" / "β"
    path.parent.mkdir()
    path.touch()
    assert browser.wsl_path(path) == str(path)
    link = wsl / "linux"
    link.symlink_to(path)
    assert browser.wsl_path(link) == str(link)
    other = wsl / "other"
    other.symlink_to("/mnt/c/blocked")
    with pytest.raises(browser.UnsupportedLocation):
        browser.wsl_path(other)
    with pytest.raises(browser.UnsupportedLocation):
        Pool(base_dir=str(other / "profile"))


def test_wsl_requires_owned_root_and_rejects_foreign_browser(wsl, monkeypatch):
    with pytest.raises(browser.UnsupportedLocation):
        Pool()
    monkeypatch.setenv("HUTCH_CHROME", "C:/browser.exe")
    with pytest.raises(browser.UnsupportedLocation):
        browser.find_executable()
    assert not (wsl / ".hutch").exists()


def test_wsl_detection_is_linux_only(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "uname", lambda: type("Release", (), {"release": "6.6-microsoft-standard-WSL2"})(),
                        raising=False)
    assert browser.is_wsl()
    monkeypatch.setattr(sys, "platform", "win32")
    assert not browser.is_wsl()


def test_wsl_desktop_open_has_no_windows_fallback(wsl, monkeypatch):
    monkeypatch.setattr(browser.shutil, "which", lambda *_: pytest.fail("unexpected Windows lookup"))
    assert not browser.open_url("about:blank")
    assert "unsupported" in browser.attach_hint()


def test_wsl_rejects_cycles_and_paths_redirected_into_mounts(wsl):
    a = wsl / "a"
    a.symlink_to(a)
    with pytest.raises(browser.UnsupportedLocation):
        browser.wsl_path(a)
    mount = wsl / "mount"
    mount.symlink_to("/mnt")
    with pytest.raises(browser.UnsupportedLocation):
        browser.wsl_path(mount / "c" / "browser")
