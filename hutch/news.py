"""What is new on a page since somebody last asked, also when that was on another day.

The profile keeps a short hash of every line that was there, never the line, so nothing private lands in a file."""

import hashlib
import json
import os
import re
import time
import urllib.parse

_KEPT = 5_000     # lines remembered for one place; a line that goes and comes back is not new
_REF = re.compile(r"(?<!\S)(?:f\d+)?e\d+(?= )")
# these change with every look and say nothing new
_AGO = re.compile(r"\b(just now|(\d+|an?|one)\s*(s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?|d|days?)( ago)?)\b", re.I)


def _hash(text):
    return hashlib.blake2b(text.encode(), digest_size=8).hexdigest()


def update(profile_dir, url, where, page):
    """(the lines of ``page`` that are new, when the last look was) and notes them. (page, None) for a first look."""
    parts = urllib.parse.urlsplit(url)
    path = os.path.join(profile_dir, "hutch_news", _hash(f"{parts.scheme}://{parts.netloc}{parts.path} {where}") + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            before = json.load(f)
        known, at = before["lines"], before["at"]
    except (OSError, ValueError, KeyError):
        known, at = [], None
    told, seen = set(known), {}
    fresh = []
    for line in page:
        text = " ".join(_AGO.sub("", _REF.sub("", line.text)).split())
        key = _hash(text)
        if text and key not in told and key not in seen:
            fresh.append(line)
        seen[key] = True
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".new", "w", encoding="utf-8") as f:
        json.dump({"at": time.time(), "lines": ([k for k in known if k not in seen] + list(seen))[-_KEPT:]}, f)
    os.replace(path + ".new", path)
    return (fresh, time.strftime("%Y-%m-%d %H:%M", time.localtime(at))) if at else (page, None)
