"""The command line as a person or a script meets it. Each run is a process of its own, as in real use."""

import json
import os
import subprocess
import sys

import pytest

from hutch import cli, completion, ui


@pytest.fixture
def hutch(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("FORCE_COLOR", "HUTCH_DEBUG")}
    env.update(HOME=str(tmp_path), HUTCH_SECRETS=str(tmp_path / "secrets.json"), HUTCH_CONFIG=str(tmp_path / "config.json"))
    base = str(tmp_path / "profiles")

    def run(*args, input=None):
        return subprocess.run([sys.executable, "-m", "hutch", "--base-dir", base, *args], capture_output=True,
                              text=True, encoding="utf-8", env=env, input=input, timeout=60)
    return run


def test_without_a_command_it_shows_the_start_page(hutch):
    done = hutch()
    assert done.returncode == 0 and done.stdout == hutch("help").stdout == hutch("--help").stdout
    assert "hutch open work" in done.stdout and "caido" not in done.stdout.lower()


def test_help_all_lists_every_command_and_no_old_name(hutch):
    listed = {line.split()[0] for line in hutch("help", "all").stdout.splitlines() if line.startswith("  ")}
    cli.build_parser()
    assert {n for n, c in cli.COMMANDS.items() if not c.hidden} <= listed
    assert not {"browse", "stop", "destroy", "gc", "ps"} & listed


@pytest.mark.parametrize("name", ["open", "connect", "secret", "caido", "browse", "uninstall"])
def test_each_command_explains_itself_two_ways(hutch, name):
    assert hutch("help", name).stdout == hutch(name, "--help").stdout != ""


@pytest.mark.parametrize("args, said", [
    (("opne",), "hutch: there is no command 'opne' (did you mean hutch open?)"),
    (("open",), "hutch: hutch open needs a profile name (write it as: hutch open <profile> [url])"),
    (("open", "work", "--heedless"), "hutch: hutch open doesn't know --heedless (did you mean --headless?)"),
    (("completion", "ksh"), "hutch: 'ksh' is not one of bash, zsh, fish and powershell (hutch help completion explains it)"),
])
def test_a_mistake_in_the_command_exits_2_and_says_what_to_write(hutch, args, said):
    done = hutch(*args)
    assert (done.returncode, done.stdout, done.stderr) == (2, "", said + "\n")


def test_a_failure_is_one_line_that_names_the_way_out(hutch):
    hutch("create", "work")
    done = hutch("open", "work", "--browser", "/bin/sh")
    assert done.returncode == 1 and done.stdout == "" and len(done.stderr.splitlines()) == 1
    assert "hutch copy work NEW" in done.stderr
    assert "did you mean work?" in hutch("status", "wrok").stderr


def test_profiles_by_their_new_and_old_names(hutch, tmp_path):
    assert hutch("create", "one", "--tag", "team=red").stdout == "Created profile one.\n"
    assert hutch("create", "one").stdout == "one already exists.\n"
    assert hutch("copy", "one", "two").returncode == hutch("clone", "one", "three").returncode == 0
    file = str(tmp_path / "one.tar.gz")
    assert hutch("export", "one", file).returncode == 0
    assert hutch("import", file, "four").returncode == hutch("profile", "import", file, "five").returncode == 0
    assert [r["name"] for r in json.loads(hutch("list", "--json").stdout)] == ["five", "four", "one", "three", "two"]
    assert hutch("delete", "two").returncode == hutch("destroy", "three").returncode == 0
    assert hutch("_names").stdout.split() == ["five", "four", "one"]
    assert hutch("-q", "delete", "five").stdout == ""


def test_an_empty_list_says_how_to_begin_and_is_an_empty_list_as_json(hutch):
    assert "hutch open work" in hutch("list").stdout
    assert json.loads(hutch("list", "--json").stdout) == []
    assert hutch("ps").returncode == hutch("stop", "--all").returncode == 0


def test_an_unreadable_profile_is_named_and_hides_no_other(hutch, tmp_path):
    hutch("create", "good")
    hutch("create", "bad")
    (tmp_path / "profiles" / "bad" / "hutch_meta.json").write_text("{")
    done = hutch("list")
    assert "good" in done.stdout and "bad" in done.stderr and done.returncode == 0


def test_a_fault_inside_hutch_says_so_and_where_to_report_it(monkeypatch, capsys):
    monkeypatch.delenv("HUTCH_DEBUG", raising=False)
    monkeypatch.setattr(cli, "cmd_names", lambda _args: None.nothing)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["_names"])
    assert stopped.value.code == 1
    said = capsys.readouterr().err
    assert "went wrong inside Hutch" in said and cli.ISSUES in said
    monkeypatch.setenv("HUTCH_DEBUG", "1")
    with pytest.raises(AttributeError):
        cli.main(["_names"])


def test_ctrl_c_exits_130_without_a_traceback(monkeypatch, capsys):
    def stop(_args):
        raise KeyboardInterrupt
    monkeypatch.setattr(cli, "cmd_names", stop)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["_names"])
    assert stopped.value.code == 130 and capsys.readouterr().err == ""


def test_hutch_mcp_serves(hutch):
    pytest.importorskip("mcp")
    ask = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
           "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    done = hutch("mcp", input=json.dumps(ask) + "\n")
    assert json.loads(done.stdout.splitlines()[0])["id"] == 1, done.stderr


@pytest.mark.parametrize("shell", completion.INSTALL)
def test_completion_knows_commands_and_which_take_a_profile(hutch, shell):
    text = hutch("completion", shell).stdout
    assert "open" in text and "hutch _names" in text and "claude" in text and "destroy" in text


def test_bash_completion_completes(hutch, tmp_path):
    if os.name == "nt" or not os.path.exists("/bin/bash"):
        pytest.skip("needs bash")
    script = tmp_path / "c.sh"
    script.write_text(hutch("completion", "bash").stdout + """
hutch() { echo alpha; echo beta; }
COMP_WORDS=(hutch unin); COMP_CWORD=1; _hutch; echo "${COMPREPLY[@]}"
COMP_WORDS=(hutch open b); COMP_CWORD=2; _hutch; echo "${COMPREPLY[@]}"
COMP_WORDS=(hutch connect cl); COMP_CWORD=2; _hutch; echo "${COMPREPLY[@]}"
""")
    done = subprocess.run(["/bin/bash", str(script)], capture_output=True, text=True, timeout=20)
    assert done.stdout.splitlines() == ["uninstall", "beta", "claude claude-desktop"], done.stderr


def test_the_daemon_says_that_it_does_not_run_on_windows(monkeypatch):
    monkeypatch.setattr(cli.os, "name", "nt")
    with pytest.raises(ui.Fail, match="Windows"):
        cli.cmd_daemon(None).send(None)
