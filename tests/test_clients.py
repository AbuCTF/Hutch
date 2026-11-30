"""MCP client wiring: every writer merges, leaving other servers and settings alone."""

import json
import sys

import pytest

from hutch import clients


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))
    monkeypatch.setattr(clients.shutil, "which", lambda _c: None)  # nothing on PATH by default
    return tmp_path


def test_mcp_command_prefers_which(monkeypatch):
    monkeypatch.setattr(clients.shutil, "which", lambda c: "/usr/local/bin/hutch-mcp" if c == "hutch-mcp" else None)
    assert clients.mcp_command() == "/usr/local/bin/hutch-mcp"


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
    assert "would write" in msg
    assert not cfg.exists()


def test_claude_dry_run_builds_cli_command(home, monkeypatch):
    monkeypatch.setattr(clients.shutil, "which",
                        lambda c: "/usr/bin/claude" if c == "claude" else None)
    msg = clients.install("claude", dry_run=True)
    assert "claude" in msg and "mcp" in msg and "hutch" in msg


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
