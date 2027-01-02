"""Measure CPU, allocations and output of Hutch's readable change summaries.

Run python -m bench.page_reader from a checkout. Inputs are synthetic and
already parsed. No browser, external site, model or persisted page is used.
"""

import json
import statistics
import time
import tracemalloc

from hutch import reader


def measure(operation, repeats=15):
    expected = operation()
    samples = []
    for _ in range(repeats):
        start = time.process_time_ns()
        result = operation()
        samples.append((time.process_time_ns() - start) / 1_000_000)
        assert result == expected
    tracemalloc.start()
    try:
        operation()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return expected, {
        "median_cpu_ms": round(statistics.median(samples), 3),
        "p95_cpu_ms": round(statistics.quantiles(samples, n=100, method="inclusive")[94], 3),
        "peak_traced_bytes": peak,
    }


def changes(kind, rows):
    before = [reader.Line(f"Case {i} — Pending" if kind == "distinct" else "Waiting on receipt")
              for i in range(rows)]
    if kind == "reordered":
        before[rows // 4] = reader.Line("Needs review")
    after = before.copy()
    if kind == "reordered":
        i, j = rows // 4, 3 * rows // 4
        after[i], after[j] = after[j], after[i]
    edits = (1, rows // 2, rows - 2)
    for i in edits:
        after[i] = reader.Line(f"Job {i} accepted")

    def summary():
        lines = reader.changes(before, after)
        return len(lines), reader.shorten(lines, numbered=False)

    (count, text), metrics = measure(summary)
    return {
        "case": kind, "rows": rows, "changed_lines": count, "summary_bytes": len(text.encode()),
        "updates_shown": sum(f"Job {i} accepted" in text for i in edits), **metrics,
    }


if __name__ == "__main__":
    for length in (250, 1000, 1200, 5000):
        for case in ("repeated", "distinct", "reordered"):
            print(json.dumps(changes(case, length)), flush=True)
