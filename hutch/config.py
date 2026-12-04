"""A small on-disk config, for values a session must read no matter how it was launched.

Env vars only reach a process that inherited them; a session driven over the CLI or a long-lived server
may not have them. Config lives in a file (``~/.hutch/config.json``, or ``HUTCH_CONFIG``) so every process
reads the same value. It holds values such as the solver command (``solver``) and response-hook endpoint.
"""

import json
import os


_DEFAULTS = {
    "response_hook_url": None,
    "response_hook_token_file": "~/.secrets/hutch_response_hook.token",
}


def path():
    return os.environ.get("HUTCH_CONFIG") or os.path.expanduser("~/.hutch/config.json")


def _load():
    try:
        with open(path()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def get(key, default=None):
    if default is None and key in _DEFAULTS:
        default = _DEFAULTS[key]
    value = _load().get(key, default)
    return value if value is not None else default


def data():
    """A copy of the whole config, for listing."""
    return dict(_load())


def set(key, value):
    data = _load()
    data[key] = value
    _save(data)


def unset(key):
    data = _load()
    if data.pop(key, None) is not None:
        _save(data)


def _save(data):
    p = path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, p)
