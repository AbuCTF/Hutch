"""Measures how well a browser tool carries out tasks whose steps are already known.

    python bench/web/run.py hutch --runs 5 --out hutch.jsonl
    python bench/web/run.py browser-use --runs 5 --out bu.jsonl      # in a venv with browser-use
    python bench/web/run.py --report hutch.jsonl bu.jsonl

No model runs: a plan stands in for it, and each driver carries the plan out in the way that tool's own instructions
teach. So the numbers compare the tools, not how often a model chooses well. Between two calls the plan waits as long as
a fast model needs to answer (THINKS), since a page goes on meanwhile; the seconds reported are without that. Tokens need the ``tokenizers`` package and
a tokenizer.json in BENCH_TOKENIZER; without it they are estimated as a quarter of the characters."""

import argparse
import asyncio
import contextlib
import json
import os
import statistics
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from site_pages import Site  # noqa: E402
from tasks import FILE_TEXT, TASKS  # noqa: E402


THINKS = 0.9  # s: DeepSeek V4.1 Flash's first token and a short answer, measured for TelOS in December 2026


def counter():
    path = os.environ.get("BENCH_TOKENIZER")
    if not path:
        return lambda text: (len(text) + 3) // 4
    from tokenizers import Tokenizer
    tokenizer = Tokenizer.from_file(path)
    tokenizer = tokenizer.compile() if hasattr(tokenizer, "compile") else tokenizer
    return lambda text: len(tokenizer.encode(text, add_special_tokens=False).ids)


def measured(calls, fixed, count):
    """Tokens as a model is billed: every call sends the instructions and all that came before again."""
    written = [count(asked) for asked, _ in calls]
    read = [count(got) for _, got in calls]
    history, sent = count(fixed), 0
    for asked, got in zip(written, read):
        sent += history
        history += asked + got
    return {"calls": len(calls), "page_tokens": sum(read), "written_tokens": sum(written),
            "input_tokens": sent + history, "fixed_tokens": count(fixed)}


async def run(name, runs, only, out, show):
    if name == "hutch":
        from hutch_driver import Driver
    elif name == "hutch-tools":
        from hutch_tools_driver import Driver
    else:
        from browser_use_driver import Driver
    count, site, driver = counter(), Site(), Driver()
    with tempfile.NamedTemporaryFile("w", suffix=".txt", prefix="numbers-") as f:
        f.write(FILE_TEXT)
        f.flush()
        thought = [0.0]

        async def think():
            await asyncio.sleep(THINKS)
            thought[0] += THINKS

        driver.think = think
        await driver.start()
        try:
            for turn in range(runs):
                for task in TASKS:
                    if only and task.name not in only:
                        continue
                    key, error, started = f"{name}-{turn}-{task.name}", None, time.monotonic()
                    thought[0] = 0.0
                    try:
                        await driver.open(site.url(key, task.page))
                        for steps in task.turns:
                            await driver.turn(steps, f.name)
                    except Exception as exc:
                        error = f"{type(exc).__name__}: {exc}"[:300]
                    seconds = time.monotonic() - started - thought[0]
                    await asyncio.sleep(0.3)
                    row = {"tool": name, "version": driver.version, "task": task.name, "run": turn,
                           "ok": bool(task.passed(site.log(key), driver.answer())), "seconds": round(seconds, 3),
                           **measured(driver.calls, driver.fixed, count), "error": error}
                    print(json.dumps(row), file=out, flush=True)
                    if show:
                        for asked, got in driver.calls:
                            print(">>>", asked, "\n" + got[:show], file=sys.stderr)
                        print("log", site.log(key), driver.answer(), error, file=sys.stderr)
        finally:
            await driver.stop()
            site.close()


def report(paths):
    rows = [json.loads(line) for path in paths for line in open(path, encoding="utf-8")]
    tools = list(dict.fromkeys(row["tool"] + " " + row["version"] for row in rows))
    print("| Task | " + " | ".join(f"{t}: right | s | calls | tokens in" for t in tools) + " |")
    print("| --- |" + " ---: | ---: | ---: | ---: |" * len(tools))
    totals = {t: [0, 0, 0.0, 0, 0] for t in tools}
    for name in dict.fromkeys(row["task"] for row in rows):
        cells = []
        for tool in tools:
            mine = [r for r in rows if r["task"] == name and r["tool"] + " " + r["version"] == tool]
            if not mine:
                cells.append("- | - | - | -")
                continue
            def middle(key):
                return statistics.median(r[key] for r in mine)
            right = sum(r["ok"] for r in mine)
            cells.append(f"{right}/{len(mine)} | {middle('seconds'):.2f} | {middle('calls'):.0f} | {middle('input_tokens'):,.0f}")
            for i, value in enumerate((right, len(mine), middle("seconds"), middle("calls"), middle("input_tokens"))):
                totals[tool][i] += value
        print(f"| {name} | " + " | ".join(cells) + " |")
    print("| **Total** | " + " | ".join(f"{a}/{b} | {s:.2f} | {c:.0f} | {i:,.0f}" for a, b, s, c, i in totals.values()) + " |")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tool", nargs="?", choices=["hutch", "hutch-tools", "browser-use"])
    parser.add_argument("tasks", nargs="*")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--out")
    parser.add_argument("--show", type=int, default=0, help="print this much of every answer")
    parser.add_argument("--report", nargs="+")
    given = parser.parse_args()
    if given.report:
        report(given.report)
    else:
        with open(given.out, "a", encoding="utf-8") if given.out else contextlib.nullcontext(sys.stdout) as target:
            asyncio.run(run(given.tool, given.runs, set(given.tasks), target, given.show))
