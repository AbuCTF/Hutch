import json
from pathlib import Path

import pytest

from scripts import windows_validation as pack


@pytest.fixture
def repo(tmp_path, monkeypatch):
    folder = tmp_path / "repo"
    folder.mkdir()
    monkeypatch.setattr(pack, "REPO", folder)
    return folder


def test_invalid_roots(repo):
    target = repo / ".windows-test-existing"
    target.mkdir()
    for name in ("", " ", ".", str(repo.anchor), str(repo), str(repo.parent), str(Path.home()),
                 str(target), str(repo / "other"), str(repo / ".windows-test-ok" / ".."),
                 str(repo / ".windows-test-bad."), str(repo / ".windows-test-ok" / "nested")):
        with pytest.raises(ValueError):
            pack.validate(name)
    assert target.is_dir()


def test_dry_run_creates_nothing(repo, capsys):
    root = repo / ".windows-test-preview"
    assert pack.main(["--root", str(root), "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["dryRun"]
    assert not root.exists()


def test_removal_requires_matching_run_and_exact_child(repo):
    run = pack.Run(repo / ".windows-test-one")
    other = run.root / "other"
    other.mkdir()
    for path in (run.root, repo, other, run.work / "nested", repo.parent):
        with pytest.raises(ValueError):
            run.remove(path)
    run.marker.write_text("different")
    with pytest.raises(ValueError):
        run.remove(run.work)
    assert other.exists() and run.work.exists()


def test_replaced_work_directory_is_never_removed(repo):
    run = pack.Run(repo / ".windows-test-two")
    run.work.rename(run.root / "moved")
    run.work.mkdir()
    with pytest.raises(ValueError):
        run.remove(run.work)
    assert run.work.exists()


def test_linked_tree_refuses_cleanup(repo):
    run = pack.Run(repo / ".windows-test-links")
    link = run.work / "link"
    try:
        link.symlink_to(repo, target_is_directory=True)
    except OSError:
        pytest.skip("creation of links unavailable")
    with pytest.raises(ValueError):
        run.remove(run.work)
    assert repo.exists()


def test_cleanup_preserves_reports_and_refuses_reuse(repo):
    run = pack.Run(repo / ".windows-test-three")
    run.remove(run.work)
    assert run.root.is_dir() and not run.work.exists()
    with pytest.raises(ValueError):
        pack.Run(run.root)


def test_no_ambient_environment(repo, monkeypatch):
    monkeypatch.setenv("HUTCH_BASE_DIR", "outside")
    monkeypatch.setenv("UNRELATED", "outside")
    run = pack.Run(repo / ".windows-test-env")
    env = run.environment()
    assert "UNRELATED" not in env
    for key in ("HOME", "USERPROFILE", "TEMP", "APPDATA", "HUTCH_HOME", "HUTCH_BASE_DIR", "PIP_CACHE_DIR"):
        assert Path(env[key]).is_relative_to(run.work)


def test_forged_marker_and_replaced_root(repo):
    run = pack.Run(repo / ".windows-test-original")
    run.root.rename(repo / "saved")
    run.root.mkdir()
    run.work.mkdir()
    run.marker.write_text(run.token)
    with pytest.raises(ValueError):
        run.remove(run.work)
    assert run.work.exists()


def test_refuse_redirected_subdirectory(repo, monkeypatch):
    run = pack.Run(repo / ".windows-test-junction")
    child = run.work / "junction"
    child.mkdir()
    original = pack.linked
    monkeypatch.setattr(pack, "linked", lambda item: item == child or original(item))
    with pytest.raises(ValueError):
        run.remove(run.work)
    assert child.exists()


def test_reject_bad_cache_before_install(repo):
    work = repo / "work"
    work.mkdir()
    cache = repo / ".windows-wheelhouse"
    cache.mkdir()
    (cache / "test.whl").write_bytes(b"incomplete")
    with pytest.raises(pack.Blocked, match="UNTRUSTED_WHEEL"):
        pack.prepare(work, {"test.whl": "0" * 64})


def test_non_native_runner_does_not_create_root(repo, monkeypatch):
    root = repo / ".windows-test-refuse"
    monkeypatch.setattr(pack.sys, "platform", "linux")
    assert pack.main(["--root", str(root)]) == 2
    assert not root.exists()


def test_real_home_named_like_a_test_directory_is_refused(repo, monkeypatch):
    root = repo / ".windows-test-home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: root))
    with pytest.raises(ValueError):
        pack.validate(root)


def test_missing_marker_refuses_cleanup(repo):
    run = pack.Run(repo / ".windows-test-marker")
    run.marker.unlink()
    with pytest.raises((ValueError, OSError)):
        run.remove(run.work)
    assert run.work.is_dir()
