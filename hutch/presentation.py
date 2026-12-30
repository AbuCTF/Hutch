"""Text for a model. Keep the original batch result for decisions about effects."""

import re
from collections.abc import Mapping
from typing import Any

from .errors import UsageError

_TAG = re.compile(r"<\s*/?\s*untrusted_web_content", re.IGNORECASE)
_OPEN = "<untrusted_web_content>"
_CLOSE = "</untrusted_web_content>"


def check_budget(max_chars):
    if type(max_chars) is not int or max_chars < 256:
        raise UsageError("max_chars must be an integer of at least 256")


def _escape(text):
    return _TAG.sub(lambda m: "&lt;" + m.group(0)[1:], text or "")


def _untrusted(text, inline=False):
    """Page text in an envelope the page cannot close."""
    sep = "" if inline else "\n"
    return f"{_OPEN}{sep}{_escape(text)}{sep}{_CLOSE}"


def batch_text(result: Mapping[str, Any], *, max_chars: int = 6000) -> str:
    """Bound a Session.do result for an agent, excluding host-only step metadata.

    The limit counts Unicode characters including the header and envelope.
    Never use this lossy projection to authorize a write or decide on a retry.
    """
    check_budget(max_chars)
    done, steps = result["done"], result["steps"]
    if type(done) is not int or type(steps) is not int or not 0 <= done <= steps:
        raise ValueError("invalid step counts")
    header = f"done {done} of {steps}"
    parts = []
    if not result["ok"]:
        report = result.get("report")
        status = report[-1]["status"] if report else None
        header += ", stopped"
        if status in ("uncertain", "not_started"):
            header += f" ({status})"
        if result["error"]:
            parts.append(result["error"])
    if result.get("view_status") == "unavailable":
        header += ", view unavailable"
    parts.append(f"{result['url']} — {result['title']}")
    parts.extend(result["said"])
    if result["page"]:
        parts.append(result["page"])
    parts.extend(result.get("routes", ()))
    parts.extend(result["notes"])
    body = _escape("\n".join(parts))
    room = max_chars - len(header) - len(_OPEN) - len(_CLOSE) - 3
    if len(body) > room:
        notice, gap = ", truncated", "…\n…"
        header += notice
        room -= len(notice) + len(gap)
        if room < 3:
            raise ValueError("step counts exceed max_chars")
        tail = room // 3
        body = body[:room - tail] + gap + body[-tail:]
    return f"{header}\n{_OPEN}\n{body}\n{_CLOSE}"
