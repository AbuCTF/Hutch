"""MCP client wiring: every writer merges, leaving other servers and settings alone."""

import json
import os
import subprocess
import sys

import pytest

from hutch import clients


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))
    for name in ("XDG_CONFIG_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "COPILOT_HOME", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)  # or the tests would write to the settings of whoever runs them
    monkeypatch.setattr(clients.shutil, "which", lambda _c: None)  # nothing on PATH by default
    return tmp_path


def _installation(folder, monkeypatch):
    """A Python that has a hutch-mcp beside it."""
    folder.mkdir(parents=True)
    own = folder / ("hutch-mcp.exe" if os.name == "nt" else "hutch-mcp")
    own.write_text("")
    monkeypatch.setattr(sys, "executable", str(folder / "python"))
    monkeypatch.setattr(sys, "prefix", str(folder.parent))
    return own


def test_mcp_command_is_this_installation_not_another_one_on_the_path(tmp_path, monkeypatch):
    own = _installation(tmp_path / "env" / "bin", monkeypatch)
    monkeypatch.setattr(clients.shutil, "which", lambda c: "/usr/local/bin/hutch-mcp")
    assert clients.mcp_command() == str(own)


@pytest.mark.skipif(os.name == "nt", reason="commands are copies on Windows")
def test_mcp_command_uses_the_link_on_the_path_when_it_leads_here(tmp_path, monkeypatch):
    own = _installation(tmp_path / "env" / "bin", monkeypatch)
    link = tmp_path / "hutch-mcp"
    link.symlink_to(own)
    monkeypatch.setattr(clients.shutil, "which", lambda c: str(link))
    assert clients.mcp_command() == str(link)


def test_cursor_merge_preserves_other_servers(home):
    cfg = home / ".cursor" / "mcp.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "keep": 1}))
    clients.install("cursor")
    data = json.loads(cfg.read_text())
    assert data["mcpServers"]["other"] == {"command": "x"}
    assert data["mcpServers"]["hutch"]["command"].endswith("hutch-mcp") or data["mcpServers"]["hutch"]["command"]
    assert data["keep"] == 1


def test_vscode_uses_servers_key_and_stdio_type(home):
    clients.install("vscode")
    cfg = home / ".config" / "Code" / "User" / "mcp.json"
    data = json.loads(cfg.read_text())
    assert data["servers"]["hutch"]["type"] == "stdio"
    assert "command" in data["servers"]["hutch"]


def test_codex_toml_upsert_is_idempotent(home):
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[core]\nmodel = "gpt"\n\n[mcp_servers.existing]\ncommand = "keepme"\n')
    clients.install("codex")
    clients.install("codex")
    text = cfg.read_text()
    assert text.count("[mcp_servers.hutch]") == 1
    assert text.count("[mcp_servers.existing]") == 1
    assert "keepme" in text and '[core]' in text


def test_claude_desktop_written(home):
    clients.install("claude-desktop")
    data = json.loads((home / ".config" / "Claude" / "claude_desktop_config.json").read_text())
    assert data["mcpServers"]["hutch"]["command"]


def test_dry_run_writes_nothing(home):
    cfg = home / ".cursor" / "mcp.json"
    msg = clients.install("cursor", dry_run=True)
    assert "would change" in msg
    assert not cfg.exists()


def _fake_claude(monkeypatch, *, refuse=()):
    """Record what is asked of the claude command; the verbs in `refuse` fail."""
    calls = []

    def run(command, **_kw):
        calls.append(command[2:])
        failed = command[2] in refuse and len(calls) < 3
        return subprocess.CompletedProcess(command, int(failed), "", "not today" if failed else "")

    monkeypatch.setattr(clients.shutil, "which", lambda c: "/usr/bin/claude" if c == "claude" else None)
    monkeypatch.setattr(clients.subprocess, "run", run)
    return calls


def test_claude_dry_run_asks_nothing_of_claude(home, monkeypatch):
    calls = _fake_claude(monkeypatch)
    assert "Claude Code" in clients.install("claude", dry_run=True)
    assert calls == []


def test_claude_entry_is_added_for_the_whole_user(home, monkeypatch):
    calls = _fake_claude(monkeypatch)
    clients.install("claude", few_tools=True)
    assert calls == [["add", "--scope", "user", "hutch", "-e", "HUTCH_TOOLS=lean", "--", clients.mcp_command()]]


def test_claude_keeps_its_old_entry_when_the_new_one_is_refused(home, monkeypatch):
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"hutch": {"command": "/old/hutch-mcp"}}}))
    calls = _fake_claude(monkeypatch, refuse=("add",))
    with pytest.raises(clients.ClientError, match="not today"):
        clients.install("claude")
    assert [c[0] for c in calls] == ["remove", "add", "add"]
    assert calls[-1][-1] == "/old/hutch-mcp"


def test_claude_without_cli_raises(home):
    with pytest.raises(clients.ClientError):
        clients.install("claude", dry_run=True)


def test_unknown_client_raises(home):
    with pytest.raises(clients.ClientError):
        clients.install("emacs")


def test_detect_finds_seeded_clients(home, monkeypatch):
    (home / ".cursor").mkdir()
    (home / ".codex").mkdir()
    monkeypatch.setattr(clients.shutil, "which",
                        lambda c: "/usr/bin/claude" if c == "claude" else None)
    found = clients.detect()
    assert "claude" in found and "cursor" in found and "codex" in found


def test_a_settings_file_with_comments_is_left_alone(home):
    cfg = home / ".cursor" / "mcp.json"
    cfg.parent.mkdir()
    cfg.write_text('{ // mine\n "mcpServers": {} }')
    with pytest.raises(clients.ClientError, match="left it alone"):
        clients.install("cursor")
    assert cfg.read_text() == '{ // mine\n "mcpServers": {} }'


def test_json_keeps_its_indentation_line_ends_and_mode(home):
    cfg = home / ".cursor" / "mcp.json"
    cfg.parent.mkdir()
    cfg.write_bytes(b'{\r\n    "a": "\xc3\xa9"\r\n}')
    os.chmod(cfg, 0o600)
    clients.install("cursor")
    raw = cfg.read_bytes()
    assert raw.startswith(b'{\r\n    "a": "\xc3\xa9",\r\n    "mcpServers"') and not raw.endswith(b"\n")
    assert os.name == "nt" or cfg.stat().st_mode & 0o777 == 0o600


_CODEX = """# my settings
model = "gpt"

[mcp_servers.hutch]
command = "/old/hutch-mcp" # was here
startup_timeout_sec = 40

[mcp_servers.hutch.env]
MINE = "1"

[mcp_servers.other]
command = "keep"
"""


def test_codex_update_keeps_what_the_person_added(home):
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text(_CODEX)
    clients.install("codex")
    text = cfg.read_text()
    assert "/old/hutch-mcp" not in text and text.count("[mcp_servers.hutch]") == 1
    for line in ("# my settings", "startup_timeout_sec = 40", 'MINE = "1"', '[mcp_servers.other]\ncommand = "keep"'):
        assert line in text


def test_codex_removal_takes_the_subtables_too_and_nothing_else(home):
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text(_CODEX)
    assert clients.AGENTS["codex"].remove() == [str(cfg)]
    assert cfg.read_text() == '# my settings\nmodel = "gpt"\n\n[mcp_servers.other]\ncommand = "keep"\n'
    assert clients.AGENTS["codex"].remove() == []


@pytest.mark.skipif(sys.version_info < (3, 11), reason="needs tomllib")
def test_codex_settings_with_a_mistake_are_left_alone(home):
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text("model = \n")
    with pytest.raises(clients.ClientError, match="left it alone"):
        clients.install("codex")
    assert cfg.read_text() == "model = \n"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux finds its screen through variables")
def test_codex_hands_over_the_screen_and_an_entry_without_it_is_called_outdated(home, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text(f"[mcp_servers.hutch]\ncommand = {json.dumps(sys.executable)}\n")
    row, = clients.states()
    assert row["connected"] and row["outdated"]
    clients.install("codex")
    assert '"DISPLAY"' in cfg.read_text()
    row, = clients.states()
    assert not row["outdated"]


@pytest.mark.parametrize("before, keys", [({}, ("mcp",)), ({"mcp": {"servers": {}}}, ("mcp", "servers"))])
def test_opencode_is_written_the_way_its_version_reads_it(home, monkeypatch, before, keys):
    monkeypatch.delattr(clients.AGENTS["opencode"], "_two", raising=False)
    cfg = home / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps(before))
    clients.install("opencode")
    data = json.loads(cfg.read_text())
    for key in keys:
        data = data[key]
    assert data["hutch"]["type"] == "local" and isinstance(data["hutch"]["command"], list)
    assert clients.AGENTS["opencode"].read().command == clients.mcp_command()
    monkeypatch.delattr(clients.AGENTS["opencode"], "_two", raising=False)


def _server(tmp_path, body):
    script = tmp_path / "server.py"
    script.write_text(body)
    return clients.Server(sys.executable, [str(script)])


def test_probe_counts_the_tools_of_a_server_that_answers(tmp_path):
    seen = clients.probe(_server(tmp_path, """
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    if m.get("id") == 1: print(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}), flush=True)
    if m.get("id") == 2: print(json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": [1, 2]}}), flush=True)
"""))
    assert seen["ok"] and seen["tools"] == 2


@pytest.mark.parametrize("body, reason", [
    ("raise SystemExit('no Python here')", "it stopped at once: no Python here"),
    ("print('hello', flush=True); import time; time.sleep(5)", "it printed something that is not MCP: hello"),
    ("import time; time.sleep(9)", "no answer within 1 s"),
])
def test_probe_says_why_a_server_does_not_answer(tmp_path, body, reason):
    assert clients.probe(_server(tmp_path, body), timeout=1 if "9" in body else 20) == {"ok": False, "error": reason}


def test_probe_of_a_missing_program():
    assert clients.probe(clients.Server("/nowhere/hutch-mcp"))["error"] == "/nowhere/hutch-mcp doesn't exist"


def test_project_mode_adds_to_the_repository_and_keeps_its_other_servers(tmp_path, capsys):
    (tmp_path / ".mcp.json").write_text('{"mcpServers": {"other": {"command": "x"}}}')
    clients.connect_project(str(tmp_path), few_tools=True)
    servers = json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"]
    assert servers == {"other": {"command": "x"}, "hutch": {"command": "hutch-mcp", "env": {"HUTCH_TOOLS": "lean"}}}
    skill = (tmp_path / ".claude" / "skills" / "hutch" / "SKILL.md").read_text()
    assert skill.startswith("---\nname: hutch\n") and "{{NAME}}" in skill
    assert clients.INSTALL_SH in capsys.readouterr().out
    clients.connect_project(str(tmp_path), few_tools=True)
    out = capsys.readouterr().out
    assert out.count("Unchanged:") == 2 and "Wrote" not in out


def test_the_choice_of_tools_stays_until_somebody_changes_it(home):
    path = home / ".cursor" / "mcp.json"
    path.parent.mkdir()

    def lean():
        return json.loads(path.read_text())["mcpServers"]["hutch"].get("env", {}).get("HUTCH_TOOLS") == "lean"
    clients.install("cursor")
    assert lean() == clients.FEW_TOOLS
    clients.install("cursor", few_tools=True)
    clients.install("cursor")
    assert lean()
    clients.install("cursor", few_tools=False)
    clients.install("cursor")
    assert not lean()
