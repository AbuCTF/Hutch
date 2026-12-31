"""Isolate accessibility diff cost from browser and scheduler noise.

Run python -m bench.dom_diff from a checkout. Each row is JSON. The pages
are synthetic and contain no browsing data. CPU time is for this process.
"""

import json
import statistics
import time

from hutch import snapshot


def pages(kind, rows):
    lines = ['- list "Work" [ref=e1]:']
    for row in range(rows):
        if kind == "links":
            lines.extend((f'  - link "Job {row}" [ref=e{row + 2}]:', "    - /url: /details"))
        else:
            lines.append("  - text: Open")
    before = "\n".join(lines)
    if kind == "links":
        lines[2 * (rows // 3) + 2] = "    - /url: /updated"
    else:
        lines[rows // 3] = "  - text: Closed"
        if kind == "apart":
            lines[2 * rows // 3] = "  - text: Pending"
    return before, "\n".join(lines)


def patch_cost(before, after, sparse, repeats):
    cursor = "d" + "0" * 32
    samples = []
    for _ in range(repeats):
        start = time.process_time_ns()
        patch = snapshot.line_patch(before, after, cursor, sparse=sparse)
        samples.append((time.process_time_ns() - start) / 1_000_000)
    fields = {"dom": None, "dom_patch": patch} if patch else {"dom": after}
    return {
        "field_bytes": len(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()),
        "median_cpu_ms": round(statistics.median(samples), 3),
        "p95_cpu_ms": round(statistics.quantiles(samples, n=100, method="inclusive")[94], 3),
    }


def measure(kind, rows, repeats=15):
    before, after = pages(kind, rows)
    expected = snapshot.diff(before, after)
    samples = []
    for _ in range(repeats):
        start = time.process_time_ns()
        changed = snapshot.diff(before, after)
        samples.append((time.process_time_ns() - start) / 1_000_000)
        assert changed == expected
    return {
        "case": kind, "rows": rows, "repeats": repeats,
        "median_cpu_ms": round(statistics.median(samples), 3),
        "p95_cpu_ms": round(statistics.quantiles(samples, n=100, method="inclusive")[94], 3),
        "tree_bytes": len(after.encode()), "summary_bytes": len(expected.encode()),
        "range": patch_cost(before, after, False, repeats),
        "sparse": patch_cost(before, after, True, repeats),
    }


if __name__ == "__main__":
    for case in ("same", "links", "apart"):
        print(json.dumps(measure(case, 1000)), flush=True)
