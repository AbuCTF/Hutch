"""Opt-in loopback benchmark. Run with python -m pytest -qs tests/bench_long_task.py."""

import asyncio
import json
import os
import statistics
import time

import pytest
from test_long_task import process_queue


def _fds():
    return len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_thousand_steps(tmp_path, driver):
    jobs, interrupt = 150, 75
    timings = []
    start = time.monotonic()
    tasks, fds = asyncio.all_tasks(), _fds()
    run = process_queue(tmp_path, driver, jobs, interrupt, cancel=True, review=True, timings=timings)
    steps, writes = await asyncio.wait_for(run, 1800)
    elapsed = time.monotonic() - start
    # The interrupted batch has no report. Count just the recovery navigation for that job.
    assert steps == (jobs - 1) * 7 + 1 and writes == jobs
    assert len(timings) == jobs
    await asyncio.sleep(0)  # deliver scheduled shutdown callbacks
    pending = asyncio.all_tasks() - tasks
    restart = timings.pop(interrupt)
    print(json.dumps({
        "driver": driver, "confirmed_steps": steps, "verified_posts": writes,
        "total_s": elapsed, "interrupted_job_s": restart,
        "normal_job_median_s": statistics.median(timings),
        "normal_job_p95_s": statistics.quantiles(timings, n=100, method="inclusive")[94],
        "extra_tasks": len(pending), "fd_delta": None if fds is None else _fds() - fds,
    }), flush=True)
    assert not pending
