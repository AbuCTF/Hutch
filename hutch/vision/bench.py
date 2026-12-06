"""Per-family page accuracy of hCaptcha handlers over a corpus.

    python -m hutch.vision.bench --corpus DIR --handlers oracle,local,llm --split held

A handler takes a page's meta and returns an answer with a ``confidence``, or None to hand the page to the
fallback. Pages are scored against :func:`corpus.truth`: a reviewed ``gold``, or with ``--labels any`` also the
answer of a session that passed, which hCaptcha sometimes accepts with a wrong page. Unlabelled pages count
toward coverage only; blank pages (captured before the challenge drew) are skipped. Per family it reports coverage, precision with its Wilson 95% lower bound, the
LLM calls made per page and latency. Each run appends a JSON line, tagged with the load average, to the history.

The ``llm`` arms send the page to the configured solver command (``HUTCH_SOLVER`` or the ``solver`` config key)
exactly as a live fallback would. Only labelled pages recorded on our own lab sitekey (``origin`` live) are sent.
"""

import argparse
import asyncio
import collections
import json
import math
import os
import shlex
import statistics
import subprocess
import time

import hutch
from hutch.vision import corpus

CALLS = collections.Counter()


def _skills():
    from hutch.vision import skills
    return skills


def _gold(page):
    gold = corpus.truth(page)
    if gold and "boxes" in gold:
        return {"points": [[x + w / 2, y + h / 2] for x, y, w, h in gold["boxes"]]}
    return gold


def family(page):
    """The family today's router gives the page's prompt, so pages recorded before a family existed are counted."""
    from hutch import vision
    fam = vision.route(page.get("prompt") or "")
    return fam["name"] if fam else "unknown"


def _solver(task):
    from hutch import config
    command = os.environ.get("HUTCH_SOLVER") or config.get("solver")
    out = subprocess.run(shlex.split(command), input=json.dumps(task), capture_output=True, text=True, timeout=120)
    try:
        return json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": out.stderr[-200:] or "the solver printed no json"}


def _llm(page):
    """The live fallback on a stored page. Pages from anywhere but our own sitekey never leave the box."""
    if page.get("origin") != "live":
        return None
    from hutch import hcaptcha, vision
    skills = _skills()
    live = {**page, "image": skills.view(page), "frames": skills.frames(page)}

    async def solver(task):
        return _solver(task)

    CALLS["llm"] += 1
    got = asyncio.run(hcaptcha._fallback(solver, live, vision.route(page["prompt"]), hcaptcha.LAB_URL))
    return got and {**got, "confidence": 1.0}


HANDLERS = {
    "oracle": lambda page: _gold(page) and {**_gold(page), "confidence": 1.0},
    "stub": lambda page: None,
    "local": lambda page: _skills().solve(page),
    "local-raw": lambda page: _skills().answer(page),
    "llm": _llm,
    "local+llm": lambda page: _skills().solve(page) or _llm(page),
}

HISTORY = os.path.expanduser("~/.hutch/hcaptcha/bench.jsonl")


def _p(values, q):
    if not values:
        return 0.0
    return statistics.quantiles(values, n=100, method="inclusive")[q - 1] if len(values) > 1 else values[0]


def wilson(right, n, z=1.96):
    """Lower bound of the Wilson score interval for ``right`` successes in ``n``; None when ``n`` is 0."""
    if not n:
        return None
    p = right / n
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


def run(pages, handler, weak=True):
    """Score ``handler`` over ``pages``: ``{"families": {name: row}, "sessions": n, "sessions_local": n}``."""
    rows = collections.defaultdict(lambda: {"pages": 0, "labelled": 0, "answered": 0, "scored": 0, "right": 0,
                                            "llm": 0, "ms": []})
    sessions = collections.defaultdict(list)
    for page in pages:
        if page.get("blank"):
            continue
        gold = corpus.truth(page, weak)
        calls = CALLS["llm"]
        started = time.perf_counter()
        answer = handler(page)
        row = rows[family(page)]
        row["ms"].append((time.perf_counter() - started) * 1000)
        row["llm"] += CALLS["llm"] - calls
        row["pages"] += 1
        row["labelled"] += gold is not None
        row["answered"] += answer is not None
        row["scored"] += answer is not None and gold is not None
        right = gold is not None and corpus.correct(answer, gold)
        row["right"] += right
        sessions[page.get("session") or page["id"]].append(right)
    families = {}
    for name, row in sorted(rows.items()):
        ms = row.pop("ms")
        families[name] = {**row, "coverage": row["answered"] / row["pages"],
                          "precision": row["right"] / row["scored"] if row["scored"] else None,
                          "wilson": wilson(row["right"], row["scored"]), "llm_rate": row["llm"] / row["pages"],
                          "p50_ms": round(_p(ms, 50), 1), "p95_ms": round(_p(ms, 95), 1)}
    return {"families": families, "sessions": len(sessions),
            "sessions_local": sum(all(v) for v in sessions.values())}


def table(name, result, load=None):
    fmt = lambda v: "-" if v is None else f"{v:.0%}"
    head = f"### {name}" + (f" (load5 {load[0]:.1f} -> {load[1]:.1f})" if load else "")
    lines = [head, "", "| family | pages | labelled | coverage | right/scored | precision | wilson95 | llm/page "
             "| p50 ms | p95 ms |", "|---|---|---|---|---|---|---|---|---|---|"]
    for fam, r in result["families"].items():
        lines.append(f"| {fam} | {r['pages']} | {r['labelled']} | {fmt(r['coverage'])} | {r['right']}/{r['scored']} "
                     f"| {fmt(r['precision'])} | {fmt(r['wilson'])} | {r['llm_rate']:.2f} "
                     f"| {r['p50_ms']} | {r['p95_ms']} |")
    lines += ["", f"sessions cleared with no fallback: {result['sessions_local']}/{result['sessions']}"]
    return "\n".join(lines)


def select(pages, split="all", families=None):
    """Mark blank pages and keep those in ``split`` (all | calib | held) and, if given, in ``families``."""
    pages = list(pages)
    for page in pages:
        page["blank"] = corpus.puzzle(page) is None
    if split != "all":
        where = corpus.splits(pages)
        pages = [p for p in pages if where[p["id"]] == split]
    return [p for p in pages if not families or family(p) in families]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="hutch hcaptcha bench")
    ap.add_argument("--corpus", default=corpus.ROOT)
    ap.add_argument("--handlers", default="oracle,stub")
    ap.add_argument("--split", default="all", choices=("all", "calib", "held"))
    ap.add_argument("--labels", default="gold", choices=("any", "gold"),
                    help="gold: score only reviewed labels; any: also the answers of sessions that passed (about one "
                         "in six of those is wrong)")
    ap.add_argument("--families", default="", help="comma-separated families to keep")
    ap.add_argument("--history", default=HISTORY, help="append a JSON line per handler here ('' to skip)")
    args = ap.parse_args(argv)
    pages = select(corpus.pages(args.corpus), args.split, set(filter(None, args.families.split(","))))
    for name in args.handlers.split(","):
        weak = args.labels == "any"
        arm = [p for p in pages if "llm" not in name or (p.get("origin") == "live" and corpus.truth(p, weak))]
        before = os.getloadavg()[1]
        result = run(arm, HANDLERS[name], weak)
        load = (before, os.getloadavg()[1])
        print(table(name, result, load), end="\n\n")
        if args.history:
            os.makedirs(os.path.dirname(args.history), exist_ok=True)
            with open(args.history, "a") as f:
                f.write(json.dumps({"at": time.time(), "hutch": hutch.__version__, "handler": name,
                                    "corpus": args.corpus, "split": args.split, "labels": args.labels,
                                    "load5": load, **result}) + "\n")


if __name__ == "__main__":
    main()
