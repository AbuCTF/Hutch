"""Post-deploy smoke for the local hCaptcha vision solver. Run with the LIVE tool python
(the one `hutch` uses) so a missing extra can never pass silently again:

    HUTCH_VISION_TRIAL=1 ~/.local/share/uv/tools/hutch/bin/python scripts/smoke_vision_offline.py

Proves, with no network: the vision extra imports, the models are pulled, and the local solver
answers at least one stored corpus page. Exit 0 on success, non-zero with a clear reason otherwise.
"""
import os
import sys

os.environ.setdefault("HUTCH_VISION_TRIAL", "1")

try:
    import numpy  # noqa: F401
    import onnxruntime  # noqa: F401
    import PIL  # noqa: F401
except ImportError as e:
    sys.exit(f"FAIL: vision extra not installed ({e}); install hutch[all,vision] into the tool venv")

from hutch.vision import corpus, embed, route, skills

if not embed.ready():
    sys.exit("FAIL: vision models missing from ~/.cache/hutch/models; run embed.pull()")

tried = 0
for page in corpus.pages(corpus.ROOT):
    if not route(page.get("prompt", "")):
        continue
    tried += 1
    try:
        answer = skills.solve(page)
    except Exception:
        answer = None
    if answer and any(answer.get(k) for k in ("points", "drags", "cells")):
        kept = {k: v for k, v in answer.items() if k != "confidence"}
        print(f"SMOKE OK: {page['id']} -> {kept}")
        sys.exit(0)
    if tried >= 40:
        break

sys.exit(f"FAIL: local solver answered 0 of {tried} stored pages offline")
