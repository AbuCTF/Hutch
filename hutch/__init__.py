def _find_version():
    # a checkout reports its own pyproject.toml: the metadata an editable install wrote at install time goes stale
    import os
    import re
    try:
        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "pyproject.toml")) as f:
            found = re.search(r'^version = "([^"]+)"', f.read(), re.M)
        if found:
            return found.group(1)
    except OSError:
        pass
    try:
        from importlib.metadata import version
        return version("hutch")
    except Exception:
        return "0.0.0"


__version__ = _find_version()

# loaded on first use: together they take 0.2 s, and most commands need few of them
_HOME = {
    "batch_text": "presentation",
    "ArtifactStore": "artifacts",
    "CaidoClient": "caido", "CaidoConfig": "caido", "CaidoError": "caido",
    "ConsoleEntry": "context", "Context": "context", "Diff": "context", "ErrorEntry": "context",
    "NavigationEntry": "context", "NetworkEntry": "context", "Snapshot": "context",
    "ResponseDiff": "differ", "diff_responses": "differ",
    "DownloadEvent": "events", "FileRequest": "events", "Observation": "events", "ObservationBatch": "events",
    "Pool": "pool",
    "ChallengeBlocked": "session", "ProxyConfig": "session", "Session": "session", "SessionState": "session",
}
__all__ = [*_HOME, "__version__"]


def __getattr__(name):
    if name not in _HOME:
        raise AttributeError(f"module 'hutch' has no attribute {name!r}")
    from importlib import import_module
    value = globals()[name] = getattr(import_module("." + _HOME[name], __name__), name)
    return value


def __dir__():
    return sorted({*globals(), *__all__})
