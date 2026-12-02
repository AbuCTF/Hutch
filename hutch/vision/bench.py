"""Per-family page accuracy of hCaptcha handlers over a corpus.

    python -m hutch.vision.bench --corpus DIR --handlers oracle,stub

A handler takes a page's meta and returns an answer with a ``confidence``, or None to hand the page to the
fallback. Per family it reports pages, coverage (answered locally), precision (right among answered) and
latency; overall, the share of sessions a handler would clear with no fallback at all. Each run appends a
JSON line to the history file so drift shows when hCaptcha rotates content.
"""

import argparse
import collections
import json
import os
import statistics
import time

import hutch
from hutch.vision import corpus

def _skills():
    from hutch.vision import skills
    return skills


def _gold(page):
    gold = page.get("gold") or page["answer"]
    if "boxes" in gold:
        return {"points": [[x + w / 2, y + h / 2] for x, y, w, h in gold["boxes"]]}
    return gold


HANDLERS = {
    "oracle": lambda page: {**_gold(page), "confidence": 1.0},
    "stub": lambda page: None,
    "local": lambda page: _skills().solve(page),
    "local-raw": lambda page: _skills().answer(page),
}

HISTORY = os.path.expanduser("~/.hutch/hcaptcha/bench.jsonl")


def _p(values, q):
    if not values:
        return 0.0
    return statistics.quantiles(values, n=100, method="inclusive")[q - 1] if len(values) > 1 else values[0]


def run(pages, handler):
    """Score ``handler`` over ``pages``: ``{"families": {name: row}, "sessions": n, "sessions_local": n}``."""
    rows = collections.defaultdict(lambda: {"pages": 0, "answered": 0, "right": 0, "ms": []})
    sessions = collections.defaultdict(list)
    for page in pages:
        started = time.perf_counter()
        answer = handler(page)
        row = rows[page.get("family") or "unknown"]
        row["ms"].append((time.perf_counter() - started) * 1000)
        row["pages"] += 1
        right = corpus.correct(answer, page.get("gold") or page["answer"])
        row["answered"] += answer is not None
        row["right"] += right
        sessions[page.get("session") or page["id"]].append(right)
    families = {}
    for name, row in sorted(rows.items()):
        ms = row.pop("ms")
        families[name] = {**row, "coverage": row["answered"] / row["pages"],
                          "precision": row["right"] / row["answered"] if row["answered"] else None,
                          "p50_ms": round(_p(ms, 50), 1), "p95_ms": round(_p(ms, 95), 1)}
    return {"families": families, "sessions": len(sessions),
            "sessions_local": sum(all(v) for v in sessions.values())}


def table(name, result):
    fmt = lambda v: "-" if v is None else f"{v:.0%}"
    lines = [f"### {name}", "", "| family | pages | coverage | precision | p50 ms | p95 ms |",
             "|---|---|---|---|---|---|"]
    for fam, r in result["families"].items():
        lines.append(f"| {fam} | {r['pages']} | {fmt(r['coverage'])} | {fmt(r['precision'])} "
                     f"| {r['p50_ms']} | {r['p95_ms']} |")
    lines += ["", f"sessions cleared with no fallback: {result['sessions_local']}/{result['sessions']}"]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="hutch hcaptcha bench")
    ap.add_argument("--corpus", default=corpus.ROOT)
    ap.add_argument("--handlers", default="oracle,stub")
    ap.add_argument("--history", default=HISTORY, help="append a JSON line per handler here ('' to skip)")
    args = ap.parse_args(argv)
    pages = list(corpus.pages(args.corpus))
    for name in args.handlers.split(","):
        result = run(pages, HANDLERS[name])
        print(table(name, result), end="\n\n")
        if args.history:
            os.makedirs(os.path.dirname(args.history), exist_ok=True)
            with open(args.history, "a") as f:
                f.write(json.dumps({"at": time.time(), "hutch": hutch.__version__, "handler": name,
                                    "corpus": args.corpus, **result}) + "\n")


if __name__ == "__main__":
    main()
