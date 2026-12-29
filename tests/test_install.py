"""Versions side by side, the PATH, updating and removing. The last tests run install.sh itself against a
release folder on this computer, with a stand-in for uv, so they need no network."""

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

from hutch import install, ui

ROOT = pathlib.Path(__file__).resolve().parent.parent
posix = pytest.mark.skipif(os.name == "nt", reason="the Windows part has its own script")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An installation of version 1.0 in a home of its own, as if that one were running."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    for name in ("HUTCH_HOME", "HUTCH_BIN", "ZDOTDIR"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / ".hutch"
    _version(root, "1.0")
    install_point(root, "1.0")
    monkeypatch.setattr(sys, "prefix", str(root / "versions" / "1.0"))
    ui.configure(yes=False)
    return root


def _version(root, name):
    folder = root / "versions" / name
    scripts = folder / install._SCRIPTS
    scripts.mkdir(parents=True)
    for file in ("python", "hutch", "hutch-mcp"):
        (scripts / (file + install._EXE)).write_text(name)
    (folder / "hutch.json").write_text(json.dumps({"version": name}))
    base = root / "python" / f"cpython-{name}" / "bin"
    base.mkdir(parents=True)
    (folder / "pyvenv.cfg").write_text(f"home = {base}\nversion = 3.13\n")
    return folder


def install_point(root, name):
    os.environ["HUTCH_HOME"] = str(root)
    try:
        install._point_at(str(root / "versions" / name))
    finally:
        del os.environ["HUTCH_HOME"]


def _now(root):
    return json.loads((root / "venv" / "hutch.json").read_text())["version"]


def test_the_home_is_found_from_where_hutch_runs(home):
    assert install.home() == str(home) and install.method() == "installer"


def test_switching_keeps_the_version_before_and_removes_older_ones(home):
    old, new = _version(home, "0.9"), _version(home, "1.1")
    before = install._switch(str(new))
    assert _now(home) == "1.1" and before == str(home / "versions" / "1.0")
    install._save_receipt(previous=before)
    install._prune(str(new), before)
    assert not old.exists() and (home / "versions" / "1.0").exists()
    assert sorted(os.listdir(home / "python")) == ["cpython-1.0", "cpython-1.1"]
    assert install._previous() == before


def test_an_installation_from_before_versions_becomes_one(home):
    install._drop_link(str(home / "venv"))
    os.rename(home / "versions" / "1.0", home / "venv")
    new = _version(home, "2.0")
    before = install._switch(str(new))
    assert _now(home) == "2.0" and before == str(home / "versions" / "1.0")
    assert install._version_of(before) == "1.0"


def test_a_stable_path_survives_an_update(home):
    inside = os.path.join(sys.prefix, install._SCRIPTS, "hutch-mcp")
    assert install.stable_path(inside) == str(home / "venv" / install._SCRIPTS / "hutch-mcp")
    assert install.stable_path("/usr/bin/hutch-mcp") == "/usr/bin/hutch-mcp"


@posix
def test_commands_are_linked_but_another_program_of_that_name_stays(home, monkeypatch):
    monkeypatch.setattr(ui, "can_ask", lambda: False)
    where = pathlib.Path(install.bin_dir())
    where.mkdir(parents=True)
    (where / "hutch").write_text("#!/bin/sh\necho other\n")
    assert install._link_commands(sys.prefix) == [str(where / "hutch")]
    assert (where / "hutch").read_text().endswith("echo other\n")
    assert (where / "hutch-mcp").read_text() == "1.0"
    install._switch(str(_version(home, "1.1")))
    assert (where / "hutch-mcp").read_text() == "1.1"
    assert install._commands() == [str(where / "hutch-mcp")]


@posix
def test_on_a_mac_bash_keeps_the_login_file_it_reads(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SHELL", "/bin/bash")
    monkeypatch.setattr(sys, "platform", "darwin")
    assert install._shell_file() == str(tmp_path / ".bash_profile")
    (tmp_path / ".profile").write_text("export EDITOR=vi\n")  # a new .bash_profile would hide this one
    assert install._shell_file() == str(tmp_path / ".profile")


@posix
@pytest.mark.parametrize("shell, file, line", [
    ("zsh", ".zshrc", 'export PATH="$HOME/.local/bin:$PATH"'),
    ("bash", ".bash_profile" if sys.platform == "darwin" else ".bashrc", 'export PATH="$HOME/.local/bin:$PATH"'),
    ("fish", ".config/fish/conf.d/hutch.fish", 'fish_add_path "$HOME/.local/bin"'),
])
@pytest.mark.parametrize("before", ["", "alias a=b\n", "alias a=b"])
def test_the_path_line_goes_in_once_and_comes_out_without_a_trace(home, monkeypatch, shell, file, line, before):
    monkeypatch.setenv("SHELL", f"/usr/bin/{shell}")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    path = home.parent / file
    if before:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(before)
    for _ in range(2):
        assert install._add_to_path(install.bin_dir()) == str(path)
    assert path.read_text().count(line) == 1
    assert install._path_places() == [str(path)]
    install._take_off_path(str(path))
    assert install._path_places() == []
    assert (path.read_text() if path.exists() else "").strip() == before.strip()


def test_versions_are_compared_as_numbers():
    assert install._order("0.100.0") > install._order("0.48.2") and install._order("v1.2") == install._order("1.2")


@pytest.mark.parametrize("prefix, how", [("/home/a/.local/share/uv/tools/hutch", "uv"),
                                         ("/home/a/.local/pipx/venvs/hutch", "pipx")])
def test_an_update_of_another_kind_of_installation_names_its_command(monkeypatch, prefix, how):
    monkeypatch.delenv("HUTCH_HOME", raising=False)
    monkeypatch.setattr(sys, "prefix", prefix)
    assert install.method() == how
    with pytest.raises(ui.Fail) as failed:
        install.cmd_update(_args(back=False, check=False, version=None))
    assert "upgrade hutch" in failed.value.hint


def _args(**values):
    import argparse
    return argparse.Namespace(**values)


# ------------------------------------------------------------------ install.sh

_UV = """#!{python}
# a stand-in for uv: makes a real environment that uses the packages of the one running the tests
import os, subprocess, sys
args = sys.argv[1:]
if args[0] == "--version":
    print("uv 0")
elif args[0] == "venv":
    if os.environ.get("UV_PYTHON_PREFERENCE"):
        sys.exit("no download here")
    subprocess.check_call([{python!r}, "-m", "venv", "--without-pip", args[-1]])
elif os.path.exists(os.path.expanduser("~/fail")):
    sys.exit(open(os.path.expanduser("~/fail")).read())
else:
    folder = os.path.dirname(os.path.dirname(args[args.index("--python") + 1]))
    site = next(os.path.join(r, "site-packages") for r, d, _ in os.walk(folder) if "site-packages" in d)
    with open(os.path.join(site, "tests.pth"), "w") as f:
        f.write("\\n".join({paths!r}))
    for name, module in (("hutch", "cli"), ("hutch-mcp", "mcp")):
        path = os.path.join(folder, "bin", name)
        with open(path, "w") as f:
            f.write(f"#!{{folder}}/bin/python\\nfrom hutch.{{module}} import main\\nmain()\\n")
        os.chmod(path, 0o755)
"""


@pytest.fixture
def machine(tmp_path):
    """A home, a release folder and a uv; run(...) runs a command there without a terminal."""
    pytest.importorskip("mcp")
    if os.name == "nt" or not shutil.which("curl"):
        pytest.skip("install.sh needs a POSIX system with curl")
    tools = tmp_path / "tools"
    tools.mkdir()
    uv = tools / "uv"
    uv.write_text(_UV.format(python=sys.executable, paths=[str(ROOT), *(p for p in sys.path if p.endswith("site-packages"))]))
    uv.chmod(0o755)
    temp = tmp_path / "temp"
    temp.mkdir()
    releases = tmp_path / "releases"
    user = tmp_path / "user"
    user.mkdir()
    started_in = tmp_path / "a checkout"  # its folder of the same name must not be what gets installed
    (started_in / "hutch").mkdir(parents=True)
    (started_in / "hutch" / "__init__.py").write_text("raise SystemExit('imported the folder it was started in')")

    def release(number, *, damaged=False):
        folder = releases / "download" / f"v{number}"
        folder.mkdir(parents=True)
        wheel = folder / f"hutch-{number}-py3-none-any.whl"
        wheel.write_text(number)
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        (folder / "SHA256SUMS").write_text(f"{'0' * 64 if damaged else digest}  {wheel.name}\n")
        latest = releases / "latest"
        latest.mkdir(exist_ok=True)
        if (latest / "download").is_symlink():
            (latest / "download").unlink()
        (latest / "download").symlink_to(folder)

    def run(*command, **env):
        return subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120, cwd=started_in, env={
            "HOME": str(user), "PATH": f"{user}/.local/bin:{tools}:/usr/bin:/bin", "LANG": "C.UTF-8", "SHELL": "/bin/bash",
            "TMPDIR": str(temp), "XDG_CONFIG_HOME": str(user / ".config"),
            "XDG_DATA_HOME": str(user / ".local/share"), "XDG_CACHE_HOME": str(user / ".cache"),
            "HUTCH_RELEASES": releases.as_uri(), "HUTCH_NO_CHROME": "1",
            "PLAYWRIGHT_BROWSERS_PATH": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""), **env})

    run.home, run.release, run.temp = user, release, temp
    return run


SCRIPT = str(ROOT / "install.sh")


def test_install_update_failure_way_back_and_removal(machine):
    machine.release("9.0.0")
    done = machine("sh", SCRIPT)
    assert "Hutch 9.0.0 goes into ~/.hutch" in done.stdout, done.stdout + done.stderr
    root = machine.home / ".hutch"
    assert os.readlink(root / "venv") == "versions/9.0.0"
    assert (machine.home / ".local/bin/hutch").read_text().startswith(f"#!{root}/versions/9.0.0/bin/python")
    assert not (machine.home / ".bashrc").exists() and root.stat().st_mode & 0o777 == 0o700

    (root / "profiles" / "work").mkdir(parents=True)
    (root / "profiles" / "work" / "Cookies").write_text("signed in")

    # a version whose download fails and one that is damaged: nothing changes, nothing is left over
    machine.release("9.1.0")
    (machine.home / "fail").write_text("error: tcp connect error")
    done = machine("sh", SCRIPT, HUTCH_UPDATE="1")
    assert done.returncode == 1 and "a download didn't get through" in done.stderr and "stays as it was" in done.stderr
    (machine.home / "fail").unlink()
    machine.release("9.2.0", damaged=True)
    done = machine("sh", SCRIPT, HUTCH_UPDATE="1")
    assert done.returncode == 1 and "doesn't match its checksum" in done.stderr
    assert os.listdir(root / "versions") == ["9.0.0"] and not (root / ".installing").exists()

    machine.release("9.3.0")
    done = machine("sh", SCRIPT, HUTCH_UPDATE="1")
    assert done.returncode == 0, done.stderr
    assert os.readlink(root / "venv") == "versions/9.3.0"
    assert machine("hutch", "update", "--back").returncode == 0
    assert os.readlink(root / "venv") == "versions/9.0.0"

    done = machine("hutch", "uninstall", "--profiles")
    assert done.returncode == 1 and "--yes" in done.stderr and (root / "venv").exists()
    done = machine("sh", SCRIPT, HUTCH_UNINSTALL="1")
    assert done.returncode == 0 and "Your profiles are still in ~/.hutch" in done.stdout, done.stderr
    assert os.listdir(root) == ["profiles"] and (root / "profiles/work/Cookies").read_text() == "signed in"
    assert os.listdir(machine.home / ".local/bin") == []


def test_uninstall_with_profiles_and_yes_leaves_nothing(machine):
    machine.release("9.0.0")
    machine("sh", SCRIPT)
    (machine.home / ".hutch/profiles/work").mkdir(parents=True)
    done = machine("hutch", "uninstall", "--profiles", "--yes")
    assert done.returncode == 0 and not (machine.home / ".hutch").exists(), done.stderr


def test_a_second_installer_waits_for_nobody_but_does_not_interfere(machine):
    machine.release("9.0.0")
    lock = machine.home / ".hutch" / ".installing"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(str(os.getpid()))
    log = lock.parent / "logs/install.log"
    log.parent.mkdir()
    log.write_text("in progress")
    done = machine("sh", SCRIPT)
    assert done.returncode == 1 and "another installation is running" in done.stderr and lock.exists()
    assert log.read_text() == "in progress"
    assert not list(machine.temp.iterdir())


def test_no_connection_is_said_before_anything_is_written(machine):
    done = machine("sh", SCRIPT, HUTCH_RELEASES="http://127.0.0.1:9")
    assert done.returncode == 1 and "can't be fetched" in done.stderr and not (machine.home / ".hutch").exists()


def test_missing_release_metadata_leaves_no_temporary_files(machine):
    done = machine("sh", SCRIPT)
    assert done.returncode == 1 and "can't be fetched" in done.stderr
    assert not list(machine.temp.iterdir())


@pytest.mark.parametrize("fault", ["missing", "wrong_version", "two_wheels", "unexpected_name", "bad_digest"])
def test_numbered_install_requires_one_matching_release_wheel(machine, fault):
    machine.release("9.0.0")
    folder = machine.home.parent / "releases" / "download" / "v9.0.0"
    sums = folder / "SHA256SUMS"
    line = sums.read_text()
    if fault == "missing":
        sums.unlink()
    elif fault == "wrong_version":
        machine.release("9.1.0")
        sums.write_text(line.replace("9.0.0", "9.1.0"))
    elif fault == "two_wheels":
        sums.write_text(line + line.replace("9.0.0", "9.1.0"))
    elif fault == "unexpected_name":
        sums.write_text(line.replace("hutch-", "other-"))
    else:
        sums.write_text(line[1:])
    result = machine("sh", SCRIPT, HUTCH_REF="9.0.0")
    assert result.returncode == 1 and "release metadata" in result.stderr
    assert not (machine.home / ".hutch").exists()
    assert not list(machine.temp.iterdir())
