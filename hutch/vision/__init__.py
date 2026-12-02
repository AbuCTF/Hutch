"""Local vision for hCaptcha: route a challenge prompt to a family, and a family to a handler.

Families live in ``families.json`` (data, not code). Each lists the prompts it covers, the page type
(``binary`` 3x3 tiles, ``area`` click points, ``drag``), the handler that answers it locally (``fallback``
means always hand the page to the outside solver), how many targets a page wants and the confidence a
local answer must reach. Heavy dependencies load only inside handlers, behind the ``vision`` extra.
"""

import difflib
import functools
import json
import os
import re

_COUNTS = {"two": 2, "three": 3, "four": 4, "five": 5}


def normalize(prompt):
    """Lowercase, drop a variable tail after ':' and everything but letters, and a leading 'please'."""
    words = re.sub(r"[^a-z ]+", " ", (prompt or "").lower().split(":")[0]).split()
    return " ".join(words[1:] if words[:1] == ["please"] else words)


@functools.cache
def families():
    with open(os.path.join(os.path.dirname(__file__), "families.json")) as f:
        return json.load(f)


@functools.cache
def _index():
    return {normalize(p): fam for fam in families() for p in fam["prompts"]}


def route(prompt, cutoff=0.85):
    """The family for a prompt, or None when none is close enough (a new family: fallback and record)."""
    key, index = normalize(prompt), _index()
    if key in index:
        return index[key]
    near = difflib.get_close_matches(key, index, n=1, cutoff=cutoff)
    return index[near[0]] if near else None


def count(prompt, family=None):
    """Targets a page wants: a number word in the prompt ('the TWO towers'), else the family's k, else None."""
    hit = re.search(r"\b(" + "|".join(_COUNTS) + r")\b", normalize(prompt))
    return _COUNTS[hit.group(1)] if hit else (family or {}).get("k")
