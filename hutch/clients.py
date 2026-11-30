"""Wire hutch's MCP server into the agent clients on this machine.

One job: point Claude Code, Codex, Cursor, VS Code or Claude Desktop at the
``hutch-mcp`` stdio server. Each writer merges — it adds or replaces only the
``hutch`` entry and leaves every other server and setting untouched — so it is
safe to re-run. ``hutch mcp install`` drives it; so does the installer.
"""

import json
import os
import platform
import shutil
import subprocess
import sys

CLIENTS = ("claude", "codex", "cursor", "vscode", "claude-desktop")


class ClientError(Exception):
    pass


def mcp_command():
    """Absolute path to the ``hutch-mcp`` launcher, so a config works whatever the
    client's PATH is. Falls back to the bare name if it cannot be located."""
    found = shutil.which("hutch-mcp")
    if found:
        return found
    cand = os.path.join(os.path.dirname(sys.executable), "hutch-mcp")
    if os.name == "nt" and not os.path.exists(cand):
        cand += ".exe"
    return cand if os.path.exists(cand) else "hutch-mcp"


def _home(*parts):
    return os.path.join(os.path.expanduser("~"), *parts)


def _appdata(*parts):
    base = os.environ.get("APPDATA") or _home("AppData", "Roaming")
    return os.path.join(base, *parts)


def _vscode_user_dir():
    if sys.platform == "darwin":
        return _home("Library", "Application Support", "Code", "User")
    if sys.platform == "win32":
        return _appdata("Code", "User")
    return _home(".config", "Code", "User")


def _claude_desktop_config():
    if sys.platform == "darwin":
        return _home("Library", "Application Support", "Claude", "claude_desktop_config.json")
    if sys.platform == "win32":
        return _appdata("Claude", "claude_desktop_config.json")
    return _home(".config", "Claude", "claude_desktop_config.json")


def detect():
    """The clients that look installed on this machine."""
    found = []
    if shutil.which("claude"):
        found.append("claude")
    if shutil.which("codex") or os.path.isdir(_home(".codex")):
        found.append("codex")
    if os.path.isdir(_home(".cursor")):
        found.append("cursor")
    if shutil.which("code") or os.path.isdir(_vscode_user_dir()):
        found.append("vscode")
    if os.path.isdir(os.path.dirname(_claude_desktop_config())):
        found.append("claude-desktop")
    return found


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
        return json.loads(text) if text else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ClientError(f"cannot read {path}: {e}")


def _write_json(path, data, dry_run):
    body = json.dumps(data, indent=2) + "\n"
    if dry_run:
        return f"would write {path}"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(body)
    return f"wrote {path}"


def _merge_json_server(path, top_key, entry, dry_run, type_stdio=False):
    data = _load_json(path)
    servers = data.get(top_key)
    if not isinstance(servers, dict):
        servers = {}
    item = {"type": "stdio"} if type_stdio else {}
    item["command"] = entry
    servers["hutch"] = item
    data[top_key] = servers
    return _write_json(path, data, dry_run)


def _configure_claude(cmd, dry_run):
    claude = shutil.which("claude")
    if not claude:
        raise ClientError("the 'claude' CLI is not on PATH; install Claude Code first")
    add = [claude, "mcp", "add", "--scope", "user", "hutch", "--", cmd]
    if dry_run:
        return "would run: " + " ".join(add)
    subprocess.run([claude, "mcp", "remove", "--scope", "user", "hutch"],
                   capture_output=True, text=True)  # idempotent: ignore if absent
    done = subprocess.run(add, capture_output=True, text=True)
    if done.returncode != 0:
        raise ClientError((done.stderr or done.stdout or "claude mcp add failed").strip())
    return "ran: claude mcp add --scope user hutch -- " + cmd


def _configure_codex(cmd, dry_run):
    path = _home(".codex", "config.toml")
    block = f'[mcp_servers.hutch]\ncommand = {json.dumps(cmd)}\n'
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = ""
    except OSError as e:
        raise ClientError(f"cannot read {path}: {e}")

    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines)
                  if ln.strip() == "[mcp_servers.hutch]"), None)
    if start is not None:
        end = next((j for j in range(start + 1, len(lines))
                    if lines[j].lstrip().startswith("[")), len(lines))
        new_text = "\n".join(lines[:start] + block.rstrip("\n").split("\n") + lines[end:])
        new_text = new_text.rstrip("\n") + "\n"
    else:
        sep = "" if text == "" or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        new_text = text + sep + block
    if dry_run:
        return f"would update {path} ([mcp_servers.hutch])"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(new_text)
    return f"updated {path} ([mcp_servers.hutch])"


def _configure_cursor(cmd, dry_run):
    return _merge_json_server(_home(".cursor", "mcp.json"), "mcpServers", cmd, dry_run)


def _configure_vscode(cmd, dry_run):
    return _merge_json_server(os.path.join(_vscode_user_dir(), "mcp.json"),
                              "servers", cmd, dry_run, type_stdio=True)


def _configure_claude_desktop(cmd, dry_run):
    return _merge_json_server(_claude_desktop_config(), "mcpServers", cmd, dry_run)


_CONFIGURE = {
    "claude": _configure_claude,
    "codex": _configure_codex,
    "cursor": _configure_cursor,
    "vscode": _configure_vscode,
    "claude-desktop": _configure_claude_desktop,
}


def install(client, *, dry_run=False):
    """Wire one client to hutch's MCP server. Returns a one-line summary."""
    if client not in _CONFIGURE:
        raise ClientError(f"unknown client '{client}', use one of: {', '.join(CLIENTS)}")
    return _CONFIGURE[client](mcp_command(), dry_run)
